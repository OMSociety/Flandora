"""只读动作：会话身份、查询游标、结构化历史及附件有效期。"""

import asyncio
import time
from types import SimpleNamespace

import pytest

from flandora import file_share, ob_ids, ob_protocol, ob_segments, ob_store
from flandora.runtime import RUNTIME

ROOM = "test@chatroom"


def call(action, **params):
    response = asyncio.run(
        ob_protocol._handle_ob_api({"action": action, "params": params, "echo": 0})
    )
    assert response["echo"] == 0
    return response


def history(**params):
    return call("get_group_msg_history", group_id=ROOM, **params)["data"]


@pytest.fixture
def rows(isolated_ids):
    data = []

    def recent(talker, limit, *, before_local_id):
        assert talker == ROOM
        return [r for r in data if before_local_id is None or r["local_id"] < before_local_id][
            -limit:
        ]

    RUNTIME.store = SimpleNamespace(recent_messages=recent)
    RUNTIME.bridge = SimpleNamespace(resolve_names=lambda _: {"abc": "甲", "def": "乙"})
    return data


def test_recent_skips_hidden_official_and_self_before_limiting(isolated_ids):
    RUNTIME.store = SimpleNamespace(
        my_wxid="self",
        display_names=lambda: {ROOM: "一群", "abc": "甲"},
        sessions=lambda: [
            {"username": "gh_notice"},
            {"username": "self"},
            {"username": "hidden", "is_hidden": True},
            {
                "username": ROOM,
                "is_group": True,
                "summary": "消息",
                "last_timestamp": 123,
                "unread": 2,
            },
            {"username": "abc", "is_group": False, "summary": b"binary"},
            {"username": "filehelper", "is_group": False},
        ],
    )
    result = call("get_recent_contact", count=2)["data"]
    assert result == [
        {
            "message_type": "group",
            "group_name": "一群",
            "group_id": ob_ids.contact_id(ROOM),
            "summary": "消息",
            "last_time": 123,
            "unread_count": 2,
        },
        {
            "message_type": "private",
            "nickname": "甲",
            "user_id": ob_ids.contact_id("abc"),
            "summary": "",
            "last_time": 0,
            "unread_count": 0,
        },
    ]
    assert ob_ids.find_contact_id("hidden") is None
    assert len(call("get_recent_contact")["data"]) == 3


def test_empty_filtered_page_advances_and_foreign_cursor_fails(rows):
    rows.extend(
        {"local_id": i, "text": text} for i, text in enumerate(["100%", "1000", "另一条"], 1)
    )
    page = history(keyword="%", count=2)
    assert page["messages"] == []
    cursor = page["next_before_message_id"]
    assert cursor
    rows.append({"local_id": 4, "text": "新消息"})
    prev = history(keyword="%", count=2, before_message_id=cursor)
    assert [m["raw_message"] for m in prev["messages"]] == ["100%"]
    assert prev["next_before_message_id"] is None
    assert (
        call("get_friend_msg_history", user_id="another", before_message_id=cursor)["retcode"]
        == 1406
    )
    assert call("get_friend_msg_history", user_id=ROOM)["retcode"] == 1406


def test_history_restores_segments_without_claiming_live_replies(rows):
    rows.extend(
        [
            {"local_id": 3, "sender": "abc", "server_id": "123", "text": "@乙\u2005你好"},
            {
                "local_id": 4,
                "sender": "def",
                "quote": {"server_id": "123"},
                "text": "[CQ:face,id=1]",
            },
        ]
    )
    first, reply = history()["messages"]
    assert first["sender"]["nickname"] == "甲"
    assert first["message"][0] == {"type": "at", "data": {"qq": ob_ids.contact_id("def")}}
    assert reply["message"][0] == {"type": "reply", "data": {"id": first["message_id"]}}
    assert "[CQ:face" not in reply["raw_message"]
    assert ob_ids.message_by_server("123") is None
    assert ob_ids.ensure_message_id(ROOM, 3, server_id="123") == first["message_id"]
    assert ob_ids.message_by_server("123") == first["message_id"]
    assert history(count=1)["messages"][0] == reply


