"""表情缓存解密链路的单元测试（不碰真微信、不读内存）。"""

from __future__ import annotations

import io
import struct
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from flandora import wx_emoticon, wxgf  # noqa: E402

WXID = "wxid_c77x9dap1anl22"
MD5 = "ca2b1e3ba6f378481c9753f55428d6dd"


def test_derive_key_matches_the_known_vector():
    key = wx_emoticon.derive_key(689159559, WXID)
    assert key == bytes.fromhex("d6da8afb77e883b15dafa7ec5a75f871")
    assert len(key) == 16


def test_derive_key_refuses_without_wxid():
    with pytest.raises(wx_emoticon.EmoticonError):
        wx_emoticon.derive_key(1, "")


def test_decrypt_strips_a_full_pkcs7_block(monkeypatch):
    monkeypatch.setattr(
        wx_emoticon, "aes_cbc_decrypt", lambda key, iv, data: b"abc" + bytes([13]) * 13
    )
    assert wx_emoticon.decrypt(b"x" * 16, b"k" * 16) == b"abc"


def test_decrypt_keeps_bytes_when_the_padding_is_invalid(monkeypatch):
    plain = b"abc" + bytes([9]) * 5 + b"\x00" * 8
    monkeypatch.setattr(wx_emoticon, "aes_cbc_decrypt", lambda key, iv, data: plain)
    assert wx_emoticon.decrypt(b"x" * 16, b"k" * 16) == plain


def test_decrypt_refuses_a_length_that_is_not_a_block_multiple(monkeypatch):
    monkeypatch.setattr(wx_emoticon, "aes_cbc_decrypt", lambda key, iv, data: b"")
    with pytest.raises(wx_emoticon.EmoticonError):
        wx_emoticon.decrypt(b"x" * 17, b"k" * 16)


def _wxgf(width: int, height: int, extra: int, kind: int, version: int = 2) -> bytes:
    head = bytearray(b"wxgf")
    head += bytes([19, 0, version])
    head += struct.pack(">H", width) + struct.pack(">H", height) + struct.pack(">H", extra)
    kind_at = 15 if version == 0 else 16
    head += b"\x00" * (kind_at - len(head)) + bytes([kind])
    return bytes(head) + wxgf.HEVC_START + b"\x40\x01\x0c\x01"


def _image_bytes(fmt: str) -> bytes:
    """生成真实可解码的小图，避免把格式签名误当成完整图像。"""
    buffer = io.BytesIO()
    Image.new("RGB", (8, 6), (10, 20, 30)).save(buffer, format=fmt)
    return buffer.getvalue()


def test_parse_wxgf_reads_the_header_fields():
    info = wxgf.parse(_wxgf(240, 240, 6, 0x81))
    assert info["width"] == 240
    assert info["height"] == 240
    assert info["frames"] == 7
    assert info["kind"] == 0x81
    assert info["hevc"].startswith(wxgf.HEVC_START)


def test_parse_wxgf_uses_the_version_0_type_offset():
    info = wxgf.parse(_wxgf(120, 90, 0, 0x40, version=0))
    assert info["kind"] == 0x40
    assert info["frames"] == 1


def test_parse_wxgf_refuses_an_unknown_layout():
    data = bytearray(_wxgf(240, 240, 0, 0x40))
    data[6] = 9
    with pytest.raises(wx_emoticon.EmoticonError):
        wx_emoticon.to_image_bytes(bytes(data))


def test_to_image_bytes_passes_a_png_through():
    png = _image_bytes("PNG")
    for data in (png, png + b"x" * 22):
        assert wx_emoticon.to_image_bytes(data) == (data, "png")

    # 尾部再出现完整的 IEND 也不能掩盖第一个结束块的 CRC 损坏。
    with pytest.raises(wx_emoticon.EmoticonError, match="解码"):
        wx_emoticon.to_image_bytes(png[:-1] + b"\x00" + png[-12:])


def test_to_image_bytes_recognizes_gif_and_jpeg():
    assert wx_emoticon.to_image_bytes(_image_bytes("GIF"))[1] == "gif"
    assert wx_emoticon.to_image_bytes(_image_bytes("JPEG"))[1] == "jpg"


def test_to_image_bytes_recognizes_a_decodable_webp():
    webp = _image_bytes("WEBP")
    assert wx_emoticon.to_image_bytes(webp) == (webp, "webp")


