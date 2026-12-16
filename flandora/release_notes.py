"""面板更新日志的本地阅读进度。仅保存版本号，不随更新暂存一起清理。"""

import json
import logging
import os
import re
import tempfile
from pathlib import Path

from . import __version__, config, update_check, updater


def _marker() -> Path:
    return Path(config.data_dir()) / "release-notes.version"


def _save(version: str) -> None:
    path = _marker()
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(version.encode("ascii"))
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _previous_start(root: Path) -> str | None:
    # 旧版未记录阅读进度。只认最近一次完整启动横幅，不把消息里的版本号当作升级依据。
    chunks = []
    for name in ("flandora.log.1", "flandora.log"):
        try:
            with (root / name).open("rb") as stream:
                stream.seek(max(0, stream.seek(0, os.SEEK_END) - 512 * 1024))
                chunks.append(stream.read())
        except FileNotFoundError:
            continue
    text = b"".join(chunks).decode("utf-8", errors="replace").replace("\r\n", "\n")
    prefix = r"^\d\d:\d\d:\d\d \[INFO\] "
    banner = prefix + r" Flandora 微信桥接 \(OneBot v11\)\n" + prefix + r"={50}\n"
    starts = list(re.finditer(banner, text, re.MULTILINE))
    if starts:
        match = re.match(prefix + r"Bridge 版本: (\S+)\n", text[starts[-1].end() :])
        if match and update_check.parse_version(match[1]):
            return match[1]
    return None


def initialize() -> None:
    """取得单实例锁后、写入本轮启动横幅前建立基线，无须用户先打开面板。"""
    try:
        path = _marker()
        if path.exists():
            return
        previous = _previous_start(path.parent)
        # 自动更新先启动新程序，再报告成功。旧版清单只取同一笔事务的备份。
        if not previous and (path.parent / "updates" / "result.json").exists():
            result = updater.read_result(strict=True)
            if result and result["version"] == __version__:
                backup = path.parent / "updates" / f"backup-{__version__}-{result['token']}"
                if (backup / "build-info.json").is_file():
                    info = json.loads((backup / "build-info.json").read_text("utf-8"))
                    if isinstance(info, dict) and update_check.parse_version(info.get("version")):
                        previous = info["version"]
        _save((previous or __version__).removeprefix("v"))
    except (OSError, ValueError, RecursionError, updater.UpdateError) as exc:
        logging.getLogger("flandora").warning("[更新日志] 无法建立阅读进度：%s", exc)


def status(*, acknowledge: bool = False) -> dict:
    """已读版本只前进；失败和回滚不能给新版本写入已读回执。"""
    state = {"current": __version__, "since": None, "waiting": False}
    path = _marker()
    seen = path.read_text("ascii").strip()
    if not update_check.parse_version(seen):
        raise ValueError("已读版本格式不正确")
    if not update_check.is_newer(__version__, seen):
        return state
    result = updater.read_result(strict=True)
    if result and result["phase"] in {"installing", "restarting"}:
        state["waiting"] = True
        return state
    if result and result["phase"] in {"failed", "rolled_back"} and result["version"] == __version__:
        if acknowledge:
            raise ValueError("更新未成功，不能标记已读")
        return state
    if acknowledge:
        _save(__version__)
    else:
        state["since"] = seen
    return state
