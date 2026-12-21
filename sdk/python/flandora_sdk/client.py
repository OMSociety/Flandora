"""客户端：HTTP 直连、正向 WebSocket。

三种用法共享一套语义：`call(action, **params)` 返回成功或已提交的 `data`，动作失败抛
`ApiError`，连不上或超时抛 `TransportError`。WebSocket 客户端额外负责 echo 关联与
事件分发；迟到或重复的回包不会作为事件分发。
"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
import threading
import time
import uuid
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any, Callable, Coroutine, Generic, Iterable, TypeVar

import requests
from websockets.asyncio.client import connect as async_connect
from websockets.exceptions import ConnectionClosed, ConnectionClosedOK
from websockets.sync.client import connect as sync_connect

from . import message as msg
from .errors import ApiError, TransportError

DEFAULT_HTTP_URL = "http://127.0.0.1:5700/"
DEFAULT_WS_URL = "ws://127.0.0.1:7999"
Handler = Callable[[dict[str, Any]], None]


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def _transport_reason(exc: Exception) -> str:
    """把 requests / urllib3 的异常收敛成一句人话。

    ``str(exc)`` 会把这些库的内部结构整套摊给用户看
    （``HTTPConnectionPool(host=..., port=...): Max retries exceeded ...``），
    而第一次连不上的人只需要知道「桥接没起来」还是「地址写错了」。原文仍留在
    ``__cause__`` 里，要看细节可以顺着异常链取。
    """
    if isinstance(exc, requests.exceptions.Timeout):
        return "等待响应超时"
    if isinstance(exc, requests.exceptions.SSLError):
        return "TLS 握手失败"
    if isinstance(exc, requests.exceptions.ProxyError):
        return "代理连不上"
    if isinstance(exc, requests.exceptions.ConnectionError):
        text = str(exc).lower()
        if "name or service not known" in text or "nodename nor servname" in text:
            return "域名解析失败"
        if "getaddrinfo" in text:
            return "域名解析失败"
        return "连接被拒绝或地址不通"
    return "请求发不出去"


def _retcode(action: str, payload: dict[str, Any]) -> int:
    code = payload.get("retcode")
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    if isinstance(code, str) and code.strip().lstrip("-").isdecimal():
        try:
            return int(code)
        except ValueError as exc:
            raise TransportError(f"{action}：响应的 retcode 无效") from exc
    raise TransportError(f"{action}：响应缺少有效的整数 retcode")


def _check(action: str, payload: Any) -> Any:
    if not isinstance(payload, dict):
        raise TransportError(f"{action}：响应不是 JSON 对象")
    retcode = _retcode(action, payload)
    if not payload.get("status"):
        raise TransportError(f"{action}：响应缺少 status")
    submitted = (
        action in ("send_msg", "send_group_msg", "send_private_msg")
        and payload["status"] == "async"
        and retcode == 1
    )
    if payload["status"] != "ok" and not submitted:
        text = payload.get("message") or payload.get("wording") or "桥接返回失败"
        raise ApiError(action, retcode, str(text), payload)
    return payload.get("data")


def _http_error(action: str, response: Any) -> Exception:
    """HTTP 层的错误也可能是桥接给的正经 OneBot 响应：400 时它照样回 retcode 与原因。

    认得出 OneBot 错误体就抛 :class:`ApiError`（保住 retcode 与 message，调用方按
    retcode 分流）；认不出才归到传输错误，并带上响应开头，便于判断是不是打到了别的服务。
    """
    body: Any = None
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and "retcode" in body and "status" in body:
        retcode = _retcode(action, body)
        text = str(body.get("message") or body.get("wording") or body.get("msg") or "")
        return ApiError(action, retcode, text or f"桥接返回 HTTP {response.status_code}", body)
    if response.status_code == 401:
        return TransportError(f"{action}：桥接拒绝了这个请求（HTTP 401，检查 access_token）")
    text = " ".join((response.text or "").split())[:200]
    return TransportError(
        f"{action}：桥接返回 HTTP {response.status_code}（{text or '没有响应体'}）"
    )


def _contact(value: int | str) -> int | str:
    """ID 参数：整数原样传，微信标识去掉首尾空白后传，怎么解析由 Flandora 决定。"""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return str(value).strip()


def _history_params(
    count: int, before_message_id: int | None, keyword: str | None
) -> dict[str, Any]:
    params: dict[str, Any] = {"count": count}
    if before_message_id is not None:
        params["before_message_id"] = before_message_id
    if keyword is not None:
        params["keyword"] = keyword
    return params


def _message(message: Any, extra: dict[str, Any]) -> Any:
    if isinstance(message, str) and extra.get("auto_escape") is True:
        return message
    return msg.normalize(message)


_Object = dict[str, Any]
_Objects = list[_Object]
_Single = TypeVar("_Single")
_Many = TypeVar("_Many")
_Sent = TypeVar("_Sent")


class _Actions(Generic[_Single, _Many, _Sent]):
    """放在客户端上的便捷方法；真正干活的是 `self.call`。"""

    def call(self, action: str, **params: Any) -> Any:  # pragma: no cover - 由子类实现
        raise NotImplementedError

    def send_private_msg(self, user_id: int | str, message: Any, **extra: Any) -> _Sent:
        return self.call(
            "send_private_msg",
            user_id=_contact(user_id),
            message=_message(message, extra),
            **extra,
        )

    def send_group_msg(self, group_id: int | str, message: Any, **extra: Any) -> _Sent:
        return self.call(
            "send_group_msg", group_id=_contact(group_id), message=_message(message, extra), **extra
        )

    def send_msg(self, message_type: str, message: Any, **target: Any) -> _Sent:
        return self.call(
            "send_msg", message_type=message_type, message=_message(message, target), **target
        )

    def get_login_info(self) -> _Single:
        return self.call("get_login_info")

    def get_status(self) -> _Single:
        return self.call("get_status")

    def get_friend_list(self) -> _Many:
        return self.call("get_friend_list")

    def get_group_list(self) -> _Many:
        return self.call("get_group_list")

    def get_msg(self, message_id: int) -> _Single:
        return self.call("get_msg", message_id=int(message_id))

    def get_recent_contact(self, count: int = 10) -> _Many:
        return self.call("get_recent_contact", count=count)

    def get_forward_msg(self, id: str | int) -> _Single:
        return self.call("get_forward_msg", id=str(id))

    def get_group_msg_history(
        self,
        group_id: int | str,
        count: int = 20,
        *,
        before_message_id: int | None = None,
        keyword: str | None = None,
    ) -> _Single:
        return self.call(
            "get_group_msg_history",
            group_id=_contact(group_id),
            **_history_params(count, before_message_id, keyword),
        )

    def get_friend_msg_history(
        self,
        user_id: int | str,
        count: int = 20,
        *,
        before_message_id: int | None = None,
        keyword: str | None = None,
    ) -> _Single:
        return self.call(
            "get_friend_msg_history",
            user_id=_contact(user_id),
            **_history_params(count, before_message_id, keyword),
        )


class FlandoraHttp(_Actions[_Object, _Objects, Any]):
    """走 OneBot HTTP 服务端（`ob_networks` 里的 `http_server`）。"""

    def __init__(self, base_url: str = DEFAULT_HTTP_URL, token: str = "", timeout: float = 10.0):
        self.base_url = base_url.rstrip("/") + "/"
        self.token = token
        self.timeout = timeout
        self._session = requests.Session()

    def call(self, action: str, **params: Any) -> Any:
        payload = {"action": action, "params": params}
        try:
            response = self._session.post(
                self.base_url,
                json=payload,
                headers=_auth_headers(self.token),
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.RequestException as e:
            raise TransportError(
                f"{action}：连不上 {self.base_url}（{_transport_reason(e)}），"
                "确认桥接已启动且入口地址正确"
            ) from e
        if response.status_code >= 300:
            raise _http_error(action, response)
        try:
            body = response.json()
        except ValueError as e:
            raise TransportError(f"{action}：响应不是合法 JSON") from e
        return _check(action, body)

    def close(self) -> None:
        self._session.close()

    def __enter__(self) -> "FlandoraHttp":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


class _Channel:
    """读循环独占 recv。等待表属于这次连接，断开时不能影响新连接上的调用。"""

    def __init__(self, ws: Any, events: queue.Queue | asyncio.Queue):
        self.ws = ws
        self.events = events
        self.pending: dict[str, Future | asyncio.Future] = {}
        self.lock = threading.Lock()
        self.closed = False
        self.error: Exception | None = None

    def register(self, action: str, waiter: Future | asyncio.Future) -> str:
        echo = uuid.uuid4().hex
        with self.lock:
            if self.closed:
                raise TransportError(f"{action}：连接已关闭") from self.error
            self.pending[echo] = waiter
        return echo

    def discard(self, echo: str) -> None:
        with self.lock:
            self.pending.pop(echo, None)

    def route(self, raw: str | bytes) -> None:
        try:
            payload = json.loads(raw)
        except ValueError:
            return
        if not isinstance(payload, dict):
            return
        echo = payload.get("echo")
        if isinstance(echo, str):
            with self.lock:
                waiter = self.pending.pop(echo, None)
                if waiter is not None and not waiter.done():
                    waiter.set_result(payload)
        elif "post_type" in payload:
            self.events.put_nowait(payload)

    def finish(self, error: Exception | None) -> None:
        with self.lock:
            self.closed = True
            self.error = error
            for waiter in self.pending.values():
                if not waiter.done():
                    waiter.set_result(None)
            self.pending.clear()
        self.events.put_nowait(None)

    def result(self, action: str, payload: _Object | None) -> Any:
        if payload is None:
            raise TransportError(f"{action}：连接已关闭，未取得响应") from self.error
        return _check(action, payload)


class _SyncChannel(_Channel):
    def __init__(self, cm: Any, dispatch: Handler):
        super().__init__(cm.__enter__(), queue.Queue())
        self.cm = cm
        self.send_lock = threading.Lock()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.worker = threading.Thread(target=self._events, args=(dispatch,), daemon=True)

    def _read(self) -> None:
        error = None
        try:
            while True:
                self.route(self.ws.recv())
        except ConnectionClosedOK:
            return
        except Exception as exc:
            error = exc
        finally:
            self.finish(error)

    def _events(self, dispatch: Handler) -> None:
        while (event := self.events.get()) is not None:
            try:
                dispatch(event)
            except Exception:
                logging.getLogger(__name__).exception("WebSocket 事件处理失败")


class FlandoraWS(_Actions[_Object, _Objects, Any]):
    """主动连接桥接的 `ws_server`，支持并发调用与同步事件回调。"""

    def __init__(
        self,
        url: str = DEFAULT_WS_URL,
        token: str = "",
        timeout: float = 10.0,
        reconnect: bool = False,
        reconnect_interval: float = 5.0,
    ):
        self.url = url
        self.token = token
        self.timeout = timeout
        self.reconnect = reconnect
        self.reconnect_interval = reconnect_interval
        self._handlers: dict[str, list[Handler]] = {}
        self._channel: _SyncChannel | None = None
        self._connect_lock = threading.Lock()
        self._closed = threading.Event()

    # ---------- 连接 ----------

    def connect(self) -> "FlandoraWS":
        self._closed.clear()
        self._ensure(start=False)
        return self

    def close(self) -> None:
        self._closed.set()
        with self._connect_lock:
            channel, self._channel = self._channel, None
        if channel is not None:
            self._release(channel)

    def _release(self, channel: _SyncChannel) -> None:
        try:
            channel.cm.__exit__(None, None, None)
        except Exception as exc:
            raise TransportError(f"关闭 {self.url} 时出错") from exc
        if channel.reader.ident is not None:
            channel.reader.join()

    def __enter__(self) -> "FlandoraWS":
        return self.connect()

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _ensure(self, *, start: bool = True) -> _SyncChannel:
        with self._connect_lock:
            if self._closed.is_set():
                raise TransportError("连接已关闭")
            if not start and self._channel is not None and self._channel.closed:
                previous, self._channel = self._channel, None
                self._release(previous)
            if self._channel is None:
                try:
                    cm = sync_connect(
                        self.url,
                        additional_headers=_auth_headers(self.token),
                        open_timeout=self.timeout,
                        max_size=16 * 1024 * 1024,
                    )
                    self._channel = _SyncChannel(cm, self._dispatch)
                except Exception as exc:
                    raise TransportError(f"连不上 {self.url}") from exc
            channel = self._channel
            # 允许在 with 块内注册处理器，再消费刚建连时收到的事件。
            if start and channel.reader.ident is None:
                channel.worker.start()
                channel.reader.start()
            return channel

    # ---------- 事件 ----------

    def on(self, event: str, handler: Handler | None = None):
        """注册事件处理器；`event` 可以是 `message`、`message_sent`、`notice` 或 `*`。"""

        def register(fn: Handler) -> Handler:
            self._handlers.setdefault(event, []).append(fn)
            return fn

        return register if handler is None else register(handler)

    def _dispatch(self, event: dict[str, Any]) -> None:
        keys = ["*", str(event.get("post_type") or "")]
        for key in keys:
            for handler in self._handlers.get(key, []):
                handler(event)

    # ---------- 调用 ----------

    def call(self, action: str, **params: Any) -> Any:
        channel = self._ensure()
        waiter = Future()
        echo = channel.register(action, waiter)
        try:
            with channel.send_lock:
                channel.ws.send(json.dumps({"action": action, "params": params, "echo": echo}))
            return channel.result(action, waiter.result(self.timeout))
        except FutureTimeout as exc:
            raise TransportError(f"{action}：{self.timeout} 秒内没有回包") from exc
        except (ConnectionClosed, OSError) as exc:
            raise TransportError(f"{action}：连接已关闭") from exc
        finally:
            channel.discard(echo)

    def run_forever(self) -> None:
        """持续收事件，直到连接关闭。

        主动关闭正常返回。对端断开或拨号失败时，`reconnect=True` 按间隔持续重连；
        否则正常关闭返回，异常断线或拨号失败抛 `TransportError`。
        """
        while not self._closed.is_set():
            try:
                channel = self._ensure()
                channel.reader.join()
                channel.worker.join()
                with self._connect_lock:
                    if self._channel is channel:
                        self._channel = None
                        self._release(channel)
                if channel.error is not None:
                    raise TransportError("WebSocket 连接异常关闭") from channel.error
                if not self.reconnect:
                    return
            except TransportError:
                if self._closed.is_set():
                    return
                if not self.reconnect:
                    raise
                logging.getLogger(__name__).warning("WebSocket 断开或连接失败，等待重连")
            if self._closed.wait(self.reconnect_interval):
                return


class _AsyncChannel(_Channel):
    def __init__(self, ws: Any):
        super().__init__(ws, asyncio.Queue())
        self.reader: asyncio.Task | None = None
        self.worker: asyncio.Task | None = None

    async def read(self) -> None:
        error = None
        try:
            while True:
                self.route(await self.ws.recv())
        except ConnectionClosedOK:
            return
        except Exception as exc:
            error = exc
        finally:
            self.finish(error)

    async def dispatch(self, callback: Callable[[_Object], Coroutine]) -> None:
        while (event := await self.events.get()) is not None:
            try:
                await callback(event)
            except Exception:
                logging.getLogger(__name__).exception("WebSocket 事件处理失败")


class AsyncFlandoraWS(
    _Actions[Coroutine[Any, Any, _Object], Coroutine[Any, Any, _Objects], Coroutine[Any, Any, Any]]
):
    """异步主动连接桥接的 `ws_server`，同一事件循环中可并发调用。"""

    def __init__(self, url: str = DEFAULT_WS_URL, token: str = "", timeout: float = 10.0):
        self.url = url
        self.token = token
        self.timeout = timeout
        self._handlers: dict[str, list[Callable[[dict[str, Any]], Any]]] = {}
        self._channel: _AsyncChannel | None = None
        self._connect_lock = asyncio.Lock()
        self._closed = False

    async def connect(self) -> "AsyncFlandoraWS":
        self._closed = False
        await self._ensure(start=False)
        return self

    async def _ensure(self, *, start: bool = True) -> _AsyncChannel:
        async with self._connect_lock:
            if self._closed:
                raise TransportError("连接已关闭")
            if not start and self._channel is not None and self._channel.closed:
                previous, self._channel = self._channel, None
                await previous.ws.close()
            if self._channel is None:
                try:
                    ws = await async_connect(
                        self.url,
                        additional_headers=_auth_headers(self.token),
                        open_timeout=self.timeout,
                        max_size=16 * 1024 * 1024,
                    )
                except Exception as exc:
                    raise TransportError(f"连不上 {self.url}") from exc
                self._channel = _AsyncChannel(ws)
            channel = self._channel
            if start and channel.reader is None:
                channel.worker = asyncio.create_task(channel.dispatch(self._dispatch))
                channel.reader = asyncio.create_task(channel.read())
            return channel

    async def close(self) -> None:
        self._closed = True
        async with self._connect_lock:
            channel, self._channel = self._channel, None
        if channel is None:
            return
        try:
            await channel.ws.close()
        except Exception as exc:
            raise TransportError(f"关闭 {self.url} 时出错") from exc
        finally:
            if channel.reader is not None:
                await asyncio.shield(channel.reader)
            if channel.worker is not None and channel.worker is not asyncio.current_task():
                channel.worker.cancel()
                await asyncio.gather(channel.worker, return_exceptions=True)

    async def __aenter__(self) -> "AsyncFlandoraWS":
        return await self.connect()

    async def __aexit__(self, *_exc: Any) -> None:
        await self.close()

    def on(self, event: str, handler: Any = None):
        def register(fn: Any) -> Any:
            self._handlers.setdefault(event, []).append(fn)
            return fn

        return register if handler is None else register(handler)

    async def _dispatch(self, event: dict[str, Any]) -> None:
        for key in ("*", str(event.get("post_type") or "")):
            for handler in self._handlers.get(key, []):
                result = handler(event)
                if hasattr(result, "__await__"):
                    await result

    async def call(self, action: str, **params: Any) -> Any:
        channel = await self._ensure()
        waiter = asyncio.get_running_loop().create_future()
        echo = channel.register(action, waiter)
        try:
            await channel.ws.send(json.dumps({"action": action, "params": params, "echo": echo}))
            return channel.result(action, await asyncio.wait_for(waiter, self.timeout))
        except asyncio.TimeoutError as exc:
            raise TransportError(f"{action}：{self.timeout} 秒内没有回包") from exc
        except (ConnectionClosed, OSError) as exc:
            raise TransportError(f"{action}：连接已关闭") from exc
        finally:
            channel.discard(echo)

    async def run_forever(self) -> None:
        channel = await self._ensure()
        assert channel.reader is not None and channel.worker is not None
        await asyncio.shield(channel.reader)
        if not self._closed:
            # 主动 close 会取消仍在执行回调的 worker，不应连带取消 run_forever。
            await asyncio.shield(asyncio.gather(channel.worker, return_exceptions=True))
            if not self._closed and channel.error is not None:
                raise TransportError("WebSocket 连接异常关闭") from channel.error


def send_group_broadcast(
    client: FlandoraHttp | FlandoraWS, group_ids: Iterable[int], message: Any, delay: float = 0.0
) -> list[tuple[int, Any]]:
    """给多个群发同一条消息，返回每组的结果；单个群失败不影响其它群。"""
    if isinstance(client, AsyncFlandoraWS):
        raise TypeError("send_group_broadcast 只接受同步客户端；异步调用请 await send_group_msg")
    results: list[tuple[int, Any]] = []
    for group_id in group_ids:
        try:
            results.append((int(group_id), client.send_group_msg(int(group_id), message)))
        except (ApiError, TransportError) as e:
            results.append((int(group_id), e))
        if delay:
            time.sleep(delay)
    return results
