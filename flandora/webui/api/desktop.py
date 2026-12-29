"""隔离桌面组：状态、起停、结束默认桌面上的微信、实况截图、点击转发。

微信跑在独立桌面 ``FlandoraSandbox`` 上，登录靠截图、点击靠投递客户区坐标；这些
能力全在 ``flandora.wx_desktop``，本组只做 HTTP 编排。``wx_desktop`` 在函数内
import：缺桌面能力的环境（非 Windows）只让这几条端点报错，不影响面板其余部分。
"""

import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response

from ...runtime import events
from .. import deps

log = logging.getLogger("flandora")

router = APIRouter()

ROUTES: dict[str, dict[str, str]] = {
    "/api/desktop/status": {"GET": "call"},
    "/api/desktop/start": {"POST": "defer"},
    "/api/desktop/stop": {"POST": "defer"},
    "/api/desktop/quit-default-wechat": {"POST": "defer"},
    "/api/desktop/screenshot": {"GET": "defer"},
    "/api/desktop/click": {"POST": "defer"},
}

DEFER_REASONS: dict[str, str] = {
    "POST /api/desktop/start": "会在隔离桌面上真的启动一份微信",
    "POST /api/desktop/stop": "会结束隔离桌面上的微信",
    "POST /api/desktop/quit-default-wechat": "会结束用户自己那个桌面上的微信",
    "GET /api/desktop/screenshot": "会截取真实桌面上的窗口画面",
    "POST /api/desktop/click": "会向真实窗口注入鼠标点击",
}


def _module_missing(exc: ImportError) -> JSONResponse:
    """隔离桌面模块导入失败：异常原文只进日志，响应只给原因。"""
    log.error(f"[面板] 隔离桌面模块不可用: {exc}")
    return JSONResponse(
        {"ok": False, "error": "隔离桌面模块不可用（缺依赖或导入失败），详细原因见运行日志"},
        500,
    )


@router.get("/api/desktop/status")
def api_desktop_status(reprobe: bool = False):
    """隔离桌面的运行与登录状态。"""
    try:
        from ... import wx_desktop
    except ImportError as e:
        return _module_missing(e)
    try:
        status = wx_desktop.manager().status(reprobe=reprobe)
    except Exception as e:
        log.error(f"[面板] 读取隔离桌面状态失败: {e}")
        return JSONResponse({"ok": False, "error": "读取隔离桌面状态失败，详细原因见运行日志"}, 500)
    if status["state"] == "chat" and status["login_evidence"] == "uia":
        sender = deps.sender()
        if sender is not None and sender.refresh_isolated_window():
            events.notify_status()
    return {"ok": True, **status}


@router.post("/api/desktop/start")
def api_desktop_start():
    """在隔离桌面上启动微信（已启动时是空操作）。"""
    try:
        from ... import wx_desktop
    except ImportError as e:
        return _module_missing(e)
    mgr = wx_desktop.manager()
    if not mgr.enabled():
        return JSONResponse(
            {
                "ok": False,
                "error": "隔离桌面模式未开启。请在配置里把 isolated_desktop 设为 true，保存后重启桥接。",
            },
            400,
        )
    if not mgr.start():
        return JSONResponse(
            {"ok": False, "error": mgr.status().get("error") or "启动失败，请检查隔离微信状态。"},
            500,
        )
    return api_desktop_status()


@router.post("/api/desktop/stop")
def api_desktop_stop(payload: dict | None = None):
    """结束隔离桌面上的微信并释放桌面（只动本程序启动或接管的那个）。"""
    try:
        from ... import wx_desktop
    except ImportError as e:
        return _module_missing(e)
    instance_id = (payload or {}).get("instance_id")
    if not isinstance(instance_id, str) or not instance_id:
        return JSONResponse({"ok": False, "error": "缺少隔离微信实例标识，请刷新面板后重试。"}, 400)
    try:
        wx_desktop.manager().stop(instance_id=instance_id)
    except wx_desktop.DesktopError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, 409)
    except OSError:
        return JSONResponse(
            {"ok": False, "error": "无法确认隔离微信已关闭，请核对进程和权限。"}, 409
        )
    return {"ok": True, **wx_desktop.manager().status()}


