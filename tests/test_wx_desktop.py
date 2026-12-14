"""验证：隔离桌面的配置接通、状态判定与安全边界。

不启动真微信、不建真桌面——只验证不用真微信就能判定的部分：可执行文件定位、
配置开关的读取、状态字典的字段语义、以及「没有实例时各操作不得抛异常或误报」。

真实启动/截图/点击的链路另在带真微信的环境上验证过，不在这个文件里重复。

`wx_desktop` 在调用时用 ``getattr(config, ...)`` 读配置，所以这里直接替换配置
属性即可，不需要 ``importlib.reload(config)``——后者会让同进程里其它模块继续
持有重载前的 config 对象，跑全量测试时互相干扰。

两种跑法等价：

    python -m pytest tests/test_wx_desktop.py -q
    python tests/test_wx_desktop.py
"""

import os
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from flandora import config, wx_desktop  # noqa: E402


def _probe_weixin_exe() -> str:
    """找本机的微信可执行文件：环境变量优先，其次注册表与常见安装路径。

    ``FLANDORA_WECHAT_EXE`` 供 CI 与临时环境直接指定；没设就退回桥接自己的定位
    逻辑（注册表 + 各盘 Program Files）。都找不到时返回空串，依赖它的用例 skip 并
    在报告里留下用例名——CI 另有一道把 SKIPPED 打印出来，避免静默跳过。
    """
    for name in ("FLANDORA_WECHAT_EXE", "WECHAT_EXE"):
        value = os.environ.get(name, "").strip()
        if value and os.path.isfile(value):
            return value
    return wx_desktop.find_weixin_exe("")


# 本机若真有微信，才值得验「配置优先」这条；没有就整条 skip，而不是写死一个路径
WECHAT_EXE = _probe_weixin_exe()


@pytest.fixture
def desktop_cfg(monkeypatch):
    """按需设定隔离桌面相关的配置项，用例结束自动还原。"""

    def apply(**overrides):
        for key, value in overrides.items():
            monkeypatch.setattr(config, key, value)

    return apply


# ===== 1. 可执行文件定位 =====


@pytest.mark.skipif(
    not WECHAT_EXE, reason="本机没有微信可执行文件（可用 FLANDORA_WECHAT_EXE 指定路径）"
)
def test_configured_exe_wins_when_exists():
    """配置指定路径有效时优先采用。"""
    assert wx_desktop.find_weixin_exe(WECHAT_EXE) == WECHAT_EXE


def test_auto_locate_returns_existing_path_or_empty():
    """自动定位只返回真实存在的路径，找不到就给空串，不给假路径。"""
    auto = wx_desktop.find_weixin_exe("")
    assert auto == "" or os.path.isfile(auto), f"自动定位返回了不存在的路径 {auto!r}"


def test_bogus_configured_path_falls_back():
    """配置指向不存在的文件时不抛异常，退回自动定位。"""
    bogus = wx_desktop.find_weixin_exe(r"C:\definitely\not\here\Weixin.exe")
    assert bogus == "" or os.path.isfile(bogus), bogus


# ===== 2. 没有实例时的安全边界 =====


def test_unopened_desktop_has_no_windows():
    """未 open 的桌面不应有窗口，也不应报错。"""
    assert wx_desktop.IsolatedDesktop("FlandoraTestNoOpen").windows() == []


def test_close_is_idempotent_on_unstarted():
    """从未启动过的实例，close() 必须幂等（不能因为清理而抛异常）。"""
    desk = wx_desktop.IsolatedDesktop("FlandoraTestNoOpen")
    desk.close()
    assert desk.pid == 0 and desk.handle is None


def test_process_probe_returns_list():
    """进程探测返回列表，不因腾讯系进程缺失而报错。"""
    assert isinstance(wx_desktop.weixin_pids(), list)


def test_default_desktop_check_uses_windows_not_processes():
    """「默认桌面上有没有微信」按窗口判断，不看全系统进程。

    本程序留在隔离桌面上的微信也算 Weixin.exe，按进程判断会把重启挡下来。
    """
    from flandora.win32.windows import enum_wechat_windows

    assert wx_desktop.default_desktop_has_wechat() == bool(enum_wechat_windows())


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
    assert st["logged_in"] is False, st
    assert st["state"] == "absent", st
    assert st["width"] == 0 and st["height"] == 0, st
    assert st["desktop"] == "FlandoraTestDesk", st


