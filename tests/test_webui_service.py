"""面板「安全与服务」：监听地址、HTTPS 证书与配置备份/恢复的校验。

下面的证书与私钥是一对临时自签的测试材料，只用来跑通「解析 → 落盘 → 再读回」
这条路径，没有任何真实用途，也不对应任何真实域名。
"""

import json
import os
import ssl
import stat
import sys
import threading
import types

import pytest
from fastapi.responses import JSONResponse, Response

from flandora import config
from flandora import main as bridge_main
from flandora.runtime import events
from flandora.webui import app as webui_app
from flandora.webui import auth
from flandora.webui.api import config as config_api

TEST_CERT = """-----BEGIN CERTIFICATE-----
MIIDJzCCAg+gAwIBAgIUTU/SGZhWzCNVEVnFBuFgbiNXR2gwDQYJKoZIhvcNAQEL
BQAwFDESMBAGA1UEAwwJbG9jYWxob3N0MCAXDTI2MTAyNDE0MTYyNFoYDzIxMjYw
OTMwMTQxNjI0WjAUMRIwEAYDVQQDDAlsb2NhbGhvc3QwggEiMA0GCSqGSIb3DQEB
AQUAA4IBDwAwggEKAoIBAQC5ffkNTuShEUxeU7VXUS9ciAJfMyLd4nCWFpQyXHTk
tgmLnAJy8k9qYseL0zlXu2T+ld3MYGuKUGhzpFU3sLVg4h5qtVd4bgGcLTQw36Up
4IRAP2Kb0pr8Lz7g41GWATzRJbACscaJlgnubiOtb1ByOOcmGukNlIZeG27NLIWc
En6YIc7NMFHY3JRxV2egpgXr9kna7iNNjP0q11HpWgdgvIti7auGI1T2QVqHfzjY
Smq/TkmOweETeHPtlPykchn208ifkrsjxY53Rcez8E0vYT5fpdUscrW3fQL9ztex
lhPZKNgQhxSOBGKiLZs+VO3MUnLcxyiXJLG8UgrXyzp1AgMBAAGjbzBtMB0GA1Ud
DgQWBBS4+jUiKt4eHm0jCBUIrHhvcrjlSDAfBgNVHSMEGDAWgBS4+jUiKt4eHm0j
CBUIrHhvcrjlSDAPBgNVHRMBAf8EBTADAQH/MBoGA1UdEQQTMBGCCWxvY2FsaG9z
dIcEfwAAATANBgkqhkiG9w0BAQsFAAOCAQEAkSpM/NFNZ0dTrEmY+Uby4QXKVOam
gP21O9g4GlAzIrjoFpCRpzCvTom1M9rQub+8PxOVwk88WKu2Un4UOe83ja75Vlfs
tSQcPKRgNtK1lL27sWUjRgCC5brZaKjuoUeEYmcAfZ0NIvbdRwad/UeZvR4ipTHX
2ukmgeC61f4AeDyL92k0BSwQqNKfEdJJSLTBQZRou010DxN9bzMIRL2NOl0b1g4M
XYZPsYIQj9O2u1PCLM9FVBCNZubc1/9RAkJHY8XSNp5guRsx6q/LuvlWGUrFg9KH
PFmSEJwPmdh5clW5IINtmRrk7cIKuV9kB3BwrE/U1i5PimMGp5ef+gs89g==
-----END CERTIFICATE-----
"""

