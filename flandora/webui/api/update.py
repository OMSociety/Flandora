"""更新组：查新、带进度下载、安装握手、放弃待安装包与重启结果读取。

面板只编排；网络、摘要校验和事务脚本在 ``update_check`` 与 ``updater``。
同一进程内更新动作使用 ``RUNTIME.update_lock`` 串行，安装脚本就绪后才退出桥接。
"""

import logging
import os
import secrets
import shutil
import subprocess
import threading
import time

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from ... import __version__
from ...runtime import RUNTIME

log = logging.getLogger("flandora")

router = APIRouter()

ROUTES: dict[str, dict[str, str]] = {
    "/api/update/notes": {"GET": "call", "POST": "call"},
    "/api/update/status": {"GET": "call"},
    "/api/update/check": {"POST": "call"},
    "/api/update/download": {"POST": "defer"},
    "/api/update/install": {"POST": "defer"},
    "/api/update/cancel": {"POST": "call"},
}

DEFER_REASONS: dict[str, str] = {
    "POST /api/update/download": "会真的从 GitHub 下载安装包并解压到 data/updates",
    "POST /api/update/install": "会拉起替换脚本并结束本进程",
}


def _idle_job() -> dict:
    return {"phase": "idle", "version": "", "message": "", "received": 0, "total": None}


def _begin_action():
    """取得进程内动作锁；新进程也拒绝碰仍在运行的交接事务拥有的文件。"""
    from ... import updater

    if not RUNTIME.update_lock.acquire(blocking=False):
        return JSONResponse({"ok": False, "error": "已有更新任务正在进行，请等待当前操作结束"}, 409)
    if updater.transaction_active():
        RUNTIME.update_lock.release()
        return JSONResponse({"ok": False, "error": "更新脚本正在安装或回滚，请等待它结束"}, 409)
    return None


def _same_install(job: dict, result: dict) -> bool:
    return job.get("token") == result["token"] and job.get("version") == result["version"]


def _failure_detail(job: dict, result: dict | None) -> str:
    if result and result["phase"] in {"failed", "rolled_back"} and _same_install(job, result):
        return result["message"].strip()
    return ""


def _current_job() -> dict:
    """新进程从安装脚本的结果恢复；本进程进行中的任务优先于旧结果。"""
    from ... import updater

    job = RUNTIME.update_job.copy()
    result = updater.read_result()
    if result and job.get("phase") == "failed":
        # 脚本退出与结果文件可读的时间不一定相同，轮询时允许补齐本次失败详情。
        job["message"] = _failure_detail(job, result) or job.get("message", "")
    elif result:
        handoff = job.get("phase") in {"installing", "restarting"} and _same_install(job, result)
        if not job or handoff:
            phase = result["phase"]
            if phase == "restarting" and job.get("phase") not in {"installing", "restarting"}:
                if not updater._process_alive(result["pid"]):
                    phase = "failed"
            if phase == "success" and result["version"] != __version__:
                phase = "idle"
            job = {
                "phase": phase,
                "version": result["version"],
                "message": result["message"]
                if phase == result["phase"]
                else "更新脚本已退出，请检查更新日志后再操作。",
                "received": 0,
                "total": None,
            }
    if not job:
        return _idle_job()
    return {**_idle_job(), **job, "token": job.get("token", "")}


def _notes(*, acknowledge: bool = False):
    from ... import release_notes, updater

    try:
        state = release_notes.status(acknowledge=acknowledge)
    except (OSError, ValueError, updater.UpdateError) as exc:
        log.warning("[更新日志] 无法读写阅读进度：%s", exc)
        return JSONResponse({"ok": False, "error": "无法读写更新日志的阅读进度"}, 409)
    if acknowledge and state["waiting"]:
        return JSONResponse({"ok": False, "error": "更新尚未完成"}, 409)
    return {"ok": True, **state}


@router.get("/api/update/notes")
def api_release_notes():
    return _notes()


@router.post("/api/update/notes")
def api_read_release_notes(body: dict):
    if body.get("version") != __version__:
        return JSONResponse({"ok": False, "error": "版本不一致，请刷新面板"}, 409)
    return _notes(acknowledge=True)


