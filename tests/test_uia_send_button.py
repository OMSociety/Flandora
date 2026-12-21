"""模拟微信控件、剪贴板和摘要，验证各类消息只对已核实的草稿点击一次发送。"""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from flandora import uia_sender  # noqa: E402
from flandora.domain import (  # noqa: E402
    SegmentKind,
    SendMedia,
    SendMention,
    SendStatus,
    SendText,
    execute,
)
from flandora.uia_sender import UiaSender, _with_cancel_note  # noqa: E402


def test_cancel_note_follows_sentence_punctuation():
    """原因自己带句号时不能再接逗号，否则日志出现「。，」。"""
    assert _with_cancel_note("程序点不到。") == "程序点不到。本次发送已取消"
    assert _with_cancel_note("没选中") == "没选中，本次发送已取消"
    assert _with_cancel_note("") == "本次发送已取消"


class _Box:
    def __init__(self, name, value=""):
        self.Name = name
        self.Value = value

    def GetValuePattern(self):
        return self

    def SetValue(self, text):
        self.Value = text

    def SetFocus(self):
        return True


class _Button:
    ControlTypeName = "ButtonControl"
    ClassName = "mmui::XOutlineButton"
    IsEnabled = True
    IsOffscreen = False

    def __init__(self, name="发送"):
        self.Name = name


class _Chat(UiaSender):
    def _init(self):
        self.box = _Box("测试群")
        self._hwnd = 1
        self.sequence = 1
        self._foreground_gate = lambda _: True
        self._foreground_window = lambda: 0
        self._restore_foreground = lambda _: None
        self.summary = "上一条消息"
        self.clipboard = ""
        self.attempts = []
        self.buttons = [_Button()]
        self.on_lookup = lambda: None
        self.on_button = self.deliver
        self.media_summary = ""

    def _ensure_window(self):
        return True

    def _prepare_target(self, contact):
        return contact == self.box.Name

    def _attach_input(self):
        return True

    def _detach_input(self):
        pass

    def _release_foreground(self):
        pass

    def _input_box(self):
        return self.box

    def _session_cells(self):
        return [SimpleNamespace(Name=f"测试群\n{self.summary}", GetRuntimeId=lambda: (1,))]

    def _clipboard_sequence(self):
        return self.sequence

    def _pick_mention(self, name):
        self.box.Value += f"@{name}\u2005"
        return True

    def _post_char(self, ch):
        if ord(ch) <= 0xFFFF and ch != "\n":
            self.box.Value += ch

    def _copy_text_to_clipboard(self, text):
        self.clipboard = text
        return True

    def _copy_image_to_clipboard(self, path):
        self.sequence += 1
        self.clipboard = "\ufffc"
        self.media_summary = "[图片]"
        self.owned_image = True
        return nullcontext(lambda: self.owned_image)

    def _copy_file_to_clipboard(self, path):
        self.sequence += 1
        self.clipboard = "\ufffc"
        self.media_summary = f"[文件] {Path(path).name}"
        return True

    def _paste_clipboard(self, expect_image, *, ready=None):
        if ready and not ready():
            return False
        self.box.Value += self.clipboard
        return True

    def deliver(self):
        self.summary = self.media_summary or self.box.Value
        self.box.Value = ""
        return True

    def _post_key(self, vk, *mods):
        pytest.fail(f"发送消息不应依赖微信快捷键：{vk} {mods}")

    def _walk(self, root=None):
        self.on_lookup()
        for button in [_Button("发送文件"), _Button("发送表情"), *self.buttons]:
            yield 1, button

    def _click_position(self, button, target):
        return button.Name

    def _post_click_at(self, target, position):
        self.attempts.append((position, self.box.Value))
        return self.on_button()

    def send(self, kind):
        # 仅借本文件通过 isfile 判断；剪贴板替身不读取文件内容。
        if kind == "image":
            return self.send_image("测试群", __file__)
        if kind == "file":
            return self.send_file("测试群", __file__)
        if kind == "mention":
            return self.send_mention_text("测试群", ["乙"], "你好")
        assert kind == "text"
        return self.send_text("测试群", "你好")


