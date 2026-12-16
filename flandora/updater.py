"""从 GitHub Release 下载新版、暂存、并在退出后替换当前安装。

原则：
- 只在**打包安装**（PyInstaller 冻结）时有意义；源码模式更新等于 `git pull`，这里如实告知而不动手。
- 下载与解压都在 `data/updates/` 里做，不碰正在运行的程序目录；替换动作交给一个等本进程退出后
  才执行的 PowerShell 脚本，失败就回滚到备份目录。
- 任何一步失败都抛 `UpdateError` 并带上人能看懂的原因，不静默降级。
"""

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sys
import time
import urllib.request
import zipfile
from html.parser import HTMLParser

from . import __version__, config, update_check

log = logging.getLogger("flandora")

MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")
TIMEOUT = 20.0

# 拉起新版本后观察它是否还活着的时间窗口：小于这个时间就退出视为「更新后起不来」
STARTUP_GRACE_SECONDS = 20
# PyInstaller 打出来的主程序不可能只有几百 KB。
MIN_EXE_BYTES = 1024 * 1024
# 发布包里的桥接主程序：既有「这份包是不是 Flandora」的标记作用，也是替换后要重启的那个
MAIN_EXE = "Flandora-Bridge.exe"
#: 管理器是用户入口，更新完成后要拉起它；桥接由管理器自己起。老安装里没有管理器时
#: 退回直接拉桥接，至少让面板还能用。
LAUNCH_EXE = "Flandora.exe"

_opener = urllib.request.urlopen


class UpdateError(Exception):
    """更新流程中的可预期失败，消息直接展示给用户。"""


def updates_dir() -> str:
    path = os.path.join(config.data_dir(), "updates")
    os.makedirs(path, exist_ok=True)
    return path


def pending_file() -> str:
    return os.path.join(updates_dir(), "pending.json")


def install_mode() -> str:
    """`frozen`：打包安装（能自我替换）；`source`：源码运行（更新走 git pull）。"""
    return "frozen" if getattr(sys, "frozen", False) else "source"


def app_dir() -> str:
    """程序所在目录：冻结时是可执行文件目录，源码时是仓库根。"""
    if install_mode() == "frozen":
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------- 查询新版本


def _fetch(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": f"Flandora/{__version__}", "Accept": "text/html"}
    )
    with _opener(request, timeout=timeout) as response:
        return response.read()


class _ReleaseAssets(HTMLParser):
    """GitHub 的下载链接与摘要同属一个 li；不能拿相邻安装器的摘要校验 ZIP。"""

    def __init__(self, path: str):
        super().__init__()
        self.path = path
        self.in_row = False
        self.links: list[str] = []
        self.hashes: list[str] = []
        self.matches: list[list[str]] = []

    def handle_starttag(self, tag, attrs):
        if tag == "li":
            self.in_row = True
            self.links, self.hashes = [], []
        elif self.in_row and tag == "a":
            href = dict(attrs).get("href")
            if href and "/releases/download/" in href:
                self.links.append(href)

    def handle_data(self, data):
        value = data.strip()
        if self.in_row and value.startswith("sha256:"):
            self.hashes.append(value.removeprefix("sha256:"))

    def handle_endtag(self, tag):
        if tag == "li" and self.in_row:
            if self.links == [self.path]:
                self.matches.append(self.hashes)
            self.in_row = False

    def digest(self) -> str:
        if len(self.matches) != 1:
            raise UpdateError("无法在 GitHub 发布页确定唯一的 Flandora 便携包")
        hashes = self.matches[0]
        if len(hashes) != 1 or not SHA256_RE.fullmatch(hashes[0]):
            raise UpdateError("无法核实 GitHub 便携包的 SHA-256，请稍后重试或从发布页手动安装")
        return hashes[0].lower()


