"""OneBot v11 网络适配器：HTTP 服务端 / WS 服务端 / 反向 WS / HTTP 事件上报。

一个桥接实例可以同时挂多个入口，每个入口一行配置（``ob_networks``）：

- ``ws_server``：等客户端连进来（最常用，机器人框架作为正向 WS 客户端）。
- ``http_server``：暴露 HTTP API，客户端每次 POST 一个动作。
- ``ws_client``：主动连到框架的 WS 服务端（框架侧只开反向 WS 接入时用），握手按
  OneBot v11 带上 ``X-Self-ID`` 与 ``X-Client-Role``。
- ``http_client``：把事件 POST 到框架的 HTTP 端点（Event 上报）。

每种入口都有 ``role``：``api`` 只处理动作请求，``event`` 只推事件，``universal``
两者都做。``message_format`` 可逐入口覆盖全局 ``ob_message_format``——同一个事件
对不同入口可以分别按数组或 CQ 字符串送出。

线程模型：所有适配器活在同一个事件循环里（``ob_server.OneBotServer`` 建的那个线程），
而事件由桥接线程推送。``broadcast()`` 因此是同步函数，内部用
``run_coroutine_threadsafe`` 切回循环。配置保存后由 :meth:`NetworkManager.apply`
把入口表同步到运行态：新增的起、删掉的停、改过的重建、没动的不动，不必重启桥接。
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import threading
import time
from concurrent.futures import Future
from urllib.parse import parse_qs, urlparse
from weakref import WeakValueDictionary

import websockets
from websockets.asyncio.server import serve

from . import ob_ids
from .action_catalog import (
    RETCODE_AUTH_FAILED,
    RETCODE_BAD_PARAM,
    RETCODE_INTERNAL,
    RETCODE_NOT_FOUND,
)
from .runtime import events

log = logging.getLogger("flandora")

KIND_WS_SERVER = "ws_server"
KIND_HTTP_SERVER = "http_server"
KIND_WS_CLIENT = "ws_client"
KIND_HTTP_CLIENT = "http_client"
KINDS = (KIND_WS_SERVER, KIND_HTTP_SERVER, KIND_WS_CLIENT, KIND_HTTP_CLIENT)

# 保存配置后要立刻套到运行态的键：入口表本身，以及 ob_networks 为空时用来造
# 兜底入口的那三项。改了它们只写文件不重建连接，面板就会显示一条「没生效」的入口。
# 心跳间隔同属热生效：正值变更时从新间隔开始计时，改回 0 要停止。
_NETWORK_KEYS = frozenset(
    {"ob_networks", "ob_server_host", "ob_server_port", "ob_server_token", "ob_heartbeat_seconds"}
)

# 单个 HTTP 动作请求的请求体上限：与 WS 侧一帧的上限同量级，超过就回 413。
MAX_HTTP_BODY_BYTES = 16 * 1024 * 1024

# 单帧写超时独立计算，慢连接不阻塞其他连接的写入。
SEND_TIMEOUT = 5.0
# 桥接线程还要等事件循环回收取消的写操作，留一秒交接余量。
BROADCAST_TIMEOUT = 9.0

ROLE_API = "api"
ROLE_EVENT = "event"
ROLE_UNIVERSAL = "universal"
ROLES = (ROLE_API, ROLE_EVENT, ROLE_UNIVERSAL)

MAX_MESSAGE_SIZE = 16 * 1024 * 1024  # 16MB，允许大图片 base64


class NetworkConfigError(ValueError):
    """``ob_networks`` 里的某一项不合法。消息里带下标与字段名，便于直接改配置。"""


# ============ 配置规范化 ============


def _as_bool(value, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("", "0", "false", "no", "off")


def _as_int(value, default: int, *, minimum: int = 0, maximum: int = 65535) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, n))


def normalize_node(raw: dict, index: int) -> dict:
    """把配置里的一项规范化成一个入口。非法项抛 ``NetworkConfigError``。"""
    if not isinstance(raw, dict):
        raise NetworkConfigError(f"第 {index} 个入口不是对象：{raw!r}")
    kind = str(raw.get("type") or "").strip().lower()
    if kind not in KINDS:
        raise NetworkConfigError(
            f"第 {index} 个入口的 type={raw.get('type')!r} 不认识（可选：{'/'.join(KINDS)}）"
        )
    name = str(raw.get("name") or "").strip() or f"{kind}-{index}"
    node = {
        "type": kind,
        "name": name,
        "enabled": _as_bool(raw.get("enabled"), True),
        "path": str(raw.get("path") or "/").strip() or "/",
        "role": str(raw.get("role") or ROLE_UNIVERSAL).strip().lower(),
        "access_token": str(raw.get("access_token") or "").strip(),
        "message_format": str(raw.get("message_format") or "").strip().lower(),
        "timeout_ms": _as_int(raw.get("timeout_ms"), 5000, minimum=100, maximum=120000),
        "reconnect_interval_ms": _as_int(
            raw.get("reconnect_interval_ms"), 5000, minimum=1000, maximum=600000
        ),
        "host": str(raw.get("host") or "127.0.0.1").strip() or "127.0.0.1",
        "port": _as_int(raw.get("port"), 0, minimum=0, maximum=65535),
        "url": str(raw.get("url") or "").strip(),
    }
    if node["role"] not in ROLES:
        raise NetworkConfigError(
            f"入口 {name} 的 role={raw.get('role')!r} 不认识（可选：{'/'.join(ROLES)}）"
        )
    if node["message_format"] and node["message_format"] not in ("array", "string"):
        raise NetworkConfigError(
            f"入口 {name} 的 message_format={raw.get('message_format')!r} 不认识"
            "（可选：array / string，留空表示跟随全局）"
        )
    if kind in (KIND_WS_SERVER, KIND_HTTP_SERVER):
        if not node["port"]:
            raise NetworkConfigError(f"入口 {name} 缺少 port")
        if kind == KIND_HTTP_SERVER and not node["access_token"]:
            raise NetworkConfigError(
                f"入口 {name} 是 http_server，必须设 access_token：它的动作接口开在本机 HTTP "
                "端口上，浏览器里的任何页面都能跨站请求它（发消息是副作用，不需要读响应），"
                "没有令牌等于把发消息的能力交给所有网页"
            )
    else:
        if not node["url"]:
            raise NetworkConfigError(f"入口 {name} 缺少 url")
        parsed = urlparse(node["url"])
        if parsed.scheme not in ("ws", "wss", "http", "https"):
            raise NetworkConfigError(f"入口 {name} 的 url 协议不认识：{node['url']!r}")
        if kind == KIND_WS_CLIENT and parsed.scheme not in ("ws", "wss"):
            raise NetworkConfigError(f"入口 {name} 是 ws_client，url 必须是 ws:// 或 wss://")
        if kind == KIND_HTTP_CLIENT and parsed.scheme not in ("http", "https"):
            raise NetworkConfigError(f"入口 {name} 是 http_client，url 必须是 http:// 或 https://")
    return node


def normalize_nodes(raw) -> list[dict]:
    """规范化整张 ``ob_networks``。非列表直接报错，不静默当成空。"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise NetworkConfigError(f"ob_networks 必须是数组：{type(raw).__name__}")
    nodes: list[dict] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        node = normalize_node(item, i)
        if node["name"] in seen:
            # 名字用于状态展示与日志，重名会让人分不清哪个入口在报错
            raise NetworkConfigError(f"入口名字重复：{node['name']}")
        seen.add(node["name"])
        nodes.append(node)
    return nodes


