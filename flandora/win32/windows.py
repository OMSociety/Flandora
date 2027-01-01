"""微信窗口识别：枚举、任务栏闪烁、登录/聊天状态判定。

三处都要用这些能力：发送器（``uia_sender``）绑定窗口前要枚举与判状态，隔离
桌面（``wx_desktop``）判断「默认桌面上有没有微信」也要枚举，面板的
``/api/windows`` 组直接列窗口。``uia_sender`` 与 ``wx_desktop`` 互相 import
会成环（发送器要在隔离桌面上找窗口，桌面管理器又要知道窗口是谁），因此这些
纯函数落在这里，两边单向依赖本模块。

- Win32 枚举后只对隔离桌面上的可操作候选查询 UIA 根类名，不遍历聊天内容；
- 状态判定要遍历 UIA 控件树，``uiautomation`` 在函数内按需导入，缺包时返回
  ``unknown``，不阻止其余能力可用。
"""

import ctypes
import logging
import os
import re
from ctypes import wintypes

# 微信登录界面的窗口类名。未登录时微信只存在这个窗口，而它的标题同样是
# 「微信」，仅按标题查找会误绑到登录界面：后续 Ctrl+F / 粘贴 / 回车都会
# 打进登录界面，并在发送后假报成功（消息其实从未发出）。
LOGIN_WINDOW_CLASS = "mmui::LoginWindow"
MAIN_UIA_CLASS = "mmui::MainWindow"
UPDATE_WINDOW_CLASS = "mmui::UpdateWindow"

# 登录态判定按内容而非类名：掉线时登录布局承载在 mmui::MainWindow 里
# （类名与已登录主窗口相同），只比类名会把登录界面当成主界面。
LOGIN_LAYOUT_IDS = ("login_layout", "login_step_layout")
CHAT_UI_MARKERS = ("通讯录", "聊天", "搜索")

# 内容扫描的边界：够覆盖登录布局与聊天界面，且不会在异常窗口上失控。
SCAN_MAX_DEPTH = 8
SCAN_MAX_NODES = 500

# 桌面对象的完整访问权（OpenDesktopW / CreateDesktopW 的第五个参数）
DESKTOP_ALL_ACCESS = 0x000F01FF
WECHAT_PROCESSES = ("weixin.exe", "wechat.exe")
MAIN_WINDOW_TITLES = ("微信", "Weixin", "WeChat")
MAIN_WINDOW_CLASS = re.compile(r"Qt[0-9]+QWindowIcon")
_KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
_KERNEL32.OpenProcess.restype = wintypes.HANDLE
_USER32 = ctypes.WinDLL("user32", use_last_error=True)
_USER32.OpenDesktopW.restype = wintypes.HANDLE


def join_thread_to_desktop(desktop_name: str) -> bool:
    """把调用线程放到指定桌面上；成功或本来就在那张桌面时返回 True。

    修饰键状态只共享给同一张桌面上的线程：``AttachThreadInput`` 要求两个线程在
    同一张桌面，本进程的执行线程在默认桌面上、隔离桌面模式下的微信在另一张桌面上，
    附着注定失败——Ctrl 传不过去，粘贴会变成字面的 ``v``。所以与微信打交道之前
    先让线程归位。线程一旦创建过窗口或钩子就换不了桌面，用它的地方都是干净的线程。
    """
    if not desktop_name:
        return True
    user32 = ctypes.windll.user32
    user32.OpenDesktopW.restype = wintypes.HANDLE
    user32.SetThreadDesktop.restype = wintypes.BOOL
    hdesk = user32.OpenDesktopW(desktop_name, 0, False, DESKTOP_ALL_ACCESS)
    if not hdesk:
        return False
    try:
        return bool(user32.SetThreadDesktop(hdesk))
    finally:
        # 线程已经引用着这张桌面，句柄可以还回去
        user32.CloseDesktop(hdesk)


def _process_details(pid: int) -> tuple[str, float] | None:
    """同一进程句柄取路径与创建时间，避免 PID 复用时拼接出两个实例的身份。"""
    if not 0 < pid <= 0xFFFFFFFF:
        raise OSError("无效的窗口进程 ID")
    kernel = _KERNEL32
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        error = ctypes.get_last_error()
        if error == 87:  # ERROR_INVALID_PARAMETER：PID 已不存在
            return None
        raise ctypes.WinError(error)
    handle = wintypes.HANDLE(handle)
    try:
        created, exited, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        start = ((created.dwHighDateTime << 32) | created.dwLowDateTime) / 1e7 - 11644473600
        buf = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buf))
        ok = kernel.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
        error = ctypes.get_last_error()
        code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        if code.value != 259:  # STILL_ACTIVE
            return None
        if not ok:
            raise ctypes.WinError(error)
        if not os.path.basename(buf.value) or start <= 0:
            raise OSError("无法核实进程身份")
        return buf.value, start
    finally:
        kernel.CloseHandle(handle)


