"""OneBot ID 层：稳定映射、幂等发号、坏文件自愈。"""

import json
import os
import sqlite3
import sys
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import pytest  # noqa: E402

from flandora.ob_ids import (  # noqa: E402
    ID_MAX,
    ID_MIN,
    ContactIds,
    MessageIds,
)


def test_contact_id_is_stable_across_reload(tmp_path):
    path = str(tmp_path / "id_map.json")
    first = ContactIds(path)
    oid = first.get("wxid_alice")
    assert ID_MIN <= oid <= ID_MAX

    reloaded = ContactIds(path)
    assert reloaded.get("wxid_alice") == oid
    assert reloaded.handle(oid) == "wxid_alice"


def test_different_handles_get_different_ids(tmp_path):
    ids = ContactIds(str(tmp_path / "id_map.json"))
    alice = ids.get("wxid_alice")
    bob = ids.get("wxid_bob")
    assert alice != bob
    assert len(ids) == 2


def test_duplicate_ids_in_file_are_repaired(tmp_path, caplog):
    """手改出重复 ID 时，两个人不能共用一个身份。"""
    path = tmp_path / "id_map.json"
    path.write_text(
        json.dumps({"version": 1, "ids": {"wxid_alice": 42, "wxid_bob": 42}}), encoding="utf-8"
    )
    ids = ContactIds(str(path))
    alice = ids.get("wxid_alice")
    bob = ids.get("wxid_bob")
    assert alice == 42
    assert bob != 42
    # 修复结果已落盘，重新打开不会再看到撞号
    again = ContactIds(str(path))
    assert again.get("wxid_alice") == 42
    assert again.get("wxid_bob") == bob


def test_invalid_entries_are_dropped(tmp_path):
    path = tmp_path / "id_map.json"
    path.write_text(
        json.dumps({"version": 1, "ids": {"wxid_ok": 7, "wxid_bad": "not-an-int"}}),
        encoding="utf-8",
    )
    ids = ContactIds(str(path))
    assert ids.get("wxid_ok") == 7
    assert ids.handle(7) == "wxid_ok"
    assert ids.get("wxid_bad") != "not-an-int"


def test_corrupt_file_does_not_crash_startup(tmp_path):
    path = tmp_path / "id_map.json"
    path.write_text("{not json", encoding="utf-8")
    ids = ContactIds(str(path))
    assert ID_MIN <= ids.get("wxid_alice") <= ID_MAX


def test_empty_handle_is_rejected(tmp_path):
    ids = ContactIds(str(tmp_path / "id_map.json"))
    with pytest.raises(ValueError):
        ids.get("")


def test_resolve_handle_accepts_both_shapes(isolated_ids):
    """客户端可以给整数 ID，也可以直接给微信标识。"""
    oid = isolated_ids.contact_id("wxid_zhangsan")
    assert isolated_ids.resolve_handle(oid) == "wxid_zhangsan"
    assert isolated_ids.resolve_handle(str(oid)) == "wxid_zhangsan"
    assert isolated_ids.resolve_handle("wxid_zhangsan") == "wxid_zhangsan"
    # 没见过的标识原样返回：还没打过照面的好友也能按 wxid 发消息
    assert isolated_ids.resolve_handle("wxid_never_seen") == "wxid_never_seen"


def test_resolve_handle_rejects_unknown_id(isolated_ids):
    """没分配过的整数 ID 解析不出来：调用方要如实报错，不能拿这个数字去微信里搜。"""
    free = next(n for n in range(1, 5000) if isolated_ids.handle_of(n) is None)
    assert isolated_ids.resolve_handle(free) is None
    assert isolated_ids.resolve_handle(str(free)) is None


def test_resolve_handle_prefers_known_numeric_handle(isolated_ids):
    """微信号可以全是数字：表里已有的标识优先于同名的整数 ID。"""
    isolated_ids.contact_id("12345")
    assert isolated_ids.resolve_handle("12345") == "12345"


def test_resolve_handle_rejects_bad_shapes(isolated_ids):
    for value in (None, True, "", "   ", [], 0):
        assert isolated_ids.resolve_handle(value) is None


def test_find_contact_id_does_not_allocate(isolated_ids):
    assert isolated_ids.find_contact_id("wxid_nobody") is None
    assert isolated_ids.contact_ids().items() == {}


def test_message_id_ensure_is_idempotent(tmp_path):
    ids = MessageIds(str(tmp_path / "msg.db"))
    try:
        first = ids.ensure("123@chatroom", 1001)
        second = ids.ensure("123@chatroom", 1001)
        assert first == second
        assert 0 < first < 2**31

        other = ids.ensure("123@chatroom", 1002)
        assert other != first

        # 不同会话可以用同一个本地行号，得到不同 message_id
        other_talker = ids.ensure("wxid_bob", 1001)
        assert other_talker not in (first, other)
    finally:
        ids.close()


