"""以一次粘贴专用的消息窗口持有图片，不依赖剪贴板序号判断内容。"""

import ctypes
import io
import logging
import struct
import tempfile
import time
from contextlib import contextmanager
from ctypes import wintypes as wt
from pathlib import Path

from PIL import Image, ImageOps

CF_DIB = 8
CF_HDROP = 15
HWND_MESSAGE = -3


def _render(path: str) -> Image.Image:
    # DIB 使用首帧、24 位 BGR；先合成白底，避免暴露透明像素下的颜色。
    with Image.open(path) as source:
        frame = ImageOps.exif_transpose(source)
        if (
            "A" in frame.getbands()
            or "transparency" in frame.info
            or getattr(frame.palette, "mode", None) == "RGBA"
        ):
            rgba = frame.convert("RGBA")
            rgb = Image.new("RGB", rgba.size, "white")
            rgb.paste(rgba, mask=rgba.getchannel("A"))
        else:
            rgb = frame.convert("RGB")
        return rgb


def _html(uri: str) -> bytes:
    # CF_HTML 的偏移量是从头部开始的字节数；URI 已按 UTF-8 百分号编码。
    header = (
        b"Version:1.0\r\nStartHTML:%010d\r\nEndHTML:%010d\r\n"
        b"StartFragment:%010d\r\nEndFragment:%010d\r\n"
    )
    prefix = b"<html><body><!--StartFragment-->"
    fragment = f'<img src="{uri}">'.encode("ascii")
    suffix = b"<!--EndFragment--></body></html>"
    start = len(header % (0, 0, 0, 0))
    first = start + len(prefix)
    last = first + len(fragment)
    return header % (start, last + len(suffix), first, last) + prefix + fragment + suffix + b"\0"


def _formats(user, rgb, snapshot: Path):
    # 同时提供位图、文件和 HTML，剪贴板工具无需再补全图片格式。只暴露同一
    # 首帧生成的临时 PNG，不把原文件路径、元数据或其他帧交给粘贴端。
    html = user.RegisterClipboardFormatW("HTML Format")
    if not html:
        raise OSError("无法注册 HTML 剪贴板格式")
    buf = io.BytesIO()
    rgb.save(buf, format="DIB")
    drop = struct.pack("<IiiII", 20, 0, 0, 0, 1) + (str(snapshot) + "\0\0").encode("utf-16-le")
    return {CF_DIB: buf.getvalue(), html: _html(snapshot.as_uri()), CF_HDROP: drop}


def _api():
    # 私有函数对象，不改变其他线程通过 ctypes.windll 使用的签名。
    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user.CreateWindowExW.argtypes = [
        wt.DWORD,
        wt.LPCWSTR,
        wt.LPCWSTR,
        wt.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wt.HWND,
        wt.HMENU,
        wt.HINSTANCE,
        ctypes.c_void_p,
    ]
    user.CreateWindowExW.restype = wt.HWND
    user.DestroyWindow.argtypes = [wt.HWND]
    user.RegisterClipboardFormatW.argtypes = [wt.LPCWSTR]
    user.RegisterClipboardFormatW.restype = wt.UINT
    user.OpenClipboard.argtypes = [wt.HWND]
    user.GetClipboardOwner.restype = wt.HWND
    user.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
    user.SetClipboardData.restype = wt.HANDLE
    user.GetClipboardData.argtypes = [wt.UINT]
    user.GetClipboardData.restype = wt.HANDLE
    kernel.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    kernel.GlobalAlloc.restype = wt.HGLOBAL
    for fn in (kernel.GlobalLock, kernel.GlobalUnlock, kernel.GlobalFree, kernel.GlobalSize):
        fn.argtypes = [wt.HGLOBAL]
    kernel.GlobalLock.restype = ctypes.c_void_p
    kernel.GlobalFree.restype = wt.HGLOBAL
    kernel.GlobalSize.restype = ctypes.c_size_t
    kernel.CreateFileW.argtypes = [
        wt.LPCWSTR,
        wt.DWORD,
        wt.DWORD,
        ctypes.c_void_p,
        wt.DWORD,
        wt.DWORD,
        wt.HANDLE,
    ]
    kernel.CreateFileW.restype = wt.HANDLE
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    return user, kernel


