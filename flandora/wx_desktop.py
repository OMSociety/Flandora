"""把微信放到独立的 Desktop 上运行，从而让它不抢默认桌面的前台。

## 为什么需要这个

向微信投递输入（无论鼠标消息、`WM_CHAR` 还是 UIA 动作）都会让微信把它自己
激活到前台——这是微信自身的行为，逐机制实测见
`docs/known-limits-desktop.md`。

但「抢前台」是**桌面局部**的：每个 Desktop 有自己的前台窗口。把微信放到另一个
Desktop 上，它升到前台只影响那个桌面，用户所在的 Default 桌面不受影响。

## 代价（必须写清楚）

1. 微信必须由本程序启动，不能是用户双击打开的那个——Windows 上微信单实例互斥，
   Default 桌面上已有实例时，隔离实例只会停在登录窗。
2. 隔离桌面用户看不见，所以登录得靠**截图**：本模块提供 `capture()`，面板把
   登录页画面显示出来，用户扫码或用手机确认。实测该界面文案为「需在手机上完成登录」。
3. 隔离桌面上 UIA 的 `Invoke` 不生效（Qt 在窗口未激活时不响应），点击要走
   `PostMessage` 投鼠标消息。
4. 投递鼠标消息与 UIA 动作都受 UIPI 约束：微信以管理员权限运行时，桥接也必须
   提权，否则点击与发送都会被系统静默丢弃。`DesktopManager.status()` 会带上
   双方的权限级别，面板据此提示用户。

## 用法

    d = IsolatedDesktop()          # 造桌面
    d.launch(wechat_exe)           # 在其上启动微信
    win = d.main_window()          # 找主窗（登录页也行）
    if win:
        png = d.capture_png(win["hwnd"], win["width"], win["height"])
    d.close()                      # 清理
"""

from __future__ import annotations

import ctypes
import hashlib
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from ctypes import wintypes

from .config.fields import valid_desktop_name
from .win32 import windows as win32_windows

log = logging.getLogger("wx_desktop")

DESKTOP_ALL_ACCESS = 0x000F01FF
PW_RENDERFULLCONTENT = 0x00000002
WM_CLOSE = 0x0010
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
MK_LBUTTON = 0x0001
SRCCOPY = 0x00CC0020

#: 切桌面抓屏会短暂占用用户的键盘与鼠标，同一时刻只允许一个抓取。
_CAPTURE_LOCK = threading.Lock()

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


class DesktopError(Exception):
    """隔离桌面操作失败。消息面向终端用户。"""


class WeChatAlreadyRunning(DesktopError):
    """默认桌面上已有微信在跑，隔离实例会停在登录窗。"""


def default_desktop_has_wechat() -> bool:
    """按桌面而不是系统进程名判断，无法核实时不能再启动一份。"""
    try:
        return bool(win32_windows.default_wechat_windows())
    except OSError as exc:
        raise DesktopError("无法核实默认桌面上的微信，请检查窗口和权限。") from exc


def _default_targets() -> list[tuple[int, str, float]]:
    instances = {
        (w["pid"], w["process"], w["start_time"]) for w in win32_windows.enum_wechat_windows()
    }
    if len({pid for pid, _, _ in instances}) != len(instances):
        raise DesktopError("默认桌面窗口归属已变化")
    return sorted(instances)


def _quit_default_desktop_wechat(instances: list[tuple[int, str, float]]) -> tuple[int, int]:
    """返回已确认结束与无法确认结束的实例数。

    只由用户在面板上显式点击触发。用户自己开的微信不参与启动/退出流程，
    不会被静默杀掉——要腾出隔离实例的位置，必须由人来按这个按钮。
    """
    killed = 0
    for pid, process, started in instances:
        _kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = _kernel32.OpenProcess(0x101000, False, pid)
        if not handle:
            continue
        handle = wintypes.HANDLE(handle)
        try:
            if process not in win32_windows.WECHAT_PROCESSES or win32_windows.process_identity(
                pid
            ) != (process, started):
                continue
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/F"],
                capture_output=True,
                creationflags=0x08000000,
            )
            if not result.returncode and _kernel32.WaitForSingleObject(handle, 1000) == 0:
                killed += 1
                log.info("已按用户要求结束默认桌面上的微信（pid=%d）", pid)
        except OSError as exc:
            log.warning("结束默认桌面上的微信失败（pid=%d）：%s", pid, exc)
        finally:
            _kernel32.CloseHandle(handle)
    return killed, len(instances) - killed


