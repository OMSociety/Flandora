"""面板「存储」：占用统计与各类清理的行为。

每个用例都只动临时目录里的假数据——真实的 ``data/``、真实的日志文件与缓存
一次都不碰。这里最要紧的两条：

* 清理解密副本之后必须立刻强制重解，否则 ``_con()`` 会因为文件不在而报「尚未解密」；
* 消息存档的清理只由人显式触发，而且删完文件不会自己变小（要再 VACUUM）。
"""

import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.responses import JSONResponse, Response

from flandora import config, ob_ids, ob_store, storage, updater
from flandora.runtime import RUNTIME, events
from flandora.webui.api import config as config_api
from flandora.webui.api import storage as storage_api


@pytest.fixture()
def workspace(monkeypatch, tmp_path):
    """数据目录、日志、缓存根全部钉进临时目录。"""
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(RUNTIME, "bridge", None, raising=False)
    ob_store.reset_singletons()
    monkeypatch.setattr(ob_store, "_store", ob_store.MessageStore(str(data / "messages.db")))
    with config.temporary(
        str(data / "config.json"),
        overrides={
            "log_max_mb": 1,
            "log_backup_count": 2,
            "wx_work_dir": str(data / "wx_cache"),
        },
    ):
        try:
            yield data
        finally:
            ob_store.reset_singletons()


@pytest.fixture()
def put_ready(monkeypatch, workspace):
    """PUT 只动临时目录里的那一份配置。"""
    monkeypatch.setattr(events, "notify_status", lambda: None)
    return config.get_store()


def _write(path, text: str = "x" * 32) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def _account_dir(data) -> str:
    """认一个账号的缓存目录出来，并按真实布局放好图片缓存与解密副本。"""
    root = os.path.join(str(data), "wx_cache", "wxid_test")
    _write(os.path.join(root, "session.db"), "d" * 64)
    _write(os.path.join(root, "session.db-shm"), "s" * 8)
    _write(os.path.join(root, "images", "a.dat.png"), "i" * 16)
    _write(os.path.join(root, "images", "b.wxgf"), "j" * 8)
    return root


class _FakeStore:
    """只记下 refresh 是怎么被调的。"""

    def __init__(self):
        self.calls = []
        self._decrypted = set()

    def refresh(self, force=False):
        self.calls.append(force)
        if force:
            self._decrypted = {"session.db"}
        return True


# ---------- 统计 ----------


def test_overview_counts_each_bucket(workspace):
    root = _account_dir(workspace)
    _write(os.path.join(str(workspace), "flandora.log"), "l" * 40)
    _write(os.path.join(str(workspace), "updates", "Flandora.zip"), "u" * 24)
    _write(os.path.join(str(workspace), "config.json"), "c" * 12)
    ob_store.message_store().save_event({"message_id": 1, "time": 1000, "post_type": "message"})

    got = storage.overview()

    assert got["data_dir"] == str(workspace)
    assert got["logs"]["bytes"] == 40
    assert got["messages"]["rows"] == 1
    assert got["messages"]["oldest"] == 1000
    assert got["images"] == {"bytes": 24, "files": 2}
    assert got["wx_cache"]["bytes"] == 72 and got["wx_cache"]["files"] == 2
    assert got["updates"]["bytes"] == 24
    assert got["total_files"] == 8  # 含存档库与配置文件
    # 分项之和 + 剩下那一小撮（配置、口令之类没单独列出来的）必须等于总量
    parts = (
        got["logs"]["bytes"]
        + got["messages"]["bytes"]
        + got["images"]["bytes"]
        + got["wx_cache"]["bytes"]
        + got["updates"]["bytes"]
    )
    assert got["total_bytes"] == parts + 12
    assert got["other_bytes"] == 12
    assert os.path.isdir(root)  # 统计是只读的，一个文件都不该动


def test_overview_survives_without_any_cache(workspace):
    got = storage.overview()

    assert got["images"] == {"bytes": 0, "files": 0}
    assert got["wx_cache"]["bytes"] == 0
    assert got["logs"]["bytes"] == 0