@pytest.fixture
def chat(monkeypatch):
    monkeypatch.setattr(uia_sender.time, "sleep", lambda _: None)
    return _Chat()


@pytest.fixture
def isolated(chat):
    target = {"hwnd": chat._hwnd, "pid": 31, "start_time": 123.0}
    chat.isolated_desktop = "isolated"
    chat._managed_target = lambda desktop: target if desktop == "isolated" else None
    chat._isolated_identity = chat._identity(target)
    return chat


def _assert_batch_blocked(chat, first_action=SendText("甲")):
    first, second = execute([first_action, SendText("乙")], chat, None, "测试群")
    assert first.draft_conflict and second.status is SendStatus.REFUSED
    assert not chat.attempts
    return first.text


@pytest.mark.parametrize(
    "old,kind,expected",
    [
        ("手写稿", "image", "\ufffc"),
        ("\ufffc", "text", "你好"),
        ("@甲\u2005旧稿\ufffc", "file", "\ufffc"),
        ("\ufffc\ufffc", "mention", "@乙\u2005你好"),
    ],
)
def test_isolated_send_replaces_only_the_initial_draft(isolated, old, kind, expected):
    chat = isolated
    chat.box.Value = old
    assert chat.send(kind).status is SendStatus.SENT
    assert chat.attempts == [("发送", expected)] and chat.box.Value == ""


@pytest.mark.parametrize(
    "problem", ["missing", "unreadable", "unnamed", "unmanaged", "unbound", "unknown"]
)
def test_isolated_clear_requires_positive_identification(isolated, problem):
    chat = isolated
    chat.box.Value = "原稿"
    if problem == "missing":
        chat._session_cells = lambda: []
    elif problem == "unreadable":
        chat._session_cells = lambda: [SimpleNamespace(Name="测试群")]
    elif problem == "unnamed":
        rows = chat._session_cells()
        chat._session_cells = lambda: [*rows, SimpleNamespace(Name=None)]
    elif problem == "unmanaged":
        chat._managed_target = None
        chat._isolated_target = lambda: {"hwnd": 1, "pid": 31, "start_time": 123.0}
    elif problem == "unbound":
        chat._managed_target = lambda _: None
    else:
        chat.box.GetValuePattern = lambda: None
    chat.box.SetFocus = lambda: pytest.fail("不能聚焦未核实的旧稿")
    _assert_batch_blocked(chat)
    assert chat.box.Value == "原稿"


@pytest.mark.parametrize("change", ["window", "session", "draft", "focus", "error"])
def test_isolated_focus_cannot_authorize_another_draft(isolated, change, caplog):
    chat = isolated
    chat.box.Value = "原稿"

    def focus():
        if change == "window":
            chat._managed_target = lambda _: {"hwnd": 1, "pid": 31, "start_time": 456.0}
        elif change == "session":
            chat._session_cells = lambda: [
                SimpleNamespace(Name="测试群", GetRuntimeId=lambda: (2,))
            ]
        elif change == "draft":
            chat.box.Value = "改稿"
        elif change == "error":
            raise RuntimeError("原稿")
        return change != "focus"

    chat.box.SetFocus = focus
    chat.box.SetValue = lambda _: pytest.fail("不能写入变化后的控件")
    reason = _assert_batch_blocked(chat)
    assert "原稿" not in caplog.text + reason


@pytest.mark.parametrize("problem", ["refused", "unreadable", "unbound", "replaced"])
def test_isolated_clear_requires_confirmed_empty_target(isolated, problem):
    chat = isolated
    chat.box.Value = "旧稿"
    writes = []

    def clear(value):
        writes.append(value)
        if problem != "refused":
            chat.box.Value = value
        if problem == "unreadable":
            chat.box.GetValuePattern = lambda: None
        elif problem == "unbound":
            chat._managed_target = lambda _: None
        elif problem == "replaced":
            chat._session_cells = lambda: [
                SimpleNamespace(Name="测试群", GetRuntimeId=lambda: (2,))
            ]

    chat.box.SetValue = clear
    _assert_batch_blocked(chat)
    assert writes == [""]


