"""合成 PE 动态定位及单字节事务测试；进程访问均由 fake backend 承担。"""

import os
import struct
import sys
from dataclasses import replace
from unittest.mock import Mock

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from flandora.win32 import accessibility as a11y

GATE = 0x3000
CODE = 0x1000


def _image_bytes(duplicate=False):
    data = bytearray(0xA00)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 0x80)
    data[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<HH", data, 0x84, 0x8664, 3)
    struct.pack_into("<HH", data, 0x94, 0xF0, 0x2000)
    struct.pack_into("<H", data, 0x98, 0x20B)
    struct.pack_into("<II", data, 0x98 + 32, 0x1000, 0x200)
    struct.pack_into("<II", data, 0x98 + 56, 0x4000, 0x200)
    struct.pack_into("<I", data, 0x98 + 108, 16)
    struct.pack_into("<II", data, 0x98 + 112 + 3 * 8, 0x2100, 36 if duplicate else 24)
    for index, (name, rva, raw, flags) in enumerate(
        (
            (b".text", CODE, 0x200, 0x60000020),
            (b".rdata", 0x2000, 0x600, 0x40000040),
            (b".data", GATE, 0x800, 0xC0000040),
        )
    ):
        offset = 0x188 + index * 40
        data[offset : offset + 8] = name.ljust(8, b"\0")
        struct.pack_into("<IIII", data, offset + 8, 0x200, rva, 0x200, raw)
        struct.pack_into("<I", data, offset + 36, flags)
    data[0x600 : 0x600 + len(a11y.QT_CATEGORY)] = a11y.QT_CATEGORY
    # test rcx,rcx; je +9; cmp byte ptr[rip+gate],0; je +0; ret
    gate_code = (
        b"\x48\x85\xc9\x74\x09\x80\x3d" + struct.pack("<i", GATE - (CODE + 12)) + b"\0\x74\0\xc3"
    )
    data[0x200 : 0x200 + len(gate_code)] = gate_code
    caller = b"\xe8" + struct.pack("<i", CODE - 0x1045)
    if duplicate:
        caller += b"\xe8" + struct.pack("<i", 0x1080 - 0x104A)
    caller += b"\x48\x8d\x15" + struct.pack("<i", 0x2000 - (0x1040 + len(caller) + 7)) + b"\xc3"
    data[0x240 : 0x240 + len(caller)] = caller
    struct.pack_into("<III", data, 0x700, CODE, CODE + len(gate_code), 0x2180)
    struct.pack_into("<III", data, 0x70C, 0x1040, 0x1040 + len(caller), 0x2180)
    if duplicate:
        second = (
            b"\x48\x85\xc9\x74\x09\x80\x3d" + struct.pack("<i", GATE - 0x108C) + b"\0\x74\0\xc3"
        )
        data[0x280 : 0x280 + len(second)] = second
        struct.pack_into("<III", data, 0x718, 0x1080, 0x1080 + len(second), 0x2180)
    data[0x780] = 1
    return bytes(data)


class FakeBackend:
    def __init__(self, path, image):
        self.image = image
        self.module = a11y._Module(0x180000000, image.size, str(path))
        self.handle = object()
        self.closed = []
        self.opened = []
        self.writes = []
        self.gate = b"\x00"
        self.exe_path = r"C:\Weixin\Weixin.exe"
        self.module_list = [self.module]
        self.region_changes = {}
        self.memory_header = image.header
        self.memory_code = image.samples[0][1]
        self.mapping_matches = True
        self.pid_values = iter((55, 55))
        self.write_error = None
        self.rollback_error = False
        self.bad_readback = False
        self.bad_rollback_readback = False
        self.read_error = False
        self.pid_calls = []

    def pid(self, hwnd):
        self.pid_calls.append(hwnd)
        return next(self.pid_values)

    def open(self, pid):
        self.opened.append(pid)
        return self.handle

    def close(self, handle):
        assert handle is self.handle
        self.closed.append(handle)

    def exe(self, handle):
        assert handle is self.handle
        return self.exe_path

    def modules(self, handle):
        assert handle is self.handle
        return self.module_list

    def mapped_matches(self, handle, address, path):
        assert handle is self.handle
        assert path == self.module.path
        return self.mapping_matches

    def region(self, handle, address):
        assert handle is self.handle
        mode = "header"
        protect = 0x02
        if any(
            address == self.module.base + rva and sample_mode == "code"
            for rva, _, sample_mode in self.image.samples
        ):
            mode, protect = "code", 0x20
        if address == self.module.base + GATE:
            mode, protect = "gate", 0x04
        region = a11y._Region(
            address, 0x1000, self.module.base, a11y.MEM_COMMIT, protect, a11y.MEM_IMAGE
        )
        return replace(region, **self.region_changes.get(mode, {}))

    def read(self, handle, address, size):
        assert handle is self.handle
        if self.read_error:
            raise OSError("private-account-name")
        if address == self.module.base:
            return self.memory_header[:size]
        if address == self.module.base + CODE:
            return self.memory_code[:size]
        for rva, data, _ in self.image.samples:
            if address == self.module.base + rva:
                return data[:size]
        assert address == self.module.base + GATE
        assert size == 1
        if self.writes and self.writes[-1][1] == b"\x01" and self.bad_readback:
            return b"\x00"
        if self.writes and self.writes[-1][1] == b"\x00" and self.bad_rollback_readback:
            return b"\x01"
        return self.gate

    def write(self, handle, address, data):
        assert handle is self.handle
        assert address == self.module.base + GATE
        assert data in (b"\x00", b"\x01")
        self.writes.append((address, data))
        if data == b"\x00" and self.rollback_error:
            raise OSError("private-account-name")
        self.gate = data
        if data == b"\x01" and self.write_error:
            raise self.write_error


@pytest.fixture
def fake(tmp_path, monkeypatch):
    path = tmp_path / "Weixin.dll"
    data = _image_bytes()
    path.write_bytes(data)
    backend = FakeBackend(path, a11y._load_image(str(path)))
    monkeypatch.setattr(a11y, "_Backend", lambda: backend)
    return backend


def test_structure_is_located_and_access_is_minimal(fake):
    assert fake.image.gate_rva == GATE
    assert fake.image.samples[0][0] == CODE
    assert a11y.PROCESS_ACCESS == 0x438


def test_existing_capability_does_not_construct_backend(monkeypatch):
    factory = Mock(side_effect=AssertionError("must not touch process"))
    monkeypatch.setattr(a11y, "_Backend", factory)
    assert a11y.enable_for_window(0, lambda: True) is False
    factory.assert_not_called()


def test_initial_verify_exception_is_sanitized_and_no_process_access(fake):
    with pytest.raises(a11y.AccessibilityError, match="回调失败") as error:
        a11y.enable_for_window(123, Mock(side_effect=RuntimeError("private-account-name")))
    assert "private-account-name" not in str(error.value)
    assert fake.opened == []


@pytest.mark.parametrize("hwnd", [0, -1, True, "123", 2**64])
def test_invalid_hwnd_is_rejected(fake, hwnd):
    with pytest.raises(a11y.AccessibilityError, match="句柄无效"):
        a11y.enable_for_window(hwnd, lambda: False)
    assert fake.opened == []


def test_success_is_exact_single_byte_write_and_same_handle(fake):
    verify = Mock(side_effect=(False, True))
    assert a11y.enable_for_window(123, verify) is True
    assert fake.writes == [(fake.module.base + GATE, b"\x01")]
    assert fake.gate == b"\x01"
    assert verify.call_count == 2
    assert fake.pid_calls == [123, 123]
    assert fake.opened == [55]
    assert fake.closed == [fake.handle]


@pytest.mark.parametrize("result", [False, RuntimeError("private-account-name")])
def test_failed_capability_verification_rolls_back_and_closes(fake, result):
    verify = Mock(side_effect=(False, result))
    with pytest.raises(a11y.AccessibilityError) as error:
        a11y.enable_for_window(123, verify)
    assert "private-account-name" not in str(error.value)
    assert [data for _, data in fake.writes] == [b"\x01", b"\x00"]
    assert fake.gate == b"\x00"
    assert fake.closed == [fake.handle]


def test_write_readback_failure_rolls_back(fake):
    fake.bad_readback = True
    verify = Mock(return_value=False)
    with pytest.raises(a11y.AccessibilityError, match="写入回读"):
        a11y.enable_for_window(123, verify)
    assert [data for _, data in fake.writes] == [b"\x01", b"\x00"]
    assert fake.gate == b"\x00"
    assert verify.call_count == 1


def test_write_failure_after_partial_effect_rolls_back(fake):
    fake.write_error = OSError("private-account-name")
    with pytest.raises(a11y.AccessibilityError, match="已回滚"):
        a11y.enable_for_window(123, lambda: False)
    assert fake.gate == b"\x00"
    assert len(fake.writes) == 2
    assert fake.closed == [fake.handle]


@pytest.mark.parametrize("flag", ["rollback_error", "bad_rollback_readback"])
def test_rollback_failure_is_explicit(fake, flag):
    setattr(fake, flag, True)
    with pytest.raises(a11y.AccessibilityError, match="回滚失败.*未确认"):
        a11y.enable_for_window(123, lambda: False)
    assert fake.closed == [fake.handle]


@pytest.mark.parametrize("gate", [b"\x01", b"\x02", b"", b"\x00\x00"])
def test_existing_one_or_invalid_gate_is_rejected_without_write(fake, gate):
    fake.gate = gate
    with pytest.raises(a11y.AccessibilityError):
        a11y.enable_for_window(123, lambda: False)
    assert fake.writes == []
    assert fake.closed == [fake.handle]


@pytest.mark.parametrize(
    "change", ["exe", "missing", "duplicate", "size", "mapping", "header", "code", "pid", "read"]
)
def test_identity_failure_never_writes(fake, change):
    if change == "exe":
        fake.exe_path = r"C:\other.exe"
    elif change == "missing":
        fake.module_list = []
    elif change == "duplicate":
        fake.module_list *= 2
    elif change == "size":
        fake.module_list = [replace(fake.module, size=fake.module.size - 1)]
    elif change == "mapping":
        fake.mapping_matches = False
    elif change == "header":
        fake.memory_header = b"bad"
    elif change == "code":
        fake.memory_code = b"bad"
    elif change == "pid":
        fake.pid_values = iter((55, 56))
    elif change == "read":
        fake.read_error = True
    with pytest.raises(a11y.AccessibilityError) as error:
        a11y.enable_for_window(123, lambda: False)
    assert "private-account-name" not in str(error.value)
    assert fake.writes == []
    assert fake.closed == [fake.handle]


@pytest.mark.parametrize(
    "mode,changes",
    [
        ("gate", {"protect": 0x02}),
        ("gate", {"protect": 0x104}),
        ("gate", {"protect": 0x40}),
        ("gate", {"state": 0x2000}),
        ("gate", {"kind": 0x20000}),
        ("gate", {"allocation": 0x10000}),
        ("gate", {"size": 0}),
        ("code", {"protect": 0x40}),
        ("header", {"protect": 0x01}),
    ],
)
def test_unsafe_page_refused(fake, mode, changes):
    fake.region_changes[mode] = changes
    with pytest.raises(a11y.AccessibilityError, match="页归属或权限"):
        a11y.enable_for_window(123, lambda: False)
    assert fake.writes == []
    assert fake.closed == [fake.handle]


def test_gate_change_before_write_is_refused(fake, monkeypatch):
    original_read = fake.read
    reads = 0

    def read(handle, address, size):
        nonlocal reads
        if address == fake.module.base + GATE:
            reads += 1
            if reads == 2:
                fake.gate = b"\x01"
        return original_read(handle, address, size)

    monkeypatch.setattr(fake, "read", read)
    with pytest.raises(a11y.AccessibilityError, match="gate 在核验期间"):
        a11y.enable_for_window(123, lambda: False)
    assert fake.writes == []


@pytest.mark.parametrize(
    "fault", ["duplicate", "category", "jump", "boundary", "gate", "xref", "relocation"]
)
def test_invalid_or_ambiguous_structure_is_rejected(fake, fault):
    data = bytearray(_image_bytes(duplicate=fault == "duplicate"))
    if fault == "category":
        data[0x630 : 0x630 + len(a11y.QT_CATEGORY)] = a11y.QT_CATEGORY
    elif fault == "jump":
        data[0x204] = 0xF0
    elif fault == "boundary":
        struct.pack_into("<I", data, 0x700, CODE + 1)
    elif fault == "gate":
        struct.pack_into("<i", data, 0x207, 0x2000 - (CODE + 12))
    elif fault == "xref":
        data[0x240] = 0x90
    elif fault == "relocation":
        struct.pack_into("<II", data, 0x98 + 112 + 5 * 8, 0x21A0, 12)
        struct.pack_into("<IIHH", data, 0x7A0, CODE, 12, 0xA007, 0)
    with open(fake.module.path, "wb") as target:
        target.write(data)
    with pytest.raises(a11y.AccessibilityError):
        a11y.enable_for_window(123, lambda: False)
    assert fake.writes == []
    assert fake.closed == [fake.handle]


@pytest.mark.parametrize(
    "offset,fmt,value",
    [
        (0, "H", 0),
        (0x3C, "I", 0xFFFF),
        (0x84, "H", 0x14C),
        (0x86, "H", 0),
        (0x96, "H", 0),
        (0x98, "H", 0x10B),
        (0x98 + 56, "I", 0x1000),
        (0x98 + 60, "I", 1),
        (0x188 + 36, "I", 0xE0000020),
        (0x188 + 40 + 36, "I", 0xE0000040),
        (0x188 + 20, "I", 0xFFFFFF),
    ],
)
def test_invalid_pe_is_rejected_before_memory_access(fake, monkeypatch, offset, fmt, value):
    data = bytearray(_image_bytes())
    struct.pack_into("<" + fmt, data, offset, value)
    with open(fake.module.path, "wb") as target:
        target.write(data)
    with pytest.raises(a11y.AccessibilityError):
        a11y.enable_for_window(123, lambda: False)
    assert fake.writes == []
    assert fake.closed == [fake.handle]


def test_address_overflow_is_rejected(fake):
    fake.module_list = [replace(fake.module, base=0x7FFFFFFFFFFF)]
    with pytest.raises(a11y.AccessibilityError, match="地址超出"):
        a11y.enable_for_window(123, lambda: False)
    assert fake.writes == []


def test_open_failure_does_not_close_unowned_handle(fake, monkeypatch):
    monkeypatch.setattr(fake, "open", Mock(side_effect=OSError("private-account-name")))
    with pytest.raises(a11y.AccessibilityError):
        a11y.enable_for_window(123, lambda: False)
    assert fake.closed == []


def test_loaded_image_base_may_equal_actual_module_base(fake):
    header = bytearray(fake.memory_header)
    struct.pack_into("<Q", header, 0x98 + 24, fake.module.base)
    fake.memory_header = bytes(header)
    assert a11y.enable_for_window(123, Mock(side_effect=(False, True))) is True
    assert len(fake.writes) == 1


def test_arbitrary_loaded_image_base_is_rejected(fake):
    header = bytearray(fake.memory_header)
    struct.pack_into("<Q", header, 0x98 + 24, fake.module.base + 0x10000)
    fake.memory_header = bytes(header)
    with pytest.raises(a11y.AccessibilityError, match="ImageBase"):
        a11y.enable_for_window(123, lambda: False)
    assert fake.writes == []
    assert fake.closed == [fake.handle]


@pytest.mark.parametrize("offset", [0x98 + 23, 0x98 + 32, 0x188 + 36])
def test_image_base_normalization_preserves_other_header_checks(fake, offset):
    header = bytearray(fake.memory_header)
    struct.pack_into("<Q", header, 0x98 + 24, fake.module.base)
    header[offset] ^= 1
    fake.memory_header = bytes(header)
    with pytest.raises(a11y.AccessibilityError, match="PE 头不一致"):
        a11y.enable_for_window(123, lambda: False)
    assert fake.writes == []
    assert fake.closed == [fake.handle]


@pytest.mark.parametrize(
    "fault", ["jump_1", "jump_6", "jump_8", "split_jump", "dead_gate", "dead_caller", "unrelated"]
)
def test_control_flow_and_category_call_are_required(fake, fault):
    data = bytearray(_image_bytes())
    if fault.startswith("jump_"):
        target = int(fault.split("_")[1])
        data[0x204] = (target - 5) & 255
    elif fault == "split_jump":
        data[0x204] = 7
    elif fault == "dead_gate":
        code = bytes(data[0x200:0x20F])
        data[0x200:0x210] = b"\xc3" + code
        struct.pack_into("<i", data, 0x208, GATE - (CODE + 13))
        struct.pack_into("<I", data, 0x704, CODE + 16)
    elif fault == "dead_caller":
        data[0x240] = 0xC3
    elif fault == "unrelated":
        struct.pack_into("<i", data, 0x241, 0x1040 - 0x1045)
    with open(fake.module.path, "wb") as target:
        target.write(data)
    with pytest.raises(a11y.AccessibilityError):
        a11y.enable_for_window(123, lambda: False)
    assert fake.writes == []


def test_keyboard_interrupt_after_write_rolls_back(fake):
    with pytest.raises(KeyboardInterrupt):
        a11y.enable_for_window(123, Mock(side_effect=(False, KeyboardInterrupt())))
    assert fake.gate == b"\x00"
    assert fake.closed == [fake.handle]
