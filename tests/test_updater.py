"""updater 的离线测试：网络与文件系统都用假的，不触网。"""

import hashlib
import io
import json
import os
import zipfile
from pathlib import Path

import pytest

from flandora import update_check, updater

# 体积校验的下限是 1 MiB，占位文件必须真的够大，否则 extract() 会按「不完整」拒绝
_FAKE_EXE = b"MZ" + b"\0" * (updater.MIN_EXE_BYTES - 2)


class FakeResponse(io.BytesIO):
    def __init__(self, body: bytes, length: int | None = None):
        super().__init__(body)
        self.headers = {"Content-Length": str(length if length is not None else len(body))}


def _make_zip(path, entries: dict, root: str = "Flandora-v1.2.0"):
    with zipfile.ZipFile(path, "w") as archive:
        for name, body in entries.items():
            archive.writestr(f"{root}/{name}" if root else name, body)
    return str(path)


def test_install_mode_and_app_dir_point_at_repo():
    assert updater.install_mode() == "source"
    assert os.path.isfile(os.path.join(updater.app_dir(), "run_bridge.py"))


def _assets(monkeypatch, zip_name, digest):
    monkeypatch.setattr(update_check, "latest_tag", lambda timeout: "v1.3.0")
    root = "/OMSociety/Flandora/releases/download/v1.3.0/"
    rows = [
        ("other.zip", "sha256:" + "cc" * 32),
        (zip_name, digest),
        ("setup.exe", "sha256:" + "dd" * 32),
    ]
    page = "".join(
        f'<li class="Box-row"><a href="{root}{name}">file</a><span>{sha}</span></li>'
        for name, sha in rows
    )

    def fetch(url, timeout):
        assert url == "https://github.com/OMSociety/Flandora/releases/expanded_assets/v1.3.0"
        return page.encode()

    monkeypatch.setattr(updater, "_fetch", fetch)


def test_latest_release_matches_zip_and_its_own_digest(monkeypatch):
    _assets(monkeypatch, "Flandora-v1.3.0.zip", "sha256:" + "ab" * 32)
    info = updater.latest_release()
    assert info["version"] == "1.3.0" and info["tag"] == "v1.3.0"
    assert (
        info["asset"]
        == "https://github.com/OMSociety/Flandora/releases/download/v1.3.0/Flandora-v1.3.0.zip"
    )
    assert info["sha256"] == "ab" * 32


@pytest.mark.parametrize(
    "name,digest",
    [
        ("Flandora-v1.3.1.zip", "sha256:" + "ab" * 32),
        ("Flandora-v1.3.0.zip", ""),
        ("Flandora-v1.3.0.zip", "sha256:" + "ff" * 33),
    ],
)
def test_release_rejects_wrong_zip_or_missing_digest(monkeypatch, name, digest):
    _assets(monkeypatch, name, digest)
    with pytest.raises(updater.UpdateError):
        updater.latest_release()


def test_download_writes_file_and_reports_progress(monkeypatch, tmp_path):
    body = b"x" * 300_000
    monkeypatch.setattr(updater, "_opener", lambda request, timeout: FakeResponse(body))
    seen = []
    dest = str(tmp_path / "pkg.zip")
    updater.download(
        "https://example.invalid/pkg.zip",
        dest,
        progress=lambda got, total: seen.append((got, total)),
        expected_sha256=hashlib.sha256(body).hexdigest(),
    )
    assert os.path.isfile(dest)
    assert not os.path.exists(dest + ".part")
    with open(dest, "rb") as fh:
        assert fh.read() == body
    assert 0 < seen[0][0] < len(body) and seen[-1] == (len(body), len(body))


def test_download_requires_digest_before_connecting(monkeypatch, tmp_path):
    monkeypatch.setattr(updater, "_opener", lambda *a, **kw: pytest.fail("不应发起网络请求"))
    with pytest.raises(updater.UpdateError, match="SHA-256"):
        updater.download("https://example.invalid/pkg.zip", str(tmp_path / "pkg.zip"))