TEST_KEY = """-----BEGIN PRIVATE KEY-----
MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC5ffkNTuShEUxe
U7VXUS9ciAJfMyLd4nCWFpQyXHTktgmLnAJy8k9qYseL0zlXu2T+ld3MYGuKUGhz
pFU3sLVg4h5qtVd4bgGcLTQw36Up4IRAP2Kb0pr8Lz7g41GWATzRJbACscaJlgnu
biOtb1ByOOcmGukNlIZeG27NLIWcEn6YIc7NMFHY3JRxV2egpgXr9kna7iNNjP0q
11HpWgdgvIti7auGI1T2QVqHfzjYSmq/TkmOweETeHPtlPykchn208ifkrsjxY53
Rcez8E0vYT5fpdUscrW3fQL9ztexlhPZKNgQhxSOBGKiLZs+VO3MUnLcxyiXJLG8
UgrXyzp1AgMBAAECggEALBXck2UkwYMy+1g5yT7qWruYlLe6mbGvwHwtTKrcvV7m
dd/mVRtx9H71ni3dexR2tGs6A9EGviDOMm3kMxA0i4oyYHopB95dU5kKxnLg9kr+
I6bs8MvlOfqgnyJnyZcRtUOXyYwm+5xFT/2tTRMfs4YCqfPLYAbkyIkMlIb4WldD
ThUtLJyqnT4WPRX2xUbji7rnHOQhN44mhiQ1IkLxX23ngH0lPYShpR46UHMTLHpx
S+wysdACkH0c9r1KyeoGnSfkV8+XlDa+TrreNRWJ4LdpBz5V4iMTSPeJV3yeaMUT
4IOUMsxuSJ+T7cS0iwxKE55O/L/hBDKlRORFvvrrIQKBgQDgh5s8W7PlNk9KtrnU
q25GmprBrRFf3F8ltQ8/Ilw9caYBFjqGuzSFgjmqXewuNmu0zZkkc+Q4vO1mZegq
VjKVN4+rmgRRrZpfMqxjeW+qgJNU5EC4NAFaOekgD5589ZGE+sEgymNQKHfi7LFT
s1yRZCLomxKqd/l0qJqdcY5FXwKBgQDTfaZWdQF/zODa1eUrbSuBeiSoAHJseGvN
ZZBm0iqQswL3dUCG1hQIwGytbEekNp4wQGBcOsWnzc4FLuLWIbovS7dE3ciJvoM8
2jWDhcgMbMcte0YhTTwEYagY2uTqwLGlhg59+TYGlOsXv5luVbSP80owRWe+Fm5F
f+cc4KOcqwKBgCIHy5p5V6m88oWjbkTyerNOyXfjUEfUMcOYTqhF/+78I6n0gYhc
JVi65RySQbK7YtWzd6uTuRp0YBLuDSMlj2MYWbkrjc4HXudg2cn15NvVwv7R3ZFN
qIrRTiki1OWhnp2mF9Fte2Hx0EHfl/zUqYoLwFK69jhKGM/6ofyM8oBHAoGBAKMB
JUNdy1oFPwlr8sYVzoJs8fPK5GZWKkCVF0colUYRsyenZ6SFO8vDBABmhJE8x4/J
DnwHkHBVX4T/LjZ8qFPrt8WMaxQ/kkdEqBpG8nkhHiMf8F2aebemzTja/bUx77n0
KRdPDSTlgo07T7aKuDB7A6NQ2zTXdQZ8HlVTjschAoGAdME2j9fFjAPlkU79nuYy
ZtCJI14S+qQ8lHiOdFCIabew3SqWBYQ2dKuQXAsHRG8kprILQguxTrWG7iYgc6gt
1qc/VNWrGptGHkTSVBFGfY0ezBEshad37sBFKoKkLaeDHCe2fssEihB5u6NiLLpU
OYVshiUs3yIMeTgylfBL/38=
-----END PRIVATE KEY-----
"""


@pytest.fixture()
def saved(saved_config):
    auth.sessions.clear()
    yield saved_config
    auth.sessions.clear()


# ---------- 监听地址 ----------


@pytest.mark.parametrize("host", ["192.168.1.5", "0.0.0.0"], ids=["not-allowed", "no-password"])
def test_rejected_bind_is_not_saved(saved, host):
    rest = config_api.api_put_config({"web_bind_host": host}, Response())

    assert isinstance(rest, JSONResponse)
    assert rest.status_code == 400
    assert saved.read_raw() == {}


def test_open_bind_allowed_once_password_is_set(saved):
    config_api.api_put_config({"webui_password": "secret123"}, Response())

    rest = config_api.api_put_config({"web_bind_host": "0.0.0.0"}, Response())

    assert rest["ok"] is True
    assert "web_bind_host" in rest["restart_required"]
    assert saved.read_raw()["web_bind_host"] == "0.0.0.0"
    assert config.WEB_BIND_HOST == "0.0.0.0"


# ---------- HTTPS 证书 ----------


def test_cert_pair_is_validated_and_written(saved):
    rest = config_api.api_put_config(
        {"webui_tls_cert": TEST_CERT, "webui_tls_key": TEST_KEY}, Response()
    )

    assert rest["ok"] is True
    cert_path, key_path = config.WEBUI_TLS_CERT_FILE, config.WEBUI_TLS_KEY_FILE
    assert os.path.isfile(cert_path) and os.path.isfile(key_path)
    # 写下去的那一对必须真的能被 SSL 用起来
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert_path, key_path)
    # PEM 内容不进 config.json
    raw = saved.read_raw()
    assert "webui_tls_cert" not in raw
    assert "webui_tls_key" not in raw
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(key_path).st_mode) == 0o600