class IsolatedDesktop:
    """一个独立的 Desktop，微信可在其上运行而不打扰默认桌面。"""

    def __init__(self, name: str = "FlandoraSandbox") -> None:
        if not valid_desktop_name(name):
            raise DesktopError("隔离桌面名称无效，不能使用系统桌面名称或路径。")
        self.name = name
        self.preview_id = os.urandom(16)
        self.instance_id = ""
        self.handle = None
        self.pid = 0
        self._proc = _PROCESS_INFORMATION()
        self._identity: tuple[str, float] | None = None
        self._close_requested = 0
        self.input_guard = _InputGuard()

    # ---------- 生命周期 ----------

    def open(self) -> None:
        if self.handle:
            return
        h = _user32.CreateDesktopW(self.name, None, None, 0, DESKTOP_ALL_ACCESS, None)
        if not h:
            raise DesktopError(f"创建隔离桌面失败（错误码 {ctypes.get_last_error()}）")
        self.handle = h
        log.info("已创建隔离桌面 %s", self.name)

    def open_existing(self) -> bool:
        """打开同名桌面，但不启动任何程序——用于接管上一次运行留下的微信。"""
        if self.handle:
            return True
        h = _user32.OpenDesktopW(self.name, 0, False, DESKTOP_ALL_ACCESS)
        if not h:
            if ctypes.get_last_error() == 2:  # ERROR_FILE_NOT_FOUND
                return False
            raise DesktopError("无法核实原有隔离桌面，请检查权限")
        self.handle = h
        return True

    @property
    def is_open(self) -> bool:
        """桌面句柄是否已就绪，不代表微信仍在运行。"""
        return bool(self.handle)

    def launch(self, exe: str) -> int:
        """在该桌面上启动程序，返回 pid。"""
        self.open()
        if default_desktop_has_wechat():
            raise WeChatAlreadyRunning(
                "默认桌面上已有微信在运行。隔离模式要求由本程序启动微信，"
                "可以在「微信画面」页点「结束桌面上的微信」把它关掉后重试。"
            )
        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(si)
        si.lpDesktop = f"WinSta0\\{self.name}"
        pi = _PROCESS_INFORMATION()
        ok = _kernel32.CreateProcessW(
            exe, None, None, None, False, 0, None, None, ctypes.byref(si), ctypes.byref(pi)
        )
        if not ok:
            raise DesktopError(
                f"在隔离桌面上启动 {os.path.basename(exe)} 失败（错误码 {ctypes.get_last_error()}）"
            )
        self._proc = pi
        self.pid = pi.dwProcessId
        self.instance_id = os.urandom(16).hex()
        log.info("已在隔离桌面启动 %s（pid=%d）", os.path.basename(exe), self.pid)
        return self.pid

    def close(self) -> None:
        """只结束启动或接管时确认的实例。持有进程句柄，避免核验后 PID 被复用。"""
        state, _, _, _ = self.inspect(adopt=False)
        if state == "unknown":
            raise DesktopError("无法核实隔离微信，未结束进程")
        if state == "running":
            _kernel32.OpenProcess.restype = wintypes.HANDLE
            handle = _kernel32.OpenProcess(0x101000, False, self.pid)
            if handle:
                try:
                    if self._alive():
                        result = subprocess.run(
                            ["taskkill", "/PID", str(self.pid), "/T", "/F"],
                            capture_output=True,
                            creationflags=0x08000000,
                        )
                        if (
                            result.returncode
                            or _kernel32.WaitForSingleObject(wintypes.HANDLE(handle), 1000) != 0
                        ):
                            raise DesktopError("无法关闭隔离微信，请检查权限")
                finally:
                    _kernel32.CloseHandle(wintypes.HANDLE(handle))
            elif ctypes.get_last_error() != 87:
                raise DesktopError("无法核实隔离微信，未结束进程")
        self.close_quietly()

    def close_quietly(self) -> None:
        """释放本地句柄，不结束进程。"""
        for h in (self._proc.hThread, self._proc.hProcess):
            try:
                if h:
                    _kernel32.CloseHandle(h)
            except Exception:
                pass
        self._proc = _PROCESS_INFORMATION()
        if self.handle:
            try:
                _user32.CloseDesktop(self.handle)
            except Exception:
                pass
            self.handle = None
        self.pid = 0
        self._identity = None
        self.instance_id = ""

    # ---------- 窗口 ----------

    def _alive(self) -> bool:
        if self._proc.hProcess:
            result = _kernel32.WaitForSingleObject(wintypes.HANDLE(self._proc.hProcess), 0)
            if result == 0:
                return False
            if result != 258:  # WAIT_TIMEOUT
                raise OSError("无法确认微信进程状态")
        identity = win32_windows.process_identity(self.pid)
        if identity is None:
            return False
        if (
            self._identity is None
            and self._proc.hProcess
            and identity[0] in win32_windows.WECHAT_PROCESSES
        ):
            self._identity = identity
        if identity != self._identity:
            raise OSError("微信进程身份已改变")
        return True

    def windows(self) -> list[dict]:
        """枚举指定桌面，不把标题或可见性当作进程存活依据。"""
        if not self.handle:
            return []
        return win32_windows.isolated_windows(self.name)

    def inspect(
        self, *, adopt: bool = True, dismiss_update: bool = False
    ) -> tuple[str, dict | None, str, int]:
        """返回进程状态、可操作窗口、选择结果与主窗候选数。"""
        try:
            windows = self.windows()
            win, selection, count = win32_windows.select_isolated(windows)
            owners = {
                (w["pid"], w["process"], w["start_time"])
                for w in windows
                if w["process"] in win32_windows.WECHAT_PROCESSES
                and win32_windows.is_main_window(w)
            }
            if selection == "unknown" or len(owners) > 1:
                return "unknown", None, "unknown", count
            if self.pid:
                if not self._alive():
                    if windows:
                        return "unknown", None, "unknown", count
                    return "exited", None, "absent", 0
                if owners and (self.pid, *self._identity) not in owners:
                    return "unknown", None, "unknown", count
            elif windows:
                # 无标题、辅助窗只阻止重复拉起；状态轮询不认领后来出现的实例。
                if not adopt or not owners or not count:
                    return "unknown", None, "unknown", count
                pid, process, started = owners.pop()
                if win32_windows.process_identity(pid) != (process, started):
                    return "unknown", None, "unknown", count
                self.pid = pid
                self._identity = (process, started)
                self.instance_id = os.urandom(16).hex()
                log.info("已接管隔离桌面上正在运行的微信（窗口状态：%s）", selection)
            else:
                return "exited", None, "absent", 0
        except OSError:
            return "unknown", None, "unknown", 0
        if win:
            if dismiss_update and not self.input_guard.closing.is_set():
                self._dismiss_update(windows, win)
            left, top, right, bottom = win["rect"]
            win = dict(win, left=left, top=top, width=right - left, height=bottom - top)
        return "running", win, selection, count

    def _dismiss_update(self, windows: list[dict], main: dict) -> None:
        """只对已核实的隔离实例请求关窗，不点击更新按钮或结束进程。"""
        updates = [w for w in windows if w.get("uia_class") == win32_windows.UPDATE_WINDOW_CLASS]
        if not updates:
            self._close_requested = 0
            return
        if len(updates) != 1 or main.get("uia_class") != win32_windows.MAIN_UIA_CLASS:
            return
        update = updates[0]
        hwnd = update["hwnd"]
        if (
            hwnd in (main["hwnd"], self._close_requested)
            or update["pid"] != self.pid
            or (update["process"], update["start_time"]) != self._identity
            or win32_windows.uia_root_class(hwnd, self.pid) != win32_windows.UPDATE_WINDOW_CLASS
        ):
            return
        # WM_CLOSE 异步投递。同一弹窗未消失前不因发送复核或面板轮询重复投递。
        self._close_requested = hwnd
        if not _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0):
            log.warning("请求关闭隔离微信更新窗失败（错误码 %d）", ctypes.get_last_error())
        else:
            log.info("已请求关闭隔离微信更新窗")

    def main_window(self, timeout: float = 30.0) -> dict | None:
        """等到主窗口出现（登录页也算），返回窗口信息。"""
        deadline = time.monotonic() + timeout
        while self.is_open:
            state, pick, selection, _ = self.inspect()
            if state != "running" or pick or selection != "absent" or time.monotonic() >= deadline:
                return pick
            time.sleep(0.5)
        return None

    # ---------- 截图与点击 ----------

    def capture(self, hwnd: int, width: int, height: int) -> bytes:
        """PrintWindow 同步等待窗口响应，调用方只等待一次取帧的时间预算。"""
        if not hwnd or width <= 0 or height <= 0:
            raise CaptureError("prepare")
        return _run_capture(lambda: _capture_bitmap(hwnd, width, height))

    def capture_png(self, hwnd: int, width: int, height: int) -> bytes:
        """截图为 PNG 字节，供面板直接返回。"""
        return _png_bytes(self.capture(hwnd, width, height), width, height)

    def capture_screen(self, hwnd: int, left: int, top: int, width: int, height: int) -> bytes:
        """把本桌面切成当前桌面抓一帧，抓完切回，返回窗口区域的 BGRA 像素。

        窗口可能不响应 `PrintWindow`；隔离桌面在后台时不参与合成，
        `BitBlt` 也读不到像素。让本桌面成为当前桌面后，屏幕 DC
        才有内容。抓取期间键盘与鼠标会落到本桌面；面板只有手动刷新且后台
        绘制明确失败时才允许切屏。
        """
        if not self.handle or not hwnd or width <= 0 or height <= 0:
            raise CaptureError("prepare")
        name = self.name
        deadline = time.monotonic() + _CAPTURE_TIMEOUT
        return _run_capture(
            lambda: _capture_current_desktop(
                name, hwnd, left, top, width, height, deadline, self.input_guard
            )
        )

    def click(self, hwnd: int, client_x: int, client_y: int) -> bool:
        """向窗口投递一次左键点击（客户区坐标），三条消息都送达才算成功。

        投递受 UIPI 约束：微信与桥接的权限级别不一致时 `PostMessageW` 返回 0，
        点击不会生效——失败必须如实返回，不能报成功。
        """
        lp = (client_y << 16) | (client_x & 0xFFFF)
        try:
            posts = (
                (WM_MOUSEMOVE, 0),
                (WM_LBUTTONDOWN, MK_LBUTTON),
                (WM_LBUTTONUP, 0),
            )
            for message, wparam in posts:
                if not _user32.PostMessageW(hwnd, message, wparam, lp):
                    log.warning(
                        "投递点击被窗口拒绝（错误码 %d）：微信与桥接的权限级别可能不一致",
                        ctypes.get_last_error(),
                    )
                    return False
                time.sleep(0.05)
        except Exception as exc:  # noqa: BLE001
            log.warning("投递点击失败：%s", exc)
            return False
        return True