@pytest.mark.parametrize(
    "plain",
    [
        b"\x89PNG\r\n\x1a\n" + b"\x00" * 32,
        b"GIF89a" + b"\x00" * 16,
        b"\xff\xd8\xff" + b"\x00" * 16,
        b"RIFF\x04\x00\x00\x00WEBP",
        _image_bytes("PNG")[:-24],
        _image_bytes("PNG")[:-1],
    ],
)
def test_to_image_bytes_rejects_a_signature_without_a_decodable_image(plain):
    with pytest.raises(wx_emoticon.EmoticonError, match="解码"):
        wx_emoticon.to_image_bytes(plain)


def test_to_image_bytes_rejects_a_riff_container_that_is_not_webp():
    with pytest.raises(wx_emoticon.EmoticonError, match="WebP"):
        wx_emoticon.to_image_bytes(b"RIFF\x04\x00\x00\x00WAVE")


def test_looks_like_image_rejects_ciphertext():
    assert wx_emoticon.looks_like_image(b"GIF89a...")
    assert not wx_emoticon.looks_like_image(b"\xc7\x10\xe3\x32\x34\xd7\xab\x92")


def test_cache_files_looks_under_the_month_directory(tmp_path):
    month = tmp_path / "cache" / "2026-10" / "Emoticon" / MD5[:2]
    month.mkdir(parents=True)
    target = month / MD5
    target.write_bytes(b"cipher")
    assert wx_emoticon.cache_files(tmp_path, MD5) == [target]


def test_cache_files_also_sees_the_business_store(tmp_path):
    target = tmp_path / "business" / "emoticon" / "Persist" / MD5[:2] / MD5
    target.parent.mkdir(parents=True)
    target.write_bytes(b"cipher")
    assert wx_emoticon.cache_files(tmp_path, MD5) == [target]


def test_image_for_returns_an_existing_decoded_file_without_touching_memory(tmp_path, monkeypatch):
    (tmp_path / wx_emoticon.CACHE_MARKER).write_text(f"{wx_emoticon.CACHE_REVISION}\n")
    decoded = tmp_path / f"{MD5}.gif"
    decoded.write_bytes(_image_bytes("GIF"))
    monkeypatch.setattr(wx_emoticon, "find_cache", lambda name, root=None: None)
    path = wx_emoticon.image_for(MD5, cache_dir=str(tmp_path))
    assert path == str(decoded)


def test_image_for_does_not_reuse_a_corrupt_decoded_file(tmp_path, monkeypatch):
    (tmp_path / wx_emoticon.CACHE_MARKER).write_text(f"{wx_emoticon.CACHE_REVISION}\n")
    decoded = tmp_path / f"{MD5}.gif"
    decoded.write_bytes(b"GIF89a" + b"\x00" * 16)
    monkeypatch.setattr(wx_emoticon, "find_cache", lambda name, root=None: None)

    with pytest.raises(wx_emoticon.EmoticonError, match="缓存"):
        wx_emoticon.image_for(MD5, cache_dir=str(tmp_path))


def test_image_for_replaces_a_wrong_format_cache_with_a_valid_source(tmp_path, monkeypatch):
    (tmp_path / wx_emoticon.CACHE_MARKER).write_text(str(wx_emoticon.CACHE_REVISION))
    decoded = tmp_path / f"{MD5}.gif"
    decoded.write_bytes(_image_bytes("PNG"))
    source = tmp_path / "source"
    source.write_bytes(_image_bytes("GIF"))
    monkeypatch.setattr(wx_emoticon, "find_cache", lambda name, root=None: source)

    assert wx_emoticon.image_for(MD5, cache_dir=str(tmp_path)) == str(decoded)
    assert decoded.read_bytes() == source.read_bytes()


def test_image_for_reports_a_missing_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(wx_emoticon, "find_cache", lambda name, root=None: None)
    with pytest.raises(wx_emoticon.EmoticonError, match="缓存"):
        wx_emoticon.image_for(MD5, cache_dir=str(tmp_path))


def test_image_for_starts_a_scan_instead_of_blocking(tmp_path, monkeypatch):
    source = tmp_path / "cache" / "2026-10" / "Emoticon" / MD5[:2] / MD5
    source.parent.mkdir(parents=True)
    source.write_bytes(b"\x00" * 32)
    monkeypatch.setattr(wx_emoticon, "find_cache", lambda name, root=None: source)
    monkeypatch.setattr(wx_emoticon.wx_image_key, "current_wxid", lambda root=None: WXID)
    started = []
    monkeypatch.setattr(
        wx_emoticon, "start_seed_scan", lambda sample, wxid: started.append(wxid) or True
    )
    with pytest.raises(wx_emoticon.EmoticonError, match="扫描"):
        wx_emoticon.image_for(MD5, cache_dir=str(tmp_path / "out"))
    assert started == [WXID]