def default_node(host: str, port: int, token: str) -> dict:
    """没有 ``ob_networks`` 时，按通用设置里的 host/port/token 造一个 WS 服务端。"""
    return normalize_node(
        {
            "type": KIND_WS_SERVER,
            "name": "default",
            "host": host,
            "port": port,
            "access_token": token,
            "role": ROLE_UNIVERSAL,
            "path": "/",
        },
        0,
    )


# 反向 WS 的握手头：OneBot v11 要求连接请求里带 ``X-Self-ID`` 与
# ``X-Client-Role``，服务端据此认出这条连接代表哪个机器人、该当 API 端还是
# 事件端用。aiocqhttp 一类实现直接把这两个头取出来用，缺了就在握手阶段拒绝。
_ROLE_HEADERS = {ROLE_API: "API", ROLE_EVENT: "Event", ROLE_UNIVERSAL: "Universal"}


class IdentityNotReady(RuntimeError):
    """账号还没认出来，此刻没有合规的 ``X-Self-ID`` 可发。"""


def handshake_headers(node: dict) -> dict[str, str]:
    """反向 WS 的握手头。

    ``X-Self-ID`` 按规范就是机器人 QQ 号，没有「未知」的写法；账号没认出来时不建
    连，等 ``ob_ids.SELF`` 就绪后再握手（``refresh_identity`` 负责重连）。
    """
    self_id = ob_ids.SELF.user_id()
    if not self_id:
        raise IdentityNotReady("账号还没认出来，暂不发起反向 WS 握手")
    headers = {
        "X-Self-ID": str(self_id),
        "X-Client-Role": _ROLE_HEADERS[node["role"]],
    }
    if node["access_token"]:
        headers["Authorization"] = f"Bearer {node['access_token']}"
    return headers


# ============ 事件按入口整形 ============


def format_for_node(payload: dict, node: dict, default_format: str = "array") -> dict:
    """按入口的 ``message_format`` 调整 ``message`` 字段。

    事件在桥接侧统一按数组构造，``raw_message`` 恒为 CQ 字符串，所以这里只需要
    「要不要把 message 换成 raw_message」。不带 message 的事件（通知、心跳）原样返回。
    """
    fmt = node.get("message_format") or default_format
    if fmt != "string":
        return payload
    if not isinstance(payload.get("message"), list):
        return payload
    out = dict(payload)
    out["message"] = payload.get("raw_message", "")
    return out


def _heartbeat_seconds() -> int:
    """当前配置里的心跳间隔（秒），0 表示不发心跳。"""
    from . import config

    try:
        return int(getattr(config, "OB_HEARTBEAT_SECONDS", 0) or 0)
    except (TypeError, ValueError):
        return 0


# ============ 适配器管理 ============


