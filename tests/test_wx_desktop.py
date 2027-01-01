"""验证：隔离桌面的配置接通、状态判定与安全边界。

不启动真微信、不建真桌面——只验证不用真微信就能判定的部分：可执行文件定位、
配置开关的读取、状态字典的字段语义、以及「没有实例时各操作不得抛异常或误报」。

进程、窗口、文件探测和桌面系统调用均用替身，不依赖本机安装状态。

两种跑法等价：

    python -m pytest tests/test_wx_desktop.py -q
    python tests/test_wx_desktop.py
"""

import json
import os
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from flandora import config, wx_desktop  # noqa: E402


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    from flandora import wechat_account

    for name in ("_user32", "_kernel32", "_gdi32", "subprocess"):
        monkeypatch.setattr(wx_desktop, name, SimpleNamespace())
    monkeypatch.setattr(wx_desktop.win32_windows, "_USER32", SimpleNamespace())
    monkeypatch.setattr(wx_desktop.win32_windows, "_KERNEL32", SimpleNamespace())
    monkeypatch.setattr(wx_desktop.win32_windows, "isolated_windows", lambda name: [])
    monkeypatch.setattr(
        wx_desktop.win32_windows, "process_identity", lambda pid: ("weixin.exe", 1.0)
    )
    monkeypatch.setattr(wx_desktop.win32_windows, "state_from_handle", lambda hwnd: "unknown")
    monkeypatch.setattr(
        wx_desktop.DesktopManager, "privilege_status", lambda *args: {"blocked": False}
    )
    monkeypatch.setattr(wechat_account, "current_account", lambda root=None: None)
    monkeypatch.setattr(wx_desktop, "_EXE_CACHE", {})
    monkeypatch.setattr(wx_desktop, "_manager", None)
    monkeypatch.setattr(wx_desktop, "_registry_dirs", lambda: [])
    monkeypatch.setattr(wx_desktop, "_drive_roots", lambda: [])
    monkeypatch.setattr(wx_desktop, "_CANDIDATE_DIRS", ())
    monkeypatch.delenv("WECHAT_EXE", raising=False)
    monkeypatch.setattr(config, "WECHAT_EXE", "")
    monkeypatch.setattr(config, "ISOLATED_DESKTOP", True)
    monkeypatch.setattr(config, "ISOLATED_DESKTOP_NAME", "FlandoraTestNoOpen")
    monkeypatch.setattr(config, "load_config", lambda: config)


@pytest.fixture
def desktop_cfg(monkeypatch):
    """按需设定隔离桌面相关的配置项，用例结束自动还原。"""

    def apply(**overrides):
        for key, value in overrides.items():
            monkeypatch.setattr(config, key, value)

    return apply


# ===== 1. 可执行文件定位 =====


def test_configured_exe_wins_and_invalid_path_falls_back(monkeypatch, tmp_path):
    first, second = tmp_path / "Weixin.exe", tmp_path / "WeChat.exe"
    assert not wx_desktop.find_weixin_exe("")
    first.touch()
    second.touch()
    monkeypatch.setenv("WECHAT_EXE", str(second))
    assert wx_desktop.find_weixin_exe(str(first)) == str(first)
    assert wx_desktop.find_weixin_exe(str(tmp_path / "absent")) == str(second)


def test_exe_cache_reprobe_expiry_move_and_uninstall(monkeypatch, tmp_path):
    clock = Mock(monotonic=Mock(return_value=0))
    monkeypatch.setattr(wx_desktop, "time", clock)
    probe = Mock(wraps=wx_desktop.find_weixin_exe)
    monkeypatch.setattr(wx_desktop, "find_weixin_exe", probe)
    first, second = tmp_path / "Weixin.exe", tmp_path / "WeChat.exe"
    assert not wx_desktop.cached_weixin_exe()
    first.touch()
    monkeypatch.setenv("WECHAT_EXE", str(first))
    assert not wx_desktop.cached_weixin_exe() and probe.call_count == 1
    assert wx_desktop.cached_weixin_exe(reprobe=True) == str(first)
    first.rename(second)
    monkeypatch.setenv("WECHAT_EXE", str(second))
    assert wx_desktop.cached_weixin_exe() == str(second)
    second.unlink()
    assert not wx_desktop.cached_weixin_exe()
    second.touch()
    clock.monotonic.return_value = 60
    assert wx_desktop.cached_weixin_exe() == str(second)


# ===== 2. 没有实例时的安全边界 =====


def test_unopened_desktop_has_no_windows():
    """未 open 的桌面不应有窗口，也不应报错。"""
    assert wx_desktop.IsolatedDesktop("FlandoraTestNoOpen").windows() == []


def test_close_is_idempotent_on_unstarted():
    """从未启动过的实例，close() 必须幂等（不能因为清理而抛异常）。"""
    desk = wx_desktop.IsolatedDesktop("FlandoraTestNoOpen")
    desk.close()
    assert desk.pid == 0 and desk.handle is None


@pytest.mark.parametrize("name", ["Default", "wInLoGoN", "Disconnect", "", "a\\b", "a\0b"])
def test_desktop_name_guard(name):
    with pytest.raises(wx_desktop.DesktopError):
        wx_desktop.IsolatedDesktop(name)


def test_already_running_is_desktop_error():
    """WeChatAlreadyRunning 必须是 DesktopError 的子类，否则调用方接不住。"""
    assert issubclass(wx_desktop.WeChatAlreadyRunning, wx_desktop.DesktopError)


# ===== 3. 配置接通（开关打开） =====


def test_switch_and_name_are_read_from_config(desktop_cfg):
    """config 里的开关与桌面名接通到 DesktopManager。"""
    desktop_cfg(ISOLATED_DESKTOP=True, ISOLATED_DESKTOP_NAME="FlandoraTestDesk")
    mgr = wx_desktop.DesktopManager()
    assert mgr.enabled() is True, "config 里开了隔离桌面，enabled() 应为 True"
    assert mgr.desktop_name() == "FlandoraTestDesk", mgr.desktop_name()


