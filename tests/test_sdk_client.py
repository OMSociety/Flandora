"""客户端走真网络：本地起一个 OneBot 假服务端，验证 echo 关联、事件分发与错误归类。"""

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from flandora_sdk import (
    ApiError,
    AsyncFlandoraWS,
    FlandoraHttp,
    FlandoraWS,
    MessageChain,
    TransportError,
    send_group_broadcast,
)
from flandora_sdk import client as sdk
from websockets.asyncio.server import serve

from flandora.ob_segments import normalize_message


class FakeBridge:
    """最小 OneBot 服务端：按动作名回固定响应，另外推一条事件。"""

    def __init__(self):
        self.received = []
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.port = None
        self.ready = threading.Event()
        self._server = None
        self.connections = 0
        self.close_code = None
        self.waiting = threading.Event()

    def start(self):
        self.thread.start()
        assert self.ready.wait(5), "假服务端没能起来"
        return self

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._serve())
        self.loop.run_forever()

    async def _serve(self):
        self._server = await serve(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        self.ready.set()

    async def _handle(self, ws):
        self.connections += 1
        if self.close_code:
            await ws.close(self.close_code)
            return
        await ws.send(
            json.dumps(
                {
                    "time": 1770000000,
                    "self_id": 1,
                    "post_type": "message",
                    "message_type": "group",
                    "group_id": 1001,
                    "user_id": 2002,
                    "raw_message": "启动后的第一条",
                    "message": [{"type": "text", "data": {"text": "启动后的第一条"}}],
                }
            )
        )
        deferred = None
        async for raw in ws:
            payload = json.loads(raw)
            self.received.append(payload)
            action = payload.get("action")
            echo = payload.get("echo")
            if action == "silent":
                self.waiting.set()
                continue
            if action == "disconnect":
                await ws.close(1011)
                return
            if action == "bad_code":
                await ws.send(json.dumps({"status": "failed", "echo": echo, "retcode": "NA"}))
                continue
            if action == "send_group_msg" and payload["params"].get("group_id") == 9999:
                await ws.close(1011)
                return
            if action in ("pair", "late"):
                data = payload["params"]["index"]
                reply = json.dumps({"status": "ok", "retcode": 0, "echo": echo, "data": data})
                if deferred is None:
                    deferred = reply
                    continue
                frames = (reply, deferred) if action == "pair" else (deferred, reply)
                for frame in frames:
                    await ws.send(frame)
                deferred = None
                continue
            if action == "outer":
                for index in range(2):
                    await ws.send(json.dumps({"post_type": "notice", "index": index}))
            if action == "fail_me":
                await ws.send(
                    json.dumps(
                        {
                            "status": "failed",
                            "retcode": 1404,
                            "message": "这个动作没有实现",
                            "echo": echo,
                        }
                    )
                )
                continue
            data = (
                {"user_id": 1, "nickname": "芙兰朵露"}
                if action == "get_login_info"
                else {"ok": True}
            )
            if action == "get_group_msg_history":
                cursor = payload["params"].get("before_message_id")
                data = {
                    "messages": []
                    if cursor is None
                    else [{"message_id": 71, "card": {"app_type": 19}}],
                    "next_before_message_id": 72 if cursor is None else None,
                }
            elif action == "get_forward_msg":
                data = {"messages": [{"sender": {"nickname": "示例"}, "content": []}]}
            await ws.send(json.dumps({"status": "ok", "retcode": 0, "data": data, "echo": echo}))

    def stop(self):
        if self._server is not None:

            async def _shutdown():
                self._server.close()
                await self._server.wait_closed()

            asyncio.run_coroutine_threadsafe(_shutdown(), self.loop).result(5)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()


@pytest.fixture
def bridge():
    server = FakeBridge().start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def http_bridge():
    """HTTP 服务端；带 token 时校验 Bearer 头。"""

    state = {"requests": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server 的约定
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
            state["requests"].append(payload)
            if self.headers.get("Authorization") != "Bearer secret":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"status":"failed","retcode":1401}')
                return
            action = payload.get("action")
            body = (
                {
                    "status": "failed",
                    "retcode": 1404,
                    "message": "没有",
                    "echo": payload.get("echo"),
                }
                if action == "fail_me"
                else {
                    "status": "ok",
                    "retcode": 0,
                    "data": {"message_id": 9},
                    "echo": payload.get("echo"),
                }
            )
            raw = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_ws_call_returns_data_and_sends_echo(bridge):
    with FlandoraWS(f"ws://127.0.0.1:{bridge.port}", timeout=5) as client:
        info = client.get_login_info()
    assert info == {"user_id": 1, "nickname": "芙兰朵露"}
    assert bridge.received[-1]["action"] == "get_login_info"
    assert bridge.received[-1]["echo"]


def test_ws_api_failure_raises_api_error(bridge):
    with FlandoraWS(f"ws://127.0.0.1:{bridge.port}", timeout=5) as client:
        with pytest.raises(ApiError) as err:
            client.call("fail_me")
    assert err.value.retcode == 1404
    assert "没有实现" in str(err.value)


def test_ws_unsolicited_event_reaches_handler(bridge):
    seen = []
    done = threading.Event()
    with FlandoraWS(f"ws://127.0.0.1:{bridge.port}", timeout=5) as client:
        client.on("message", seen.append)
        client.on("message", lambda event: done.set())
        client.get_login_info()
        assert done.wait(3)
    assert seen and seen[0]["raw_message"] == "启动后的第一条"


def test_sync_concurrent_out_of_order_and_reentrant_events(bridge):
    client = FlandoraWS(f"ws://127.0.0.1:{bridge.port}", timeout=2)
    seen = []
    done = threading.Event()

    @client.on("notice")
    def on_notice(event):
        seen.append((event["index"], client.get_login_info()["user_id"]))
        if len(seen) == 2:
            done.set()

    try:
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda i: client.call("pair", index=i), (1, 2)))
        assert results == [1, 2]
        assert client.call("outer") == {"ok": True}
        assert done.wait(3) and seen == [(0, 1), (1, 1)]
        assert bridge.connections == 1
    finally:
        client.close()