class NetworkManager:
    """持有全部入口的运行态。一个进程一个实例。"""

    def __init__(self):
        self._nodes: list[dict] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._node_tasks: dict[str, asyncio.Task] = {}  # 入口名 → 监督任务
        self._node_conf: dict[str, dict] = {}  # 入口名 → 起任务时用的那份配置
        self._connections: dict[str, set] = {}  # 入口名 → 已连接的 WS
        self._clients: dict[str, object] = {}  # 入口名 → 反向 WS 连上的那个连接
        self._retry_now: set[str] = set()  # 身份变了、不等退避间隔就要重连的入口
        self._state: dict[str, str] = {}
        self._errors: dict[str, str] = {}
        self._lock = threading.Lock()
        self._started = False
        self._revision = 0
        self._changes: set[Future] = set()
        self._change_lock = asyncio.Lock()
        self._send_locks = WeakValueDictionary()
        self._broadcasts: set[Future] = set()
        self._posts: dict[str, asyncio.Future] = {}
        self._heartbeat_task: asyncio.Task | None = None
        self._heartbeat_interval = 0

    # ---------- 配置 ----------

    def configure(self, nodes: list[dict]):
        with self._lock:
            self._nodes = list(nodes)
            for node in self._nodes:
                self._state[node["name"]] = "stopped" if node["enabled"] else "disabled"
                self._connections.setdefault(node["name"], set())

    def nodes(self) -> list[dict]:
        return list(self._nodes)

    def local_readiness(self) -> tuple[bool, list[str]]:
        """本机监听是否已经就绪，返回 ``(全部就绪, 还没就绪的入口名)``。

        只有「服务端」类入口参与判定：它们绑不上端口就是本进程的问题，必须让
        启动方知道。反向 WS 与 HTTP 上报是客户端，连不上外部框架是常态，重连
        由监督任务负责，不该让本进程的启动等着它。
        """
        with self._lock:
            pending = [
                node["name"]
                for node in self._nodes
                if node["enabled"]
                and node["type"] in (KIND_WS_SERVER, KIND_HTTP_SERVER)
                and (
                    not self._started
                    or self._node_conf.get(node["name"]) != node
                    or self._state.get(node["name"]) not in ("listening", "connected")
                )
            ]
        return (not pending), pending

    @property
    def loop(self):
        return self._loop

    def apply(self, nodes: list[dict] | None = None) -> Future | None:
        """把最新配置同步到运行态，返回可以等待的 future。

        新增的入口起、删掉的停、字段变了的按新配置重建、没变的原样不动——因此
        一次保存不会打断正在连着的客户端。入口线程没在跑时只更新配置（下次
        ``start()`` 自然按新配置起），返回 None。

        任何线程都能调。配置版本和排队顺序在同一把锁下确定，任务归入口循环管理。
        """
        if nodes is None:
            from . import config

            nodes = config.OB_NETWORKS
        wanted = normalize_nodes(nodes)
        with self._lock:
            self._nodes = wanted
            self._revision += 1
            if not self._started:
                if self._loop is None:
                    self._state = {
                        n["name"]: "stopped" if n["enabled"] else "disabled" for n in wanted
                    }
                return None
            future = asyncio.run_coroutine_threadsafe(
                self._sync(wanted, self._revision), self._loop
            )
            self._changes.add(future)
        future.add_done_callback(self._change_done)
        return future

    def _change_done(self, future: Future) -> None:
        with self._lock:
            self._changes.discard(future)
        if not future.cancelled() and (error := future.exception()) is not None:
            log.error("[OB11] 入口同步失败：%s", error)

    def _on_settings_changed(self, settings, changed) -> None:
        """配置订阅者：入口表或兜底入口的设置变了就把运行态对齐一遍（幂等）。"""
        if not (set(changed or ()) & _NETWORK_KEYS):
            return
        if self.apply(list(settings.OB_NETWORKS)) is not None:
            log.info("[OB11] 入口配置已保存，运行态按新配置同步")

    # ---------- 生命周期 ----------

    def start(self, loop: asyncio.AbstractEventLoop):
        """在给定循环里为每个启用的入口起一个监督任务。"""
        from . import config

        with self._lock:
            if self._started:
                return
            self._loop = loop
            self._change_lock = asyncio.Lock()
            self._started = True
            nodes = list(self._nodes)
        for node in nodes:
            if not node["enabled"]:
                self._state[node["name"]] = "disabled"
                continue
            self._spawn(node)
        if not self._node_tasks:
            log.warning("[OB11] 没有启用的网络入口，事件无处可发")
        self._start_heartbeat(nodes)
        # 配置保存后由 `_on_settings_changed` 把运行态对齐到新入口表。订阅挂在
        # 启动时，配置门面会把它带给之后换上的 store；`stop()` 之后 `apply`
        # 只更新配置镜像，不动任务。
        config.subscribe(self._on_settings_changed)

    async def stop(self):
        # 先封住跨线程提交，再等所有已经入队的变更（含正在关闭旧连接的那一轮）。
        with self._lock:
            self._started = False
            changes = list(self._changes)
            broadcasts = list(self._broadcasts)
        if changes:
            await asyncio.gather(*(asyncio.wrap_future(f) for f in changes), return_exceptions=True)
        if broadcasts:
            await asyncio.gather(
                *(asyncio.wrap_future(f) for f in broadcasts), return_exceptions=True
            )
        async with self._change_lock:
            if self._loop is None:
                return
            await self._shutdown()

    async def _shutdown(self) -> None:
        await self._stop_heartbeat()
        # 先道别再拆线：生命周期的 disable 只能趁连接还在时发。
        # 与心跳开关无关——连接事件描述的是通道，不是心跳。
        try:
            from .ob_protocol import make_lifecycle_event

            async with asyncio.timeout(2):
                await self._broadcast(make_lifecycle_event("disable"))
        except Exception as e:  # noqa: BLE001
            log.debug(f"[OB11] 生命周期 disable 未送达：{e}")
        tasks = list(self._node_tasks.values())
        for task in tasks:
            task.cancel()
        for result in await asyncio.gather(*tasks, return_exceptions=True):
            if isinstance(result, Exception):
                log.warning("[OB11] 入口停止异常：%s", result)
        for conns in self._connections.values():
            for ws in list(conns):
                try:
                    await ws.close()
                except Exception as e:  # noqa: BLE001
                    log.debug("[OB11] 关闭连接失败：%s", e)
        with self._lock:
            self._loop = None
            self._node_tasks.clear()
            self._node_conf.clear()
            self._connections.clear()
            self._clients.clear()
            self._retry_now.clear()
            self._errors.clear()
            self._posts.clear()
            self._state = {
                n["name"]: "stopped" if n["enabled"] else "disabled" for n in self._nodes
            }
        _notify_status()

    async def _sync(self, nodes: list[dict], revision: int) -> None:
        """同名入口退场必须完成才能复用名字；等待期间若有新版本，由新版本接手。"""
        async with self._change_lock:
            if not self._started or self._revision != revision:
                return
            interval = _heartbeat_seconds() if any(n["enabled"] for n in nodes) else 0
            if interval != self._heartbeat_interval:
                await self._stop_heartbeat()
            wanted = {node["name"]: node for node in nodes}
            for name in list(self._node_tasks):
                if not self._started or self._revision != revision:
                    return
                if self._node_conf[name] != wanted.get(name):
                    log.info("[OB11] 入口 %s 配置已变更，断开原连接", name)
                    await self._retire(name)
            with self._lock:
                if not self._started or self._revision != revision:
                    return
                for name, node in wanted.items():
                    if not node["enabled"]:
                        self._state[name] = "disabled"
                    elif name not in self._node_tasks:
                        self._spawn(node)
            self._start_heartbeat(nodes)

    def _spawn(self, node: dict) -> None:
        """起一个入口的监督任务（只在入口线程里调）。"""
        self._connections.setdefault(node["name"], set())
        self._state[node["name"]] = "starting"
        self._node_conf[node["name"]] = dict(node)
        self._node_tasks[node["name"]] = self._loop.create_task(
            self._supervise(node), name=f"obnet-{node['name']}"
        )

    async def _retire(self, name: str) -> None:
        """停掉一个入口：断掉它的连接、取消监督任务（只在入口线程里调）。"""
        task = self._node_tasks[name]
        self._state[name] = "stopping"
        conns = self._connections.get(name)
        if conns:
            for ws in list(conns):
                try:
                    await ws.close(code=1001, reason="entry changed")
                except Exception as e:  # noqa: BLE001
                    log.debug("[OB11] 关闭入口 %s 连接失败：%s", name, e)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self._node_tasks.pop(name)
        self._node_conf.pop(name)
        self._connections.pop(name, None)
        self._clients.pop(name, None)
        self._errors.pop(name, None)
        self._retry_now.discard(name)
        self._state[name] = "stopped"

    def _start_heartbeat(self, nodes: list[dict]) -> None:
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            return
        interval = _heartbeat_seconds() if any(n["enabled"] for n in nodes) else 0
        if interval > 0:
            self._heartbeat_interval = interval
            self._heartbeat_task = self._loop.create_task(
                self._heartbeat_loop(interval), name="obnet-heartbeat"
            )

    async def _stop_heartbeat(self) -> None:
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            await asyncio.gather(self._heartbeat_task, return_exceptions=True)
            self._heartbeat_task = None
            self._heartbeat_interval = 0

    async def _announce_connect(self, node: dict, ws):
        """给新连上的客户端补一条 lifecycle(connect)。

        lifecycle 描述的是「这条连接」的开始，不是进程的开始：框架晚连上来
        也应该先收到一条 connect，否则它无法确认事件通道已经就绪。
        """
        if node.get("role") == ROLE_API:
            return
        from .ob_protocol import make_lifecycle_event

        try:
            await _safe_send(ws, make_lifecycle_event("connect"), node["name"])
        except Exception as e:  # noqa: BLE001
            log.debug(f"[OB11] lifecycle(connect) 未送达：{e}")

    async def _heartbeat_loop(self, interval: int):
        """按指定间隔推 heartbeat，间隔变更由配置同步负责取消和重计。

        lifecycle 由每条连接自己发（见 `_announce_connect`）：它描述的是
        「这条连接」的开始，与进程启动无关。心跳投递失败只记 debug——
        某个入口掉了由它的监督任务负责重连，不该让心跳循环自己退出。
        """
        from .ob_protocol import make_heartbeat_event

        try:
            while True:
                await asyncio.sleep(interval)
                if interval != _heartbeat_seconds():
                    return
                status = self._heartbeat_status()
                await self._broadcast(make_heartbeat_event(interval, **status))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.error(f"[OB11] 心跳循环异常退出：{e}")

    @staticmethod
    def _heartbeat_status() -> dict:
        """心跳里的状态：判定只有一份，见 ``RUNTIME.online_flags()``。"""
        from .runtime import RUNTIME

        return RUNTIME.online_flags()

    async def _supervise(self, node: dict):
        """起一个入口，出错就记下来并退避重试——单个入口挂掉不该拖垮其余入口。"""
        handler = {
            KIND_WS_SERVER: self._serve_ws,
            KIND_HTTP_SERVER: self._serve_http,
            KIND_WS_CLIENT: self._run_ws_client,
            KIND_HTTP_CLIENT: self._run_http_client,
        }[node["type"]]
        delay = 3.0
        while True:
            try:
                self._state[node["name"]] = "starting"
                self._errors.pop(node["name"], None)
                await handler(node)
                # 正常返回（例如服务器被关掉）：不重试
                self._state[node["name"]] = "stopped"
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self._state[node["name"]] = "error"
                self._errors[node["name"]] = f"{type(e).__name__}: {e}"
                log.error(f"[OB11] 入口 {node['name']} 异常，{delay:.0f}s 后重试：{e}")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)

    # ---------- WS 服务端 ----------

    async def _serve_ws(self, node: dict):
        async def handler(ws):
            await self._handle_ws(node, ws)

        def process_request(connection, request):
            return _authorize(node, request)

        self._state[node["name"]] = "starting"
        async with serve(
            handler,
            node["host"],
            node["port"],
            process_request=process_request,
            max_size=MAX_MESSAGE_SIZE,
        ):
            # 状态与日志放在绑定之后：绑不上端口时这里不该已经报「监听」
            self._state[node["name"]] = "listening"
            log.info(
                f"[OB11] WS 服务端 {node['name']} 监听 {node['host']}:{node['port']}"
                f"{node['path']}（role={node['role']}，token={'有' if node['access_token'] else '无'}）"
            )
            await asyncio.Future()  # 由 stop() 取消

    async def _handle_ws(self, node: dict, ws):

        name = node["name"]
        path = getattr(getattr(ws, "request", None), "path", "") or ""
        want = node["path"]
        if want != "/" and path.split("?")[0] != want:
            log.warning(f"[OB11] 入口 {name} 只收 {want}，拒绝 {path}")
            await ws.close(code=1008, reason="path mismatch")
            return

        conns = self._connections.setdefault(name, set())
        conns.add(ws)
        self._state[name] = "connected"
        log.info(f"[OB11] 客户端连上入口 {name}: {ws.remote_address}")
        _notify_status()
        await self._announce_connect(node, ws)
        try:
            async for raw in ws:
                if node["role"] == ROLE_EVENT:
                    log.warning(f"[OB11] 入口 {name} 是 event 角色，收到动作请求已忽略")
                    continue
                await _serve_action(ws, raw)
        except websockets.exceptions.ConnectionClosed:
            pass
        except Exception as e:  # noqa: BLE001
            log.error(f"[OB11] 入口 {name} 连接异常：{e}")
        finally:
            conns.discard(ws)
            if not conns and self._state.get(name) == "connected":
                self._state[name] = "listening"
            log.info(f"[OB11] 入口 {name} 剩余客户端：{len(conns)}")
            _notify_status()

    # ---------- HTTP 服务端 ----------

    async def _serve_http(self, node: dict):
        import uvicorn

        from .ob_protocol import _handle_ob_api

        path = node["path"]
        token = node["access_token"]

        async def app(scope, receive, send):
            if scope["type"] != "http":
                return
            req_path = scope.get("path") or "/"
            if path != "/" and req_path != path:
                await _asgi_json(send, 404, {"status": "failed", "retcode": RETCODE_NOT_FOUND})
                return
            method = scope.get("method") or "GET"
            headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in scope.get("headers", [])
            }
            query = {
                k: v[0] for k, v in parse_qs(scope.get("query_string", b"").decode()).items() if v
            }
            # 浏览器跨站面：响应不带 CORS 头，但**副作用**不需要读响应——一个网页用
            # `<img src="http://127.0.0.1:5700/?action=send_private_msg&...">` 就能让受害者的
            # 微信发消息。只认来源是本机回环的网页；非浏览器客户端不带 Origin，照常放行。
            if not _is_loopback_host(headers.get("origin", "")):
                await _asgi_json(
                    send,
                    403,
                    {
                        "status": "failed",
                        "retcode": RETCODE_AUTH_FAILED,
                        "message": "Origin 不是本机页面，已拒绝",
                    },
                )
                return
            # 监听回环时 Host 也该是回环：DNS rebinding 会把攻击者的域名解析到 127.0.0.1，
            # 但请求里的 Host 仍是那个域名。
            if _is_loopback_host(node["host"]) and not _is_loopback_host(headers.get("host", "")):
                await _asgi_json(
                    send,
                    403,
                    {
                        "status": "failed",
                        "retcode": RETCODE_AUTH_FAILED,
                        "message": "Host 与监听地址不符，已拒绝",
                    },
                )
                return
            # 动作只走 POST：GET 属「简单请求」，浏览器跨站页面不必预检就能发出。
            if method != "POST":
                await _asgi_json(
                    send,
                    405,
                    {
                        "status": "failed",
                        "retcode": RETCODE_BAD_PARAM,
                        "message": "http_server 入口只接受 POST 调动作",
                    },
                )
                return
            if token and headers.get("authorization", "") != f"Bearer {token}":
                if query.get("access_token") != token:
                    await _asgi_json(
                        send, 401, {"status": "failed", "retcode": RETCODE_AUTH_FAILED}
                    )
                    return
            ctype = headers.get("content-type", "").split(";")[0].strip().lower()
            if ctype and ctype != "application/json":
                await _asgi_json(
                    send,
                    400,
                    {
                        "status": "failed",
                        "retcode": RETCODE_BAD_PARAM,
                        "message": f"只接受 application/json 请求体（收到 {ctype}）",
                    },
                )
                return
            body = b""
            while True:
                msg = await receive()
                body += msg.get("body", b"")
                if len(body) > MAX_HTTP_BODY_BYTES:
                    await _asgi_json(
                        send,
                        413,
                        {
                            "status": "failed",
                            "retcode": RETCODE_BAD_PARAM,
                            "message": f"请求体超过 {MAX_HTTP_BODY_BYTES // (1024 * 1024)} MB",
                        },
                    )
                    return
                if not msg.get("more_body"):
                    break
            payload = {}
            if body:
                try:
                    payload = json.loads(body)
                except ValueError:
                    await _asgi_json(send, 400, {"status": "failed", "retcode": RETCODE_BAD_PARAM})
                    return
                if not isinstance(payload, dict):
                    await _asgi_json(send, 400, {"status": "failed", "retcode": RETCODE_BAD_PARAM})
                    return
            if not payload.get("action"):
                # POST 没带 body.action：把 query 里的参数当作动作参数
                action = query.get("action") or ""
                if not action:
                    await _asgi_json(
                        send,
                        400,
                        {
                            "status": "failed",
                            "retcode": RETCODE_BAD_PARAM,
                            "message": "缺少 action",
                        },
                    )
                    return
                params = {k: v for k, v in query.items() if k not in ("action", "echo")}
                payload = {"action": action, "params": params, "echo": query.get("echo", "")}
            resp = await _handle_ob_api(payload)
            await _asgi_json(send, 200, resp or {})

        config_ = uvicorn.Config(
            app,
            host=node["host"],
            port=node["port"],
            log_level="warning",
            access_log=False,
            lifespan="off",
        )
        server = uvicorn.Server(config_)

        async def serve_http():
            # uvicorn 绑定失败会调用 sys.exit；只让该入口退避，不退出共用循环。
            try:
                await server.serve()
            except SystemExit as exc:
                raise RuntimeError(f"HTTP 监听启动失败，退出码 {exc.code}") from exc

        task = asyncio.create_task(serve_http())
        try:
            # uvicorn 在 serve() 内部才绑定端口：等它真的 started 再报「监听」
            while not server.started:
                if task.done():
                    return task.result()
                await asyncio.sleep(0.05)
            self._state[node["name"]] = "listening"
            log.info(
                f"[OB11] HTTP API {node['name']} 监听 {node['host']}:{node['port']}{path}"
                f"（token={'有' if token else '无'}）"
            )
            await asyncio.shield(task)
        finally:
            # uvicorn 走正常退出路径才会释放监听；即使在等待 started 时也要收回子任务。
            if not task.done():
                server.should_exit = True
                await task

    # ---------- 反向 WS ----------

    async def _run_ws_client(self, node: dict):
        name = node["name"]
        url = node["url"]
        while True:
            if not ob_ids.SELF.user_id():
                self._state[name] = "waiting_identity"
                log.info(f"[OB11] 账号还没认出来，反向 WS {name} 等身份就绪后再连")
                await asyncio.sleep(max(1.0, node["reconnect_interval_ms"] / 1000))
                continue
            error = ""
            try:
                async with websockets.connect(
                    url,
                    additional_headers=handshake_headers(node),
                    max_size=MAX_MESSAGE_SIZE,
                    open_timeout=node["timeout_ms"] / 1000,
                ) as ws:
                    with self._lock:
                        self._clients[name] = ws
                        self._state[name] = "connected"
                        self._errors.pop(name, None)
                    log.info(f"[OB11] 已连上反向 WS {name}: {url}")
                    _notify_status()
                    await self._announce_connect(node, ws)
                    await self._read_ws_client(node, ws)
            except asyncio.CancelledError:
                with self._lock:
                    self._clients.pop(name, None)
                    self._state[name] = "stopped"
                raise
            except Exception as e:  # noqa: BLE001
                error = f"{type(e).__name__}: {e}"
                log.warning(
                    f"[OB11] 反向 WS {name} 断开，{node['reconnect_interval_ms']}ms 后重连：{e}"
                )
            with self._lock:
                self._clients.pop(name, None)
                self._state[name] = "reconnecting"
                self._errors[name] = error
            _notify_status()
            if name in self._retry_now:
                # 刚才是身份变化主动断的：旧握手头已经作废，立刻重连换新的
                self._retry_now.discard(name)
                continue
            await asyncio.sleep(max(1.0, node["reconnect_interval_ms"] / 1000))

    async def _read_ws_client(self, node: dict, ws):
        async for raw in ws:
            if node["role"] == ROLE_EVENT:
                continue
            await _serve_action(ws, raw)

    def refresh_identity(self) -> None:
        """重开反向 WS：``X-Self-ID`` 是握手那一刻定下的，身份变了就得重连。

        可从任意线程调用（账号监视回调就是这么调的），关闭动作排回事件循环。
        """
        with self._lock:
            if not self._started:
                return
            future = asyncio.run_coroutine_threadsafe(self._refresh_identity(), self._loop)
            self._changes.add(future)
        future.add_done_callback(self._change_done)

    async def _refresh_identity(self) -> None:
        for name, ws in list(self._clients.items()):
            self._retry_now.add(name)
            try:
                await ws.close(code=1001, reason="identity changed")
            except Exception as e:  # noqa: BLE001
                log.debug(f"[OB11] 关闭反向 WS {name} 失败：{e}")

    # ---------- HTTP 上报 ----------

    async def _run_http_client(self, node: dict):
        self._state[node["name"]] = "ready"
        log.info(f"[OB11] HTTP 事件上报 {node['name']}: {node['url']}")
        await asyncio.Future()  # 只在 broadcast 时发请求

    # ---------- 推送 ----------

    def broadcast(self, payload: dict) -> int:
        """供桥接线程同步推送事件，返回截止时已确认的投递数。"""
        deadline = time.monotonic() + BROADCAST_TIMEOUT
        with self._lock:
            if not self._started or not self._nodes:
                return 0
            fut = asyncio.run_coroutine_threadsafe(self._broadcast(payload, deadline), self._loop)
            self._broadcasts.add(fut)
        try:
            return fut.result(timeout=max(0, deadline - time.monotonic()) + 1)
        except TimeoutError:
            fut.cancel()
            log.warning("[OB11] 事件循环未在广播期限内返回，已取消推送")
            return 0
        except Exception as e:  # noqa: BLE001
            log.warning(f"[OB11] 事件推送失败：{e}")
            return 0
        finally:
            with self._lock:
                self._broadcasts.discard(fut)

    async def _broadcast(self, payload: dict, deadline: float | None = None) -> int:
        from . import config

        if deadline is None:
            deadline = time.monotonic() + BROADCAST_TIMEOUT
        default = config.OB_MESSAGE_FORMAT
        sends = []
        # 变更期间仅用已生效的入口配置，不能把新入口的事件送给同名旧连接。
        for node in self._nodes:
            if not node["enabled"] or node["role"] == ROLE_API:
                continue
            name = node["name"]
            if self._loop is not None and self._node_conf.get(name) != node:
                continue
            body = format_for_node(payload, node, default)
            if node["type"] == KIND_HTTP_CLIENT:
                sends.append(self._deliver(node, None, body, deadline))
            elif node["type"] == KIND_WS_CLIENT:
                if (ws := self._clients.get(name)) is not None:
                    sends.append(self._deliver(node, ws, body, deadline))
            else:
                for ws in self._connections.get(name, ()):
                    sends.append(self._deliver(node, ws, body, deadline))
        return sum(await asyncio.gather(*sends))

    async def _deliver(self, node: dict, ws, body: dict, deadline: float) -> int:
        # 同一连接跨轮按序写，排队也计入截止时间；不同连接互不占用对方的写锁。
        name = node["name"]
        lock = self._send_locks.setdefault((name, ws), asyncio.Lock())
        try:
            async with asyncio.timeout(deadline - time.monotonic()), lock:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                if self._loop is not None and self._node_conf.get(name) != node:
                    return 0
                if ws is None:
                    timeout = min(node["timeout_ms"], max(1, int(remaining * 1000)))
                    return await self._post_event({**node, "timeout_ms": timeout}, body)
                return int(await _safe_send(ws, body, name))
        except TimeoutError:
            log.warning("[OB11] 入口 %s 广播超时，本条不计成功", name)
        except Exception as e:  # noqa: BLE001
            log.warning("[OB11] 入口 %s 推送失败：%s", name, e)
        return 0

    async def _post_event(self, node: dict, body: dict) -> int:
        name = node["name"]
        # 线程中的 requests 调用无法被协程取消。未退出时不能向同一入口再发下一条。
        if name in self._posts:
            log.warning("[OB11] HTTP 上报 %s 前一次请求尚未结束，本条未发送", name)
            return 0
        headers = {"Content-Type": "application/json"}
        if node["access_token"]:
            headers["Authorization"] = f"Bearer {node['access_token']}"
        expired = threading.Event()
        timeout = node["timeout_ms"] / 1000
        deadline = time.monotonic() + timeout

        def post():
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms > 0 and not expired.is_set():
                return _post_json(node["url"], body, headers, remaining_ms)
            return 0

        request = asyncio.get_running_loop().run_in_executor(None, post)
        self._posts[name] = request

        def done(future):
            if self._posts.get(name) is future:
                self._posts.pop(name)
            if not future.cancelled() and (error := future.exception()) is not None:
                log.warning("[OB11] HTTP 上报 %s 失败：%s", name, error)

        request.add_done_callback(done)
        try:
            return await asyncio.wait_for(asyncio.shield(request), timeout=timeout)
        finally:
            expired.set()

    # ---------- 状态 ----------

    def status(self) -> list[dict]:
        out = []
        with self._lock:
            for node in self._nodes:
                name = node["name"]
                conns = self._connections.get(name, set())
                count = len(conns) + (1 if self._clients.get(name) else 0)
                out.append(
                    {
                        "name": name,
                        "type": node["type"],
                        "enabled": node["enabled"],
                        "role": node["role"],
                        "path": node["path"],
                        "state": self._state.get(name, "stopped"),
                        "connections": count,
                        "target": _target(node),
                        "error": self._errors.get(name, ""),
                        "message_format": node["message_format"] or "（跟随全局）",
                    }
                )
        return out