def _tree(root):
    return {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


@pytest.mark.parametrize(
    ("content", "status"), [(None, "missing"), (b"", "uninitialized"), (b"broken", "error")]
)
def test_overview_never_initializes_or_repairs_databases(workspace, content, status):
    ob_store.reset_singletons()
    (workspace / "messages.db").unlink()
    if content is not None:
        for name in ("messages.db", "msg_ids.db"):
            (workspace / name).write_bytes(content)
    before = _tree(workspace)
    got = storage_api.api_storage()
    assert _tree(workspace) == before
    assert got["messages"]["status"] == got["msg_ids"]["status"] == status
    assert ob_store._store is None


def test_overview_never_creates_wal_sidecars(workspace):
    ob_store.reset_singletons()
    with closing(sqlite3.connect(workspace / "messages.db")) as con:
        assert con.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    before = _tree(workspace)
    storage.overview()
    assert _tree(workspace) == before


def test_overview_counts_only_business_mappings_and_keeps_them_on_clear(workspace):
    path = workspace / "msg_ids.db"
    ids = ob_ids.MessageIds(str(path))
    try:
        ids.ensure("peer", 7)
    finally:
        ids.close()
    before = path.read_bytes()
    got = storage.overview()
    assert got["messages"]["status"] == "ready" and got["messages"]["rows"] == 0
    assert got["msg_ids"]["rows"] == 1 and got["msg_ids"]["bytes"] == len(before)
    assert got["other_bytes"] == 0
    storage.messages_clear()
    assert path.read_bytes() == before


@pytest.mark.parametrize("external", [True, False])
def test_overview_accounts_for_cache_only_within_its_root(workspace, external):
    base = workspace.parent if external else workspace
    config.WX_WORK_DIR = str(base / "wx_cache") if external else ""
    _account_dir(base)
    _write(workspace / "other", "x" * 10)
    got = storage.overview()
    assert got["other_bytes"] == 10
    assert got["images"]["bytes"] == 24 and got["wx_cache"]["bytes"] == 72
    assert got["wx_cache"]["external"] is external
    assert got["external_bytes"] == (96 if external else 0)
    assert got["total_bytes"] == got["messages"]["bytes"] + 10 + (0 if external else 96)


@pytest.mark.parametrize("root", [".", "..", "updates", "updates/backup-1.2.3-abc"])
def test_cache_never_counts_or_cleans_update_files(workspace, root):
    config.WX_WORK_DIR = str((workspace / root).resolve())
    _write(workspace / "updates/backup-1.2.3-abc/peer/images/test.png", "keep")
    before = _tree(workspace)
    got = storage.overview()
    assert got["images"]["bytes"] == got["wx_cache"]["bytes"] == 0
    assert got["updates"]["bytes"] == 4
    for target in ("wx_cache", "images"):
        response = storage_api.api_storage_clean({"target": target})
        assert response.status_code == 409
    assert _tree(workspace) == before


# ---------- 图片缓存 ----------


def test_clean_images_only_touches_images(workspace):
    root = _account_dir(workspace)

    out = storage.clean_images()

    assert out["removed_files"] == 2
    assert out["freed_bytes"] == 24
    assert not os.path.exists(os.path.join(root, "images", "a.dat.png"))
    # 解密副本还在：清图片缓存不该影响收件
    assert os.path.isfile(os.path.join(root, "session.db"))


@pytest.mark.parametrize("blocked", [False, True])
def test_clean_images_counts_only_deleted_files(monkeypatch, workspace, blocked):
    nested = workspace / "wx_cache" / "peer" / "images" / "nested"
    _write(nested / "a", "first")
    _write(nested / "b", "other")
    remove = os.remove

    def remove_file(path):
        if blocked and Path(path) == nested / "a":
            raise PermissionError("占用")
        remove(path)

    monkeypatch.setattr(os, "remove", remove_file)
    got = storage_api.api_storage_clean({"target": "images"})
    assert got["ok"] is not blocked
    assert got["removed_files"] == 2 - blocked and got["freed_bytes"] == 10 - 5 * blocked
    assert got["failed_files"] == int(blocked)
    if blocked:
        assert got["partial"] and got["warning"] and (nested / "a").is_file()
    else:
        assert not nested.exists()


# ---------- 微信数据缓存 ----------


def test_clean_wx_cache_redecrypts_at_once(workspace):
    root = _account_dir(workspace)
    fake = _FakeStore()
    RUNTIME.store = fake

    out = storage.clean_wx_cache()

    assert out["removed_files"] == 2
    assert out["freed_bytes"] == 72
    assert fake.calls == [True]  # 必须强制重解，否则消息通道会一直报「尚未解密」
    assert out["redecrypt_error"] == ""
    assert not os.path.exists(os.path.join(root, "session.db"))
    # 图片缓存不属于这一类，别顺手删了
    assert os.path.isfile(os.path.join(root, "images", "a.dat.png"))


def test_clean_wx_cache_without_a_running_source(workspace):
    _account_dir(workspace)

    out = storage.clean_wx_cache()

    assert out["removed_files"] == 2
    assert out["note"]  # 桥接没在跑：说清下次启动会重新解密，而不是假装成功
    assert out["redecrypt_error"] == ""


@pytest.mark.parametrize("failure", ["exception", "unchanged", "empty"])
def test_clean_wx_cache_reports_a_failed_redecrypt(workspace, failure):
    _account_dir(workspace)

    class _Broken:
        _decrypted = {"session.db"} if failure == "unchanged" else set()

        def refresh(self, force=False):
            if failure == "exception":
                raise RuntimeError("口令与账号对不上")
            return failure != "unchanged"

    RUNTIME.store = _Broken()

    out = storage_api.api_storage_clean({"target": "wx_cache"})

    assert out["ok"] is False and out["partial"] is True
    assert out["removed_files"] == 2 and out["freed_bytes"] == 72
    assert out["redecrypt_error"] and "重建" in out["warning"]
    assert "口令与账号对不上" not in str(out)


# ---------- 更新暂存 ----------


def test_clean_updates_removes_staging_and_registry(monkeypatch, workspace):
    _write(os.path.join(str(workspace), "updates", "Flandora-v1.2.3.zip"), "z" * 48)
    _write(os.path.join(str(workspace), "updates", "pending.json"), "{}")

    out = storage.clean_updates()

    assert out["freed_bytes"] == 50
    assert not os.path.exists(os.path.join(str(workspace), "updates", "pending.json"))
    assert os.path.isdir(os.path.join(str(workspace), "updates"))


def test_clean_updates_refuses_while_update_owns_files(workspace):
    archive = os.path.join(str(workspace), "updates", "Flandora-v1.2.3.zip")
    _write(archive, "important")
    assert RUNTIME.update_lock.acquire(blocking=False)
    try:
        out = storage.clean_updates()
    finally:
        RUNTIME.update_lock.release()
    assert "正在进行" in out["error"]
    assert os.path.isfile(archive)


def _update_result(root, phase):
    data = {"phase": phase, "pid": 42, "version": "1.2.3", "token": "abc"}
    _write(root / "result.json", json.dumps(data))


@pytest.mark.parametrize("phase", ["failed", "rolled_back", "success", "restarting"])
def test_clean_updates_keeps_recovery_and_unrecognized_files(workspace, phase, monkeypatch):
    monkeypatch.setattr(updater, "_process_alive", lambda pid: False)
    root = workspace / "updates"
    _update_result(root, phase)
    _write(root / "backup-1.2.3-abc" / "nested" / "Flandora-v1.2.3.zip")
    _write(root / "apply-abc.log")
    _write(root / "notes.txt")
    _write(root / "staging-unrelated" / "manual.zip")
    kept = _tree(root)
    for name in (
        "Flandora-v1.2.3.zip",
        "pending.json",
        "Flandora-v1.2.4.zip.part",
        "staging-1.2.3-0123abcd/app/a",
        "staging-1.2.3-0123abcd/app/b",
    ):
        _write(root / name, "123")
    stats = storage.updates_stats()
    out = storage.clean_updates()
    assert _tree(root) == kept
    assert out["removed_files"] == stats["cleanable_files"] == 5
    assert out["freed_bytes"] == stats["cleanable_bytes"] == 15
    assert storage.updates_stats()["cleanable_files"] == 0
    assert storage.clean_updates()["removed_files"] == 0
    assert _tree(root) == kept


@pytest.mark.parametrize("phase", ["restarting", "installing", "unknown", "corrupt", "unreadable"])
def test_clean_updates_refuses_active_or_uncertain_transaction(workspace, monkeypatch, phase):
    root = workspace / "updates"
    _write(root / "Flandora-v1.2.3.zip")
    _update_result(root, "restarting" if phase == "unreadable" else phase)
    monkeypatch.setattr(updater, "_process_alive", lambda pid: True)
    if phase == "corrupt":
        _write(root / "result.json", "{")
    if phase == "unreadable":

        def deny(*args, **kwargs):
            raise PermissionError("暂不可读")

        monkeypatch.setattr(updater, "open", deny, raising=False)
    before = _tree(root)
    response = storage_api.api_storage_clean({"target": "updates"})
    assert _tree(root) == before
    assert response.status_code == 409 and json.loads(response.body)["error"]
    assert not RUNTIME.update_lock.locked()


def test_clean_updates_stop_if_script_status_cannot_be_checked(workspace, monkeypatch):
    root = workspace / "updates"
    _write(root / "pending.json")
    _update_result(root, "restarting")

    def unknown(pid):
        raise OSError("无法查询脚本状态")

    monkeypatch.setattr(updater, "_process_alive", unknown)
    before = _tree(root)
    response = storage_api.api_storage_clean({"target": "updates"})
    assert response.status_code == 409
    assert _tree(root) == before and not RUNTIME.update_lock.locked()


# ---------- 日志 ----------


def _rotate_files(data) -> list[str]:
    return sorted(
        (n for n in os.listdir(str(data)) if n.startswith("flandora.log.")),
        key=lambda n: int(n.rsplit(".", 1)[-1]) if n.rsplit(".", 1)[-1].isdigit() else 0,
    )


def test_rotate_log_moves_current_aside(workspace):
    _write(config.LOG_FILE, "旧" * 10)

    out = storage.rotate_log()

    assert out["redecrypt_error"] == ""
    assert _rotate_files(workspace) == ["flandora.log.1"]
    assert os.path.getsize(config.LOG_FILE) == 0


def test_clean_old_logs_keeps_configured_count(workspace):
    for index in (1, 2, 3, 4):
        _write(f"{config.LOG_FILE}.{index}", "h" * 10)

    out = storage.clean_old_logs()  # LOG_BACKUP_COUNT = 2

    assert out["removed_files"] == 2
    assert out["freed_bytes"] == 20
    assert _rotate_files(workspace) == ["flandora.log.1", "flandora.log.2"]


def test_rotate_log_prunes_beyond_the_limit(workspace):
    for index in (1, 2):
        _write(f"{config.LOG_FILE}.{index}", "h" * 10)
    _write(config.LOG_FILE, "新" * 5)

    storage.rotate_log()

    assert _rotate_files(workspace) == ["flandora.log.1", "flandora.log.2"]
    assert "新" in open(f"{config.LOG_FILE}.1", encoding="utf-8").read()


# ---------- 消息存档 ----------


def _seed(store, times):
    for index, stamp in enumerate(times, start=1):
        store.save_event(
            {
                "message_id": index,
                "time": stamp,
                "post_type": "message",
                "message": [],
                "sender": {},
            }
        )


def test_prune_only_removes_older_rows(workspace):
    store = ob_store.message_store()
    now = int(time.time())
    _seed(store, [now - 30 * 86400, now - 2 * 86400, now - 3600])

    out = storage.messages_prune(7)

    assert out["removed_rows"] == 1
    assert out["rows"] == 2
    assert out["days"] == 7
    assert [row["message_id"] for row in store.recent(10)] == [3, 2]


def test_prune_leaves_the_file_to_vacuum(workspace):
    store = ob_store.message_store()
    now = int(time.time())
    # 每行塞满一点，删完才会明显看出文件没变小
    for index in range(1, 21):
        store.save_event(
            {
                "message_id": index,
                "time": now - 400 * 86400,
                "post_type": "message",
                "message": [],
                "sender": {},
                "raw_message": "x" * 4000,
            }
        )
    path = os.path.join(str(workspace), "messages.db")
    before = os.path.getsize(path)

    storage.messages_prune(1)
    after_prune = os.path.getsize(path)
    out = storage.messages_vacuum()

    assert after_prune == before  # 删行不还空间，这正是要单独 VACUUM 的原因
    assert out["freed_bytes"] > 0
    assert out["bytes_after"] < before


def test_clear_empties_the_archive(workspace):
    store = ob_store.message_store()
    now = int(time.time())
    _seed(store, [now, now - 60, now - 120])

    out = storage.messages_clear()

    assert out["removed_rows"] == 3
    assert out["rows"] == 0
    assert store.recent(10) == []


# ---------- 端点 ----------


def test_storage_endpoint_returns_the_overview(workspace):
    _account_dir(workspace)

    got = storage_api.api_storage()

    assert got["ok"] is True
    assert got["images"]["files"] == 2
    assert "total_bytes" in got


def test_clean_endpoint_rejects_an_unknown_target(workspace):
    rest = storage_api.api_storage_clean({"target": "../etc"})

    assert isinstance(rest, JSONResponse)
    assert rest.status_code == 400


def test_clean_endpoint_runs_a_known_target(workspace):
    _account_dir(workspace)

    got = storage_api.api_storage_clean({"target": "images"})

    assert got["ok"] is True
    assert got["target"] == "images"
    assert got["removed_files"] == 2


@pytest.mark.parametrize("days", [0, 3651, 1.5, 1.0, True, False, "1", "七天", None])
def test_messages_endpoint_validates_days_before_writing(workspace, days):
    now = int(time.time())
    _seed(ob_store.message_store(), [now - hours * 3600 for hours in (10, 30, 48)])
    ob_store.reset_singletons()
    before = _tree(workspace)
    rest = storage_api.api_storage_messages({"action": "prune", "days": days})
    assert isinstance(rest, JSONResponse) and rest.status_code == 400
    with pytest.raises(ValueError):
        storage.messages_prune(days)
    assert ob_store._store is None and _tree(workspace) == before
    assert [row["message_id"] for row in ob_store.message_store().recent()] == [3, 2, 1]


def test_messages_endpoint_rejects_unknown_action(workspace):

    rest = storage_api.api_storage_messages({"action": "压缩"})
    assert isinstance(rest, JSONResponse) and rest.status_code == 400


@pytest.mark.parametrize("days", [1, 3650])
def test_messages_endpoint_prunes(workspace, days, monkeypatch):
    store = ob_store.message_store()
    now = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: now + 0.5)
    cutoff = now - days * 86400
    _seed(store, [cutoff - 1, cutoff, cutoff + 1])

    got = storage_api.api_storage_messages({"action": "prune", "days": days})

    assert got["ok"] is True and got["days"] == days
    assert got["removed_rows"] == 1
    assert got["rows"] == 2
    ob_store.reset_singletons()
    assert [row["message_id"] for row in ob_store.message_store().recent()] == [3, 2]


