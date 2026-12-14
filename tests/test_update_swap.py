"""在真实 Windows PowerShell 下替换临时载荷；进程和端口均为隔离替身。"""

import hashlib
import json
import os
import subprocess
import zipfile

import pytest

from flandora.update_swap import render_swap

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 5.1")


def _payload(root, version, doc):
    files = {}
    for name in ["Flandora.exe", "Flandora-Bridge.exe", f"docs/{doc}.md"]:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(version.encode())
        files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    (root / "build-info.json").write_text(json.dumps(dict(version=version, files=files)))
    return {name: (root / name).read_bytes() for name in [*files, "build-info.json"]}


# 用局部函数覆盖所有进程调用。误选同名前缀目录会让错误窗口通过就绪检查。
_STUBS = r"""
function Wait-Process { param($Id, $Timeout, $ErrorAction) }
function Get-Process {
    param($Name, $Id, $ErrorAction)
    if ($Id) { if ($case -eq 'timeout') { return $Id }; return }
    if ($script:started) {
        [pscustomobject]@{Path=$manager; Id=11}
        $path = if ($case -eq 'wrong-app') { "$target-other\Flandora-Bridge.exe" } else { $bridge }
        [pscustomobject]@{Path=$path; Id=12}
    }
}
function Stop-Process { process { $script:started = $false } }
function Get-NetTCPConnection {
    param($LocalPort, $State, $ErrorAction)
    if ($case -ne 'no-panel' -and $LocalPort -eq 4950 -and $State -eq 'Listen') {
        [pscustomobject]@{OwningProcess=12}
    }
}
function Start-Process {
    param($FilePath, $ArgumentList)
    if ($FilePath -ne 'explorer.exe' -or $env:PYINSTALLER_RESET_ENVIRONMENT -ne '1') { throw 'launch' }
    $script:started = $true
    [IO.File]::AppendAllText("$updates/launches", [IO.File]::ReadAllText($manager))
}
if ($case -eq 'locked') {
    $hold = [IO.File]::Open("$($job.target)/docs/old.md", 'Open', 'Read', 'None')
}
"""


@pytest.mark.parametrize(
    "case,phase,launches",
    [
        ("normal", "success", "2"),
        ("timeout", "failed", ""),
        ("locked", "failed", "1"),
        ("bad-archive", "failed", ""),
        ("tampered-staging", "success", "2"),
        ("failed-success-write", "failed", "2"),
        ("wrong-app", "rolled_back", "21"),
        ("no-panel", "rolled_back", "21"),
    ],
)
def test_swap_transaction(tmp_path, case, phase, launches):
    root = tmp_path / "程序 [$] '"
    updates = root / "data/updates"
    staging, backup = updates / "stage", updates / "backup"
    old = _payload(root, "1", "old")
    new = _payload(staging, "2", "new")
    for name in ("unins000.exe", "data/config.json", "docs/notes.txt"):
        (root / name).write_bytes(b"user")
    pending = updates / "pending.json"
    pending.write_text("{}")
    archive = updates / "Flandora-v2.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in new:
            zf.write(staging / name, name)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if case == "tampered-staging":
        (staging / "Flandora.exe").write_bytes(b"tampered")
    if case == "bad-archive":
        with open(archive, "ab") as fh:
            fh.write(b"tampered")
    script = render_swap(
        target=str(root),
        staging=str(staging),
        archive=str(archive),
        sha256=digest,
        backup=str(backup),
        updates=str(updates),
        version="2",
        pid=111,
        token="fake",
        port=4950,
        grace=2,
    )
    params, body = script.split("\r\n", 1)
    path = updates / "swap.ps1"
    injected = "if ($case -eq 'failed-success-write') { throw '模拟结果写入失败' }\r\n    "
    success = "Write-Result 'success' '更新完成，新版面板已就绪'"
    assert body.count(success) == 1
    body = body.replace(success, injected + success)
    path.write_text(
        f"{params}\n$case = '{case}'\n{_STUBS}\n{body}", encoding="utf-8-sig", newline=""
    )
    run = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(path),
        ],
        cwd=tmp_path,
        capture_output=True,
        timeout=20,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    result = json.loads((updates / "result.json").read_bytes())
    assert result["phase"] == phase, (result, run.stderr)
    if case != "bad-archive":
        assert result["pid"] == int((updates / "ready-fake").read_text())
    installed = case in {"normal", "tampered-staging", "failed-success-write"}
    assert (run.returncode == 0) == (phase == "success")
    assert (not pending.exists()) == installed
    history = updates / "launches"
    assert (history.read_text() if history.exists() else "") == launches
    if case == "locked":
        assert "old.md" in result["message"]
    if case == "failed-success-write":
        assert "新版已启动" in result["message"]
    expected = new if installed else old
    for name in old.keys() | new.keys():
        path = root / name
        assert (path.read_bytes() if path.exists() else None) == expected.get(name)
    for name in ("unins000.exe", "data/config.json", "docs/notes.txt"):
        assert (root / name).read_bytes() == b"user"
    if installed:
        for name, data in old.items():
            assert (backup / name).read_bytes() == data


def test_swap_rejects_digest_mismatch_before_handoff(tmp_path):
    updates = tmp_path / "data/updates"
    staging = updates / "stage"
    new = _payload(staging, "2", "new")
    archive = updates / "Flandora-v2.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in new:
            zf.write(staging / name, name)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.write_bytes(archive.read_bytes() + b"tampered")
    script = render_swap(
        target=str(tmp_path),
        staging=str(staging),
        archive=str(archive),
        sha256=digest,
        backup=str(updates / "backup"),
        updates=str(updates),
        version="2",
        pid=111,
        token="fake",
        port=4950,
        grace=2,
    )
    path = updates / "bad-archive.ps1"
    path.write_text(script, encoding="utf-8-sig", newline="")
    run = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(path)],
        capture_output=True,
        timeout=15,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    result = json.loads((updates / "result.json").read_bytes())
    assert run.returncode != 0
    assert result["phase"] == "failed"
    assert "SHA-256 不一致" in result["message"]
    assert not (updates / "ready-fake").exists()
    assert not (updates / "launches").exists()
