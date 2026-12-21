# 客户端工具：Python SDK 与 MCP 服务

两套东西都只是「把 Flandora 当 OneBot v11 协议端来用」的封装，桥接本身不依赖它们；用不用、用什么语言写客户端都随你。

## Python SDK

`flandora-sdk` 提供同步 HTTP、同步 WebSocket 和异步 WebSocket 客户端，以及消息段构造器与 CQ 码编解码。两个 WebSocket 客户端都主动连接桥接监听的 `ws_server`。如果机器人框架负责监听，请配置[反向入口 `ws_client`](config.md#网络入口)，让桥接连到框架；SDK 不监听反向连接。源码在 [`sdk/python/`](../sdk/python)：

```powershell
python -m pip install -e sdk\python
```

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
    client.run_forever()
```

同一条 WebSocket 连接可以并发调用，也可以在事件回调里调用动作。同步回调在独立线程按顺序执行；异步回调在独立任务中执行，调用动作时请用 `await`。传入字符串时，三个发送方法都支持用 `auto_escape=True` 原样发送 CQ 字面量。

桥接明确返回动作失败时抛 `ApiError`，断线、超时或响应格式异常时抛 `TransportError`。只读查询可以在恢复连接后重试。发送返回的 `submitted_segments` 表示仅提交的动作数，这些动作没有消息号。**发送结果不明时先核对会话，不要自动重发**；部分成功也要检查 `failed_segments` 和 `failed_details`。详见[错误处理](../sdk/python/README.md#错误怎么处理)。

用 `get_recent_contact()` 查最近会话，`get_group_msg_history()` 和 `get_friend_msg_history()` 按页查本机历史，`get_forward_msg()` 展开收到的聊天记录卡片。群公告通过 `client.call("get_group_info", group_id=群号)` 取得。详见 [Python 查询示例](../sdk/python/README.md#查询会话与历史)和[协议说明](protocol.md#会话与历史查询)。

## MCP 服务

`flandora-mcp` 把动作目录与调用能力包成 MCP 服务，给支持 MCP 的 AI 客户端用：默认 `docs` 模式只读动作目录（不需要桥接在线），`read` 模式可调只读动作，`write` 模式才能发消息。源码在 [`mcp/python/`](../mcp/python)：

```powershell
python -m pip install -e mcp\python
python -m flandora_mcp.server --selftest
```

MCP 服务通过标准输入输出收发 UTF-8 JSON-RPC，每行一条。在 `read` 或 `write` 模式下，向 `query_action` 传入动作名和参数，例如 `{"action":"get_recent_contact","params":{"count":5}}`。`docs` 模式不能查询会话和消息；查看动作定义不需要开放聊天记录。客户端配置、三种模式与工具清单见 [mcp/python/README.md](../mcp/python/README.md)。
