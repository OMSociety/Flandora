"""本地库收件的轮询逻辑：新会话出现时既不丢刚到的消息，也不重放历史。

真实的 ``WxLocalSource`` 读的是解密后的微信 SQLite；这里用一个内存替身把
「会话列表 + 每个会话的消息 + 显示名」喂进去，只验游标与展示名的处理。
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from flandora import wx_source
from flandora.wx_source import PRIME_LIMIT, WxLocalSource


class _StubStore:
    """替身：会话、消息、显示名都由测试预置，``refresh()`` 只计数。"""

    def __init__(self, sessions=(), messages=None, names=None):
        self._sessions = [dict(s) for s in sessions]
        self._messages = {k: list(v) for k, v in (messages or {}).items()}
        self._names = dict(names or {})
        self.refreshed = 0
        self.image_key = b""
        self.image_xor_key = -1

    def image_ready(self):
        return bool(self.image_key)

    # ---- WxLocalSource 用到的那几个方法 ----
    def refresh(self):
        self.refreshed += 1

    def sessions(self):
        return [dict(s) for s in self._sessions]

    def messages(self, username, after_local_id=0, limit=50):
        rows = [m for m in self._messages.get(username, []) if m["local_id"] > after_local_id]
        return [dict(m) for m in rows[:limit]]

    def recent_messages(self, username, limit=20):
        rows = self._messages.get(username, [])
        return [dict(m) for m in rows[-limit:]]

    def display_names(self):
        return dict(self._names)

    # ---- 测试用的写入口 ----
    def add_session(self, username, last_local_id, is_group=False):
        self._sessions.append(
            {"username": username, "is_group": is_group, "last_local_id": last_local_id}
        )

    def add_message(self, username, local_id, create_time, text, outgoing=False, server_id=""):
        self._messages.setdefault(username, []).append(
            {
                "local_id": local_id,
                "server_id": server_id,
                "local_type": 1,
                "create_time": create_time,
                "sender": "wxid_other",
                "kind": "text",
                "text": text,
                "outgoing": outgoing,
            }
        )

    def remember(self, username, name):
        self._names[username] = name


def _source(store, backfill_seconds=0, on_outgoing=None):
    src = WxLocalSource(store, backfill_seconds=backfill_seconds, on_outgoing=on_outgoing)
    src.started_at = int(time.time())
    return src


def test_existing_session_pushes_each_message_once():
    """常规路径：启动前的那条算历史，之后进来的每条只推一次。"""
    store = _StubStore([{"username": "wxid_a", "is_group": False, "last_local_id": 1}])
    store.add_message("wxid_a", 1, int(time.time()) - 5, "启动前的消息")
    src = _source(store)
    src.prime()
    assert src.poll() == []

    store.add_message("wxid_a", 2, int(time.time()), "进来一条")
    assert [m["content"] for m in src.poll()] == ["进来一条"]
    assert src.poll() == []


def test_new_session_keeps_the_message_that_made_it_appear():
    """跑起来之后才出现的会话：让它现身的那条消息要推出去。"""
    store = _StubStore()
    src = _source(store)
    src.prime()
    assert src.poll() == []

    store.add_session("wxid_new", 1)
    store.add_message("wxid_new", 1, int(time.time()), "你好呀")
    out = src.poll()
    assert [m["content"] for m in out] == ["你好呀"]
    assert out[0]["sessionId"] == "wxid_new"


def test_new_session_does_not_replay_history():
    """旧会话以新面孔出现（本地库重建、会话被删又恢复）：历史照旧不重放。"""
    store = _StubStore()
    src = _source(store)
    src.prime()

    old = src.started_at - 3600
    store.add_session("wxid_old", 3)
    for local_id in (1, 2, 3):
        store.add_message("wxid_old", local_id, old, f"旧消息{local_id}")
    assert src.poll() == []

    store.add_message("wxid_old", 4, int(time.time()), "新消息")
    assert [m["content"] for m in src.poll()] == ["新消息"]


def test_new_session_with_long_history_does_not_replay_it():
    """存量比一次回看的条数还多时，也不从头重放。"""
    store = _StubStore()
    src = _source(store)
    src.prime()

    old = src.started_at - 7200
    total = PRIME_LIMIT + 10
    store.add_session("wxid_big", total)
    for local_id in range(1, total + 1):
        store.add_message("wxid_big", local_id, old, f"旧消息{local_id}")
    assert src.poll() == []

    store.add_message("wxid_big", total + 1, int(time.time()), "新消息")
    assert [m["content"] for m in src.poll()] == ["新消息"]


def test_new_session_honours_the_backfill_window():
    """开了回填时，新会话也按同一个窗口把窗口内的消息补上。"""
    store = _StubStore()
    src = WxLocalSource(store, backfill_seconds=600)
    src.prime()

    now = int(time.time())
    store.add_session("wxid_new", 2)
    store.add_message("wxid_new", 1, now - 120, "窗口内的旧消息")
    store.add_message("wxid_new", 2, now - 1, "刚到的消息")
    assert [m["content"] for m in src.poll()] == ["窗口内的旧消息", "刚到的消息"]


def test_existing_session_backfill_reads_the_tail_of_a_big_session():
    """开了回填的存量大会话：窗口内的消息在末尾，回填要从尾部取，不能从头取。"""
    now = int(time.time())
    store = _StubStore()
    src = WxLocalSource(store, backfill_seconds=600)
    src.started_at = now

    total = PRIME_LIMIT + 50
    store.add_session("wxid_big", total)
    for local_id in range(1, total + 1):
        store.add_message("wxid_big", local_id, now - 86400, f"旧{local_id}")
    store._messages["wxid_big"][-2]["create_time"] = now - 4
    store._messages["wxid_big"][-1]["create_time"] = now - 5

    src.prime()
    assert [m["content"] for m in src.poll()] == [f"旧{total - 1}", f"旧{total}"]


def test_image_key_saved_after_start_is_adopted_without_restart():
    """桥接先起、向导后写盘：下一轮轮询就该接上新密钥，不必重启桥接。"""
    store = _StubStore()
    answers = [(b"", -1), (b"k" * 16, 0x87)]
    src = WxLocalSource(store, image_key_watch=lambda: answers.pop(0))
    src.prime()

    src.poll()
    assert store.image_ready() is False

    src.poll()
    assert store.image_key == b"k" * 16
    assert store.image_xor_key == 0x87
    assert store.image_ready() is True


def test_image_key_watch_is_not_consulted_once_ready():
    """密钥已就绪时不再读文件，避免每轮都碰磁盘。"""
    store = _StubStore()
    store.image_key = b"already-ready"
    seen = []
    src = WxLocalSource(store, image_key_watch=lambda: seen.append(1) or (b"new", 1))
    src.prime()
    src.poll()
    assert seen == []


def test_self_sent_messages_are_reported_not_pushed():
    """自己发出的消息不推送（防自回环），但要把服务端号交给上层绑号。"""
    store = _StubStore([{"username": "wxid_a", "is_group": False, "last_local_id": 0}])
    seen = []
    src = _source(store, on_outgoing=lambda *args: seen.append(args))
    src.prime()

    now = int(time.time())
    store.add_message("wxid_a", 1, now, "我发的", outgoing=True, server_id="srv-1")
    assert src.poll() == []
    assert seen == [("wxid_a", "srv-1", float(now), "我发的")]

    # 本地库还没回读到服务端号的行：只跳推送，不报空号
    store.add_message("wxid_a", 2, now, "还没回读到", outgoing=True)
    assert src.poll() == []
    assert seen == [("wxid_a", "srv-1", float(now), "我发的")]

    # 绑号抛异常不该挡住收件
    def boom(talker, sid, when, text):
        raise RuntimeError("bind failed")

    src.on_outgoing = boom
    store.add_message("wxid_a", 3, now, "又一条", outgoing=True, server_id="srv-2")
    assert src.poll() == []
    store.add_message("wxid_a", 4, now, "收到一条", server_id="srv-3")
    assert [m["content"] for m in src.poll()] == ["收到一条"]
    assert seen == [("wxid_a", "srv-1", float(now), "我发的")]


@pytest.mark.parametrize("kind", ["file", "image", None])
def test_outgoing_placeholder_never_used_to_match_sent_text(kind):
    seen = []
    src = _source(_StubStore(), on_outgoing=lambda *args: seen.append(args))
    src._report_outgoing(
        "peer", {"server_id": "sid", "create_time": 5, "kind": kind, "text": "[图片]"}
    )
    assert seen == [("peer", "sid", 5, "")]


def test_new_session_refreshes_display_names():
    """新会话的显示名要现取一次：启动时那份名单里还没有它。"""
    store = _StubStore(names={"wxid_a": "老朋友"})
    src = _source(store)
    src.prime()

    store.add_session("wxid_new", 1)
    store.add_message("wxid_new", 1, int(time.time()), "在吗")
    store.remember("wxid_new", "新朋友")
    assert [m["sourceName"] for m in src.poll()] == ["新朋友"]


def test_startup_reports_already_sent_messages():
    """重启前发出的消息轮询看不到，启动时按会话尾部补报一次，服务端号才绑得上。"""
    store = _StubStore([{"username": "wxid_a", "is_group": False, "last_local_id": 2}])
    now = int(time.time())
    store.add_message("wxid_a", 1, now - 60, "重启前发的", outgoing=True, server_id="srv-old")
    store.add_message("wxid_a", 2, now - 30, "重启前收到的", server_id="srv-in")
    seen = []
    src = _source(store, on_outgoing=lambda *args: seen.append(args))
    src.prime()

    assert seen == [("wxid_a", "srv-old", float(now - 60), "重启前发的")]
    # 补报不改变收件：启动前的那条照旧算历史，不重放
    assert src.poll() == []


def test_poll_refreshes_the_store_every_round():
    """每轮都过一遍库：折叠群的会话进度会滞后，不能拿它当「有没有新消息」的判据。

    库这边靠文件 mtime 跳过没动过的解密，所以每轮调用不等于每轮解密。
    """
    store = _StubStore([{"username": "wxid_a", "is_group": False, "last_local_id": 3}])
    src = _source(store)
    src.prime()
    src.cursors["wxid_a"] = 3

    src.poll()
    src.poll()
    assert store.refreshed == 2


def test_official_sessions_are_skipped_by_default():
    """微信团队、服务通知、公众号会自动回话，默认不推给客户端。"""
    store = _StubStore()
    for username in ("weixin", "notifymessage", "gh_3dfda90e39d6"):
        store.add_session(username, 0)
        store.add_message(username, 1, int(time.time()), "自动回复")
    store.add_session("wxid_a", 1)
    src = _source(store)
    src.prime()

    assert src.poll() == []
    assert "weixin" not in src.cursors


def test_official_sessions_can_be_kept():
    """关掉忽略后，官方会话的消息照常上报。"""
    store = _StubStore()
    store.add_session("weixin", 0)
    store.add_message("weixin", 1, int(time.time()), "欢迎使用微信")
    src = WxLocalSource(store, ignore_official=False)
    src.started_at = int(time.time())
    src.prime()

    assert [m["content"] for m in src.poll()] == ["欢迎使用微信"]


def test_file_transfer_helper_is_not_an_official_chat():
    """文件传输助手不会自动回话，照常上报。"""
    store = _StubStore()
    store.add_session("filehelper", 0)
    store.add_message("filehelper", 1, int(time.time()), "备忘")
    src = _source(store)
    src.prime()

    assert [m["content"] for m in src.poll()] == ["备忘"]


def test_offline_catch_up_messages_are_not_pushed():
    """重新登录后离线消息一次性写进库：发送时间早于闸线的不推，游标照常前进。"""
    now = int(time.time())
    store = _StubStore([{"username": "wxid_a", "is_group": False, "last_local_id": 0}])
    src = WxLocalSource(store, stale_seconds=600)
    src.started_at = now
    src.prime()

    store.add_message("wxid_a", 1, now - 7200, "两小时前的")
    store.add_message("wxid_a", 2, now - 700, "十几分钟前的")
    store.add_message("wxid_a", 3, now - 30, "刚发的")
    assert [m["content"] for m in src.poll()] == ["刚发的"]
    assert src.cursors["wxid_a"] == 3
    assert src.poll() == []


def test_stale_gate_off_by_default_and_with_zero():
    """stale_seconds 为 0 时不按年龄过滤。"""
    now = int(time.time())
    store = _StubStore([{"username": "wxid_a", "is_group": False, "last_local_id": 0}])
    src = WxLocalSource(store, stale_seconds=0)
    src.started_at = now
    src.prime()

    store.add_message("wxid_a", 1, now - 7200, "老消息")
    assert [m["content"] for m in src.poll()] == ["老消息"]


def test_stale_gate_never_stricter_than_backfill_window():
    """回填窗口比闸线大时以窗口为准，窗口内的消息不被自己挡掉。"""
    src = WxLocalSource(_StubStore(), backfill_seconds=3600, stale_seconds=600)
    assert src.stale_seconds == 3600
    assert WxLocalSource(_StubStore(), backfill_seconds=3600).stale_seconds == 0


def test_stale_gate_does_not_hide_own_outgoing_binding():
    """自己发出的老消息照常交给上层绑号，只是不推送。"""
    now = int(time.time())
    store = _StubStore([{"username": "wxid_a", "is_group": False, "last_local_id": 0}])
    seen = []
    src = WxLocalSource(
        store,
        stale_seconds=600,
        on_outgoing=lambda talker, sid, when, text: seen.append(sid),
    )
    src.started_at = now
    src.prime()

    store.add_message("wxid_a", 1, now - 7200, "我很早发的", outgoing=True, server_id="srv-x")
    assert src.poll() == []
    assert seen == ["srv-x"]


@pytest.mark.parametrize("error", [OSError, wx_source.WxStoreError])
def test_poll_commits_only_returned_batches(error, monkeypatch):
    store = _StubStore()
    for chat in ("a", "b"):
        store.add_session(chat, 0)
    sent = []
    src = _source(store, on_outgoing=lambda *args: sent.append(args[1]))
    src.prime()
    store.add_message("a", 1, src.started_at, "自己发出", outgoing=True, server_id="out")
    for i in range(2, 403):
        store.add_message("a", i, src.started_at, str(i))
    read = store.messages

    def faulty(username, *args, **kwargs):
        if username == "b":
            raise error("本轮读取失败")
        return read(username, *args, **kwargs)

    monkeypatch.setattr(store, "messages", faulty)
    if error is OSError:
        with pytest.raises(error):
            src.poll()
        assert src.cursors["a"] == 0 and not sent
        rows = []
    else:
        rows = src.poll()
        assert len(rows) == wx_source.MAX_BATCH - 1
    monkeypatch.setattr(store, "messages", read)
    for _ in range(4):
        rows.extend(src.poll())
    assert [r["localId"] for r in rows] == list(range(2, 403))
    assert sent == ["out"]


def test_boundary_failure_retries_the_original_window(monkeypatch):
    now = 10000
    monkeypatch.setattr(wx_source, "time", SimpleNamespace(time=lambda: now))
    store = _StubStore()
    store.add_session("a", 0)
    src = _source(store, backfill_seconds=600)
    src.prime()
    store.add_session("b", 2)
    store.add_message("a", 1, now, "a1")
    store.add_message("b", 1, now - 601, "历史")
    store.add_message("b", 2, now - 600, "b1")
    read = store.messages

    def faulty(username, *args, **kwargs):
        if username == "b":
            raise wx_source.WxStoreError("分界读取失败")
        return read(username, *args, **kwargs)

    monkeypatch.setattr(store, "messages", faulty)
    assert [row["content"] for row in src.poll()] == ["a1"]
    assert "b" not in src.cursors
    monkeypatch.setattr(store, "messages", read)
    now += 10
    store.add_message("b", 3, now, "b2")
    assert [row["content"] for row in src.poll()] == ["b1", "b2"]
    assert src.poll() == []


@pytest.mark.parametrize("existing", [True, False])
def test_backfill_checks_time_per_row_across_batches(existing, monkeypatch):
    now = 10000
    monkeypatch.setattr(wx_source, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(wx_source, "MAX_BATCH", 1)
    store = _StubStore()
    src = _source(store, backfill_seconds=600)
    if not existing:
        src.prime()
    store.add_session("a", 3)
    for i, ts in enumerate((9999, 9000, 9400), 1):
        store.add_message("a", i, ts, str(i))
    if existing:
        src.prime()
    rows = src.poll()
    now += 10
    # 初始化之后的新行不再受回填分界约束；本用例未开年龄闸。
    store.add_message("a", 4, 9000, "4")
    for _ in range(4):
        rows.extend(src.poll())
    assert [row["localId"] for row in rows] == [1, 3, 4]