def test_screenshot_and_click_fail_quietly_without_instance(desktop_cfg):
    """没有实例时，截图与点击都该安静地失败，不能抛异常或误报成功。"""
    desktop_cfg(ISOLATED_DESKTOP=True, ISOLATED_DESKTOP_NAME="FlandoraTestDesk")
    mgr = wx_desktop.DesktopManager()
    assert mgr.screenshot_png() is None, "没有实例不应截到图"
    assert mgr.click(10, 10) is False, "没有实例不应报告点击成功"
    assert mgr.click(-1, -1) is False, "越界坐标不应报告点击成功"


def test_stop_without_start_is_harmless(desktop_cfg):
    """没启动过就 stop() 必须无害。"""
    desktop_cfg(ISOLATED_DESKTOP=True, ISOLATED_DESKTOP_NAME="FlandoraTestDesk")
    wx_desktop.DesktopManager().stop()


# ===== 4. 关掉开关时不得报告隔离运行中 =====


def test_switch_off_does_not_claim_isolated_running(desktop_cfg):
    """关掉开关时按默认桌面上有没有微信来报 running，且与进程探测口径一致。"""
    desktop_cfg(ISOLATED_DESKTOP=False)
    mgr = wx_desktop.DesktopManager()
    assert mgr.enabled() is False, "config 里关了，enabled() 应为 False"
    st = mgr.status()
    assert st["enabled"] is False, st
    has_wx = bool(wx_desktop.weixin_pids())
    assert st["running"] == has_wx, st
    if not has_wx:
        assert st["state"] == "absent", st
        assert st["logged_in"] is False, st


# ===== 5. 主窗口挑选 =====


def test_main_window_ignores_the_image_viewer():
    """查看器与主窗口同进程同类名，只能按标题区分；挑错会让截图与点击落到查看器。"""
    windows = [
        {
            "hwnd": 1,
            "class": "Qt51514QWindowIcon",
            "title": "图片和视频",
            "width": 1550,
            "height": 912,
        },
        {"hwnd": 2, "class": "Qt51514QWindowIcon", "title": "微信", "width": 990, "height": 766},
    ]

    picked = wx_desktop.pick_main_window(windows)

    assert picked["hwnd"] == 2, picked


def test_main_window_falls_back_to_the_largest_when_title_is_unfamiliar():
    """标题一时认不出时退回按面积取最大，不至于一个窗口都挑不出来。"""
    windows = [
        {"hwnd": 1, "class": "Qt51514QWindowIcon", "title": "", "width": 320, "height": 240},
        {"hwnd": 2, "class": "Qt51514QWindowIcon", "title": "", "width": 990, "height": 766},
    ]

    assert wx_desktop.pick_main_window(windows)["hwnd"] == 2
    assert wx_desktop.pick_main_window([]) is None


# ===== 6. 截图回退与状态兜底 =====


class _FakeDesktop:
    """只实现 `window()` / 截图所需接口的假桌面。"""

    def __init__(self, width=1276, height=669, printwindow_png=None, screen_raw=b"raw"):
        self.is_open = True
        self.preview_id = os.urandom(16)
        self.hwnd = 7
        self.title = "微信"
        self.width = width
        self.height = height
        self.printwindow_png = printwindow_png
        self.screen_raw = screen_raw
        self.printwindow_calls = 0
        self.screen_calls = 0

    def main_window(self, timeout=0.1):
        return {
            "hwnd": self.hwnd,
            "pid": 123,
            "class": "Qt51514QWindowIcon",
            "title": self.title,
            "left": 100,
            "top": 50,
            "width": self.width,
            "height": self.height,
        }

    def capture_png(self, hwnd, width, height):
        self.printwindow_calls += 1
        return self.printwindow_png

    def capture_screen(self, hwnd, left, top, width, height):
        self.screen_calls += 1
        return self.screen_raw


