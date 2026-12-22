# -*- coding: utf-8 -*-
"""Flandora 一键打包脚本

打包三个组件：
  - Flandora-Bridge.exe     来自 run_bridge.py（flandora 包的入口）
  - Flandora.exe            来自 manager/main.py（托盘管理器，用户双击的那一个）
  - tools/Flandora-KeyTool.exe  来自 tools/keytool.py（唯一带 frida 的 exe）

前两个是运行必需；取钥器只在首次取钥与换号时用，收进 tools/ 子目录，既不
抢根目录的入口，也不让 frida 的几十 MB 拖进主程序。

产物：
  dist/Flandora-v<版本>.zip              portable 包
  dist/Flandora-v<版本>-setup.exe        安装程序（需要 Inno Setup）

版本号只从 ``flandora/__init__.py`` 的 ``__version__`` 读；安装脚本的版本宏由
``tools/sync_version.py`` 写进 ``installer/version.iss``。用法：

    python build.py              打包（前端产物比源码旧时自动重建；要求工作区干净）
    python build.py --skip-web   仅复用不比源码旧的前端产物
    python build.py --allow-dirty 工作区有未提交改动时也打包（build-info.json 标 dirty）
    python build.py --check      只校验不打包（版本、随包资源、前端产物、安装脚本清单）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

ROOT = Path(__file__).resolve().parent
PKG_SRC = ROOT / "flandora"
MANAGER_SRC = ROOT / "manager"
TOOLS_SRC = ROOT / "tools"
WEBUI_SRC = PKG_SRC / "webui"
WEBUI_FRONTEND = ROOT / "webui-frontend"
WEBUI_DIST = WEBUI_SRC / "dist"
DOCS_SRC = ROOT / "docs"
DIST = ROOT / "dist"
BUILD = ROOT / "build"
PYTHON = Path(sys.executable)
ISS = ROOT / "installer" / "Flandora.iss"
VERSION_ISS = ROOT / "installer" / "version.iss"
ICON = ROOT / "assets" / "icon.ico"


def _read_version() -> str:
    """从包内读版本号：发布版本的唯一来源（见 ``tools/sync_version.py``）。"""
    source = PKG_SRC / "__init__.py"
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as e:
        raise SystemExit(f"读不到版本来源 {source}：{e}") from e
    match = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if match is None:
        raise SystemExit(f'{source} 里没有 __version__ = "…"')
    return match.group(1)


VERSION = _read_version()
PKG_NAME = f"Flandora-v{VERSION}"

# 随包打进主 exe 的资源：(源路径, exe 内的目录)。--check 与打包共用这张表，
# 所以「声明了却没打进去」和「打进去却没声明」都会被看见。
BRIDGE_DATA: tuple[tuple[Path, str], ...] = (
    (PKG_SRC / "config.example.json", "."),
    (WEBUI_DIST, "flandora/webui/dist"),
)

# 载荷（dist/Flandora-v<版本>）里必须有的条目。这份清单就是安装器实际铺到
# 用户机器上的东西；主 exe 内嵌的 config.example.json 与前端产物不在这里——它们
# 随 exe 分发，往载荷里再放一份没有消费方，只会让 zip 变大。
BUILD_INFO_NAME = "build-info.json"
REQUIRED_PAYLOAD = (
    "Flandora.exe",
    "Flandora-Bridge.exe",
    "tools/Flandora-KeyTool.exe",
    "tools/ffmpeg/ffmpeg.exe",
    "README.md",
    "LICENSE",
    "docs",
    BUILD_INFO_NAME,
)

# 表情解码用的 FFmpeg：官方 FFmpeg 项目的 LGPL 共享构建（FFmpeg-Builds 的 autobuild），
# 钉住具体构建与 zip 的 sha256，打包时下载一次、缓存进 build/，之后离线复用。
FFMPEG_BUILD = "autobuild-2026-11-30-12-45"
FFMPEG_ARCHIVE = "ffmpeg-n8.1.3-1018-g945159fc5b-win64-lgpl-shared-8.1.zip"
FFMPEG_URL = f"https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/{FFMPEG_BUILD}/{FFMPEG_ARCHIVE}"
FFMPEG_SHA256 = "ee25bbe9f737686b2184ff119cada3f3db3371e73d9a5839c63feaee84537d4e"
# 共享构建里跑解码与 PNG 输出要的那几件：主程序、库与许可说明
FFMPEG_FILES = (
    "bin/ffmpeg.exe",
    "bin/avcodec-62.dll",
    "bin/avdevice-62.dll",
    "bin/avfilter-11.dll",
    "bin/avformat-62.dll",
    "bin/avutil-60.dll",
    "bin/swresample-6.dll",
    "bin/swscale-9.dll",
    "LICENSE.txt",
)
FFMPEG_TARGET = ROOT / "tools" / "ffmpeg"

# pip 走清华源，国内直连 PyPI 常常超时
PIP_MIRROR = "https://pypi.tuna.tsinghua.edu.cn/simple"

EXE_BRIDGE = "Flandora-Bridge"
EXE_MANAGER = "Flandora"
EXE_KEYTOOL = "Flandora-KeyTool"

EXE_SUFFIX = ".exe" if sys.platform == "win32" else ""


def step(msg: str) -> None:
    print(f"\n=== {msg} ===", flush=True)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _download(url: str, target: Path) -> None:
    import urllib.request

    partial = target.with_suffix(target.suffix + ".part")
    with urllib.request.urlopen(url, timeout=120) as response, partial.open("wb") as out:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            if total:
                print(f"\r  {done / 1048576:.1f} / {total / 1048576:.1f} MB", end="", flush=True)
    print()
    partial.replace(target)


def prepare_ffmpeg(target: Path) -> None:
    """把官方 LGPL 共享构建的 FFmpeg 放到 tools/ffmpeg（源码运行与载荷共用）。

    压缩包缓存在 build/ffmpeg，命中就不必再下载；每次都核 sha256，换版本时改
    常量即可，坏包不会静默进发布物。
    """
    step("准备 FFmpeg（LGPL 共享构建）")
    cache_dir = BUILD / "ffmpeg"
    cache_dir.mkdir(parents=True, exist_ok=True)
    archive = cache_dir / FFMPEG_ARCHIVE
    if archive.is_file() and _sha256(archive) == FFMPEG_SHA256:
        print(f"  用已缓存的 {archive.name}")
    else:
        archive.unlink(missing_ok=True)
        print(f"  下载 {FFMPEG_URL}")
        _download(FFMPEG_URL, archive)
        digest = _sha256(archive)
        if digest != FFMPEG_SHA256:
            archive.unlink(missing_ok=True)
            raise SystemExit(
                f"FFmpeg 压缩包校验不通过：期望 {FFMPEG_SHA256}，实际 {digest}；请检查网络或代理。"
            )
    target.mkdir(parents=True)
    FFMPEG_TARGET.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zf:
        root = zf.namelist()[0].split("/", 1)[0]
        for name in FFMPEG_FILES:
            output = target / Path(name).name
            with zf.open(f"{root}/{name}") as src, output.open("xb") as out:
                shutil.copyfileobj(src, out)
            # 源码运行只同步清单中的文件，载荷不从开发机目录递归取件。
            shutil.copy2(output, FFMPEG_TARGET / output.name)
    size = sum(item.stat().st_size for item in target.iterdir()) / 1048576
    print(f"  就绪：{target}（{len(FFMPEG_FILES)} 个文件，{size:.1f} MB）")


def run(cmd: list[str], cwd: Path | None = None) -> None:
    print(" ".join(cmd), flush=True)
    subprocess.check_call(cmd, cwd=str(cwd) if cwd else None)


def install_pyinstaller() -> None:
    try:
        import PyInstaller  # noqa: F401

        print(f"PyInstaller 已安装：{PyInstaller.__version__}")
    except ImportError:
        step("安装 PyInstaller")
        run([str(PYTHON), "-m", "pip", "install", "-i", PIP_MIRROR, "pyinstaller"])


def pyi(
    src: Path,
    name: str,
    workdir: Path,
    stage: Path,
    onefile: bool = True,
    windowed: bool = False,
    extra_args: list[str] | None = None,
) -> None:
    cmd = [
        str(PYTHON),
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--name",
        name,
        "--workpath",
        str(stage / f"work-{name}"),
        "--distpath",
        str(stage),
        "--specpath",
        str(stage / "specs"),
    ]
    if onefile:
        cmd.append("--onefile")
    if windowed:
        cmd.append("--windowed")
    if not ICON.is_file():
        raise SystemExit(f"缺少品牌图标 {ICON}：跑 {TOOLS_SRC / 'make_icon.py'}")
    cmd.extend(["--icon", str(ICON)])
    if extra_args:
        cmd.extend(extra_args)
    cmd.append(str(src))
    run(cmd, cwd=workdir)


def _stamp(mtime: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))


def _newest_frontend_mtime() -> float:
    """前端源码、构建入口、依赖清单与 Vite 插件输入的最新修改时间。"""
    newest = 0.0
    for path in (WEBUI_FRONTEND / "src").rglob("*"):
        if path.is_file():
            newest = max(newest, path.stat().st_mtime)
    entries = [WEBUI_FRONTEND / "index.html", WEBUI_FRONTEND / "package.json"]
    entries.append(WEBUI_FRONTEND / "package-lock.json")
    entries.extend(WEBUI_FRONTEND.glob("vite.config.*"))
    for path in entries:
        if path.is_file():
            newest = max(newest, path.stat().st_mtime)
    for path in (
        WEBUI_FRONTEND / "scripts" / "releaseNotes.mjs",
        ROOT / "assets" / "icon.svg",
        ROOT / "CHANGELOG.md",
        PKG_SRC / "__init__.py",
    ):
        if not path.is_file():
            raise SystemExit(f"缺少前端构建输入：{path}")
        newest = max(newest, path.stat().st_mtime)
    return newest


def _frontend_problem(index: Path, newest: float) -> str | None:
    if not index.is_file():
        return f"缺少前端产物 {index}"
    if index.stat().st_mtime < newest:
        return f"{index} {_stamp(index.stat().st_mtime)} 旧于源码 {_stamp(newest)}"
    return None


def ensure_webui_dist(skip_web: bool = False) -> None:
    """确保 ``flandora/webui/dist`` 是最新构建（按 mtime 判断，不是「有文件就跳过」）。

    dist 不在仓库里，必须由 vite 现场构建；缺了它 exe 能跑但面板只返回
    503「前端尚未构建」。发布包不该缺这一块，所以默认直接构建，失败就中止。

    判据是 ``dist/index.html`` 的 mtime 与前端源码最新 mtime 的比较：产物比源码旧
    就重建。只按「文件在不在」判断会把改完前端没重新构建的旧界面打进安装包。
    ``--skip-web`` 跳过重建；缺失或过期时停止。
    """
    index = WEBUI_DIST / "index.html"
    newest_src = _newest_frontend_mtime()

    problem = _frontend_problem(index, newest_src)
    if not problem:
        print(
            f"webui/dist 是最新的：{index}\n"
            f"  dist/index.html       {_stamp(index.stat().st_mtime)}\n"
            f"  最新前端源码          {_stamp(newest_src)}"
        )
        return

    if skip_web:
        raise SystemExit(f"{problem}，请去掉 --skip-web 重新构建")
    print(problem)
    step("构建面板前端")
    npm = shutil.which("npm")
    if npm is None:
        raise SystemExit(
            "找不到 npm，无法构建面板前端。\n"
            f"请自行执行：cd {WEBUI_FRONTEND} && npm install && npm run build"
        )
    try:
        if not (WEBUI_FRONTEND / "node_modules").is_dir():
            run([npm, "install"], cwd=WEBUI_FRONTEND)
        run([npm, "run", "build"], cwd=WEBUI_FRONTEND)
    except subprocess.CalledProcessError as exc:
        raise SystemExit(
            f"面板前端构建失败（退出码 {exc.returncode}）。\n"
            f"请自行排查：cd {WEBUI_FRONTEND} && npm install && npm run build"
        ) from exc
    problem = _frontend_problem(index, _newest_frontend_mtime())
    if problem:
        raise SystemExit(f"前端构建后校验失败：{problem}，请检查 vite 配置。")


def bridge_extras() -> list[str]:
    """主 exe 的 PyInstaller 参数：随包资源 + 静态追踪不到的隐藏 import。"""
    extras: list[str] = ["--paths", str(ROOT)]
    for source, target in BRIDGE_DATA:
        extras.extend(["--add-data", f"{source};{target}"])
    extras.extend(
        [
            # 隐藏 import（PyInstaller 默认按 import 追踪，一些动态加载需要手动加）
            "--hidden-import",
            "websockets",
            "--hidden-import",
            "comtypes.gen",
            "--hidden-import",
            "uiautomation",
            # Capstone 通过 ctypes 加载随包的反汇编动态库。
            "--collect-all",
            "capstone",
            "--hidden-import",
            "PIL._tkinter_finder",
            "--hidden-import",
            "flandora.webui",
            "--hidden-import",
            "flandora.webui.app",
            "--hidden-import",
            "flandora.webui.monitor",
            # pysilk 按解释器种类在运行期二选一导入后端，静态追踪看不到 Cython 那一支
            "--hidden-import",
            "pysilk.backends.cython",
            # uvicorn 用字符串动态选择事件循环、HTTP 与 WebSocket 实现，静态追踪不到
            "--hidden-import",
            "uvicorn.logging",
            "--hidden-import",
            "uvicorn.loops.auto",
            "--hidden-import",
            "uvicorn.protocols.http.auto",
            "--hidden-import",
            "uvicorn.protocols.http.h11_impl",
            "--hidden-import",
            "uvicorn.protocols.websockets.auto",
            "--hidden-import",
            "uvicorn.protocols.websockets.websockets_impl",
            "--hidden-import",
            "uvicorn.lifespan.on",
        ]
    )
    return extras


def build_bridge(stage: Path) -> None:
    step(f"打包 {EXE_BRIDGE}{EXE_SUFFIX}")
    pyi(
        ROOT / "run_bridge.py",
        EXE_BRIDGE,
        ROOT,
        stage,
        onefile=True,
        windowed=False,
        extra_args=bridge_extras(),
    )


def build_keytool(stage: Path) -> None:
    step(f"打包 {EXE_KEYTOOL}{EXE_SUFFIX}")
    extras = [
        "--paths",
        str(ROOT),
        # frida 的 Python 包带编译扩展与二进制，collect-all 才能拿全
        "--collect-all",
        "frida",
    ]
    pyi(
        TOOLS_SRC / "keytool.py",
        EXE_KEYTOOL,
        ROOT,
        stage,
        onefile=True,
        windowed=False,
        extra_args=extras,
    )


def build_manager(stage: Path) -> None:
    step(f"打包 {EXE_MANAGER}{EXE_SUFFIX}")
    extras = [
        # 管理器复用 flandora.single_instance 与 flandora.stop_request 两个轻模块；
        # 不把仓库根加进搜索路径，PyInstaller 会把它们当成不存在的模块，打出
        # 一个启动即报 ModuleNotFoundError 的 exe。
        "--paths",
        str(ROOT),
        "--hidden-import",
        "flandora.single_instance",
        "--hidden-import",
        "flandora.stop_request",
    ]
    pyi(
        MANAGER_SRC / "main.py",
        EXE_MANAGER,
        MANAGER_SRC,
        stage,
        onefile=True,
        windowed=True,
        extra_args=extras,
    )


# ---------------------------------------------------------------- 载荷与自检


def payload_dir() -> Path:
    """安装脚本用的载荷目录：由 ``installer/version.iss`` 的 PayloadDir 决定。"""
    try:
        text = VERSION_ISS.read_text(encoding="utf-8")
    except OSError as e:
        raise SystemExit(f"读不到 {VERSION_ISS}（{e}）：先跑 python tools/sync_version.py") from e
    match = re.search(r'^#define PayloadDir "([^"]+)"', text, re.MULTILINE)
    if match is None:
        raise SystemExit(f"{VERSION_ISS} 里没有 PayloadDir：先跑 python tools/sync_version.py")
    return (ISS.parent / match.group(1).replace("\\", "/")).resolve()


_ISS_SOURCE_RE = re.compile(r'^\s*Source:\s*"\{#PayloadDir\}(?P<rel>[^"]*)"', re.MULTILINE)
_ISS_DEFINE_RE = re.compile(r'^\s*#define\s+(?P<name>\w+)\s+"(?P<value>[^"]*)"', re.MULTILINE)
_ISS_SYMBOL_RE = re.compile(r"\{#(?P<name>\w+)\}")


def installer_defines() -> dict[str, str]:
    """安装脚本里的 ``#define`` 常量（exe 文件名等）。"""
    if not ISS.is_file():
        raise SystemExit(f"缺少安装脚本 {ISS}")
    return {
        m.group("name"): m.group("value")
        for m in _ISS_DEFINE_RE.finditer(ISS.read_text(encoding="utf-8"))
    }


