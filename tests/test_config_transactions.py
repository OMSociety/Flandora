"""配置保存、恢复和热应用的边界：只操作临时配置与同目录日志。"""

import json
import os
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient

from flandora import config
from flandora.config import logging_setup, paths
from flandora.webui.api import config as api


def test_two_restores_in_one_second_preserve_both_originals(saved_config, tmp_path, monkeypatch):
    monkeypatch.setattr(time, "strftime", lambda *args: "20261216-050000")
    first = b'{"web_port": 4950, "_comment": "original"}\n'
    path = Path(saved_config.path)
    path.write_bytes(first)
    a = api.api_config_restore({"config": {"web_port": 5111}})
    second = path.read_bytes()
    b = api.api_config_restore({"config": {"web_port": 5222}})
    assert saved_config.settings.WEB_PORT == 5222
    assert a["backup_name"] != b["backup_name"]
    assert (tmp_path / a["backup_name"]).read_bytes() == first
    assert (tmp_path / b["backup_name"]).read_bytes() == second


@pytest.mark.parametrize("stage", ["create", "flush", "replace"])
def test_restore_error_never_commits_or_leaves_a_partial_backup(
    saved_config, tmp_path, monkeypatch, stage
):
    saved_config.update({"web_port": 5111})
    seen = []
    saved_config.subscribe(lambda *args: seen.append(args))
    before = Path(saved_config.path).read_bytes()
    invalid = api.api_config_restore({"config": {"web_port": 65535.9}})
    assert invalid.status_code == 400

    assert not list(tmp_path.glob("config.json.bak-*"))

    def fail(*args, **kwargs):
        raise OSError(stage)

    create = tempfile.mkstemp

    def refuse_backup(**kwargs):
        if kwargs["prefix"].startswith("config.json.bak-"):
            fail()
        return create(**kwargs)

    if stage == "create":
        monkeypatch.setattr(tempfile, "mkstemp", refuse_backup)
    else:
        monkeypatch.setattr(os, "fsync" if stage == "flush" else "replace", fail)
    failed = api.api_config_restore({"config": {"web_port": 5222}})
    assert failed.status_code == 500 and "backup_name" not in json.loads(failed.body)
    assert Path(saved_config.path).read_bytes() == before
    assert saved_config.settings.WEB_PORT == 5111 and not seen
    backups = list(tmp_path.glob("config.json.bak-*"))
    if stage == "replace":
        assert [p.read_bytes() for p in backups] == [before]
    else:
        assert not backups


def test_restore_summary_only_counts_known_keys_and_actual_restart_changes(saved_config, tmp_path):
    unknown = api.api_config_restore({"config": {"web_prt": 5001}})
    assert unknown.status_code == 400 and json.loads(unknown.body)["ignored_keys"] == ["web_prt"]
    assert not list(tmp_path.glob("config.json.bak-*"))
    result = api.api_config_restore({"config": {"web_port": 4950, "web_prt": 5001}})
    assert result["restored"] == ["web_port"]
    assert result["ignored_keys"] == ["web_prt"]
    assert result["restart_required"] == []


def test_restore_serializes_with_writers(saved_config, tmp_path, monkeypatch):
    saved_config.update({"web_port": 5100})
    flushing = threading.Event()
    release = threading.Event()
    writer_started = threading.Event()
    flush = os.fsync

    def hold_first_flush(fd):
        if not flushing.is_set():
            flushing.set()
            assert release.wait(5)
        flush(fd)

    def write():
        writer_started.set()
        saved_config.update({"log_max_mb": 10})

    monkeypatch.setattr(os, "fsync", hold_first_flush)
    with ThreadPoolExecutor(max_workers=2) as pool:
        restore = pool.submit(api.api_config_restore, {"config": {"web_port": 5200}})
        try:
            assert flushing.wait(5)
            other = pool.submit(write)
            assert writer_started.wait(5)
            assert not other.done()
            backup = next(tmp_path.glob("config.json.bak-*"))
            assert Path(saved_config.path).read_bytes() == backup.read_bytes()
        finally:
            release.set()
        assert restore.result()["ok"]
        other.result()
    assert saved_config.read_raw() == {"web_port": 5200, "log_max_mb": 10}


