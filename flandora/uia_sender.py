"""
uia_sender.py — 微信消息发送器
=================================================================

方案：把输入以窗口消息定向投递给微信线程，不移动真实光标。

- AttachThreadInput 共享输入队列 + SetActiveWindow，使微信线程能处理投递
  进来的鼠标/键盘消息
- 投递输入会使微信窗口升到前台：微信收到投递进来的鼠标或键盘消息就升前台，
  本模块无法避免（实测 SetFocus/SetValue/WM_CHAR/鼠标消息皆然）。因此发送通道
  由 allow_foreground_steal 开关控制，默认关闭；关闭时发送直接失败并记日志
- 开启后每条消息发完立刻把前台还给发送前的前台窗口（实测 3-11 毫秒），
  用户看到的是一次短暂切换，而不是前台被微信占住
- 联系人切换优先点会话列表项，列表里没有时才退回顶部搜索框
- 空输入框用 ValuePattern 整段写入；已有提及对象时只能追加，不能覆盖富文本
- 追加或控件不支持整段写入时，短单行文本用 WM_CHAR，其余用剪贴板粘贴
- 复核会话和草稿后只点一次发送按钮；结合空输入框与本次消息的界面变化确认结果
- 不移动窗口、不改动窗口尺寸与位置、不改动置顶状态

依赖:
  pip install uiautomation
  发送文件需要 PowerShell (Windows 自带)
"""

import ctypes
import logging
import os
import random
import re
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from dataclasses import dataclass

from . import config
from .domain.send import SendOutcome, SendStatus
from .win32 import windows as win32_windows
from .win32.image_clipboard import image_clipboard

log = logging.getLogger("flandora")

# Windows 消息 / 虚拟键码
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
MK_LBUTTON = 0x0001
WM_LBUTTONUP = 0x0202
VK_CONTROL = 0x11
VK_LCONTROL = 0xA2
VK_RETURN = 0x0D
VK_BACK = 0x08
VK_ESCAPE = 0x1B
VK_DOWN = 0x28
VK_V = 0x56

# ShowWindow 命令：还原并激活窗口
SW_RESTORE = 9

# 微信重启后从登录界面自己走进主界面的等待上限。实测十几秒，超过它才算真的没登录
ISOLATED_ENTER_SECONDS = 20.0

# WM_KEYUP 的 lParam：低位为重复次数 1，其余位标明键已抬起
KEYUP_LPARAM = 0xC0000001


def utf16_units(ch: str) -> tuple[int, ...]:
    """把一个字符拆成 WM_CHAR 的 wParam 序列（UTF-16 码元）。

    WM_CHAR 的 wParam 是一个 16 位码元，U+FFFF 以上的字符（emoji、生僻字）
    得按 UTF-16 拆成高低代理项分两条消息投递。微信输入框连代理项也收不下
    （实测），所以这类字符改走剪贴板粘贴：见 ``UiaSender._enter_text``。
    """
    code = ord(ch)
    if code <= 0xFFFF:
        return (code,)
    code -= 0x10000
    return (0xD800 + (code >> 10), 0xDC00 + (code & 0x3FF))


def has_non_bmp(text: str) -> bool:
    """文本里是否含 U+FFFF 以上的字符（emoji 这类字符 WM_CHAR 送不进去）。"""
    return any(ord(ch) > 0xFFFF for ch in text)


def needs_paste(text: str) -> bool:
    """追加时微信会丢失代理项和换行；长文逐字等待会阻塞其他会话。"""
    return len(text) >= 64 or has_non_bmp(text) or "\n" in text or "\r" in text


def _looks_like_pil_repr(text: str) -> bool:
    """正文里是否夹着 PIL 对象的 repr（`<PIL.Image …>`）。

    只认 repr 残留，不认「PIL.」这个子串：后者会把讨论 Pillow 的正常正文一起
    拦下，那种消息没有任何理由发不出去。
    """
    return "<PIL." in text


_OBJECT_MARK = "\ufffc"  # 输入框里内嵌对象的占位符
_EMOJI_CODE = re.compile(r"\[[^\[\]\s]{1,8}\]")


def _has_new_mention(current: str, name: str, prefix: str) -> bool:
    """微信将提及读作内嵌对象或昵称加分隔符；旧对象不能算本次选中。"""
    if not current.startswith(prefix):
        return False
    added = current[len(prefix) :].removeprefix("@")
    return added.rstrip(" \u2005\u200b") == _OBJECT_MARK or added.rstrip(" ") in (
        name + "\u2005",
        name + "\u200b",
    )


def staged_text_matches(want: str, got: str) -> bool:
    """输入框读回的值是否等于要发的文本。

    微信会把能认出的 `[旺柴]` 这类表情码就地换成内嵌对象，输入框的值里表现为
    U+FFFC；认不出的仍是原样文字。所以每个表情码位置，两种读法都算对得上。
    """
    if got == want:
        return True
    if _OBJECT_MARK not in got:
        return False
    pattern = ""
    last = 0
    for m in _EMOJI_CODE.finditer(want):
        pattern += re.escape(want[last : m.start()])
        pattern += f"(?:{re.escape(m.group(0))}|{_OBJECT_MARK})"
        last = m.end()
    pattern += re.escape(want[last:])
    return re.fullmatch(pattern, got, re.DOTALL) is not None


def mismatch_window(want: str, got: str) -> str:
    """回读可能来自他人改写的草稿，日志只记差异位置和长度。"""
    at = next(
        (i for i, (a, b) in enumerate(zip(want, got)) if a != b),
        min(len(want), len(got)),
    )
    return f"第 {at} 个字起不同；长度 {len(want)}/{len(got)}"


_com_ready = threading.local()


def ensure_com() -> None:
    """让当前线程接上 COM：uiautomation 的所有控件调用都走 COM。

    发消息的线程来自线程池，从没初始化过 COM，`ControlFromHandle` 会直接报
    「尚未调用 CoInitialize」。每个线程初始化一次；线程已是 MTA（`RPC_E_CHANGED_MODE`）
    时 COM 本来就可用，不用再试。必须在附着到微信所在桌面之后调用：COM 公寓会建
    隐藏窗口，先初始化会让 `SetThreadDesktop` 以 `ERROR_BUSY` 失败。
    """
    if getattr(_com_ready, "done", False):
        return
    try:
        hr = ctypes.windll.ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        if hr < 0:
            log.debug("CoInitializeEx 返回 0x%08X，沿用线程已有的套间", hr & 0xFFFFFFFF)
    except Exception as e:  # noqa: BLE001 - 初始化不了也让后面的 UIA 调用自己报错
        log.debug(f"初始化 COM 失败：{e}")
    _com_ready.done = True


# ================================================================
# 进程窗口枚举（多开识别用，纯 ctypes，不依赖 uiautomation）
# ================================================================


def _with_cancel_note(message: str) -> str:
    """给失败原因接一句「本次发送已取消」，按前句末尾的标点接续。

    原因本身可能是一整句（以句号收尾），也可能是不带标点的短语；
    直接拼「，本次发送已取消」会拼出「。」后的逗号。
    """
    note = "本次发送已取消"
    if not message:
        return note
    if message[-1] in "。！？…":
        return f"{message}{note}"
    return f"{message}，{note}"


def enum_process_windows(pid: int, desktop_name: str = "") -> list[int]:
    """枚举某个进程的所有顶层窗口句柄（含没有标题的 Qt 弹层）。

    `enum_wechat_windows` 只认标题里带「微信 / WeChat」的主窗口，而成员选择
    弹层、搜索弹层这类 Qt popover 没有标题，只能按 PID 找。按「输入 @ 前后
    比对窗口集合、多出来的那个就是弹层」的方式定位弹层，靠的就是这里。
    """
    if not pid:
        return []
    if desktop_name:
        return [w["hwnd"] for w in win32_windows.isolated_windows(desktop_name) if w["pid"] == pid]
    user32 = ctypes.windll.user32
    out: list[int] = []
    Proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        try:
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if int(owner.value) == int(pid):
                out.append(int(hwnd))
        except Exception:
            pass
        return True

    user32.EnumWindows(Proto(_cb), 0)
    return out


def _text_summary_matches(summary: str, text: str, names: tuple[str, ...]) -> bool:
    # 只从行首匹配，不能把「其他成员：正文」当作自己刚发出的消息。
    content = "".join(summary.split())
    prefix = "".join("@" + "".join(name.split()) for name in names)
    body = "".join(text.split())
    first_line = "".join(text.strip().replace("\r", "\n").partition("\n")[0].split())
    for mention in (prefix, _OBJECT_MARK * len(names)) if names else ("",):
        expected = mention + body
        if not expected:
            continue
        if staged_text_matches(expected, content):
            return True
        # 多行可能只显示首行；长文可能在会话列表中截断。
        visible = content.removesuffix("…").removesuffix("...")
        if content == mention + first_line or (len(visible) >= 16 and expected.startswith(visible)):
            return True
    return False


def _is_image_summary(summary: str) -> bool:
    return summary.strip() in ("[图片]", "[Photo]", "[Image]", "图片", "Photo", "Image")