def installer_sources() -> list[str]:
    """安装脚本从载荷里取的文件（相对载荷根；结尾的 ``*`` 表示整个目录）。

    脚本里用 ``{#BridgeExe}`` 这类预处理常量拼路径，这里按 ``#define`` 展开成实际文件名，
    否则自检会把常量本身当成文件去找，报出一串并不存在的缺项。
    """
    if not ISS.is_file():
        raise SystemExit(f"缺少安装脚本 {ISS}")
    defines = installer_defines()
    rels = []
    for match in _ISS_SOURCE_RE.finditer(ISS.read_text(encoding="utf-8")):
        rel = _ISS_SYMBOL_RE.sub(
            lambda m: defines.get(m.group("name"), m.group(0)), match.group("rel")
        )
        unknown = _ISS_SYMBOL_RE.search(rel)
        if unknown is not None:
            raise SystemExit(f"安装脚本里的常量 {unknown.group(0)} 没有 #define，无法核对载荷")
        rels.append(rel.replace("\\", "/").lstrip("/"))
    return rels


def installer_manifest() -> set[str]:
    """安装脚本会铺到用户机器上的条目：目录去掉结尾的 ``/*``。"""
    return {rel[:-2].rstrip("/") if rel.endswith("/*") else rel for rel in installer_sources()}


