"""用隔离控件和剪贴板验证整段写入、富文本追加、回读校验与句柄释放。"""

import ctypes
import logging
import os
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from ctypes_fakes import FakeDll

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from flandora import uia_sender  # noqa: E402
from flandora.uia_sender import (  # noqa: E402
    WM_CHAR,
    UiaSender,
    has_non_bmp,
    utf16_units,
)

CF_UNICODETEXT = 13
CLIPBOARD_HANDLE = 0x1_0000_0008 if ctypes.sizeof(ctypes.c_void_p) == 8 else 8


class _User32:
    def __init__(self):
        self.posted = []

    def PostMessageW(self, hwnd, msg, wparam, lparam):
        self.posted.append((hwnd, msg, wparam, lparam))
        return 1


class _TypingUser32(_User32):
    """把投递的码元拼成输入框内容，模拟真实窗口只认 16 位码元的行为。"""

    def __init__(self, state):
        super().__init__()
        self.state = state

    def PostMessageW(self, hwnd, msg, wparam, lparam):
        super().PostMessageW(hwnd, msg, wparam, lparam)
        if msg != WM_CHAR:
            return 1
        # 真实窗口从 wParam 里只取低 16 位，超出部分被丢掉
        units = self.state["text"] + chr(wparam & 0xFFFF)
        try:
            self.state["text"] = units.encode("utf-16", "surrogatepass").decode("utf-16")
        except UnicodeDecodeError:
            self.state["text"] = units
        return 1


class _FakeKernel32:
    def __init__(self):
        self.blocks = {}
        self.freed = []

    def GlobalAlloc(self, flags, size):
        self.blocks[CLIPBOARD_HANDLE] = ctypes.create_string_buffer(size)
        return CLIPBOARD_HANDLE

    def GlobalLock(self, handle):
        return ctypes.addressof(self.blocks[handle])

    def GlobalUnlock(self, handle):
        return 1

    def GlobalFree(self, handle):
        self.freed.append(handle)
        return 0


class _FakeClipboardUser32:
    def __init__(self, open_ok=True, accept=True):
        self.data = {}
        self.open_ok = open_ok
        self.accept = accept
        self.closed = 0

    def OpenClipboard(self, hwnd):
        return 1 if self.open_ok else 0

    def EmptyClipboard(self):
        self.data.clear()
        return 1

    def SetClipboardData(self, fmt, handle):
        if not self.accept:
            return 0
        self.data[fmt] = handle
        return handle

    def CloseClipboard(self):
        self.closed += 1
        return 1


def _sender(user32=None):
    sender = UiaSender.__new__(UiaSender)
    sender._hwnd = 7
    sender._last_error = ""
    sender._fg_before = 0
    sender._attached = False
    sender.isolated_desktop = ""  # 默认走「同桌面」那套（隔离桌面的行为单独测）
    target = user32 if user32 is not None else _User32()
    sender._user32_inst = lambda: FakeDll(target)
    return sender


def _install_clipboard(monkeypatch, user32, kernel32):
    # 回调接收指针宽度的句柄，调用端由发送器声明参数类型。直接调用 Python
    # 方法不会经过 ctypes 的整数转换，因而检不出 64 位句柄溢出。
    dll = FakeDll(kernel32)
    for name in ("GlobalLock", "GlobalUnlock", "GlobalFree"):
        callback = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p)(getattr(kernel32, name))
        setattr(dll, name, ctypes.cast(callback, ctypes.CFUNCTYPE(ctypes.c_int)))
    monkeypatch.setattr(
        uia_sender.ctypes,
        "windll",
        SimpleNamespace(user32=FakeDll(user32), kernel32=dll),
    )


# ---------------------------------------------------------------- 拆分规则


def test_bmp_chars_are_single_units():
    assert utf16_units("a") == (ord("a"),)
    assert utf16_units("中") == (0x4E2D,)
    assert utf16_units("\u2005") == (0x2005,)


def test_astral_char_splits_into_a_surrogate_pair():
    assert utf16_units("🥺") == (0xD83E, 0xDD7A)
    assert utf16_units("😀") == (0xD83D, 0xDE00)


def test_has_non_bmp_flags_only_astral_chars():
    assert has_non_bmp("晚安🥺") is True
    assert has_non_bmp("晚安，好梦～") is False
    assert has_non_bmp("") is False


def test_post_char_posts_one_message_per_unit():
    user32 = _User32()
    _sender(user32)._post_char("🥺")
    assert [p[2] for p in user32.posted] == [0xD83E, 0xDD7A]
    assert {p[1] for p in user32.posted} == {WM_CHAR}


def test_post_char_without_a_window_posts_nothing():
    user32 = _User32()
    sender = _sender(user32)
    sender._hwnd = 0
    sender._post_char("🥺")
    assert user32.posted == []


