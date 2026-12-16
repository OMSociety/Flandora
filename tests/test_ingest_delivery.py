"""普通消息从收件入口到协议广播桩和独立存档的回归。"""

import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from flandora import bridge_core, config, ob_protocol, ob_segments
from flandora.runtime import LIFECYCLE, RUNTIME, events


@pytest.fixture
def channel(monkeypatch, isolated_ids, isolated_store):
    isolated_ids.SELF.set_wxid("me")
    isolated_ids.SELF.set_nickname("小林")
    names = {"me": "小林", "peer": "同学"}
    RUNTIME.store = SimpleNamespace(
        my_wxid="me", self_nickname=lambda: "小林", display_names=names.copy
    )
    sent = []
    monkeypatch.setattr(ob_protocol, "push_event_broadcast", lambda event: sent.append(event) or 1)
    return bridge_core.Flandora(None), sent, isolated_store.message_store()


def _msg(**extra):
    return {
        "sessionId": "peer",
        "sender": "peer",
        "sourceName": "同学",
        "msgType": "text",
        "content": "确认收到",
        "localId": 3,
        "rawid": "entry",
        **extra,
    }


def _get(mid):
    request = {"action": "get_msg", "params": {"message_id": mid}}
    return asyncio.run(ob_protocol._handle_ob_api(request))["data"]


@pytest.mark.parametrize("group", [True, False])
def test_other_chat_named_like_self_arrives_once(channel, group):
    bridge, sent, archive = channel
    data = _msg(sourceName="小林")
    if group:
        data.update(sessionId="room@chatroom", groupName="小林")
    assert bridge._ingest(data)
    assert not bridge._ingest({**data, "sourceName": "改名"})
    assert len(sent) == archive.count() == 1
    assert _get(sent[0]["message_id"])["sender"]["wxid"] == "peer"


def test_keep_definite_self_ignored_but_allow_incomplete_message_to_fill_in(channel):
    bridge, sent, _ = channel
    assert not bridge._ingest(_msg(rawid="self", sender="me", sessionId="room@chatroom"))
    assert not bridge._ingest(_msg(rawid="self"))
    assert not bridge._ingest(_msg(content=""))
    assert bridge._ingest(_msg())
    assert len(sent) == 1


def test_text_never_uses_media_metadata(channel, tmp_path):
    bridge, sent, _ = channel
    path = tmp_path / "test.png"
    path.write_bytes(b"fixture")
    text = f"[图片] {path}"
    assert bridge._ingest(
        _msg(content=text, imagePath=str(path), attachment={"kind": "voice", "path": str(path)})
    )
    assert sent[0]["message"] == [{"type": "text", "data": {"text": text}}]


@pytest.mark.parametrize("kind", ["image", "emoji"])
def test_placeholder_is_suppressed_only_after_rendering(channel, kind, tmp_path):
    bridge, sent, _ = channel
    path = tmp_path / "fixture.png"
    path.write_bytes(b"fixture")
    bridge._push_entry(bridge._entry_for(_msg(msgType=kind, imagePath=str(path))))
    assert [seg["type"] for seg in sent[0]["message"]] == ["image"]
    assert sent[0]["message"][0]["data"]["file"] == path.as_uri()


@pytest.mark.parametrize("fmt", ["array", "string"])
@pytest.mark.parametrize(
    ("kind", "content", "expected"),
    [
        ("text", "[图片] 周一改到周二", "[图片] 周一改到周二"),
        ("text", "[表情] 已确认", "[表情] 已确认"),
        ("image", "[图片]", "[图片]"),
        ("emoji", "[表情]", "[表情]"),
    ],
)
def test_media_prefix_and_missing_body_keep_text(
    channel, monkeypatch, tmp_path, caplog, fmt, kind, content, expected
):
    bridge, sent, _ = channel
    monkeypatch.setattr(config, "OB_MESSAGE_FORMAT", fmt)
    data = _msg(msgType=kind, content=content, imagePath=str(tmp_path / "missing.png"))
    bridge._push_entry(bridge._entry_for(data))
    assert len(sent) == 1
    segments = [{"type": "text", "data": {"text": expected}}]
    assert sent[0]["message"] == segments
    raw = ob_segments.escape_text(expected)
    assert sent[0]["raw_message"] == raw
    saved = _get(sent[0]["message_id"])
    assert saved["message"] == (segments if fmt == "array" else raw)
    assert saved["raw_message"] == raw
    assert ("媒体降级" in caplog.text) == (kind != "text")