def test_download_wraps_network_errors(monkeypatch, tmp_path):
    def boom(request, timeout):
        raise OSError("connection reset")

    monkeypatch.setattr(updater, "_opener", boom)
    with pytest.raises(updater.UpdateError, match="下载失败"):
        updater.download(
            "https://example.invalid/pkg.zip", str(tmp_path / "pkg.zip"), expected_sha256="ab" * 32
        )
    assert not os.path.exists(str(tmp_path / "pkg.zip.part"))


@pytest.mark.parametrize(
    "body,length,error", [(b"", 0, "0 字节"), (b"abc", 4, "长度"), (b"abc", 3, "SHA-256 不一致")]
)
def test_bad_download_preserves_existing_package(monkeypatch, tmp_path, body, length, error):
    monkeypatch.setattr(updater, "_opener", lambda request, timeout: FakeResponse(body, length))
    dest = tmp_path / "pkg.zip"
    dest.write_bytes(b"previous")
    with pytest.raises(updater.UpdateError, match=error):
        updater.download("https://example.invalid/pkg.zip", str(dest), expected_sha256="00" * 32)
    assert dest.read_bytes() == b"previous"
    assert not (tmp_path / "pkg.zip.part").exists()


def test_safe_members_rejects_escaping_paths(tmp_path):
    path = _make_zip(tmp_path / "bad.zip", {"../evil.exe": b"x"})
    with zipfile.ZipFile(path) as archive:
        with pytest.raises(updater.UpdateError, match="越界路径"):
            updater.safe_members(archive)


def test_extract_finds_payload_root_and_rejects_junk(tmp_path):
    good = _make_zip(tmp_path / "good.zip", {"Flandora-Bridge.exe": _FAKE_EXE})
    root = updater.extract(good, str(tmp_path / "out"))
    assert os.path.isfile(os.path.join(root, "Flandora-Bridge.exe"))

    junk = _make_zip(tmp_path / "junk.zip", {"readme.txt": b"hello"})
    with pytest.raises(updater.UpdateError, match="没有找到 Flandora-Bridge.exe"):
        updater.extract(junk, str(tmp_path / "junk-out"))

    tiny = _make_zip(tmp_path / "tiny.zip", {"Flandora-Bridge.exe": b"MZ"})
    with pytest.raises(updater.UpdateError, match="不完整"):
        updater.extract(tiny, str(tmp_path / "tiny-out"))

    broken = tmp_path / "broken.zip"
    broken.write_bytes(b"not a zip at all")
    with pytest.raises(updater.UpdateError, match="不是有效的 zip"):
        updater.extract(str(broken), str(tmp_path / "broken-out"))


@pytest.fixture
def staged(monkeypatch, tmp_path):
    monkeypatch.setattr(updater.config, "data_dir", lambda: str(tmp_path))
    archive = _make_zip(tmp_path / "Flandora-v1.4.0.zip", {"Flandora-Bridge.exe": _FAKE_EXE})
    digest = hashlib.sha256(Path(archive).read_bytes()).hexdigest()
    info = updater.stage(archive, "1.4.0", digest)
    assert os.path.isdir(info["staging"])
    assert updater.pending() == info
    assert info["version"] == "1.4.0" and info["sha256"] == digest
    return info


def test_stage_pending_and_clear(staged):
    updater.clear_pending()
    assert updater.pending() is None


def test_stage_requires_verified_digest(monkeypatch, tmp_path):
    monkeypatch.setattr(updater.config, "data_dir", lambda: str(tmp_path))
    archive = _make_zip(tmp_path / "Flandora-v1.4.0.zip", {"Flandora-Bridge.exe": _FAKE_EXE})
    with pytest.raises(updater.UpdateError, match="缺少有效"):
        updater.stage(archive, "1.4.0", "")
    with pytest.raises(updater.UpdateError, match="不一致"):
        updater.stage(archive, "1.4.0", "00" * 32)