def latest_release(timeout: float = TIMEOUT) -> dict:
    """取 GitHub 最新正式版及匹配其标签的便携包和 SHA-256。"""
    try:
        tag = update_check.latest_tag(timeout)
        path = f"/{update_check.REPO}/releases/download/{tag}/Flandora-{tag}.zip"
        assets = _ReleaseAssets(path)
        page = f"{update_check.RELEASES_PAGE}/expanded_assets/{tag}"
        assets.feed(_fetch(page, timeout).decode("utf-8"))
        assets.close()
    except Exception as e:  # noqa: BLE001 - 网络和响应解析异常统一反馈到面板
        log.warning(f"[更新] 查不到最新版本: {e}")
        raise UpdateError("查不到最新版本：网络或接口异常，详细原因见运行日志") from e
    return {
        "version": tag.removeprefix("v"),
        "tag": tag,
        "url": f"{update_check.RELEASES_PAGE}/tag/{tag}",
        "asset": "https://github.com" + path,
        "sha256": assets.digest(),
    }


# ---------------------------------------------------------------- 下载与暂存


def download(
    asset_url: str,
    dest_path: str,
    progress=None,
    timeout: float = TIMEOUT * 3,
    expected_sha256: str | None = None,
) -> str:
    """边下载边校验，只有完整且摘要一致的安装包才可替换目标文件。"""
    if not isinstance(expected_sha256, str) or not SHA256_RE.fullmatch(expected_sha256):
        raise UpdateError("缺少有效的 SHA-256，无法自动下载安装包")
    part = dest_path + ".part"
    request = urllib.request.Request(asset_url, headers={"User-Agent": f"Flandora/{__version__}"})
    total = 0
    digest = hashlib.sha256()
    try:
        os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
        with _opener(request, timeout=timeout) as response:
            header = response.headers.get("Content-Length")
            length = int(header) if header is not None else 0
            if length > MAX_DOWNLOAD_BYTES:
                raise UpdateError("安装包超过 512 MB，拒绝下载")
            with open(part, "wb") as fh:
                while True:
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise UpdateError("安装包超过 512 MB，拒绝下载")
                    digest.update(chunk)
                    fh.write(chunk)
                    if progress:
                        progress(total, length)
        if not total:
            raise UpdateError("下载到 0 字节，安装包地址可能已经失效")
        if header is not None and total != length:
            raise UpdateError(f"安装包长度不符：期望 {length} 字节，实际 {total} 字节")
        actual = digest.hexdigest()
        if actual != expected_sha256.lower():
            raise UpdateError(f"安装包 SHA-256 不一致：期望 {expected_sha256}，实际 {actual}")
        os.replace(part, dest_path)
    except UpdateError:
        _remove_quietly(part)
        raise
    except Exception as e:  # noqa: BLE001 - 下载失败的各种网络异常统一归一
        _remove_quietly(part)
        log.warning(f"[更新] 下载失败: {e}")
        raise UpdateError("下载失败：请检查网络和磁盘可用空间，详细原因见运行日志") from e
    log.info("安装包 SHA-256 校验通过：%s", actual)
    return dest_path


def safe_members(archive: zipfile.ZipFile) -> list[str]:
    """列出条目并拒绝越界路径（zip 里的 `..` 与绝对路径）。"""
    names = []
    for name in archive.namelist():
        normalized = name.replace("\\", "/")
        if normalized.startswith("/") or ".." in normalized.split("/"):
            raise UpdateError(f"安装包里有越界路径，拒绝解压：{name}")
        names.append(name)
    return names


def extract(archive_path: str, target_dir: str) -> str:
    """解压到 `target_dir`，返回真正含程序文件的目录。"""
    os.makedirs(target_dir, exist_ok=True)
    try:
        with zipfile.ZipFile(archive_path) as archive:
            broken = archive.testzip()
            if broken:
                raise UpdateError(f"安装包损坏（{broken} 校验不过），请重新下载")
            safe_members(archive)
            archive.extractall(target_dir)
    except zipfile.BadZipFile as e:
        log.warning(f"[更新] 解压失败: {e}")
        raise UpdateError("下载到的文件不是有效的 zip（可能没下完），详细原因见运行日志") from e

    for root, _dirs, files in os.walk(target_dir):
        if MAIN_EXE in files:
            _check_exe_size(os.path.join(root, MAIN_EXE))
            return root
        if "Flandora.pyz" in files or "run_bridge.py" in files:
            return root
    raise UpdateError(f"安装包里没有找到 {MAIN_EXE}，可能下载到了错误的资源")