def test_status_semantics_before_start(desktop_cfg):
    """未启动时 status() 语义正确：absent、不报已登录、尺寸为 0。"""
    desktop_cfg(ISOLATED_DESKTOP=True, ISOLATED_DESKTOP_NAME="FlandoraTestDesk")
    st = wx_desktop.DesktopManager().status()
    assert st["enabled"] is True, st
    assert st["running"] is False, "没启动过实例，running 必须为 False"
    assert st["process_state"] == "unprobed"
    assert st["logged_in"] is False, st
    assert st["state"] == "absent", st
    assert st["width"] == 0 and st["height"] == 0, st
    assert st["desktop"] == "FlandoraTestDesk", st


def test_screenshot_and_click_fail_quietly_without_instance(desktop_cfg):
    """没有实例时，截图与点击都该安静地失败，不能抛异常或误报成功。"""
    desktop_cfg(ISOLATED_DESKTOP=True, ISOLATED_DESKTOP_NAME="FlandoraTestDesk")
    mgr = wx_desktop.DesktopManager()
    assert mgr.screenshot_png() is None, "没有实例不应截到图"
    assert mgr.click(10, 10, window_id="unknown", frame_id="test") is False
    assert mgr.click(-1, -1, window_id="unknown", frame_id="test") is False


def test_stop_without_start_is_harmless(desktop_cfg):
    """没启动过就 stop() 必须无害。"""
    desktop_cfg(ISOLATED_DESKTOP=True, ISOLATED_DESKTOP_NAME="FlandoraTestDesk")
    wx_desktop.DesktopManager().stop()


# ===== 4. 关掉开关时不得报告隔离运行中 =====


@pytest.mark.parametrize(
    "process,title,state,listed",
    [
        ("editor.exe", "微信文档", "exited", False),
        ("editor.exe", "微信", "exited", False),
        ("wechat.exe", "WeChat", "running", True),
        ("weixin.exe", "Weixin", "running", True),
        ("weixin.exe", "", "running", False),
        (None, "Weixin", "unknown", False),
    ],
)
def test_switch_off_does_not_claim_isolated_running(
    desktop_cfg, monkeypatch, process, title, state, listed
):
    desktop_cfg(ISOLATED_DESKTOP=False)
    windows = wx_desktop.win32_windows

    def sample(name):
        row = _FakeDesktop().windows()[0]
        if name != "Default":
            return [row]
        if process is None:
            raise PermissionError
        return [dict(row, process=process, title=title)]

    monkeypatch.setattr(windows, "isolated_windows", sample)
    mgr = wx_desktop.DesktopManager()
    st = mgr.status()
    assert st["process_state"] == state and st["running"] == (state == "running")
    if state == "unknown":
        with pytest.raises(wx_desktop.DesktopError):
            wx_desktop.default_desktop_has_wechat()
    else:
        assert wx_desktop.default_desktop_has_wechat() == (state == "running")
        assert bool(windows.enum_wechat_windows()) == listed


def test_login_layout_overrides_chat_but_not_message_text():
    def node(*children, name="", aid="", kind="PaneControl"):
        return SimpleNamespace(
            ClassName="",
            Name=name,
            AutomationId=aid,
            ControlTypeName=kind,
            GetChildren=lambda: children,
        )

    search = node(name="搜索", kind="EditControl")
    text = node(name="请重新登录", kind="TextControl")
    summary = node(name="好友：为了你的账号安全，请重新登录", kind="ListItemControl")
    state = wx_desktop.win32_windows.state_of
    assert state(node(search, summary, text)) == "chat"
    assert state(node(summary, text)) == "unknown"
    layout = node(text, aid="login_step_layout")
    assert state(node(layout)) == state(node(search, layout)) == "login"


# ===== 5. 主窗口挑选 =====


def test_hidden_window_is_adopted_but_never_previewed(monkeypatch, desktop_cfg, caplog):
    desktop_cfg(ISOLATED_DESKTOP=True)
    mgr = wx_desktop.DesktopManager()
    desk = _FakeDesktop(adopt=False)
    desk.visible = False
    monkeypatch.setattr(wx_desktop, "IsolatedDesktop", lambda name: desk)
    desk.open_existing = lambda: True
    with caplog.at_level("INFO", logger="wx_desktop"):
        assert mgr.start() and mgr.start()
    assert caplog.text.count("已接管隔离桌面上正在运行的微信") == 1
    st = mgr.status()
    assert st["running"] and st["selection"] == "hidden" and not st["logged_in"]
    assert mgr.preview() == (None, "hidden", "")
    desk.visible = True
    desk.title = "图片和视频"
    assert mgr.preview() == (None, "unrecognized", "")
    desk.title = ""
    assert mgr.preview() == (None, "unrecognized", "")
    assert not desk.printwindow_calls and not desk.screen_calls


def test_adopted_identity_is_rechecked_before_stop(monkeypatch):
    desk = _FakeDesktop()
    assert desk.inspect()[0] == "running"
    desk._alive = wx_desktop.IsolatedDesktop._alive.__get__(desk)
    kernel = Mock()
    kernel.OpenProcess.return_value = 49
    monkeypatch.setattr(wx_desktop, "_kernel32", kernel)
    actions = Mock()
    monkeypatch.setattr(wx_desktop, "subprocess", actions)
    identity = Mock(side_effect=[("weixin.exe", 1), ("weixin.exe", 999)])
    monkeypatch.setattr(wx_desktop.win32_windows, "process_identity", identity)
    with pytest.raises(OSError, match="身份已改变"):
        desk.close()
    actions.run.assert_not_called()
    kernel.CloseHandle.assert_called_once()
    monkeypatch.setattr(wx_desktop.win32_windows, "process_identity", lambda pid: None)
    assert desk.inspect()[0] == "unknown"
    desk.windows = lambda: []
    assert desk.inspect()[0] == "exited"


# ===== 6. 截图回退与状态兜底 =====