def test_broken_pem_is_refused_before_writing(saved):
    rest = config_api.api_put_config(
        {"webui_tls_cert": "看起来像证书", "webui_tls_key": "看起来像私钥"}, Response()
    )

    assert isinstance(rest, JSONResponse)
    assert rest.status_code == 400
    assert not os.path.exists(config.WEBUI_TLS_CERT_FILE)
    assert saved.read_raw() == {}


def test_enabling_tls_without_certificate_is_refused(saved):
    rest = config_api.api_put_config({"webui_tls": True}, Response())

    assert isinstance(rest, JSONResponse)
    assert rest.status_code == 400
    assert saved.read_raw() == {}


def test_enabling_tls_after_install(saved):
    config_api.api_put_config({"webui_tls_cert": TEST_CERT, "webui_tls_key": TEST_KEY}, Response())

    rest = config_api.api_put_config({"webui_tls": True}, Response())

    assert rest["ok"] is True
    assert "webui_tls" in rest["restart_required"]
    assert config.WEBUI_TLS is True


def test_tls_problem_follows_the_files_on_disk(saved, monkeypatch):
    monkeypatch.setattr(config, "WEBUI_TLS", True)

    assert config.webui_tls_problem() != ""

    config_api.api_put_config({"webui_tls_cert": TEST_CERT, "webui_tls_key": TEST_KEY}, Response())

    assert config.webui_tls_problem() == ""


# ---------- 备份 / 恢复 ----------


def test_backup_can_include_credentials(saved):
    saved.write_raw({"web_port": 4950, "ob_server_token": "tok"})

    dump = config_api.api_config_backup(include_sensitive=1)

    assert dump["config"]["ob_server_token"] == "tok"
    assert dump["excluded_sensitive"] == []
    assert dump["include_sensitive"] is True


def test_restore_refuses_files_that_are_not_backups(saved):
    assert config_api.api_config_restore({"hello": "world"}).status_code == 400
    assert config_api.api_config_restore({"config": {}}).status_code == 400


def test_restore_refuses_values_that_fail_validation(saved, tmp_path):
    """备份里塞了非法值：拒绝并保持文件原样，不留半份配置。"""
    saved.update({"web_port": 4950})
    original = (tmp_path / "config.json").read_bytes()

    rest = config_api.api_config_restore({"config": {"web_bind_host": "10.0.0.1"}})

    assert rest.status_code == 400
    assert "web_bind_host" in json.loads(rest.body)["error"]
    assert (tmp_path / "config.json").read_bytes() == original
    assert not list(tmp_path.glob("config.json.bak-*"))


def test_restore_merges_and_backs_up_the_old_file(saved, tmp_path):
    original = {"web_port": 4950, "group_name_map": {"a@chatroom": "老群名"}}
    saved.update(original)

    rest = config_api.api_config_restore(
        {
            "config": {"web_port": 9000, "group_name_map": {"a@chatroom": "新群名"}},
            "include_sensitive": False,
        }
    )

    assert rest["ok"] is True
    assert sorted(rest["restored"]) == ["group_name_map", "web_port"]
    assert rest["restart_required"] == ["web_port"]
    assert saved.read_raw()["web_port"] == 9000
    assert config.GROUP_NAME_MAP == {"a@chatroom": "新群名"}
    assert rest["backup_name"].startswith("config.json.bak-")
    backup = tmp_path / rest["backup_name"]
    assert json.loads(backup.read_text(encoding="utf-8")) == original


@pytest.mark.parametrize("include_sensitive", [False, True])
def test_restore_replaces_password_and_sessions_only_when_requested(saved, include_sensitive):
    saved.update({"webui_password": "local-hash"})
    token = auth.sessions.issue()
    incoming = {"webui_password": "restored-hash"}
    if not include_sensitive:
        incoming["web_port"] = 9100

    rest = config_api.api_config_restore(
        {"config": incoming, "include_sensitive": include_sensitive}
    )

    expected = "restored-hash" if include_sensitive else "local-hash"
    assert rest["password_restored"] is include_sensitive
    assert config.WEBUI_PASSWORD == saved.read_raw()["webui_password"] == expected
    assert auth.sessions.valid(token) is not include_sensitive


