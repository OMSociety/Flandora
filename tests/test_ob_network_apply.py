"""保存网络入口后立刻生效：新增的起、删掉的停、改过的重建、没动的不动。

入口改动要当场生效：面板上那条「待保存」写的就是「文件里有、运行态里没有」。
用回环端口验证四种入口变更和配置保存链路，用门闩控制多次保存与停止的交叠。
"""

import asyncio
import socket
import threading

import pytest

from flandora import config, ob_network, ob_server


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _node(port: int, name: str = "default", **extra) -> dict:
    return ob_network.normalize_node(
        {"type": "ws_server", "name": name, "host": "127.0.0.1", "port": port, **extra}, 0
    )


async def _wait_listening(mgr: ob_network.NetworkManager, names: list[str]) -> None:
    """等到「正在监听的入口正好是这几个」为止。"""
    for _ in range(300):
        live = sorted(n["name"] for n in mgr.status() if n["state"] == "listening")
        if live == sorted(names):
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"入口状态没到位：{mgr.status()}")


def test_apply_starts_stops_and_rebuilds_entries():
    from websockets.asyncio.client import connect

    async def main():
        first, second, moved = _free_port(), _free_port(), _free_port()
        mgr = ob_network.NetworkManager()
        mgr.configure([_node(first)])
        mgr.start(asyncio.get_running_loop())
        try:
            await _wait_listening(mgr, ["default"])

            # 新增一条入口：保存后立刻监听，不必重启桥接
            await asyncio.wrap_future(mgr.apply([_node(first), _node(second, "extra")]))
            await _wait_listening(mgr, ["default", "extra"])

            # 改端口：那条入口按新配置重建
            await asyncio.wrap_future(mgr.apply([_node(moved), _node(second, "extra")]))
            await _wait_listening(mgr, ["default", "extra"])
            targets = {n["name"]: n["target"] for n in mgr.status()}
            assert targets["default"] == f"127.0.0.1:{moved}/"
            assert targets["extra"] == f"127.0.0.1:{second}/"

            # 没变的入口不重建：连着的客户端不会被一次保存踢下线
            async with connect(f"ws://127.0.0.1:{moved}/", open_timeout=10) as ws:
                await asyncio.wait_for(ws.recv(), timeout=10)  # lifecycle(connect)
                await asyncio.wrap_future(mgr.apply([_node(moved)]))
                assert [n["connections"] for n in mgr.status()] == [1]
                await asyncio.wait_for(ws.ping(), timeout=10)  # 连接还是活的

            # 删掉一条：连接与监督任务一起收掉
            await asyncio.wrap_future(mgr.apply([]))
            await _wait_listening(mgr, [])
            assert mgr.status() == []

            # 停用：留在配置里但不监听
            await asyncio.wrap_future(mgr.apply([_node(moved, enabled=False)]))
            states = {n["name"]: n["state"] for n in mgr.status()}
            assert states == {"default": "disabled"}
        finally:
            await mgr.stop()

    asyncio.run(main())


def test_apply_before_start_only_records_the_config():
    """入口线程还没起来时 apply 不排任务，只把配置镜像换掉。"""
    mgr = ob_network.NetworkManager()
    mgr.configure([_node(1)])

    assert mgr.apply([_node(2, "extra")]) is None
    assert [n["name"] for n in mgr.status()] == ["extra"]


@pytest.mark.parametrize("stop_during_change", [False, True])
def test_overlapping_changes_drain_before_stop(monkeypatch, stop_during_change):
    async def main():
        closing, release = asyncio.Event(), asyncio.Event()
        live = set()
        started = []
        mgr = ob_network.NetworkManager()

        class Client:
            async def close(self, **kwargs):
                closing.set()
                await release.wait()

        async def serve(node):
            path = node["path"]
            started.append(path)
            live.add(path)
            try:
                await asyncio.Future()
            finally:
                live.remove(path)

        monkeypatch.setattr(mgr, "_supervise", serve)
        mgr.configure([_node(1, path="/a")])
        mgr.start(asyncio.get_running_loop())
        await asyncio.sleep(0)
        mgr._connections["default"].add(Client())
        first = mgr.apply([_node(1, path="/b")])
        await asyncio.wait_for(closing.wait(), timeout=2)
        second = mgr.apply([_node(1, path="/c")])
        stop = asyncio.create_task(mgr.stop()) if stop_during_change else None
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(asyncio.wrap_future(first), asyncio.wrap_future(second))
        if stop is not None:
            await stop
            assert started == ["/a"]
        else:
            assert live == {"/c"}
            assert started == ["/a", "/c"]
            assert mgr._node_conf["default"]["path"] == mgr.status()[0]["path"] == "/c"
            await mgr.stop()
        assert not live and not mgr._node_tasks
        assert mgr.status()[0]["state"] == "stopped"

    asyncio.run(asyncio.wait_for(main(), timeout=5))


def test_stop_clears_listener_readiness():
    async def main():
        mgr = ob_network.NetworkManager()
        mgr.configure([_node(_free_port()), _node(1, "off", enabled=False)])
        mgr.start(asyncio.get_running_loop())
        try:
            await _wait_listening(mgr, ["default"])
            assert mgr.local_readiness() == (True, [])
        finally:
            await mgr.stop()
        assert mgr.local_readiness() == (False, ["default"])
        assert [(s["state"], s["connections"], s["error"]) for s in mgr.status()] == [
            ("stopped", 0, ""),
            ("disabled", 0, ""),
        ]

    asyncio.run(main())