class _FakeDesktop(wx_desktop.IsolatedDesktop):
    """保留真实选窗与状态逻辑，替换进程探测和取帧。"""

    def __init__(
        self, width=1276, height=669, printwindow_png=None, screen_raw=b"raw", *, adopt=True
    ):
        super().__init__("FlandoraTestNoOpen")
        self.visible = True
        self.hwnd = 7
        self.title = "微信"
        self.width = width
        self.height = height
        self.printwindow_png = printwindow_png
        self.screen_raw = screen_raw
        self.printwindow_calls = 0
        self.screen_calls = 0
        if adopt:
            assert self.inspect()[0] == "running"

    is_open = True

    def _alive(self):
        return True

    def windows(self):
        return [
            {
                "hwnd": self.hwnd,
                "pid": 123,
                "class_name": "Qt51514QWindowIcon",
                "process": "weixin.exe",
                "start_time": 1.0,
                "visible": self.visible,
                "iconic": False,
                "title": self.title,
                "rect": [100, 50, 100 + self.width, 50 + self.height],
            }
        ]

    def capture_png(self, hwnd, width, height):
        self.printwindow_calls += 1
        if self.printwindow_png is None:
            raise wx_desktop.CaptureError("draw")
        return self.printwindow_png

    def capture_screen(self, hwnd, left, top, width, height):
        self.screen_calls += 1
        return self.screen_raw


def test_screenshot_falls_back_to_screen_capture(monkeypatch, desktop_cfg):
    """仅在手动刷新且后台绘制明确失败时允许切屏；自动请求不能沿用切屏。"""
    desktop_cfg(ISOLATED_DESKTOP=True, ISOLATED_DESKTOP_NAME="FlandoraTestDesk")
    desk = _FakeDesktop(printwindow_png=None)
    monkeypatch.setattr(wx_desktop, "_png_bytes", lambda raw, w, h: b"PNG" if raw else None)
    mgr = wx_desktop.DesktopManager()
    mgr._desk = desk

    assert mgr.preview() == (None, "draw", "")
    assert desk.printwindow_calls == 1 and not desk.screen_calls
    assert mgr.preview(reprobe=True)[0] == b"PNG"
    assert desk.printwindow_calls == 2 and desk.screen_calls == 1
    assert mgr.preview() == (None, "draw", "")
    assert desk.printwindow_calls == 3 and desk.screen_calls == 1

    desk.printwindow_png = b"restored"
    assert mgr.preview(reprobe=True)[0] == b"restored"
    assert desk.printwindow_calls == 4 and desk.screen_calls == 1


def test_window_change_clears_fallback_and_discards_stale_frame(monkeypatch, desktop_cfg):
    desktop_cfg(ISOLATED_DESKTOP=True)
    mgr = wx_desktop.DesktopManager()
    desk = mgr._desk = _FakeDesktop()
    monkeypatch.setattr(wx_desktop, "_png_bytes", lambda *args: b"screen")
    assert mgr.preview(reprobe=True)[0] == b"screen"
    desk.hwnd += 1
    desk.printwindow_png = b"new"
    assert mgr.preview()[0] == b"new"

    def resize(*args):
        desk.width += 1
        return b"stale"

    desk.capture_png = resize
    assert mgr.preview()[0] is None
    assert mgr._last_capture is None


def test_desktop_handle_alone_does_not_mean_running(monkeypatch, desktop_cfg):
    desktop_cfg(ISOLATED_DESKTOP=True)
    mgr = wx_desktop.DesktopManager()
    desk = mgr._desk = wx_desktop.IsolatedDesktop("FlandoraTestNoOpen")
    monkeypatch.setattr(type(desk), "is_open", property(lambda self: True))
    monkeypatch.setattr(desk, "windows", lambda: [])
    st = mgr.status()
    assert not st["running"] and st["desktop_open"] and st["process_state"] == "exited"


def test_lookup_failure_blocks_launch_until_ownership_is_known(monkeypatch, desktop_cfg):
    desktop_cfg(ISOLATED_DESKTOP=True)
    mgr = wx_desktop.DesktopManager()
    desk = _FakeDesktop(printwindow_png=b"PNG", adopt=False)
    monkeypatch.setattr(wx_desktop, "IsolatedDesktop", lambda name: desk)
    desk.open_existing = lambda: True
    desk.launch = lambda exe: pytest.fail("不应重复启动")
    with monkeypatch.context() as patch:

        def denied():
            raise PermissionError

        patch.setattr(desk, "windows", denied)
        assert not mgr.start()
        assert mgr.status()["process_state"] == "unknown"
        with pytest.raises(wx_desktop.DesktopError):
            mgr.stop()
        assert not desk.pid and mgr.status()["process_state"] == "unknown"
    monkeypatch.setattr(wx_desktop.win32_windows, "state_from_handle", lambda hwnd: "unknown")
    assert not mgr.status()["instance_id"]
    assert mgr.start()
    assert not mgr.status()["error"]


def test_preview_identity_expires_on_hide_and_click_is_single_use(monkeypatch, desktop_cfg):
    desktop_cfg(ISOLATED_DESKTOP=True)
    mgr = wx_desktop.DesktopManager()
    desk = mgr._desk = _FakeDesktop(printwindow_png=b"PNG")
    monkeypatch.setattr(mgr, "privilege_status", lambda hwnd: {"blocked": False})
    monkeypatch.setattr(desk, "click", lambda *args: True)
    _, old, _ = mgr.preview()
    desk.visible = False
    assert not mgr.preview()[0]
    desk.visible = True
    _, new, frame = mgr.preview()
    assert old != new and not mgr.click(1, 1, window_id=old, frame_id=frame)
    assert mgr.click(1, 1, window_id=new, frame_id=frame)
    assert not mgr.click(1, 1, window_id=new, frame_id=frame)
    _, new, frame = mgr.preview()
    mgr._click_until -= 6
    assert not mgr.click(1, 1, window_id=new, frame_id=frame)