# ---------- 日志策略 ----------


def test_log_policy_applies_without_a_restart(put_ready):
    got = config_api.api_put_config({"log_max_mb": 4, "log_backup_count": 3}, Response())

    assert got["ok"] is True
    assert got["restart_required"] == []
    assert put_ready.read_raw()["log_max_mb"] == 4
    assert config.LOG_MAX_MB == 4 and config.LOG_BACKUP_COUNT == 3
    assert config.LOG_HANDLER.maxBytes == 4 * 1024 * 1024
    assert config.LOG_HANDLER.backupCount == 3


def test_log_policy_range_is_enforced(put_ready):
    for bad in (
        {"log_max_mb": 0},
        {"log_max_mb": 2048},
        {"log_backup_count": 0},
        {"log_backup_count": 99},
    ):
        rest = config_api.api_put_config(dict(bad), Response())
        assert isinstance(rest, JSONResponse) and rest.status_code == 400

    assert put_ready.read_raw() == {}
    assert config.LOG_MAX_MB == 1  # 还是夹具里那个值，没被越界的请求改掉


def test_log_policy_rejects_non_numbers(put_ready):
    rest = config_api.api_put_config({"log_max_mb": "八兆"}, Response())

    assert isinstance(rest, JSONResponse)
    assert rest.status_code == 400


def test_config_endpoint_reports_effective_log_policy(workspace):
    got = config_api.api_get_config()

    assert got["log_max_mb"] == 1
    assert got["log_backup_count"] == 2
