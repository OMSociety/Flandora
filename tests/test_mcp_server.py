"""MCP 服务的协议层：模式闸门、工具清单、stdio 传输。

不连真桥接：`query_action` / `invoke_action` 的成功路径由 `tests/test_mcp_client.py`
用本地 HTTP 假服务端覆盖，这里只测「该拒的拒」与「该给的给」。
"""

import io
import json
import os
import subprocess
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MCP_ROOT = os.path.join(REPO_ROOT, "mcp", "python")
if MCP_ROOT not in sys.path:
    sys.path.insert(0, MCP_ROOT)

from flandora_mcp import __version__, server

from flandora import action_catalog


def make_config(mode="docs", endpoint="", token="", timeout_ms=30000):
    config = server.Config.__new__(server.Config)
    config.mode = mode
    config.endpoint = endpoint
    config.token = token
    config.timeout = max(1.0, timeout_ms / 1000.0)
    return config


def rpc(config, method, params=None):
    request = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        request["params"] = params
    return server.handle(config, request)


def catalog_tool(tool, **arguments):
    response = rpc(make_config(), "tools/call", {"name": tool, "arguments": arguments})
    result = response["result"]
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


def test_initialize_reports_mode_and_version():
    response = rpc(make_config("docs"), "initialize", {"protocolVersion": "2024-11-05"})
    result = response["result"]
    assert result["protocolVersion"] == server.PROTOCOL_VERSION
    assert result["serverInfo"]["name"] == "flandora-mcp"
    assert result["serverInfo"]["version"] == __version__
    assert "docs 模式" in result["instructions"]


def test_initialized_notification_has_no_response():
    assert (
        server.handle(make_config(), {"jsonrpc": "2.0", "method": "notifications/initialized"})
        is None
    )


@pytest.mark.parametrize(
    "mode,extra",
    [("docs", []), ("read", ["query_action"]), ("write", ["query_action", "invoke_action"])],
)
def test_tools_available_by_mode(mode, extra):
    response = rpc(make_config(mode), "tools/list")
    names = [tool["name"] for tool in response["result"]["tools"]]
    assert names == ["list_actions", "get_action", "search_actions", "list_categories", *extra]


def test_list_actions_can_filter_by_category_and_implementation():
    payload = catalog_tool("list_actions", category="消息")
    assert payload["total"] >= 3
    assert {a["category"] for a in payload["actions"]} == {"消息"}

    payload = catalog_tool("list_actions", implemented_only=True)
    assert payload["actions"] and all(a["implemented"] for a in payload["actions"])
    reads = {a["name"] for a in payload["actions"] if a["readOnly"]}
    assert {"get_recent_contact", "get_forward_msg"} <= reads


def test_get_action_carries_wip_reason_for_unimplemented():
    payload = catalog_tool("get_action", name="set_group_kick")
    assert payload["implemented"] is False
    assert payload["wip"]


def test_get_action_accepts_alias():
    payload = catalog_tool("get_action", name="get_friend_info")
    assert payload["name"] == "get_friend_info"
    assert "get_stranger_info" in payload["summary"]
    assert payload["params"] == server.catalog.get("get_stranger_info")["params"]


def test_get_action_exposes_complete_catalog_including_param_defaults():
    for spec in action_catalog.catalog_dict()["actions"]:
        assert catalog_tool("get_action", name=spec["name"]) == spec, spec["name"]


def test_get_action_unknown_is_error():
    response = rpc(
        make_config(), "tools/call", {"name": "get_action", "arguments": {"name": "nope"}}
    )
    assert response["result"]["isError"] is True


def test_search_and_categories():
    assert catalog_tool("search_actions", query="群")["total"] > 0
    payload = catalog_tool("list_categories")
    assert sum(item["count"] for item in payload["categories"]) == len(server.catalog.ACTIONS)


def test_query_action_without_endpoint_explains_what_is_missing():
    response = rpc(
        make_config("read"),
        "tools/call",
        {"name": "query_action", "arguments": {"action": "get_group_list"}},
    )
    assert "FLANDORA_MCP_ENDPOINT" in response["result"]["content"][0]["text"]


def test_query_action_refuses_write_actions():
    response = rpc(
        make_config("read", endpoint="http://127.0.0.1:1/"),
        "tools/call",
        {"name": "query_action", "arguments": {"action": "send_group_msg"}},
    )
    assert response["result"]["isError"] is True
    assert "只读" in response["result"]["content"][0]["text"]


def test_docs_mode_refuses_direct_queries_even_with_endpoint(monkeypatch):
    def unexpected_call(*args):
        raise AssertionError("docs 模式不能请求桥接")

    monkeypatch.setattr(server.client, "call", unexpected_call)
    response = rpc(
        make_config("docs", endpoint="http://127.0.0.1:1/"),
        "tools/call",
        {"name": "query_action", "arguments": {"action": "get_recent_contact"}},
    )
    assert response["result"]["isError"] is True
    assert "docs 模式" in response["result"]["content"][0]["text"]