def test_short_read_does_not_trigger_desktop_switch(monkeypatch, desktop_cfg):
    desktop_cfg(ISOLATED_DESKTOP=True)
    mgr = wx_desktop.DesktopManager()
    desk = mgr._desk = _FakeDesktop(printwindow_png=b"PNG")

    def short(*args):
        raise wx_desktop.CaptureError("read", 4)

    with monkeypatch.context() as patch:
        patch.setattr(desk, "capture_png", short)
        assert mgr.preview(reprobe=True) == (None, "read", "")
        assert not desk.screen_calls
        assert mgr._last_capture["lines"] == 4 and mgr._last_capture["result"] == "failed"
    assert mgr.preview()[0] == b"PNG"


def test_screenshot_prefers_printwindow_when_it_works(desktop_cfg):
    """4.1 这类能响应 PrintWindow 的窗口不走切屏，避免无谓打扰用户。"""
    desktop_cfg(ISOLATED_DESKTOP=True, ISOLATED_DESKTOP_NAME="FlandoraTestDesk")
    desk = _FakeDesktop(printwindow_png=b"PNG")
    mgr = wx_desktop.DesktopManager()
    mgr._desk = desk

    assert mgr.screenshot_png() == b"PNG"
    assert desk.screen_calls == 0
    assert mgr._last_capture["method"] == "printwindow"


def test_status_treats_large_qt_window_as_logged_in(monkeypatch, desktop_cfg):
    """4.2 的 Qt 主窗口没有 UIA 子树：大尺寸主窗口按已登录算，小尺寸登录页不硬报。"""
    desktop_cfg(ISOLATED_DESKTOP=True, ISOLATED_DESKTOP_NAME="FlandoraTestDesk")
    monkeypatch.setattr(wx_desktop.win32_windows, "state_from_handle", lambda hwnd: "unknown")

    mgr = wx_desktop.DesktopManager()
    mgr._desk = _FakeDesktop(width=1276, height=669)
    st = mgr.status()
    assert st["state"] == "chat" and st["logged_in"] is True, st
    assert st["login_evidence"] == "size"

    mgr._desk = _FakeDesktop(width=320, height=480)
    st = mgr.status()
    assert st["state"] == "unknown" and st["logged_in"] is False, st
    assert st["login_evidence"] == "unknown"


def test_login_refreshes_sender_after_restart_without_a_send(monkeypatch):
    from flandora import senders
    from flandora.runtime import RUNTIME
    from flandora.webui.api.desktop import api_desktop_status

    mgr = wx_desktop.manager()
    desk = mgr._desk = _FakeDesktop()
    monkeypatch.setattr(senders.UiaSender, "_init", lambda self: None)
    sender = RUNTIME.sender = senders.create_sender()
    control = SimpleNamespace(
        NativeWindowHandle=desk.hwnd, ProcessId=desk.pid, Exists=lambda _: True
    )
    sender._auto = SimpleNamespace(ControlFromHandle=Mock(return_value=control))
    sender._window_state = lambda _: "chat"

    assert api_desktop_status()["login_evidence"] == "size"
    assert sender.window_handle() == 0
    monkeypatch.setattr(wx_desktop.win32_windows, "state_from_handle", lambda _: "chat")
    api_desktop_status()
    assert sender.window_handle() == desk.hwnd
    with sender.send_batch():
        desk.hwnd = control.NativeWindowHandle = 8
        api_desktop_status()
        assert sender.window_handle() == 0
    api_desktop_status()
    assert sender.window_handle() == 8


# ===== 7. 点击投递与权限级别 =====


def test_preview_click_checks_the_window_not_login_state(monkeypatch, desktop_cfg):
    from flandora.webui.api import desktop

    desktop_cfg(ISOLATED_DESKTOP=True, ISOLATED_DESKTOP_NAME="FlandoraTestDesk")
    mgr = wx_desktop.DesktopManager()
    desk = mgr._desk = _FakeDesktop(width=296, height=388, printwindow_png=b"PNG")
    clicks = []
    desk.click = lambda *args: clicks.append(args) is None
    monkeypatch.setattr(wx_desktop, "manager", lambda: mgr)
    monkeypatch.setattr(wx_desktop, "_current_wxid", lambda: "")
    monkeypatch.setattr(wx_desktop.win32_windows, "state_from_handle", lambda hwnd: "unknown")
    monkeypatch.setattr(mgr, "privilege_status", lambda hwnd: {"blocked": False})
    status = desktop.api_desktop_status()
    assert status["state"] == "unknown" and not status["logged_in"]

    def fresh():
        preview = desktop.api_desktop_screenshot()
        assert preview.body == b"PNG" and preview.headers["X-Window-Id"]
        return {
            "x": 148,
            "y": 294,
            "window_id": preview.headers["X-Window-Id"],
            "frame_id": preview.headers["X-Frame-Id"],
        }

    payload = fresh()
    assert payload["window_id"] == status["window_id"]
    prior, payload = payload, fresh()
    assert prior["frame_id"] and prior["frame_id"] != payload["frame_id"]
    assert prior["window_id"] == payload["window_id"]
    assert desktop.api_desktop_click(prior).status_code == 400
    for key in ("frame_id", "window_id"):
        assert (
            desktop.api_desktop_click({k: v for k, v in payload.items() if k != key}).status_code
            == 400
        )
    assert desktop.api_desktop_click(payload) == {"ok": True}
    for bad in (None, "", 123, "different"):
        assert desktop.api_desktop_click({**fresh(), "window_id": bad}).status_code == 400
    payload = fresh()
    desk.hwnd += 1
    assert desktop.api_desktop_click(payload).status_code == 400
    desk.hwnd -= 1
    payload = fresh()
    desk.width += 1
    assert desktop.api_desktop_click(payload).status_code == 400
    desk.width -= 1
    payload = fresh()
    desk.title = "图片和视频"
    assert not mgr.status()["window_id"]
    assert desktop.api_desktop_click(payload).status_code == 400
    desk.title = "微信"
    payload = fresh()
    privilege = Mock(return_value={"blocked": True})
    monkeypatch.setattr(mgr, "privilege_status", privilege)
    assert desktop.api_desktop_click(payload).status_code == 400
    privilege.assert_called_once_with(desk.hwnd)
    assert clicks == [(7, 148, 294)]