@router.get("/api/update/status")
def api_update_status():
    """当前版本、安装形态、待安装包、可下载版本和当前任务快照。"""
    from ... import update_check, updater

    available = RUNTIME.update_available
    latest = None
    if available:
        version = available.get("version") or available.get("latest")
        if update_check.parse_version(version):
            latest = {
                "version": version,
                "latest": version,
                "current": __version__,
                "url": available.get("url") or f"{update_check.RELEASES_PAGE}/tag/v{version}",
            }
    return {
        "ok": True,
        "mode": updater.install_mode(),
        "current": __version__,
        "app_dir": updater.app_dir(),
        "app_dir_writable": updater.can_write_app_dir(),
        "latest": latest,
        "newer": bool(latest and update_check.is_newer(latest["version"], __version__)),
        "pending": updater.pending(),
        "job": _current_job(),
    }


@router.post("/api/update/check")
def api_update_check():
    """现查一次 GitHub 正式发布页；失败时返回原因，不假装是最新。"""
    from ... import update_check, updater

    try:
        info = updater.latest_release()
    except updater.UpdateError as e:
        return JSONResponse({"ok": False, "error": str(e)}, 502)
    newer = update_check.is_newer(info["version"], __version__)
    RUNTIME.update_available = (
        {
            "latest": info["version"],
            "version": info["version"],
            "current": __version__,
            "url": info["url"],
        }
        if newer
        else None
    )
    return {"ok": True, "latest": info, "newer": newer, "current": __version__}


def _set_progress(received: int, total: int) -> None:
    job = RUNTIME.update_job
    job.update(received=received, total=total if total > 0 else None)
    RUNTIME.update_job = job


def _download_and_stage() -> dict:
    from ... import update_check, updater

    info = updater.latest_release()
    version = info["version"]
    if not update_check.is_newer(version, __version__):
        raise updater.UpdateError(f"当前已经是 {__version__}，没有更新的版本")
    RUNTIME.update_job = {
        "phase": "downloading",
        "version": version,
        "message": "正在下载安装包",
        "received": 0,
        "total": None,
    }
    archive = os.path.join(updater.updates_dir(), f"Flandora-v{version}.zip")
    updater.download(
        info["asset"], archive, progress=_set_progress, expected_sha256=info.get("sha256")
    )
    RUNTIME.update_job = {
        "phase": "staging",
        "version": version,
        "message": "正在校验并解压安装包",
        "received": 0,
        "total": None,
    }
    return updater.stage(archive, version, info["sha256"])


@router.post("/api/update/download")
def api_update_download():
    """下载并解压到 data/updates；查询进度不等待锁，更新动作互斥。"""
    from ... import updater

    refused = _begin_action()
    if refused:
        return refused
    RUNTIME.update_job = {
        "phase": "downloading",
        "version": "",
        "message": "正在查询最新版本",
        "received": 0,
        "total": None,
    }
    try:
        updater.clear_result()
        info = _download_and_stage()
    except updater.UpdateError as e:
        job = RUNTIME.update_job
        job.update(phase="failed", message=str(e))
        RUNTIME.update_job = job
        return JSONResponse({"ok": False, "error": str(e), "job": job}, 502)
    except Exception:
        message = "下载或暂存失败，详细原因见运行日志"
        job = RUNTIME.update_job
        job.update(phase="failed", message=message)
        RUNTIME.update_job = job
        log.exception("[更新] 下载或暂存失败")
        return JSONResponse({"ok": False, "error": message, "job": job}, 500)
    else:
        job = RUNTIME.update_job
        job.update(phase="ready", message="安装包已下载并暂存")
        RUNTIME.update_job = job
        return {"ok": True, "pending": info, "job": job}
    finally:
        RUNTIME.update_lock.release()


