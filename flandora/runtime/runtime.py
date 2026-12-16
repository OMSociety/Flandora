"""桥接运行期对象的唯一持有者。

发送器、桥接实例、OneBot 入口的占用状态、新版本提示都比一次请求活得久、又比
进程短，统一收在 :class:`AppRuntime` 上：读写都过同一个锁，调用方拿到的始终是
同一份事实。

架构边界：进程级状态只允许放在 ``flandora/runtime/``（本对象与
``lifecycle.LIFECYCLE``），其它模块不得自建共享状态。
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any, NamedTuple

from .lifecycle import LIFECYCLE

if TYPE_CHECKING:
    # 只为类型可读：运行期 import 会与 bridge_core → runtime 形成环
    from ..bridge_core import Flandora
    from ..domain.store import Store
    from ..domain.window import Sender


class WebListener(NamedTuple):
    host: str
    port: int
    tls: bool

    @classmethod
    def configured(cls) -> WebListener:
        from .. import config

        return cls(config.WEB_BIND_HOST, config.WEB_PORT, bool(config.WEBUI_TLS))


class AppRuntime:
    """桥接运行期可变对象的持有者；读写都过内部锁。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sender: Sender | None = None
        self._bridge: Flandora | None = None
        self._store: Store | None = None
        self._ob_server_claimed = False
        self._update_available: dict[str, Any] | None = None
        # 操作锁跨下载和安装握手持有；进度快照只占用短锁，轮询不等下载结束。
        self.update_lock = threading.Lock()
        self._update_job: dict[str, Any] = {}
        self._web_listener: WebListener | None = None

    @property
    def web_listener(self) -> WebListener | None:
        with self._lock:
            return self._web_listener

    @web_listener.setter
    def web_listener(self, value: WebListener | None) -> None:
        with self._lock:
            self._web_listener = value

    @property
    def sender(self) -> Sender | None:
        """当前的发送器；桥接没起或还没初始化完时为 None。"""
        with self._lock:
            return self._sender

    @sender.setter
    def sender(self, value: Sender | None) -> None:
        with self._lock:
            self._sender = value

    def publish_sender(self, cancelled: threading.Event, sender: Sender) -> None:
        """窗口查找可能跨轮才返回；检查和写入不能被停止时的清理分开。"""
        with self._lock:
            if not cancelled.is_set():
                self._sender = sender

    def publish_bridge(self, cancelled: threading.Event, bridge: Flandora) -> None:
        with self._lock:
            if not cancelled.is_set():
                self._bridge = bridge

    def publish_store(self, cancelled: threading.Event, store: Store) -> None:
        with self._lock:
            if not cancelled.is_set():
                self._store = store

    def clear_bridge(self) -> None:
        """本轮已取消，在允许下一轮启动前撤回这轮发布的所有对象。"""
        with self._lock:
            self._sender = self._bridge = self._store = None

    @property
    def bridge(self) -> Flandora | None:
        """当前的桥接实例（``bridge_core.Flandora``）；收件线程未就绪时为 None。"""
        with self._lock:
            return self._bridge

    @bridge.setter
    def bridge(self, value: Flandora | None) -> None:
        with self._lock:
            self._bridge = value

    @property
    def store(self) -> Store | None:
        """当前收件源的本地库只读视图；收件源未就绪时为 None。

        收件循环（``bridge_core.listen_local_db``）初始化成功才发布，
        停止或重试时清空。昵称、名册、历史查询都读这一份，避免「桥接实例上挂着
        一个旧 store、面板却看到另一份」。
        """
        with self._lock:
            return self._store

    @store.setter
    def store(self, value: Store | None) -> None:
        with self._lock:
            self._store = value

    def claim_ob_server(self) -> bool:
        """原子 test-and-set：拿到 OneBot 入口所有权时返回 True，已有线程时返回 False。"""
        with self._lock:
            if self._ob_server_claimed:
                return False
            self._ob_server_claimed = True
            return True

    def release_ob_server(self) -> None:
        """交还 OneBot 入口所有权（线程退出时调用）。"""
        with self._lock:
            self._ob_server_claimed = False

    @property
    def update_available(self) -> dict[str, Any] | None:
        """后台查到的新版本信息；没有新版或还没查到时为 None。"""
        with self._lock:
            return self._update_available

    @update_available.setter
    def update_available(self, value: dict[str, Any] | None) -> None:
        with self._lock:
            self._update_available = value

    @property
    def update_job(self) -> dict[str, Any]:
        with self._lock:
            return self._update_job.copy()

    @update_job.setter
    def update_job(self, value: dict[str, Any]) -> None:
        with self._lock:
            self._update_job = value.copy()

    def online_flags(self) -> dict[str, bool]:
        """``online`` 与 ``good`` 的唯一判定：心跳与 ``get_status`` 共用这一份。

        online = 桥接已起、未暂停，且收件侧实例已挂上；good 再要求发送器就绪。
        两处各自判一次会让同一个暂停状态在两个接口里说法不同。
        """
        snap = LIFECYCLE.snapshot()
        with self._lock:
            bridge_ready = self._bridge is not None
            sender_ready = self._sender is not None
            store_ready = self._store is not None
        online = snap.is_online and bridge_ready and store_ready
        return {"online": online, "good": online and sender_ready}


RUNTIME = AppRuntime()
