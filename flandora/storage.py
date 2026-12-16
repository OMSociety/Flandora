"""数据目录的占用统计与显式清理。

为什么要有这一层：面板要能看清 ``data`` 目录里每一类东西各占多少，并且**由人按按钮**
才清。每类东西能不能清、清完会发生什么，都写在各自的函数里：

- 图片解码缓存：删掉只是下次再看时重新解码，收消息不受影响。
- 微信数据缓存：那是解密副本。删掉之后必须立刻重新解一遍（``refresh(force=True)``），
  否则 ``_con()`` 会因为文件不在而报「尚未解密」——消息通道会一直断到重启。
- 消息存档：``message_id`` 是发给客户端的长期契约（见 ob_store 模块说明），
  只能由使用者显式清，这里不设任何后台自动清理。
- 日志：轮转交给 ``logging`` 的 handler（``config.LOG_HANDLER``），这里只做
  「立刻轮转一次」和删多余的历史份；正在写入的那一份不动，Windows 上也删不掉。
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path

from . import config, ob_store, update_check, updater, wx_source
from .config import logging_setup
from .runtime import RUNTIME

log = logging.getLogger("flandora")

_IMAGE_SUBDIR = "images"


# ---------- 统计 ----------


def _file_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _entries(path: str, cleanup: _Cleanup | None = None) -> Iterator[os.DirEntry]:
    """只遍历实际位于分类目录里的条目，不跟随链接或 Windows 目录联接。"""
    try:
        if os.path.islink(path) or os.path.isjunction(path):
            if cleanup:
                cleanup.failed_dirs += 1
            return
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.is_symlink() or entry.is_junction():
                    if cleanup:
                        cleanup.failed_files += 1
                    continue
                yield entry
    except FileNotFoundError:
        return
    except OSError:
        if cleanup:
            cleanup.failed_dirs += 1


def _walk_size(path: str, *, skip_dirs: tuple[str, ...] = ()) -> tuple[int, int]:
    """统计目录的 (字节数, 文件数)，可排除指定子目录。"""
    total = files = 0
    for entry in _entries(path):
        if entry.is_dir(follow_symlinks=False):
            if os.path.normcase(entry.name) not in skip_dirs:
                size, count = _walk_size(entry.path)
                total += size
                files += count
        else:
            total += _file_size(entry.path)
            files += 1
    return total, files


def _database_stats(name: str) -> dict:
    path = Path(config.data_dir()) / name
    out = {"path": str(path), "bytes": 0, "rows": 0}
    try:
        out["bytes"] = path.stat().st_size
        if not out["bytes"]:
            return {**out, "status": "uninitialized"}
        uri = path.absolute().as_uri() + "?mode=ro"
        # SQLite 对 WAL 库即便只读也可能新建 -wal/-shm。本程序按默认日志模式
        # 写库；非默认库只读已完成检查点的文件，有旁路写入则不报可能过期的数。
        with path.open("rb") as db:
            db.seek(18)
            if db.read(2) == b"\x02\x02":
                if Path(str(path) + "-wal").exists():
                    return {**out, "status": "error"}
                uri += "&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as con:
            if name == "messages.db":
                out.update(ob_store.archive_stats(con))
            else:
                out["rows"] = con.execute("SELECT COUNT(*) FROM msg_ids").fetchone()[0]
    except FileNotFoundError:
        return {**out, "status": "missing"}
    except (OSError, sqlite3.Error, TypeError, ValueError, OverflowError):
        # 统计接口只读，错误状态直接给面板，不能通过写日志改变被统计的目录。
        return {**out, "status": "error"}
    return {**out, "status": "ready"}


def work_root() -> str:
    return config.WX_WORK_DIR or wx_source.default_work_dir()


def _cache_overlaps_data(root: Path, data: Path) -> bool:
    return data.is_relative_to(root) or root.is_relative_to(data / "updates")


def account_dirs(cleanup: _Cleanup | None = None) -> list[str]:
    """缓存根目录下按账号分的子目录（本机只有一个登录账号，但结构如此）。"""
    root = work_root()
    if _cache_overlaps_data(Path(root).resolve(), Path(config.data_dir()).resolve()):
        if cleanup:
            cleanup.error = "缓存目录与数据或更新目录重叠，请先设置独立的缓存目录"
        return []
    return [entry.path for entry in _entries(root, cleanup) if entry.is_dir(follow_symlinks=False)]


def log_stats() -> dict:
    path = config.LOG_FILE
    try:
        backups = logging_setup.rotated_logs(path)
    except FileNotFoundError:
        backups = []
    files = [{"name": os.path.basename(p), "bytes": _file_size(p)} for p in backups]
    return {
        "path": path,
        "bytes": _file_size(path),
        "rotated_bytes": sum(f["bytes"] for f in files),
        "rotated_files": len(files),
        "files": files,
        "max_mb": config.LOG_MAX_MB,
        "backup_count": config.LOG_BACKUP_COUNT,
    }


def messages_stats() -> dict:
    return {"oldest": 0, "newest": 0, **_database_stats("messages.db")}


def msg_ids_stats() -> dict:
    return _database_stats("msg_ids.db")


def images_stats() -> dict:
    total = files = 0
    for d in account_dirs():
        size, count = _walk_size(os.path.join(d, _IMAGE_SUBDIR))
        total += size
        files += count
    return {"bytes": total, "files": files}


def wx_cache_stats() -> dict:
    """解密出来的库（图片缓存在 images 子目录里，单独算）。"""
    total = files = 0
    for d in account_dirs():
        size, count = _walk_size(d, skip_dirs=(_IMAGE_SUBDIR,))
        total += size
        files += count
    return {"bytes": total, "files": files, "root": work_root()}


def _is_staging(entry: os.DirEntry) -> bool:
    """只认更新器创建的顶层暂存文件和解包目录，不按名称递归匹配备份里的文件。"""
    if entry.is_dir(follow_symlinks=False):
        if re.fullmatch(r"apply-stage-[a-f0-9]{24}", entry.name):
            return True
        match = re.fullmatch(r"staging-([0-9.]+)-[a-f0-9]{8}", entry.name)
    else:
        if entry.name in ("pending.json", "pending.json.tmp"):
            return True
        match = re.fullmatch(r"Flandora-v([0-9.]+)\.zip(?:\.part)?", entry.name)
    return bool(match and update_check.parse_version(match[1]))


def updates_stats() -> dict:
    path = os.path.join(config.data_dir(), "updates")
    size = files = cleanable_bytes = cleanable_files = 0
    for entry in _entries(path):
        if entry.is_dir(follow_symlinks=False):
            length, count = _walk_size(entry.path)
        else:
            length, count = _file_size(entry.path), 1
        size += length
        files += count
        if _is_staging(entry):
            cleanable_bytes += length
            cleanable_files += count
    return {
        "path": path,
        "bytes": size,
        "files": files,
        "cleanable_bytes": cleanable_bytes,
        "cleanable_files": cleanable_files,
    }


def overview() -> dict:
    """整页要用的数字一次算完。"""
    data_dir = config.data_dir()
    logs = log_stats()
    messages = messages_stats()
    msg_ids = msg_ids_stats()
    images = images_stats()
    cache = wx_cache_stats()
    cache["external"] = not Path(cache["root"]).resolve().is_relative_to(Path(data_dir).resolve())
    cache_bytes = images["bytes"] + cache["bytes"]
    updates = updates_stats()
    total_bytes, total_files = _walk_size(data_dir)
    parts = (
        logs["bytes"]
        + logs["rotated_bytes"]
        + messages["bytes"]
        + msg_ids["bytes"]
        + (0 if cache["external"] else cache_bytes)
        + updates["bytes"]
    )
    return {
        "data_dir": data_dir,
        "total_bytes": total_bytes,
        "total_files": total_files,
        "external_bytes": cache_bytes if cache["external"] else 0,
        "other_bytes": max(0, total_bytes - parts),
        "logs": logs,
        "messages": messages,
        "msg_ids": msg_ids,
        "images": images,
        "wx_cache": cache,
        "updates": updates,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


# ---------- 清理 ----------


@dataclass
class _Cleanup:
    removed_files: int = 0
    freed_bytes: int = 0
    failed_files: int = 0
    failed_dirs: int = 0
    error: str = ""
    redecrypt_error: str = ""

    def remove(self, entry: os.DirEntry, *, keep_dirs: bool = False) -> None:
        if entry.is_dir(follow_symlinks=False):
            for child in _entries(entry.path, self):
                self.remove(child, keep_dirs=keep_dirs)
            if not keep_dirs:
                try:
                    os.rmdir(entry.path)
                except FileNotFoundError:
                    pass
                except OSError:
                    self.failed_dirs += 1
            return
        try:
            size = entry.stat(follow_symlinks=False).st_size
            os.remove(entry.path)
        except FileNotFoundError:
            return
        except OSError:
            self.failed_files += 1
            return
        self.removed_files += 1
        self.freed_bytes += size


def clean_images() -> dict:
    """删图片解码缓存。下次要看同一张图时会重新解，收消息不受影响。"""
    cleanup = _Cleanup()
    for d in account_dirs(cleanup):
        for entry in _entries(os.path.join(d, _IMAGE_SUBDIR), cleanup):
            cleanup.remove(entry)
    return asdict(cleanup)


def clean_wx_cache() -> dict:
    """删解密副本，然后立刻强制重解一遍，免得消息通道一直报「尚未解密」。"""
    cleanup = _Cleanup()
    for d in account_dirs(cleanup):
        for entry in _entries(d, cleanup):
            if os.path.normcase(entry.name) != _IMAGE_SUBDIR:
                cleanup.remove(entry, keep_dirs=True)
    out = asdict(cleanup)
    if cleanup.error:
        return out
    store = RUNTIME.store
    if store is None:
        out["note"] = "收件源未运行，下次启动时将重建缓存。"
        return out
    try:
        rebuilt = store.refresh(force=True)
    except Exception as e:  # noqa: BLE001 - 重新解密失败要照实回给面板
        log.error("清理缓存后重建失败：%s", type(e).__name__)
        out["redecrypt_error"] = "微信数据缓存重建失败，请检查收件源状态后重启桥接"
        return out
    if not rebuilt or not store._decrypted:
        out["redecrypt_error"] = "缓存重建没有得到可用的库，消息通道可能已经断开"
    return out


def clean_updates() -> dict:
    """更新任务完成后清暂存；下载、安装或回滚进行中时不动任务文件。"""
    if not RUNTIME.update_lock.acquire(blocking=False):
        return {
            "removed_files": 0,
            "freed_bytes": 0,
            "error": "更新任务正在进行，暂不能清理更新文件",
        }
    try:
        if updater.transaction_active(strict=True):
            return {
                "removed_files": 0,
                "freed_bytes": 0,
                "error": "更新脚本仍在安装或回滚，暂不能清理更新文件",
            }
        return _clean_updates_locked()
    except updater.UpdateError as exc:
        return {"removed_files": 0, "freed_bytes": 0, "error": str(exc)}
    finally:
        RUNTIME.update_lock.release()


def _clean_updates_locked() -> dict:
    """调用方已取得更新锁，删已下载待安装的包（含登记文件）。"""
    cleanup = _Cleanup()
    for entry in _entries(updater.updates_dir(), cleanup):
        if _is_staging(entry):
            cleanup.remove(entry)
    return asdict(cleanup)


def clean_old_logs() -> dict:
    """删掉超出保留份数的历史日志，留下编号最小（最新）的那几份。

    正在写入的 flandora.log 不在候选里，不会被碰到。
    """
    keep = max(0, int(config.LOG_BACKUP_COUNT))
    return {"redecrypt_error": "", **logging_setup.clean_old_logs(config.LOG_FILE, keep)}


def rotate_log() -> dict:
    """立刻轮转一次：当前文件改名成 .1，旧份依次后退，超出的删掉。"""
    handler = config.LOG_HANDLER
    if handler is None:
        return {
            "removed_files": 0,
            "freed_bytes": 0,
            "redecrypt_error": "",
            "note": "未启用文件日志，无法轮转。",
        }
    handler.acquire()
    try:
        handler.doRollover()
    except Exception as e:  # noqa: BLE001 - 轮转失败要说清而不是假装成功
        log.error("日志轮转失败：%s", e)
        return {"removed_files": 0, "freed_bytes": 0, "error": "日志轮转失败，请检查文件占用情况"}
    finally:
        handler.release()
    pruned = clean_old_logs()
    log.info("日志已轮转，清理历史份 %s 个", pruned["removed_files"])
    return {**pruned, "redecrypt_error": "", "note": "日志已轮转"}


# ---------- 消息存档 ----------


class InvalidRetention(ValueError):
    """保留天数不合法；校验在打开存档前完成。"""


def messages_prune(days: int) -> dict:
    """删掉 N 天前的存档。被删掉的 ``message_id`` 以后撤回/引用会取不到原文。"""
    if type(days) is not int:
        raise InvalidRetention("保留天数必须是整数")
    if not 1 <= days <= 3650:
        raise InvalidRetention("保留天数取 1–3650")
    cutoff = time.time() - days * 86400
    before_bytes = _file_size(os.path.join(config.data_dir(), "messages.db"))
    store = ob_store.message_store()
    removed = store.prune_before(cutoff)
    log.info("消息存档清理：删掉 %s 条 %s 天前的记录", removed, days)
    return {
        "removed_rows": removed,
        "days": days,
        "bytes": before_bytes,
        "rows": store.count(),
    }


def messages_clear() -> dict:
    """清空整个存档。"""
    store = ob_store.message_store()
    removed = store.clear()
    log.info("消息存档已清空：%s 条", removed)
    return {"removed_rows": removed, "rows": store.count()}


def messages_vacuum() -> dict:
    """重写库文件，把删掉的行腾出来的空间还给系统。"""
    store = ob_store.message_store()
    before = _file_size(os.path.join(config.data_dir(), "messages.db"))
    store.vacuum()
    after = _file_size(os.path.join(config.data_dir(), "messages.db"))
    return {"bytes_before": before, "bytes_after": after, "freed_bytes": max(0, before - after)}