def test_hot_callbacks_keep_commit_order_without_blocking_other_updates(saved_config, monkeypatch):
    paused = threading.Event()
    resume = threading.Event()
    seen = []
    dispatch = saved_config._notify

    def delayed(settings, changed):
        if not paused.is_set():
            paused.set()
            assert resume.wait(5)
        seen.append((settings.LOG_MAX_MB, changed))
        dispatch(settings, changed)

    monkeypatch.setattr(saved_config, "_notify", delayed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(saved_config.update, {"log_max_mb": 10})
        try:
            assert paused.wait(5)
            pool.submit(saved_config.update, {"log_max_mb": 12}).result(timeout=3)
            pool.submit(saved_config.update, {"log_backup_count": 3}).result(timeout=3)
        finally:
            resume.set()
        first.result()
    assert seen == [(10, {"log_max_mb"}), (12, {"log_max_mb"}), (12, {"log_backup_count"})]
    assert config.LOG_HANDLER.maxBytes == 12 * 1024 * 1024
    assert config.LOG_HANDLER.backupCount == 3


def test_config_etag_checks_only_the_draft_that_was_read(saved_config):
    app = FastAPI()
    app.include_router(api.router)
    with TestClient(app) as client:
        before = client.get("/api/config")
        condition = {"If-Match": before.headers["etag"]}
        saved = client.put("/api/config", json={"web_port": 5101}, headers=condition)
        assert saved.status_code == 200 and saved.headers["etag"] != before.headers["etag"]
        assert client.get("/api/config").headers["etag"] == saved.headers["etag"]
        assert (
            client.put("/api/config", json={"web_port": 5102}, headers=condition).status_code == 412
        )
        assert saved_config.read_raw() == {"web_port": 5101}
        assert client.put("/api/config", json={"log_max_mb": 10}).status_code == 200
        assert saved_config.read_raw() == {"web_port": 5101, "log_max_mb": 10}


def test_racing_saves_with_one_revision_have_one_winner(saved_config):
    response = Response()
    api.api_get_config(response)
    revision = response.headers["etag"]
    start = threading.Barrier(2)

    def save(port):
        start.wait(timeout=5)
        result = api.api_put_config({"web_port": port}, Response(), if_match=revision)
        return 200 if isinstance(result, dict) else result.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, (5101, 5102)))
    assert sorted(results) == [200, 412]
    assert saved_config.read_raw() == {"web_port": (5101, 5102)[results.index(200)]}


def test_lowering_retention_removes_only_excess_rotated_logs(saved_config, tmp_path):
    handler = config.LOG_HANDLER
    for _ in range(5):
        handler.doRollover()
    assert len(list(tmp_path.glob("flandora.log.*"))) == 5
    other = tmp_path / "flandora.log.manual"
    other.touch()
    saved_config.update({"log_backup_count": 1})
    for _ in range(3):
        handler.doRollover()
    assert sorted(p.name for p in tmp_path.glob("flandora.log.*")) == ["flandora.log.1", other.name]


def test_history_cleanup_reports_locked_files(tmp_path, monkeypatch, caplog):
    log = tmp_path / "flandora.log"
    locked = tmp_path / "flandora.log.5"
    locked.touch()

    def fail(path):
        assert Path(path) == locked
        raise PermissionError("locked")

    monkeypatch.setattr(os, "remove", fail)
    result = logging_setup.clean_old_logs(str(log), 1)
    assert result == {"removed_files": 0, "freed_bytes": 0, "failed_files": 1}
    assert locked.name in caplog.text and locked.is_file()


def test_frozen_data_root_is_explicit_even_before_first_write(tmp_path, monkeypatch):
    exe = tmp_path / "bin" / "app.exe"
    override = tmp_path / "override" / "config.json"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setenv("FLANDORA_DATA_DIR", str(override.parent))
    assert Path(paths.find_config_path()) == override
    existing = exe.parent / "data" / "config.json"
    existing.parent.mkdir(parents=True)
    existing.write_text("{}", encoding="utf-8")
    assert Path(paths.find_config_path()) == override
    monkeypatch.delenv("FLANDORA_DATA_DIR")
    assert Path(paths.find_config_path()) == existing