def test_isolated_conflict_waits_for_an_independent_request(isolated):
    chat = isolated
    chat.box.Value = "原稿"
    chat.on_lookup = lambda: setattr(chat.box, "Value", "中途改稿")
    _assert_batch_blocked(chat)
    assert chat.box.Value == "中途改稿"
    chat.on_lookup = lambda: None
    assert chat.send("text").status is SendStatus.SENT and chat.attempts == [("发送", "你好")]


@pytest.mark.parametrize("step", ["_ensure_window", "_prepare_target", "_attach_input"])
def test_isolated_target_loss_blocks_the_batch(isolated, step):
    chat = isolated
    chat.box.Value = "保留"
    results = iter([False, True])
    setattr(chat, step, lambda *_: next(results))
    _assert_batch_blocked(chat)
    assert chat.box.Value == "保留"


def test_switch_cannot_rebind_to_another_isolated_window(isolated):
    chat = isolated
    chat.box.Value = "保留"
    chat._prepare_target = UiaSender._prepare_target.__get__(chat)
    chat._switch_contact = lambda _: True

    def lose_window():
        chat._managed_target = lambda _: None
        chat._ensure_window = lambda: pytest.fail("同一动作不能重绑另一窗口")
        return True

    chat._ensure_window = lose_window
    assert chat.send("text").status is SendStatus.FAILED
    assert chat.box.Value == "保留" and not chat.attempts


def test_isolated_batch_cannot_rebind_after_dispatch(isolated, monkeypatch):
    chat = isolated
    chat.box.Value = "甲窗口旧稿"
    target = {"current": {"hwnd": 1, "pid": 31, "start_time": 123.0}}
    next_target = {"hwnd": 2, "pid": 32, "start_time": 456.0}
    chat._managed_target = lambda _: target["current"]

    class _Window:
        def __init__(self, info):
            self.NativeWindowHandle = info["hwnd"]
            self.ProcessId = info["pid"]

        def Exists(self, timeout=0):
            return True

    windows = {
        1: _Window(target["current"]),
        2: _Window(next_target),
    }
    chat._auto = SimpleNamespace(ControlFromHandle=lambda hwnd: windows.get(hwnd))
    chat._user32_inst = lambda: SimpleNamespace(IsWindow=lambda hwnd: True)
    chat._window_state = lambda _: "chat"
    chat._join_wechat_desktop = lambda: None
    chat._ensure_accessibility = lambda: True
    chat._ensure_window = UiaSender._ensure_window.__get__(chat)
    chat._find_window = UiaSender._find_window.__get__(chat)
    monkeypatch.setattr(uia_sender, "ensure_com", lambda: None)

    other_box = _Box("测试群", "乙窗口旧稿")
    calls = []
    original_run_send = chat._run_send

    def switch_before_second_send(*args, **kwargs):
        if calls:
            target["current"] = next_target
            chat.box = other_box
        calls.append(1)
        return original_run_send(*args, **kwargs)

    chat._run_send = switch_before_second_send
    first, second = execute([SendText("第一段"), SendText("第二段")], chat, None, "测试群")

    assert first.status is SendStatus.SENT
    assert second.status is SendStatus.FAILED and second.draft_conflict
    assert chat.attempts == [("发送", "第一段")]
    assert other_box.Value == "乙窗口旧稿"


def test_failure_cleanup_rechecks_attachment_after_focus(isolated):
    chat = isolated
    chat.buttons.clear()

    def focus():
        if chat.box.Value == chat.IMAGE_MARK:
            chat.owned_image = False
        return True

    chat.box.SetFocus = focus
    _assert_batch_blocked(chat, SendMedia(SegmentKind.IMAGE, __file__))
    assert chat.box.Value == chat.IMAGE_MARK


