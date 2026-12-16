"""网络组：OneBot 入口运行态、实时日志缓冲、消息统计。

入口状态问 ``ob_network``，日志与本次运行的发送统计读 ``runtime.events``，
收件与已存档事件统计读 ``ob_store``。
"""

import time

from fastapi import APIRouter

from ... import ob_ids, ob_store
from ...ob_network import manager as ob_networks
from ...runtime import events

router = APIRouter()

ROUTES: dict[str, dict[str, str]] = {
    "/api/networks": {"GET": "call"},
    "/api/logs": {"GET": "call"},
    "/api/stats": {"GET": "call"},
}


@router.get("/api/networks")
def api_networks():
    """各个 OneBot 网络入口的运行态。"""
    return {"networks": ob_networks().status()}


@router.get("/api/logs")
def api_logs(limit: int = 200):
    limit = max(1, min(limit, 500))
    return {"logs": events.EVENTS.logs_copy()[-limit:]}


@router.get("/api/stats")
def api_stats():
    """仪表盘统计：今日条数、最近 24 小时曲线、活跃会话。

    发件另有存档，计入今日已存档事件。发送柱只读本进程的计数缓冲，
    与累计发送数一起在进程重启时归零。
    """
    now = time.time()
    hours = events.stats_hours(now)
    outbound = events.EVENTS.hourly_sent(hours)
    local = time.localtime(now)
    today_start = int(time.mktime((local.tm_year, local.tm_mon, local.tm_mday, 0, 0, 0, 0, 0, -1)))
    store = ob_store.message_store()

    counts = store.counts_since(today_start)

    inbound = store.hourly_messages(hours)
    hourly = [
        {
            "start": start,
            "end": start + hours.step,
            "hour": time.strftime("%H", time.localtime(start)),
            "in": inbound.get(start, 0),
            "out": outbound.get(start, 0),
        }
        for start in hours
    ]

    top_contacts = []
    for item in store.active_chats_since(hours.start, limit=10):
        oid = int(item.get("id") or 0)
        name = str(item.get("name") or "") or ob_ids.lookup_name(oid) or str(oid)
        top_contacts.append({"contact": name, "count": int(item.get("count") or 0)})

    return {
        "today": {"recv": int(counts["messages"]), "pushed": int(counts["events"])},
        "hourly": hourly,
        "top_contacts": top_contacts,
    }
