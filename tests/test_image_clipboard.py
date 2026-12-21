"""用合成图片和进程内内存块核对剪贴板格式、归属与句柄移交。"""

import ctypes
import io
import struct
from unittest.mock import Mock, call

import pytest
from PIL import Image

from flandora.win32 import image_clipboard as clip

HTML = 0xC001
OWNER = 17


def test_formats_share_white_backed_first_frame_and_snapshot(tmp_path):
    source = tmp_path / "source.png"
    first = Image.new("RGBA", (2, 1), (255, 0, 0, 0))
    first.putpixel((1, 0), (0, 0, 255, 128))
    first.save(source, save_all=True, append_images=[Image.new("RGBA", first.size, "green")])
    rgb = clip._render(str(source))
    snapshot = tmp_path / "图片 #1.png"
    rgb.save(snapshot)
    user = Mock()
    user.RegisterClipboardFormatW.return_value = HTML
    formats = clip._formats(user, rgb, snapshot)

    user.RegisterClipboardFormatW.assert_called_once_with("HTML Format")
    assert set(formats) == {clip.CF_DIB, HTML, clip.CF_HDROP}
    with Image.open(io.BytesIO(formats[clip.CF_DIB])) as dib, Image.open(snapshot) as png:
        assert dib.format == "DIB" and dib.mode == png.mode == "RGB"
        assert dib.size == png.size == first.size
        assert dib.tobytes() == png.tobytes() == bytes((255, 255, 255, 127, 127, 255))

    drop = formats[clip.CF_HDROP]
    assert struct.unpack_from("<IiiII", drop) == (20, 0, 0, 0, 1)
    assert drop[20:].decode("utf-16-le") == str(snapshot) + "\0\0"
    html = formats[HTML]
    offsets = {k: int(v) for k, v in (line.split(b":") for line in html.splitlines()[1:5])}
    fragment = html[offsets[b"StartFragment"] : offsets[b"EndFragment"]]
    assert fragment == f'<img src="{snapshot.as_uri()}">'.encode("ascii")
    assert html[offsets[b"StartHTML"] : offsets[b"EndHTML"]] == (
        b"<html><body><!--StartFragment-->" + fragment + b"<!--EndFragment--></body></html>"
    )
    assert html[offsets[b"EndHTML"] :] == b"\0"


@pytest.fixture
def clipboard():
    user, kernel = Mock(), Mock()
    blocks, data = {}, {}

    def allocate(flags, size):
        handle = len(blocks) + 1
        blocks[handle] = ctypes.create_string_buffer(size + 4)  # 模拟分配器对齐填充
        return handle

    def empty():
        data.clear()
        return True

    kernel.GlobalAlloc.side_effect = allocate
    kernel.GlobalLock.side_effect = lambda handle: ctypes.addressof(blocks[handle])
    kernel.GlobalSize.side_effect = lambda handle: ctypes.sizeof(blocks[handle])
    user.GetClipboardOwner.return_value = OWNER
    user.EmptyClipboard.side_effect = empty
    user.SetClipboardData.side_effect = data.setdefault
    user.GetClipboardData.side_effect = data.get
    formats = {clip.CF_DIB: b"dib", HTML: b"html", clip.CF_HDROP: b"file"}
    return user, kernel, blocks, data, formats


def test_matches_stops_before_reading_another_owners_data(clipboard):
    user, kernel, _, _, formats = clipboard
    clip._publish(user, kernel, OWNER, formats)
    user.GetClipboardOwner.return_value = OWNER + 1
    assert not clip._matches(user, kernel, OWNER, formats)
    user.GetClipboardData.assert_not_called()


@pytest.mark.parametrize("changed", [clip.CF_DIB, HTML, clip.CF_HDROP])
def test_matches_rejects_same_size_change_in_each_format(clipboard, changed):
    user, kernel, blocks, data, formats = clipboard
    clip._publish(user, kernel, OWNER, formats)
    kernel.GlobalFree.assert_not_called()
    assert clip._matches(user, kernel, OWNER, formats)
    blocks[data[changed]][len(formats[changed]) - 1] = b"!"
    assert not clip._matches(user, kernel, OWNER, formats)
    assert kernel.GlobalUnlock.call_args_list == kernel.GlobalLock.call_args_list


def test_partial_publish_clears_clipboard_and_frees_only_pending_handles(clipboard):
    user, kernel, _, data, formats = clipboard
    user.SetClipboardData.side_effect = lambda fmt, handle: (
        0 if fmt == HTML else data.setdefault(fmt, handle)
    )
    with pytest.raises(OSError, match="无法写入完整"):
        clip._publish(user, kernel, OWNER, formats)
    assert not data
    assert user.SetClipboardData.call_args_list == [call(clip.CF_DIB, 1), call(HTML, 2)]
    assert sorted(c.args[0] for c in kernel.GlobalFree.call_args_list) == [2, 3]
    user.CloseClipboard.assert_called_once_with()