@pytest.mark.parametrize("kind", ["text", "image", "file"])
def test_first_send_clicks_the_exact_button_once(chat, kind):
    assert chat.send(kind).status is SendStatus.SENT
    assert chat.attempts == [("发送", "你好" if kind == "text" else "\ufffc")]
    assert chat.box.Value == ""


def test_button_preserves_embedded_mentions_before_multiline_text(chat):
    def pick_object(name):
        chat.box.Value += "\ufffc"
        return True

    chat._pick_mention = pick_object
    text = "第一行\n晚安🥺"
    assert chat.send_mention_text("测试群", ["甲", "乙"], text).status is SendStatus.SENT
    assert chat.attempts == [("发送", "\ufffc\ufffc" + text)]


@pytest.mark.parametrize("text", ["第一行\n晚安🥺", ""])
def test_button_preserves_each_named_mention(chat, text):
    names = ["甲", "乙"]
    expected = "".join(f"@{name}\u2005" for name in names) + text
    assert chat.send_mention_text("测试群", names, text).status is SendStatus.SENT
    assert chat.attempts == [("发送", expected)]
    assert chat.summary == expected


@pytest.mark.parametrize("remaining", ["", "@甲\u2005"])
def test_lost_mention_cannot_be_sent_as_plain_text(chat, remaining):
    def replace_instead_of_append(expect_image):
        chat.box.Value = remaining + chat.clipboard
        return True

    chat._paste_clipboard = replace_instead_of_append
    assert (
        chat.send_mention_text("测试群", ["甲", "乙"], "第一行\n晚安🥺").status is SendStatus.FAILED
    )
    assert chat.clipboard == "第一行\n晚安🥺"
    assert not chat.attempts


@pytest.mark.parametrize(
    "kind,during",
    [("text", "paste"), ("image", "paste"), ("file", "lookup"), ("text", "after_click")],
)
def test_switching_chats_never_clears_another_draft(chat, kind, during):
    def switch(expect_image=False, **kwargs):
        chat.box = _Box("另一会话", "未发出的草稿")
        return True

    if during == "paste":
        chat._paste_clipboard = switch
    elif during == "lookup":
        chat.on_lookup = switch
    else:
        chat.on_button = switch
    text = "第一行\n第二行"
    if kind == "text":
        chat.box.SetValue = lambda _: None
        assert chat.send_text("测试群", text).status is SendStatus.FAILED
    else:
        assert chat.send(kind).status is SendStatus.FAILED
    assert len(chat.attempts) == (1 if during == "after_click" else 0)
    assert chat.box.Name == "另一会话"
    assert chat.box.Value == "未发出的草稿"


def test_wrong_target_before_input_keeps_the_draft(chat):
    chat._prepare_target = lambda _: True
    chat.box.Value = "其他会话的草稿"
    assert chat.send_text("其他目标", "新消息").status is SendStatus.FAILED
    assert chat.box.Value == "其他会话的草稿"
    assert not chat.attempts


def test_two_visible_input_boxes_cannot_select_a_target(chat):
    chat._input_box = UiaSender._input_box.__get__(chat)
    chat._chat_controls = lambda _: [chat.box, _Box("旧会话")]
    assert chat.send_text("测试群", "消息").status is SendStatus.FAILED
    assert not chat.attempts


def test_unreadable_draft_after_click_is_not_an_empty_box(chat):
    def unreadable():
        chat.summary = "新消息"
        chat.box.GetValuePattern = lambda: None
        return True

    chat.on_button = unreadable
    assert chat.send_text("测试群", "新消息").status is SendStatus.FAILED
    assert len(chat.attempts) == 1