# ---------------------------------------------------------------- 通路选择


@pytest.fixture
def draft(monkeypatch):
    monkeypatch.setattr(uia_sender.time, "sleep", lambda *_: None)
    state = {"text": ""}
    user32 = _TypingUser32(state)
    sender = _sender(user32)

    class Box:
        Name = "测试群"

        def SetFocus(self):
            return True

        def GetValuePattern(self):
            return self

        def replace_text(self, text):
            state["text"] = text

        @property
        def Value(self):
            return state["text"].replace("[旺柴]", "\ufffc")

    def pick(name):
        state["text"] += "\ufffc\u2005"
        return True

    def paste(expect_image):
        assert not expect_image
        state["text"] += sender._copy_text_to_clipboard.call_args.args[0]
        return True

    box = Box()
    box.SetValue = Mock(side_effect=box.replace_text)
    sender._input_box = lambda: box
    sender._release_foreground = lambda: None
    sender._pick_mention = pick
    sender._copy_text_to_clipboard = Mock(return_value=True)
    sender._paste_clipboard = Mock(side_effect=paste)
    return sender, box, user32.posted


@pytest.mark.parametrize("text", ["晚安", "长文" * 500, "第一行\n第二行[旺柴]", "晚安🥺"])
def test_empty_draft_uses_one_set_value_without_pasting(draft, text):
    sender, box, posted = draft
    assert sender._stage_text("测试群", text, ()) == text.replace("[旺柴]", "\ufffc")
    box.SetValue.assert_called_once_with(text)
    assert not posted
    sender._copy_text_to_clipboard.assert_not_called()
    sender._paste_clipboard.assert_not_called()


@pytest.mark.parametrize("result", ["partial", "complete", "unreadable", "other_chat"])
def test_set_value_error_never_appends_to_an_uncertain_or_nonempty_draft(draft, result):
    sender, box, posted = draft

    def write_then_fail(text):
        if result == "unreadable":
            box.GetValuePattern = Mock(side_effect=RuntimeError("读不到输入框"))
        elif result == "other_chat":
            box.Name = "其他群"
        else:
            box.replace_text(text if result == "complete" else text[:1])
        raise RuntimeError("写入后调用异常")

    box.SetValue.side_effect = write_then_fail
    expected = "晚安🥺" if result == "complete" else None
    assert sender._stage_text("测试群", "晚安🥺", ()) == expected
    box.SetValue.assert_called_once_with("晚安🥺")
    assert not posted
    sender._copy_text_to_clipboard.assert_not_called()
    sender._paste_clipboard.assert_not_called()


@pytest.mark.parametrize(
    ("names", "text", "paste"),
    [
        ((), "晚安[旺柴]", False),
        ((), "文" * 300, True),
        (("小明",), "字" * 59 + "[旺柴]", False),  # 共 63 字，回读时表情码缩成单个对象
        (("小明",), "字" * 64, True),
        (("小明",), "晚安🥺", True),
        (("小明",), "甲\n乙[旺柴]", True),
        (("小明",), "甲\r乙", True),
    ],
)
def test_rejected_write_or_mention_appends_only_the_body(draft, names, text, paste):
    sender, box, posted = draft
    box.SetValue.side_effect = RuntimeError("拒写")
    expected = "\ufffc\u2005" * len(names) + text.replace("[旺柴]", "\ufffc")
    assert sender._stage_text("测试群", text, names) == expected
    if names:
        box.SetValue.assert_not_called()
    else:
        box.SetValue.assert_called_once_with(text)
    if paste:
        assert not posted
        sender._copy_text_to_clipboard.assert_called_once_with(text)
        sender._paste_clipboard.assert_called_once_with(expect_image=False)
    else:
        assert [msg[2] for msg in posted] == list(map(ord, text))
        sender._copy_text_to_clipboard.assert_not_called()
        sender._paste_clipboard.assert_not_called()


def test_mismatch_window_points_at_the_first_difference():
    info = uia_sender.mismatch_window("0123456789", "01234X6789")
    assert "第 5 个字起不同" in info
    assert "'0123456789'" in info and "'01234X6789'" in info
    assert "长度 10/10" in info


def test_mismatch_window_handles_a_missing_tail():
    info = uia_sender.mismatch_window("abcdef\n", "abcdef")
    assert "第 6 个字起不同" in info
    assert "长度 7/6" in info