def process_identity(pid: int) -> tuple[str, float] | None:
    """返回小写进程名和创建时间；已退出返回 None，无法核实抛 OSError。"""
    details = _process_details(pid)
    if details is None:
        return None
    path, start = details
    return os.path.basename(path).lower(), start


def uia_root_class(hwnd: int, pid: int) -> str:
    """只采信与当前 Win32 窗口及进程一致的根控件。"""
    try:
        import uiautomation as auto

        # 面板的工作线程不一定初始化过 COM；只在本次查询期间持有引用。
        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            if not root or root.NativeWindowHandle != hwnd or root.ProcessId != pid:
                return ""
            return root.ClassName or ""
    except Exception as exc:  # 登录切换时 UIA 提供方可能已失效。
        logging.getLogger(__name__).debug("无法核实隔离窗口根类名：%s", type(exc).__name__)
        return ""


def isolated_windows(desktop_name: str) -> list[dict]:
    """取指定桌面的微信顶层窗，包括隐藏和无标题窗口；不返回不完整的快照。"""
    if not desktop_name or "\0" in desktop_name:
        raise OSError("未指定有效的隔离桌面")
    user = _USER32
    handle = user.OpenDesktopW(desktop_name, 0, False, 0x0001)  # DESKTOP_READOBJECTS
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    desktop = wintypes.HANDLE(handle)
    handles = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def collect(hwnd, _lparam):
        handles.append(hwnd)
        return True

    try:
        # ctypes 回调内的异常不会传给调用方；在回调外读取属性并核验归属。
        # 空桌面可能返回 FALSE 且不设置错误码，不能沿用其他 API 的错误码。
        ctypes.set_last_error(0)
        if not user.EnumDesktopWindows(desktop, collect, 0):
            error = ctypes.get_last_error()
            if error or handles:
                raise ctypes.WinError(error)
            return []
        results = []
        owners = {}
        for hwnd in handles:
            window = wintypes.HWND(hwnd)
            cls = ctypes.create_unicode_buffer(256)
            if not user.GetClassNameW(window, cls, len(cls)):
                raise ctypes.WinError(ctypes.get_last_error())
            # 默认桌面还有大量无关的系统窗口，无法查询它们的进程不影响微信候选。
            if (
                desktop_name == "Default"
                and not MAIN_WINDOW_CLASS.fullmatch(cls.value)
                and cls.value
                not in (
                    LOGIN_WINDOW_CLASS,
                    MAIN_UIA_CLASS,
                    "WeChatMainWndForPC",
                    "WeChatLoginWndForPC",
                )
            ):
                continue
            pid = wintypes.DWORD()
            thread = user.GetWindowThreadProcessId(window, ctypes.byref(pid))
            if not thread or not pid.value:
                raise OSError("无法核实隔离桌面窗口归属")
            if pid.value not in owners:
                owners[pid.value] = _process_details(pid.value)
            details = owners[pid.value]
            if details is None:
                raise OSError("枚举隔离桌面时窗口进程已退出")
            path, start = details
            process = os.path.basename(path).lower()
            if process not in WECHAT_PROCESSES:
                continue
            ctypes.set_last_error(0)
            length = user.GetWindowTextLengthW(window)
            if not length and ctypes.get_last_error():
                raise ctypes.WinError(ctypes.get_last_error())
            title = ctypes.create_unicode_buffer(length + 2)
            ctypes.set_last_error(0)
            copied = user.GetWindowTextW(window, title, len(title))
            if not copied and ctypes.get_last_error():
                raise ctypes.WinError(ctypes.get_last_error())
            if copied > length:
                raise OSError("枚举隔离桌面时窗口标题已变化")
            rect = wintypes.RECT()
            if not user.GetWindowRect(window, ctypes.byref(rect)):
                raise ctypes.WinError(ctypes.get_last_error())
            info = {
                "hwnd": hwnd,
                "pid": pid.value,
                "process": process,
                "start_time": start,
                "exe_path": path,
                "class_name": cls.value,
                "title": title.value,
                "rect": [rect.left, rect.top, rect.right, rect.bottom],
                "visible": bool(user.IsWindowVisible(window)),
                "iconic": bool(user.IsIconic(window)),
            }
            if (
                desktop_name.casefold() != "default"
                and info["visible"]
                and not info["iconic"]
                and is_main_window(info)
            ):
                info["uia_class"] = uia_root_class(hwnd, pid.value)
            results.append(info)
            owner = wintypes.DWORD()
            if (
                user.GetWindowThreadProcessId(window, ctypes.byref(owner)) != thread
                or owner.value != pid.value
            ):
                raise OSError("枚举隔离桌面时窗口归属已变化")
        for pid, details in owners.items():
            if _process_details(pid) != details:
                raise OSError("枚举隔离桌面时进程身份已变化")
        return results
    finally:
        user.CloseDesktop(desktop)


def is_main_window(window: dict) -> bool:
    return bool(
        window["title"].strip() in MAIN_WINDOW_TITLES
        and MAIN_WINDOW_CLASS.fullmatch(window["class_name"])
    )