def test_cache_files_also_sees_the_plain_image_store(tmp_path):
    """图片型表情落在 HttpResource 下，且不按前两位分桶。"""
    target = tmp_path / "cache" / "2026-10" / "HttpResource" / MD5
    target.parent.mkdir(parents=True)
    target.write_bytes(b"\x89PNG\r\n\x1a\n")
    assert wx_emoticon.cache_files(tmp_path, MD5) == [target]


def test_image_for_passes_a_plaintext_cache_through(tmp_path, monkeypatch):
    """缓存里本来就是明文图片时直接落盘，不去碰内存里的 seed。"""
    source = tmp_path / "cache" / "2026-10" / "HttpResource" / MD5
    source.parent.mkdir(parents=True)
    source.write_bytes(_image_bytes("PNG"))
    monkeypatch.setattr(wx_emoticon, "find_cache", lambda name, root=None: source)
    monkeypatch.setattr(wx_emoticon.wx_image_key, "current_wxid", lambda root=None: WXID)
    monkeypatch.setattr(
        wx_emoticon,
        "start_seed_scan",
        lambda sample, wxid: pytest.fail("明文图片不该触发密钥扫描"),
    )
    out = tmp_path / "out"
    path = wx_emoticon.image_for(MD5, cache_dir=str(out))
    assert path == str(out / f"{MD5}.png")
    assert Path(path).read_bytes().startswith(b"\x89PNG")
    # 首次创建的缓存也应当可复用，即使微信侧的源文件已不在。
    monkeypatch.setattr(wx_emoticon, "find_cache", lambda name, root=None: None)
    assert wx_emoticon.image_for(MD5, cache_dir=str(out)) == path


def test_image_for_reports_publish_failure_without_exposing_partial_file(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.write_bytes(_image_bytes("GIF"))
    out = tmp_path / "out"
    out.mkdir()
    marker = out / wx_emoticon.CACHE_MARKER
    marker.write_text(str(wx_emoticon.CACHE_REVISION))
    monkeypatch.setattr(wx_emoticon, "find_cache", lambda name, root=None: source)
    monkeypatch.setattr(wx_emoticon.wx_image_key, "current_wxid", lambda root=None: WXID)

    def busy(pending, target):
        assert pending.parent == out and pending.read_bytes() == source.read_bytes()
        assert target == out / f"{MD5}.gif" and not target.exists()
        raise PermissionError("busy")

    monkeypatch.setattr(Path, "replace", busy)
    with pytest.raises(wx_emoticon.EmoticonError, match="缓存"):
        wx_emoticon.image_for(MD5, cache_dir=str(out))
    assert list(out.iterdir()) == [marker]


def test_image_for_reports_a_bad_frame_as_decode_failure_not_cache_failure(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.write_bytes(_wxgf(8, 6, 0, 0x40))
    monkeypatch.setattr(wx_emoticon, "find_cache", lambda name, root=None: source)
    monkeypatch.setattr(
        wx_emoticon,
        "_run_ffmpeg",
        lambda hevc, args: b"\x89PNG\r\n\x1a\n" + b"\x00" * 32 + _image_bytes("PNG")[-12:],
    )

    with pytest.raises(wx_emoticon.EmoticonError, match="解码") as caught:
        wx_emoticon.image_for(MD5, cache_dir=str(tmp_path / "out"))
    assert "缓存读写" not in str(caught.value)


def test_decode_hevc_says_which_file_is_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(wxgf, "ffmpeg_path", lambda: tmp_path / "nope" / "ffmpeg.exe")
    with pytest.raises(wx_emoticon.EmoticonError, match="tools.{1,2}ffmpeg"):
        wx_emoticon.decode_hevc(b"\x00" * 64)


def test_decode_hevc_reports_the_decoder_error(monkeypatch, tmp_path):
    exe = tmp_path / "ffmpeg.exe"
    exe.write_bytes(b"stub")
    monkeypatch.setattr(wxgf, "ffmpeg_path", lambda: exe)
    monkeypatch.setattr(
        wxgf.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, b"", b"bad stream\n"),
    )
    with pytest.raises(wx_emoticon.EmoticonError, match="bad stream"):
        wx_emoticon.decode_hevc(b"\x00" * 64)


def test_decode_hevc_splits_png_frames_from_one_pipe(monkeypatch, tmp_path):
    exe = tmp_path / "ffmpeg.exe"
    exe.write_bytes(b"stub")
    first = io.BytesIO()
    Image.new("RGB", (8, 6), (10, 20, 30)).save(first, format="PNG")
    second = io.BytesIO()
    Image.new("RGB", (8, 6), (30, 20, 10)).save(second, format="PNG")
    payload = first.getvalue() + second.getvalue()
    monkeypatch.setattr(wxgf, "ffmpeg_path", lambda: exe)
    monkeypatch.setattr(
        wxgf.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, payload, b""),
    )
    frames = wx_emoticon.decode_hevc(b"\x00" * 64)
    assert [frame.size for frame in frames] == [(8, 6), (8, 6)]
    assert frames[0].getpixel((0, 0)) == (10, 20, 30)


