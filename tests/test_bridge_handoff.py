"""仅用合成线程与入口验证启停交接，不监听端口、不创建桌面或真实收发器。"""

import asyncio
import ctypes
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from flandora import bridge_core, main, wx_desktop
from flandora.runtime import LIFECYCLE, RUNTIME, RunState
from flandora.webui.api import control


@pytest.fixture
def server(monkeypatch):
    server = Mock()
    server.is_running.return_value = False
    monkeypatch.setattr(main, "ONEBOT_SERVER", server)
    monkeypatch.setattr(wx_desktop, "manager", lambda: SimpleNamespace(enabled=lambda: False))
    monkeypatch.setattr(main, "create_sender", object)
    monkeypatch.setattr(main, "_bridge_loop", lambda *args: None)
    return server


def test_timeout_retains_reader_and_rejects_control_until_exit(monkeypatch, server):
    assert LIFECYCLE.begin_start()
    reader = Mock()
    reader.is_alive.return_value = True
    LIFECYCLE.attach_thread(reader)
    monkeypatch.setattr(control.events, "notify_status", lambda: None)
    monkeypatch.setattr(control.deps, "status_payload", dict)
    assert main.stop_bridge() is False
    assert LIFECYCLE.snapshot().state is RunState.STOPPING
    for action in ("start", "stop", "restart"):
        result = asyncio.run(control.api_control({"action": action}))
        assert result.status_code == 409
        assert LIFECYCLE.snapshot().state is RunState.STOPPING
    assert not LIFECYCLE.join(0)
    server.start.assert_not_called()
    reader.is_alive.return_value = False
    assert main.stop_bridge()
    assert LIFECYCLE.snapshot().state is RunState.STOPPED


def test_network_shutdown_must_finish_too(server):
    assert LIFECYCLE.begin_start()
    reader = Mock()
    reader.is_alive.return_value = False
    LIFECYCLE.attach_thread(reader)
    server.stop.return_value = False
    server.is_running.return_value = True
    assert not main.stop_bridge()
    assert LIFECYCLE.snapshot().state is RunState.STOPPING
    assert not main.start_bridge()
    server.start.assert_not_called()
    server.is_running.return_value = False
    assert main.stop_bridge()


def test_overlapping_stop_does_not_skip_reader(server, monkeypatch):
    assert LIFECYCLE.begin_start()
    waiting, release = threading.Event(), threading.Event()
    reader = Mock()
    reader.join.side_effect = lambda timeout: (waiting.set(), release.wait(3))
    reader.is_alive.side_effect = lambda: not release.is_set()
    LIFECYCLE.attach_thread(reader)
    requested = threading.Event()
    cancellation = LIFECYCLE.cancellation

    def capture():
        token = cancellation()
        requested.set()
        return token

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(main.stop_bridge)
        try:
            assert waiting.wait(2)
            monkeypatch.setattr(LIFECYCLE, "cancellation", capture)
            second = pool.submit(main.stop_bridge)
            assert requested.wait(2)
            assert not second.done()
            assert LIFECYCLE.snapshot().state is RunState.STOPPING
        finally:
            release.set()
        assert first.result(timeout=2) and second.result(timeout=2)
    server.stop.assert_called_once()


def test_stop_queued_for_previous_run_cannot_stop_replacement(server, monkeypatch):
    assert main.start_bridge()
    old = LIFECYCLE.cancellation()
    captured, release = threading.Event(), threading.Event()
    cancellation = LIFECYCLE.cancellation

    def capture():
        token = cancellation()
        if not captured.is_set():
            captured.set()
            release.wait(3)
        return token

    monkeypatch.setattr(LIFECYCLE, "cancellation", capture)
    with ThreadPoolExecutor(max_workers=1) as pool:
        stale = pool.submit(main.stop_bridge)
        try:
            assert captured.wait(2)
            assert main.restart_bridge()
        finally:
            release.set()
        assert stale.result(timeout=2) is False
    assert old.is_set() and not cancellation().is_set()
    assert LIFECYCLE.snapshot().is_active
    assert main.stop_bridge()


def test_previous_sender_finishes_after_next_one(monkeypatch, server):
    waiting, release = threading.Event(), threading.Event()
    old, new = object(), object()
    workers = []

    def build():
        workers.append(threading.current_thread())
        if len(workers) == 1:
            waiting.set()
            release.wait(5)
            return old
        ready.set()
        return new

    ready = threading.Event()
    monkeypatch.setattr(main, "create_sender", build)
    main.start_bridge()
    try:
        assert waiting.wait(2)
        main.stop_bridge()
        main.start_bridge()
        assert ready.wait(2)
        workers[1].join(2)
        assert RUNTIME.sender is new
    finally:
        release.set()
        for worker in workers:
            worker.join(2)
    assert RUNTIME.sender is new
    assert main.stop_bridge()
    assert RUNTIME.sender is None


def test_stop_wakes_bridge_during_source_retry(monkeypatch):
    monkeypatch.setattr(ctypes, "windll", Mock(), raising=False)
    monkeypatch.setattr(main, "ob_endpoints_summary", lambda: "test")
    monkeypatch.setattr(bridge_core.wx_source, "build_source", Mock(side_effect=RuntimeError))
    assert LIFECYCLE.begin_start()
    cancelled = LIFECYCLE.cancellation()
    waiting = threading.Event()
    wait = cancelled.wait

    def observe(timeout):
        waiting.set()
        return wait(timeout)

    monkeypatch.setattr(cancelled, "wait", observe)
    worker = threading.Thread(target=main._bridge_loop, args=(cancelled,), daemon=True)
    worker.start()
    try:
        assert waiting.wait(2)
        assert RUNTIME.bridge is not None and RUNTIME.store is None
    finally:
        LIFECYCLE.begin_stop()
        worker.join(1)
    assert not worker.is_alive()
    assert RUNTIME.bridge is None