# ---------- 配置接口 ----------


@pytest.mark.parametrize(
    "stored, host, tls",
    [
        ({"web_port": 4950}, "0.0.0.0", True),
        ({"web_bind_host": "127.0.0.1", "webui_tls": False}, "127.0.0.1", False),
    ],
)
def test_config_response_falls_back_to_runtime(saved, monkeypatch, stored, host, tls):
    saved.write_raw(stored)
    monkeypatch.setattr(config, "WEB_BIND_HOST", "0.0.0.0")
    monkeypatch.setattr(config, "WEBUI_TLS", True)

    cfg = config_api.api_get_config()

    assert cfg["web_bind_host"] == host
    assert cfg["webui_tls"] is tls


# ---------- 启动时的两道闸 ----------


def test_start_web_refuses_open_bind_without_password(monkeypatch):
    started = []
    monkeypatch.setattr(webui_app, "run", lambda host, port: started.append((host, port)))
    monkeypatch.setattr(config, "WEB_BIND_HOST", "0.0.0.0")
    monkeypatch.setattr(config, "WEBUI_PASSWORD", "")

    assert bridge_main.start_web() is False
    assert started == []


def test_start_web_refuses_broken_https(monkeypatch, tmp_path):
    started = []
    monkeypatch.setattr(webui_app, "run", lambda host, port: started.append((host, port)))
    monkeypatch.setattr(config, "WEB_BIND_HOST", "127.0.0.1")
    monkeypatch.setattr(config, "WEBUI_TLS", True)
    monkeypatch.setattr(config, "WEBUI_TLS_CERT_FILE", str(tmp_path / "missing_cert.pem"))
    monkeypatch.setattr(config, "WEBUI_TLS_KEY_FILE", str(tmp_path / "missing_key.pem"))

    assert bridge_main.start_web() is False
    assert started == []


def test_start_web_passes_the_configured_bind(monkeypatch):
    started = []
    monkeypatch.setattr(webui_app, "run", lambda host, port: started.append((host, port)))
    monkeypatch.setattr(config, "WEB_BIND_HOST", "127.0.0.1")
    monkeypatch.setattr(config, "WEBUI_TLS", False)
    monkeypatch.setattr(config, "WEB_PORT", 4950)

    assert bridge_main.start_web() is True
    assert started == [("127.0.0.1", 4950)]


def test_run_keeps_uvicorn_from_reconfiguring_logging(monkeypatch):
    """管理器用 pythonw 拉起桥接时没有标准输出。

    uvicorn 默认的彩色格式化器会去读 ``sys.stdout`` 判定是否上色，没有控制台时
    抛 ``ValueError: Unable to configure formatter 'default'``，整个面板起不来。
    日志本来就由 flandora 自己的 handler 写文件，这里必须让 uvicorn 别碰日志配置。
    """
    captured: dict = {}

    class FakeConfig:
        def __init__(self, app, **kwargs):
            captured["app"] = app
            captured.update(kwargs)

    class FakeServer:
        def __init__(self, cfg):
            captured["config"] = cfg

        def run(self):
            captured["ran"] = True

    monkeypatch.setitem(
        sys.modules, "uvicorn", types.SimpleNamespace(Config=FakeConfig, Server=FakeServer)
    )
    monkeypatch.setattr(config, "WEBUI_TLS", False)

    webui_app.run("127.0.0.1", 4950)

    assert captured["ran"] is True
    assert captured["log_config"] is None
    assert captured["port"] == 4950


def test_listener_follows_successful_bind_not_pending_settings(saved_config, monkeypatch, caplog):
    import asyncio

    from flandora import file_share
    from flandora.runtime import RUNTIME
    from flandora.webui import deps

    monkeypatch.setattr(deps, "self_identity", lambda: {})
    caplog.set_level("INFO", logger="flandora")

    class Server:
        def __init__(self, cfg):
            self.port = cfg["port"]

        async def startup(self, sockets=None):
            assert RUNTIME.web_listener is None
            if self.port == 4999:
                raise OSError("bind failed")
            self.started = True

        def run(self):
            asyncio.run(self.startup())
            for desired in (5201, 4950, 5201):
                saved_config.update({"web_port": desired})
                status = deps.status_payload()
                web = status["webui"]
                assert status["web_port"] == web["port"] == self.port
                assert web["restart_required"] == (desired != self.port)
                assert (web["pending"] or {}).get("port", self.port) == desired
                assert f":{self.port}/files/" in file_share.url_for("sample", "demo.txt")

    fake = types.SimpleNamespace(Config=lambda app, **kwargs: kwargs, Server=Server)
    monkeypatch.setitem(sys.modules, "uvicorn", fake)
    with pytest.raises(OSError, match="bind failed"):
        webui_app.run("127.0.0.1", 4999)
    assert "已监听" not in caplog.text
    for port in (4950, 5201):
        webui_app.run("127.0.0.1", port)
        assert f"已监听 http://127.0.0.1:{port}" in caplog.text
        assert RUNTIME.web_listener is None


