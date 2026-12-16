"""SDK 的错误类型。

桥接明确返回动作失败是 `ApiError`，通信失败或响应异常是 `TransportError`。
只读查询可以在连接恢复后重试。发送结果不明时先核对会话，不能据此自动重发。
"""

from __future__ import annotations


class FlandoraError(Exception):
    """SDK 所有错误的基类。"""


class TransportError(FlandoraError):
    """连不上桥接、请求超时、连接被关闭或响应格式异常。"""


class ApiError(FlandoraError):
    """桥接明确返回动作失败，包含 OneBot 返回码和错误说明。"""

    def __init__(self, action: str, retcode: int, message: str, response: dict | None = None):
        self.action = action
        self.retcode = int(retcode or 0)
        self.message = message
        self.response = response or {}
        super().__init__(f"{action} 失败（retcode={self.retcode}）：{message}")


class ActionNotFound(LookupError):
    """动作目录里没有这个名字（写错了，或 SDK 快照太旧）。"""

    def __init__(self, name: str):
        self.name = name
        super().__init__(f"未知动作：{name}")