def test_repeated_stop_waits_for_inflight_change(monkeypatch):
    closing, release, done = threading.Event(), threading.Event(), threading.Event()
    mgr = ob_network.NetworkManager()
    srv = ob_server.OneBotServer()

    async def serve(node):
        mgr._state[node["name"]] = "listening"
        try:
            await asyncio.Future()
        finally:
            closing.set()
            await asyncio.to_thread(release.wait, 3)
            done.set()

    monkeypatch.setattr(ob_network, "manager", lambda: mgr)
    monkeypatch.setattr(config, "OB_NETWORKS", [_node(1)])
    monkeypatch.setattr(mgr, "_supervise", serve)
    assert srv.start()
    try:
        change = mgr.apply([_node(2)])
        assert closing.wait(2)
        assert not srv.stop(timeout=0.1)
        assert not srv.stop(timeout=0.1)
    finally:
        release.set()
        srv.stop()
    assert done.is_set() and change.done()
    assert not srv.is_running() and not mgr._node_tasks
    assert mgr.loop is None


def test_http_startup_is_owned_until_retirement(monkeypatch):
    import uvicorn

    async def main():
        mgr = ob_network.NetworkManager()
        starting, finished = asyncio.Event(), asyncio.Event()

        async def serve(server):
            starting.set()
            while not server.should_exit:
                await asyncio.sleep(0.01)
            finished.set()

        monkeypatch.setattr(uvicorn.Server, "serve", serve)
        node = ob_network.normalize_node(
            {"type": "http_server", "port": 1, "access_token": "tk"}, 0
        )
        mgr.configure([node])
        mgr.start(asyncio.get_running_loop())
        try:
            await asyncio.wait_for(starting.wait(), timeout=1)
            await asyncio.wrap_future(mgr.apply([]))
            assert finished.is_set()
        finally:
            await mgr.stop()

    asyncio.run(asyncio.wait_for(main(), timeout=3))


def test_interval_change_restarts_the_wait(monkeypatch):
    async def main():
        waits, beats = asyncio.Queue(), []
        mgr = ob_network.NetworkManager()
        node = _node(1)

        async def wait(interval):
            tick = asyncio.Event()
            waits.put_nowait((interval, tick))
            await tick.wait()

        async def serve(node):
            await asyncio.Future()

        async def capture(payload):
            if payload.get("meta_event_type") == "heartbeat":
                beats.append(payload["interval"])

        monkeypatch.setattr(asyncio, "sleep", wait)
        monkeypatch.setattr(mgr, "_supervise", serve)
        monkeypatch.setattr(mgr, "_broadcast", capture)
        monkeypatch.setattr(config, "OB_HEARTBEAT_SECONDS", 3600)
        mgr.configure([node])
        mgr.start(asyncio.get_running_loop())
        try:
            assert (await waits.get())[0] == 3600
            for seconds in (5, 30, 0, 10):
                monkeypatch.setattr(config, "OB_HEARTBEAT_SECONDS", seconds)
                await asyncio.wrap_future(mgr.apply([node]))
                if not seconds:
                    assert mgr._heartbeat_task is None and waits.empty()
                    continue
                delay, tick = await asyncio.wait_for(waits.get(), timeout=1)
                assert delay == seconds
                tick.set()
                assert (await waits.get())[0] == seconds
            assert beats == [5, 30, 10]
        finally:
            await mgr.stop()

    asyncio.run(asyncio.wait_for(main(), timeout=5))


def test_saving_config_applies_entries_live(tmp_path):
    """保存 ob_networks 后运行态立刻多出那条入口。"""

    async def main():
        port = _free_port()
        with config.temporary(tmp_path / "config.json") as store:
            mgr = ob_network.NetworkManager()
            mgr.configure([])
            mgr.start(asyncio.get_running_loop())
            try:
                assert mgr.status() == []
                store.update(
                    {
                        "ob_networks": [
                            {
                                "type": "ws_server",
                                "name": "saved",
                                "host": "127.0.0.1",
                                "port": port,
                            }
                        ]
                    }
                )
                await _wait_listening(mgr, ["saved"])
            finally:
                await mgr.stop()

    asyncio.run(main())


def test_saving_heartbeat_interval_starts_the_heartbeat_task(tmp_path):
    """心跳从 0 改成非 0 要当场起步：面板承诺这一项热生效。"""

    async def main():
        with config.temporary(tmp_path / "config.json") as store:
            port = _free_port()
            store.update({"ob_heartbeat_seconds": 0})
            mgr = ob_network.NetworkManager()
            mgr.configure([_node(port)])
            mgr.start(asyncio.get_running_loop())
            try:
                await _wait_listening(mgr, ["default"])
                assert mgr._heartbeat_task is None, "0 秒时不该有心跳任务"

                store.update({"ob_heartbeat_seconds": 5})
                for _ in range(150):
                    if mgr._heartbeat_task is not None:
                        break
                    await asyncio.sleep(0.02)
                assert mgr._heartbeat_task is not None, "改了心跳间隔，任务没起步"

                store.update({"ob_heartbeat_seconds": 0})
                for _ in range(150):
                    if mgr._heartbeat_task is None:
                        break
                    await asyncio.sleep(0.02)
                assert mgr._heartbeat_task is None, "改回 0 之后任务没停"
            finally:
                await mgr.stop()

    asyncio.run(main())