def manifest_problems() -> list[str]:
    """清单层自检：安装脚本引用与 ``REQUIRED_PAYLOAD`` 必须一一对应。

    这一步比的是两张清单，不需要载荷目录存在——``--check`` 因此在任何环境下都真的
    核对了安装脚本，而不是发现目录缺失就整段跳过。脚本里 ``dir\\*`` 这种写法算作
    整个目录，于是 ``tools/ffmpeg/*`` 覆盖 ``tools/ffmpeg/ffmpeg.exe`` 这类条目。
    """
    sources = installer_manifest()
    required = {name.rstrip("/") for name in REQUIRED_PAYLOAD}
    missing = [
        name
        for name in sorted(required)
        if name not in sources and not any(name.startswith(f"{rel}/") for rel in sources)
    ]
    covered = {
        rel
        for rel in sources
        if rel in required or any(name.startswith(f"{rel}/") for name in required)
    }
    problems = [f"安装脚本没有引用 {name}" for name in missing]
    problems += [f"安装脚本引用了清单外的 {rel}" for rel in sorted(sources - covered)]
    return problems


def _git(*args: str) -> str | None:
    """在仓库根跑一条 git 命令；git 不可用或不在仓库里时返回 None。"""
    try:
        done = subprocess.run(
            ["git", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return None
    return done.stdout if done.returncode == 0 else None


def git_state() -> tuple[str, bool]:
    """当前提交与工作区是否脏；读不到 git 时按「未知且脏」处理。"""
    commit = _git("rev-parse", "HEAD")
    status = _git("status", "--porcelain")
    if commit is None or status is None:
        return "unknown", True
    return commit.strip(), bool(status.strip())


def build_info_document(payload: Path) -> dict:
    """载荷的身份信息：版本、提交、是否脏、构建时间、每个文件的 sha256。"""
    commit, dirty = git_state()
    files = {}
    for path in sorted(payload.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(payload).as_posix()
        if rel.startswith("data/"):
            # data/ 是用户机器上的可写状态（配置、口令、日志），不属于交付物身份
            continue
        files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return {
        "version": VERSION,
        "commit": commit,
        "dirty": dirty,
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "python": sys.version.split()[0],
        "files": files,
    }


def write_build_info(payload: Path, document: dict | None = None) -> tuple[Path, dict]:
    """把身份信息写进载荷根：解压后与安装后都能查出这个包对应哪个提交。"""
    doc = build_info_document(payload) if document is None else document
    path = payload / BUILD_INFO_NAME
    path.write_text(
        json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path, doc


def dirty_build_problem(commit: str, dirty: bool, allow_dirty: bool) -> str | None:
    """全量打包前的脏树检查；返回要拦住打包的理由，干净或已放行时返回 None。"""
    if not dirty or allow_dirty:
        return None
    return (
        "工作区有未提交改动，打出来的包无法用提交号说明它是什么代码：\n"
        f"  当前提交 {commit}\n"
        "  先把改动提交，或加 --allow-dirty 生成一个在 build-info.json 里标 dirty 的包。"
    )


_DOC_LINK = re.compile(r"\]\((?P<url><[^>\n]+>|[^\s)]+)(?=\s|\))")
_REPOSITORY = "https://github.com/OMSociety/Flandora"


def _document_links(payload: Path, *, rewrite: bool = False) -> list[str]:
    """发行文档的内联链接：随包目标必须存在，纯源码目标可在组装时转为版本链接。"""
    problems = []
    root = payload.resolve()

    def replace(match: re.Match[str]) -> str:
        url = match["url"].strip("<>")
        parts = urlsplit(url)
        pinned = re.match(rf"{re.escape(_REPOSITORY)}/(tree|blob)/v([^/]+)/(.+)", url)
        if pinned:
            if pinned[2] != VERSION:
                problems.append(f"{doc.relative_to(root)} 的源码链接版本不是 v{VERSION}：{url}")
            return match[0]
        if parts.scheme or parts.netloc or not parts.path:
            return match[0]
        target = (doc.parent / unquote(parts.path)).resolve()
        if target.is_relative_to(root):
            if target.exists():
                return match[0]
            rel = target.relative_to(root)
            if rewrite and rel.as_posix() == "NOTICE.md" and doc == root / "README.md":
                return match[0].replace(parts.path, "docs/NOTICE.md", 1)
            # 不把漏装的文档或图片改成网络链接来掩盖组装错误。
            if rewrite and rel.parts[0] not in {"docs", "README.md", "LICENSE", "data"}:
                source = (ROOT / rel).resolve()
                if source.is_relative_to(ROOT) and source.exists():
                    kind = "tree" if source.is_dir() else "blob"
                    path = quote(rel.as_posix())
                    return f"]({_REPOSITORY}/{kind}/v{VERSION}/{path}{url[len(parts.path) :]}"
        problems.append(f"{doc.relative_to(root)} 的本地链接缺少载荷内目标：{url}")
        return match[0]

    for doc in (root / "README.md", *(root / "docs").rglob("*.md")):
        if not doc.is_file():
            continue
        text = doc.read_text(encoding="utf-8")
        updated = _DOC_LINK.sub(replace, text)
        if rewrite and updated != text:
            doc.write_text(updated, encoding="utf-8", newline="\n")
    return problems


def verify_payload(payload: Path) -> list[str]:
    """载荷自检：必需条目与安装脚本引用的文件都在里面；返回问题清单。

    打包流程在生成 zip 之前调用它，缺项就中止——残缺包比没有包更坏：
    用户装上之后才发现少了管理器或文档。
    """
    problems = manifest_problems()
    required = {name.rstrip("/") for name in REQUIRED_PAYLOAD}
    for name in REQUIRED_PAYLOAD:
        path = payload / name
        ok = path.is_dir() if name == "docs" else path.is_file()
        if not ok:
            problems.append(f"载荷里缺 {path}")
    for rel in installer_sources():
        if rel.endswith("*"):
            target = payload / rel[:-1].rstrip("/")
            if not target.is_dir() or not any(target.iterdir()):
                problems.append(f"安装脚本引用的目录不存在或是空的：{target}")
            continue
        if rel.rstrip("/") in required:
            # 上面已按必需清单核过，这里不重复报同一处缺项
            continue
        target = payload / rel
        if not target.is_file():
            problems.append(f"安装脚本引用的文件不在载荷里：{target}")
    return problems + _document_links(payload)


def assemble_zip(stage: Path, *, allow_dirty: bool) -> Path:
    step("组装发布 zip")
    rel = stage / PKG_NAME
    rel.mkdir()

    # 1) exe：管理器与桥接在根目录，取钥器收进 tools/
    (rel / "tools").mkdir(parents=True, exist_ok=True)
    layout = {
        EXE_BRIDGE: rel,
        EXE_MANAGER: rel,
        EXE_KEYTOOL: rel / "tools",
    }
    for name, target_dir in layout.items():
        fname = f"{name}{EXE_SUFFIX}"
        src = stage / fname
        if not src.exists():
            raise SystemExit(f"缺少打包产物 {src}")
        shutil.copy2(src, target_dir / fname)

    # 2) 表情解码用的 FFmpeg：LGPL 共享构建，落在 tools/ffmpeg
    prepare_ffmpeg(rel / "tools" / "ffmpeg")

    # 3) README
    readme = ROOT / "README.md"
    if readme.is_file():
        shutil.copy2(readme, rel / "README.md")

    # 4) LICENSE
    if (ROOT / "LICENSE").is_file():
        shutil.copy2(ROOT / "LICENSE", rel / "LICENSE")

    # 5) docs（已知限制与验证记录、第三方许可）
    if DOCS_SRC.is_dir():
        shutil.copytree(DOCS_SRC, rel / "docs")
    # 更新包根目录有固定文件清单，随包声明与其他文档一同安装。
    shutil.copy2(ROOT / "NOTICE.md", rel / "docs" / "NOTICE.md")
    link_errors = _document_links(rel, rewrite=True)
    if link_errors:
        raise SystemExit("发行文档链接无效：\n  " + "\n  ".join(link_errors))

    # 6) 身份信息：写进载荷根，随后与其余条目一起自检
    info, document = write_build_info(rel)
    problem = dirty_build_problem(document["commit"], document["dirty"], allow_dirty)
    if problem:
        raise SystemExit(problem)
    state = "含未提交改动" if document["dirty"] else "干净"
    print(f"  身份信息：{info.name}（{document['commit'][:12]}，{state}）")

    # 7) 自检：缺项就在这里中止，不生成残缺 zip
    problems = verify_payload(rel)
    if problems:
        raise SystemExit("载荷自检不通过，不生成 zip：\n  " + "\n  ".join(problems))
    print(
        f"载荷自检通过：{len(REQUIRED_PAYLOAD)} 个必需条目 + {len(installer_sources())} 条安装脚本引用"
    )

    # 8) 打包 zip：data/ 是用户的运行时目录，不进发布包
    zip_path = stage / f"{PKG_NAME}.zip"
    _zip_payload(rel, zip_path)
    print(f"\n生成：{zip_path} ({zip_path.stat().st_size / 1024 / 1024:.2f} MB)")

    return zip_path


def _guard_destination() -> None:
    """旧暂存可能是独一份运行数据，不能按版本号猜测它属于哪个实例。"""
    protected = [
        path
        for path in Path(tempfile.gettempdir()).iterdir()
        if path.name.casefold().startswith("flandora-payload-data-flandora-v")
    ]
    target = DIST / PKG_NAME
    data = target / "data"
    if target.is_symlink() or target.is_junction():
        protected.append(target)
    elif (
        data.is_symlink()
        or data.is_junction()
        or (data.exists() and (not data.is_dir() or any(data.iterdir())))
    ):
        protected.append(data)
    if protected:
        raise SystemExit(
            "发现运行数据或未处理的暂存，请先核实并保全，未覆盖：\n  "
            + "\n  ".join(map(str, protected))
        )


def _publish(stage: Path) -> None:
    """旧输出永不进入会自动清理的目录；切换中断也能按打印位置找回。"""
    _guard_destination()
    # 若旧安装包被占用，先让文件切换失败，不挪动仍可用的载荷目录。
    names = (f"{PKG_NAME}.zip", f"{PKG_NAME}-setup.exe", PKG_NAME)
    previous = [DIST / name for name in names if (DIST / name).exists()]
    moved: list[tuple[Path, Path]] = []
    try:
        if previous:
            backup = Path(tempfile.mkdtemp(prefix=".previous-", dir=DIST))
            print(f"同版旧输出保留在 {backup}", flush=True)
            for path in previous:
                moved.append((path, path.rename(backup / path.name)))
        for name in names:
            path = stage / name
            if path.exists():
                moved.append((path, path.rename(DIST / name)))
    except OSError as exc:
        # 载荷目录最后就位，回退时只有新生成的压缩包与安装包会移回临时目录。
        errors = []
        for original, current in reversed(moved):
            try:
                if original.exists():
                    raise FileExistsError(original)
                current.rename(original)
            except OSError as error:
                errors.append(f"{current} -> {original}：{error}")
        if errors:
            raise SystemExit("切换失败，以下输出需手动恢复：\n  " + "\n  ".join(errors)) from exc
        raise


def _zip_payload(rel: Path, zip_path: Path) -> Path:
    """把载荷打成 zip。

    `data/` 是用户的运行时目录，里面是配置、口令与存档，不进发布包。
    """
    data_dir = rel / "data"
    with zipfile.ZipFile(zip_path, "x", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(rel.rglob("*")):
            if not path.is_file():
                continue
            if data_dir in path.parents:
                continue
            zf.write(path, path.relative_to(rel.parent).as_posix())
    return zip_path


def find_iscc() -> Path | None:
    """定位 Inno Setup 的命令行编译器 ISCC.exe。

    依次看：环境变量 ISCC（完整路径）、INNO_SETUP_DIR（安装目录）、PATH，
    最后退到几个常见安装位置。
    """
    direct = os.environ.get("ISCC", "").strip()
    if direct and Path(direct).is_file():
        return Path(direct)
    dirs = [
        os.environ.get("INNO_SETUP_DIR", "").strip(),
        r"C:\Program Files (x86)\Inno Setup 7",
        r"C:\Program Files\Inno Setup 7",
        r"C:\Program Files (x86)\Inno Setup 6",
        r"C:\Program Files\Inno Setup 6",
        # winget 默认把 Inno Setup 装进用户目录
        str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Inno Setup 6"),
        str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Inno Setup 7"),
    ]
    for d in dirs:
        if d and (Path(d) / "ISCC.exe").is_file():
            return Path(d) / "ISCC.exe"
    found = shutil.which("ISCC") or shutil.which("iscc")
    return Path(found) if found else None


def build_installer(stage: Path) -> Path | None:
    """编译 setup exe。没装 Inno Setup 就跳过：zip 本身已是可用产物。"""
    step("编译安装程序（setup exe）")
    iscc = find_iscc()
    if iscc is None:
        print(
            "找不到 Inno Setup 的 ISCC.exe，本次不生成 setup exe。\n"
            "  装好后重跑即可，或设环境变量 ISCC=<ISCC.exe 的完整路径>。\n"
            "  下载地址：https://jrsoftware.org/isdl.php"
        )
        return None
    if not ISS.is_file():
        raise SystemExit(f"缺少安装脚本 {ISS}")
    if not VERSION_ISS.is_file():
        raise SystemExit(f"缺少 {VERSION_ISS}：先跑 python tools/sync_version.py")
    run(
        [str(iscc), f"/DStagePayloadDir={stage / PKG_NAME}", f"/O{stage}", str(ISS)], cwd=ISS.parent
    )
    setup = stage / f"{PKG_NAME}-setup.exe"
    if not setup.is_file():
        raise SystemExit(f"ISCC 执行完毕但没有生成 {setup}")
    print(f"\n生成：{setup} ({setup.stat().st_size / 1024 / 1024:.2f} MB)")
    return setup


def _version_problems() -> list[str]:
    """版本号一致性：复用 tools/sync_version.py 的同一套规则，不在这里再抄一遍口径。"""
    tools_dir = str(ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    try:
        import sync_version
    except ImportError as e:
        raise SystemExit(f"找不到 tools/sync_version.py：{e}") from e
    return sync_version.check(str(ROOT))


def _branding():
    """取 ``flandora.branding``（形状的唯一来源）。"""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from flandora import branding

    return branding


def icon_problems() -> list[str]:
    """``assets/icon.ico`` 必须与 ``flandora/branding.py`` 现在画出来的一致。

    形状改了却忘了重新生成图标，打包出来的 exe 与安装包会停在旧样子；这里现场
    重画一份比字节，省得靠人记。
    """
    if not ICON.is_file():
        return [f"缺少品牌图标 {ICON}：跑 {TOOLS_SRC / 'make_icon.py'}"]
    with tempfile.TemporaryDirectory() as tmp:
        fresh = _branding().save_ico(Path(tmp) / "icon.ico")
        if fresh.read_bytes() != ICON.read_bytes():
            return [
                f"{ICON} 与 branding.py 当前形状不一致："
                f"跑 {TOOLS_SRC / 'make_icon.py'} 重新生成并提交"
            ]
    return []


def check_only() -> int:
    """``--check``：只校验不打包。返回 0 表示全部通过。

    四类校验：版本号各处一致、载荷目录与 build.py 的组装目标一致、
    ``config.example.json`` 在 ``--add-data`` 里、前端产物存在且不比源码旧、
    安装脚本引用与 ``REQUIRED_PAYLOAD`` 一一对应（载荷在时再核每个文件真的存在）。
    """
    problems: list[str] = []

    print("=== 版本号 ===")
    version_problems = _version_problems()
    if version_problems:
        problems.extend(version_problems)
        for problem in version_problems:
            print(f"  DRIFT  {problem}")
    else:
        print(f"  OK     版本 {VERSION} 与各管理位置一致（来源 flandora/__init__.py）")

    print("\n=== 载荷目录 ===")
    target = payload_dir()
    assembled = (DIST / PKG_NAME).resolve()
    if target != assembled:
        message = (
            f"installer/version.iss 的 PayloadDir 指向 {target}，"
            f"build.py 组装的是 {assembled}（跑 python tools/sync_version.py）"
        )
        problems.append(message)
        print(f"  DRIFT  {message}")
    else:
        print(f"  OK     PayloadDir {target}")

    print("\n=== 随包资源（--add-data）===")
    declared = {source.resolve(): target for source, target in BRIDGE_DATA}
    example = (PKG_SRC / "config.example.json").resolve()
    if example not in declared:
        problems.append(f"config.example.json 没有登记进 BRIDGE_DATA（--add-data）：{example}")
        print(f"  MISSING  {example}")
    elif not example.is_file():
        problems.append(f"config.example.json 不存在：{example}")
        print(f"  MISSING  {example}")
    else:
        print(f"  OK     config.example.json -> {declared[example]}")

    print("\n=== 前端产物 ===")
    index = WEBUI_DIST / "index.html"
    issue = _frontend_problem(index, _newest_frontend_mtime())
    if issue:
        message = f"{issue}：先 cd webui-frontend && npm run build"
        problems.append(message)
        print(f"  FAIL   {message}")
    else:
        print(f"  OK     {index} {_stamp(index.stat().st_mtime)}（不比源码旧）")

    print("\n=== 品牌图标 ===")
    icon_issues = icon_problems()
    if icon_issues:
        problems.extend(icon_issues)
        for problem in icon_issues:
            print(f"  DRIFT  {problem}")
    else:
        print(
            f"  OK     {ICON.name} 与 branding.py 一致（尺寸 {', '.join(str(s) for s in _branding().ICO_SIZES)}）"
        )

    print("\n=== 安装脚本引用 ===")
    manifest = manifest_problems()
    if manifest:
        problems.extend(manifest)
        for problem in manifest:
            print(f"  DRIFT  {problem}")
    else:
        print(f"  OK     {len(installer_manifest())} 个条目与必需清单一一对应")
    if target.is_dir():
        payload_problems = [
            problem for problem in verify_payload(target) if problem not in manifest
        ]
        if payload_problems:
            problems.extend(payload_problems)
            for problem in payload_problems:
                print(f"  MISSING  {problem}")
        else:
            print(f"  OK     {len(installer_sources())} 条 Source 引用都在 {target} 里")
    else:
        print(f"  文件层核对：{target} 还没生成，等打包时随 zip 一起做")

    if problems:
        print(f"\n检查不通过：{len(problems)} 项问题", file=sys.stderr)
        return 1
    print("\nbuild.py --check 全部通过")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Flandora 打包脚本（版本号只从包内读）")
    parser.add_argument("--check", action="store_true", help="只校验不打包；不通过以非零退出")
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="工作区有未提交改动时也打包；build-info.json 里会标 dirty",
    )
    parser.add_argument(
        "--skip-web",
        action="store_true",
        help="跳过前端重建，要求已有产物不比源码旧",
    )
    args = parser.parse_args(argv)

    if args.check:
        return check_only()

    commit, dirty = git_state()
    problem = dirty_build_problem(commit, dirty, args.allow_dirty)
    if problem is not None:
        raise SystemExit(problem)

    t0 = time.time()
    _guard_destination()
    ensure_webui_dist(skip_web=args.skip_web)
    install_pyinstaller()
    DIST.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".build-", dir=DIST) as tmp:
        stage = Path(tmp)
        build_bridge(stage)
        build_keytool(stage)
        build_manager(stage)
        zip_path = assemble_zip(stage, allow_dirty=args.allow_dirty)
        setup_path = build_installer(stage)
        _publish(stage)
    # 这里不要用 emoji：Windows 控制台默认 GBK 编码，编码失败会让打包成功却以退出码 1 结束
    print(f"\n[完成] 打包完成，耗时 {time.time() - t0:.1f}s")
    print(f"   portable：{DIST / zip_path.name}")
    if setup_path is not None:
        print(f"   安装程序：{DIST / setup_path.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