def test_sync_runner_reconnects_without_replaying_an_interrupted_send(bridge):
    client = FlandoraWS(f"ws://127.0.0.1:{bridge.port}", reconnect=True, reconnect_interval=0.02)
    first, second = threading.Event(), threading.Event()
    client.on("message", lambda event: (second if first.is_set() else first).set())
    with ThreadPoolExecutor(1) as pool:
        runner = pool.submit(client.run_forever)
        try:
            assert first.wait(3)
            with pytest.raises(TransportError):
                client.send_group_msg(9999, "示例")
            assert second.wait(3)
            assert client.get_login_info()["user_id"] == 1
        finally:
            client.close()
            runner.result(3)
    assert [p["action"] for p in bridge.received] == ["send_group_msg", "get_login_info"]


def test_sync_close_interrupts_pending_call(bridge):
    client = FlandoraWS(f"ws://127.0.0.1:{bridge.port}", timeout=10)
    with ThreadPoolExecutor(1) as pool:
        runner = pool.submit(client.call, "silent")
        try:
            assert bridge.waiting.wait(3)
        finally:
            client.close()
        with pytest.raises(TransportError, match="关闭"):
            runner.result(3)
    with client:
        assert client.get_login_info()["user_id"] == 1


def test_sync_close_interrupts_redial_backoff(monkeypatch):
    failed = threading.Event()

    def unavailable(*args, **kwargs):
        failed.set()
        raise OSError("服务不可用")

    monkeypatch.setattr(sdk, "sync_connect", unavailable)
    client = FlandoraWS(reconnect=True, reconnect_interval=20)
    with ThreadPoolExecutor(1) as pool:
        runner = pool.submit(client.run_forever)
        try:
            assert failed.wait(3)
        finally:
            client.close()
            runner.result(3)


def test_async_concurrent_calls_share_reader_with_run_forever_and_callbacks(bridge):
    async def exercise():
        client = AsyncFlandoraWS(f"ws://127.0.0.1:{bridge.port}", timeout=2)
        seen = []
        done = asyncio.Event()

        @client.on("notice")
        async def on_notice(event):
            seen.append((event["index"], (await client.get_login_info())["user_id"]))
            if len(seen) == 2:
                done.set()

        runner = asyncio.create_task(client.run_forever())
        try:
            assert await asyncio.gather(*(client.call("pair", index=i) for i in (1, 2))) == [1, 2]
            assert await client.call("outer") == {"ok": True}
            await asyncio.wait_for(done.wait(), 3)
            assert seen == [(0, 1), (1, 1)] and bridge.connections == 1
        finally:
            await client.close()
            await asyncio.wait_for(runner, 3)

    asyncio.run(exercise())


