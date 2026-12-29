"""更新端点的离线测试。真实 PowerShell 只在临时目录校验不匹配的安装包。"""

import json
import os
from pathlib import Path

import pytest

from flandora import __version__, release_notes, updater
from flandora.runtime import RUNTIME
from flandora.webui.api import update as update_api


def _body(response):
    return json.loads(response.body.decode("utf-8"))


def _isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(updater.config, "data_dir", lambda: str(tmp_path))
    monkeypatch.setattr(updater, "can_write_app_dir", lambda: True)


def _pending(tmp_path, version="99.0.0", digest="ab" * 32):
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    archive = tmp_path / f"Flandora-v{version}.zip"
    archive.write_bytes(b"archive")
    info = {
        "version": version,
        "staging": str(staging),
        "archive": str(archive),
        "sha256": digest,
        "app_dir": str(tmp_path / "app"),
    }
    os.makedirs(updater.updates_dir(), exist_ok=True)
    with open(updater.pending_file(), "w", encoding="utf-8") as fh:
        json.dump(info, fh)
    return info


def test_notes_first_install_then_upgrade_and_downgrade(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(release_notes, "__version__", "1.2.0")
    release_notes.initialize()
    assert update_api.api_release_notes()["since"] is None
    monkeypatch.setattr(release_notes, "__version__", __version__)
    release_notes.initialize()
    assert update_api.api_release_notes()["since"] == "1.2.0"
    assert update_api.api_read_release_notes({"version": "1.2.0"}).status_code == 409
    assert update_api.api_release_notes()["since"] == "1.2.0"
    assert update_api.api_read_release_notes({"version": __version__})["ok"]
    for version in ("1.2.0", __version__):
        monkeypatch.setattr(release_notes, "__version__", version)
        release_notes.initialize()
        assert update_api.api_release_notes()["since"] is None
        assert (tmp_path / "release-notes.version").read_text() == __version__


@pytest.mark.parametrize("previous", ["1.2.1", __version__])
def test_notes_migrate_last_start_only(monkeypatch, tmp_path, previous):
    _isolate(monkeypatch, tmp_path)
    prefix = "12:00:01 [INFO] "

    def banner(version):
        return "".join(
            prefix + line + "\n"
            for line in (
                "=" * 50,
                " Flandora 微信桥接 (OneBot v11)",
                "=" * 50,
                f"Bridge 版本: {version}",
            )
        )

    (tmp_path / "flandora.log.1").write_text(banner("1.0.1"), encoding="utf-8")
    (tmp_path / "flandora.log").write_text(
        banner(previous) + prefix + "Bridge 版本: 1.0.2\n", encoding="utf-8"
    )
    release_notes.initialize()
    assert update_api.api_release_notes()["since"] == (
        None if previous == __version__ else previous
    )


def test_notes_wait_for_swap_and_keep_unread_on_failure(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    backup = tmp_path / "updates" / f"backup-{__version__}-test"
    backup.mkdir(parents=True)
    (backup / "build-info.json").write_text('{"version":"1.2.1"}')
    result = Path(updater.result_path())
    for phase in ("restarting", "failed", "rolled_back", "success"):
        result.write_text(json.dumps(dict(phase=phase, token="test", pid=1, version=__version__)))
        release_notes.initialize()
        state = update_api.api_release_notes()
        assert state["waiting"] == (phase == "restarting")
        assert state["since"] == ("1.2.1" if phase == "success" else None)
        if phase != "success":
            assert update_api.api_read_release_notes({"version": __version__}).status_code == 409

    def fail(*args):
        raise PermissionError

    monkeypatch.setattr(release_notes.os, "replace", fail)
    assert update_api.api_read_release_notes({"version": __version__}).status_code == 409
    assert update_api.api_release_notes()["since"] == "1.2.1"


def test_update_status_reports_source_mode(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(RUNTIME, "update_available", {})
    data = update_api.api_update_status()
    assert data["ok"] is True
    assert data["mode"] == "source"
    assert data["current"] == __version__
    assert data["pending"] is None
    assert Path(data["app_dir"]).resolve() == Path(__file__).resolve().parents[1]
    assert data["job"]["phase"] == "idle"
    assert data["newer"] is False


def test_update_check_reports_newer_version(monkeypatch):
    monkeypatch.setattr(
        updater,
        "latest_release",
        lambda timeout=None: {"version": "9.9.9", "tag": "v9.9.9", "url": "u", "asset": "a"},
    )
    data = update_api.api_update_check()
    assert data["ok"] is True and data["newer"] is True
    assert data["latest"]["version"] == "9.9.9"


def test_update_check_failure_is_a_502(monkeypatch):
    def boom(timeout=None):
        raise updater.UpdateError("连不上 GitHub")

    monkeypatch.setattr(updater, "latest_release", boom)
    response = update_api.api_update_check()
    assert response.status_code == 502
    assert _body(response)["error"] == "连不上 GitHub"


def test_update_download_stages_archive(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    digest = "ab" * 32
    monkeypatch.setattr(
        updater,
        "latest_release",
        lambda timeout=None: {
            "version": "9.9.9",
            "tag": "v9.9.9",
            "url": "u",
            "asset": "a",
            "sha256": digest,
        },
    )
    seen = {}

    def fake_download(url, dest, progress=None, timeout=None, expected_sha256=None):
        seen["url"] = url
        seen["dest"] = dest
        seen["sha256"] = expected_sha256
        open(dest, "wb").write(b"zip")
        progress(2, 4)
        seen["progress"] = RUNTIME.update_job
        return dest

    def fake_stage(archive, version, expected_sha256):
        seen["staged"] = version
        seen["stage_digest"] = expected_sha256
        return {"version": version, "staging": str(tmp_path / "staging-9.9.9")}

    monkeypatch.setattr(updater, "download", fake_download)
    monkeypatch.setattr(updater, "stage", fake_stage)
    data = update_api.api_update_download()
    assert data["ok"] is True and data["pending"]["version"] == "9.9.9"
    assert seen["url"] == "a" and seen["staged"] == "9.9.9"
    assert seen["dest"].endswith("Flandora-v9.9.9.zip")
    assert seen["sha256"] == digest
    assert seen["stage_digest"] == digest
    assert seen["progress"]["phase"] == "downloading"
    assert (seen["progress"]["received"], seen["progress"]["total"]) == (2, 4)
    assert data["job"]["phase"] == "ready"


def test_update_download_reports_no_newer_version(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(
        updater,
        "latest_release",
        lambda timeout=None: {"version": "0.0.1", "tag": "v0.0.1", "url": "u", "asset": "a"},
    )
    response = update_api.api_update_download()
    assert response.status_code == 502
    assert "没有更新的版本" in _body(response)["error"]


def test_update_install_requires_pending(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    response = update_api.api_update_install()
    assert response.status_code == 400
    assert "还没有下载" in _body(response)["error"]


def test_update_install_refuses_in_source_mode(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _pending(tmp_path)
    response = update_api.api_update_install()
    assert response.status_code == 400
    assert "git pull" in _body(response)["error"]
    assert updater.pending() is not None


def test_read_only_install_points_to_manual_update_before_creating_script(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _pending(tmp_path)
    monkeypatch.setattr(updater, "install_mode", lambda: "frozen")
    monkeypatch.setattr(updater, "can_write_app_dir", lambda: False)
    monkeypatch.setattr(updater, "write_swap_script", lambda *a, **k: pytest.fail("目录不可写"))
    response = update_api.api_update_install()
    assert response.status_code == 400
    assert _body(response)["error"] == "程序目录不可写，请从发行版页面下载安装包并手动更新。"


def test_update_cancel_clears_staging(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    info = _pending(tmp_path)
    assert update_api.api_update_cancel()["ok"] is True
    assert updater.pending() is None
    assert not os.path.isdir(info["staging"])


def test_update_mutations_are_mutually_exclusive_and_progress_does_not_wait(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    RUNTIME.update_job = {"phase": "downloading", "received": 1, "total": 2}
    assert update_api.api_update_status()["job"]["received"] == 1
    assert RUNTIME.update_lock.acquire(blocking=False)
    try:
        assert update_api.api_update_download().status_code == 409
        assert update_api.api_update_install().status_code == 409
        assert update_api.api_update_cancel().status_code == 409
    finally:
        RUNTIME.update_lock.release()


def test_new_process_cannot_clear_files_owned_by_live_rollout(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(updater, "_process_alive", lambda pid: pid == 888)
    info = _pending(tmp_path)
    os.makedirs(updater.updates_dir(), exist_ok=True)
    with open(updater.result_path(), "w", encoding="utf-8") as fh:
        json.dump(
            {
                "phase": "restarting",
                "message": "等待新版面板",
                "version": "99.0.0",
                "token": "handoff",
                "pid": 888,
            },
            fh,
        )
    RUNTIME.update_job = {}
    for action in (
        update_api.api_update_download,
        update_api.api_update_install,
        update_api.api_update_cancel,
    ):
        assert action().status_code == 409
    assert updater.transaction_active()
    assert updater.pending() == info
    assert os.path.isfile(updater.result_path())
    assert RUNTIME.update_lock.acquire(blocking=False)
    RUNTIME.update_lock.release()


def test_download_releases_lock_when_result_cleanup_fails(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)

    def unavailable():
        raise OSError("updates 不可写")

    monkeypatch.setattr(updater, "clear_result", unavailable)
    response = update_api.api_update_download()
    assert response.status_code == 500
    assert RUNTIME.update_job["phase"] == "failed"
    assert RUNTIME.update_lock.acquire(blocking=False)
    RUNTIME.update_lock.release()


def test_ready_file_must_belong_to_the_started_script(tmp_path):
    ready = tmp_path / "ready-fake"
    ready.write_text("54321", encoding="utf-8")

    class Process:
        pid = 12345

        def poll(self):
            return None

    assert not update_api._wait_ready(Process(), str(ready), timeout=0.05)


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 5.1")
def test_install_launches_powershell_and_reports_bad_digest(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    info = _pending(tmp_path)
    monkeypatch.setattr(updater, "install_mode", lambda: "frozen")
    monkeypatch.setattr(update_api, "_exit_soon", lambda: pytest.fail("校验失败不能退出桥接"))

    response = update_api.api_update_install()

    assert response.status_code == 502
    assert "SHA-256 不一致" in _body(response)["error"]
    result = updater.read_result(strict=True)
    assert result["phase"] == "failed"
    assert result["token"] == RUNTIME.update_job["token"]
    assert not Path(updater.ready_path(result["token"])).exists()
    assert updater.pending() == info


def test_install_waits_for_script_handoff_then_exits(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _pending(tmp_path)
    monkeypatch.setattr(updater, "install_mode", lambda: "frozen")
    monkeypatch.setattr(updater, "can_write_app_dir", lambda: True)
    exited = []

    def fake_write(info, *, token=None):
        ready = updater.ready_path(token)
        with open(ready, "w", encoding="utf-8") as fh:
            fh.write("12345")
        return str(tmp_path / "swap.ps1")

    class Process:
        pid = 12345

        def poll(self):
            return None

        def terminate(self):
            raise AssertionError("已交接的脚本不应被终止")

    monkeypatch.setattr(updater, "write_swap_script", fake_write)
    monkeypatch.setattr(update_api.subprocess, "Popen", lambda *args, **kw: Process())
    monkeypatch.setattr(update_api, "_exit_soon", lambda: exited.append(True))
    result = update_api.api_update_install()
    try:
        assert result["ok"] is True
        assert exited == [True]
        assert RUNTIME.update_job["phase"] == "restarting"
        assert RUNTIME.update_job["token"]
        assert RUNTIME.update_job["version"] == "99.0.0"
    finally:
        RUNTIME.update_lock.release()


@pytest.mark.parametrize(
    "result_override",
    [None, {}, {"token": "other"}, {"version": "99.0.1"}, {"phase": "success"}, {"message": " "}],
)
def test_install_recovers_from_script_that_exits_before_handoff(
    monkeypatch, tmp_path, result_override
):
    _isolate(monkeypatch, tmp_path)
    _pending(tmp_path)
    monkeypatch.setattr(updater, "install_mode", lambda: "frozen")
    monkeypatch.setattr(updater, "can_write_app_dir", lambda: True)
    detail = "安装包与登记的 SHA-256 不一致，未退出桥接"

    def fake_write(info, *, token):
        if result_override is not None:
            result = {
                "phase": "failed",
                "token": token,
                "pid": 888,
                "version": info["version"],
                "message": detail,
                **result_override,
            }
            with open(updater.result_path(), "w", encoding="utf-8") as fh:
                json.dump(result, fh)
        return str(tmp_path / "swap.ps1")

    monkeypatch.setattr(updater, "write_swap_script", fake_write)
    monkeypatch.setattr(update_api, "_exit_soon", lambda: pytest.fail("未交接不应退出"))

    class Process:
        def poll(self):
            return 0

        def terminate(self):
            raise AssertionError("已退出的脚本不应再终止")

    monkeypatch.setattr(update_api.subprocess, "Popen", lambda *args, **kw: Process())
    response = update_api.api_update_install()
    assert response.status_code == 502
    message = _body(response)["error"]
    if result_override == {}:
        assert message == detail
    else:
        assert "提前退出（退出码 0）" in message
        assert "覆盖安装" in message
        assert "请查看更新日志" not in message
    assert _body(response)["job"]["message"] == RUNTIME.update_job["message"] == message
    assert update_api.api_update_status()["job"]["message"] == message
    assert RUNTIME.update_job["phase"] == "failed"
    assert updater.pending() is not None
    assert RUNTIME.update_lock.acquire(blocking=False)
    RUNTIME.update_lock.release()


def test_status_recovers_detail_published_after_the_install_response(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    RUNTIME.update_job = {
        "phase": "failed",
        "message": "更新脚本提前退出",
        "version": "99.0.0",
        "token": "current",
    }
    assert update_api.api_update_status()["job"]["message"] == "更新脚本提前退出"
    result = {**RUNTIME.update_job, "pid": 888, "message": "压缩包校验未通过"}
    os.makedirs(updater.updates_dir(), exist_ok=True)
    with open(updater.result_path(), "w", encoding="utf-8") as fh:
        json.dump(result, fh)
    assert update_api.api_update_status()["job"]["message"] == result["message"]


def test_status_restores_script_result_after_restart(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    os.makedirs(updater.updates_dir(), exist_ok=True)
    result = {
        "phase": "rolled_back",
        "message": "启动失败；已回滚并校验原版本",
        "version": "99.0.0",
        "token": "abc123",
        "pid": 888,
    }
    with open(updater.result_path(), "w", encoding="utf-8") as fh:
        json.dump(result, fh)
    RUNTIME.update_job = {}
    data = update_api.api_update_status()
    assert data["job"]["phase"] == "rolled_back"
    assert "已回滚" in data["job"]["message"]
    assert data["current"] != "99.0.0"


def test_success_result_requires_current_version_to_match(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    os.makedirs(updater.updates_dir(), exist_ok=True)
    good = {"phase": "success", "version": update_api.__version__, "token": "abc123", "pid": 888}
    with open(updater.result_path(), "w", encoding="utf-8") as fh:
        json.dump(good, fh)
    RUNTIME.update_job = {}
    assert update_api.api_update_status()["job"]["phase"] == "success"
    good["version"] = "99.0.0"
    with open(updater.result_path(), "w", encoding="utf-8") as fh:
        json.dump(good, fh)
    assert update_api.api_update_status()["job"]["phase"] == "idle"