def test_replaced_draft_blocks_click_even_in_same_chat(chat):
    chat.on_lookup = lambda: chat.box.SetValue("用户草稿")
    result = chat.send("image")
    assert result.status is SendStatus.FAILED
    assert not chat.attempts
    assert chat.box.Value == "用户草稿"
    assert "草稿检查：未发送" in result.text


@pytest.mark.parametrize("title,body", [("测试群", "通知"), ("另一会话", "通知\n周五停课")])
def test_window_verification_cannot_authorize_a_changed_draft(chat, title, body):
    def verify():
        chat.box = _Box(title, body)
        return True

    chat._verify_send_target = verify
    assert chat.send_text("测试群", "通知\n周五停课").status is SendStatus.FAILED
    assert not chat.attempts
    assert chat.box.Value == body


def test_changed_mention_prefix_blocks_append_before_paste(chat):
    def copy(text):
        chat.box.Value = "用户草稿"
        return True

    chat._copy_text_to_clipboard = copy
    chat._paste_clipboard = lambda **_: pytest.fail("不得向替换稿追加正文")
    assert chat.send_mention_text("测试群", ["甲"], "通知\n周五停课").status is SendStatus.FAILED
    assert not chat.attempts and chat.box.Value == "用户草稿"


@pytest.mark.parametrize("kind", ["text", "image", "file"])
def test_conflict_aborts_remaining_actions_and_protects_draft_in_next_batch(chat, kind):
    def replace_once():
        chat.on_lookup = lambda: None
        chat.box.Value = "用户草稿"

    chat.on_lookup = replace_once
    actions = [
        SendText("甲"),
        SendText("乙"),
        SendMedia(SegmentKind.IMAGE, __file__),
        SendMention((), "丙"),
    ]
    outcomes = execute(actions, chat, lambda _: pytest.fail("不应解析后续提及"), "测试群")
    assert [item.status for item in outcomes] == [SendStatus.FAILED] + [SendStatus.REFUSED] * 3
    assert outcomes[0].draft_conflict
    assert [item.label for item in outcomes] == ["文字", "文字", "图片", "文字+@"]
    assert all("未执行" in item.text for item in outcomes[1:])
    assert chat.send(kind).status is SendStatus.FAILED
    assert not chat.attempts and not chat.clipboard
    assert chat.box.Value == "用户草稿"
    chat.box.Value = ""
    assert chat.send("text").status is SendStatus.SENT


@pytest.mark.parametrize("clear_succeeds", [True, False])
def test_only_an_uncleared_draft_blocks_following_action_after_button_failure(chat, clear_succeeds):
    def button():
        chat._send_button = lambda: _Button()
        if not clear_succeeds:
            chat.box.SetValue = lambda _: None
        return None

    chat._send_button = button
    first, second = execute([SendText("甲"), SendText("乙")], chat, None, "测试群")
    assert first.status is SendStatus.FAILED and "按钮定位" in first.text
    assert first.draft_conflict is not clear_succeeds
    if clear_succeeds:
        assert second.status is SendStatus.SENT and chat.attempts == [("发送", "乙")]
    else:
        assert second.status is SendStatus.REFUSED and not chat.attempts
        assert chat.box.Value == "甲"


@pytest.mark.parametrize("problem", [None, "unidentified", "empty", "disconnected"])
def test_stale_preview_requires_stable_target(isolated, problem, caplog):
    chat = isolated
    if problem == "unidentified":
        chat._session_cells = lambda: [SimpleNamespace(Name="测试群\n上一条消息")]
    elif problem == "empty":
        chat.summary = ""

    def click():
        chat.box.Value = ""
        if problem == "disconnected":
            chat._managed_target = lambda _: None
        return True

    chat.on_button = click
    actions = [SendMedia(SegmentKind.IMAGE, __file__), SendText("甲")]
    first, second = execute(actions, chat, None, "测试群")
    if problem:
        assert first.status is SendStatus.FAILED
    else:
        assert first.status is second.status is SendStatus.SUBMITTED
        assert chat.attempts == [("发送", chat.IMAGE_MARK), ("发送", "甲")]
        assert not any(hasattr(r, "send_issue") for r in caplog.records)


