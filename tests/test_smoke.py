"""发布前验收：载荷身份与自启命令的文件核验。

自启状态用替身提供，文件使用临时目录；测试只检查报告，不执行命令或访问注册表。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

from flandora import autostart

REPO_ROOT = Path(__file__).resolve().parent.parent
for entry in (REPO_ROOT, REPO_ROOT / "manager", REPO_ROOT / "tools"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

import smoke  # noqa: E402


def _payload(tmp_path: Path) -> Path:
    (tmp_path / "tools").mkdir(parents=True, exist_ok=True)
    (tmp_path / "Flandora.exe").write_bytes(b"MZ-manager")
    (tmp_path / "tools" / "Flandora-KeyTool.exe").write_bytes(b"MZ-keytool")
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / "config.json").write_text("{}", encoding="utf-8")
    return tmp_path


def _write_info(payload: Path, commit: str, files: dict[str, str], dirty: bool = False) -> None:
    (payload / "build-info.json").write_text(
        json.dumps(
            {"version": "1.0.0", "commit": commit, "dirty": dirty, "files": files},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_payload_files_skip_the_identity_file_and_writable_data(tmp_path):
    payload = _payload(tmp_path)
    (payload / "build-info.json").write_text("{}", encoding="utf-8")

    files = smoke.payload_files(payload)

    assert set(files) == {"Flandora.exe", "tools/Flandora-KeyTool.exe"}
    assert files["Flandora.exe"] == hashlib.sha256(b"MZ-manager").hexdigest()


def test_identity_passes_when_commit_and_hashes_match(tmp_path):
    payload = _payload(tmp_path)
    _write_info(payload, "c" * 40, smoke.payload_files(payload))

    assert smoke.identity_problems(payload, "c" * 40) == []


def test_identity_reports_a_foreign_commit_and_changed_file(tmp_path):
    payload = _payload(tmp_path)
    _write_info(payload, "c" * 40, smoke.payload_files(payload))
    (payload / "Flandora.exe").write_bytes(b"MZ-tampered")

    problems = smoke.identity_problems(payload, "d" * 40)

    assert any("与当前 HEAD" in problem for problem in problems)
    assert any("sha256 与记录不一致" in problem for problem in problems)


def test_identity_reports_a_missing_identity_file(tmp_path):
    payload = _payload(tmp_path)

    problems = smoke.identity_problems(payload, "c" * 40)

    assert problems and "build-info.json" in problems[0]


def test_identity_flags_a_dirty_build(tmp_path):
    payload = _payload(tmp_path)
    _write_info(payload, "c" * 40, smoke.payload_files(payload), dirty=True)

    problems = smoke.identity_problems(payload, "c" * 40)

    assert any("dirty" in problem for problem in problems)


@pytest.fixture
def autostart_status(monkeypatch):
    status = {"enabled": True, "command": "", "reason": ""}
    monkeypatch.setattr(autostart, "status", lambda: status)
    return status


@pytest.mark.parametrize("quoted", [False, True])
def test_autostart_accepts_a_direct_executable(tmp_path, autostart_status, quoted):
    exe = tmp_path / "Flandora.exe"
    exe.touch()
    autostart_status["command"] = f'"{exe}"' if quoted else str(exe)

    lines, problems = smoke.autostart_report()

    assert problems == []
    assert f"指向：{autostart_status['command']}" in lines


def test_autostart_accepts_a_quoted_executable_with_spaces(tmp_path, autostart_status):
    exe = tmp_path / "Program Files" / "Flandora.exe"
    exe.parent.mkdir()
    exe.touch()
    autostart_status["command"] = f'  "{exe}"  '

    assert smoke.autostart_report()[1] == []


@pytest.mark.parametrize("missing", [None, "python", "script", "both"])
def test_autostart_checks_interpreter_and_script(tmp_path, autostart_status, missing):
    python = tmp_path / "Python 313" / "pythonw.exe"
    script = tmp_path / "Flandora source" / "manager" / "main.py"
    for path, label in ((python, "python"), (script, "script")):
        path.parent.mkdir(parents=True, exist_ok=True)
        if missing not in (label, "both"):
            path.touch()
    autostart_status["command"] = f'"{python}" "{script}"'

    lines, problems = smoke.autostart_report()

    expected = [
        f"自启项指向的文件不存在：{path}"
        for path, label in ((python, "python"), (script, "script"))
        if missing in (label, "both")
    ]
    assert problems == expected
    assert f"指向：{autostart_status['command']}" in lines


@pytest.mark.parametrize("directory", [False, True])
def test_autostart_requires_an_executable_file(tmp_path, autostart_status, directory):
    exe = tmp_path / "Flandora.exe"
    if directory:
        exe.mkdir()
    autostart_status["command"] = f'"{exe}"'

    assert smoke.autostart_report()[1] == [f"自启项指向的文件不存在：{exe}"]


def test_autostart_does_not_check_disabled_command(tmp_path, autostart_status):
    autostart_status.update(enabled=False, command=f'"{tmp_path / "missing.exe"}"', reason="未配置")

    lines, problems = smoke.autostart_report()

    assert problems == []
    assert "自启项：未设置" in lines
    assert "说明：未配置" in lines


@pytest.mark.parametrize(
    "command",
    [" ", '"unterminated.exe', '""', '"app.exe" --flag', '"python.exe" "main.py" "extra"'],
)
def test_autostart_reports_unrecognised_command(autostart_status, command):
    autostart_status["command"] = command

    assert smoke.autostart_report()[1] == [f"自启项命令格式无法识别：{command}"]
