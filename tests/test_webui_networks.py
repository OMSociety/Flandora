"""网络入口配置的保存校验。

`/api/config` 收到 ob_networks 时要先规范化：写进文件后再静默回退，用户改错了也看不出来。
"""

from fastapi.responses import JSONResponse, Response

from flandora import config, ob_network
from flandora.webui.api import config as config_api

NODE = {
    "type": "ws_client",
    "name": "astrbot",
    "url": "ws://127.0.0.1:6199/ws",
    "role": "universal",
}


def test_valid_nodes_are_normalized_and_live(saved_config):
    rest = config_api.api_put_config({"ob_networks": [NODE]}, Response())

    assert rest["ok"] is True
    assert "ob_networks" not in rest["restart_required"]
    written = saved_config.read_raw()["ob_networks"]
    assert written[0]["type"] == "ws_client"
    # 规范化会补上默认值，落盘的是补全后的整项
    assert written[0]["reconnect_interval_ms"] == 5000
    assert config.OB_NETWORKS[0]["url"] == "ws://127.0.0.1:6199/ws"


def test_bad_node_is_refused_before_writing(saved_config):
    rest = config_api.api_put_config({"ob_networks": [{"type": "carrier-pigeon"}]}, Response())

    assert isinstance(rest, JSONResponse)
    assert rest.status_code == 400
    assert saved_config.read_raw() == {}
    # 没配 ob_networks 时生效的是按通用设置造的默认入口
    assert config.OB_NETWORKS == [ob_network.default_node("127.0.0.1", 7999, "")]


def test_empty_list_falls_back_to_the_general_settings_entry(saved_config):
    rest = config_api.api_put_config({"ob_networks": []}, Response())

    assert rest["ok"] is True
    assert saved_config.read_raw()["ob_networks"] == []
    assert len(config.OB_NETWORKS) == 1
    assert config.OB_NETWORKS[0]["type"] == "ws_server"
    assert config.OB_NETWORKS[0]["port"] == 7999


def test_bad_entry_keeps_previous_nodes(saved_config, monkeypatch):
    previous = [ob_network.default_node("127.0.0.1", 7999, "")]
    monkeypatch.setattr(config, "OB_NETWORKS", previous)

    rest = config_api.api_put_config({"ob_networks": [dict(NODE, role="god-mode")]}, Response())

    assert isinstance(rest, JSONResponse)
    assert config.OB_NETWORKS[0]["type"] == "ws_server"