def test_message_id_lookup_round_trip(tmp_path):
    ids = MessageIds(str(tmp_path / "msg.db"))
    try:
        mid = ids.ensure("123@chatroom", 55, server_id="srv-1", outgoing=False)
        row = ids.lookup(mid)
        assert row is not None
        assert row["talker"] == "123@chatroom"
        assert row["local_id"] == 55
        assert row["server_id"] == "srv-1"
        assert row["outgoing"] is False
        assert ids.lookup(999999) is None
    finally:
        ids.close()


def test_message_id_allocate_for_outgoing(tmp_path):
    ids = MessageIds(str(tmp_path / "msg.db"))
    try:
        mid = ids.allocate("wxid_bob")
        row = ids.lookup(mid)
        assert row is not None
        assert row["local_id"] is None
        assert row["outgoing"] is True
        assert len(ids) == 1
    finally:
        ids.close()


def test_message_ids_survive_reopen(tmp_path):
    path = str(tmp_path / "msg.db")
    ids = MessageIds(path)
    mid = ids.ensure("wxid_bob", 7)
    ids.close()

    again = MessageIds(path)
    try:
        assert again.ensure("wxid_bob", 7) == mid
    finally:
        again.close()


def test_message_ids_reject_bad_input(tmp_path):
    ids = MessageIds(str(tmp_path / "msg.db"))
    try:
        with pytest.raises(ValueError):
            ids.ensure("", 1)
        with pytest.raises(ValueError):
            ids.ensure("wxid_bob", "1")
        with pytest.raises(ValueError):
            ids.allocate("")
    finally:
        ids.close()


def test_outgoing_ids_bind_by_unique_text_not_order(tmp_path):
    """回读顺序与发送顺序不必相同，同文多候选不得按先后分配。"""
    ids = MessageIds(str(tmp_path / "msg.db"))
    try:
        now = time.time()
        first = ids.allocate("wxid_bob", text="甲")
        second = ids.allocate("wxid_bob", text="乙")
        assert ids.bind_pending_outgoing("wxid_bob", "srv-2", now) is None
        assert ids.bind_pending_outgoing("wxid_bob", "srv-2", now, text="乙") == second
        assert ids.bind_pending_outgoing("wxid_bob", "srv-1", now, text="甲") == first
        assert ids.message_by_server("srv-1") == first
        assert ids.message_by_server("srv-2") == second
        assert ids.bind_pending_outgoing("wxid_bob", "srv-3", now, text="乙") is None
        assert ids.bind_pending_outgoing("wxid_alice", "srv-1", now, text="甲") is None
        ids.allocate("wxid_bob", text="同文")
        ids.allocate("wxid_bob", text="同文")
        assert ids.bind_pending_outgoing("wxid_bob", "srv-4", now, text="同文") is None
    finally:
        ids.close()


def test_stale_or_foreign_ids_are_not_bound(tmp_path):
    """隔得太远的、收件消息的号、坏参数，都不吃绑定。"""
    ids = MessageIds(str(tmp_path / "msg.db"))
    try:
        stale = ids.allocate("wxid_bob", text="甲")
        # 本地库回读到的这条与发出时刻差了整整一天：不认领，免得绑到别的消息身上
        assert (
            ids.bind_pending_outgoing("wxid_bob", "srv-late", time.time() - 86400, text="甲")
            is None
        )
        assert ids.lookup(stale)["server_id"] == ""
        # 刚刚发出的那条还在，按它自己的时刻就绑得上
        assert ids.bind_pending_outgoing("wxid_bob", "srv-now", time.time(), text="甲") == stale

        incoming = ids.ensure("wxid_bob", 9, server_id="srv-in", outgoing=False)
        assert ids.bind_pending_outgoing("wxid_bob", "srv-x", time.time()) is None
        assert ids.lookup(incoming)["server_id"] == "srv-in"

        assert ids.bind_pending_outgoing("", "srv-y", time.time()) is None
        assert ids.bind_pending_outgoing("wxid_bob", "", time.time()) is None
        assert ids.bind_pending_outgoing("wxid_bob", "srv-z", 0.0) is None
    finally:
        ids.close()


def test_module_level_bind_takes_the_send_time(isolated_ids):
    """桥接按位置传发出时刻：模块级包装的参数要与 MessageIds 同名同序。"""
    mid = isolated_ids.allocate_message_id("wxid_bob", text="你好")
    assert isolated_ids.bind_pending_outgoing("wxid_bob", "srv-1", time.time(), text="你好") == mid
    assert isolated_ids.message_by_server("srv-1") == mid