def _summary_status(summary: str | None, matches: Callable[[str], bool]) -> str:
    """只用于诊断；带前缀的消息可能来自其他成员，不能作为发送凭证。"""
    if summary is None:
        return "不可读"
    if not summary.strip():
        return "空"
    if matches(summary):
        return "匹配"
    parts = re.split(r"[:：]", summary, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and matches(parts[1].strip()):
        return "带前缀匹配"
    return "不匹配"


def _is_file_summary(summary: str, name: str) -> bool:
    content = summary.strip()
    return content == name or bool(
        re.fullmatch(r"\[(?:文件|File)\](?:\s*" + re.escape(name) + r")?", content)
    )


class _SessionConflict(Exception):
    """候选不唯一或已变化，不能退回搜索，也不能再操作输入框。"""


@dataclass
class _Attempt:
    """单次窗口操作的临时状态，仅在发送锁内共享，不供调用方回读。"""

    stage: str = "发送准备"
    error: str = ""
    session_id: tuple[int, ...] | None = None
    draft_conflict: bool = False
    click_attempted: bool = False
    receipt: str = ""

    def failed(self) -> SendOutcome:
        result = "结果不确定，请核对会话，勿重复发送" if self.click_attempted else "未发送"
        issue = f"{self.stage}：{result}"
        reason = f"{issue}；{self.error}" if self.error else issue
        message = (
            reason.removesuffix("；无法确认本次发送结果") + self.receipt if self.receipt else reason
        )
        log.error("[UIA失败] %s", message, extra={"send_issue": issue})
        return SendOutcome(SendStatus.FAILED, text=reason, draft_conflict=self.draft_conflict)


class UiaSender:
    """微信消息发送器：把输入以窗口消息定向投递给微信线程。"""

    WECHAT_TITLES = win32_windows.MAIN_WINDOW_TITLES

    # 会话列表项 / 输入框 / 搜索框 / 搜索结果项 / 搜索弹层（微信 4.1.15.56 实测类名）。
    # 会话项的名字是多行文本：会话名 / 最后一条消息摘要 / 时间。
    SESSION_CELL_CLASS = "mmui::ChatSessionCell"
    INPUT_FIELD_CLASS = "mmui::ChatInputField"
    # 会话列表底部的「折叠的聊天」分组项（微信把不常用的会话收进这里）
    FOLD_CELL_CLASS = "mmui::ChatStickyFoldCell"
    # 输入框右下角的「发送」按钮：只认精确名字（输入栏里另有「发送表情」等按钮）
    SEND_BUTTON_NAMES = ("发送", "发送(S)", "Send")
    SEND_BUTTON_CLASS = "mmui::XOutlineButton"
    SEARCH_FIELD_CLASS = "mmui::XSearchField"
    SEARCH_RESULT_CLASS = "mmui::SearchContentCellView"
    # 搜索结果项实测类名是 mmui::XTableCell（搜狗网络结果与「功能」动作项也是
    # 同一个类名），保留旧类名以兼容其它版本。
    SEARCH_RESULT_CLASSES = ("mmui::XTableCell", "mmui::SearchContentCellView")
    SEARCH_POPOVER_CLASS = "mmui::SearchContentPopover"
    # 弹层里「功能」分区的标题：它下面会出现与联系人同名的**动作项**
    # （如「发送文件」），不是会话，必须排除。
    SEARCH_ACTION_HEADER = "功能"

    # 图片贴进富文本输入框后，ValuePattern 读到的是嵌入对象占位符 U+FFFC。
    IMAGE_MARK = "\ufffc"

    # 控件树遍历预算：会话多时微信 UI 树可达数百节点。
    WALK_MAX_DEPTH = 30
    WALK_MAX_NODES = 4000

    # 抑制子进程控制台窗口。不能用 PowerShell 的 -WindowStyle Hidden：
    # Windows PowerShell 5.1 把它与 -Command 内联脚本组合时会以 -1 退出，
    # 剪贴板写不进去（图片/文件因此发不出去）。
    CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    # 窗口识别的首选依据是进程名：微信 4.1.x 通过 UIA 暴露的窗口 Name 会在
    # 「微信」/「Weixin」之间变化（同一 hwnd 实测两种取值），标题匹配不可靠。
    WECHAT_EXE_NAMES = win32_windows.WECHAT_PROCESSES

    _user32 = None

    @classmethod
    def _user32_inst(cls):
        if cls._user32 is None:
            cls._user32 = ctypes.windll.user32
        return cls._user32

    def __init__(
        self,
        search_enabled: bool = True,
        allow_foreground_steal: bool = False,
        isolated_desktop: str = "",
        managed_target: Callable[[str], dict | None] | None = None,
    ):
        self._lock = threading.Lock()
        self._send_lock = threading.RLock()
        self._batch_active = False
        self._batch_identity: tuple[int, int, float] | None = None
        self._auto = None
        self._ready = False

        # 微信窗口
        self._window = None
        self._hwnd = 0
        self._isolated_identity: tuple[int, int, float] | None = None

        # 线程附着状态（共享输入队列用；必须成对出现）
        self._attached = False
        self._tid_me = 0
        self._tid_wx = 0

        # 最近联系人缓存（相同目标跳过切换，快速发送）
        self._last_contact = ""
        # 本次发送开始时的前台窗口（0 = 无需还原）
        self._fg_before = 0

        self.search_enabled = search_enabled
        # 是否允许发送时把微信窗口提到前台。关闭时发送通道整体不可用。
        self.allow_foreground_steal = bool(allow_foreground_steal)
        # 非空时表示微信跑在指定名字的独立 Desktop 上：窗口枚举改走
        # EnumDesktopWindows，前台提升只影响那个桌面，用户所在的桌面不受打扰。
        self.isolated_desktop = isolated_desktop or ""
        self._managed_target = managed_target
        # 每个线程记住自己有没有归位到微信那张桌面（见 _join_wechat_desktop）
        self._desktop_state = threading.local()

        self._init()

    # ================================================================
    # 初始化
    # ================================================================

    def _init(self):
        """初始化并定位微信主窗口句柄"""
        try:
            import uiautomation as auto

            self._auto = auto
        except ImportError:
            log.error("请先安装 uiautomation: pip install uiautomation")
            return

        log.info("正在搜索微信窗口...")
        try:
            found = self._find_window()
        except Exception as exc:  # noqa: BLE001 - 过渡期控件随时失效，不能让它把发送器建不起来
            log.warning(f"定位微信窗口时出错：{exc}")
            found = bool(self._window)
        if not found or not self._window:
            return
        # 窗口名与句柄都是 UIA 属性访问：微信从登录界面走进主界面时会把窗口换掉，
        # 旧控件连不上提供方，读属性会抛 E_NOCONNECTION。取不到只是少一条日志。
        try:
            log.info(f"微信窗口: '{self._window.Name}' ClassName={self._window.ClassName}")
        except Exception as exc:  # noqa: BLE001
            log.debug(f"读取微信窗口信息失败（控件可能已换掉）：{exc}")
        if not self._hwnd:
            try:
                self._hwnd = self._window.NativeWindowHandle
            except Exception:  # noqa: BLE001 - 控件可能已换掉
                pass
        self._ready = True

    @staticmethod
    def _exe_name(pid: int) -> str:
        """取 pid 对应的可执行文件名（小写，含扩展名）。失败返回空串。"""
        if not pid:
            return ""
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32
        try:
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        except Exception:
            return ""
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(1024)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value).lower()
            return ""
        except Exception:
            return ""
        finally:
            kernel32.CloseHandle(handle)

    def _is_wechat_process(self, w) -> bool:
        try:
            return self._exe_name(w.ProcessId) in self.WECHAT_EXE_NAMES
        except Exception:
            return False

    @staticmethod
    def state_from_handle(hwnd: int) -> str:
        """按窗口句柄判断微信状态，返回 'login' / 'chat' / 'unknown'。

        实现在 ``win32.windows``：同一套判定隔离桌面管理器也要用，放这里会让
        ``wx_desktop`` 反过来依赖发送器。
        """
        return win32_windows.state_from_handle(hwnd)

    @staticmethod
    def _window_state(w) -> str:
        """按窗口内容判断状态；实现见 ``win32.windows.state_of``。"""
        return win32_windows.state_of(w)

    @staticmethod
    def _find_button(window, name: str, max_depth: int = 12):
        """在控件树里按名字找按钮。

        微信的登录界面是自绘窗口，`进入微信` 埋在三层 Pane/Group 之下，直接按
        子控件找（`window.ButtonControl(Name=…)`）只搜一层，永远找不到。
        """
        pending = [(window, 0)]
        while pending:
            control, depth = pending.pop()
            if depth > max_depth:
                continue
            try:
                children = control.GetChildren()
            except Exception:  # noqa: BLE001 - 过渡期控件随时失效，换下一支
                continue
            for child in children:
                try:
                    if child.Name == name and child.ControlTypeName == "ButtonControl":
                        return child
                except Exception:  # noqa: BLE001
                    continue
                pending.append((child, depth + 1))
        return None

    @staticmethod
    def _client_point(button_rect, window_rect) -> tuple[int, int]:
        """按钮中心换算成窗口客户区坐标（UIA 的矩形是屏幕坐标）。"""
        x = (button_rect.left + button_rect.right) // 2 - window_rect.left
        y = (button_rect.top + button_rect.bottom) // 2 - window_rect.top
        return x, y

    @staticmethod
    def _post_left_click(hwnd: int, x: int, y: int) -> bool:
        """向窗口投递一次左键点击。

        隔离桌面上 `InvokePattern.Invoke()` 会报告成功但界面不动——Qt 在窗口未
        激活时不处理 UIA 触发的动作；投鼠标消息这条路径有效。
        """
        user32 = ctypes.windll.user32
        lparam = (y << 16) | (x & 0xFFFF)
        try:
            user32.PostMessageW(hwnd, WM_MOUSEMOVE, 0, lparam)
            time.sleep(0.05)
            user32.PostMessageW(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lparam)
            time.sleep(0.05)
            user32.PostMessageW(hwnd, WM_LBUTTONUP, 0, lparam)
        except Exception as exc:  # noqa: BLE001
            log.debug(f"投递点击失败：{exc}")
            return False
        return True

    def _isolated_target(self) -> dict | None:
        try:
            if self._managed_target is not None:
                return self._managed_target(self.isolated_desktop)
            windows = win32_windows.isolated_windows(self.isolated_desktop)
        except OSError as exc:
            log.warning("无法核实隔离桌面窗口：%s", exc)
            return None
        target, selection, _ = win32_windows.select_isolated(windows)
        if target is None:
            log.debug("无可用的隔离桌面主窗口：%s", selection)
        return target

    @staticmethod
    def _identity(info: dict) -> tuple[int, int, float]:
        return info["hwnd"], info["pid"], info["start_time"]

    def _bound_isolated_target(self) -> dict | None:
        info = self._isolated_target()
        pinned = getattr(self, "_batch_identity", None)
        if getattr(self, "_batch_active", False) and pinned is not None:
            if not info or self._identity(info) != pinned:
                return None
        if info and info["hwnd"] == self._hwnd and self._identity(info) == self._isolated_identity:
            return info
        return None

    def _verify_send_target(self) -> bool:
        if not self.isolated_desktop or self._bound_isolated_target():
            return True
        self._attempt.draft_conflict = True
        self._invalidate_window()
        self._attempt.error = "隔离桌面微信窗口已变化或无法核实，已取消发送"
        return False

    def _click_enter_wechat(self, info: dict) -> bool:
        """登录界面上有「进入微信」时点它：那是自动登录的确认按钮，不是扫码。

        换一张桌面读控件树要求线程先归位，而归位只能在没建过窗口的线程里做，所以
        这一段另起线程（每线程只归位一次，命中的线程结束即回收）。
        """
        if not self.isolated_desktop:
            return False
        hwnd = info["hwnd"]
        hit: list[str] = []

        def act() -> None:
            try:
                ensure_com()
                if not win32_windows.join_thread_to_desktop(self.isolated_desktop):
                    log.debug(f"线程没能归位到 {self.isolated_desktop}，放弃点登录按钮")
                    return
                control = self._auto.ControlFromHandle(hwnd)
                if not control or not control.Exists(0.3):
                    return
                if (
                    control.NativeWindowHandle != hwnd
                    or control.ProcessId != info["pid"]
                    or self._window_state(control) != "login"
                ):
                    return
                window_rect = control.BoundingRectangle
                for name in ("进入微信", "进入"):
                    button = self._find_button(control, name)
                    if button is None:
                        continue
                    x, y = self._client_point(button.BoundingRectangle, window_rect)
                    current = self._isolated_target()
                    if not current or self._identity(current) != self._identity(info):
                        return
                    if self._post_left_click(hwnd, x, y):
                        hit.append(name)
                        return
            except Exception as exc:  # noqa: BLE001 - 点不动就退回等用户
                log.debug(f"点登录按钮失败：{exc}")

        worker = threading.Thread(target=act, name="enter-wechat", daemon=True)
        worker.start()
        worker.join(6.0)
        if hit:
            log.info(f"登录界面上有「{hit[0]}」，已点它")
            return True
        return False

    def refresh_isolated_window(self) -> bool:
        """状态刷新不等待发送，也不在同批动作之间换窗。"""
        if not self.isolated_desktop or self._managed_target is None or self._auto is None:
            return False
        if not self._lock.acquire(blocking=False):
            return False
        try:
            if self._batch_active or not self._find_window_isolated(refresh=True):
                return False
            self._last_contact = ""
            self._ready = True
            return True
        finally:
            self._lock.release()

    def _find_window_isolated(self, requested: int = 0, *, refresh: bool = False) -> bool:
        """登录时可能换窗，每轮都从隔离桌面的唯一主窗重新取得控件。"""
        deadline = None
        clicked = False
        while deadline is None or time.monotonic() < deadline:
            if deadline is not None:
                time.sleep(0.5)
            info = self._isolated_target()
            if refresh and (not info or self._identity(info) == self._isolated_identity):
                return False
            if not info or (requested and info["hwnd"] != requested):
                if deadline is not None and not requested:
                    continue
                log.warning("无法唯一确定可用的隔离桌面微信主窗口")
                return False
            hwnd = info["hwnd"]
            try:
                w = self._auto.ControlFromHandle(hwnd)
                if not w or not w.Exists(0.3):
                    if deadline is not None:
                        continue
                    return False
                if w.NativeWindowHandle != hwnd or w.ProcessId != info["pid"]:
                    return False
                state = self._window_state(w)
            except Exception as exc:  # noqa: BLE001 - 登录过渡期控件可能失效
                if deadline is not None:
                    continue
                log.warning("无法读取隔离桌面微信窗口：%s", exc)
                return False
            # 状态查询只认当前控件树中的聊天界面，不等待登录、不代点「进入微信」。
            if refresh and state != "chat":
                return False
            if state == "login":
                if requested:
                    return False
                if deadline is None:
                    deadline = time.monotonic() + ISOLATED_ENTER_SECONDS
                    log.info("微信正在从登录界面进入主界面，等它一下")
                elif not clicked:
                    clicked = self._click_enter_wechat(info)
                continue
            # 无障碍控件尚不可读时只绑定窗口，发送前仍须独立核验控件。
            current = self._isolated_target()
            if not current or self._identity(current) != self._identity(info):
                return False
            self._window = w
            self._hwnd = hwnd
            self._isolated_identity = self._identity(info)
            log.info("已绑定隔离桌面 %s 上的微信窗口 hwnd=%d", self.isolated_desktop, hwnd)
            return True
        log.error("隔离桌面上的微信尚未确认登录，请在面板「微信画面」里检查")
        return False

    def _find_window(self) -> bool:
        """定位微信**已登录主窗口**：优先绑定 config.wechat_hwnd 指定的窗口（多开场景），
        未配置或已失效时按自动查找处理。

        查找顺序：按进程名（Weixin.exe/WeChat.exe）挑顶层窗口；识别不到进程时退回
        标题匹配。登录界面一律不绑定——否则模拟按键会打进登录界面并假报发送成功。

        隔离桌面模式下改走 `_find_window_isolated()`：那上面的窗口在
        `GetRootControl()` 的树里根本不存在。
        """
        if self.isolated_desktop:
            return self._find_window_isolated()
        auto = self._auto
        root = auto.GetRootControl()
        children = list(root.GetChildren())

        def _usable(w) -> bool:
            try:
                return w.ClassName not in ("Chrome_WidgetWin_1", "CabinetWClass")
            except Exception:
                return False

        target = 0
        try:
            target = int(getattr(config, "WECHAT_HWND", 0) or 0) if config else 0
        except (TypeError, ValueError):
            target = 0

        if target:
            for w in children:
                try:
                    if w.NativeWindowHandle == target and w.Exists(0.1):
                        if self._window_state(w) == "login":
                            log.error(f"配置的微信窗口 hwnd={target} 是登录界面，微信尚未登录")
                            return False
                        self._window = w
                        log.info(f"使用配置的微信窗口 hwnd={target}")
                        return True
                except Exception:
                    continue
            log.warning(f"配置的微信窗口 hwnd={target} 已失效，回退自动查找")

        by_process = []
        titled = []
        for w in children:
            if not _usable(w):
                continue
            if self._is_wechat_process(w):
                by_process.append(w)
                continue
            try:
                if any(kw in w.Name for kw in self.WECHAT_TITLES):
                    titled.append(w)
            except Exception:
                continue

        candidates = by_process or titled
        login_window = None
        unknown_window = None
        for w in candidates:
            state = self._window_state(w)
            if state == "login":
                login_window = w
                continue
            if state == "unknown":
                unknown_window = w
                continue
            self._window = w
            return True

        if unknown_window is not None:
            # 控件树可受微信运行时无障碍状态控制，发送准备阶段统一验证其能力。
            self._window = unknown_window
            return True

        if login_window is not None:
            log.error("微信当前停在登录界面（未登录），请先登录微信；本次发送已取消")
        return False

    def current_window_info(self) -> dict | None:
        """当前绑定的微信窗口信息（供面板状态展示）。句柄已失效则返回 None。"""
        if not self._hwnd:
            return None
        if self.isolated_desktop:
            target = self._bound_isolated_target()
            return {key: target[key] for key in ("hwnd", "pid", "title")} if target else None
        try:
            if not self._user32_inst().IsWindow(self._hwnd):
                return None
        except Exception:
            return None
        info = {"hwnd": self._hwnd, "pid": 0, "title": ""}
        try:
            user32 = self._user32_inst()
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(self._hwnd, ctypes.byref(pid))
            info["pid"] = pid.value
            length = user32.GetWindowTextLengthW(self._hwnd)
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(self._hwnd, buf, length + 1)
            info["title"] = buf.value
        except Exception:
            pass
        return info

    def window_handle(self) -> int:
        """只报告仍有效的绑定；系统可以把原句柄分配给另一个窗口。"""
        info = self.current_window_info()
        return int(info["hwnd"]) if info else 0

    def rebind_window(self, hwnd: int) -> bool:
        """重新绑定到指定窗口（面板上的窗口选择）。hwnd=0 表示恢复自动查找。"""
        with self._lock:
            if self.isolated_desktop:
                self._invalidate_window()
                self._ready = self._find_window_isolated(hwnd)
                return self._ready
            if not hwnd:
                self._window = None
                self._hwnd = 0
                self._last_contact = ""
                self._ready = False
                self._find_window()
                if self._window:
                    self._hwnd = self._window.NativeWindowHandle
                    self._ready = True
                    log.info(f"已恢复自动查找，当前窗口 hwnd={self._hwnd}")
                    return True
                return False
            try:
                ctrl = self._auto.ControlFromHandle(hwnd) if self._auto else None
                if ctrl and ctrl.Exists(0.3):
                    self._window = ctrl
                    self._hwnd = hwnd
                    self._last_contact = ""  # 换窗口后联系人缓存失效
                    self._ready = True
                    log.info(f"已绑定微信窗口 hwnd={hwnd}")
                    return True
                log.warning(f"绑定窗口失败，句柄无效: hwnd={hwnd}")
            except Exception as e:
                log.error(f"绑定窗口异常: {e}")
        return False

    def _is_login_window(self) -> bool:
        """当前绑定的窗口是否是登录界面（微信掉线后主窗口会被它取代）。"""
        if not self._window:
            return False
        try:
            return self._window_state(self._window) == "login"
        except Exception:
            return False

    def _window_alive(self) -> bool:
        """检测当前窗口控件是否仍然有效。

        微信重启/更新后，旧的 uiautomation 控件会变成失效 COM 对象，
        调用 Exists() 等方法会直接抛 COM 异常（如 0x80040201
        「事件无法调用任何订户」），必须捕获并视为窗口已失效。
        """
        if not self._window or not self._hwnd:
            return False
        try:
            if self.isolated_desktop and not self._bound_isolated_target():
                return False
            if not self._window.Exists(0.2):
                return False
            # 再校验句柄本身是否仍是有效窗口
            if not self._user32_inst().IsWindow(self._hwnd):
                return False
            # 绑定的若是登录界面（发送途中微信掉线），同样不可用
            if self._is_login_window():
                log.warning("绑定的微信窗口已变为登录界面，微信可能已掉线")
                return False
            return True
        except Exception as e:
            log.warning(f"微信窗口控件已失效（可能微信已重启）: {e}")
            return False

    def _invalidate_window(self):
        """清除失效窗口缓存，下次发送时重新查找。"""
        self._window = None
        self._hwnd = 0
        self._isolated_identity = None
        self._ready = False
        self._last_contact = ""

    def _ensure_window(self) -> bool:
        """确保窗口可用。

        若启动时微信尚未运行（未找到窗口），这里会在每次发送时**惰性重找**，
        从而避免一直停在"UIA Sender 未就绪"（微信晚于 bridge 启动时无需重启 bridge）。
        微信重启导致旧控件失效时同样会重新查找。
        """
        if self._auto is None:
            log.error("uiautomation 不可用，无法定位微信窗口")
            return False
        self._join_wechat_desktop()
        ensure_com()
        if self._window_alive():
            self._ready = True
            if not self.isolated_desktop:
                try:
                    self._hwnd = self._window.NativeWindowHandle
                except Exception:
                    pass
        else:
            if self.isolated_desktop and getattr(self, "_batch_identity", None) is not None:
                self._attempt.draft_conflict = True
                self._attempt.error = (
                    "本批隔离桌面微信窗口已变化或无法核实，已取消后续发送；请核对会话及草稿"
                )
                self._invalidate_window()
                return False
            if self._window or self._hwnd:
                log.warning("微信窗口已失效，重新查找...")
            self._invalidate_window()
            self._find_window()
            if not self._window:
                log.error("微信主窗口不可用（未登录或窗口未找到），本次发送已取消")
                self._ready = False
                return False
            self._ready = True
            if not self.isolated_desktop:
                self._hwnd = self._window.NativeWindowHandle
        return self._ensure_accessibility() and self._verify_send_target()

    def _ensure_accessibility(self) -> bool:
        """默认准备发送所需控件；无法验证时禁止继续投递输入。"""
        from .win32.accessibility import AccessibilityError, enable_for_window

        def verify() -> bool:
            # 内存状态变化后重新取根，不能用先前提供方的缓存控件判定。
            root = self._auto.ControlFromHandle(self._hwnd)
            if root is None:
                return False
            missing = {"mmui::ChatSessionList", self.SEARCH_FIELD_CLASS}
            for _, node in self._walk(root):
                missing.discard(self._class_of(node))
                if not missing:
                    self._window = root
                    return True
            return False

        try:
            changed = enable_for_window(self._hwnd, verify)
        except AccessibilityError as exc:
            self._ready = False
            self._attempt.error = f"微信无障碍发送控件不可用：{exc}；本次发送已取消"
            log.error("[UIA失败] %s", self._attempt.error)
            return False
        if changed:
            self._last_contact = ""
            log.info("微信无障碍发送控件已启用并验证，hwnd=%d", self._hwnd)
        self._ready = True
        return True

    # ================================================================
    # 窗口激活 / 键盘辅助
    # ================================================================

    def _join_wechat_desktop(self) -> None:
        """把执行发送的线程归位到微信所在的那张桌面。

        隔离桌面模式下微信在另一张桌面上，而本进程的线程都在默认桌面上；修饰键
        状态只共享给同桌面的线程，附着失败就等于 Ctrl 丢失（粘贴变成字面的 ``v``）。
        同一个线程只归位一次，之后由它自己记着。
        """
        if not self.isolated_desktop:
            return
        if getattr(self._desktop_state, "name", "") == self.isolated_desktop:
            return
        if win32_windows.join_thread_to_desktop(self.isolated_desktop):
            self._desktop_state.name = self.isolated_desktop
            return
        log.warning(
            "执行线程没能归位到隔离桌面 %s（错误码 %d）：粘贴用的修饰键可能传不过去",
            self.isolated_desktop,
            ctypes.get_last_error(),
        )

    def _attach_input(self):
        """附着到微信 UI 线程，使投递的鼠标/键盘消息能被 Qt 处理。

        SetForegroundWindow 会主动把微信提到最前，改用 AttachThreadInput 让本线程
        与微信线程共享输入队列，再 SetActiveWindow 把微信设为该队列的活动窗口，
        这样投递的鼠标/键盘消息会被处理，真实光标也不被移动。

        边界：这两步本身就会使微信窗口成为前台窗口（实测），见模块文档字符串。

        成功返回 True，调用方**必须**配一次 _detach_input()。
        """
        user32 = self._user32_inst()
        kernel32 = ctypes.windll.kernel32
        hwnd = self._hwnd
        if not hwnd:
            return False
        if self._attached:
            return True
        try:
            self._tid_wx = user32.GetWindowThreadProcessId(hwnd, None)
            self._tid_me = kernel32.GetCurrentThreadId()
            if not user32.AttachThreadInput(self._tid_me, self._tid_wx, True):
                log.warning(
                    f"附着微信输入队列失败（错误码 {ctypes.get_last_error()}）："
                    "微信与桥接不在同一权限级别（UIPI）或同一张桌面时必然失败，"
                    "投递的修饰键与鼠标消息都会丢；需让两者权限一致"
                )
            user32.SetActiveWindow(hwnd)
            self._attached = True
            time.sleep(0.2)
            return True
        except Exception as e:
            log.warning(f"附着微信输入队列失败: {e}")
            self._attached = False
            return False

    def _detach_input(self):
        """解除线程附着。共享输入队列期间不做别的事，用完立刻解除。"""
        if not self._attached:
            return
        try:
            self._user32_inst().AttachThreadInput(self._tid_me, self._tid_wx, False)
        except Exception:
            pass
        self._attached = False

    # ================================================================
    # 前台窗口：发送通道开关与发完还原
    # ================================================================

    def _foreground_gate(self, contact: str) -> bool:
        """发送通道开关检查。

        微信收到投递进来的鼠标或键盘消息就会把自己升到前台，本模块无法避免，
        所以通道默认关闭，要 config.json 里显式打开才发送。

        隔离桌面模式下无需此开关：微信在那张桌面上怎么升前台都影响不到用户，
        这正是该模式存在的意义。
        """
        if self.isolated_desktop:
            return True
        if self.allow_foreground_steal:
            return True
        log.error(
            f"[UIA失败] {contact}: 发送通道未启用，发送会把微信窗口提到前台。"
            "确认可以接受后，把 config.json 里的 allow_foreground_steal 设为 true "
            "并重启 bridge"
        )
        return False

    @classmethod
    def _foreground_window(cls) -> int:
        """当前前台窗口句柄，取不到返回 0。"""
        try:
            return int(cls._user32_inst().GetForegroundWindow() or 0)
        except Exception:
            return 0

    @classmethod
    def _hwnd_alive(cls, hwnd: int) -> bool:
        """指定窗口句柄是否还指向一个存在的窗口（注意与实例方法 _window_alive 区分）。"""
        if not hwnd:
            return False
        try:
            return bool(cls._user32_inst().IsWindow(hwnd))
        except Exception:
            return False

    @classmethod
    def _hwnd_class(cls, hwnd: int) -> str:
        """指定窗口的类名（日志里认人用），取不到返回空串。"""
        try:
            buf = ctypes.create_unicode_buffer(256)
            cls._user32_inst().GetClassNameW(hwnd, buf, 256)
            return buf.value
        except Exception:
            return ""

    @classmethod
    def _raise_window(cls, hwnd: int) -> bool:
        """把指定窗口提到前台，成功返回 True。

        裸 SetForegroundWindow 会被 Windows 的前台锁挡掉（实测三次只成一次）；
        先 AttachThreadInput 到「当前前台窗口所属线程」，再 BringWindowToTop +
        SetForegroundWindow，实测三次全成、耗时 3-11 毫秒。

        只做还原动作：不移动窗口、不改尺寸、不改置顶状态。ShowWindow 仅在窗口
        处于最小化时调用，避免把最大化的窗口还原成普通尺寸。
        """
        if not hwnd:
            return False
        user32 = cls._user32_inst()
        kernel32 = ctypes.windll.kernel32
        try:
            if not user32.IsWindow(hwnd):
                return False
            cur = int(user32.GetForegroundWindow() or 0)
            tid_cur = user32.GetWindowThreadProcessId(cur, None) if cur else 0
            tid_me = kernel32.GetCurrentThreadId()
            attached = False
            if tid_cur and tid_cur != tid_me:
                attached = bool(user32.AttachThreadInput(tid_me, tid_cur, True))
            try:
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, SW_RESTORE)
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
            finally:
                if attached:
                    user32.AttachThreadInput(tid_me, tid_cur, False)
        except Exception as e:
            log.warning(f"把窗口提到前台失败: {e}")
            return False
        deadline = time.perf_counter() + 1.0
        while time.perf_counter() < deadline:
            if int(user32.GetForegroundWindow() or 0) == hwnd:
                return True
            time.sleep(0.02)
        return int(user32.GetForegroundWindow() or 0) == hwnd

    def _restore_foreground(self, hwnd: int) -> None:
        """把前台还给发送前的前台窗口。

        投递输入会把微信升到前台；发完立刻还回去，用户看到的是一次短暂切换而不是
        前台被占住。发送前的前台本来就是微信、或那个窗口已经关掉时无需处理。

        隔离桌面模式下不还：那张桌面上只有微信一个窗口、没人看，没有「被占住的前台」
        要还，还不上时还要白等 1 秒轮询。

        还原失败不影响发送结果。失败时把「发送前的前台」清掉：一次发送里每步投递
        之后都会调这里，同一次失败没必要重复报，也不用再试。
        """
        if self.isolated_desktop:
            return
        if not hwnd or hwnd == self._hwnd:
            return
        if self._foreground_window() == hwnd:
            return
        if self._raise_window(hwnd):
            return
        self._fg_before = 0
        log.warning(
            f"前台没有还给原窗口：目标 hwnd={hwnd}"
            f"（类名 {self._hwnd_class(hwnd) or '取不到'}、"
            f"{'还在' if self._hwnd_alive(hwnd) else '已不存在'}），"
            f"当前前台 hwnd={self._foreground_window()}"
        )

    def _release_foreground(self) -> None:
        """在一次投递动作做完后立刻还前台，不等后面的送达确认。

        送达确认要轮询会话摘要（最长约 3 秒），那段时间没必要把用户的前台占着；
        每步投递后都调一次，前台本来就没被拿走时它只做两次 API 调用，几乎不耗时。
        """
        self._restore_foreground(self._fg_before)

    def _post_key(self, vk: int, *modifiers: int) -> None:
        """向微信主窗口投递一次按键（可带修饰键）。"""
        user32 = self._user32_inst()
        hwnd = self._hwnd
        if not hwnd:
            return
        for mod in modifiers:
            user32.PostMessageW(hwnd, WM_KEYDOWN, mod, 1)
            time.sleep(0.02)
        user32.PostMessageW(hwnd, WM_KEYDOWN, vk, 1)
        time.sleep(0.02)
        user32.PostMessageW(hwnd, WM_KEYUP, vk, KEYUP_LPARAM)
        for mod in reversed(modifiers):
            user32.PostMessageW(hwnd, WM_KEYUP, mod, KEYUP_LPARAM)
            time.sleep(0.02)

    def _send_button(self):
        """只接受唯一、可用的聊天发送按钮，不匹配「发送表情」等邻近控件。"""
        try:
            matches = [
                node
                for node in self._chat_controls(self.SEND_BUTTON_CLASS)
                if node.ControlTypeName == "ButtonControl"
                and (node.Name or "").strip() in self.SEND_BUTTON_NAMES
            ]
            if len(matches) == 1 and matches[0].IsEnabled and not matches[0].IsOffscreen:
                return matches[0]
        except Exception as exc:
            log.debug("无法确认发送按钮：%s", exc)
        return None

    def _post_char(self, ch: str) -> None:
        """按 UTF-16 码元投递；微信不一定接受代理项。"""
        user32 = self._user32_inst()
        if self._hwnd:
            for unit in utf16_units(ch):
                user32.PostMessageW(self._hwnd, WM_CHAR, unit, 1)

    def _client_lparam(self, sx: float, sy: float, hwnd: int = 0) -> int | None:
        """屏幕坐标 → 指定窗口客户区坐标，并打包成鼠标消息的 lParam。"""
        target = hwnd or self._hwnd
        point = wintypes.POINT(int(sx), int(sy))
        if not self._user32_inst().ScreenToClient(target, ctypes.byref(point)):
            return None
        return ((point.y & 0xFFFF) << 16) | (point.x & 0xFFFF)

    def _click_position(self, control, target: int) -> int | None:
        try:
            rect = control.BoundingRectangle
        except Exception:
            return None
        if not target or rect.right <= rect.left or rect.bottom <= rect.top:
            return None
        return self._client_lparam(
            (rect.left + rect.right) / 2, (rect.top + rect.bottom) / 2, target
        )

    def _post_click(self, control, hwnd: int = 0) -> bool:
        """向控件中心投递一次鼠标点击。

        用 PostMessage 而非真实光标移动（SendInput）：不会挪动用户的鼠标，
        也不需要窗口在前台。

        `hwnd` 指定接收消息的窗口，默认主窗口。搜索弹层是**独立顶层窗口**
        （Qt popup 有自己的 HWND，类名 Qt51514QWindowToolSaveBits），消息发给
        主窗到不了它，点结果项必须显式把消息投给弹层自己。
        """
        target = hwnd or self._hwnd
        lp = self._click_position(control, target)
        return lp is not None and self._post_click_at(target, lp)

    def _post_click_at(self, target: int, lp: int) -> bool:
        user32 = self._user32_inst()
        if not user32.PostMessageW(target, WM_MOUSEMOVE, 0, lp):
            return False
        if not user32.PostMessageW(target, WM_LBUTTONDOWN, MK_LBUTTON, lp):
            return False
        return bool(user32.PostMessageW(target, WM_LBUTTONUP, 0, lp))

    # ================================================================
    # 控件树查询
    # ================================================================

    @staticmethod
    def _class_of(node) -> str:
        try:
            return node.ClassName or ""
        except Exception:
            return ""

    def _walk(self, root=None):
        """按需广度优先产出 (深度, 控件)，受深度与节点预算约束。"""
        root = self._window if root is None else root
        if root is None:
            return
        queue = deque([(0, root)])
        visited = 0
        while queue and visited < self.WALK_MAX_NODES:
            depth, node = queue.popleft()
            visited += 1
            yield depth, node
            if depth >= self.WALK_MAX_DEPTH or visited >= self.WALK_MAX_NODES:
                continue
            try:
                for child in node.GetChildren():
                    queue.append((depth + 1, child))
            except Exception:
                continue

    def _find_by_class(self, cls: str, root=None):
        for _, node in self._walk(root):
            if self._class_of(node) == cls:
                return node
        return None

    def _chat_controls(self, class_name: str) -> list:
        """让 UIA 在微信窗口内筛选，避免每次复核都跨进程逐节点读取整棵树。"""
        try:
            from uiautomation.uiautomation import _AutomationClient

            client = _AutomationClient.instance()
            condition = client.IUIAutomation.CreatePropertyCondition(
                self._auto.PropertyId.ClassNameProperty, class_name
            )
            matches = self._window.Element.FindAll(
                client.UIAutomationCore.TreeScope_Descendants, condition
            )
            return [
                self._auto.Control.CreateControlFromElement(matches.GetElement(i))
                for i in range(matches.Length)
            ]
        except Exception as exc:
            # 部分 UIA 提供方不支持条件查询，仍可通过 RawViewWalker 逐层读取。
            log.debug("UIA 条件查询失败，逐层查找 %s：%s", class_name, exc)
            return [n for _, n in self._walk() if self._class_of(n) == class_name]

    def _input_box(self):
        """会话切换时可能同时读到新旧控件，只接受唯一的输入框。"""
        boxes = self._chat_controls(self.INPUT_FIELD_CLASS)
        return boxes[0] if len(boxes) == 1 else None

    def _input_text(self) -> str:
        """输入框里当前的文本（拿不到就返回空串）。"""
        box = self._input_box()
        if box is None:
            return ""
        try:
            return box.GetValuePattern().Value or ""
        except Exception:
            return ""

    def _open_chat_title(self):
        """当前打开的会话名——输入框的 Name 就是对方的名字。"""
        box = self._input_box()
        if box is None:
            return None
        try:
            return box.Name or None
        except Exception:
            return None

    def _session_cells(self):
        return self._chat_controls(self.SESSION_CELL_CLASS)

    def _session_row(self, contact: str, *, for_clear: bool = False):
        """会话名和摘要取自同一次读取。控件标识只在一次发送内用于排除列表项替换。"""
        row = None
        summary = None
        for cell in self._session_cells():
            try:
                parts = (cell.Name or "").split("\n", 2)
            except Exception as exc:
                raise _SessionConflict("无法核对会话列表") from exc
            if for_clear and not parts[0]:
                raise _SessionConflict("无法确认会话列表中是否有同名项")
            if parts[0] != contact:
                continue
            if row is not None:
                raise _SessionConflict("列表里有多个同名会话，无法确认发送目标")
            row = cell
            summary = parts[1] if len(parts) > 1 else None

        identity = None
        if row is not None:
            try:
                identity = tuple(row.GetRuntimeId()) or None
            except Exception as exc:
                log.debug("无法读取会话项标识：%s", type(exc).__name__)
        expected = self._attempt.session_id
        if expected is not None and identity != expected:
            raise _SessionConflict("目标会话项已变化，无法核实发送目标")
        self._attempt.session_id = identity
        return row, summary

    def _session_summary(self, contact: str) -> str | None:
        return self._session_row(contact)[1]

    # ================================================================
    # 联系人切换
    # ================================================================

    def _fold_cell(self):
        """会话列表里的「折叠的聊天」分组项；没有分组时返回 None。"""
        for _, node in self._walk():
            if self._class_of(node) == self.FOLD_CELL_CLASS:
                return node
        return None

    def _folded_hint(self, contact: str) -> str:
        """切换失败时给出原因：要么确认有折叠分组，要么只说明没选中。

        会话列表里找不到「折叠的聊天」分组项时不能就此下结论——那一行只在
        列表滚到底时才进 UIA 树，读不到它不代表没有折叠会话。
        """
        try:
            folded = self._fold_cell() is not None
        except Exception:  # noqa: BLE001
            folded = False
        if folded:
            return (
                f"「{contact}」可能被收进了微信的「折叠的聊天」："
                "那个分组里的会话不在会话列表里，程序点不到。"
            )
        return (
            f"「{contact}」不在会话列表里，也没能从搜索里选中；"
            "如果它被收进了微信的「折叠的聊天」，那个分组里的会话程序点不到。"
        )

    def _select_visible_session(self, contact: str) -> bool:
        """在会话列表里点开目标会话；列表里没有它时返回 False。

        坑：重复点击「当前已打开的会话」会把聊天面板清空（控件树从 155 个节点
        掉到 80）。所以先比对输入框标题，已经是当前会话就直接算命中。
        """
        cell, _ = self._session_row(contact)
        if self._open_chat_title() == contact:
            return True
        if cell is None or not self._post_click(cell):
            return False
        time.sleep(0.9)
        return self._open_chat_title() == contact

    @staticmethod
    def _native_hwnd(node) -> int:
        """控件所属的顶层窗口句柄（0 表示拿不到）。"""
        if node is None:
            return 0
        try:
            return int(node.NativeWindowHandle or 0)
        except Exception:
            return 0

    def _search_input(self):
        """搜索框里真正接收输入的编辑框。

        `mmui::XSearchField` 是外框容器，点它中心可能落在图标或空白上、抢不到
        焦点；真正能打字的是它内部的 `mmui::XValidatorTextEdit`。
        """
        return self._find_by_class("mmui::XValidatorTextEdit") or self._find_by_class(
            self.SEARCH_FIELD_CLASS
        )

    def _search_and_select(self, contact: str) -> bool:
        """用主窗口顶部的搜索框找会话并点开（会话列表里没有它时的兜底）。

        搜索框是常驻控件（不是 Ctrl+F 弹层），点一下就能打字。搜索结果项虽然
        作为 `mmui::SearchContentPopover` 的子节点出现在 UIA 树里，但那个弹层是
        **独立顶层窗口**（Qt popup，类名 Qt51514QWindowToolSaveBits）——点结果项
        必须把鼠标消息投给弹层自己的 HWND，投给主窗到不了；这正是「打字能出
        结果、点了却切不过去」的原因。
        """
        field = self._search_input()
        if field is None or not self._post_click(field):
            return False
        time.sleep(0.7)
        for ch in contact:
            self._post_char(ch)
            time.sleep(0.05)
        time.sleep(1.2)
        # 搜索结果弹层是独立顶层窗口，主窗口的 UIA 树里未必能拿到；键盘选中更稳：
        # 上下键把焦点送进结果列表，回车打开第一条。
        if self._open_first_search_hit(contact):
            self._leave_search()
            return self._open_chat_title() == contact
        self._leave_search()
        return False

    def _open_first_search_hit(self, contact: str) -> bool:
        """用键盘打开搜索框的第一条结果。

        搜索框获得焦点时，按一次下键把选择移进结果列表（第一条通常就是联系人），
        回车打开。打开成功的判据是输入框标题变成了目标会话名——弹层里点到什么都
        不比这个硬。
        """
        for keys in (("down", "enter"), ("enter",)):
            for key in keys:
                self._post_vk({"down": VK_DOWN, "enter": VK_RETURN}[key])
                time.sleep(0.45)
            time.sleep(0.9)
            if self._open_chat_title() == contact:
                return True
            log.info("搜索里按 %s 没打开 %s", "+".join(keys), contact)
        return False

    def _post_vk(self, vk: int) -> None:
        """向微信主窗口投递一次按下-抬起。"""
        user32 = self._user32_inst()
        user32.PostMessageW(self._hwnd, WM_KEYDOWN, vk, 1)
        time.sleep(0.02)
        user32.PostMessageW(self._hwnd, WM_KEYUP, vk, KEYUP_LPARAM)

    def _leave_search(self) -> None:
        """清掉搜索框里的关键词。

        只清关键词、不按 Esc：没有弹层时按 Esc，微信会把它当成「关闭主窗口到
        托盘」——窗口再显示出来只会重绘界面，无障碍树不会重建（UIA 从此只剩两级
        节点），只能重启微信。
        """
        user32 = self._user32_inst()
        for _ in range(40):
            user32.PostMessageW(self._hwnd, WM_KEYDOWN, VK_BACK, 1)
            user32.PostMessageW(self._hwnd, WM_KEYUP, VK_BACK, KEYUP_LPARAM)
            time.sleep(0.01)
        time.sleep(0.3)

    def _switch_contact(self, contact: str) -> bool:
        """把当前会话切到目标联系人（调用前必须已经 _attach_input）。"""
        if self._select_visible_session(contact):
            log.info(f"已切到联系人: {contact}")
            return True
        if self._search_and_select(contact):
            log.info(f"已切到联系人（搜索）: {contact}")
            return True
        log.error(f"切换联系人 {contact} 失败：会话列表与搜索都未能选中")
        return False

    def _prepare_target(self, contact: str) -> bool:
        """发送前把会话切到目标联系人；切不过去返回 False（此次不可发送）。

        只在换目标时切换：同联系人连续发送（客户端把一段话拆成多条回复）沿用当前
        会话。切换失败必须中止——否则按键会打进当前界面，消息其实没发出去，
        却照样报发送成功。
        """
        if not (self.search_enabled and contact and contact != self._last_contact):
            return True
        # 隔离发送只能复核已绑定的窗口，不能在切换会话时重新认领实例。
        verify = self._verify_send_target if self.isolated_desktop else self._ensure_window
        if not verify():
            return False
        if not self._attach_input():
            self._attempt.error = "切换会话前无法附着微信输入队列"
            return False
        try:
            switched = self._switch_contact(contact)
        finally:
            self._detach_input()
        if not switched:
            self._last_contact = ""
            self._attempt.error = _with_cancel_note(self._folded_hint(contact))
            return False
        self._last_contact = contact
        return True

    # ================================================================
    # 发送文字
    # ================================================================

    def send_text(self, contact: str, text: str) -> SendOutcome:
        return self._run_send(contact, self._send_text_impl, text)

    def send_mention_text(self, contact: str, mentions: list[str], text: str) -> SendOutcome:
        names = tuple(n for name in mentions or () if (n := str(name or "").strip()))
        if not names:
            return _Attempt("群提及", "没有可以 @ 的成员名").failed()
        return self._run_send(contact, self._send_text_impl, text, names)

    def _run_send(self, contact: str, send: Callable[..., SendStatus], *args) -> SendOutcome:
        if not self._foreground_gate(contact):
            return _Attempt("发送通道", "发送通道未启用或被前台占用").failed()
        with self._send_lock:
            attempt = self._attempt = _Attempt()
            try:
                self._fg_before = self._foreground_window()
                status = send(contact, *args)
                if status is SendStatus.SENT:
                    return SendOutcome(status)
                if status is SendStatus.SUBMITTED:
                    log.info("[UIA已提交] %s", attempt.receipt)
                    return SendOutcome(status, text="已提交，微信摘要未能确认本次发送")
            except Exception as e:
                attempt.error = f"发送异常: {e}"
                with self._lock:
                    self._invalidate_window()
            finally:
                del self._attempt
                try:
                    self._restore_foreground(self._fg_before)
                except Exception as exc:
                    log.warning("无法恢复前台窗口：%s", exc)
                self._fg_before = 0
            return attempt.failed()

    @contextmanager
    def send_batch(self):
        """将一次 execute 限定为一个发送批次，批次内保持隔离窗口绑定。"""
        with self._send_lock:
            if self._batch_active:
                yield
                return
            self._batch_active = True
            self._batch_identity = None
            try:
                yield
            finally:
                self._batch_identity = None
                self._batch_active = False

    def _batch_target_lost(self) -> bool:
        self._attempt.draft_conflict = True
        self._attempt.error = (
            "本批隔离桌面微信窗口已变化或无法核实，已取消后续发送；请核对会话及草稿"
        )
        self._invalidate_window()
        return False

    def _verify_batch_window(self) -> bool:
        """批次已绑定隔离窗口时，后续动作仅在该窗口仍匹配时继续。"""
        if not self.isolated_desktop or not getattr(self, "_batch_active", False):
            return True
        pinned = self._batch_identity
        if pinned is None:
            return True
        if self._bound_isolated_target() is not None:
            return True
        return self._batch_target_lost()

    def _claim_batch_window(self) -> bool:
        """首个成功定位隔离窗口的动作固定批次身份，后续动作必须与其一致。"""
        if not self.isolated_desktop or not getattr(self, "_batch_active", False):
            return True
        target = self._bound_isolated_target()
        if target is None:
            return self._batch_target_lost()
        if self._batch_identity is None:
            self._batch_identity = self._identity(target)
        return True

    def _focus_empty_input(self, contact: str) -> bool:
        initial = self._draft(contact)
        if initial is None:
            self._attempt.error = "无法读取目标会话的输入框"
        elif initial and not self.isolated_desktop:
            self._attempt.error = "输入框已有草稿，请先核对处理"
        elif self._clear_input(contact, initial):
            return True
        self._attempt.draft_conflict = True
        return False

    def _require_clear_target(self, contact: str) -> None:
        # 仅凭桌面名、输入框标题或重新枚举出的窗口，不能授权删除草稿。
        if self._managed_target is None or not self._verify_send_target():
            raise _SessionConflict("无法核实隔离微信窗口")
        if self._attempt.session_id is None:
            raise _SessionConflict("无法核实目标会话项")
        self._session_row(contact, for_clear=True)

    def _clear_input(
        self, contact: str, expected: str, attachment_ok: Callable[[], bool] | None = None
    ) -> bool:
        """只操作核对过的输入控件。投递到主窗的退格可能落在另一会话。"""
        isolated_clear = bool(expected and self.isolated_desktop)
        if isolated_clear:
            self._require_clear_target(contact)
        box = self._input_box()
        if box is None or box.Name != contact:
            self._attempt.error = "无法确认目标会话，未清理输入框"
            return False
        focused = box.SetFocus()
        pattern = box.GetValuePattern()
        if isolated_clear:
            if not focused:
                raise _SessionConflict("无法聚焦目标输入框")
            self._require_clear_target(contact)
        if pattern.Value != expected or box.Name != contact or self._draft(contact) != expected:
            self._attempt.error = "会话或草稿已变化，未清理输入框"
            return False
        if not expected:
            return True
        if attachment_ok and not attachment_ok():
            self._attempt.error = "无法核实附件归属，未清理输入框"
            return False
        try:
            cleared = pattern.SetValue("")
        except Exception as exc:
            log.warning("ValuePattern 清空输入框失败: %s", type(exc).__name__)
            cleared = False
        if isolated_clear:
            self._require_clear_target(contact)
        if self._draft(contact) == "" and cleared is not False:
            return True
        self._attempt.error = "输入框有清不掉的残留或无法回读，请核对会话"
        return False

    def _draft(self, contact: str) -> str | None:
        """标题与正文必须来自同一控件。无法读取不等于输入框已空。"""
        box = self._input_box()
        try:
            if box is not None and box.Name == contact:
                value = box.GetValuePattern().Value
                return value if isinstance(value, str) and box.Name == contact else None
        except Exception as exc:
            log.debug("无法读取目标输入框：%s", type(exc).__name__)
        return None

    def _enter_text(self, contact: str, text: str, prefix: str) -> bool:
        """整段设置会覆盖富文本对象，真提及后只能在原位置追加。"""
        if not text:
            return bool(prefix)
        if not prefix:
            box = self._input_box()
            if box is None or box.Name != contact:
                return False
            pattern = box.GetValuePattern()
            if pattern.Value != "":
                return False
            try:
                pattern.SetValue(text)
            except Exception as exc:
                # COM 可能在写入之后才报错，必须先核实当前内容，不能直接追加。
                log.debug("控件未确认整段写入：%s", exc)
            try:
                got = box.GetValuePattern().Value if box.Name == contact else None
            except Exception as exc:
                log.debug("整段写入后无法回读：%s", exc)
                return False
            if got != "":
                # 最终校验重新定位控件，不能仅信任写入时取得的对象。
                return got is not None
            if self._draft(contact) != "":
                return False
        paste = needs_paste(text)
        if paste and not self._copy_text_to_clipboard(text):
            return False
        if self._draft(contact) != prefix:
            self._attempt.draft_conflict = True
            return False
        if paste:
            return self._paste_clipboard(expect_image=False)
        for ch in text:
            self._post_char(ch)
            time.sleep(random.uniform(0.02, 0.04))
        time.sleep(0.3)
        return True

    def _stage_text(self, contact: str, text: str, names: tuple[str, ...]) -> str | None:
        """返回含提及对象的完整草稿，供点击前再次核对。"""
        if not self._focus_empty_input(contact):
            return None
        self._release_foreground()
        prefix = ""
        for name in names:
            self._attempt.stage = "群提及"
            if self._draft(contact) != prefix or not self._pick_mention(name):
                return None
            self._release_foreground()
            current = self._draft(contact)
            if current is None or not _has_new_mention(current, name, prefix):
                return None
            prefix = current
        self._attempt.stage = "正文输入"
        if not self._enter_text(contact, text, prefix):
            return None
        self._attempt.stage = "草稿检查"
        self._release_foreground()
        got = self._draft(contact)
        if got and got.startswith(prefix):
            if staged_text_matches(text, got[len(prefix) :]):
                return got
            log.warning("正文回读不符：%s", mismatch_window(text, got[len(prefix) :]))
        return None

    def _matching_bubbles(self, matches: Callable[[str], bool]) -> list[tuple[int, ...]] | None:
        """重复摘要需要额外证据。只比较聊天区气泡，不把左侧会话项计入。"""
        try:
            field = self._input_box().BoundingRectangle
            rows = []
            for _, node in self._walk():
                if node.ControlTypeName != "ListItemControl" or node.IsOffscreen:
                    continue
                rect = node.BoundingRectangle
                if not (
                    field.left <= (rect.left + rect.right) / 2 <= field.right
                    and rect.top < rect.bottom <= field.top
                ):
                    continue
                if matches(node.Name or ""):
                    identity = tuple(node.GetRuntimeId())
                    if not identity:
                        return None
                    rows.append((rect.top, identity))
            return [identity for _, identity in sorted(rows)]
        except Exception as exc:
            log.debug("无法核对聊天区消息：%s", type(exc).__name__)
            return None

    def _dispatch(
        self,
        contact: str,
        staged: str,
        matches: Callable[[str], bool],
        attachment_ok: Callable[[], bool] | None = None,
        *,
        label: str = "消息",
    ) -> SendStatus:
        """每次只点击一次。操作入队不等于微信已发送，结果不明时不能重投。"""
        before = self._session_summary(contact)
        self._attempt.stage = "按钮定位"
        button = self._send_button()
        if button is None:
            self._attempt.error = "无法唯一确定可用的微信发送按钮，已取消发送"
            return SendStatus.FAILED
        # 读取矩形涉及跨进程调用，坐标转换完再做最后一次会话核对。
        target = self._hwnd
        position = self._click_position(button, target)
        if position is None:
            self._attempt.error = "无法定位发送按钮，已取消发送"
            return SendStatus.FAILED
        self._attempt.stage = "草稿检查"
        if not self._verify_send_target():
            return SendStatus.FAILED
        # 定位按钮时已出现的同文摘要或气泡，都不能证明随后的点击成功。
        latest = self._session_summary(contact)
        needs_bubble = any(old is None or matches(old) for old in (before, latest))
        can_submit = (
            not needs_bubble
            and all(old and old.strip() for old in (before, latest))
            and self._attempt.session_id is not None
        )
        bubbles = None
        if needs_bubble:
            bubbles = self._matching_bubbles(matches)
            # 遍历聊天区耗时，不能沿用遍历前的窗口、坐标和会话核验。
            if self._click_position(button, target) != position:
                self._attempt.stage = "按钮定位"
                self._attempt.error = "无法确认发送按钮位置未变，已取消发送"
                return SendStatus.FAILED
            if not self._verify_send_target():
                return SendStatus.FAILED
            self._session_summary(contact)
        if attachment_ok and not attachment_ok():
            self._attempt.draft_conflict = True
            self._attempt.error = "点击前无法核实附件，已取消发送"
            return SendStatus.FAILED
        if not staged or self._draft(contact) != staged or target != self._hwnd:
            self._attempt.draft_conflict = True
            self._last_contact = ""
            self._attempt.error = "目标会话或草稿已变化，已取消发送"
            return SendStatus.FAILED
        # 一次点击由多条窗口消息组成，返回失败或抛错也可能已有部分投递。
        self._attempt.stage = "按钮点击"
        self._attempt.click_attempted = True
        if not self._post_click_at(target, position):
            self._attempt.error = "发送按钮点击投递失败"
            return SendStatus.FAILED
        self._attempt.stage = "发送确认"
        self._release_foreground()
        summary = None
        bubble_status = "无需"
        if needs_bubble:
            bubble_status = "旧项不可读" if bubbles is None else f"{len(bubbles)}→未查"
        deadline = time.monotonic() + 3.0
        # 首次等待 0.15 秒，最多再等九次；最后一轮只等到截止点就复查。
        delay = 0.15
        for _ in range(10):
            time.sleep(delay)
            draft = self._draft(contact)
            if draft not in (staged, ""):
                self._attempt.draft_conflict = True
                break
            if draft == "":
                summary = self._session_summary(contact)
                if not summary or not summary.strip():
                    can_submit = False
                elif matches(summary):
                    can_submit = False
                    if not needs_bubble and self._draft(contact) == "":
                        return SendStatus.SENT
                    if bubbles:
                        current = self._matching_bubbles(matches)
                        count = len(current) if current is not None else "不可读"
                        bubble_status = f"{len(bubbles)}→{count}"
                        # 允许旧气泡从顶部滚出，但必须有连续的旧尾部和一个新尾项。
                        if (
                            current
                            and len(current) >= 2
                            and current[-1] not in bubbles
                            and current[:-1] == bubbles[-(len(current) - 1) :]
                            and self._draft(contact) == ""
                        ):
                            return SendStatus.SENT
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            delay = min(remaining, 0.35)
        # 群内新发言也会刷新摘要。核对的是原窗口和会话项，不要求摘要停在旧内容。
        if can_submit and draft == "" and self._hwnd == target and self._verify_send_target():
            summary = self._session_summary(contact)
            draft = self._draft(contact)
            can_submit = draft == "" and bool(summary and summary.strip())
            if can_submit and matches(summary):
                return SendStatus.SENT
        else:
            can_submit = False
        # 只记录确认期已有采样的分类，不把控件文本或标识带入日志、面板提示或协议响应。
        box = {None: "不可读", "": "空", staged: "原稿"}.get(draft, "已变化")
        preview = _summary_status(summary, matches) if draft == "" else "未查"
        if preview == "不匹配" and summary == latest:
            preview = "仍为旧摘要"
        self._attempt.receipt = f"（{label}，输入框={box}，摘要={preview}，气泡={bubble_status}）"
        if can_submit:
            return SendStatus.SUBMITTED
        self._attempt.error = "无法确认本次发送结果"
        return SendStatus.FAILED

    def _reattach_input(self) -> bool:
        """重新附着微信输入队列。

        修饰键状态是线程自己的键态，只有共享输入队列时微信才看得见，`V` 才不会
        变成字面字符；而发送流程里的前台还原会重新 Attach/Detach。粘贴是唯一
        依赖修饰键的动作，所以每次粘贴前都重新附一次。
        """
        self._detach_input()
        return self._attach_input()

    def _paste_clipboard(
        self, expect_image: bool, *, ready: Callable[[], bool] | None = None
    ) -> bool:
        """用伪造 Ctrl 键态的 Ctrl+V 把剪贴板内容贴进输入框。

        修饰键状态是线程级的，PostMessage 投递的 Ctrl 进不了微信线程的键态，
        V 会变成字面字符。AttachThreadInput 让两个线程共享输入状态，再用
        SetKeyboardState 把本线程的 Ctrl 置为按下，微信就能把随后的 V 解析成
        Ctrl+V（附着由 :meth:`_reattach_input` 在每次粘贴前重新建立）。粘贴结果
        回读校验，不符即当失败。
        """
        user32 = self._user32_inst()
        if not self._reattach_input():
            self._attempt.error = "粘贴前无法重新附着微信输入队列"
            return False
        if ready and not ready():
            self._attempt.error = "粘贴前无法确认会话、草稿或剪贴板，已取消发送"
            return False
        user32.SetKeyboardState.argtypes = [ctypes.c_char_p]
        state = bytearray(256)
        state[VK_CONTROL] = 0x80
        state[VK_LCONTROL] = 0x80
        try:
            user32.SetKeyboardState(bytes(state))
            self._post_key(VK_V, VK_CONTROL)
            # 粘贴键一投出去，抢前台就已经发生了，立刻还回去，不等粘贴落定
            self._release_foreground()
            time.sleep(1.2)
        finally:
            state[VK_CONTROL] = 0
            state[VK_LCONTROL] = 0
            try:
                user32.SetKeyboardState(bytes(state))
            except Exception:
                pass
        staged = self._input_text()
        return self.IMAGE_MARK in staged if expect_image else bool(staged)

    def _send_text_impl(self, contact: str, text: str, names: tuple[str, ...] = ()) -> SendStatus:
        if _looks_like_pil_repr(text):
            self._attempt.error = "正文里出现 PIL 对象的 repr（<PIL.Image …>），已拒绝发送"
            return SendStatus.FAILED
        if not contact or not (text or names) or "\x00" in text:
            self._attempt.error = "目标或正文为空，或者正文含空字符"
            return SendStatus.FAILED
        return self._send_draft(
            contact,
            lambda: self._stage_text(contact, text, names),
            lambda summary: _text_summary_matches(summary, text, names),
            "提及" if names else "文字",
        )

    def _send_draft(
        self,
        contact: str,
        stage: Callable[[], str | None],
        matches: Callable[[str], bool],
        label: str,
        attachment_ok: Callable[[], bool] | None = None,
    ) -> SendStatus:
        with self._lock:
            try:
                return self._send_locked(contact, stage, matches, label, attachment_ok)
            except _SessionConflict as exc:
                self._attempt.draft_conflict = True
                self._last_contact = ""
                self._attempt.error = f"{exc}；请核对会话及草稿"
                return SendStatus.FAILED
            except Exception as exc:
                # 控件可能已写入才抛错，不能让同批下一段把现场当作旧稿清掉。
                self._attempt.draft_conflict = True
                self._invalidate_window()
                self._attempt.error = f"发送控件异常（{type(exc).__name__}），请核对会话及草稿"
                return SendStatus.FAILED

    def _send_locked(
        self,
        contact: str,
        stage: Callable[[], str | None],
        matches: Callable[[str], bool],
        label: str,
        attachment_ok: Callable[[], bool] | None,
    ) -> SendStatus:
        self._attempt.stage = "窗口定位"
        if not self._verify_batch_window():
            return SendStatus.FAILED
        if not self._ensure_window():
            self._attempt.draft_conflict = bool(self.isolated_desktop)
            return SendStatus.FAILED
        if not self._claim_batch_window():
            return SendStatus.FAILED
        self._attempt.stage = "会话定位"
        if not self._prepare_target(contact):
            self._attempt.draft_conflict = bool(self.isolated_desktop)
            return SendStatus.FAILED
        # 同一联系人连续发送、关闭搜索或经搜索选中，均需重新核实可见列表。
        self._session_summary(contact)
        self._attempt.stage = "输入准备"
        self._release_foreground()
        if not self._attach_input():
            self._attempt.draft_conflict = bool(self.isolated_desktop)
            self._attempt.error = "无法附着微信输入队列"
            return SendStatus.FAILED
        try:
            self._attempt.stage = "草稿检查"
            staged = stage()
            if not staged:
                self._attempt.error = (
                    self._attempt.error or f"会话或{label}草稿校验失败，已取消发送"
                )
            else:
                status = self._dispatch(contact, staged, matches, attachment_ok, label=label)
                if status is SendStatus.SENT:
                    log.info("[UIA成功] %s -> %s", label, contact)
                if status is not SendStatus.FAILED:
                    return status
            if self._attempt.draft_conflict:
                self._last_contact = ""
                self._attempt.error += "；请核对草稿"
                return SendStatus.FAILED
            # 发送失败后只允许在原窗口清理草稿，不能向复用旧句柄的窗口投递输入。
            if self.isolated_desktop and (not self._hwnd or not self._bound_isolated_target()):
                self._attempt.draft_conflict = True
                self._invalidate_window()
                return SendStatus.FAILED
            self._session_summary(contact)
            left = self._draft(contact)
            if left is None:
                self._attempt.draft_conflict = True
                self._last_contact = ""
            elif left and left == staged and (not attachment_ok or attachment_ok()):
                reason = self._attempt.error
                if not self._clear_input(contact, staged, attachment_ok):
                    self._attempt.draft_conflict = True
                    self._attempt.error = f"{reason}；{self._attempt.error}"
            elif left:
                self._attempt.draft_conflict = True
                self._attempt.error += "；保留未核实的草稿，请检查输入框"
            return SendStatus.FAILED
        finally:
            self._detach_input()

    def _pick_mention(self, name: str) -> bool:
        """把某个成员变成输入框里的「提及」对象。

        弹层是独立顶层窗口且没有标题，`enum_wechat_windows` 看不到它；这里按
        PID 枚举窗口、比对输入 `@` 前后的差集来定位。
        """
        prefix = self._input_text()
        pid = self._self_pid()
        before = set(enum_process_windows(pid, self.isolated_desktop))
        self._post_char("@")
        time.sleep(0.8)
        fresh = [
            hwnd
            for hwnd in enum_process_windows(pid, self.isolated_desktop)
            if hwnd not in before and hwnd != self._hwnd
        ]
        if not fresh:
            self._attempt.error = f"输入 @ 之后没有出现成员选择弹层，无法在群里 @ {name}"
            return False
        # 逐字符收窄弹层：打全名会把列表筛空、弹层直接关掉，之后再没有东西可点，
        # 所以一旦列表只剩一项就停下，用它当目标。
        item = None
        item_hwnd = 0
        for ch in name:
            self._post_char(ch)
            time.sleep(0.12)
            for _ in range(4):
                time.sleep(0.15)
                found, found_hwnd = self._mention_unique(fresh)
                if found is not None:
                    item, item_hwnd = found, found_hwnd
                    break
            if item is not None:
                break
        if item is None or (item.Name or "").strip() != name:
            self._attempt.error = f"成员选择弹层里没能选中「{name}」，本次发送已取消"
            return False

        # 弹层不激活时，投进去的鼠标消息不生效（实测点了等于没点）
        try:
            self._user32_inst().SetActiveWindow(item_hwnd)
            time.sleep(0.2)
        except Exception as e:  # noqa: BLE001
            log.debug(f"激活成员弹层失败（继续尝试点击）: {e}")

        # 选中后输入框里是一个内嵌对象（值里出现 U+FFFC），不是纯文本昵称
        for attempt in range(3):
            if not self._post_click(item, item_hwnd):
                break
            for _ in range(8):
                time.sleep(0.15)
                if self._mention_selected(name, prefix):
                    return True
            log.warning(f"第 {attempt + 1} 次点选「{name}」后输入框里还没有提及对象")

        self._attempt.error = f"成员选择弹层里点中了「{name}」但没变成提及，本次发送已取消"
        return False

    def _mention_selected(self, name: str, prefix: str = "") -> bool:
        return _has_new_mention(self._input_text(), name, prefix)

    def _mention_unique(self, hwnds):
        """弹层里恰好只剩一项时返回该项及其窗口，否则返回 (None, 0)。"""
        for hwnd in hwnds:
            items = self._mention_items(hwnd)
            if len(items) == 1:
                return items[0], hwnd
        return None, 0

    def _mention_items(self, hwnd: int):
        """弹层里所有成员项。"""
        import uiautomation as auto

        try:
            root = auto.ControlFromHandle(hwnd)
        except Exception as e:  # noqa: BLE001
            log.debug(f"读取成员弹层失败: {e}")
            return []
        if root is None:
            return []
        items = []
        for _, node in self._walk(root):
            try:
                if (node.ControlTypeName or "") == "ListItemControl":
                    items.append(node)
            except Exception:  # noqa: BLE001
                continue
        return items

    def _self_pid(self) -> int:
        try:
            user32 = self._user32_inst()
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(self._hwnd, ctypes.byref(pid))
            return int(pid.value)
        except Exception:
            return 0

    # ================================================================
    # 图片与文件
    # ================================================================

    def send_image(self, contact: str, image_path: str) -> SendOutcome:
        return self._run_send(contact, self._send_media, image_path, True)

    def send_file(self, contact: str, file_path: str) -> SendOutcome:
        """桌面微信把音频等附件作为文件卡片发送，而非语音气泡。"""
        return self._run_send(contact, self._send_media, file_path, False)

    def _clipboard_sequence(self) -> int:
        return self._user32_inst().GetClipboardSequenceNumber()

    def _send_media(self, contact: str, path: str, image: bool) -> SendStatus:
        label = "图片" if image else "文件"
        if not contact or not os.path.isfile(path):
            self._attempt.error = f"目标为空或{label}不存在"
            return SendStatus.FAILED
        name = os.path.basename(path)
        verify: Callable[[], bool] | None = None

        def attachment_ok() -> bool:
            try:
                return verify is not None and verify()
            except OSError as exc:
                log.warning("核对剪贴板失败：%s", exc)
                return False

        def stage() -> str | None:
            nonlocal verify
            if not self._focus_empty_input(contact):
                return None
            self._attempt.stage = "附件输入"
            self._release_foreground()
            if image:
                try:
                    verify = resources.enter_context(self._copy_image_to_clipboard(path))
                except (OSError, ValueError) as exc:
                    self._attempt.error = f"无法准备剪贴板图片（{type(exc).__name__}），已取消发送"
                    return None
            else:
                before = self._clipboard_sequence()
                if not self._copy_file_to_clipboard(path):
                    self._attempt.error = "文件写入剪贴板失败，已取消发送"
                    return None
                copied = self._clipboard_sequence()
                if not copied or copied == before:
                    self._attempt.error = "无法确认文件已写入剪贴板，已取消发送"
                    return None

                def verify_file():
                    return self._clipboard_sequence() == copied

                verify = verify_file

            # 重附着输入队列后再检查，不能把准备期间写入的新草稿当作空框。
            def ready():
                if not self._verify_send_target():
                    return False
                self._session_summary(contact)
                return self._draft(contact) == "" and attachment_ok()

            if not self._paste_clipboard(expect_image=image, ready=ready):
                return None
            if not attachment_ok():
                self._attempt.error = f"粘贴期间无法核实剪贴板内容，已取消发送{label}"
                return None
            self._attempt.stage = "草稿检查"
            staged = self._draft(contact)
            return staged if staged == self.IMAGE_MARK else None

        # 微信可能在点击后才读取临时图片；归属证据同样需要保留到失败清理结束。
        with ExitStack() as resources:
            return self._send_draft(
                contact,
                stage,
                _is_image_summary if image else lambda s: _is_file_summary(s, name),
                label,
                attachment_ok,
            )

    def _run_powershell(self, script: str) -> bool:
        """跑一段 PowerShell（用来写系统剪贴板），成功返回 True。

        不能用 `-WindowStyle Hidden`：Windows PowerShell 5.1 把它与 `-Command`
        内联脚本组合时会直接以 -1 退出，脚本一行都不执行——图片与文件因此静默
        发不出去。改用 CREATE_NO_WINDOW 抑制控制台窗口。
        """
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-STA",
                    "-NonInteractive",
                    "-Command",
                    "$ErrorActionPreference='Stop';" + script,
                ],
                capture_output=True,
                timeout=20,
                creationflags=self.CREATE_NO_WINDOW,
            )
        except Exception as e:
            log.error(f"调用 PowerShell 失败: {e}")
            return False
        if proc.returncode != 0:
            err = (proc.stderr or b"").decode("utf-8", "replace").strip()
            log.error(f"PowerShell 退出码 {proc.returncode}: {err[:200]}")
            return False
        return True

    def _copy_text_to_clipboard(self, text: str) -> bool:
        """把文本放进系统剪贴板的 CF_UNICODETEXT。

        与发图片、文件一样，粘贴会占用系统剪贴板。句柄交给系统后不能再释放，
        失败路径上才由本函数自己释放。
        """
        GMEM_MOVEABLE = 0x0002
        CF_UNICODETEXT = 13
        user32 = self._user32_inst()
        kernel32 = ctypes.windll.kernel32
        # HGLOBAL 与指针等宽；未声明参数类型时 ctypes 会把整数句柄按 32 位传入。
        kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
        kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalUnlock.restype = wintypes.BOOL
        kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalFree.restype = wintypes.HGLOBAL
        user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        user32.SetClipboardData.restype = wintypes.HANDLE

        data = text.encode("utf-16-le") + b"\x00\x00"
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            log.error("写剪贴板失败：GlobalAlloc 没有拿到内存")
            return False
        moved = False
        try:
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                log.error("写剪贴板失败：GlobalLock 失败")
                return False
            ctypes.memmove(ptr, data, len(data))
            kernel32.GlobalUnlock(handle)
            if not user32.OpenClipboard(None):
                log.error("写剪贴板失败：剪贴板被别的程序占着")
                return False
            try:
                user32.EmptyClipboard()
                moved = bool(user32.SetClipboardData(CF_UNICODETEXT, handle))
            finally:
                user32.CloseClipboard()
            if not moved:
                log.error("写剪贴板失败：SetClipboardData 被拒绝")
            return moved
        finally:
            if not moved:
                kernel32.GlobalFree(handle)

    def _copy_file_to_clipboard(self, path: str) -> bool:
        """把文件放进剪贴板的 CF_HDROP 格式（即「拖入文件」语义）。

        微信收到 Ctrl+V 会把它识别为附件而非文本。路径必须先转成绝对路径，
        否则拖放格式无效。
        """
        abs_path = os.path.abspath(path).replace("'", "''")
        return self._run_powershell(
            "Add-Type -AssemblyName System.Windows.Forms;"
            f"$abs = Resolve-Path -LiteralPath '{abs_path}';"
            "$col = New-Object System.Collections.Specialized.StringCollection;"
            "$col.Add($abs.Path);"
            "[System.Windows.Forms.Clipboard]::SetFileDropList($col)"
        )

    _copy_image_to_clipboard = staticmethod(image_clipboard)