def select_isolated(windows: list[dict]) -> tuple[dict | None, str, int]:
    """返回唯一可操作的主窗、选择状态与主窗总数（包括隐藏和最小化）。"""
    if not windows:
        return None, "absent", 0
    # 图片查看器与主窗口同进程同类名，不能用面积或枚举顺序消歧。
    candidates = []
    has_update = False
    for window in windows:
        if window["process"].lower() not in WECHAT_PROCESSES:
            continue
        if not window["hwnd"] or window["pid"] <= 0 or window["start_time"] <= 0:
            return None, "unknown", 0
        if not is_main_window(window):
            continue
        # 微信更新窗与主窗共享 Win32 标题和 Qt 类名，单独出现时也不能操作。
        if window.get("uia_class") == UPDATE_WINDOW_CLASS:
            has_update = True
            continue
        candidates.append(window)
    count = len(candidates)
    if not count:
        return None, "unrecognized", 0
    visible = [w for w in candidates if w["visible"]]
    if not visible:
        return None, "hidden", count
    available = [w for w in visible if not w["iconic"]]
    if not available:
        return None, "minimized", count
    if len(available) != 1:
        return None, "ambiguous", count
    selected = available[0]
    if has_update and selected.get("uia_class") not in (MAIN_UIA_CLASS, LOGIN_WINDOW_CLASS):
        return None, "unknown", count
    left, top, right, bottom = selected["rect"]
    if right <= left or bottom <= top:
        return None, "unknown", count
    return selected, "selected", count


def default_wechat_windows() -> list[dict]:
    """按桌面核实存活线索；隐藏、无标题窗口也可能占用单实例。"""
    return [w for w in isolated_windows("Default") if w["process"] in WECHAT_PROCESSES]


def enum_wechat_windows() -> list[dict]:
    """默认桌面的可选主窗；不向面板暴露本地安装路径。"""
    return [
        {k: v for k, v in w.items() if k not in ("exe_path", "visible")}
        for w in default_wechat_windows()
        if w["visible"] and w["title"].strip() in MAIN_WINDOW_TITLES
    ]


def flash_window(hwnd: int, count: int = 5) -> bool:
    """让指定窗口的任务栏按钮闪烁（不抢焦点），用于视觉辨认。"""
    try:
        user32 = ctypes.windll.user32

        class FLASHWINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("hwnd", wintypes.HWND),
                ("dwFlags", wintypes.DWORD),
                ("uCount", wintypes.UINT),
                ("dwTimeout", wintypes.DWORD),
            ]

        info = FLASHWINFO(
            ctypes.sizeof(FLASHWINFO), hwnd, 0x0003 | 0x000C, count, 0
        )  # FLASHW_ALL | FLASHW_TIMERNOFG
        return bool(user32.FlashWindowEx(ctypes.byref(info)))
    except Exception:
        return False


def state_from_handle(hwnd: int) -> str:
    """按窗口句柄判断微信状态，返回 'login' / 'chat' / 'unknown'。

    供面板与桌面管理器复用：`ControlFromHandle` 能取到**别的桌面**上的
    控件，所以隔离桌面上的窗口也能这样判状态。
    """
    try:
        import uiautomation as auto
    except ImportError:
        return "unknown"
    try:
        ctrl = auto.ControlFromHandle(hwnd)
        if not ctrl or not ctrl.Exists(0.3):
            return "unknown"
    except Exception:
        return "unknown"
    return state_of(ctrl)


def state_of(w) -> str:
    """按窗口内容判断状态，返回 'login' / 'chat' / 'unknown'。

    微信掉线后登录布局承载在 mmui::MainWindow 里（与已登录主窗口同一个
    类名），只比类名会把登录界面当主界面，所以有界遍历子孙节点看内容。
    """
    try:
        if w.ClassName == LOGIN_WINDOW_CLASS:
            return "login"
    except Exception:
        pass

    budget = [SCAN_MAX_NODES]
    found = {"login": False, "chat": False}

    def rec(ctrl, depth):
        if found["login"] or depth > SCAN_MAX_DEPTH or budget[0] <= 0:
            return
        try:
            children = list(ctrl.GetChildren())
        except Exception:
            return
        for child in children:
            if found["login"] or budget[0] <= 0:
                return
            budget[0] -= 1
            try:
                aid = child.AutomationId or ""
            except Exception:
                aid = ""
            # Name 包含消息、会话摘要与草稿。登录只认布局标识或登录窗口类，
            # 不把相同的登录提示词当成脱离布局的证据。
            try:
                child_class = child.ClassName
            except Exception:
                child_class = ""
            if aid in LOGIN_LAYOUT_IDS or child_class == LOGIN_WINDOW_CLASS:
                found["login"] = True
                return
            try:
                kind = getattr(child, "ControlTypeName", "")
                if kind in ("ListItemControl", "DocumentControl", "TextControl"):
                    continue
                if child.Name in CHAT_UI_MARKERS:
                    found["chat"] = True
            except Exception:
                pass
            rec(child, depth + 1)

    try:
        rec(w, 0)
    except Exception:
        pass

    if found["login"]:
        return "login"
    if found["chat"]:
        return "chat"
    return "unknown"