def test_legacy_rows_and_old_history_cursors_survive_reopen(tmp_path):
    path = str(tmp_path / "legacy.db")
    now = time.time()
    legacy = [(1, "room", None, "", 1, now), (2, "room", None, "old", 1, now)]
    db = sqlite3.connect(path)
    try:
        with db:
            db.execute(
                "CREATE TABLE msg_ids (message_id INTEGER PRIMARY KEY AUTOINCREMENT, talker TEXT, local_id INTEGER, server_id TEXT, outgoing INTEGER, created REAL)"
            )
            db.executemany("INSERT INTO msg_ids VALUES (?, ?, ?, ?, ?, ?)", legacy)
        ids = MessageIds(path)
        try:
            assert ids.bind_pending_outgoing("room", "new", now, text="甲") is None
            assert ids.message_by_server("old") == 2
            original = ids.ensure("room", 31, outgoing=True, history=True, server_id="new")
            sent = ids.allocate("room", text="甲")
        finally:
            ids.close()
        ids = MessageIds(path)
        try:
            assert ids.bind_pending_outgoing("room", "new", now, text="甲") == sent
            assert ids.ensure("room", 31, outgoing=True, history=True, server_id="new") == sent
        finally:
            ids.close()
        ids = MessageIds(path)
        try:
            assert ids.lookup(original)["local_id"] == ids.lookup(sent)["local_id"] == 31
            assert ids.ensure("room", 31, history=True) == sent
            assert ids.message_by_server("new", talker="another") is None
            assert (
                db.execute(
                    "SELECT * FROM msg_ids WHERE message_id <= 2 ORDER BY message_id"
                ).fetchall()
                == legacy
            )
        finally:
            ids.close()
    finally:
        db.close()


def test_early_readback_requires_one_confirmed_action_and_one_server_id(isolated_ids):
    ids = isolated_ids.message_ids()
    now = time.time()
    prior = ids.allocate("room", text="未确认")
    with ids.sending("room", ["未确认"]):
        assert ids.bind_pending_outgoing("room", "new", now, text="未确认") is None
    assert ids.lookup(prior)["server_id"] == ""
    with ids.sending("room", ["相同"]) as confirmed:
        for server in ("s1", "s2"):
            assert ids.bind_pending_outgoing("room", server, now, text="相同") is None
        mid = ids.allocate("room", text="相同")
        confirmed.add(mid)
    assert ids.lookup(mid)["server_id"] == ""
    assert ids.bind_pending_outgoing("room", "s1", now, text="相同") is None


def test_repeated_readback_of_bound_send_does_not_poison_new_window(tmp_path):
    path = str(tmp_path / "bound.db")
    ids = MessageIds(path)
    now = time.time()
    try:
        first = ids.allocate("room", text="同文")
        assert ids.bind_pending_outgoing("room", "s1", now, text="同文") == first
    finally:
        ids.close()
    ids = MessageIds(path)
    try:
        with ids.sending("room", ["同文"]) as confirmed:
            for server in ("s1", "s2", "s2"):
                assert ids.bind_pending_outgoing("room", server, now, text="同文") is None
            second = ids.allocate("room", text="同文")
            confirmed.add(second)
        assert ids.message_by_server("s1") == first
        assert ids.message_by_server("s2") == second
    finally:
        ids.close()


@pytest.mark.parametrize("earlier", [True, False])
def test_unconfirmed_text_excludes_replay_across_reopen(tmp_path, earlier):
    path = str(tmp_path / "uncertain.db")
    ids = MessageIds(path)
    now = time.time()
    try:
        if earlier:
            sent = ids.allocate("room", text="同文")
        with ids.sending("room", ["同文"]):
            assert ids.bind_pending_outgoing("room", "uncertain", now, text="同文") is None
        if not earlier:
            sent = ids.allocate("room", text="同文")
    finally:
        ids.close()
    ids = MessageIds(path)
    try:
        assert ids.bind_pending_outgoing("room", "uncertain", now, text="同文") is None
        assert ids.lookup(sent)["server_id"] == ""
        other = ids.allocate("other", text="同文")
        assert ids.bind_pending_outgoing("other", "different", now, text="同文") == other
    finally:
        ids.close()


def test_overlapping_text_attempts_only_exclude_matching_time_and_body(isolated_ids, monkeypatch):
    ids = isolated_ids.message_ids()
    start = time.time()
    with ids.sending("room", ["同文", "另一条"]) as outer:
        with ids.sending("room", ["同文"]):
            assert ids.bind_pending_outgoing("room", "early", start, text="同文") is None
        other = ids.allocate("room", text="另一条")
        outer.update([ids.allocate("room", text="同文"), other])
    assert ids.bind_pending_outgoing("room", "early", start, text="同文") is None
    assert ids.bind_pending_outgoing("room", "different", start, text="另一条") == other

    later = start + 300
    monkeypatch.setattr(isolated_ids.time, "time", lambda: later)
    with ids.sending("room", ["同文"]) as confirmed:
        fresh = ids.allocate("room", text="同文")
        confirmed.add(fresh)
    assert ids.bind_pending_outgoing("room", "late", later, text="同文") == fresh
    assert ids.bind_pending_outgoing("room", "early", start, text="同文") is None
