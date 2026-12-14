"""逐次验证群提及：已有前缀必须保留，新增部分必须是真实提及。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from flandora.uia_sender import UiaSender  # noqa: E402


@pytest.mark.parametrize(
    ("prefix", "current", "expected"),
    [
        ("", "@\ufffc ", True),
        ("", "@乙\u2005", True),
        ("", "@乙 提及自检", False),
        ("", "@乙\u2005 多余正文", False),
        ("\ufffc", "\ufffc", False),
        ("\ufffc", "\ufffc@乙", False),
        ("\ufffc", "\ufffc@丙\u2005", False),
        ("\ufffc", "@乙\u2005", False),
        ("\ufffc", "\ufffc\ufffc", True),
        ("\ufffc", "\ufffc@乙\u200b", True),
    ],
)
def test_mention_must_extend_the_existing_prefix(prefix, current, expected):
    sender = UiaSender.__new__(UiaSender)
    sender._input_text = lambda: current
    assert sender._mention_selected("乙", prefix) is expected