def test_decode_hevc_reports_a_timeout(monkeypatch, tmp_path):
    exe = tmp_path / "ffmpeg.exe"
    exe.write_bytes(b"stub")

    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout"))

    monkeypatch.setattr(wxgf, "ffmpeg_path", lambda: exe)
    monkeypatch.setattr(wxgf.subprocess, "run", fake_run)
    with pytest.raises(wx_emoticon.EmoticonError, match="秒"):
        wx_emoticon.decode_hevc(b"\x00" * 64)


def test_decode_gif_asks_ffmpeg_for_a_gif_with_the_source_timing(monkeypatch, tmp_path):
    """动图整段交给 ffmpeg 合成，命令行里不能出现自定的帧间隔。"""
    exe = tmp_path / "ffmpeg.exe"
    exe.write_bytes(b"stub")
    seen = []

    def fake_run(command, **kwargs):
        seen.append(command)
        return subprocess.CompletedProcess(command, 0, _image_bytes("GIF"), b"")

    monkeypatch.setattr(wxgf, "ffmpeg_path", lambda: exe)
    monkeypatch.setattr(wxgf.subprocess, "run", fake_run)
    blob = wx_emoticon.decode_gif(b"\x00" * 64)
    assert blob == _image_bytes("GIF")
    assert seen[0][-7:] == [
        "-filter_complex",
        wx_emoticon.GIF_PALETTE,
        "-loop",
        "0",
        "-f",
        "gif",
        "pipe:1",
    ]
    assert "-r" not in seen[0]


def test_decode_gif_says_when_ffmpeg_output_is_not_a_gif(monkeypatch, tmp_path):
    exe = tmp_path / "ffmpeg.exe"
    exe.write_bytes(b"stub")
    monkeypatch.setattr(wxgf, "ffmpeg_path", lambda: exe)
    monkeypatch.setattr(
        wxgf.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, b"\x89PNG", b""),
    )
    with pytest.raises(wx_emoticon.EmoticonError, match="GIF"):
        wx_emoticon.decode_gif(b"\x00" * 64)


def test_decode_gif_rejects_a_corrupt_second_frame(monkeypatch):
    output = io.BytesIO()
    first = Image.new("RGB", (8, 6), "red")
    second = Image.new("RGB", (8, 6), "blue")
    first.save(output, format="GIF", save_all=True, append_images=[second])
    broken = output.getvalue()[:-6]
    with Image.open(io.BytesIO(broken)) as image:
        image.load()
    monkeypatch.setattr(wx_emoticon, "_run_ffmpeg", lambda hevc, args: broken)
    with pytest.raises(wx_emoticon.EmoticonError, match="解码"):
        wx_emoticon.decode_gif(b"stub")


def test_to_image_bytes_makes_a_gif_from_a_multi_frame_container(monkeypatch):
    gif = _image_bytes("GIF")
    monkeypatch.setattr(wx_emoticon, "decode_gif", lambda hevc: gif)
    monkeypatch.setattr(
        wx_emoticon, "decode_hevc", lambda hevc: pytest.fail("多帧不该再逐帧取 PNG")
    )
    data, ext = wx_emoticon.to_image_bytes(_wxgf(240, 240, 6, 0x81))
    assert (data, ext) == (gif, "gif")


def test_to_image_bytes_keeps_a_single_frame_as_png(monkeypatch):
    frame = Image.new("RGB", (8, 6), (10, 20, 30))
    monkeypatch.setattr(wx_emoticon, "decode_hevc", lambda hevc: [frame])
    monkeypatch.setattr(wx_emoticon, "decode_gif", lambda hevc: pytest.fail("单帧不该走 GIF"))
    data, ext = wx_emoticon.to_image_bytes(_wxgf(8, 6, 0, 0x40))
    assert ext == "png"
    assert Image.open(io.BytesIO(data)).size == (8, 6)


def test_to_image_bytes_reports_an_in_memory_encode_failure(monkeypatch):
    frame = Image.new("RGB", (8, 6), (10, 20, 30))

    def fail_save(*args, **kwargs):
        raise OSError("synthetic encoder failure")

    monkeypatch.setattr(frame, "save", fail_save)
    monkeypatch.setattr(wx_emoticon, "decode_hevc", lambda hevc: [frame])
    with pytest.raises(wx_emoticon.EmoticonError, match="编码"):
        wx_emoticon.to_image_bytes(_wxgf(8, 6, 0, 0x40))