@pytest.mark.parametrize("missing", ["sha256", "staging"])
def test_pending_requires_digest_and_existing_staging(staged, tmp_path, missing):
    if missing == "sha256":
        del staged["sha256"]
    else:
        staged["staging"] = str(tmp_path / "gone")
    Path(updater.pending_file()).write_text(json.dumps(staged), encoding="utf-8")
    assert updater.pending() is None


def test_pending_survives_broken_json(monkeypatch, tmp_path):
    monkeypatch.setattr(updater.config, "data_dir", lambda: str(tmp_path))
    Path(updater.pending_file()).write_text("{not json", encoding="utf-8")
    assert updater.pending() is None


@pytest.mark.parametrize("target", ["app", "C:\\a'b\"c$d`e"])
def test_swap_script_encodes_paths_token_port_and_rollback(monkeypatch, tmp_path, target):
    monkeypatch.setattr(updater.config, "data_dir", lambda: str(tmp_path))
    target = str(tmp_path / target)
    info = {
        "version": "1.4.0",
        "staging": str(tmp_path / "staging"),
        "archive": str(tmp_path / "Flandora-v1.4.0.zip"),
        "sha256": "ab" * 32,
        "app_dir": target,
    }
    script = updater.swap_script(info, token="abc123", port=5123, grace=41)
    first, body = script.split("\r\n", 1)
    encoded = first.split("ConvertFrom-Json '", 1)[1].rsplit("'", 1)[0].replace("''", "'")
    params = json.loads(encoded)
    assert params["target"] == target
    assert params["staging"] == str(tmp_path / "staging")
    assert params["sha256"] == "ab" * 32
    assert (params["token"], params["port"], params["grace"]) == ("abc123", 5123, 41)
    assert body.startswith("$ErrorActionPreference = 'Stop'\r\n")
    assert "Wait-Process" in script and "Start-Process" in script
    assert "回滚" in script
    assert "Start-Process -FilePath explorer.exe" in body
    assert "Write-Result 'success'" in body and "Verify-Files $target $old" in body
    assert "Write-Result 'restarting'" in body and "ready-$($job.token)" in body
    path = Path(updater.write_swap_script(info, token="abc123"))
    assert path.name == "apply-1.4.0-abc123.ps1"
    raw = path.read_bytes()
    # PowerShell 5.1 认 BOM；换行只该有一个 CR（写盘时不能再翻译一次）
    assert raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\r\n" not in raw
    assert raw.count(b"\r\n") >= 5


def test_result_reader_accepts_only_known_schema(monkeypatch, tmp_path):
    monkeypatch.setattr(updater.config, "data_dir", lambda: str(tmp_path))
    path = updater.result_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(
            {"phase": "success", "version": "1.4.0", "token": "abc", "pid": 123, "message": "完成"},
            fh,
        )
    assert updater.read_result() == {
        "phase": "success",
        "version": "1.4.0",
        "token": "abc",
        "pid": 123,
        "message": "完成",
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"phase": "success", "version": "1.4.0", "token": "../bad", "pid": 0}, fh)
    assert updater.read_result() is None


def test_can_write_app_dir_leaves_no_probe(monkeypatch, tmp_path):
    monkeypatch.setattr(updater, "app_dir", lambda: str(tmp_path))
    assert updater.can_write_app_dir() is True
    assert not list(tmp_path.iterdir())


def test_max_download_size_guard(monkeypatch, tmp_path):
    monkeypatch.setattr(updater, "MAX_DOWNLOAD_BYTES", 10)
    monkeypatch.setattr(updater, "_opener", lambda request, timeout: FakeResponse(b"y" * 4096))
    with pytest.raises(updater.UpdateError, match="512 MB"):
        updater.download(
            "https://example.invalid/pkg.zip", str(tmp_path / "pkg.zip"), expected_sha256="ab" * 32
        )
    assert not os.path.exists(str(tmp_path / "pkg.zip"))