def test_late_response_is_not_a_wildcard_event(bridge):
    seen = []
    with FlandoraWS(f"ws://127.0.0.1:{bridge.port}", timeout=0.4) as client:
        client.on("*", seen.append)
        with pytest.raises(TransportError):
            client.call("late", index=1)
        assert client.call("late", index=2) == 2
    assert [e.get("post_type") for e in seen] == ["message"]


def test_async_unexpected_disconnect_and_explicit_reconnect(bridge):
    async def exercise():
        async with AsyncFlandoraWS(f"ws://127.0.0.1:{bridge.port}") as client:
            runner = asyncio.create_task(client.run_forever())
            with pytest.raises(TransportError):
                await client.call("disconnect")
            with pytest.raises(TransportError):
                await asyncio.wait_for(runner, 3)
            await client.connect()
            assert (await client.get_login_info())["user_id"] == 1
        assert bridge.connections == 2

    asyncio.run(exercise())


def test_async_handler_can_close_client(bridge):
    async def exercise():
        client = AsyncFlandoraWS(f"ws://127.0.0.1:{bridge.port}")
        closed = asyncio.Event()

        @client.on("message")
        async def callback(event):
            await client.close()
            closed.set()

        await asyncio.wait_for(client.run_forever(), 3)
        await asyncio.wait_for(closed.wait(), 3)

    asyncio.run(exercise())


def test_ws_invalid_retcode_does_not_stop_receiver(bridge):
    with FlandoraWS(f"ws://127.0.0.1:{bridge.port}") as client:
        with pytest.raises(TransportError, match="retcode"):
            client.call("bad_code")
        assert client.get_login_info()["user_id"] == 1


def test_async_cancel_timeout_and_disconnect_release_waiters(bridge):
    async def exercise():
        async with AsyncFlandoraWS(f"ws://127.0.0.1:{bridge.port}", timeout=0.4) as client:
            seen = []
            client.on("*", seen.append)
            with pytest.raises(TransportError):
                await client.call("late", index=1)
            assert await client.call("late", index=2) == 2
            cancelled = asyncio.create_task(client.call("silent"))
            await asyncio.sleep(0)
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            failed = await asyncio.gather(
                client.call("silent"), client.call("disconnect"), return_exceptions=True
            )
            assert all(isinstance(e, TransportError) and "关闭" in str(e) for e in failed)
            assert [e.get("post_type") for e in seen] == ["message"]
        assert bridge.connections == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("code", [1000, 1011])
def test_run_forever_reports_abnormal_close(bridge, code):
    bridge.close_code = code
    with FlandoraWS(f"ws://127.0.0.1:{bridge.port}") as client:
        if code == 1000:
            client.run_forever()
        else:
            with pytest.raises(TransportError):
                client.run_forever()