def _wait_ready(process, ready: str, timeout: float = 15.0) -> bool:
    """脚本写入自身 PID 才算交接成立；脚本提前退出时立即失败。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with open(ready, encoding="utf-8") as fh:
                pid = fh.read().strip()
            if pid.isdigit() and int(pid) == process.pid:
                return True
        except OSError:
            pass
        if process.poll() is not None:
            return False
        time.sleep(0.05)
    return False


def _exit_soon() -> None:
    timer = threading.Timer(0.8, lambda: os._exit(0))
    timer.daemon = True
    timer.start()


@router.post("/api/update/install")
def api_update_install():
    """启动事务脚本，确认它接手后才退出桥接；响应中断不会重放安装。"""
    from ... import update_check, updater

    refused = _begin_action()
    if refused:
        return refused
    handed_off = False
    try:
        info = updater.pending()
        if not info:
            return JSONResponse({"ok": False, "error": "还没有下载好的安装包"}, 400)
        if updater.install_mode() != "frozen":
            return JSONResponse(
                {
                    "ok": False,
                    "error": "源码模式没有可替换的安装目录：请在仓库里 git pull 后重装依赖",
                },
                400,
            )
        if not updater.can_write_app_dir():
            return JSONResponse(
                {
                    "ok": False,
                    "error": "程序目录不可写，请从发行版页面下载安装包并手动更新。",
                },
                400,
            )
        if not update_check.is_newer(info["version"], __version__):
            return JSONResponse(
                {"ok": False, "error": f"当前已经是 {__version__}，不需要重装这个版本"}, 400
            )
        token = secrets.token_hex(12)
        ready = updater.ready_path(token)
        try:
            os.remove(ready)
        except FileNotFoundError:
            pass
        updater.clear_result()
        RUNTIME.update_job = {
            "phase": "installing",
            "version": info["version"],
            "message": "正在准备安装并重启",
            "received": 0,
            "total": None,
            "token": token,
        }
        script = updater.write_swap_script(info, token=token)
        command = [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            script,
        ]
        # Windows PowerShell 5.1 在 DETACHED_PROCESS 下可能未执行脚本就以 0 退出。
        # 使用无窗口控制台，让脚本能在桥接退出后继续运行。
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        process = subprocess.Popen(
            command,
            creationflags=flags,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        ready_received = _wait_ready(process, ready)
        exit_code = process.poll()
        if exit_code is not None:
            log.warning("[更新] PowerShell 在交接前退出，退出码 %s：%s", exit_code, script)
            raise updater.UpdateError(
                f"更新脚本提前退出（退出码 {exit_code}），程序未替换。请从发行版页面下载安装包，退出程序后覆盖安装。"
            )
        if not ready_received:
            process.terminate()
            raise updater.UpdateError(
                "等待更新脚本就绪超时，程序未替换。请重试或从发行版页面下载安装包。"
            )
        RUNTIME.update_job = {
            **RUNTIME.update_job,
            "phase": "restarting",
            "message": "正在退出并安装，完成后会自动重启",
        }
        handed_off = True
        _exit_soon()
        log.info("[面板] 更新脚本已接手，准备退出：%s", script)
        return {
            "ok": True,
            "script": script,
            "message": "正在安装并重启，完成后会自动确认新版面板",
        }
    except (updater.UpdateError, OSError) as e:
        job = RUNTIME.update_job
        detail = (
            _failure_detail(job, updater.read_result()) if job.get("phase") == "installing" else ""
        )
        job.update(phase="failed", message=detail or str(e))
        RUNTIME.update_job = job
        return JSONResponse({"ok": False, "error": job["message"], "job": job}, 502)
    finally:
        if not handed_off:
            RUNTIME.update_lock.release()


@router.post("/api/update/cancel")
def api_update_cancel():
    """放弃待安装的暂存目录与登记；下载或安装进行中时拒绝。"""
    from ... import updater

    refused = _begin_action()
    if refused:
        return refused
    try:
        info = updater.pending()
        if info and info.get("staging"):
            shutil.rmtree(info["staging"], ignore_errors=True)
            if os.path.isdir(info["staging"]):
                return JSONResponse({"ok": False, "error": "暂存文件正在使用，暂不能取消"}, 500)
        updater.clear_pending()
        updater.clear_result()
        RUNTIME.update_job = _idle_job()
        return {"ok": True}
    finally:
        RUNTIME.update_lock.release()