# ====================================================================
# 微信可执行文件定位
# ====================================================================

# 常见安装位置。微信 4.x 的进程名是 Weixin.exe；WeChat.exe 也一并认。
_CANDIDATE_DIRS = (
    r"C:\Program Files\Tencent\Weixin",
    r"C:\Program Files (x86)\Tencent\Weixin",
    r"C:\Program Files\Tencent\WeChat",
    r"C:\Program Files (x86)\Tencent\WeChat",
)

_EXE_NAMES = ("Weixin.exe", "WeChat.exe")
# 注册表与安装目录里用到的产品名
_PRODUCT_NAMES = ("Weixin", "WeChat")


class CaptureError(DesktopError):
    """取帧失败的阶段与实际读取的行数，不包含窗口内容。"""

    def __init__(self, stage: str, lines: int = 0) -> None:
        super().__init__(stage)
        self.stage = stage
        self.lines = lines


_CAPTURE_TIMEOUT = 2.0
# 与 EnumDesktopWindows 回调一致，避免高位为 1 的 HWND 被 ctypes 当作负数。
_user32.GetTopWindow.restype = wintypes.HWND
_user32.GetWindow.restype = wintypes.HWND


def _run_capture(grab: Callable[[], bytes]) -> bytes:
    """超时只结束等待。同步 Win32 调用不可取消，工作线程完成清理后才能再次取帧。"""
    result: bytes | None = None
    error: Exception | None = None

    def work() -> None:
        nonlocal result, error
        try:
            result = grab()
        except Exception as exc:
            error = exc
        finally:
            _CAPTURE_LOCK.release()

    if not _CAPTURE_LOCK.acquire(blocking=False):
        raise CaptureError("busy")
    try:
        thread = threading.Thread(target=work, name="flandora-capture", daemon=True)
        thread.start()
    except Exception as exc:
        _CAPTURE_LOCK.release()
        raise CaptureError("prepare") from exc
    thread.join(_CAPTURE_TIMEOUT)
    if thread.is_alive():
        raise CaptureError("timeout")
    if isinstance(error, CaptureError):
        raise error
    if result is None:
        raise CaptureError("prepare") from error
    return result