def _check_exe_size(exe_path: str) -> None:
    """用主程序体积挡掉损坏或占位包。

    PyInstaller 打出来的主程序通常在 10 MB 量级；不到 1 MiB 只可能是占位
    文件、被截断的包或错误资源，装上就会把能用的程序目录换成跑不起来的东西。
    """
    try:
        size = os.path.getsize(exe_path)
    except OSError as e:
        log.warning(f"[更新] 读不到安装包里的 {MAIN_EXE}: {e}")
        raise UpdateError(f"读不到安装包里的 {MAIN_EXE}（解压失败），详细原因见运行日志") from e
    if size < MIN_EXE_BYTES:
        raise UpdateError(f"安装包里的 {MAIN_EXE} 只有 {size} 字节，明显不完整，拒绝安装")


def stage(archive_path: str, version: str, expected_sha256: str) -> dict:
    """校验下载包摘要，解压登记为待安装并保存同一摘要供后续安装核对。"""
    if not isinstance(expected_sha256, str) or not SHA256_RE.fullmatch(expected_sha256):
        raise UpdateError("缺少有效的 SHA-256，不能登记待安装包")
    digest = hashlib.sha256()
    try:
        with open(archive_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise UpdateError(f"读不到待安装包：{exc}") from exc
    actual = digest.hexdigest()
    if actual.lower() != expected_sha256.lower():
        raise UpdateError("安装包 SHA-256 与发布页不一致，拒绝登记")
    staging = os.path.join(updates_dir(), f"staging-{version}-{secrets.token_hex(4)}")
    try:
        payload_root = extract(archive_path, staging)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    info = {
        "version": version,
        "staging": payload_root,
        "archive": archive_path,
        "staged_at": int(time.time()),
        "mode": install_mode(),
        "app_dir": app_dir(),
        "sha256": actual,
    }
    target = pending_file()
    temporary = target + ".tmp"
    with open(temporary, "w", encoding="utf-8") as fh:
        json.dump(info, fh, ensure_ascii=False, indent=2)
    os.replace(temporary, target)
    return info


def pending() -> dict | None:
    """读带摘要的待安装登记；旧登记、缺失包或失效摘要均不可安装。"""
    path = pending_file()
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            info = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(info, dict) or not info.get("staging"):
        return None
    version = info.get("version")
    digest = info.get("sha256")
    archive = info.get("archive")
    if (
        not isinstance(version, str)
        or not update_check.parse_version(version)
        or not isinstance(digest, str)
        or not SHA256_RE.fullmatch(digest)
        or not isinstance(archive, str)
        or os.path.basename(archive) != f"Flandora-v{version}.zip"
        or not os.path.isfile(archive)
        or not os.path.isdir(info["staging"])
    ):
        return None
    return info


def clear_pending() -> None:
    _remove_quietly(pending_file())


# ---------------------------------------------------------------- 退出后替换


def can_write_app_dir() -> bool:
    """程序目录可写吗（Program Files 下通常不可写，需要管理员运行脚本）。"""
    probe = os.path.join(app_dir(), ".flandora-write-test")
    try:
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.unlink(probe)
        return True
    except OSError:
        return False


def swap_script(
    info: dict,
    backup_dir: str | None = None,
    *,
    token: str | None = None,
    port: int | None = None,
    grace: int | None = None,
) -> str:
    """生成具备安装握手、逐文件校验和就绪确认的 PowerShell 更新事务。"""
    from .update_swap import render_swap

    target = info.get("app_dir") or app_dir()
    staging = info["staging"]
    version = str(info.get("version") or "")
    archive = info.get("archive")
    digest = info.get("sha256")
    if (
        not update_check.parse_version(version)
        or not isinstance(archive, str)
        or not isinstance(digest, str)
        or not SHA256_RE.fullmatch(digest)
    ):
        raise UpdateError("待安装包缺少有效的版本或 SHA-256")
    token = token or secrets.token_hex(12)
    backup = backup_dir or os.path.join(updates_dir(), f"backup-{version}-{token}")
    return render_swap(
        target=target,
        staging=staging,
        archive=archive,
        sha256=digest,
        backup=backup,
        updates=updates_dir(),
        version=version,
        pid=os.getpid(),
        token=token,
        port=int(config.WEB_PORT) if port is None else port,
        grace=STARTUP_GRACE_SECONDS if grace is None else grace,
    )


def write_swap_script(
    info: dict,
    *,
    token: str | None = None,
    backup_dir: str | None = None,
) -> str:
    """把带 UTF-8 BOM 和单一 CRLF 的命令写进暂存目录。"""
    version = str(info.get("version") or "")
    if not update_check.parse_version(version):
        raise UpdateError("待安装包的版本号无效")
    token = token or secrets.token_hex(12)
    path = os.path.join(updates_dir(), f"apply-{version}-{token}.ps1")
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        fh.write(swap_script(info, backup_dir, token=token))
    log.info("更新脚本已写入 %s", path)
    return path


def ready_path(token: str) -> str:
    return os.path.join(updates_dir(), f"ready-{token}")


def result_path() -> str:
    return os.path.join(updates_dir(), "result.json")


def clear_result() -> None:
    _remove_quietly(result_path())


def read_result(*, strict: bool = False) -> dict | None:
    """展示时忽略不可用的结果；涉及删除时必须区分没有记录和无法确认状态。"""
    try:
        with open(result_path(), encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        if strict:
            raise UpdateError("无法读取更新结果，请确认更新状态后再清理") from exc
        return None
    result = _validated_result(raw)
    if strict and not result:
        raise UpdateError("更新结果格式异常，请确认更新状态后再清理")
    return result


def _validated_result(raw: object) -> dict | None:
    if not isinstance(raw, dict) or raw.get("phase") not in (
        "installing",
        "restarting",
        "success",
        "failed",
        "rolled_back",
    ):
        return None
    version = raw.get("version")
    token = raw.get("token")
    pid = raw.get("pid")
    if (
        not isinstance(version, str)
        or not update_check.parse_version(version)
        or not isinstance(token, str)
        or not re.fullmatch(r"[a-zA-Z0-9_-]+", token)
        or not isinstance(pid, int)
        or isinstance(pid, bool)
        or not 0 < pid <= 0xFFFFFFFF
    ):
        return None
    message = raw.get("message")
    return {
        "phase": raw["phase"],
        "message": message if isinstance(message, str) else "",
        "version": version,
        "token": token,
        "pid": pid,
    }


def _process_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        api.OpenProcess.restype = wintypes.HANDLE
        api.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        api.GetExitCodeProcess.restype = wintypes.BOOL
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = api.OpenProcess(0x1000, False, pid)
        if not handle:
            # 只有 ERROR_INVALID_PARAMETER 能确认该 PID 不存在。查询失败时
            # 按仍在运行处理，不能让清理动作抢走更新脚本正在用的文件。
            return ctypes.get_last_error() != 87
        try:
            code = wintypes.DWORD()
            return not api.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            api.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return True
    return True


def transaction_active(*, strict: bool = False) -> bool:
    """脚本已进入交接且仍在运行时，不清理它拥有的文件。"""
    result = read_result(strict=True) if strict else read_result()
    if not result or result["phase"] not in ("installing", "restarting"):
        return False
    try:
        return _process_alive(result["pid"])
    except OSError as exc:
        if strict:
            raise UpdateError("无法确认更新脚本是否已退出，暂不能清理更新文件") from exc
        return True


def _remove_quietly(path: str) -> None:
    try:
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        elif os.path.exists(path):
            os.unlink(path)
    except OSError:
        pass