def test_summary_visible_at_confirmation_deadline(chat, monkeypatch):
    elapsed = 0.0

    def sleep(seconds):
        nonlocal elapsed
        if chat.attempts:
            elapsed += seconds
            if elapsed >= 2.99:
                chat.summary = "你好"

    monkeypatch.setattr(uia_sender, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep))
    chat.on_button = lambda: chat.box.SetValue("") or True
    assert chat.send("text").status is SendStatus.SENT and elapsed <= 3.0
    assert chat.attempts == [("发送", "你好")]


def test_moved_button_during_bubble_scan_cancels_click(chat):
    chat.summary = "你好"

    def scan(matches):
        chat._click_position = lambda *_: (10, 20)
        return [(1,)]

    chat._matching_bubbles = scan
    result = chat.send("text")
    assert result.status is SendStatus.FAILED and not chat.attempts
    assert "按钮位置" in result.text


@pytest.mark.parametrize("mode", ["open", "switch", "cached", "no-search"])
def test_visible_names_must_be_unique_even_if_chat_already_open(chat, mode):
    chat._prepare_target = UiaSender._prepare_target.__get__(chat)
    chat._session_cells = lambda: [
        SimpleNamespace(Name="测试群\n甲"),
        SimpleNamespace(Name="测试群\n乙"),
    ]
    chat._post_click = lambda *_: pytest.fail("不应点击重名项")
    chat._search_and_select = lambda *_: pytest.fail("不应退回搜索首项")
    if mode == "switch":
        chat.box.Name = "其他群"
    if mode == "cached":
        chat._last_contact = "测试群"
    chat.search_enabled = mode != "no-search"
    result = chat.send("text")
    assert result.status is SendStatus.FAILED
    assert not chat.attempts and not chat.box.Value
    assert "同名" in result.text


@pytest.mark.parametrize("duplicate", [True, False])
def test_changed_session_list_cannot_confirm_send(chat, duplicate):
    def deliver():
        new = SimpleNamespace(Name=f"测试群\n{chat.summary}", GetRuntimeId=lambda: (2,))
        old = chat._session_cells()
        chat._session_cells = lambda: [new, *old] if duplicate else [new]
        chat.box.Value = ""
        return True

    chat.on_button = deliver
    result = chat.send("text")
    assert result.status is SendStatus.FAILED
    assert len(chat.attempts) == 1
    assert "结果不确定" in result.text


@pytest.mark.parametrize(
    "before, during_lookup, fresh, expected",
    [
        ("你 好", False, False, False),
        ("你 好", False, True, True),
        ("前一条", True, False, False),
        ("你好", True, False, False),
    ],
)
def test_equivalent_summary_requires_fresh_bubble(chat, before, during_lookup, fresh, expected):
    chat.summary = before
    visible = [(17,)]
    if during_lookup:

        def update():
            chat.summary = "你好"
            visible.append((18,))

        chat.on_lookup = update
    chat._matching_bubbles = lambda _: (
        [*visible, (19,)] if fresh and chat.attempts else visible.copy()
    )
    result = chat.send("text")
    assert result.status is (SendStatus.SENT if expected else SendStatus.FAILED)
    assert len(chat.attempts) == 1
    if not expected:
        assert "发送确认：结果不确定" in result.text


def test_unexpected_text_after_mention_is_not_a_valid_prefix(chat):
    def pick(name):
        chat.box.Value = "\ufffc意外文字"
        return True

    chat._pick_mention = pick
    assert chat.send_mention_text("测试群", ["甲"], "正文").status is SendStatus.FAILED
    assert not chat.attempts