class _PostMessageStub:
    """替身 user32：记录 PostMessageW 调用并返回预设结果。"""

    def __init__(self, result: int):
        self.result = result
        self.calls: list[tuple[int, int]] = []

    def PostMessageW(self, hwnd, message, wparam, lparam):
        self.calls.append((message, wparam))
        return self.result


def test_click_reports_when_window_rejects_messages(monkeypatch):
    """PostMessage 返回 0（权限级别不一致）时必须如实失败，不能报成功。"""
    stub = _PostMessageStub(0)
    monkeypatch.setattr(wx_desktop, "_user32", stub)
    desk = wx_desktop.IsolatedDesktop("FlandoraTestNoOpen")

    assert desk.click(1, 10, 10) is False
    assert len(stub.calls) == 1, "第一条消息被拒后不该继续投"


def test_click_reports_success_when_messages_accepted(monkeypatch):
    stub = _PostMessageStub(1)
    monkeypatch.setattr(wx_desktop, "_user32", stub)
    desk = wx_desktop.IsolatedDesktop("FlandoraTestNoOpen")

    assert desk.click(1, 10, 10) is True
    assert [message for message, _ in stub.calls] == [
        wx_desktop.WM_MOUSEMOVE,
        wx_desktop.WM_LBUTTONDOWN,
        wx_desktop.WM_LBUTTONUP,
    ]


def test_status_reports_privilege_block(monkeypatch, desktop_cfg):
    """微信比桥接权限高时，状态里带 blocked，面板据此提示。"""
    desktop_cfg(ISOLATED_DESKTOP=True, ISOLATED_DESKTOP_NAME="FlandoraTestDesk")
    monkeypatch.setattr(wx_desktop.win32_windows, "state_from_handle", lambda hwnd: "chat")
    monkeypatch.setattr(
        wx_desktop.DesktopManager,
        "privilege_status",
        lambda self, hwnd: {"self_elevated": False, "wechat_elevated": True, "blocked": True},
    )
    mgr = wx_desktop.DesktopManager()
    mgr._desk = _FakeDesktop()

    st = mgr.status()
    assert st["privilege"]["blocked"] is True, st
    assert st["state"] == "chat", st


def test_status_has_no_privilege_without_window(desktop_cfg):
    """窗口不在时没有双方的权限可比较，字段为 None。"""
    desktop_cfg(ISOLATED_DESKTOP=True, ISOLATED_DESKTOP_NAME="FlandoraTestDesk")
    assert wx_desktop.DesktopManager().status()["privilege"] is None


@pytest.mark.parametrize("elevated,detail", [(None, "无法核实"), (True, "权限级别不一致")])
def test_privilege_warning_is_logged_once(monkeypatch, caplog, elevated, detail):
    """状态查询会被反复调用，权限警告只写一次日志。"""
    mgr = wx_desktop.DesktopManager()
    monkeypatch.setattr(
        mgr,
        "privilege_status",
        lambda hwnd: {"self_elevated": False, "wechat_elevated": elevated, "blocked": True},
    )
    with caplog.at_level("WARNING", logger="wx_desktop"):
        mgr._warn_privilege_once(7)
        mgr._warn_privilege_once(7)
    assert len([r for r in caplog.records if detail in r.getMessage()]) == 1
    if elevated is None:
        assert "权限级别不一致" not in caplog.text


# ===== 8. 进程级单例 =====


def test_manager_is_process_singleton():
    """manager() 必须是同一个对象：桌面句柄只能有一个持有者。"""
    assert wx_desktop.manager() is wx_desktop.manager()


def main() -> int:
    """脚本直跑：本文件的用例依赖 fixture 与 skipif，改委托给 pytest。"""
    return pytest.main([os.path.abspath(__file__), "-q"])


if __name__ == "__main__":
    raise SystemExit(main())


@pytest.mark.parametrize("screen", [False, True])
def test_frame_bitmap_must_be_detached_and_complete(monkeypatch, screen):
    from unittest.mock import Mock

    api = Mock()
    monkeypatch.setattr(wx_desktop, "_user32", api)
    monkeypatch.setattr(wx_desktop, "_gdi32", api)
    api.CreateCompatibleBitmap.return_value = 12
    api.SelectObject.side_effect = [13, 12] * 3
    api.GetDIBits.side_effect = [2, 3]

    def grab():
        if screen:
            return wx_desktop._bitblt_screen(0, 0, 5, 3)
        return wx_desktop.IsolatedDesktop().capture(7, 5, 3)

    with pytest.raises(wx_desktop.CaptureError) as exc:
        grab()
    assert (exc.value.stage, exc.value.lines) == ("read", 2)
    assert grab() == bytes(60)
    draw = api.BitBlt if screen else api.PrintWindow
    draw.return_value = 0
    with pytest.raises(wx_desktop.CaptureError, match="draw"):
        grab()
    events = [name for name, _, _ in api.mock_calls if name in ("SelectObject", "GetDIBits")]
    assert events == ["SelectObject", "SelectObject", "GetDIBits"] * 2 + ["SelectObject"] * 2
    assert api.DeleteObject.call_count == api.DeleteDC.call_count == api.ReleaseDC.call_count == 3


def test_frame_timeout_does_not_release_worker_lock(monkeypatch):
    import threading
    from unittest.mock import Mock

    finish = threading.Event()
    api = Mock()
    api.PrintWindow.side_effect = lambda *_: finish.wait(5)
    api.GetDIBits.return_value = 3
    monkeypatch.setattr(wx_desktop, "_user32", api)
    monkeypatch.setattr(wx_desktop, "_gdi32", api)
    monkeypatch.setattr(wx_desktop, "_CAPTURE_TIMEOUT", 0.1)
    desk = wx_desktop.IsolatedDesktop()
    desk.handle = 5
    try:
        with pytest.raises(wx_desktop.CaptureError, match="timeout"):
            desk.capture_png(7, 5, 3)
        with pytest.raises(wx_desktop.CaptureError, match="busy"):
            desk.capture_screen(7, 0, 0, 5, 3)
        api.SwitchDesktop.assert_not_called()
    finally:
        finish.set()
        assert wx_desktop._CAPTURE_LOCK.acquire(timeout=1)
        wx_desktop._CAPTURE_LOCK.release()


