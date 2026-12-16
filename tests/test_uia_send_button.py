"""模拟微信控件、剪贴板和摘要，验证各类消息只对已核实的草稿点击一次发送。"""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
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
        return True

    def _copy_file_to_clipboard(self, path):
        self.sequence += 1
        self.clipboard = "\ufffc"
        self.media_summary = f"[文件] {Path(path).name}"
        return True

    def _paste_clipboard(self, expect_image):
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
        return self.send_text("测试群", "你好")


@pytest.fixture
def chat(monkeypatch):
    monkeypatch.setattr(uia_sender.time, "sleep", lambda _: None)
    return _Chat()


@pytest.mark.parametrize("kind", ["text", "image", "file"])
def test_first_send_clicks_the_exact_button_once(chat, kind):
    assert chat.send(kind)
    assert chat.attempts == [("发送", "你好" if kind == "text" else "\ufffc")]
    assert chat.box.Value == ""


def test_button_preserves_embedded_mentions_before_multiline_text(chat):
    def pick_object(name):
        chat.box.Value += "\ufffc"
        return True

    chat._pick_mention = pick_object
    text = "第一行\n晚安🥺"
    assert chat._send_text_impl("测试群", text, names=("甲", "乙"))
    assert chat.attempts == [("发送", "\ufffc\ufffc" + text)]


@pytest.mark.parametrize("text", ["第一行\n晚安🥺", ""])
def test_button_preserves_each_named_mention(chat, text):
    names = ("甲", "乙")
    expected = "".join(f"@{name}\u2005" for name in names) + text
    assert chat._send_text_impl("测试群", text, names=names)
    assert chat.attempts == [("发送", expected)]
    assert chat.summary == expected


@pytest.mark.parametrize("remaining", ["", "@甲\u2005"])
def test_lost_mention_cannot_be_sent_as_plain_text(chat, remaining):
    def replace_instead_of_append(expect_image):
        chat.box.Value = remaining + chat.clipboard
        return True

    chat._paste_clipboard = replace_instead_of_append
    assert not chat._send_text_impl("测试群", "第一行\n晚安🥺", names=("甲", "乙"))
    assert chat.clipboard == "第一行\n晚安🥺"
    assert not chat.attempts


@pytest.mark.parametrize(
    "kind,during",
    [("text", "paste"), ("image", "paste"), ("file", "lookup"), ("text", "after_click")],
)
def test_switching_chats_never_clears_another_draft(chat, kind, during):
    def switch(expect_image=False):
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
        assert not chat._send_text_impl("测试群", text)
    else:
        assert not chat.send(kind)
    assert len(chat.attempts) == (1 if during == "after_click" else 0)
    assert chat.box.Name == "另一会话"
    assert chat.box.Value == "未发出的草稿"


def test_wrong_target_before_input_keeps_the_draft(chat):
    chat._prepare_target = lambda _: True
    chat.box.Value = "其他会话的草稿"
    assert not chat._send_text_impl("其他目标", "新消息")
    assert chat.box.Value == "其他会话的草稿"
    assert not chat.attempts


def test_two_visible_input_boxes_cannot_select_a_target(chat):
    chat._input_box = UiaSender._input_box.__get__(chat)
    chat._chat_controls = lambda _: [chat.box, _Box("旧会话")]
    assert not chat._send_text_impl("测试群", "消息")
    assert not chat.attempts


def test_unreadable_draft_after_click_is_not_an_empty_box(chat):
    def unreadable():
        chat.summary = "新消息"
        chat.box.GetValuePattern = lambda: None
        return True

    chat.on_button = unreadable
    assert not chat._send_text_impl("测试群", "新消息")
    assert len(chat.attempts) == 1


def test_replaced_draft_blocks_click_even_in_same_chat(chat):
    chat.on_lookup = lambda: chat.box.SetValue("用户草稿")
    assert not chat.send("image")
    assert not chat.attempts
    assert chat.box.Value == "用户草稿"
    assert "草稿检查：未发送" in chat.last_error()


@pytest.mark.parametrize("title,body", [("测试群", "通知"), ("另一会话", "通知\n周五停课")])
def test_window_verification_cannot_authorize_a_changed_draft(chat, title, body):
    def verify():
        chat.box = _Box(title, body)
        return True

    chat._verify_send_target = verify
    assert not chat.send_text("测试群", "通知\n周五停课")
    assert not chat.attempts
    assert chat.box.Value == body


