"""清空只作用于指定会话、已核对过的草稿，成功必须能回读。"""

import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from flandora.uia_sender import UiaSender, _Attempt  # noqa: E402


@pytest.fixture
def field():
    sender = UiaSender.__new__(UiaSender)
    sender._attempt = _Attempt()
    sender.isolated_desktop = ""
    box = Mock(Name="目标", Value="草稿")
    box.GetValuePattern.return_value = box
    box.SetValue.side_effect = lambda value: setattr(box, "Value", value)
    sender._input_box = lambda: box
    return sender, box


@pytest.mark.parametrize("initial", ["", "草稿"])
def test_clear_verified_draft(field, initial):
    sender, box = field
    box.Value = initial
    assert sender._clear_input("目标", initial)
    box.SetFocus.assert_called_once()
    assert box.SetValue.call_count == bool(initial)
    assert box.Value == ""


@pytest.mark.parametrize("attr,change", [("Name", "另一会话"), ("Value", "新草稿")])
def test_change_during_focus_aborts_clear(field, attr, change):
    sender, box = field
    box.SetFocus.side_effect = lambda: setattr(box, attr, change)
    assert not sender._clear_input("目标", "草稿")
    box.SetValue.assert_not_called()


@pytest.mark.parametrize("failure", ["refused", "unreadable"])
def test_failed_or_unconfirmed_clear_reports_reason(field, failure):
    sender, box = field
    if failure == "refused":
        box.SetValue.side_effect = RuntimeError("控件拒绝置空")
    else:
        box.SetValue.side_effect = lambda _: setattr(box, "Value", None)
    assert not sender._clear_input("目标", "草稿")
    assert "清不掉" in sender._attempt.error
