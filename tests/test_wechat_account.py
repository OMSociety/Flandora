"""微信数据根目录的定位：系统「文档」与微信自己记的存储位置两个来源。"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from flandora import wechat_account  # noqa: E402


def _make_root(base: str) -> str:
    """在 base 下造一个像样的微信数据根目录，返回它的路径。"""
    root = os.path.join(base, "xwechat_files")
    login = os.path.join(root, "all_users", "login", "wxid_abcd1234")
    os.makedirs(login)
    with open(os.path.join(login, "key_info.db"), "wb") as handle:
        handle.write(b"marker")
    os.makedirs(os.path.join(root, "wxid_abcd1234_4055"))
    return root


def _write_wechat_setting(
    appdata: str, value: str, name: str = "51a1fffea11325a1e4104c6b3de47af7.ini"
):
    directory = os.path.join(appdata, "Tencent", "xwechat", "config")
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, name), "w", encoding="utf-8", newline="\n") as handle:
        handle.write(value + "\n")


@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    """把系统文档、用户主目录与 %APPDATA% 都隔离到本用例。"""
    documents = tmp_path / "documents"
    documents.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    appdata = tmp_path / "appdata"
    appdata.mkdir()
    monkeypatch.setattr(wechat_account, "_documents_dir", lambda: str(documents))

    def fake_expanduser(path):
        assert path == "~"
        return str(home)

    def confined(operation):
        def call(path):
            assert Path(path).is_relative_to(tmp_path), path
            return operation(path)

        return call

    filesystem = Mock(wraps=os)
    filesystem.path.expanduser.side_effect = fake_expanduser
    filesystem.listdir.side_effect = confined(os.listdir)
    filesystem.stat.side_effect = confined(os.stat)
    filesystem.path.isdir.side_effect = confined(os.path.isdir)
    filesystem.path.isfile.side_effect = confined(os.path.isfile)
    filesystem.path.getmtime.side_effect = confined(os.path.getmtime)
    monkeypatch.setattr(wechat_account, "os", filesystem)
    monkeypatch.setenv("APPDATA", str(appdata))
    return documents, appdata


def test_default_root_prefers_documents(sandbox):
    documents, appdata = sandbox
    _make_root(str(documents))
    _make_root(str(appdata / "elsewhere"))
    _write_wechat_setting(str(appdata), str(appdata / "elsewhere"))

    assert wechat_account.default_root() == os.path.join(str(documents), "xwechat_files")


@pytest.mark.parametrize("old_subdir", ["", "all_users/login", "all_users/login/old"])
def test_default_root_uses_wechat_setting_when_documents_is_empty(sandbox, old_subdir):
    documents, appdata = sandbox
    (documents / "xwechat_files" / old_subdir).mkdir(parents=True)
    elsewhere = appdata / "Tencent Files"
    elsewhere.mkdir()
    _make_root(str(elsewhere))
    _write_wechat_setting(str(appdata), str(elsewhere))

    assert wechat_account.default_root() == os.path.join(str(elsewhere), "xwechat_files")
    assert wechat_account.current_account().data_dir == str(
        elsewhere / "xwechat_files" / "wxid_abcd1234_4055"
    )


def test_default_root_uses_home_candidate_when_system_documents_is_empty(sandbox):
    documents, _appdata = sandbox
    (documents / "xwechat_files").mkdir()
    home_documents = documents.parent / "home" / "Documents"
    home_documents.mkdir(parents=True)
    expected = _make_root(str(home_documents))

    assert wechat_account.default_root() == expected


def test_default_root_handles_an_absent_home_candidate(sandbox):
    documents, appdata = sandbox
    expected = _make_root(str(appdata / "elsewhere"))
    _write_wechat_setting(str(appdata), str(appdata / "elsewhere"))

    assert wechat_account.candidate_roots()[1] == str(
        documents.parent / "home" / "Documents" / "xwechat_files"
    )
    assert wechat_account.default_root() == expected


def test_default_root_does_not_treat_an_unreadable_candidate_as_empty(sandbox, monkeypatch, caplog):
    documents, appdata = sandbox
    first = documents / "xwechat_files"
    first.mkdir()
    _make_root(str(appdata / "elsewhere"))
    _write_wechat_setting(str(appdata), str(appdata / "elsewhere"))
    real_listdir = wechat_account.os.listdir

    def fake_listdir(path):
        if Path(path).is_relative_to(first):
            raise PermissionError("synthetic unreadable candidate")
        return real_listdir(path)

    monkeypatch.setattr(wechat_account.os, "listdir", fake_listdir)
    assert wechat_account.default_root() == str(first)
    assert "无法读取" in caplog.text


def test_explicit_root_wins_over_automatic_candidates(sandbox):
    documents, appdata = sandbox
    _make_root(str(documents))
    elsewhere = appdata / "Tencent Files"
    elsewhere.mkdir()
    explicit = _make_root(str(elsewhere))
    _write_wechat_setting(str(appdata), str(elsewhere))

    accounts = wechat_account.list_accounts(explicit)

    assert [account.login_dir for account in accounts] == [
        os.path.join(explicit, "all_users", "login", "wxid_abcd1234")
    ]
    assert wechat_account.current_account(explicit) == accounts[0]
    assert wechat_account.current_account(str(appdata / "empty")) is None


def test_default_root_ignores_settings_that_point_nowhere(sandbox):
    documents, appdata = sandbox
    _write_wechat_setting(str(appdata), str(appdata / "gone"))

    assert wechat_account.default_root() == os.path.join(str(documents), "xwechat_files")


def test_accounts_are_listed_from_the_configured_root(sandbox):
    documents, appdata = sandbox
    elsewhere = appdata / "Tencent Files"
    elsewhere.mkdir()
    _make_root(str(elsewhere))
    _write_wechat_setting(str(appdata), str(elsewhere))

    accounts = wechat_account.list_accounts()

    assert [account.wxid for account in accounts] == ["wxid_abcd1234"]
    assert accounts[0].data_dir == os.path.join(
        str(elsewhere), "xwechat_files", "wxid_abcd1234_4055"
    )


def main() -> int:
    raise SystemExit(pytest.main([__file__, "-q"]))


if __name__ == "__main__":
    main()