def _is_input_desktop(desk: int) -> bool:
    active = wintypes.BOOL()
    needed = wintypes.DWORD()
    # UOI_IO 检验桌面对象是否正在接收输入；不同句柄也可能指向同一个桌面。
    return bool(
        _user32.GetUserObjectInformationW(
            desk, 6, ctypes.byref(active), ctypes.sizeof(active), ctypes.byref(needed)
        )
        and active.value
    )


def _monitor_rects() -> list[tuple[int, int, int, int]]:
    monitors = []

    @ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HANDLE, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
    )
    def collect(_, _dc, rect, _data):
        r = rect.contents
        monitors.append((r.left, r.top, r.right, r.bottom))
        return True

    if not _user32.EnumDisplayMonitors(None, None, collect, 0):
        raise CaptureError("occluded")
    return monitors


def _covered_by_monitors(bounds, monitors) -> bool:
    """按显示器的水平边界分列；每列都必须从顶到底无缺口。"""
    left, top, right, bottom = bounds
    if left >= right or top >= bottom:
        return False
    edges = sorted(
        {left, right} | {x for a, _, b, _ in monitors for x in (a, b) if left < x < right}
    )
    for start, end in zip(edges, edges[1:]):
        covered = top
        for y, stop in sorted((y, stop) for a, y, b, stop in monitors if a <= start and b >= end):
            if y > covered:
                break
            covered = max(covered, stop)
        if covered < bottom:
            return False
    return True


def _check_screen_target(desk: int, hwnd: int, bounds: tuple[int, int, int, int]) -> None:
    """抓屏只认隔离桌面上位置未变、未被别的顶层窗口遮住的目标。"""
    left, top, right, bottom = bounds
    if not _covered_by_monitors(bounds, _monitor_rects()):
        raise CaptureError("occluded")
    windows: set[int] = set()

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def collect(candidate, _):
        windows.add(candidate)
        return True

    if not _user32.EnumDesktopWindows(desk, collect, 0) or hwnd not in windows:
        raise CaptureError("changed")
    # 按真实 Z 序从最上方走到目标。窗口变化导致遇到陌生句柄或重复时直接作废。
    current = _user32.GetTopWindow(None)
    while current in windows:
        candidate = current
        windows.remove(candidate)
        current = _user32.GetWindow(candidate, 2)  # GW_HWNDNEXT
        if not _user32.IsWindowVisible(candidate) or _user32.IsIconic(candidate):
            if candidate == hwnd:
                raise CaptureError("changed")
            continue
        rect = wintypes.RECT()
        if not _user32.GetWindowRect(candidate, ctypes.byref(rect)):
            raise CaptureError("changed")
        if candidate == hwnd:
            if (rect.left, rect.top, rect.right, rect.bottom) != bounds:
                raise CaptureError("changed")
            return
        if max(left, rect.left) < min(right, rect.right) and max(top, rect.top) < min(
            bottom, rect.bottom
        ):
            raise CaptureError("occluded")
    raise CaptureError("changed")


class _InputGuard:
    """恢复未核实时保留原桌面句柄。生命周期独立于目标窗口和取帧请求。"""

    def __init__(self):
        self.closing = threading.Event()
        self._switching = threading.Lock()
        self._original = None

    def _pending(self) -> bool:
        if self._original:
            if not _is_input_desktop(self._original):
                return True
            _user32.CloseDesktop(self._original)
            self._original = None
        return False

    def pending(self) -> bool:
        if not self._switching.acquire(blocking=False):
            return False  # 切换中，恢复结果尚未落定
        try:
            return self._pending()
        finally:
            self._switching.release()

    def drain(self, timeout: float) -> bool:
        self.closing.set()
        if not self._switching.acquire(timeout=timeout):
            return False
        try:
            return not self._pending()
        finally:
            self._switching.release()

    @contextmanager
    def switched(self, desk: int, deadline: float):
        with self._switching:
            if self._pending():
                raise CaptureError("restore")
            if self.closing.is_set():
                raise CaptureError("changed")
            original = _user32.OpenInputDesktop(0, False, 0x0101)  # SWITCHDESKTOP | READOBJECTS
            if not original:
                raise CaptureError("switch")
            try:
                if time.monotonic() >= deadline:
                    raise CaptureError("timeout")
                if (
                    _is_input_desktop(desk)
                    or not _is_input_desktop(original)
                    or self.closing.is_set()
                    or not _user32.SwitchDesktop(desk)
                ):
                    raise CaptureError("switch")
                self._original = original
                try:
                    yield
                finally:
                    _switch_back(original)
                    self._original = None
            finally:
                if not self._original:
                    _user32.CloseDesktop(original)


def _capture_current_desktop(
    name: str,
    hwnd: int,
    left: int,
    top: int,
    width: int,
    height: int,
    deadline: float,
    guard: _InputGuard,
) -> bytes:
    """线程自持桌面句柄，管理器在调用超时后可以独立关闭自己的句柄。"""
    bounds = left, top, left + width, top + height
    previous = _user32.GetThreadDesktop(_kernel32.GetCurrentThreadId())
    with ExitStack() as cleanup:
        desk = _user32.OpenDesktopW(name, 0, False, DESKTOP_ALL_ACCESS)
        if not desk:
            raise CaptureError("prepare")
        cleanup.callback(_user32.CloseDesktop, desk)
        if not previous or not _user32.SetThreadDesktop(desk):
            raise CaptureError("prepare")

        @cleanup.callback
        def detach() -> None:
            # CloseDesktop 不能关闭仍被线程使用的桌面句柄。
            if not _user32.SetThreadDesktop(previous):
                raise CaptureError("restore")

        _check_screen_target(desk, hwnd, bounds)
        cleanup.enter_context(guard.switched(desk, deadline))
        time.sleep(0.35)  # 给桌面合成留时间，不作为画面已就绪的判据
        _check_screen_target(desk, hwnd, bounds)
        if time.monotonic() >= deadline:
            raise CaptureError("timeout")
        if not _is_input_desktop(desk):
            raise CaptureError("switch")
        raw = _bitblt_screen(left, top, width, height)
        if not _is_input_desktop(desk):
            raise CaptureError("switch")
        _check_screen_target(desk, hwnd, bounds)
        return raw


