"""普通图片和表情共用的 wxgf 容器解析与 HEVC 解码。"""

import io
import struct
import subprocess
import sys
from pathlib import Path

from PIL import Image

HEVC_START = b"\x00\x00\x00\x01\x40\x01"
DECODE_TIMEOUT = 20.0
MAX_STILL_PIXELS = 16 * 1024 * 1024


class DecodeError(Exception):
    """容器或码流不可用，调用方可尝试同一图片的其他副本。"""


def parse(plain: bytes) -> dict:
    """拆 wxgf 头：画布宽高、帧数、类型与 HEVC 起点。"""
    if not plain.startswith(b"wxgf") or len(plain) < 20:
        raise DecodeError("不是 wxgf 容器")
    version = plain[6]
    if version not in (0, 2):
        raise DecodeError(f"未知的 wxgf 布局版本 {version}")
    width, height, extra = struct.unpack_from(">HHH", plain, 7)
    start = plain.find(HEVC_START)
    if start < 0:
        raise DecodeError("wxgf 里没有 HEVC 数据")
    return {
        "width": width,
        "height": height,
        "frames": extra + 1,
        "kind": plain[15 if version == 0 else 16],
        "hevc": plain[start:],
    }


def ffmpeg_path() -> Path:
    root = (
        Path(sys.executable).resolve().parent
        if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent.parent
    )
    return root / "tools" / "ffmpeg" / "ffmpeg.exe"


def run_ffmpeg(hevc: bytes, args: list[str], *, input_args: tuple[str, ...] = ()) -> bytes:
    """只从标准输入读取 HEVC 裸码流，返回标准输出里的图片字节。"""
    exe = ffmpeg_path()
    if not exe.is_file():
        raise DecodeError("缺少 tools/ffmpeg/ffmpeg.exe，请重新解压发布包")
    command = [
        str(exe),
        "-hide_banner",
        "-loglevel",
        "error",
        *input_args,
        "-f",
        "hevc",
        "-i",
        "pipe:0",
        *args,
    ]
    try:
        done = subprocess.run(
            command, input=hevc, capture_output=True, timeout=DECODE_TIMEOUT, check=False
        )
    except subprocess.TimeoutExpired as exc:
        raise DecodeError(f"HEVC 解码超过 {DECODE_TIMEOUT:g} 秒还没结束") from exc
    except OSError as exc:
        raise DecodeError(f"起不了 ffmpeg：{exc}") from exc
    if done.returncode != 0:
        reason = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise DecodeError(f"HEVC 解码失败：{reason[-1] if reason else done.returncode}")
    return done.stdout


def still_png(plain: bytes) -> bytes:
    """按普通图片的单帧画布输出 PNG，只允许奇数边向上补齐到偶数。"""
    info = parse(plain)
    width, height = info["width"], info["height"]
    if info["frames"] != 1 or info["kind"] != 0x40:
        raise DecodeError("不是已知的 wxgf 静态图片")
    if not 0 < width * height <= MAX_STILL_PIXELS:
        raise DecodeError(f"wxgf 画布尺寸超出范围：{width}×{height}")
    # 容器画布和 HEVC 码流分别声明尺寸，解码器本身也必须限制像素数。
    blob = run_ffmpeg(
        info["hevc"],
        ["-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
        input_args=(
            "-xerror",
            "-err_detect",
            "explode",
            "-max_pixels",
            str(MAX_STILL_PIXELS),
            "-threads",
            "2",
        ),
    )
    # Pillow 的 verify 在读到 IEND 类型时即停止，末尾校验码需单独确认。
    if not blob.endswith(b"\x00\x00\x00\x00IEND\xaeB`\x82"):
        raise DecodeError("HEVC 解码输出缺少 PNG 结束块")
    try:
        with Image.open(io.BytesIO(blob), formats=["PNG"]) as frame:
            if not (
                width <= frame.width <= width + width % 2
                and height <= frame.height <= height + height % 2
            ):
                raise DecodeError(f"HEVC 帧尺寸 {frame.size} 与画布 {width}×{height} 不符")
            frame.verify()
            if frame.size == (width, height):
                return blob
        with Image.open(io.BytesIO(blob), formats=["PNG"]) as frame:
            out = io.BytesIO()
            frame.crop((0, 0, width, height)).save(out, format="PNG")
            return out.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise DecodeError("HEVC 解码输出不是完整的 PNG") from exc
