# flandora-sdk

Flandora 的 Python 客户端：把桥接当成 OneBot v11 协议端来用，省掉手写 WebSocket 与 echo 关联。

```powershell
# 在本仓库里
python -m pip install -e sdk\python
```

## 三条连接方式

| 客户端 | 走什么 | 适合 |
| --- | --- | --- |
| `FlandoraHttp` | `ob_networks` 里的 `http_server` | 一问一答的脚本、定时任务 |
| `FlandoraWS` | 主动连接桥接监听的 `ws_server`（正向） | 要收事件的常驻程序、多线程调用 |
| `AsyncFlandoraWS` | 主动连接 `ws_server`，asyncio 版 | 同一事件循环内并发调用 |

反向 WebSocket 由机器人框架监听，桥接通过 [`ws_client` 入口](../../docs/config.md#网络入口)主动连接它。SDK 不提供反向监听服务。

```python
from flandora_sdk import FlandoraWS, MessageChain

client = FlandoraWS("ws://127.0.0.1:7999", token="")


@client.on("message")
def handle(event):
    if event["message_type"] == "group" and event.get("is_mentioned"):
        result = client.send_group_msg(
            event["group_id"], MessageChain().at(event["user_id"]).text(" 收到")
        )
        if result.get("failed_segments"):
            print("请核对会话：", result["failed_details"])


with client:
    print(client.get_login_info())
    client.run_forever()
```

HTTP 版本：

```python
from flandora_sdk import FlandoraHttp

with FlandoraHttp("http://127.0.0.1:5700/", token="") as client:
    print(client.get_group_list())
    client.send_private_msg(123456, "定时提醒：该写日报了")
```

异步版本：

```python
import asyncio
from flandora_sdk import AsyncFlandoraWS


async def main():
    async with AsyncFlandoraWS("ws://127.0.0.1:7999") as client:
        client.on("message", lambda event: print("收到", event["raw_message"]))
        print(await client.get_login_info())
        await client.run_forever()


asyncio.run(main())
```

两个 WebSocket 客户端都在第一次调用动作或运行 `run_forever()` 时开始接收。建议先注册回调。每条连接按 `echo` 分发响应；并发调用、回调里再次调用动作和 `run_forever()` 可以共用这条连接。超时或取消后迟到的响应会被丢弃，不会当成事件。

同一连接的事件按顺序执行回调，同步版用独立线程，异步版用独立任务。动作返回时，先前的回调不一定已结束。回调抛出的普通异常记入日志；耗时工作请移出回调，尤其不要阻塞 asyncio 事件循环。

`run_forever()` 遇到正常关闭会返回，异常断线则抛 `TransportError`。同步版设置 `reconnect=True` 后，`run_forever()` 遇到对端关闭或拨号失败会每隔 `reconnect_interval` 秒重试连接，直到 `close()`；它不会重发动作。希望首次拨号也参与重试时，请直接调用 `run_forever()`，不要先用 `with` 或 `connect()` 拨号。

## 查询会话与历史

同步 HTTP 和 WebSocket 客户端使用相同的方法；`AsyncFlandoraWS` 在每次调用前加 `await`。下面的例子选取最近会话里的第一个群，查询本机同步到的群公告，并在最近三页中查找「通知」：

```python
from flandora_sdk import FlandoraHttp

with FlandoraHttp("http://127.0.0.1:5700/") as client:
    recent = client.get_recent_contact(count=20)
    group = next((c for c in recent if c["message_type"] == "group"), None)
    if group:
        gid = group["group_id"]
        print(client.call("get_group_info", group_id=gid)["announcement"])
        cursor = None
        for _ in range(3):
            page = client.get_group_msg_history(
                gid, count=20, keyword="通知", before_message_id=cursor
            )
            for msg in page["messages"]:
                print(msg["sender"]["nickname"], msg["message"])
                if msg.get("card", {}).get("app_type") == 19:
                    print(client.get_forward_msg(msg["message_id"])["messages"])
            cursor = page["next_before_message_id"]
            if cursor is None:
                break
```

私聊用 `client.get_friend_msg_history(user_id, ...)`。两种历史查询都是先取页，再按字面筛选本页文本；空页仍可能有游标，续查不能换会话。`get_forward_msg` 接受整数或字符串，SDK 把卡片消息号转成字符串发送。返回的每条记录含 `sender.nickname` 和文本段数组 `content`；不会递归展开嵌套记录。

## 错误怎么处理

```python
from flandora_sdk import ApiError, TransportError

try:
    result = client.send_group_msg(123456, "hi")
except ApiError as e:
    print("桥接报告失败，请核对会话：", e.retcode, e.message)
except TransportError as e:
    print("发送结果不明，请先核对会话，不要直接重发：", e)
else:
    if result.get("submitted_segments"):
        print("仅提交，尚无发送确认的动作数：", result["submitted_segments"])
    if result.get("failed_segments"):
        print("部分消息段未获确认或被跳过，请核对会话：", result["failed_details"])
```

`ApiError` 表示桥接明确返回动作失败，可检查 `retcode` 和 `message`。`TransportError` 表示连接失败、超时、断线或响应格式异常（例如 `retcode` 不是有效整数）。只读查询可在恢复连接后按需重试。发送超时不代表未执行；多段消息即使返回成功也可能有部分失败，先核对目标会话和失败明细，再决定是否补发个别段。

## 消息段

`text` / `at` / `at_all` / `face` / `image` / `record` / `video` / `reply` 都是返回 OneBot 段的普通函数；
`MessageChain` 把它们串起来，`str(chain)` 就是 CQ 码。反过来 `from_cq("[CQ:at,qq=42] 在吗")` 得到段数组。
转义规则与服务端一致（`&` `[` `]` `,` 四个字符），往返不丢内容。

`send_private_msg`、`send_group_msg` 和 `send_msg` 接受段数组、`MessageChain`、CQ 字符串。需要原样发送字符串时传 `auto_escape=True`，例如 `client.send_private_msg(123456, "[CQ:at,qq=42] &amp;", auto_escape=True)` 不会触发提及或解码实体。段数组与 `MessageChain` 仍按结构化消息处理。

## 批量发群

```python
from flandora_sdk import FlandoraHttp, send_group_broadcast

with FlandoraHttp("http://127.0.0.1:5700/") as client:
    results = send_group_broadcast(client, [111, 222, 333], "维护通知：今晚 23:00 重启", delay=1.0)
    for group_id, outcome in results:
        if isinstance(outcome, Exception):
            print(group_id, "发送失败或未确认，请核对会话", outcome)
        elif outcome.get("failed_segments"):
            print(group_id, "请核对会话", outcome["failed_details"])
        elif outcome.get("submitted_segments"):
            print(group_id, "有仅提交的动作，请核对会话")
        else:
            print(group_id, "客户端已发送")
```

`send_group_broadcast` 只支持 `FlandoraHttp` 和 `FlandoraWS`；传入 `AsyncFlandoraWS` 会在发送前抛 `TypeError`，请改为逐群 `await client.send_group_msg(...)`。单个群失败只会落在那一条结果里，不影响后面的群。

## 动作目录

`flandora_sdk.list_actions()` 返回动作目录（含未实现的，带 `wip` 说明原因），
`implemented_actions()` 只留已接通的。修改返回值不会影响后续查询。这份快照由 `tools/gen_sdk_catalog.py` 从
`flandora/action_catalog.py` 生成，`tests/test_sdk_catalog.py` 会核对它没过期。

## 已知边界

- 已登记但未接通的动作（群管理、撤回、拍一拍等）服务端回 `retcode=1404`，SDK 抛 `ApiError`。
- `get_msg` 查桥接存档，不保证每条微信本地历史消息都有副本；存档缺失时返回 `1406`。历史媒体只有在取件登记仍有效时才能还原为媒体段。