@router.post("/api/desktop/quit-default-wechat")
def api_desktop_quit_default_wechat(payload: dict | None = None):
    """结束默认桌面上（用户自己开着）的微信。

    隔离模式要求微信由本程序启动，但用户桌面上那个微信不会被动——只有点了
    这个接口才结束它，避免静默杀掉用户正在用的微信。
    """
    try:
        from ... import wx_desktop
    except ImportError as e:
        return _module_missing(e)
    target = (payload or {}).get("default_target_id")
    if not isinstance(target, str) or not target:
        return JSONResponse(
            {"ok": False, "error": "缺少默认桌面微信实例标识，请刷新面板后重试。"}, 400
        )
    try:
        killed, failed = wx_desktop.manager().quit_default(target)
    except (OSError, wx_desktop.DesktopError):
        return JSONResponse(
            {
                "ok": False,
                "error": "默认桌面微信实例已变化或无法核实，未执行结束操作，请刷新后重新确认。",
            },
            409,
        )
    if not (killed or failed):
        return JSONResponse({"ok": False, "error": "默认桌面上没有可确认的微信主窗口。"}, 404)
    if failed:
        return JSONResponse(
            {
                "ok": False,
                "killed": killed,
                "failed": failed,
                "error": f"已结束 {killed} 个微信实例，另有 {failed} 个无法确认结束，请检查窗口和权限。",
            },
            409,
        )
    return {"ok": True, "killed": killed}


@router.get("/api/desktop/screenshot")
def api_desktop_screenshot(reprobe: bool = False):
    """隔离桌面上微信窗口的实况截图（PNG）。

    隔离桌面用户看不见，登录必须靠这个画面；二维码与「需在手机上完成登录」
    这类界面都在这里显示。
    """
    try:
        from ... import wx_desktop
    except ImportError as e:
        return _module_missing(e)
    mgr = wx_desktop.manager()
    if not mgr.enabled():
        return JSONResponse({"ok": False, "error": "隔离桌面模式未开启"}, 400)
    png, window_id, frame_id = mgr.preview(reprobe=reprobe)
    if png is None:
        reason = {
            "absent": "微信窗口尚未出现",
            "hidden": "微信窗口已隐藏",
            "minimized": "微信窗口已最小化",
            "ambiguous": "微信主窗口不唯一，暂停预览",
            "unrecognized": "未识别到微信主窗口",
            "unknown": "无法核实微信窗口归属",
            "changed": "微信窗口已变化，请刷新画面",
            "busy": "上一帧仍在获取中，请稍后刷新",
            "draw": "获取微信画面失败，请查看诊断信息"
            if reprobe
            else "后台绘制失败，可手动刷新尝试切屏获取画面。",
            "timeout": "获取微信画面超时",
            "occluded": "无法确认微信窗口完整可见",
            "restore": "无法确认已恢复原桌面，请检查桌面状态",
        }.get(window_id, "获取微信画面失败，请查看诊断信息")
        return JSONResponse({"ok": False, "error": reason}, 404)
    return Response(
        content=png,
        media_type="image/png",
        headers={"Cache-Control": "no-store", "X-Window-Id": window_id, "X-Frame-Id": frame_id},
    )


@router.post("/api/desktop/click")
def api_desktop_click(payload: dict):
    """把画面上的点击转发到隔离桌面上的微信窗口。

    坐标是**客户区坐标**（相对窗口左上角），与 /api/desktop/screenshot 的像素
    一一对应——前端按图片显示尺寸等比换算即可。
    """
    try:
        from ... import wx_desktop
    except ImportError as e:
        return _module_missing(e)
    x, y = payload.get("x"), payload.get("y")
    if type(x) is not int or type(y) is not int:
        return JSONResponse({"ok": False, "error": "x/y 必须是整数"}, 400)
    window_id = payload.get("window_id")
    frame_id = payload.get("frame_id")
    if not all(isinstance(value, str) and value for value in (window_id, frame_id)):
        return JSONResponse({"ok": False, "error": "无法核对窗口和画面，请刷新面板。"}, 400)
    if not wx_desktop.manager().click(x, y, window_id=window_id, frame_id=frame_id):
        return JSONResponse(
            {
                "ok": False,
                "error": "点击未送达，请刷新画面并核对窗口和权限。",
            },
            400,
        )
    return {"ok": True}