@pytest.mark.parametrize("problem", ["missing", "ambiguous", "disabled", "offscreen"])
def test_send_requires_a_unique_usable_button(chat, problem):
    if problem == "missing":
        chat.buttons.clear()
    elif problem == "ambiguous":
        chat.buttons.append(_Button())
    elif problem == "disabled":
        chat.buttons[0].IsEnabled = False
    else:
        chat.buttons[0].IsOffscreen = True
    chat.summary = "[图片]"
    result = chat.send("image")
    assert result.status is SendStatus.FAILED
    assert not chat.attempts and chat.box.Value == ""
    assert "按钮定位：未发送" in result.text


def test_click_exception_keeps_uncertainty_on_the_sending_thread(chat, caplog):
    def interrupted():
        raise RuntimeError("测试异常详情")

    chat.on_button = interrupted
    result = chat.send("text")
    assert result.status is SendStatus.FAILED
    assert len(chat.attempts) == 1
    with ThreadPoolExecutor(max_workers=1) as worker:
        other = worker.submit(chat.send_text, "另一会话", "正文").result()
        assert other.status is SendStatus.FAILED and other.text == "会话定位：未发送"
        assert not other.draft_conflict and result.draft_conflict
    issue = "按钮点击：结果不确定，请核对会话，勿重复发送"
    assert issue in result.text
    assert [r.send_issue for r in caplog.records if hasattr(r, "send_issue")] == [
        issue,
        "会话定位：未发送",
    ]


@pytest.mark.parametrize(
    "kind,summary",
    [
        ("text", "成员：你好"),
        ("text", "你好啊"),
        ("file", "[文件] old.txt"),
        ("file", "成员: [文件]"),
        ("image", "他人：[图片]"),
    ],
)
def test_unrelated_summary_never_confirms_or_resends(chat, kind, summary, caplog):
    def unrelated():
        chat.summary = summary
        chat.box.Value = ""
        return True

    chat.on_button = unrelated
    result = chat.send(kind)
    assert result.status is SendStatus.FAILED
    assert len(chat.attempts) == 1
    assert "无法确认" in result.text
    assert "发送确认：结果不确定" in result.text
    (record,) = [r for r in caplog.records if hasattr(r, "send_issue")]
    detail = record.getMessage()
    assert "输入框=空" in detail and "气泡=无需" in detail
    assert ("摘要=带前缀匹配" in detail) == ("：" in summary or ":" in summary)
    assert not any(s in detail for s in (summary, "你好", "测试群", "old.txt"))
    assert "摘要=" not in result.text and "摘要=" not in record.send_issue


@pytest.mark.parametrize(
    "visible,confirmed", [([1, 2, 3], True), ([2, 3], True), ([3, 1, 2], False), ([3, 4], False)]
)
def test_identical_summary_needs_a_new_matching_bubble(chat, visible, confirmed, caplog):
    chat.summary = "[图片]"
    chat.box.BoundingRectangle = SimpleNamespace(left=100, right=400, top=200)

    def show(ids):
        chat.buttons = [_Button()]
        for i, identity in enumerate(ids):
            chat.buttons.append(
                SimpleNamespace(
                    ControlTypeName="ListItemControl",
                    Name="[图片]",
                    IsOffscreen=False,
                    BoundingRectangle=SimpleNamespace(
                        left=200, right=300, top=i * 20, bottom=i * 20 + 18
                    ),
                    GetRuntimeId=lambda identity=identity: [identity],
                )
            )

    show([1, 2])
    chat.on_button = lambda: show(visible) or chat.deliver()
    assert chat.send("image").status is (SendStatus.SENT if confirmed else SendStatus.FAILED)
    assert len(chat.attempts) == 1
    if not confirmed:
        assert f"摘要=匹配，气泡=2→{len(visible)}" in caplog.text


def test_switch_while_converting_button_position_aborts_before_post(chat):
    def convert(*args):
        chat.box = _Box("其他会话", "保留草稿")
        return True

    chat._hwnd = 1
    chat.buttons[0].BoundingRectangle = SimpleNamespace(left=1, right=3, top=1, bottom=3)
    chat._user32_inst = lambda: SimpleNamespace(
        ScreenToClient=convert, PostMessageW=lambda *args: chat.attempts.append(args) or True
    )
    chat._click_position = UiaSender._click_position.__get__(chat)
    chat._post_click_at = UiaSender._post_click_at.__get__(chat)
    assert chat.send("text").status is SendStatus.FAILED
    assert not chat.attempts and chat.box.Value == "保留草稿"


