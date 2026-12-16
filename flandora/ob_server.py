"""OneBot v11 网络入口的起停器。

入口本身（HTTP 服务端 / WS 服务端 / 反向 WS / HTTP 上报）在 ``ob_network`` 里。
这里只持有一个专用事件循环线程：``start()`` 把 ``config.OB_NETWORKS`` 交给管理器，
等服务端入口真的进入监听才报成功，``stop()`` 通知循环停下、等线程退出并释放端口。

只有 ``ONEBOT_SERVER`` 一个实例：启停必须成对，入口线程不允许无人持有地空转。
"""

from __future__ import annotations

import asyncio
import logging
import threading

from . import config, ob_network
from .runtime import RUNTIME

log = logging.getLogger("flandora")

# start() 等入口就绪的上限；事件循环与监听套接字本该在毫秒级就绪
START_TIMEOUT = 5.0


class OneBotServer:
    """OneBot 网络入口线程的唯一持有者。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._startup = threading.Event()
        self._startup_ok = False
        self._shutdown = asyncio.Event()

    def start(self) -> bool:
        """起线程并等入口就绪；线程已在跑或起不来时返回 False。"""
        with self._lock:
            if not RUNTIME.claim_ob_server():
                return False
            self._startup = startup = threading.Event()
            self._shutdown = asyncio.Event()
            self._startup_ok = False
            self._thread = threading.Thread(target=self._run, daemon=True, name="ob11-server")
            try:
                self._thread.start()
            except RuntimeError:
                self._thread = None
                RUNTIME.release_ob_server()
                log.exception("[OB11] 无法启动入口线程")
                return False
        signaled = startup.wait(timeout=START_TIMEOUT)
        if not signaled:
            log.error("[OB11] 网络入口 %.1f 秒内未就绪，放弃启动", START_TIMEOUT)
        with self._lock:
            if self._startup is not startup:
                return False
            if signaled and self._startup_ok:
                return True
            thread = self._request_stop()
        if thread is not None:
            thread.join(START_TIMEOUT)
        return False

    def _request_stop(self) -> threading.Thread | None:
        """持锁调用。唤醒等待者，不打断入口管理器正在进行的异步收尾。"""
        thread = self._thread
        if thread is None or not thread.is_alive():
            return None
        if self._loop is None:
            self._shutdown.set()  # 线程尚未发布事件循环，还没有异步等待者
        else:
            self._loop.call_soon_threadsafe(self._shutdown.set)
        return thread

    def stop(self, timeout: float = 5.0) -> bool:
        """通知事件循环停下并等线程退出；线程没在跑时返回 False。

        返回 False 也可能是「已通知但线程超时未退」。超时后保留线程引用，
        再次调用仍可等待同一轮停止完成。
        """
        with self._lock:
            thread = self._request_stop()
        if thread is None:
            return False
        thread.join(timeout)
        if thread.is_alive():
            log.error("[OB11] 网络入口线程 %.1f 秒内未退出", timeout)
            return False
        return True

    def is_running(self) -> bool:
        with self._lock:
            thread = self._thread
        return thread is not None and thread.is_alive()

    # ---------------------------------------------------------------- 线程体

    def _run(self) -> None:
        """入口线程：建循环 → 配入口 → 等监听就绪 → 常驻；循环停下后收尾。"""
        try:
            asyncio.run(self._serve())
        except Exception as e:  # noqa: BLE001
            log.exception("[OB11] 网络入口线程异常：%s", e)
        finally:
            with self._lock:
                self._startup.set()
                RUNTIME.release_ob_server()

    async def _serve(self) -> None:
        mgr = ob_network.manager()
        loop = asyncio.get_running_loop()
        with self._lock:
            self._loop = loop
        try:
            if self._shutdown.is_set():
                return
            mgr.configure(config.OB_NETWORKS)
            mgr.start(loop)
            for node in mgr.nodes():
                log.info(
                    f"[OB11] 入口 {node['name']}（{node['type']}，role={node['role']}，"
                    f"{'启用' if node['enabled'] else '未启用'}）"
                )
            ready, pending = await self._await_ready(mgr)
            if not ready:
                if not self._shutdown.is_set():
                    log.error(
                        "[OB11] 网络入口未在 %.1f 秒内就绪：%s", START_TIMEOUT, "、".join(pending)
                    )
                return
            self._startup_ok = True
            self._startup.set()
            await self._shutdown.wait()
        finally:
            with self._lock:
                self._loop = None
                self._startup_ok = False
                self._startup.set()
            await mgr.stop()

    async def _await_ready(self, mgr) -> tuple[bool, list[str]]:
        """等到服务端入口都进入监听，或超时。

        「线程起来了」不等于「端口在听」：绑不上端口时入口会退避重试，
        这时启动方若已经报成功，面板上是一个假运行状态。
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + START_TIMEOUT
        while not self._shutdown.is_set():
            ready, pending = mgr.local_readiness()
            if ready:
                return True, []
            if loop.time() >= deadline:
                return False, pending
            await asyncio.sleep(0.05)
        return False, []


ONEBOT_SERVER = OneBotServer()