def _switch_back(original: int) -> None:
    """无法确认已切回原输入桌面时，不交付这一帧。"""
    for attempt in range(3):
        if _user32.SwitchDesktop(original) and _is_input_desktop(original):
            return
        if attempt < 2:
            time.sleep(0.1)
    log.error("无法恢复抓屏前的输入桌面（错误码 %d）", ctypes.get_last_error())
    raise CaptureError("restore")


def _bitblt_screen(left: int, top: int, width: int, height: int) -> bytes:
    return _capture_bitmap(None, width, height, left, top)


def _capture_bitmap(
    hwnd: int | None, width: int, height: int, left: int = 0, top: int = 0
) -> bytes:
    """窗口绘制和屏幕复制共用位图的选入、移出与完整性检查。"""
    hdc = _user32.GetDC(None) if hwnd is None else _user32.GetWindowDC(hwnd)
    if not hdc:
        raise CaptureError("prepare")
    mem = bmp = None
    try:
        mem = _gdi32.CreateCompatibleDC(hdc)
        if not mem:
            raise CaptureError("prepare")
        bmp = _gdi32.CreateCompatibleBitmap(hdc, width, height)
        if not bmp:
            raise CaptureError("prepare")
        old = _gdi32.SelectObject(mem, bmp)
        if not old:
            raise CaptureError("prepare")
        try:
            if hwnd is None:
                ok = _gdi32.BitBlt(mem, 0, 0, width, height, hdc, left, top, SRCCOPY)
            else:
                ok = _user32.PrintWindow(hwnd, mem, PW_RENDERFULLCONTENT)
        finally:
            # GetDIBits 要求待读位图不在任何设备上下文中。
            if _gdi32.SelectObject(mem, old) != bmp:
                raise CaptureError("prepare")
        if not ok:
            raise CaptureError("draw")
        bi = _BITMAPINFO()
        bi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bi.bmiHeader.biWidth = width
        bi.bmiHeader.biHeight = -height
        bi.bmiHeader.biPlanes = 1
        bi.bmiHeader.biBitCount = 32
        buf = ctypes.create_string_buffer(width * height * 4)
        lines = _gdi32.GetDIBits(hdc, bmp, 0, height, buf, ctypes.byref(bi), 0)
        if lines != height:
            raise CaptureError("read", lines)
        return buf.raw
    finally:
        if mem:
            _gdi32.DeleteDC(mem)
        if bmp:
            _gdi32.DeleteObject(bmp)
        _user32.ReleaseDC(hwnd, hdc)


def _png_bytes(raw: bytes, width: int, height: int) -> bytes:
    """面板只接收 PNG；编码失败不能把 BGRA 裸数据作为图片返回。"""
    import io

    try:
        from PIL import Image

        img = Image.frombuffer("RGBA", (width, height), raw, "raw", "BGRA", 0, 1)
        out = io.BytesIO()
        img.convert("RGB").save(out, format="PNG")
        return out.getvalue()
    except Exception as exc:
        raise CaptureError("encode", height) from exc


# 每个盘符下可能装 Tencent 系产品的两级目录名
_PROGRAM_DIRS = ("Program Files", "Program Files (x86)")


def _drive_roots() -> list:
    """所有存在的盘符根，C 盘排最前（绝大多数安装在这里）。"""
    found = [f"{ch}:\\" for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if os.path.exists(f"{ch}:\\")]
    return sorted(found, key=lambda r: (r[0] != "C", r))


def _registry_dirs() -> list:
    """从注册表取微信安装目录。

    实测（微信 4.1.15.56）：
      `HKCU\\SOFTWARE\\Tencent\\Weixin` 的值 `InstallPath` 记的就是安装目录（装到非 C 盘也照记）

    各安装方式把路径写在哪一键没有实机可验，所以 hive、键路径、值名都多试几个，命中即止。
    取不到不算错——后面还有常见位置与逐盘扫描兜着。
    """
    try:
        import winreg
    except ImportError:
        return []
    dirs = []
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for prefix in ("SOFTWARE", r"SOFTWARE\WOW6432Node"):
            for product in _PRODUCT_NAMES:
                try:
                    with winreg.OpenKey(hive, rf"{prefix}\Tencent\{product}") as key:
                        for value in ("InstallPath", "InstallDir", "Path"):
                            try:
                                path, _ = winreg.QueryValueEx(key, value)
                            except OSError:
                                continue
                            if isinstance(path, str) and path:
                                dirs.append(path)
                except OSError:
                    continue
    return dirs


def find_weixin_exe(configured: str = "") -> str:
    """定位微信可执行文件。

    依次试：配置 → 环境变量 `WECHAT_EXE` → 注册表记录的安装目录 → 常见安装位置 →
    逐盘扫 `Program Files` 与 `Program Files (x86)`（两条都扫，微信有装在 32 位
    目录下的，也有装在非 C 盘的）。

    `Weixin.exe` 只是启动器，真正的版本目录里是 `Weixin.dll`——要启动的就是启动器
    本身，所以找它是对的。
    """
    if configured and os.path.isfile(configured):
        return configured
    env = os.environ.get("WECHAT_EXE", "")
    if env and os.path.isfile(env):
        return env

    dirs = _registry_dirs() + list(_CANDIDATE_DIRS)
    for root in _drive_roots():
        for prog in _PROGRAM_DIRS:
            for product in _PRODUCT_NAMES:
                dirs.append(os.path.join(root, prog, "Tencent", product))

    for d in dirs:
        for n in _EXE_NAMES:
            p = os.path.join(d, n)
            if os.path.isfile(p):
                return p
    return ""