@pytest.mark.parametrize("author", ["me", "peer"])
def test_private_quote_archive_uses_original_sender_and_time(channel, isolated_ids, author):
    bridge, sent, archive = channel
    row = {
        "local_id": 1,
        "create_time": 123,
        "text": "原文",
        "kind": "text",
        "sender": author,
        "outgoing": author == "me",
    }
    RUNTIME.store.message_by_server = lambda handle, server_id: row
    assert bridge._ingest(_msg(quote={"sender": author, "server_id": "old"}))
    assert sent[0]["reply_to_self"] == (author == "me")
    mid = sent[0]["message"][0]["data"]["id"]
    assert mid == isolated_ids.message_by_server("old")
    saved = _get(mid)
    assert saved["sender"]["wxid"] == author
    assert saved["user_id"] == isolated_ids.contact_id("peer")
    assert saved["sender"]["user_id"] == isolated_ids.contact_id(author)
    assert saved["time"] == 123
    assert saved["post_type"] == ("message_sent" if author == "me" else "message")
    assert archive.counts_since(0) == {"events": 2, "messages": 1 if author == "me" else 2}


def test_sent_archive_survives_quote_and_keeps_session(channel, isolated_ids):
    bridge, sent, archive = channel
    mid = isolated_ids.ensure_message_id("peer", 1, server_id="old", outgoing=True)
    archived = ob_protocol.make_sent_event(
        message_id=mid, contact_handle="peer", is_group=False, texts=["发出的原文"], timestamp=123
    )
    archive.save_event(archived)
    assert bridge._ingest(_msg(quote={"sender": "me", "server_id": "old"}))
    assert sent[0]["reply_to_self"] is True
    assert sent[0]["message"][0]["data"]["id"] == mid
    assert _get(mid) == archived
    assert archive.counts_since(0) == {"events": 2, "messages": 1}


def test_unknown_quoted_author_is_not_assigned_to_peer(channel):
    bridge, sent, archive = channel
    RUNTIME.store.message_by_server = lambda *_: {"sender": "", "local_id": 1, "text": "未知作者"}
    assert bridge._ingest(_msg(quote={"name": "小林", "server_id": "old"}))
    assert not sent[0]["reply_to_self"]
    assert sent[0]["message"][0]["data"]["id"] == 0
    assert archive.count() == 1


def test_quote_cannot_use_another_chats_sent_id(channel, isolated_ids):
    bridge, sent, _ = channel
    isolated_ids.ensure_message_id("stranger", 1, server_id="old", outgoing=True)
    RUNTIME.store.message_by_server = lambda *_: None
    assert bridge._ingest(_msg(quote={"name": "小林", "server_id": "old"}))
    assert sent[0]["message"][0]["data"]["id"] == 0
    assert not sent[0]["reply_to_self"]


@pytest.mark.parametrize("result", [0, 2, OSError("广播中断")])
@pytest.mark.parametrize(
    "notice", [{"pat": {"from": "peer", "to": "me"}}, {"revoke": {"nickname": "同学"}}]
)
def test_notices_count_once_by_delivery_result(channel, monkeypatch, caplog, result, notice):
    bridge, sent, _ = channel

    def broadcast(event):
        sent.append(event)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(ob_protocol, "push_event_broadcast", broadcast)
    before = events.EVENTS.counters_copy()
    with caplog.at_level(logging.INFO, logger="flandora"):
        bridge.emit_message(_msg(**notice))
    assert [event["post_type"] for event in sent] == ["notice"]
    after = events.EVENTS.counters_copy()
    assert after["pushed"] - before["pushed"] == int(result == 2)
    assert after["dropped"] - before["dropped"] == int(result != 2)
    assert ("已推送" in caplog.text) == (result == 2)


def test_source_published_only_after_prime_and_cleared_on_stop(monkeypatch):
    core = bridge_core.Flandora(None)
    RUNTIME.bridge = core
    assert LIFECYCLE.begin_start()
    LIFECYCLE.mark_running()
    ready = []
    starting = threading.Event()
    resume = threading.Event()

    class Source:
        store = object()
        poll_seconds = 0

        def prime(self):
            ready.append(RUNTIME.online_flags()["online"])
            if len(ready) == 1:
                starting.set()
                assert resume.wait(5)
                raise RuntimeError("初始化失败")

        def poll(self):
            ready.append(RUNTIME.online_flags()["online"])
            LIFECYCLE.begin_stop()
            return []

    monkeypatch.setattr(bridge_core.wx_source, "build_source", lambda **kwargs: Source())
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(core.listen_local_db)
        try:
            assert starting.wait(5)
            assert RUNTIME.store is None and not RUNTIME.online_flags()["online"]
        finally:
            resume.set()
        with pytest.raises(RuntimeError, match="初始化失败"):
            pending.result(timeout=5)
    assert RUNTIME.store is None
    core.listen_local_db()
    assert ready == [False, False, True]
    assert RUNTIME.store is None