@pytest.mark.parametrize("failure", [None, "occluded", "changed", "restore", "switch"])
def test_frame_screen_rechecks_and_restores_input_desktop(monkeypatch, failure):
    from unittest.mock import Mock, call

    api = Mock()
    api.OpenInputDesktop.return_value = 42
    api.GetThreadDesktop.return_value = 43
    api.OpenDesktopW.return_value = 44
    api.SwitchDesktop.side_effect = lambda desk: failure != "restore" or desk != 42
    monkeypatch.setattr(wx_desktop, "_monitor_rects", lambda: [(0, 0, 1920, 1080)])
    monkeypatch.setattr(wx_desktop, "_kernel32", Mock())
    api.IsIconic.return_value = False
    pixels = Mock(return_value=bytes(60))

    def is_input(desk, index, out, *_):
        assert index == 6  # UOI_IO
        out._obj.value = bool(api.SwitchDesktop.call_count) if desk == 44 else True
        if failure == "switch" and desk == 44 and pixels.called:
            out._obj.value = False
        return True

    def windows(desk, callback, arg):
        # 枚举顺序不作为遮挡依据，后枚举到的窗口也可能在目标上方。
        return callback(7, arg) and callback(8, arg)

    def rect(hwnd, out):
        out._obj.left = int(failure == "changed" and pixels.called)
        out._obj.right, out._obj.bottom = 5, 3
        return True

    api.GetUserObjectInformationW.side_effect = is_input
    api.EnumDesktopWindows.side_effect = windows
    api.GetTopWindow.side_effect = lambda _: 8 if failure == "occluded" and pixels.called else 7
    api.GetWindow.return_value = 7
    api.GetWindowRect.side_effect = rect
    monkeypatch.setattr(wx_desktop, "_user32", api)
    monkeypatch.setattr(wx_desktop, "_bitblt_screen", pixels)
    monkeypatch.setattr(wx_desktop, "time", Mock(monotonic=lambda: 0))
    desk = wx_desktop.IsolatedDesktop()
    desk.handle = 5
    if failure:
        with pytest.raises(wx_desktop.CaptureError, match=failure):
            desk.capture_screen(7, 0, 0, 5, 3)
    else:
        assert desk.capture_screen(7, 0, 0, 5, 3) == bytes(60)
    assert api.SwitchDesktop.call_args_list[:2] == [call(44), call(42)]
    if failure == "restore":
        assert call(42) not in api.CloseDesktop.call_args_list
    else:
        api.CloseDesktop.assert_has_calls([call(42), call(44)], any_order=True)


def test_frame_no_raw_pixels_without_png_encoder(monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)
    with pytest.raises(wx_desktop.CaptureError, match="encode"):
        wx_desktop._png_bytes(bytes(60), 5, 3)


@pytest.mark.parametrize(
    "bounds,expected",
    [
        ((-120, 20, 180, 320), False),
        ((-120, 280, 180, 580), True),
        ((-200, 50, -10, 310), True),
        ((-2001, 280, 180, 300), False),
        ((0, 0, 1920, 1080), False),
        ((0, 280, 1920, 1080), True),
    ],
)
def test_monitor_union_rejects_gaps(bounds, expected):
    monitors = [(-1920, 0, 0, 1080), (0, 280, 1920, 1080)]
    assert wx_desktop._covered_by_monitors(bounds, monitors) is expected


def test_restore_failure_survives_target_change_until_verified(monkeypatch, desktop_cfg):
    desktop_cfg(ISOLATED_DESKTOP=True)
    mgr = wx_desktop.DesktopManager()
    desk = mgr._desk = _FakeDesktop()
    guard = mgr._input_guard
    user = Mock()
    current = [1]

    def switch(value):
        if value == 1:
            return False
        current[0] = value
        return True

    user.OpenInputDesktop.side_effect = lambda *_: current[0]
    user.SwitchDesktop.side_effect = switch
    monkeypatch.setattr(wx_desktop, "_user32", user)
    monkeypatch.setattr(wx_desktop, "_is_input_desktop", lambda value: current[0] == value)
    monkeypatch.setattr(wx_desktop, "time", Mock(monotonic=lambda: 0))
    monkeypatch.setattr(wx_desktop, "_png_bytes", lambda *_: b"PNG")

    def screen(*_):
        with guard.switched(2, 1):
            return b"raw"

    desk.capture_screen = screen
    assert mgr.preview(reprobe=True)[1] == "restore" and current[0] == 2
    assert mgr.status()["restore_pending"]
    desk.hwnd += 1
    assert mgr.preview()[1] == "restore" and user.OpenInputDesktop.call_count == 1
    user.CloseDesktop.assert_not_called()
    current[0] = 1
    assert not mgr.status()["restore_pending"]
    user.CloseDesktop.assert_called_once_with(1)
    desk.printwindow_png = b"ok"
    assert mgr.preview()[0] == b"ok"


@pytest.mark.parametrize("where", ["before", "copy", "restore"])
def test_shutdown_drains_only_active_switches_without_manager_lock(monkeypatch, where):
    mgr = wx_desktop.DesktopManager()
    guard = mgr._input_guard
    user = Mock()
    user.OpenInputDesktop.return_value = 1
    monkeypatch.setattr(wx_desktop, "_user32", user)
    monkeypatch.setattr(wx_desktop, "_is_input_desktop", lambda value: value == 1)
    monkeypatch.setattr(wx_desktop, "time", Mock(monotonic=lambda: 0))
    if where == "before":
        assert mgr.shutdown()
        with pytest.raises(wx_desktop.CaptureError, match="changed"):
            with guard.switched(2, 1):
                pytest.fail("关闭期间不得切屏")
        user.SwitchDesktop.assert_not_called()
        return
    arrived, proceed = threading.Event(), threading.Event()
    result = []

    def wait():
        arrived.set()
        assert proceed.wait(3)

    def restore(_):
        if where == "restore":
            wait()
        result.append("restored")

    monkeypatch.setattr(wx_desktop, "_switch_back", restore)

    def capture():
        with guard.switched(2, 1):
            if where == "copy":
                wait()

    capture_worker = threading.Thread(target=capture)
    shutdown_worker = threading.Thread(target=lambda: result.append(mgr.shutdown()))
    capture_worker.start()
    try:
        assert arrived.wait(1)
        shutdown_worker.start()
        assert guard.closing.wait(1) and not result
        assert not mgr._lock.locked()
        assert mgr.preview()[1] == "changed"
    finally:
        proceed.set()
        capture_worker.join(2)
        shutdown_worker.join(2)
    assert result == ["restored", True]