@contextmanager
def _open(user, owner):
    # 剪贴板查看器可能短暂占用，不能持锁等微信读取。
    for attempt in range(6):
        # 处理发给所有者窗口的同步通知，不取走线程队列里的输入消息。
        user.PeekMessageW(ctypes.byref(wt.MSG()), wt.HWND(owner), 0, 0, 0)
        if user.OpenClipboard(owner):
            break
        if attempt == 5:
            raise OSError("剪贴板正被占用")
        time.sleep(0.02)
    try:
        yield
    finally:
        if not user.CloseClipboard():
            raise OSError("无法关闭剪贴板")


def _allocate(kernel, data):
    handle = kernel.GlobalAlloc(0x0042, len(data))  # GMEM_MOVEABLE | GMEM_ZEROINIT
    if not handle:
        raise OSError("无法分配图片内存")
    try:
        ptr = kernel.GlobalLock(handle)
        if not ptr:
            raise OSError("无法写入图片内存")
        try:
            ctypes.memmove(ptr, data, len(data))
        finally:
            kernel.GlobalUnlock(handle)
        return handle
    except BaseException:
        kernel.GlobalFree(handle)
        raise


def _publish(user, kernel, owner, formats):
    pending = {}
    try:
        for fmt, data in formats.items():
            pending[fmt] = _allocate(kernel, data)
        with _open(user, owner):
            if not user.EmptyClipboard():
                raise OSError("无法准备剪贴板")
            for fmt in formats:
                if not user.SetClipboardData(fmt, pending[fmt]):
                    user.EmptyClipboard()
                    raise OSError("无法写入完整的剪贴板图片")
                del pending[fmt]  # 系统接管后即使后续失败也不能释放。
    finally:
        for handle in pending.values():
            kernel.GlobalFree(handle)


def _matches(user, kernel, owner, formats):
    with _open(user, owner):
        if user.GetClipboardOwner() != owner:
            return False
        for fmt, data in formats.items():
            handle = user.GetClipboardData(fmt)
            if not handle or kernel.GlobalSize(handle) < len(data):
                return False
            ptr = kernel.GlobalLock(handle)
            if not ptr:
                return False
            try:
                # 分配块末尾可能有对齐填充，只比较本次写入的有效字节。
                chunk = 1024 * 1024
                for offset in range(0, len(data), chunk):
                    expected = memoryview(data)[offset : offset + chunk]
                    if ctypes.string_at(ptr + offset, len(expected)) != expected:
                        return False
            finally:
                kernel.GlobalUnlock(handle)
        return True


@contextmanager
def _snapshot():
    folder = Path(tempfile.mkdtemp(prefix="flandora-image-")).absolute()
    path = folder / "image.png"
    try:
        yield path
    finally:
        # 微信可能仍在读取。清理失败不改变已确认的发送结果，也不递归删其他文件。
        for attempt in range(4):
            try:
                path.unlink(missing_ok=True)
                folder.rmdir()
                break
            except OSError:
                if attempt == 3:
                    logging.getLogger("flandora").warning(
                        "临时图片未能清理，请检查系统临时目录中的 flandora-image- 目录"
                    )
                else:
                    time.sleep(0.1)


@contextmanager
def image_clipboard(path: str):
    """返回本次写入的核对函数；临时窗口只作为所有者，不显示或接收输入。"""
    user, kernel = _api()
    with _snapshot() as snapshot:
        with _render(path) as rgb, io.BytesIO() as payload:
            rgb.info.clear()
            rgb.save(payload, format="PNG")
            snapshot.write_bytes(payload.getvalue())
            formats = _formats(user, rgb, snapshot)
            # 只共享读权限，防止核对过的路径在粘贴前被写入或替换。
            lock = kernel.CreateFileW(str(snapshot), 0x80000000, 1, None, 3, 0, None)
            if lock in (None, ctypes.c_void_p(-1).value):
                raise OSError("无法锁定临时图片")
            try:
                if snapshot.read_bytes() != payload.getvalue():
                    raise OSError("临时图片已变化")
            except BaseException:
                kernel.CloseHandle(lock)
                raise
        del rgb
        try:
            owner = user.CreateWindowExW(
                0, "STATIC", None, 0, 0, 0, 0, 0, HWND_MESSAGE, None, None, None
            )
            if not owner:
                raise OSError("无法创建剪贴板所有者窗口")
            try:
                _publish(user, kernel, owner, formats)
                yield lambda: _matches(user, kernel, owner, formats)
            finally:
                if not user.DestroyWindow(owner):
                    logging.getLogger("flandora").warning("无法释放图片剪贴板窗口")
        finally:
            if not kernel.CloseHandle(lock):
                logging.getLogger("flandora").warning("无法释放临时图片读锁")