def test_reconnect_recovers_after_failed_redial_and_stops_on_close(bridge, monkeypatch):
    bridge.close_code = 1011
    original = sdk.sync_connect
    attempts = []
    client = FlandoraWS(f"ws://127.0.0.1:{bridge.port}", reconnect=True, reconnect_interval=0.02)

    def connect(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 2:
            bridge.close_code = None
            raise OSError("本次拨号失败")
        return original(*args, **kwargs)

    monkeypatch.setattr(sdk, "sync_connect", connect)
    client.on("message", lambda event: client.close())
    with ThreadPoolExecutor(1) as pool:
        try:
            pool.submit(client.run_forever).result(5)
        finally:
            client.close()
    assert len(attempts) == 3


def test_ws_timeout_raises_transport_error(bridge):
    with FlandoraWS(f"ws://127.0.0.1:{bridge.port}", timeout=0.6) as client:
        started = time.monotonic()
        with pytest.raises(TransportError):
            client.call("silent")
        assert time.monotonic() - started < 5


def test_ws_send_group_msg_normalizes_chain(bridge):
    with FlandoraWS(f"ws://127.0.0.1:{bridge.port}", timeout=5) as client:
        client.send_group_msg(1001, MessageChain().at(2002).text(" 收到"))
    sent = bridge.received[-1]
    assert sent["action"] == "send_group_msg"
    assert sent["params"]["group_id"] == 1001
    assert sent["params"]["message"] == [
        {"type": "at", "data": {"qq": 2002}},
        {"type": "text", "data": {"text": " 收到"}},
    ]


def test_ws_send_by_handle_keeps_the_handle(bridge):
    with FlandoraWS(f"ws://127.0.0.1:{bridge.port}", timeout=5) as client:
        client.send_private_msg(" wxid_zhangsan ", "hi")
        client.send_group_msg("50071592949@chatroom", "hi")
    assert bridge.received[-2]["params"]["user_id"] == "wxid_zhangsan"
    assert bridge.received[-1]["params"]["group_id"] == "50071592949@chatroom"


def test_query_helpers_send_only_selected_filters(bridge):
    with FlandoraWS(f"ws://127.0.0.1:{bridge.port}", timeout=5) as client:
        client.get_recent_contact()
        client.get_forward_msg(72)
        client.get_group_msg_history(" 123@chatroom ", 5, before_message_id=72, keyword="通知")
        client.get_friend_msg_history(42)
    assert [(p["action"], p["params"]) for p in bridge.received] == [
        ("get_recent_contact", {"count": 10}),
        ("get_forward_msg", {"id": "72"}),
        (
            "get_group_msg_history",
            {"group_id": "123@chatroom", "count": 5, "before_message_id": 72, "keyword": "通知"},
        ),
        ("get_friend_msg_history", {"user_id": 42, "count": 20}),
    ]


def test_history_follows_empty_page_cursor_then_expands_forward(bridge):
    with FlandoraWS(f"ws://127.0.0.1:{bridge.port}") as client:
        page = client.get_group_msg_history(42, keyword="通知")
        assert page["messages"] == [] and page["next_before_message_id"] == 72
        page = client.get_group_msg_history(
            42, keyword="通知", before_message_id=page["next_before_message_id"]
        )
        card = page["messages"][0]
        assert card["card"]["app_type"] == 19 and page["next_before_message_id"] is None
        assert (
            client.get_forward_msg(card["message_id"])["messages"][0]["sender"]["nickname"]
            == "示例"
        )
    assert bridge.received[-1]["params"] == {"id": "71"}


@pytest.mark.parametrize(
    "action,target",
    [
        ("send_private_msg", {"user_id": 42}),
        ("send_group_msg", {"group_id": 7}),
        ("send_msg", {"message_type": "group", "group_id": 7}),
    ],
)
def test_auto_escape_matches_direct_call(bridge, action, target):
    text = "示例 &amp; &#91;[CQ:at,qq=42]"
    with FlandoraWS(f"ws://127.0.0.1:{bridge.port}") as client:
        send = getattr(client, action)
        send(message=text, auto_escape=True, **target)
        client.call(action, message=text, auto_escape=True, **target)
        send(message=text, auto_escape=False, **target)
        send(message=MessageChain().at(42), auto_escape=True, **target)

    def segments(request):
        params = request["params"]
        return normalize_message(params["message"], auto_escape=params["auto_escape"])

    literal, direct, parsed, chain = map(segments, bridge.received)
    assert literal == direct == [{"type": "text", "data": {"text": text}}]
    assert parsed[-1]["type"] == chain[0]["type"] == "at"


def test_sync_broadcast_rejects_async_before_first_send(monkeypatch):
    client = AsyncFlandoraWS()
    calls = []
    monkeypatch.setattr(client, "send_group_msg", lambda *args: calls.append(args))
    with pytest.raises(TypeError):
        send_group_broadcast(client, [1, 2], "示例")
    assert not calls


def test_sync_broadcast_returns_results(bridge):
    with FlandoraWS(f"ws://127.0.0.1:{bridge.port}") as client:
        assert send_group_broadcast(client, [1, 2], "示例") == [
            (1, {"ok": True}),
            (2, {"ok": True}),
        ]


def test_ws_connect_refused_is_transport_error():
    client = FlandoraWS("ws://127.0.0.1:1", timeout=0.5)
    with pytest.raises(TransportError):
        client.connect()


def test_http_call_round_trip(http_bridge):
    base_url, state = http_bridge
    with FlandoraHttp(base_url, token="secret", timeout=5) as client:
        data = client.call(
            "send_private_msg", user_id=2002, message=[{"type": "text", "data": {"text": "hi"}}]
        )
    assert data == {"message_id": 9}
    assert state["requests"][-1]["action"] == "send_private_msg"


@pytest.mark.parametrize("action", ["send_msg", "send_group_msg", "send_private_msg"])
def test_submitted_send_returns_data_without_message_id(action):
    payload = {"status": "async", "retcode": 1, "data": {"submitted_segments": 2}}
    assert sdk._check(action, payload) == {"submitted_segments": 2}


@pytest.mark.parametrize(
    ("action", "status", "retcode"),
    [
        ("get_status", "async", 1),
        ("send_group_msg", "async", 0),
        ("send_group_msg", "failed", 1),
    ],
)
def test_only_async_submitted_send_is_accepted(action, status, retcode):
    with pytest.raises(ApiError):
        sdk._check(action, {"status": status, "retcode": retcode, "message": "未确认"})


def test_http_api_failure_raises_api_error(http_bridge):
    base_url, _ = http_bridge
    with FlandoraHttp(base_url, token="secret", timeout=5) as client:
        with pytest.raises(ApiError):
            client.call("fail_me")


def test_http_wrong_token_keeps_the_retcode(http_bridge):
    """401 也带着 OneBot 错误体回来：retcode 要留住，调用方才能按 retcode 分流。"""
    base_url, _ = http_bridge
    with FlandoraHttp(base_url, token="wrong", timeout=5) as client:
        with pytest.raises(ApiError) as err:
            client.call("get_status")
    assert err.value.retcode == 1401


def test_http_unreachable_is_transport_error():
    """D-10：连不上时给一句人话，别把 urllib3 的内部结构摊给用户。"""
    with FlandoraHttp("http://127.0.0.1:1/", timeout=0.5) as client:
        with pytest.raises(TransportError) as err:
            client.call("get_status")

    text = str(err.value)
    assert "HTTPConnectionPool" not in text
    assert "Max retries" not in text
    assert "NewConnectionError" not in text
    assert "http://127.0.0.1:1/" in text  # 地址留着，用户才知道往哪连
    assert "确认桥接已启动" in text
    assert isinstance(err.value.__cause__, requests.RequestException)


def _error_server(status, body, content_type="text/plain"):
    """只回固定错误的 HTTP 服务端，用来验 SDK 对非 OneBot 错误的归类。"""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server 的约定
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_http_400_with_onebot_body_keeps_the_message():
    body = json.dumps(
        {"status": "failed", "retcode": 1406, "message": "本地库里没有 wxid_x 的资料"}
    ).encode("utf-8")
    server, thread = _error_server(400, body, "application/json")
    try:
        with FlandoraHttp(f"http://127.0.0.1:{server.server_address[1]}/", timeout=5) as client:
            with pytest.raises(ApiError) as err:
                client.call("get_stranger_info", user_id=1)
        assert err.value.retcode == 1406
        assert "本地库里没有" in str(err.value)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


@pytest.mark.parametrize("status", [200, 400])
def test_invalid_retcode_is_a_protocol_error(status, monkeypatch):
    response = requests.Response()
    response.status_code = status
    with FlandoraHttp() as client:
        monkeypatch.setattr(client._session, "post", lambda *args, **kwargs: response)
        for code in ("NA", None, [], False, 1.5):
            response._content = json.dumps({"status": "failed", "retcode": code}).encode()
            with pytest.raises(TransportError, match="retcode"):
                client.get_status()
        response._content = b'{"status":"failed","retcode":"1406","message":"absent"}'
        with pytest.raises(ApiError) as exc:
            client.get_status()
        assert exc.value.retcode == 1406 and exc.value.message == "absent"


def test_http_error_without_onebot_body_is_a_transport_error():
    server, thread = _error_server(502, b"<html>bad gateway</html>", "text/html")
    try:
        with FlandoraHttp(f"http://127.0.0.1:{server.server_address[1]}/", timeout=5) as client:
            with pytest.raises(TransportError) as err:
                client.call("get_status")
        assert "502" in str(err.value) and "bad gateway" in str(err.value)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