_EXE_CACHE: dict[str, tuple[str, float]] = {}
_EXE_LOCK = threading.Lock()


def cached_weixin_exe(configured: str = "", *, reprobe: bool = False) -> str:
    """带缓存的 `find_weixin_exe`，供面板频繁查询「本机到底有没有微信」。

    搜索要扫注册表与各盘 Program Files，单次要几百毫秒到数秒；状态查询每 2 秒
    一次，不能每次重扫。按运行配置值分键，未命中缓存十秒；显式刷新立即重探。
    """
    key = configured or ""
    with _EXE_LOCK:
        path, expires = _EXE_CACHE.get(key, ("", 0.0))
        if not reprobe:
            if path and os.path.isfile(path):
                return path
            if not path and time.monotonic() < expires:
                return ""
        path = find_weixin_exe(key)
        _EXE_CACHE[key] = path, time.monotonic() + 10
        return path


# ====================================================================
# 进程级管理器（供 bridge 主流程与面板共用）
# ====================================================================


def _executable_version(path: str) -> str:
    """只读窗口所属程序的版本资源；不从安装路径或历史记录猜版本。"""
    version = ctypes.windll.version
    size = version.GetFileVersionInfoSizeW(path, None)
    if not size:
        return ""
    data = ctypes.create_string_buffer(size)
    ptr = ctypes.POINTER(wintypes.DWORD)()
    length = wintypes.UINT()
    if not version.GetFileVersionInfoW(path, 0, size, data) or not version.VerQueryValueW(
        data, "\\", ctypes.byref(ptr), ctypes.byref(length)
    ):
        return ""
    if length.value < 16 or not ptr or ptr[0] != 0xFEEF04BD:  # VS_FIXEDFILEINFO
        return ""
    return f"{ptr[2] >> 16}.{ptr[2] & 65535}.{ptr[3] >> 16}.{ptr[3] & 65535}"


def _desktop_settings() -> tuple[bool, str, str]:
    from . import config

    settings = config.load_config()
    return settings.ISOLATED_DESKTOP, settings.ISOLATED_DESKTOP_NAME, settings.WECHAT_EXE


