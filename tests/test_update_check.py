"""正式发布页识别、版本比较和后台静默查新。"""

from unittest.mock import Mock

import pytest

from flandora import update_check
from flandora.runtime import RUNTIME


@pytest.mark.parametrize(
    "candidate,current,want",
    [
        ("v1.10.0", "1.9.0", True),
        ("1.2.3", "1.2.3", False),
        ("1.2.2", "1.2.3", False),
        ("1.2.4-beta.1", "1.2.3", False),
        ("1.2.4", "", False),
    ],
)
def test_is_newer(candidate, current, want):
    assert update_check.is_newer(candidate, current) is want


@pytest.mark.parametrize(
    "target",
    [
        TimeoutError(),
        "https://github.com/OMSociety/Flandora/releases/tag/v9.9.9-rc.1",
        "https://github.com/other/Flandora/releases/tag/v9.9.9",
        f"https://github.com/OMSociety/Flandora/releases/tag/v{update_check.__version__}",
    ],
)
def test_check_suppresses_offline_invalid_or_current_release(monkeypatch, target):
    opener = Mock(side_effect=target) if isinstance(target, Exception) else _redirect(target)
    monkeypatch.setattr(update_check, "_opener", opener)
    assert update_check.check() is None


def _redirect(target):
    from unittest.mock import MagicMock

    opener = MagicMock()
    opener.return_value.__enter__.return_value.geturl.return_value = target
    return opener


def test_check_async_writes_same_version_for_dashboard_and_settings(monkeypatch):
    url = "https://github.com/OMSociety/Flandora/releases/tag/v9.9.9"
    monkeypatch.setattr(update_check, "_opener", _redirect(url))
    monkeypatch.setattr(RUNTIME, "update_available", None)
    update_check.check_async().join(timeout=5)
    assert RUNTIME.update_available == {
        "latest": "9.9.9",
        "version": "9.9.9",
        "current": update_check.__version__,
        "url": url,
    }
