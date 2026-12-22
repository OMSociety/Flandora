"""安装脚本、载荷布局与交付物身份。

安装脚本用 ``{#BridgeExe}`` 这类 Inno 预处理常量拼路径。这里核对常量能展开成真实
文件名、展开后的每一项都在载荷清单里且清单里没有多余项，三个 exe 的落点与发布说明
一致——打包自检与安装器因此看的是同一份事实，常量写错或漏放文件都会在这里先红。

``build-info.json`` 是交付物的身份证：这里同时钉住它的字段与 hash 覆盖范围。
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

import build
from tools import sync_version


def test_installer_sources_expand_to_the_expected_layout():
    sources = build.installer_sources()
    assert all("{" not in source for source in sources)
    assert {"Flandora.exe", "Flandora-Bridge.exe", "tools/Flandora-KeyTool.exe"} <= set(sources)


def test_installer_sources_match_the_payload_list():
    sources = build.installer_sources()
    files = {source for source in sources if not source.endswith("*")}
    dirs = {source[:-2] for source in sources if source.endswith("/*")}
    assert build.installer_manifest() == files | dirs
    required = set(build.REQUIRED_PAYLOAD)
    assert files <= required
    for name in required - files:
        assert any(name == rel or name.startswith(f"{rel}/") for rel in dirs), name
    for rel in dirs - required:
        assert any(name.startswith(f"{rel}/") for name in required), rel
    assert build.manifest_problems() == []


def test_build_info_covers_every_payload_file(tmp_path, monkeypatch):
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "Flandora-KeyTool.exe").write_bytes(b"MZ-keytool")
    (tmp_path / "Flandora.exe").write_bytes(b"MZ-manager")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "wip.md").write_text("# 计划内", encoding="utf-8")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(build, "git_state", lambda: ("a" * 40, False))

    document = build.build_info_document(tmp_path)

    assert document["version"] == build.VERSION
    assert document["commit"] == "a" * 40
    assert document["dirty"] is False
    assert set(document["files"]) == {"Flandora.exe", "tools/Flandora-KeyTool.exe", "docs/wip.md"}


def test_write_build_info_is_json_with_the_same_files(tmp_path, monkeypatch):
    (tmp_path / "Flandora.exe").write_bytes(b"MZ")
    monkeypatch.setattr(build, "git_state", lambda: ("b" * 40, True))

    path, document = build.write_build_info(tmp_path)

    assert path.name == build.BUILD_INFO_NAME
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved == document
    assert saved["dirty"] is True


def test_dirty_tree_is_refused_until_explicitly_allowed():
    assert build.dirty_build_problem("abc", False, False) is None
    assert build.dirty_build_problem("abc", True, False) is not None
    assert build.dirty_build_problem("abc", True, True) is None


@pytest.fixture
def isolated_build(tmp_path, monkeypatch):
    monkeypatch.setattr(build, "DIST", tmp_path / "dist")
    monkeypatch.setattr(build, "BUILD", tmp_path / "build")
    monkeypatch.setattr(build.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(build, "git_state", lambda: ("abc", False))
    monkeypatch.setattr(build, "ensure_webui_dist", lambda **kwargs: None)
    monkeypatch.setattr(build, "install_pyinstaller", lambda: None)
    monkeypatch.setattr(build, "find_iscc", lambda: None)
    monkeypatch.setattr(build, "EXE_SUFFIX", ".exe")

    def fake_run(cmd, cwd):
        assert "PyInstaller" in cmd
        output = Path(cmd[cmd.index("--distpath") + 1])
        assert output.is_relative_to(tmp_path) and output != build.DIST
        (output / (cmd[cmd.index("--name") + 1] + ".exe")).touch()

    def fake_ffmpeg(target):
        assert target.is_relative_to(tmp_path)
        target.mkdir()
        (target / "ffmpeg.exe").touch()

    monkeypatch.setattr(build, "run", fake_run)
    monkeypatch.setattr(build, "prepare_ffmpeg", fake_ffmpeg)
    return build.DIST / build.PKG_NAME


@pytest.mark.parametrize(
    "old,current,stash", [(0, 1, 0), (1, 0, 0), (1, 1, 0), (1, 0, 1), (0, 1, 1)]
)
def test_rebuild_never_moves_runtime_data(tmp_path, isolated_build, old, current, stash):
    payload = isolated_build
    roots = [
        (old, build.DIST / "Flandora-v0.1.0" / "data"),
        (current, payload / "data"),
        (stash, tmp_path / "flandora-payload-data-Flandora-v0.1.0"),
        (True, build.BUILD / "cache"),
    ]
    markers = []
    for enabled, path in roots:
        if enabled:
            path.mkdir(parents=True)
            marker = path / f"{len(markers)}.sentinel"
            marker.touch()
            markers.append(marker)
    for _ in range(2):
        if current or stash:
            with pytest.raises(SystemExit) as exc:
                build.main([])
            assert str(roots[2 if stash else 1][1]) in str(exc.value)
        else:
            assert build.main([]) == 0
            assert not build.verify_payload(payload)
            assert (build.DIST / f"{build.PKG_NAME}.zip").is_file()
        assert all(marker.is_file() for marker in markers)


def test_late_data_blocks_switch_and_failed_build_preserves_previous(isolated_build, monkeypatch):
    payload = isolated_build
    payload.mkdir(parents=True)
    marker = payload / "previous"
    marker.touch()

    def interrupted(stage):
        raise RuntimeError("interrupted")

    def started(stage):
        (payload / "data").mkdir()
        (payload / "data" / "late").touch()

    monkeypatch.setattr(build, "build_installer", interrupted)
    with pytest.raises(RuntimeError, match="interrupted"):
        build.main([])
    assert marker.is_file()
    monkeypatch.setattr(build, "build_installer", started)
    with pytest.raises(SystemExit, match="data"):
        build.main([])
    assert marker.is_file() and (payload / "data" / "late").is_file()


def test_publish_failure_restores_previous_outputs(isolated_build, monkeypatch):
    payload = isolated_build
    payload.mkdir(parents=True)
    (payload / "previous").touch()
    archive = build.DIST / f"{build.PKG_NAME}.zip"
    archive.touch()
    rename = Path.rename

    def blocked(path, target):
        if target == payload and path.parent.name.startswith(".build-"):
            raise PermissionError("blocked")
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", blocked)
    with pytest.raises(PermissionError, match="blocked"):
        build.main([])
    assert (payload / "previous").is_file() and archive.stat().st_size == 0


def test_installer_compiles_only_staged_payload(isolated_build, monkeypatch):
    stage = isolated_build.parent / "fake stage"
    stage.mkdir(parents=True)
    setup = stage / f"{build.PKG_NAME}-setup.exe"

    def compile_stub(cmd, cwd):
        assert f"/DStagePayloadDir={stage / build.PKG_NAME}" in cmd
        assert f"/O{stage}" in cmd
        assert cwd == build.ISS.parent
        setup.touch()

    monkeypatch.setattr(build, "find_iscc", lambda: stage / "ISCC.exe")
    monkeypatch.setattr(build, "run", compile_stub)
    assert build.build_installer(stage) == setup
    assert "#define PayloadDir StagePayloadDir" in build.ISS.read_text(encoding="utf-8")


@pytest.mark.parametrize("skip_web", [True, False])
@pytest.mark.parametrize("allow_dirty", [True, False])
@pytest.mark.parametrize("dirty", [True, False])
def test_build_entry_dirty_gate(isolated_build, monkeypatch, dirty, allow_dirty, skip_web):
    monkeypatch.setattr(build, "git_state", lambda: ("abc", dirty))

    def reached_frontend(**kwargs):
        assert kwargs["skip_web"] == skip_web
        raise SystemExit("frontend")

    monkeypatch.setattr(build, "ensure_webui_dist", reached_frontend)
    args = (["--skip-web"] if skip_web else []) + (["--allow-dirty"] if allow_dirty else [])
    with pytest.raises(SystemExit, match="未提交" if dirty and not allow_dirty else "frontend"):
        build.main(args)


def test_build_blocks_unapproved_changes_during_assembly(isolated_build, monkeypatch):
    dirty = iter([False, True])
    monkeypatch.setattr(build, "git_state", lambda: ("abc", next(dirty)))
    with pytest.raises(SystemExit, match="未提交"):
        build.main(["--skip-web"])
    assert not isolated_build.exists()


def test_vite_plugin_inputs_invalidate_frontend(tmp_path, monkeypatch):
    monkeypatch.setattr(build, "ROOT", tmp_path)
    monkeypatch.setattr(build, "PKG_SRC", tmp_path / "flandora")
    monkeypatch.setattr(build, "WEBUI_FRONTEND", tmp_path / "webui-frontend")
    monkeypatch.setattr(build, "WEBUI_DIST", tmp_path)
    (tmp_path / "index.html").touch()
    inputs = [
        tmp_path / "webui-frontend/scripts/releaseNotes.mjs",
        tmp_path / "flandora/__init__.py",
        tmp_path / "assets/icon.svg",
        tmp_path / "CHANGELOG.md",
    ]
    for path in inputs:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        os.utime(path, (100, 100))
    for mtime, path in enumerate(inputs, start=101):
        os.utime(path, (mtime, mtime))
        assert build._newest_frontend_mtime() == mtime, path
    build.ensure_webui_dist(skip_web=True)
    (tmp_path / "CHANGELOG.md").unlink()
    with pytest.raises(SystemExit, match="CHANGELOG.md"):
        build.ensure_webui_dist(skip_web=True)


@pytest.mark.parametrize("mtime", [None, 99, 100, 101])
def test_check_and_skip_web_require_fresh_output(tmp_path, monkeypatch, mtime):
    monkeypatch.setattr(build, "WEBUI_DIST", tmp_path)
    monkeypatch.setattr(build, "_newest_frontend_mtime", lambda: 100)
    monkeypatch.setattr(build, "_version_problems", lambda: [])
    monkeypatch.setattr(build, "DIST", tmp_path)
    monkeypatch.setattr(build, "payload_dir", lambda: tmp_path / build.PKG_NAME)
    if mtime is not None:
        index = tmp_path / "index.html"
        index.touch()
        os.utime(index, (mtime, mtime))
    if mtime is None or mtime < 100:
        assert build.main(["--check"]) == 1
        with pytest.raises(SystemExit):
            build.ensure_webui_dist(skip_web=True)
    else:
        assert build.main(["--check"]) == 0
        build.ensure_webui_dist(skip_web=True)


def test_version_round_trip_keeps_artifact_suffixes(tmp_path):
    for rule in sync_version.RULES:
        path = tmp_path / rule.path
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(build.ROOT / rule.path, path)
    (tmp_path / "build.py").write_text("VERSION = _read_version()\n", encoding="utf-8")
    source = tmp_path / sync_version.SOURCE_PATH
    source.parent.mkdir()
    for version in ("1.2.3-rc1", "1.2.3"):
        source.write_text(f'__version__ = "{version}"\n', encoding="utf-8")
        assert sync_version.write(str(tmp_path))
        assert sync_version.check(str(tmp_path)) == []
        assert sync_version.write(str(tmp_path)) == []
        readme = (tmp_path / "README.md").read_text(encoding="utf-8")
        for suffix in ("-setup.exe", ".zip"):
            assert f"Flandora-v{version}{suffix}" in readme


def test_payload_links_pin_only_source_references(isolated_build):
    source = (build.ROOT / "README.md").read_bytes()
    assert build.main([]) == 0
    payload = isolated_build
    assert (build.ROOT / "README.md").read_bytes() == source
    assert (payload / "docs" / "NOTICE.md").read_bytes() == (build.ROOT / "NOTICE.md").read_bytes()
    assert "(docs/NOTICE.md)" in (payload / "README.md").read_text(encoding="utf-8")
    base = "https://github.com/OMSociety/Flandora"
    sdk = (payload / "docs" / "sdk.md").read_text(encoding="utf-8")
    assert f"{base}/tree/v{build.VERSION}/sdk/python" in sdk
    assert f"{base}/blob/v{build.VERSION}/sdk/python/README.md#" in sdk
    assert "(protocol.md#" in sdk
    assert build.verify_payload(payload) == []
    (payload / "docs" / "sdk.md").write_text(
        sdk.replace(f"/v{build.VERSION}/", "/v0.0.0/"), encoding="utf-8"
    )
    assert any("源码链接版本" in p for p in build.verify_payload(payload))
    (payload / "docs" / "protocol.md").rename(payload / "docs" / "missing.md")
    assert any("protocol.md" in p for p in build.verify_payload(payload))


def test_python_packages_ship_project_license_and_notice():
    for client in ("sdk", "mcp"):
        for document in ("LICENSE", "NOTICE.md"):
            bundled = build.ROOT / client / "python" / document
            assert bundled.read_bytes() == (build.ROOT / document).read_bytes()


def test_uninstall_requires_confirmation_and_reports_residual_data():
    script = build.ISS.read_text(encoding="utf-8")
    init, step = script.split("procedure CurUninstallStepChanged")
    assert "DelTree(" not in init
    assert "MB_DEFBUTTON2, IDNO) = IDYES" in init
    assert "DeleteData := False" in init
    assert "if not UninstallSilent and DirExists(DataDir)" in init
    assert "(CurUninstallStep = usPostUninstall) and DeleteData" in step
    assert "if not DelTree(" in step and "or DirExists(DataDir)" in step
    assert "mbError" in step


def test_zip_leaves_the_user_data_out(tmp_path, monkeypatch):
    rel = tmp_path / "payload"
    (rel / "data").mkdir(parents=True)
    (rel / "data" / "wx_key.dat").write_bytes(b"secret-key")
    (rel / "Flandora.exe").write_bytes(b"MZ")
    monkeypatch.setattr(build, "DIST", tmp_path)
    zip_path = tmp_path / "payload.zip"

    build._zip_payload(rel, zip_path)

    import zipfile

    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
    assert "payload/Flandora.exe" in names
    assert not any(name.startswith("payload/data/") for name in names), names
