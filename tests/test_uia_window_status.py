"""用内存里的窗口绑定和配置替身核对面板报告，不枚举真实窗口。"""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from flandora.uia_sender import UiaSender
from flandora.webui.api import windows


def test_sender_uses_managers_live_desktop_and_never_falls_back(monkeypatch, saved_config):
    from flandora import senders, wx_desktop

    mgr = wx_desktop.DesktopManager()
    name = mgr.desktop_name()
    monkeypatch.setattr(wx_desktop, "manager", lambda: mgr)
    lookup = Mock(side_effect=[{"hwnd": 42}, None])
    monkeypatch.setattr(mgr, "sender_window", lookup)
    monkeypatch.setattr(UiaSender, "_init", lambda self: None)
    monkeypatch.setattr(
        windows.win32_windows, "isolated_windows", lambda _: pytest.fail("重新枚举")
    )
    saved_config.update({"isolated_desktop_name": "PendingDesktop", "isolated_desktop": False})
    sender = senders.create_sender()
    assert sender.isolated_desktop == name
    assert sender._isolated_target() == {"hwnd": 42}
    assert sender._isolated_target() is None
    lookup.assert_called_with(name)


@pytest.fixture
def binding(monkeypatch):
    sender = UiaSender.__new__(UiaSender)
    sender._hwnd = 1
    sender.isolated_desktop = "测试"
    sender._isolated_identity = (1, 31, 123.0)
    target = dict(hwnd=1, pid=31, title="微信", start_time=123.0)
    sender._isolated_target = lambda: target.copy()
    monkeypatch.setattr(windows.deps, "sender", lambda: sender)
    monkeypatch.setattr(windows, "config", SimpleNamespace(WECHAT_HWND=1))
    monkeypatch.setattr(windows.win32_windows, "enum_wechat_windows", lambda: [{"hwnd": 1}])
    return sender, target


def test_window_list_retains_saved_but_not_reused_handle(binding):
    sender, target = binding
    assert sender.window_handle() == 1
    assert windows.api_windows()["windows"][0]["current"]
    target["start_time"] += 1
    assert sender.current_window_info() is None and sender.window_handle() == 0
    assert windows.api_windows() == {
        "windows": [{"hwnd": 1, "current": False, "saved": True}],
        "current_hwnd": 0,
        "saved_hwnd": 1,
    }


@pytest.mark.parametrize("requested", [2, 0])
def test_window_change_reports_live_binding_after_failed_save(monkeypatch, binding, requested):
    sender, target = binding

    def rebind(hwnd):
        sender._hwnd = target["hwnd"] = hwnd or 3
        sender._isolated_identity = sender._identity(target)
        return True

    sender.rebind_window = rebind
    store = SimpleNamespace(update=Mock(side_effect=OSError("测试路径")))
    monkeypatch.setattr(windows.deps, "config_store", lambda: store)
    notify = Mock()
    monkeypatch.setattr(windows.events, "notify_status", notify)
    response = windows.api_select_window({"hwnd": requested})
    store.update.assert_called_once_with({"wechat_hwnd": requested})
    notify.assert_called_once_with()
    assert response.status_code == 500
    body = json.loads(response.body)
    assert body["ok"] is False
    assert body["current_hwnd"] == sender.window_handle() == (requested or 3)
    assert body["saved_hwnd"] == 1
    assert "保存失败" in body["error"] and "测试路径" not in body["error"]