def test_changed_mention_prefix_blocks_append_before_paste(chat):
    def copy(text):
        chat.box.Value = "用户草稿"
        return True

    chat._copy_text_to_clipboard = copy
    chat._paste_clipboard = lambda **_: pytest.fail("不得向替换稿追加正文")
    assert not chat.send_mention_text("测试群", ["甲"], "通知\n周五停课")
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
    assert not chat.send(kind)
    assert not chat.attempts and not chat.clipboard
    assert chat.box.Value == "用户草稿"
    chat.box.Value = ""
    assert chat.send("text")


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


@pytest.mark.parametrize("failure", ["甲", "乙"])
def test_unconfirmed_click_does_not_repeat_or_erase_other_results(chat, failure):
    def deliver():
        if chat.box.Value == failure:
            chat.box.Value = ""
            return True
        return chat.deliver()

    chat.on_button = deliver
    outcomes = execute([SendText("甲"), SendText("乙")], chat, None, "测试群")
    assert chat.attempts == [("发送", "甲"), ("发送", "乙")]
    for text, outcome in zip(("甲", "乙"), outcomes, strict=True):
        if text == failure:
            assert outcome.status is SendStatus.FAILED and "结果不确定" in outcome.text
        else:
            assert outcome.status is SendStatus.SENT and outcome.text == text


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
    assert not chat.send("text")
    assert not chat.attempts and not chat.box.Value
    assert "同名" in chat.last_error()


@pytest.mark.parametrize("duplicate", [True, False])
def test_changed_session_list_cannot_confirm_send(chat, duplicate):
    def deliver():
        new = SimpleNamespace(Name="测试群\n你好", GetRuntimeId=lambda: (2,))
        old = chat._session_cells()
        chat._session_cells = lambda: [new, *old] if duplicate else [new]
        chat.box.Value = ""
        return True

    chat.on_button = deliver
    assert not chat.send("text")
    assert len(chat.attempts) == 1
    assert "结果不确定" in chat.last_error()


@pytest.mark.parametrize(
    "before, fresh, expected",
    [
        ("你 好", False, False),
        ("你 好", True, True),
        ("你好", False, False),
        ("前一条", False, True),
    ],
)
def test_equivalent_summary_requires_fresh_bubble(chat, before, fresh, expected):
    chat.summary = before
    chat._matching_bubbles = lambda _: [(17,), (18,)] if fresh and chat.attempts else [(17,)]
    assert chat.send("text") is expected
    assert len(chat.attempts) == 1


def test_unexpected_text_after_mention_is_not_a_valid_prefix(chat):
    def pick(name):
        chat.box.Value = "\ufffc意外文字"
        return True

    chat._pick_mention = pick
    assert not chat._send_text_impl("测试群", "正文", ("甲",))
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
    assert not chat.send("image")
    assert not chat.attempts
    assert "按钮定位：未发送" in chat.last_error()


def test_click_exception_keeps_uncertainty_on_the_sending_thread(chat, caplog):
    def interrupted():
        raise RuntimeError("测试异常详情")

    chat.on_button = interrupted
    assert not chat.send("text")
    assert len(chat.attempts) == 1
    with ThreadPoolExecutor(max_workers=1) as worker:
        assert not worker.submit(chat.send_text, "另一会话", "正文").result()
        assert worker.submit(chat.last_error).result() == "会话定位：未发送"
    issue = "按钮点击：结果不确定，请核对会话，勿重复发送"
    assert issue in chat.last_error()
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
def test_unrelated_summary_never_confirms_or_resends(chat, kind, summary):
    def unrelated():
        chat.summary = summary
        chat.box.Value = ""
        return True

    chat.on_button = unrelated
    assert not chat.send(kind)
    assert len(chat.attempts) == 1
    assert "无法确认" in chat.last_error()
    assert "发送确认：结果不确定" in chat.last_error()


@pytest.mark.parametrize(
    "visible,confirmed", [([1, 2, 3], True), ([2, 3], True), ([3, 1, 2], False), ([3, 4], False)]
)
def test_identical_summary_needs_a_new_matching_bubble(chat, visible, confirmed):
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
    assert chat.send("image") is confirmed
    assert len(chat.attempts) == 1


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
    assert not chat.send("text")
    assert not chat.attempts and chat.box.Value == "保留草稿"


def test_unchanged_draft_cannot_be_confirmed_by_an_old_summary(chat):
    chat.summary = "[文件]"
    chat.on_button = lambda: True
    assert not chat.send("file")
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
    def paste(expect_image):
        chat.sequence += 1
        chat.box.Value = "\ufffc"
        return True

    chat._paste_clipboard = paste
    assert not chat.send("file")
    assert not chat.attempts