def test_isolated_desktop_never_touches_the_foreground(caplog):
    """隔离桌面里只有微信一个窗口、没人看：不还前台，也不报警。"""
    sender = _sender()
    sender.isolated_desktop = "FlandoraSandbox"
    sender._fg_before = 424242
    sender._raise_window = lambda hwnd: pytest.fail("隔离桌面模式不该再动前台")
    sender._foreground_window = lambda: 999
    with caplog.at_level(logging.WARNING, logger="flandora"):
        sender._release_foreground()
    assert not [r for r in caplog.records if "前台没有还给原窗口" in r.getMessage()]


def test_a_failed_foreground_restore_is_reported_once(caplog):
    """一次发送里每步投递后都调还前台，失败只报一条，且带上目标窗口的线索。"""
    sender = _sender()
    sender._fg_before = 424242
    sender._raise_window = lambda hwnd: False
    sender._foreground_window = lambda: 999
    sender._hwnd_alive = lambda hwnd: True
    sender._hwnd_class = lambda hwnd: "FakeWindowClass"
    with caplog.at_level(logging.WARNING, logger="flandora"):
        sender._release_foreground()
        sender._release_foreground()
    lines = [r.getMessage() for r in caplog.records if "前台没有还给原窗口" in r.getMessage()]
    assert len(lines) == 1
    assert "424242" in lines[0] and "FakeWindowClass" in lines[0] and "还在" in lines[0]
    assert sender._fg_before == 0


def test_foreground_restore_says_when_the_target_is_gone(caplog):
    """目标窗口已经不在时，日志要说明是「已不存在」而不是含糊的失败。"""
    sender = _sender()
    sender._fg_before = 424242
    sender._raise_window = lambda hwnd: False
    sender._foreground_window = lambda: 999
    sender._hwnd_alive = lambda hwnd: False
    sender._hwnd_class = lambda hwnd: ""
    with caplog.at_level(logging.WARNING, logger="flandora"):
        sender._release_foreground()
    line = next(r.getMessage() for r in caplog.records if "前台没有还给原窗口" in r.getMessage())
    assert "已不存在" in line and "类名 取不到" in line


# ---------------------------------------------------------------- 粘贴


@pytest.mark.parametrize("failure", ["copy", "paste", "missing_body", "missing_prefix"])
def test_mention_rejects_failed_paste_or_incomplete_readback(draft, failure):
    sender, box, posted = draft
    if failure == "copy":
        sender._copy_text_to_clipboard.return_value = False
    elif failure == "paste":
        sender._paste_clipboard.side_effect = lambda expect_image: False
    elif failure == "missing_body":
        sender._paste_clipboard.side_effect = lambda expect_image: True
    else:
        sender._paste_clipboard.side_effect = lambda expect_image: (
            box.replace_text("晚安🥺") or True
        )
    assert sender._stage_text("测试群", "晚安🥺", ("小明",)) is None
    box.SetValue.assert_not_called()
    sender._copy_text_to_clipboard.assert_called_once_with("晚安🥺")
    assert sender._paste_clipboard.call_count == (0 if failure == "copy" else 1)
    assert not posted


# ---------------------------------------------------------------- 剪贴板


class _PasteUser32(_User32):
    """记录粘贴动作的先后顺序：先附着输入队列，再置键态，最后投 Ctrl+V。"""

    def __init__(self):
        super().__init__()
        self.calls = []

    def GetWindowThreadProcessId(self, hwnd, pid):
        return 4242

    def AttachThreadInput(self, tid_me, tid_wx, attach):
        self.calls.append("attach" if attach else "detach")
        return 1

    def SetActiveWindow(self, hwnd):
        self.calls.append("active")
        return hwnd

    def SetKeyboardState(self, state):
        self.calls.append("keys")

    def PostMessageW(self, hwnd, msg, wparam, lparam):
        self.calls.append(("post", msg, wparam))
        return 1


def test_paste_clipboard_reattaches_attach_before_posting_ctrl_v(monkeypatch):
    user32 = _PasteUser32()
    sender = _sender(user32)
    sender._input_text = lambda: uia_sender.UiaSender.IMAGE_MARK
    monkeypatch.setattr(uia_sender.time, "sleep", lambda *_: None)
    assert sender._paste_clipboard(expect_image=True) is True
    assert user32.calls.index("attach") < user32.calls.index("keys")
    posts = [c for c in user32.calls if isinstance(c, tuple)]
    assert posts[0] == ("post", uia_sender.WM_KEYDOWN, uia_sender.VK_CONTROL)
    assert posts[1] == ("post", uia_sender.WM_KEYDOWN, uia_sender.VK_V)


def test_copy_text_to_clipboard_writes_utf16(monkeypatch):
    user32 = _FakeClipboardUser32()
    kernel32 = _FakeKernel32()
    _install_clipboard(monkeypatch, user32, kernel32)
    text = "晚安🥺A"
    assert _sender(user32)._copy_text_to_clipboard(text) is True
    assert kernel32.blocks[user32.data[CF_UNICODETEXT]].raw == (text + "\0").encode("utf-16-le")
    assert kernel32.freed == [], "交给系统的句柄不能再释放"
    assert user32.closed == 1