def test_bound_send_is_the_history_row_reply_and_cursor(rows):
    sent = ob_ids.allocate_message_id(ROOM, text="问候")
    assert ob_ids.bind_pending_outgoing(ROOM, "9001", time.time(), text="问候") == sent
    rows.extend(
        [
            {"local_id": 40, "text": "更早"},
            {"local_id": 41, "outgoing": True, "server_id": "9001", "text": "问候"},
            {"local_id": 42, "quote": {"server_id": "9001"}, "text": "答复"},
        ]
    )
    page = history(count=2)
    original, reply = page["messages"]
    assert original["message_id"] == page["next_before_message_id"] == sent
    assert reply["message"][0]["data"]["id"] == sent
    assert ob_ids.message_ids().lookup(sent)["local_id"] == 41
    assert history(before_message_id=sent)["messages"][0]["raw_message"] == "更早"


def test_history_does_not_claim_or_create_pending_sends(rows):
    rows.append({"local_id": 41, "outgoing": True, "server_id": "9001", "text": "问候"})
    original = history()["messages"][0]["message_id"]
    assert ob_ids.message_ids().lookup(original)["outgoing"]
    assert ob_ids.message_by_server("9001") is None
    assert ob_ids.bind_pending_outgoing(ROOM, "other", time.time()) is None
    sent = ob_ids.allocate_message_id(ROOM, text="问候")
    assert ob_ids.bind_pending_outgoing(ROOM, "9001", time.time(), text="问候") == sent
    rows.append({"local_id": 42, "quote": {"server_id": "9001"}, "text": "答复"})
    first, reply = history()["messages"]
    assert first["message_id"] == reply["message"][0]["data"]["id"] == sent
    assert history(count=1)["messages"][0] == reply
    rows.insert(0, {"local_id": 40, "text": "更早"})
    for cursor in (sent, original):
        assert history(before_message_id=cursor)["messages"][0]["raw_message"] == "更早"


@pytest.mark.parametrize(
    "kind,segment",
    [
        ("file", "file"),
        ("video", "video"),
        ("voice", "record"),
        ("image", "image"),
        ("emoji", "image"),
    ],
)
def test_media_uses_only_live_registrations(
    rows, isolated_store, monkeypatch, tmp_path, kind, segment
):
    path = tmp_path / "sample.bin"
    path.write_bytes(b"sample")
    monkeypatch.setattr(
        file_share, "lookup", lambda token: (str(path), path.name) if token == "live" else None
    )
    monkeypatch.setattr(file_share, "register", lambda *args: "live")
    mid = ob_ids.ensure_message_id(ROOM, 1)
    rows.append({"local_id": 1, "kind": kind, "text": "附件"})
    for token in ["live", "expired"]:
        data = {"file_id": token, "file": "stale"}
        msg = [{"type": segment, "data": data}]
        ob_store.message_store().save_event(
            {"message_id": mid, "message": ob_segments.segments_to_cq(msg)}
        )
        rendered = history()["messages"][0]["message"]
        if token == "expired":
            assert [seg["type"] for seg in rendered] == ["text"]
        else:
            assert rendered[-1]["type"] == segment
            assert rendered[-1]["data"]["file_id"] == "live"
            assert "stale" not in rendered[-1]["data"]["file"]
            assert (len(rendered) == 2) == (kind == "file")


def test_query_errors_do_not_masquerade_as_empty_success(isolated_ids):
    assert call("get_recent_contact")["retcode"] == 1500
    assert call("get_forward_msg", id="123")["retcode"] == 1406
    for invalid in ("", "0", "1_0", "-1", str(2**63)):
        assert call("get_forward_msg", id=invalid)["retcode"] == 1400
