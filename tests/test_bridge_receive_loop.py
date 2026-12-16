"""收件循环遇到口令校验不过时的行为：歇一拍继续，不停摆。

真正的库是加密的，这里把 ``build_source`` 换成替身：第一轮抛 ``WrongKey``，
之后正常返回一条消息——验的是循环没有退出，而且消息照旧被吃进去。
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from flandora import bridge_core, wx_crypto
from flandora.bridge_core import Flandora
from flandora.runtime import LIFECYCLE, RUNTIME, RunState


class _StubSource:
    poll_seconds = 0.01

    def __init__(self):
        self.store = object()
        self.rounds = 0
        self.stopping = threading.Event()

    def prime(self):
        self.rounds = 0

    def poll(self):
        self.rounds += 1
        if self.rounds == 1:
            raise wx_crypto.WrongKey("口令与账号对不上")
        if self.rounds == 2:
            return [{"rawid": "wxlocal:a:1", "content": "歇一拍之后照样收", "sourceName": "某人"}]
        if LIFECYCLE.begin_stop():
            self.stopping.set()
        return []


@pytest.fixture
def core(monkeypatch):
    source = _StubSource()
    monkeypatch.setattr(bridge_core.wx_source, "build_source", lambda **kw: source)
    got = []
    monkeypatch.setattr(Flandora, "_ingest", lambda self, data: got.append(data) or True)
    LIFECYCLE.begin_start()
    LIFECYCLE.mark_running()
    return Flandora(sender=None), source, got


def test_wrong_key_round_does_not_stop_the_loop(core):
    instance, source, got = core
    instance.listen_local_db()

    assert source.rounds >= 3
    assert [d["content"] for d in got] == ["歇一拍之后照样收"]


def test_wrong_key_is_reported_but_not_at_every_round(core, caplog):
    instance, _source, _got = core
    with caplog.at_level("WARNING"):
        instance.listen_local_db()
    warnings = [r for r in caplog.records if "口令校验不过" in r.getMessage()]
    assert len(warnings) == 1  # 只有第一轮记一次，后面不再刷屏


def test_loop_stops_when_the_lifecycle_says_so(core):
    instance, source, _got = core
    assert LIFECYCLE.snapshot().state is RunState.RUNNING
    worker = threading.Thread(target=instance.listen_local_db, daemon=True)
    worker.start()
    try:
        assert source.stopping.wait(3), "第 3 轮没有发出停止请求"
        assert source.rounds == 3
        assert LIFECYCLE.snapshot().state is RunState.STOPPING
    finally:
        LIFECYCLE.begin_stop()
        worker.join(2)
    assert not worker.is_alive()
    assert RUNTIME.store is None


@pytest.mark.parametrize("fail", [False, True])
def test_stop_interrupts_poll_and_backoff(core, monkeypatch, fail):
    instance, source, _got = core
    polled = threading.Event()
    source.poll_seconds = 20

    def poll():
        polled.set()
        if fail:
            raise wx_crypto.WrongKey("模拟轮询异常")
        return []

    monkeypatch.setattr(source, "poll", poll)
    worker = threading.Thread(target=instance.listen_local_db, daemon=True)
    worker.start()
    try:
        assert polled.wait(2)
    finally:
        LIFECYCLE.begin_stop()
        worker.join(1)
    assert not worker.is_alive()


def test_cancel_during_prime_never_publishes_source(core, monkeypatch):
    instance, source, _got = core
    monkeypatch.setattr(source, "prime", LIFECYCLE.begin_stop)
    published = Mock(wraps=RUNTIME.publish_store)
    monkeypatch.setattr(RUNTIME, "publish_store", published)
    instance.listen_local_db()
    published.assert_not_called()
    assert source.rounds == 0 and RUNTIME.store is None


def test_media_wait_cancels_without_late_delivery(core, monkeypatch):
    instance, source, _got = core
    waiting = threading.Event()
    delivery = Mock()
    monkeypatch.setattr(bridge_core, "MEDIA_POLL_SECONDS", 20)
    monkeypatch.setattr(bridge_core, "resolve_attachment", lambda *_: waiting.set())
    monkeypatch.setattr(instance, "_deliver", delivery)

    def poll():
        instance._start_media_worker(instance.process_media_message, SimpleNamespace(raw={}))
        return []

    monkeypatch.setattr(source, "poll", poll)
    source.poll_seconds = 20

    def listen():
        instance.listen_local_db()
        instance.join_media_workers()

    worker = threading.Thread(target=listen, daemon=True)
    worker.start()
    try:
        assert waiting.wait(2)
    finally:
        LIFECYCLE.begin_stop()
        worker.join(1)
    assert not worker.is_alive()
    delivery.assert_not_called()