def _is_loopback_host(value: str) -> bool:
    """Host / Origin 里的主机名是不是本机回环（也用来判断监听地址）。

    只认 127.0.0.0/8、::1 与 localhost。DNS rebinding 把攻击者的域名解析到
    127.0.0.1 时，请求里的 Host 仍是那个域名，会在这里被挡下；空值表示这一头本来
    就没有（非浏览器客户端不发 Origin），不算跨站。
    """
    text = (value or "").strip()
    if not text:
        return True
    if "://" in text:
        text = urlparse(text).hostname or ""
    elif text.startswith("["):
        text = text[1 : text.find("]")] if "]" in text else text
    else:
        text = text.split(":", 1)[0]
    text = text.strip().lower()
    if text == "localhost":
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


async def _asgi_json(send, status: int, payload: dict):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json; charset=utf-8")],
        }
    )
    await send({"type": "http.response.body", "body": body})


def _target(node: dict) -> str:
    if node["type"] in (KIND_WS_SERVER, KIND_HTTP_SERVER):
        return f"{node['host']}:{node['port']}{node['path']}"
    return node["url"]


def _authorize(node: dict, request):
    """WS 握手鉴权：Bearer 头或 ?access_token=。不通过就回 401。"""
    token = node["access_token"]
    if not token:
        return None
    auth = request.headers.get("Authorization", "")
    if auth == f"Bearer {token}":
        return None
    if _query_param(request, "access_token") == token:
        return None
    log.warning(f"[OB11] 入口 {node['name']} 鉴权失败：Authorization={auth!r}")
    from websockets.datastructures import Headers
    from websockets.http11 import Response

    return Response(401, "Unauthorized", Headers({"Connection": "close"}), b"Unauthorized")