def test_unchanged_draft_cannot_be_confirmed_by_an_old_summary(chat):
    chat.summary = "[文件]"
    chat.on_button = lambda: True
    assert chat.send("file").status is SendStatus.FAILED
    assert len(chat.attempts) == 1


@pytest.mark.parametrize(
    "fail_at",
    ["convert", uia_sender.WM_MOUSEMOVE, uia_sender.WM_LBUTTONDOWN, uia_sender.WM_LBUTTONUP],
)
def test_failed_window_message_stops_click(chat, fail_at):
    calls = []
    chat._hwnd = 1
    chat._user32_inst = lambda: SimpleNamespace(
        ScreenToClient=lambda *_: fail_at != "convert",
        PostMessageW=lambda _, msg, *args: calls.append(msg) or msg != fail_at,
    )
    button = SimpleNamespace(BoundingRectangle=SimpleNamespace(left=1, right=3, top=1, bottom=3))
    chat._click_position = UiaSender._click_position.__get__(chat)
    chat._post_click_at = UiaSender._post_click_at.__get__(chat)
    assert not UiaSender._post_click(chat, button)
    assert (calls[-1] if calls else "convert") == fail_at


def test_changed_clipboard_cannot_send_an_unidentified_attachment(chat):
    def paste(expect_image, **kwargs):
        chat.sequence += 1
        chat.box.Value = "\ufffc"
        return True

    chat._paste_clipboard = paste
    assert chat.send("file").status is SendStatus.FAILED
    assert not chat.attempts


@pytest.mark.parametrize("owned", [True, False])
def test_image_paste_sequence_drift_requires_same_image(chat, owned):
    def paste(expect_image, **kwargs):
        chat.sequence += 1
        chat.owned_image = owned
        chat.box.Value = chat.IMAGE_MARK
        return True

    chat._paste_clipboard = paste
    assert chat.send("image").status is (SendStatus.SENT if owned else SendStatus.FAILED)
    if not owned:
        assert chat.send("text").status is SendStatus.FAILED
        assert not chat.attempts and chat.box.Value == chat.IMAGE_MARK
        return
    assert chat.attempts == [("发送", chat.IMAGE_MARK)]
    chat.media_summary = ""
    assert chat.send("text").status is SendStatus.SENT and chat.box.Value == ""


@pytest.mark.parametrize("button", [True, False])
def test_image_replaced_during_button_lookup_is_neither_sent_nor_erased(chat, button):
    if not button:
        chat.buttons.clear()
    chat.on_lookup = lambda: setattr(chat, "owned_image", False)
    assert chat.send("image").status is SendStatus.FAILED
    assert not chat.attempts and chat.box.Value == chat.IMAGE_MARK
    assert chat.send("text").status is SendStatus.FAILED and not chat.attempts


def test_new_draft_during_reattach_stops_paste(chat):
    paste = chat._paste_clipboard

    def interrupt(**kwargs):
        chat.box.Value = "保留这份草稿"
        return paste(**kwargs)

    chat._paste_clipboard = interrupt
    assert chat.send("image").status is SendStatus.FAILED
    assert not chat.attempts and chat.box.Value == "保留这份草稿"


def test_same_name_different_session_stops_before_paste(chat):
    paste = chat._paste_clipboard

    def switch(**kwargs):
        chat._session_cells = lambda: [
            SimpleNamespace(Name="测试群\n同名", GetRuntimeId=lambda: (2,))
        ]
        return paste(**kwargs)

    chat._paste_clipboard = switch
    assert chat.send("image").status is SendStatus.FAILED
    assert not chat.attempts and not chat.box.Value