def test_screenshot_falls_back_to_screen_capture(monkeypatch, desktop_cfg):
    """PrintWindow 取不到时改走切桌面抓屏，并把这一点记住，下次不再白试。"""
    desktop_cfg(ISOLATED_DESKTOP=True, ISOLATED_DESKTOP_NAME="FlandoraTestDesk")
    desk = _FakeDesktop(printwindow_png=None)
    monkeypatch.setattr(wx_desktop, "_png_bytes", lambda raw, w, h: b"PNG" if raw else None)
    mgr = wx_desktop.DesktopManager()
    mgr._desk = desk

    assert mgr.screenshot_png() == b"PNG"
    assert desk.printwindow_calls == 1 and desk.screen_calls == 1
    assert mgr._printwindow_ok is False

    assert mgr.screenshot_png() == b"PNG"
    assert desk.printwindow_calls == 1, "已知 PrintWindow 不可用后不应再试"
    assert desk.screen_calls == 2


def test_screenshot_prefers_printwindow_when_it_works(desktop_cfg):
    """4.1 这类能响应 PrintWindow 的窗口不走切屏，避免无谓打扰用户。"""
    desktop_cfg(ISOLATED_DESKTOP=True, ISOLATED_DESKTOP_NAME="FlandoraTestDesk")
    desk = _FakeDesktop(printwindow_png=b"PNG")
    mgr = wx_desktop.DesktopManager()
    mgr._desk = desk

    assert mgr.screenshot_png() == b"PNG"
    assert desk.screen_calls == 0
    assert mgr._printwindow_ok is True


def test_status_treats_large_qt_window_as_logged_in(monkeypatch, desktop_cfg):
    """4.2 的 Qt 主窗口没有 UIA 子树：大尺寸主窗口按已登录算，小尺寸登录页不硬报。"""
    desktop_cfg(ISOLATED_DESKTOP=True, ISOLATED_DESKTOP_NAME="FlandoraTestDesk")
    monkeypatch.setattr(wx_desktop.win32_windows, "state_from_handle", lambda hwnd: "unknown")

    mgr = wx_desktop.DesktopManager()
    mgr._desk = _FakeDesktop(width=1276, height=669)
    st = mgr.status()
    assert st["state"] == "chat" and st["logged_in"] is True, st

    mgr._desk = _FakeDesktop(width=320, height=480)
    st = mgr.status()
    assert st["state"] == "unknown" and st["logged_in"] is False, st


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
    preview = desktop.api_desktop_screenshot()
    assert preview.body == b"PNG" and status["window_id"]
    assert preview.headers["X-Window-Id"] == status["window_id"]
    payload = {"x": 148, "y": 294, "window_id": status["window_id"]}
    assert desktop.api_desktop_click(payload) == {"ok": True}
    for bad in (None, "", 123, "different"):
        assert desktop.api_desktop_click({**payload, "window_id": bad}).status_code == 400
    desk.hwnd += 1
    assert desktop.api_desktop_click(payload).status_code == 400
    desk.hwnd -= 1
    desk.width += 1
    assert desktop.api_desktop_click(payload).status_code == 400
    desk.width -= 1
    desk.title = "图片和视频"
    assert not mgr.status()["window_id"]
    assert desktop.api_desktop_click(payload).status_code == 400
    desk.title = "微信"
    monkeypatch.setattr(mgr, "privilege_status", lambda hwnd: {"blocked": True})
    assert desktop.api_desktop_click(payload).status_code == 400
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


def test_privilege_warning_is_logged_once(monkeypatch, caplog):
    """状态查询会被反复调用，权限警告只写一次日志。"""
    mgr = wx_desktop.DesktopManager()
    monkeypatch.setattr(
        mgr,
        "privilege_status",
        lambda hwnd: {"self_elevated": False, "wechat_elevated": None, "blocked": True},
    )
    with caplog.at_level("WARNING", logger="wx_desktop"):
        mgr._warn_privilege_once(7)
        mgr._warn_privilege_once(7)
    assert len([r for r in caplog.records if "权限级别不一致" in r.getMessage()]) == 1


# ===== 8. 进程级单例 =====


def test_manager_is_process_singleton():
    """manager() 必须是同一个对象：桌面句柄只能有一个持有者。"""
    assert wx_desktop.manager() is wx_desktop.manager()


def main() -> int:
    """脚本直跑：本文件的用例依赖 fixture 与 skipif，改委托给 pytest。"""
    return pytest.main([os.path.abspath(__file__), "-q"])


if __name__ == "__main__":
    raise SystemExit(main())