@pytest.mark.parametrize(
    ("failure", "closed"),
    [({"open_ok": False}, 0), ({"accept": False}, 1)],
    ids=["busy", "rejected"],
)
def test_failed_clipboard_write_releases_handle(monkeypatch, failure, closed):
    user32 = _FakeClipboardUser32(**failure)
    kernel32 = _FakeKernel32()
    _install_clipboard(monkeypatch, user32, kernel32)
    assert _sender(user32)._copy_text_to_clipboard("晚安🥺") is False
    assert kernel32.freed == [CLIPBOARD_HANDLE]
    assert user32.closed == closed


# ---------------------------------------------------------------- 搜索框


def test_search_typing_reuses_the_same_posting(monkeypatch):
    """搜索框输联系人名走同一个投递函数（非 BMP 字符微信收不下，未走粘贴）。"""
    monkeypatch.setattr(uia_sender.time, "sleep", lambda *_: None)
    state = {"text": ""}
    sender = _sender(_TypingUser32(state))
    sender._search_input = lambda: object()
    sender._post_click = lambda *a, **k: True
    sender._open_first_search_hit = lambda contact: False
    sender._leave_search = lambda: None
    assert sender._search_and_select("群聊测试") is False  # 没打开成功，但字符已投递
    assert state["text"] == "群聊测试"


# ------------------------------------------------------ 内容检查（PIL 对象 repr）


def test_pil_repr_is_rejected_before_touching_the_window(monkeypatch):
    """正文里夹着 PIL 对象的 repr 时直接拒发：这种内容不该发，也没必要去碰窗口。"""
    sender = _sender()
    touched = []
    monkeypatch.setattr(sender, "_ensure_window", lambda: touched.append(1) or True)
    assert sender._send_text_impl("张三", "<PIL.Image.Image image mode=RGB size=8x8>") is False
    assert "PIL" in sender._last_error
    assert touched == []


def test_pillow_discussion_is_not_rejected(monkeypatch):
    """讨论 Pillow 的正常正文不算 repr 残留，不能因为「含 PIL.」就发不出去。"""
    sender = _sender()
    sender._lock = threading.Lock()
    monkeypatch.setattr(sender, "_ensure_window", lambda: False)
    assert sender._send_text_impl("张三", "PIL.Image.open 很好用") is False
    assert sender._last_error == ""  # 没发出去是窗口不可用，与正文内容无关


def test_send_failure_replaces_stale_error(monkeypatch):
    sender = _sender()
    sender._last_error = "上一次的旧原因"
    monkeypatch.setattr(sender, "_foreground_gate", lambda contact: False)
    assert sender.send_file("张三", "不存在.txt") is False
    assert "前台占用" in sender._last_error, sender._last_error

    sender._foreground_gate = lambda contact: True
    sender._send_lock = threading.Lock()
    sender._lock = threading.Lock()
    sender._fg_before = 0
    monkeypatch.setattr(sender, "_foreground_window", lambda: 0)
    monkeypatch.setattr(sender, "_restore_foreground", lambda hwnd: None)

    def boom(contact, path, image):
        raise RuntimeError("窗口没了")

    monkeypatch.setattr(sender, "_send_media", boom)
    monkeypatch.setattr(sender, "_invalidate_window", lambda: None)
    assert sender.send_image("张三", "不存在.png") is False
    assert "窗口没了" in sender._last_error, sender._last_error


def test_image_path_with_a_quote_survives_powershell(monkeypatch):
    """文件名里有单引号时，PowerShell 单引号字符串要按 '' 转义，否则脚本语法就断了。"""
    sender = _sender()
    seen = {}
    monkeypatch.setattr(
        sender, "_run_powershell", lambda script: seen.setdefault("script", script) or True
    )
    sender._copy_image_to_clipboard(os.path.join("C:\\tmp", "it's.png"))
    script = seen["script"]
    assert "it''s.png" in script, script
    assert "it's.png" not in script, script


def test_emoji_codes_may_read_back_as_object_marks():
    want = "你说「说起来[旺柴]」，[不存在表情]结束"
    assert uia_sender.staged_text_matches(want, want)
    assert uia_sender.staged_text_matches(want, "你说「说起来\ufffc」，[不存在表情]结束")
    assert uia_sender.staged_text_matches(want, "你说「说起来\ufffc」，\ufffc结束")
    assert not uia_sender.staged_text_matches(want, "你说「说起来\ufffc」，结束")
    assert not uia_sender.staged_text_matches("纯文字", "纯\ufffc字")