class DesktopManager:
    """隔离桌面的进程级唯一入口。

    主流程用它启动/接管微信，面板用它取登录截图与转发点击。两者拿到的必须是
    同一个 `IsolatedDesktop`——桌面句柄与 pid 都挂在实例上，各建一个会互相抢。
    """

    def __init__(self) -> None:
        self._settings = _desktop_settings()
        self._default_key = os.urandom(16)
        self._desk: IsolatedDesktop | None = None
        self._lock = threading.Lock()
        self._error = ""
        self._probe = "unprobed"
        self._input_guard = _InputGuard()
        self._preview_lock = threading.Lock()
        self._target = ""
        self._frame_id = ""
        self._last_capture: dict | None = None
        self._click_until = 0.0
        self._version = ""
        # 权限级别不一致的警告只写一次日志，状态查询会反复触发。
        self._privilege_warned = False

    # ---- 生命周期 ----

    def enabled(self) -> bool:
        return self._settings[0]

    def desktop_name(self) -> str:
        return self._settings[1]

    def _default_id(self, instances: list[tuple[int, str, float]]) -> str:
        if not instances:
            return ""
        return hashlib.blake2s(
            repr(instances).encode(), key=self._default_key, digest_size=16
        ).hexdigest()

    def quit_default(self, default_target_id: str) -> tuple[int, int]:
        """核验用户确认时的实例集合，集合变化时不处理其中任何一个。"""
        with self._lock:
            if (
                not self.enabled()
                or self._input_guard.closing.is_set()
                or self._inspect()[0] == "running"
            ):
                raise DesktopError("当前无需结束默认桌面微信")
            instances = _default_targets()
            if not instances:
                return 0, 0
            if not default_target_id or default_target_id != self._default_id(instances):
                raise DesktopError("默认桌面微信实例已变化，请重新确认。")
            self._default_key = os.urandom(16)
            return _quit_default_desktop_wechat(instances)

    def start(self) -> bool:
        """只在明确没有存活实例时启动；接管不要求窗口已可操作。"""
        with self._lock:
            try:
                if not self.enabled():
                    raise DesktopError("隔离桌面模式未开启")
                if self._input_guard.closing.is_set():
                    raise DesktopError("正在关闭隔离桌面")
                desk = self._desk
                if desk and desk.is_open:
                    state, _, _, _ = self._inspect(adopt=True)
                    if state == "running":
                        self._error = ""
                        return True
                    # 旧实例确认退出后，只有启动请求能重新打开桌面并核实新实例。
                    if state == "unknown" and (not desk.pid or desk._alive()):
                        raise DesktopError("无法核实隔离微信，未重复启动")
                    desk.close_quietly()
                    self._desk = None
                self._probe = "unknown"
                desk = IsolatedDesktop(self.desktop_name())
                desk.input_guard = self._input_guard
                if desk.open_existing():
                    self._desk = desk
                    state, _, _, _ = self._inspect(adopt=True)
                    if state == "running":
                        self._error = ""
                        return True
                    if state == "unknown":
                        raise DesktopError("无法核实隔离微信，未重复启动")
                self._probe = "exited"
                exe = cached_weixin_exe(self._settings[2], reprobe=True)
                if not exe:
                    raise DesktopError("找不到微信可执行文件，请检查 wechat_exe 配置。")
                try:
                    desk.launch(exe)
                except DesktopError:
                    desk.close_quietly()
                    self._desk = None
                    raise
                self._desk = desk
                self._error = ""
            except (OSError, DesktopError) as exc:
                self._error = (
                    str(exc) if isinstance(exc, DesktopError) else "无法核实隔离微信进程身份"
                )
                log.error("隔离桌面启动失败：%s", self._error)
                return False
        # 等待新进程的窗口时不能长期持锁，否则面板无法查询状态或停止。
        deadline = time.monotonic() + 60
        while True:
            with self._lock:
                if desk is not self._desk:
                    return False
                state, win, _, _ = self._inspect()
                if state == "exited":
                    self._error = "微信启动后已退出，请检查客户端状态"
                    return False
                if not win and time.monotonic() >= deadline:
                    log.warning("隔离桌面上 60 秒内未确认可用的微信窗口")
                    if state != "running":
                        self._error = "等待 60 秒后仍无法核实隔离微信，请检查客户端和权限。"
                        return False
                    return True
            if win:
                self._warn_privilege_once(win["hwnd"])
                return True
            time.sleep(0.5)

    def stop(self, *, instance_id: str | None = None) -> None:
        with self._lock:
            state, _, _, _ = self._inspect()
            if instance_id is not None and (
                state != "running" or not instance_id or instance_id != self._desk.instance_id
            ):
                raise DesktopError("隔离微信实例已变化，请重新确认")
            if state == "unknown":
                raise DesktopError("无法确认隔离微信实例，未结束进程")
            if self._desk:
                self._desk.close()
                self._desk = None
                self._probe = "exited"
            self._reset_target("")
            self._error = ""

    def shutdown(self, timeout: float = 3.0) -> bool:
        """阻止新取帧，不持管理锁等待可能已超时的抓屏线程恢复输入桌面。"""
        if not self._input_guard.drain(timeout):
            log.error("退出时无法确认原输入桌面已恢复，未关闭隔离微信")
            return False
        try:
            self.stop()
        except (DesktopError, OSError):
            with self._lock:
                if self._desk:
                    self._desk.close_quietly()
                    self._desk = None
                    self._probe = "unknown"
                    self._reset_target("")
            log.error("退出时无法确认隔离微信已关闭")
            return False
        return True

    # ---- 查询 ----

    def sender_window(self, desktop_name: str) -> dict | None:
        """只返回管理器当前确认的唯一目标，不在发送路径上重新认领实例。"""
        with self._lock:
            if (
                self._input_guard.closing.is_set()
                or not self._desk
                or self._desk.name != desktop_name
            ):
                return None
            return self._inspect(dismiss_update=True)[1]

    def _reset_target(self, target: str) -> None:
        self._target = target
        self._last_capture = None
        self._click_until = 0.0
        self._frame_id = ""
        self._version = ""
        self._privilege_warned = False

    def _inspect(
        self, *, adopt: bool = False, dismiss_update: bool = False
    ) -> tuple[str, dict | None, str, int]:
        """持管理锁读取同一份快照。目标消失后再出现也须重新取帧。"""
        desk = self._desk
        if desk and desk.is_open:
            snapshot = desk.inspect(adopt=adopt, dismiss_update=dismiss_update)
        else:
            snapshot = (self._probe, None, "unknown" if self._probe == "unknown" else "absent", 0)
        if snapshot[0] == "running":
            self._error = ""
        win = snapshot[1]
        target = self._window_id(desk, win) if win else ""
        if target != self._target:
            # 隐藏后可能恢复同一个 HWND 和矩形，不能让上次显示期间的标识重新生效。
            if desk and self._target:
                desk.preview_id = os.urandom(16)
                target = self._window_id(desk, win) if win else ""
            self._reset_target(target)
        return snapshot

    @staticmethod
    def _window_id(desk: IsolatedDesktop, win: dict) -> str:
        identity = (win["pid"], win["start_time"], win["hwnd"], win["title"], win["rect"])
        return hashlib.blake2s(
            repr(identity).encode(), key=desk.preview_id, digest_size=16
        ).hexdigest()

    def status(self, *, reprobe: bool = False) -> dict:
        info: dict = {
            "enabled": self.enabled(),
            "running": False,
            "logged_in": False,
            "window_id": "",
            "wxid": "",
            "width": 0,
            "height": 0,
            "desktop": self.desktop_name(),
            "exe": "",
            "exe_found": False,
            "restart_required": self._settings != _desktop_settings(),
            "default_target_id": "",
            "default_target_count": 0,
            "login_evidence": "unknown",
            "windows_build": sys.getwindowsversion().build,
            "wechat_version": "",
        }
        try:
            found = cached_weixin_exe(self._settings[2], reprobe=reprobe)
            info["exe_found"] = bool(found)
            info["exe"] = found
        except OSError:
            log.debug("无法核实微信安装路径", exc_info=True)
        with self._lock:
            process, win, selection, count = self._inspect()
            if not info["enabled"]:
                try:
                    process = "running" if default_desktop_has_wechat() else "exited"
                    self._error = ""
                except DesktopError as exc:
                    process = "unknown"
                    self._error = str(exc)
                win, selection, count = None, "unknown" if process == "unknown" else "absent", 0
            elif process != "running":
                try:
                    targets = _default_targets()
                    info.update(
                        default_target_id=self._default_id(targets),
                        default_target_count=len(targets),
                    )
                except (DesktopError, OSError):
                    log.debug("暂时无法核实默认桌面微信实例", exc_info=True)
            info.update(
                error=self._error,
                instance_id=self._desk.instance_id
                if info["enabled"] and process == "running"
                else "",
                desktop_open=bool(self._desk and self._desk.is_open),
                process_state=process,
                running=process == "running",
                selection=selection,
                candidate_count=count,
                restore_pending=self._input_guard.pending(),
                capture_in_progress=self._preview_lock.locked() or _CAPTURE_LOCK.locked(),
                last_capture=self._last_capture if win else None,
            )
            if win:
                info["window_id"] = self._target
                if not self._version and win.get("exe_path"):
                    self._version = _executable_version(win["exe_path"])
                info["wechat_version"] = self._version
        if win:
            info["width"] = win["width"]
            info["height"] = win["height"]
            try:
                info["privilege"] = self.privilege_status(win["hwnd"])
            except Exception:
                info["privilege"] = None
            self._warn_privilege_once(win["hwnd"])
        else:
            info["privilege"] = None
        info["wxid"] = _current_wxid()
        # 「已登录」按窗口内容判定，不看有没有历史登录记录——微信停在登录页时
        # 磁盘上的旧登录记录依然在，按记录判断会把登录页报成已登录。
        if win:
            state = win32_windows.state_from_handle(win["hwnd"])
            if state in ("chat", "login"):
                info["login_evidence"] = "uia"
            # 部分微信主窗不暴露 UIA 树。尺寸推断只供向导核对，不代表发送控件可用。
            if state == "unknown" and win["width"] >= 800 and win["height"] >= 500:
                state = "chat"
                info["login_evidence"] = "size"
            info["state"] = state
            info["logged_in"] = state == "chat"
        else:
            info["state"] = "absent"
            info["logged_in"] = False
        return info

    # ---- 权限级别 ----

    def privilege_status(self, hwnd: int) -> dict:
        """微信与桥接的令牌级别，以及注入是否会被 UIPI 拦下。"""
        from .win32 import privilege as win32_privilege

        return win32_privilege.status(hwnd)

    def _warn_privilege_once(self, hwnd: int) -> None:
        if self._privilege_warned:
            return
        self._privilege_warned = True
        try:
            state = self.privilege_status(hwnd)
        except Exception:
            return
        if not state.get("blocked"):
            return
        if state.get("wechat_elevated") is not True or state.get("self_elevated") is not False:
            log.warning("无法核实微信与桥接的权限级别，已暂停发送和点击转发，请核对后重试。")
            return
        log.warning(
            "微信与桥接的权限级别不一致：微信以管理员权限运行，桥接是普通权限。"
            "发送消息与点击转发会被 Windows 拦下；请改用普通权限启动微信。"
        )

    # ---- 截图与点击 ----

    def screenshot_png(self) -> bytes | None:
        return self.preview()[0]

    def preview(self, reprobe: bool = False) -> tuple[bytes | None, str, str]:
        """原子返回画面、窗口与帧标识；失败返回 None、失败阶段与空串。"""
        if not self._preview_lock.acquire(blocking=False):
            return None, "busy", ""
        try:
            return self._capture(reprobe)
        finally:
            self._preview_lock.release()

    def _capture(self, reprobe: bool) -> tuple[bytes | None, str, str]:
        # 与面板一致，从请求开始计算五秒，不能把取帧耗时额外算作可操作时间。
        deadline = time.monotonic() + 5
        with self._lock:
            if self._input_guard.closing.is_set():
                return None, "changed", ""
            if self._input_guard.pending():
                return None, "restore", ""
            _, win, selection, _ = self._inspect(dismiss_update=True)
            if not win:
                return None, selection, ""
            desk = self._desk
            target = self._target
            self._frame_id = ""
            self._click_until = 0.0
        width, height = win["width"], win["height"]
        method = "printwindow"
        stage, lines = "ok", height
        try:
            try:
                png = desk.capture_png(win["hwnd"], width, height)
            except CaptureError as exc:
                if exc.stage != "draw" or not reprobe:
                    raise
                with self._lock:
                    self._inspect()
                    if self._target != target or self._input_guard.closing.is_set():
                        return None, "changed", ""
                method = "screen"
                raw = desk.capture_screen(win["hwnd"], win["left"], win["top"], width, height)
                png = _png_bytes(raw, width, height)
        except CaptureError as exc:
            stage, lines, png = exc.stage, exc.lines, None
        with self._lock:
            self._inspect()
            if self._target != target or self._input_guard.closing.is_set():
                return None, "changed", ""
            if png:
                self._frame_id = os.urandom(16).hex()
                self._click_until = deadline
            self._last_capture = dict(
                ts=time.time(),
                method=method,
                result="ok" if png else "failed",
                stage=stage,
                lines=lines,
                height=height,
            )
            return png, target if png else stage, self._frame_id

    def click(self, client_x: int, client_y: int, *, window_id: str, frame_id: str) -> bool:
        """把面板上的点击转发到隔离桌面上的微信窗口。"""
        with self._lock:
            _, win, _, _ = self._inspect()
            if not win or not (0 <= client_x < win["width"] and 0 <= client_y < win["height"]):
                return False
            if (
                self._input_guard.closing.is_set()
                or window_id != self._target
                or not frame_id
                or frame_id != self._frame_id
            ):
                return False
            if time.monotonic() >= self._click_until:
                return False
            try:
                if self.privilege_status(win["hwnd"]).get("blocked") is not False:
                    return False
            except OSError:
                return False
            self._frame_id = ""
            self._click_until = 0.0
            return self._desk.click(win["hwnd"], client_x, client_y)


def _current_wxid() -> str:
    """当前登录账号的 wxid，取不到返回空串。"""
    try:
        from . import config
        from .wechat_account import current_account

        acc = current_account(config.WECHAT_FILES_ROOT or None)
        return getattr(acc, "wxid", "") or ""
    except Exception:
        return ""


_manager: DesktopManager | None = None
_manager_lock = threading.Lock()


def manager() -> DesktopManager:
    """取进程级管理器（首次调用时创建）。"""
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = DesktopManager()
        return _manager