def test_unknown_tool_and_unknown_method():
    unknown = rpc(make_config(), "tools/call", {"name": "nuke", "arguments": {}})
    assert unknown["result"]["isError"] is True
    assert (
        server.handle(make_config(), {"jsonrpc": "2.0", "id": 9, "method": "nope"})["error"]["code"]
        == -32601
    )


def test_arguments_must_be_object():
    response = rpc(make_config(), "tools/call", {"name": "list_actions", "arguments": ["x"]})
    assert response["error"]["code"] == -32602


def test_resources_expose_the_catalog():
    listing = rpc(make_config(), "resources/list")
    assert listing["result"]["resources"][0]["uri"] == "flandora://onebot/actions"

    read = rpc(make_config(), "resources/read", {"uri": "flandora://onebot/actions"})
    payload = json.loads(read["result"]["contents"][0]["text"])
    assert len(payload["actions"]) == len(server.catalog.ACTIONS)

    missing = rpc(make_config(), "resources/read", {"uri": "flandora://nope"})
    assert missing["error"]["code"] == -32602


def test_stdio_transport_answers_line_by_line():
    stdin = io.StringIO(
        '{"jsonrpc":"2.0","id":1,"method":"initialize"}\n'
        "\n"
        '{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n'
        "not json\n"
    )
    stdout = io.StringIO()
    server.serve(make_config(), stdin, stdout)
    lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert lines[0]["id"] == 1 and "serverInfo" in lines[0]["result"]
    assert lines[1]["id"] == 2 and lines[1]["result"]["tools"]
    assert lines[2]["error"]["code"] == -32700


def test_stdio_uses_utf8_pipes_even_on_gbk_hosts():
    requests = (
        '{"jsonrpc":"2.0","id":1,"method":"initialize"}\n'
        '{"jsonrpc":"2.0","id":2,"method":"tools/call",'
        '"params":{"name":"search_actions","arguments":{"query":"消息"}}}\n'
    )
    env = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "PATH")}
    env.update(PYTHONIOENCODING="gbk", PYTHONUTF8="0", PYTHONPATH=MCP_ROOT)
    result = subprocess.run(
        [sys.executable, "-B", "-m", "flandora_mcp.server"],
        input=requests.encode("utf-8"),
        capture_output=True,
        timeout=10,
        check=True,
        env=env,
    )
    hello, reply = map(json.loads, result.stdout.decode("utf-8").splitlines())
    assert "docs 模式" in hello["result"]["instructions"]
    data = json.loads(reply["result"]["content"][0]["text"])
    assert data["query"] == "消息" and data["total"] > 0


def test_stdio_isolates_unexpected_failure_and_keeps_serving(monkeypatch):
    def fail(*args):
        raise RuntimeError("内部信息")

    monkeypatch.setattr(server, "call_tool", fail)
    stdin = io.StringIO('{"id":1,"method":"tools/call"}\n{"id":2,"method":"ping"}\n')
    stdout = io.StringIO()
    server.serve(make_config(), stdin, stdout)
    error, ping = map(json.loads, stdout.getvalue().splitlines())
    assert error["id"] == 1 and error["error"]["code"] == -32603
    assert "内部信息" not in stdout.getvalue()
    assert ping["id"] == 2 and ping["result"] == {}


def test_stdio_invalid_utf8_and_unserializable_result_do_not_end_the_stream(monkeypatch):
    monkeypatch.setattr(server, "call_tool", lambda *args: object())
    stdin = io.BytesIO(b'\xff\n{"id":2,"method":"tools/call"}\n{"id":3,"method":"ping"}\n')
    stdout = io.StringIO()
    server.serve(make_config(), stdin, stdout)
    invalid, error, ping = map(json.loads, stdout.getvalue().splitlines())
    assert invalid["error"]["code"] == -32700
    assert error["id"] == 2 and error["error"]["code"] == -32603
    assert ping["id"] == 3 and ping["result"] == {}


def test_mode_validation(monkeypatch):
    monkeypatch.setenv("FLANDORA_MCP_MODE", "root")
    with pytest.raises(SystemExit, match="docs/read/write"):
        server.Config()


def test_invoke_action_is_refused_outside_write_mode():
    """工具表不列 ≠ 调不到：照名字直接调 invoke_action 也要被模式挡下。"""
    for mode in ("docs", "read"):
        config = make_config(mode, endpoint="http://127.0.0.1:5700/")
        response = rpc(
            config,
            "tools/call",
            {"name": "invoke_action", "arguments": {"action": "get_login_info", "params": {}}},
        )
        text = json.dumps(response, ensure_ascii=False)
        assert f"{mode} 模式" in text, text