def _query_param(request, key: str) -> str:
    """取握手请求的 query 参数（请求对象只给出 path，查询串从 path 里解析）。"""
    path = getattr(request, "path", "") or ""
    values = parse_qs(urlparse(path).query).get(key) or [""]
    return values[0]


async def _serve_action(ws, raw: str):
    """处理一条客户端动作请求，把响应发回同一连接。"""
    from .ob_protocol import _handle_ob_api

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        log.warning("[OB11] 收到无效 JSON")
        return
    if not isinstance(data, dict):
        log.debug(f"[OB11] 收到合法 JSON 但不是对象：{type(data).__name__}")
        return
    try:
        resp = await _handle_ob_api(data)
    except Exception as e:  # noqa: BLE001
        log.error(f"[OB11] 处理 API 异常：{e}")
        resp = {
            "status": "failed",
            "retcode": RETCODE_INTERNAL,
            "data": {},
            "message": f"内部错误：{e}",
            "echo": data.get("echo", ""),
        }
    if resp is not None:
        await _safe_send(ws, resp, "?")


async def _safe_send(ws, payload: dict, name: str) -> bool:
    try:
        # 单帧写超过 SEND_TIMEOUT 就放弃这一条。
        await asyncio.wait_for(
            ws.send(json.dumps(payload, ensure_ascii=False)), timeout=SEND_TIMEOUT
        )
        return True
    except TimeoutError:
        log.warning("[OB11] 入口 %s 单帧写超时，本条不计成功", name)
        return False
    except Exception as e:  # noqa: BLE001
        log.warning(f"[OB11] 入口 {name} 发送失败：{e}")
        return False


def _post_json(url: str, body: dict, headers: dict, timeout_ms: int) -> int:
    import requests

    resp = requests.post(url, json=body, headers=headers, timeout=timeout_ms / 1000)
    if not resp.ok:
        raise RuntimeError(f"HTTP {resp.status_code}")
    return 1


def _notify_status():
    """入口连接/断开都要让面板刷新状态；事件总线在核心侧，这里不回调表现层。"""
    events.notify_status()


# ============ 进程内单例 ============

_manager: NetworkManager | None = None
_manager_lock = threading.Lock()


def manager() -> NetworkManager:
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = NetworkManager()
        return _manager


def broadcast(payload: dict) -> int:
    """推事件的统一入口（旧 ``ws_pool.broadcast`` 的位置）。"""
    return manager().broadcast(payload)
