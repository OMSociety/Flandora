"""今日条数与接收柱读存档；发件另有存档，发送柱只读本进程的计数缓冲。"""

import os
import sys
import time
from datetime import datetime

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from flandora import ob_ids, ob_store  # noqa: E402
from flandora.runtime import events  # noqa: E402
from flandora.webui.api import network as network_api  # noqa: E402


def _message(mid: int, when: float, *, group: int = 0, group_name: str = "测试群") -> dict:
    return {
        "time": int(when),
        "post_type": "message",
        "message_type": "group" if group else "private",
        "message_id": mid,
        "user_id": 7,
        "group_id": group,
        "group_name": group_name if group else "",
        "raw_message": "你好",
        "message": [{"type": "text", "data": {"text": "你好"}}],
        "sender": {"user_id": 7, "nickname": "张三"},
    }


@pytest.fixture(autouse=True)
def clock(monkeypatch, isolated_store):
    monkeypatch.setattr(events, "EVENTS", events.EventBus())
    midnight = int(datetime(2026, 12, 16).timestamp())
    now = midnight + 12 * 3600 + 30 * 60
    monkeypatch.setattr(time, "time", lambda: now)
    return midnight


@pytest.mark.parametrize("elapsed, expected", [(12 * 3600, 3), (23 * 3600 + 59 * 60 + 30, 2)])
def test_today_and_hourly_come_from_the_archive(clock, monkeypatch, elapsed, expected):
    midnight = clock
    monkeypatch.setattr(time, "time", lambda: midnight + elapsed)
    store = ob_store.message_store()
    store.save_event(_message(1, midnight + 60, group=1001))
    store.save_event(_message(2, midnight + 120))
    store.save_event({"message_id": 3, "time": midnight + 180, "post_type": "notice"})
    store.save_event(_message(4, midnight - 60))  # 昨天那条不算今日

    data = network_api.api_stats()

    assert data["today"] == {"recv": 2, "pushed": 3}
    assert len(data["hourly"]) == 24
    # 23:59:30 查询时，昨天 23:59:00 的收件已过期。
    assert sum(b["in"] for b in data["hourly"]) == expected
    assert sum(c["count"] for c in data["top_contacts"]) == expected
    assert [c["contact"] for c in data["top_contacts"]] == ["张三", "测试群"]


def test_top_contacts_fall_back_to_the_name_index(isolated_ids):
    """存档里没写名字时，用 ID 去名字索引里问一次。"""
    store = ob_store.message_store()
    store.save_event(_message(1, time.time() - 60, group=1001, group_name=""))
    ob_ids.remember_name(1001, "测试群")

    data = network_api.api_stats()

    assert data["top_contacts"][0]["contact"] == "测试群"


def test_hourly_outbound_only_covers_this_run(monkeypatch):
    sent = _message(1, time.time() - 60)
    sent["post_type"] = "message_sent"
    ob_store.message_store().save_event(sent)
    events.record_outbound("张三", "private", "在的")
    data = network_api.api_stats()
    assert sum(b["out"] for b in data["hourly"]) == 1
    assert data["today"] == {"recv": 0, "pushed": 1}
    monkeypatch.setattr(events, "EVENTS", events.EventBus())
    assert sum(b["out"] for b in network_api.api_stats()["hourly"]) == 0


def _record_both(mid, when):
    ob_store.message_store().save_event(_message(mid, when))
    events.EVENTS.publish({"type": "msg", "dir": "out", "ts": when})


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("today", [False, True])
def test_same_clock_hour_on_different_dates(monkeypatch, reverse, today):
    now = time.time()
    times = [now - 86400 + 15 * 60]  # 昨天 12:45
    if today:
        times.extend([now - 20 * 60, now - 15 * 60])  # 今天 12:10 和 12:15
    if reverse:
        times.reverse()
        store = ob_store.message_store()
        original = store.hourly_messages
        monkeypatch.setattr(
            store, "hourly_messages", lambda hours: dict(reversed(original(hours).items()))
        )
    for mid, when in enumerate(times, 1):
        _record_both(mid, when)
    hourly = network_api.api_stats()["hourly"]
    for direction in ("in", "out"):
        assert [b[direction] for b in hourly] == [1] + [0] * 22 + [2 if today else 0]


def test_hourly_intervals_include_current_second_and_exclude_expired_and_future():
    now = int(time.time())
    start = now + 1 - 86400
    for mid, when in enumerate([start - 1, start, start + 3599, start + 3600, now, now + 1], 1):
        _record_both(mid, when)
    hourly = network_api.api_stats()["hourly"]
    assert [b["start"] for b in hourly] == list(range(start, now + 1, 3600))
    assert all(b["end"] - b["start"] == 3600 for b in hourly)
    for direction in ("in", "out"):
        assert [b[direction] for b in hourly] == [2, 1] + [0] * 21 + [1]


def test_outbound_survives_message_buffer_turnover_but_expires_by_time(monkeypatch):
    now = time.time()
    for _ in range(5):
        events.record_outbound("张三", "private", "在的")
    before = network_api.api_stats()["hourly"]
    for _ in range(300):
        events.record_inbound("张三", "张三", "private", "你好")
    assert before[-1]["out"] == 5
    assert network_api.api_stats()["hourly"] == before
    monkeypatch.setattr(time, "time", lambda: now + 86400)
    assert sum(b["out"] for b in network_api.api_stats()["hourly"]) == 0
    assert events.EVENTS.counters_copy()["sent"] == 5


def test_burst_and_batched_sends_share_timed_counts_without_panel_reads(monkeypatch):
    now = time.time()
    for _ in range(301):
        events.record_outbound("张三", "private", "在的")
    events.bump("sent", 4)
    assert network_api.api_stats()["hourly"][-1]["out"] == 305

    monkeypatch.setattr(time, "time", lambda: now + 86400)
    events.record_outbound("张三", "private", "在的")
    assert events.EVENTS.counters_copy()["sent"] == 306
    assert dict(events.EVENTS._sent) == {now + 86400: 1}
    assert sum(b["out"] for b in network_api.api_stats()["hourly"]) == 1