def test_request_shutdown_flags_the_running_server():
    class FakeServer:
        should_exit = False

    server = FakeServer()
    webui_app.app.state.uvicorn_server = server
    try:
        assert webui_app.request_shutdown() is True
        assert server.should_exit is True
    finally:
        webui_app.app.state.uvicorn_server = None


def test_request_shutdown_without_a_server_is_a_no_op():
    webui_app.app.state.uvicorn_server = None
    assert webui_app.request_shutdown() is False


@pytest.mark.parametrize("stopped", [True, False])
def test_stop_signal_finishes_the_cleanup_then_ends_the_process(
    monkeypatch, tmp_path, caplog, stopped
):
    """收到停止请求后：收件 → 隔离桌面 → 面板 → 删 pid → 收进程。"""
    pid_file = tmp_path / "flandora.pid"
    pid_file.write_text("4321", encoding="utf-8")
    shutdown = threading.Event()
    steps = []

    monkeypatch.setattr(bridge_main.stop_request, "wait", lambda timeout_ms=None: True)
    monkeypatch.setattr(bridge_main, "stop_bridge", lambda: steps.append("bridge") or stopped)

    from flandora import wx_desktop

    monkeypatch.setattr(
        wx_desktop,
        "manager",
        lambda: types.SimpleNamespace(shutdown=lambda: steps.append("desktop") or True),
    )
    monkeypatch.setattr(webui_app, "request_shutdown", lambda: steps.append("webui") or True)
    monkeypatch.setattr(bridge_main.logging, "shutdown", lambda: steps.append("flush"))
    monkeypatch.setattr(bridge_main.os, "_exit", lambda code: steps.append(("exit", code)))

    bridge_main.watch_stop_signal(shutdown, str(pid_file))

    assert ("收件线程或 OneBot 入口未确认退出" in caplog.text) is not stopped
    assert steps == ["bridge", "desktop", "webui", "flush", ("exit", 0)]
    assert shutdown.is_set()
    assert not pid_file.exists()


# ---------- 错误口径与响应字段 ----------


def test_validation_errors_speak_the_same_shape(monkeypatch, saved):
    """请求形状不对也回 {ok:false,error}，不留 pydantic 的英文 detail。"""
    from fastapi.testclient import TestClient

    saved.write_raw({})
    monkeypatch.setattr(events, "attach_log_relay", lambda: None)
    client = TestClient(webui_app.app)
    resp = client.put("/api/config", json=["not-an-object"])

    assert resp.status_code == 422
    body = resp.json()
    assert body["ok"] is False
    assert body["error"].startswith("请求参数不正确")


def test_status_does_not_leak_internal_paths(saved, monkeypatch):
    """状态里不展示证书与备份的绝对路径：界面用不到，路径不外泄。"""
    from flandora.webui import deps

    monkeypatch.setattr(deps, "self_identity", lambda: {})
    payload = deps.status_payload()
    webui = payload["webui"]

    assert "tls_cert_path" not in webui
    assert "tls_key_path" not in webui
    assert webui["tls_cert_set"] is False


def test_wizard_preconditions_reach_the_caller():
    """向导的前置错误原样回给面板，不笼统化成「见运行日志」。"""
    from flandora.webui.api import wizard as wizard_api
    from flandora.wizard import WizardError

    resp = wizard_api._fail("确认免责声明", WizardError("请先勾选并确认免责声明"))
    body = json.loads(resp.body)

    assert resp.status_code == 400
    assert body["error"] == "请先勾选并确认免责声明"


def test_wizard_unexpected_errors_stay_generic():
    from flandora.webui.api import wizard as wizard_api

    resp = wizard_api._fail("确认免责声明", RuntimeError("boom"))
    body = json.loads(resp.body)

    assert resp.status_code == 400
    assert "详细原因见运行日志" in body["error"]