def test_to_image_bytes_falls_back_to_a_gif_when_the_header_undercounts(monkeypatch):
    """头部标一帧、码流里其实多帧：不能把后面的帧丢掉。"""
    gif = _image_bytes("GIF")
    frames = [Image.new("RGB", (8, 6)), Image.new("RGB", (8, 6))]
    monkeypatch.setattr(wx_emoticon, "decode_hevc", lambda hevc: frames)
    monkeypatch.setattr(wx_emoticon, "decode_gif", lambda hevc: gif)
    data, ext = wx_emoticon.to_image_bytes(_wxgf(8, 6, 0, 0x40))
    assert (data, ext) == (gif, "gif")


def test_retire_stale_cache_clears_old_results_and_keeps_other_files(tmp_path):
    old = tmp_path / f"{MD5}.gif"
    old.write_bytes(b"GIF89a")
    keep = tmp_path / "notes.txt"
    keep.write_text("keep")
    wx_emoticon.retire_stale_cache(tmp_path)
    assert not old.exists()
    assert keep.exists()
    assert (tmp_path / wx_emoticon.CACHE_MARKER).read_text().strip() == str(
        wx_emoticon.CACHE_REVISION
    )


def test_retire_stale_cache_leaves_current_results_alone(tmp_path):
    (tmp_path / wx_emoticon.CACHE_MARKER).write_text(f"{wx_emoticon.CACHE_REVISION}\n")
    fresh = tmp_path / f"{MD5}.gif"
    fresh.write_bytes(b"GIF89a")
    wx_emoticon.retire_stale_cache(tmp_path)
    assert fresh.exists()


def test_retire_stale_cache_tolerates_a_missing_directory(tmp_path):
    wx_emoticon.retire_stale_cache(tmp_path / "nope")


def test_image_for_does_not_reuse_a_result_from_an_older_revision(tmp_path, monkeypatch):
    (tmp_path / f"{MD5}.gif").write_bytes(b"GIF89a-old")
    monkeypatch.setattr(wx_emoticon, "find_cache", lambda name, root=None: None)
    monkeypatch.setattr(wx_emoticon.wx_image_key, "current_wxid", lambda root=None: WXID)
    with pytest.raises(wx_emoticon.EmoticonError, match="缓存"):
        wx_emoticon.image_for(MD5, cache_dir=str(tmp_path))


def test_image_for_refuses_a_md5_that_is_not_32_hex():
    with pytest.raises(wx_emoticon.EmoticonError, match="md5"):
        wx_emoticon.image_for("abc", cache_dir=".")


def test_wait_for_seed_returns_none_when_nothing_is_scanning(monkeypatch):
    monkeypatch.setattr(wx_emoticon, "_SCAN_THREAD", None)
    assert wx_emoticon.wait_for_seed(WXID, 0.05) is None


def test_wait_for_seed_picks_up_a_finished_scan(monkeypatch):
    """后台扫到的 seed 落进 _SEEDS 后，等待中的那条消息就能直接用它解图。"""
    monkeypatch.setattr(wx_emoticon, "_SEEDS", {})
    thread = threading.Thread(target=lambda: wx_emoticon._SEEDS.__setitem__(WXID, 689159559))
    monkeypatch.setattr(wx_emoticon, "_SCAN_THREAD", thread)
    thread.start()
    assert wx_emoticon.wait_for_seed(WXID, 2.0) == 689159559


def test_image_for_gives_up_after_the_wait_window(tmp_path, monkeypatch):
    """等不到密钥就如实报「等了 N 秒」，调用方据此退回落占位文本。"""
    source = tmp_path / "cache" / "2026-10" / "Emoticon" / MD5[:2] / MD5
    source.parent.mkdir(parents=True)
    source.write_bytes(b"\x00" * 32)
    monkeypatch.setattr(wx_emoticon, "find_cache", lambda name, root=None: source)
    monkeypatch.setattr(wx_emoticon.wx_image_key, "current_wxid", lambda root=None: WXID)
    monkeypatch.setattr(wx_emoticon, "start_seed_scan", lambda sample, wxid: True)
    monkeypatch.setattr(wx_emoticon, "wait_for_seed", lambda wxid, timeout: None)
    with pytest.raises(wx_emoticon.EmoticonError, match="等了"):
        wx_emoticon.image_for(MD5, cache_dir=str(tmp_path / "out"), wait=0.1)
