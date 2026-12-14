"""历史翻页与转发原文仅使用临时会话表。"""

import asyncio
import sqlite3
from contextlib import closing

import pytest
import zstandard

from flandora import ob_protocol, wx_appmsg, wx_store
from flandora.runtime import RUNTIME

MERGED = 49 | (19 << 32)


def _record(body):
    return (
        "sender:\n<msg><appmsg><type>19</type><recorditem><![CDATA[<recordinfo><datalist>"
        f'<dataitem datatype="1"><sourcename>甲</sourcename><datadesc>{body}</datadesc></dataitem>'
        "</datalist></recordinfo>]]></recorditem></appmsg></msg>"
    ).encode()


@pytest.fixture
def store(tmp_path):
    store = wx_store.WxStore(
        data_dir=str(tmp_path), work_dir=str(tmp_path), passphrase=b"", my_wxid="me"
    )
    store._decrypted.add("message_0.db")
    with closing(sqlite3.connect(tmp_path / "message_0.db")) as con, con:
        con.execute("CREATE TABLE Name2Id(user_name TEXT)")
        con.execute("INSERT INTO Name2Id VALUES ('sender')")
        for name in ("a", "b"):
            table = store.table_for(name)
            con.execute(
                f'CREATE TABLE "{table}" (local_id INTEGER PRIMARY KEY, server_id INTEGER, '
                "local_type INTEGER, real_sender_id INTEGER, create_time INTEGER, message_content BLOB)"
            )
            con.executemany(
                f'INSERT INTO "{table}" VALUES (?, 1, ?, 1, 100, ?)',
                [
                    (1, 1, "首条"),
                    (3, 1, "次条"),
                    (5, 1, "末条"),
                    (6, MERGED, zstandard.ZstdCompressor().compress(_record(name + "\n正文"))),
                    (7, 49 | (24 << 32), _record("笔记")),
                    (8, 1, _record("文本")),
                ],
            )
    return store


def test_recent_messages_cursor_filters_before_limit(store):
    def ids(**kwargs):
        return [row["local_id"] for row in store.recent_messages("a", 2, **kwargs)]

    assert ids() == [7, 8]
    assert ids(before_local_id=7) == [5, 6]
    assert ids(before_local_id=5) == [1, 3]
    assert ids(before_local_id=1) == []


def test_message_readers_agree_on_sender_order_and_missing_rows(store, tmp_path):
    table = store.table_for("a")
    with closing(sqlite3.connect(tmp_path / "message_0.db")) as con, con:
        con.execute("INSERT INTO Name2Id VALUES ('me')")
        con.execute(f'UPDATE "{table}" SET server_id=3, real_sender_id=3 WHERE local_id=3')
        con.execute(f'UPDATE "{table}" SET server_id=local_id, real_sender_id=2 WHERE local_id=5')
    rows = store.messages("a", after_local_id=1, limit=2)
    assert [r["local_id"] for r in rows] == [3, 5]
    assert [r["sender"] for r in rows] == ["", "me"]
    assert rows[1]["outgoing"]
    assert store.recent_messages("a", limit=2, before_local_id=6) == rows
    assert [store.message_by_server("a", str(i)) for i in (3, 5)] == rows
    assert store.message_by_server("b", "3") is None
    assert store.messages("missing") == store.recent_messages("missing") == []
    assert store.message_by_server("missing", "3") is None


def test_forward_only_reads_exact_chat_local_id_and_message_type(store):
    assert store.forward_items("a", 6) == [("甲", "a\n正文")]
    assert store.forward_items("b", 6) == [("甲", "b\n正文")]
    assert store.forward_items("missing", 6) == []
    for local_id in (7, 8, 9):
        assert store.forward_items("a", local_id) == []


def test_forward_size_limit_includes_decompressed_content(store, monkeypatch):
    monkeypatch.setattr(wx_appmsg, "MAX_FORWARD_BYTES", len(_record("a\n正文")) - 1)
    with pytest.raises(ValueError, match="过大"):
        store.forward_items("a", 6)


def test_ob_history_to_forward_with_real_store(store, isolated_ids):
    RUNTIME.store = store

    def call(action, **params):
        return asyncio.run(ob_protocol._handle_ob_api({"action": action, "params": params}))

    result = call("get_friend_msg_history", user_id="a", keyword="正文", count=3)
    page = result["data"]
    record = page["messages"][0]
    assert record["card"]["type"] == "聊天记录"
    assert record["message_id"] == page["next_before_message_id"]
    detail = call("get_forward_msg", id=str(record["message_id"]))
    assert detail["data"]["messages"] == [
        {"sender": {"nickname": "甲"}, "content": [{"type": "text", "data": {"text": "a\n正文"}}]}
    ]
    previous = call("get_friend_msg_history", user_id="a", before_message_id=record["message_id"])
    assert [m["raw_message"] for m in previous["data"]["messages"]] == ["首条", "次条", "末条"]
    assert previous["data"]["next_before_message_id"] is None
    assert (
        call("get_forward_msg", id=str(previous["data"]["messages"][0]["message_id"]))["retcode"]
        == 1406
    )