def test_shutdown_timeout_does_not_claim_restore(caplog):
    mgr = wx_desktop.DesktopManager()
    with mgr._input_guard._switching:
        assert not mgr.shutdown(timeout=0)
    assert "退出时无法确认原输入桌面已恢复" in caplog.text


def test_prior_capture_remains_available_until_next_frame_finishes():
    mgr = wx_desktop.DesktopManager()
    desk = mgr._desk = _FakeDesktop(printwindow_png=b"ok")
    assert mgr.preview()[0] == b"ok"
    previous = mgr.status()["last_capture"]

    def capture(*args):
        current = mgr.status()
        assert current["capture_in_progress"] and current["last_capture"] == previous
        raise wx_desktop.CaptureError("read")

    desk.capture_png = capture
    assert mgr.preview()[1] == "read"
    status = mgr.status()
    assert not status["capture_in_progress"] and status["last_capture"]["stage"] == "read"


def test_update_window_never_becomes_target_and_only_closes_after_recheck(monkeypatch):
    mgr = wx_desktop.DesktopManager()
    desk = mgr._desk = _FakeDesktop(printwindow_png=b"ok")
    main = dict(desk.windows()[0], uia_class="mmui::MainWindow")
    windows = [dict(main, hwnd=8, uia_class="mmui::UpdateWindow")]
    desk.windows = lambda: windows
    post = Mock(return_value=True)
    monkeypatch.setattr(wx_desktop, "_user32", SimpleNamespace(PostMessageW=post))
    probe = Mock(return_value="mmui::MainWindow")
    monkeypatch.setattr(wx_desktop.win32_windows, "uia_root_class", probe)

    assert mgr.preview() == (None, "unrecognized", "")
    assert mgr.sender_window(desk.name) is None
    windows.append(main)
    assert mgr.sender_window(desk.name)["hwnd"] == main["hwnd"]
    post.assert_not_called()  # 原弹窗的句柄复核时已指向主窗。

    probe.return_value = "mmui::UpdateWindow"
    assert mgr.preview()[0] == b"ok"
    assert mgr.sender_window(desk.name)["hwnd"] == main["hwnd"]
    assert mgr.status()["candidate_count"] == 1
    post.assert_called_once_with(8, wx_desktop.WM_CLOSE, 0, 0)


def test_auxiliary_window_cannot_own_instance_or_replace_confirmed_owner(monkeypatch, desktop_cfg):
    desktop_cfg(ISOLATED_DESKTOP=True)
    mgr = wx_desktop.DesktopManager()
    desk = _FakeDesktop(adopt=False)
    desk.open_existing = lambda: True
    monkeypatch.setattr(wx_desktop, "IsolatedDesktop", lambda name: desk)
    main = desk.windows()[0]
    windows = [dict(main, title="", visible=False, pid=111)]
    desk.windows = lambda: windows
    assert not mgr.start() and not desk.pid
    windows.append(main)
    assert mgr.status()["process_state"] == "unknown" and not desk.pid
    assert mgr.sender_window(desk.name) is None
    assert mgr.start() and desk.pid == 123
    assert mgr.sender_window(desk.name)["pid"] == 123
    assert mgr.sender_window("wrong-desk") is None
    windows[0] = dict(main, pid=111)
    assert mgr.status()["process_state"] == "unknown"
    assert mgr.sender_window(desk.name) is None
    windows.pop()
    assert not mgr.start() and desk.pid == 123
    assert mgr.sender_window(desk.name) is None
    desk._alive = lambda: False
    assert mgr.status()["process_state"] == "unknown"
    assert mgr.sender_window(desk.name) is None
    with pytest.raises(wx_desktop.DesktopError):
        mgr.stop()
    assert desk.pid == 123
    assert not mgr.shutdown() and not desk.pid
    assert mgr.status()["process_state"] == "unknown"


def test_start_probe_denied_and_postlaunch_unknown_keep_nonempty_errors(monkeypatch, desktop_cfg):
    from flandora.webui.api.desktop import api_desktop_start

    desktop_cfg(ISOLATED_DESKTOP=True)
    mgr = wx_desktop.DesktopManager()
    desk = _FakeDesktop(adopt=False)
    monkeypatch.setattr(wx_desktop, "manager", lambda: mgr)
    monkeypatch.setattr(wx_desktop, "IsolatedDesktop", lambda name: desk)
    desk.open_existing = Mock(side_effect=wx_desktop.DesktopError("无法核实原有桌面"))
    assert not mgr.start() and mgr.status()["process_state"] == "unknown"
    desk.open_existing = lambda: False
    desk.launch = Mock()
    desk.windows = Mock(side_effect=PermissionError)
    monkeypatch.setattr(wx_desktop, "find_weixin_exe", lambda _: "test.exe")
    monkeypatch.setattr(wx_desktop, "cached_weixin_exe", lambda *_, **__: "test.exe")
    monkeypatch.setattr(wx_desktop, "time", Mock(monotonic=Mock(side_effect=[0, 61])))
    response = api_desktop_start()
    assert response.status_code == 500 and "60 秒" in json.loads(response.body)["error"]
    assert mgr.status()["process_state"] == "unknown"


@pytest.mark.parametrize("codes,killed,failed", [([1], 0, 1), ([0, 1], 1, 1), ([0], 1, 0)])
def test_quit_default_counts_only_confirmed_instances(monkeypatch, codes, killed, failed):
    from flandora.webui.api.desktop import api_desktop_quit_default_wechat

    w = _FakeDesktop().windows()[0]
    windows = [w, dict(w, hwnd=2)]
    if len(codes) == 2:
        windows.append(dict(w, pid=789))
    monkeypatch.setattr(wx_desktop.win32_windows, "enum_wechat_windows", lambda: windows)
    kernel = Mock()
    kernel.OpenProcess.return_value = 23
    kernel.WaitForSingleObject.return_value = 0
    monkeypatch.setattr(wx_desktop, "_kernel32", kernel)
    actions = Mock()
    actions.run.side_effect = [Mock(returncode=code) for code in codes]
    monkeypatch.setattr(wx_desktop, "subprocess", actions)
    status = wx_desktop.manager().status()
    assert status["default_target_count"] == len(codes)
    payload = {"default_target_id": status["default_target_id"]}
    assert api_desktop_quit_default_wechat().status_code == 400
    response = api_desktop_quit_default_wechat(payload)
    assert api_desktop_quit_default_wechat(payload).status_code == 409
    assert actions.run.call_count == kernel.CloseHandle.call_count == len(codes)
    if failed:
        assert response.status_code == 409
        body = json.loads(response.body)
        assert (body["killed"], body["failed"]) == (killed, failed)
    else:
        assert response == {"ok": True, "killed": killed}


@pytest.mark.parametrize("root", ["", "synthetic-account-root", "different-root"])
def test_account_root_is_explicit(desktop_cfg, monkeypatch, root):
    from flandora import wechat_account

    desktop_cfg(ISOLATED_DESKTOP=True, WECHAT_FILES_ROOT=root)
    current = Mock(return_value=SimpleNamespace(wxid="test-account"))
    monkeypatch.setattr(wechat_account, "current_account", current)
    assert wx_desktop.DesktopManager().status()["wxid"] == "test-account"
    current.assert_called_once_with(root or None)


def test_stop_requires_the_confirmed_generation_even_when_hidden(monkeypatch):
    from flandora.webui.api.desktop import api_desktop_stop

    mgr = wx_desktop.manager()
    assert api_desktop_stop().status_code == 400
    assert api_desktop_stop({"instance_id": "stale"}).status_code == 409
    assert mgr.status()["process_state"] == "unprobed"
    old = mgr._desk = _FakeDesktop()
    old.visible = False
    first = mgr.status()["instance_id"]
    assert first and mgr.status()["instance_id"] == first
    current = mgr._desk = _FakeDesktop()
    current.visible = False
    second = mgr.status()["instance_id"]
    assert second and first != second
    actions = Mock()
    actions.run.return_value.returncode = 0
    kernel = Mock()
    kernel.OpenProcess.return_value = 9
    kernel.WaitForSingleObject.return_value = 0
    monkeypatch.setattr(wx_desktop, "subprocess", actions)
    monkeypatch.setattr(wx_desktop, "_kernel32", kernel)
    assert api_desktop_stop({"instance_id": first}).status_code == 409
    actions.run.assert_not_called()
    kernel.OpenProcess.assert_not_called()
    assert current.pid and mgr._desk is current
    assert api_desktop_stop({"instance_id": second})["process_state"] == "exited"
    assert old.pid and not current.pid and mgr._desk is None
    assert api_desktop_stop({"instance_id": second}).status_code == 409
    actions.run.assert_called_once()
    kernel.CloseHandle.assert_called_once()


def test_stop_rejects_an_unconfirmed_initial_probe(monkeypatch):
    from flandora.webui.api.desktop import api_desktop_stop

    mgr = wx_desktop.manager()
    desk = _FakeDesktop(adopt=False)
    desk.open_existing = lambda: True
    desk.windows = Mock(side_effect=PermissionError)
    monkeypatch.setattr(wx_desktop, "IsolatedDesktop", lambda name: desk)
    assert not mgr.start()
    assert api_desktop_stop({"instance_id": "unconfirmed"}).status_code == 409
    assert mgr.status()["process_state"] == "unknown" and not desk.pid
    assert not mgr.shutdown() and mgr._desk is None
    assert mgr.status()["process_state"] == "unknown"


def test_default_target_rejects_partial_change_before_any_action(monkeypatch):
    from flandora.webui.api.desktop import api_desktop_quit_default_wechat

    mgr = wx_desktop.manager()
    actions = Mock()
    monkeypatch.setattr(wx_desktop, "subprocess", actions)
    w = _FakeDesktop().windows()[0]
    targets = [w, dict(w, pid=789)]
    monkeypatch.setattr(wx_desktop.win32_windows, "enum_wechat_windows", lambda: targets)
    old = mgr.status()["default_target_id"]
    targets[1]["start_time"] += 1
    assert old and old != mgr.status()["default_target_id"]
    assert api_desktop_quit_default_wechat({"default_target_id": old}).status_code == 409
    targets.clear()
    assert api_desktop_quit_default_wechat({"default_target_id": old}).status_code == 404
    monkeypatch.setattr(
        wx_desktop.win32_windows, "enum_wechat_windows", Mock(side_effect=PermissionError)
    )
    assert api_desktop_quit_default_wechat({"default_target_id": old}).status_code == 409
    actions.run.assert_not_called()


def test_runtime_settings_are_frozen_until_restart(desktop_cfg):
    mgr = wx_desktop.manager()
    assert not mgr.status()["restart_required"]
    desktop_cfg(
        ISOLATED_DESKTOP=False, ISOLATED_DESKTOP_NAME="ChangedDesktop", WECHAT_EXE="new.exe"
    )
    status = mgr.status()
    assert (
        status["enabled"]
        and status["desktop"] == "FlandoraTestNoOpen"
        and status["restart_required"]
    )
    restarted = wx_desktop.DesktopManager().status()
    assert not restarted["enabled"] and not restarted["restart_required"]
    assert restarted["desktop"] == "ChangedDesktop"
