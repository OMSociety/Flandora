"""为已核验的微信映像启用 UIA 控件；调用方负责串行调用及刷新控件树。

从 PE 异常表确定的函数边界内核验 Qt 无障碍指令结构，唯一候选才允许写入。
写入事务只改变一个数据字节，成功以调用方的能力探测为准。Win32 访问集中在
_Backend，测试可替换该工厂而不访问真实进程。
"""

from __future__ import annotations

import ctypes
import ntpath
import os
import re
import struct
import sys
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass

import capstone
import pefile
from capstone import x86_const

QT_CATEGORY = b"qt.accessibility.core\0"
CODE_NEIGHBORHOOD = 0x20000
MAX_FUNCTION_SIZE = 0x40000
PROCESS_ACCESS = 0x0400 | 0x0010 | 0x0020 | 0x0008
MEM_COMMIT = 0x1000
MEM_IMAGE = 0x1000000


class AccessibilityError(RuntimeError):
    """微信无障碍启用、核验或回滚失败；消息仅含操作信息。"""


@dataclass(frozen=True)
class _Module:
    base: int
    size: int
    path: str


@dataclass(frozen=True)
class _Region:
    base: int
    size: int
    allocation: int
    state: int
    protect: int
    kind: int


@dataclass(frozen=True)
class _Image:
    header: bytes
    size: int
    gate_rva: int
    samples: tuple[tuple[int, bytes, str], ...]


class _ModuleInfo(ctypes.Structure):
    _fields_ = [
        ("base", ctypes.c_void_p),
        ("size", wintypes.DWORD),
        ("entry", ctypes.c_void_p),
    ]


class _MemoryInfo(ctypes.Structure):
    _fields_ = [
        ("base", ctypes.c_void_p),
        ("allocation", ctypes.c_void_p),
        ("allocation_protect", wintypes.DWORD),
        ("partition", wintypes.WORD),
        ("size", ctypes.c_size_t),
        ("state", wintypes.DWORD),
        ("protect", wintypes.DWORD),
        ("kind", wintypes.DWORD),
    ]


class _Backend:
    """按次创建的 ctypes 适配器；持有句柄的生命周期由入口函数管理。"""

    def __init__(self):
        if os.name != "nt" or ctypes.sizeof(ctypes.c_void_p) != 8:
            raise AccessibilityError("微信无障碍启用需要 64 位 Windows Python")
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.psapi = ctypes.WinDLL("psapi", use_last_error=True)
        pointer = ctypes.c_void_p
        dword_ptr = ctypes.POINTER(wintypes.DWORD)
        size_ptr = ctypes.POINTER(ctypes.c_size_t)
        signatures = (
            (self.user, "GetWindowThreadProcessId", [wintypes.HWND, dword_ptr], wintypes.DWORD),
            (self.kernel, "OpenProcess", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], pointer),
            (self.kernel, "CloseHandle", [pointer], wintypes.BOOL),
            (
                self.kernel,
                "QueryFullProcessImageNameW",
                [pointer, wintypes.DWORD, wintypes.LPWSTR, dword_ptr],
                wintypes.BOOL,
            ),
            (
                self.kernel,
                "ReadProcessMemory",
                [pointer, pointer, pointer, ctypes.c_size_t, size_ptr],
                wintypes.BOOL,
            ),
            (
                self.kernel,
                "WriteProcessMemory",
                [pointer, pointer, pointer, ctypes.c_size_t, size_ptr],
                wintypes.BOOL,
            ),
            (
                self.kernel,
                "VirtualQueryEx",
                [pointer, pointer, ctypes.POINTER(_MemoryInfo), ctypes.c_size_t],
                ctypes.c_size_t,
            ),
            (
                self.kernel,
                "QueryDosDeviceW",
                [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD],
                wintypes.DWORD,
            ),
            (
                self.psapi,
                "EnumProcessModulesEx",
                [pointer, pointer, wintypes.DWORD, dword_ptr, wintypes.DWORD],
                wintypes.BOOL,
            ),
            (
                self.psapi,
                "GetModuleFileNameExW",
                [pointer, pointer, wintypes.LPWSTR, wintypes.DWORD],
                wintypes.DWORD,
            ),
            (
                self.psapi,
                "GetMappedFileNameW",
                [pointer, pointer, wintypes.LPWSTR, wintypes.DWORD],
                wintypes.DWORD,
            ),
            (
                self.psapi,
                "GetModuleInformation",
                [pointer, pointer, ctypes.POINTER(_ModuleInfo), wintypes.DWORD],
                wintypes.BOOL,
            ),
        )
        for library, name, args, result in signatures:
            function = getattr(library, name)
            function.argtypes = args
            function.restype = result

    @staticmethod
    def _error(operation: str):
        raise AccessibilityError(f"{operation}失败（Win32 {ctypes.get_last_error()}）")

    def pid(self, hwnd: int) -> int:
        value = wintypes.DWORD()
        if not self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(value)) or not value.value:
            self._error("获取窗口进程")
        return value.value

    def open(self, pid: int):
        handle = self.kernel.OpenProcess(PROCESS_ACCESS, False, pid)
        if not handle:
            self._error("打开微信进程")
        return handle

    def close(self, handle):
        if not self.kernel.CloseHandle(handle):
            self._error("释放微信进程句柄")

    def exe(self, handle) -> str:
        buffer = ctypes.create_unicode_buffer(32768)
        length = wintypes.DWORD(len(buffer))
        if not self.kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(length)):
            self._error("查询进程映像")
        return buffer.value

    def modules(self, handle) -> list[_Module]:
        capacity = 256
        for _ in range(3):
            entries = (ctypes.c_void_p * capacity)()
            needed = wintypes.DWORD()
            if not self.psapi.EnumProcessModulesEx(
                handle, entries, ctypes.sizeof(entries), ctypes.byref(needed), 2
            ):
                self._error("枚举微信模块")
            if needed.value <= ctypes.sizeof(entries):
                break
            capacity = needed.value // ctypes.sizeof(ctypes.c_void_p) + 32
            if capacity > 4096:
                raise AccessibilityError("微信模块数量超出核验边界")
        else:
            raise AccessibilityError("微信模块列表持续变化")
        result = []
        for base in entries[: needed.value // ctypes.sizeof(ctypes.c_void_p)]:
            buffer = ctypes.create_unicode_buffer(32768)
            length = self.psapi.GetModuleFileNameExW(handle, base, buffer, len(buffer))
            if not length or length >= len(buffer):
                self._error("读取模块路径")
            if ntpath.basename(buffer.value).casefold() != "weixin.dll":
                continue
            info = _ModuleInfo()
            if not self.psapi.GetModuleInformation(
                handle, base, ctypes.byref(info), ctypes.sizeof(info)
            ):
                self._error("查询微信模块范围")
            if info.base != base:
                raise AccessibilityError("微信模块基址不一致")
            result.append(_Module(base, info.size, buffer.value))
        return result

    def mapped_matches(self, handle, address: int, path: str) -> bool:
        drive, tail = ntpath.splitdrive(path)
        if len(drive) != 2 or drive[1] != ":":
            return False
        device = ctypes.create_unicode_buffer(32768)
        if not self.kernel.QueryDosDeviceW(drive, device, len(device)):
            self._error("核验模块磁盘设备")
        mapped = ctypes.create_unicode_buffer(32768)
        length = self.psapi.GetMappedFileNameW(handle, address, mapped, len(mapped))
        if not length or length >= len(mapped):
            self._error("查询内存映像路径")
        return mapped.value.casefold() == (device.value + tail).casefold()

    def region(self, handle, address: int) -> _Region:
        info = _MemoryInfo()
        if self.kernel.VirtualQueryEx(
            handle, address, ctypes.byref(info), ctypes.sizeof(info)
        ) != ctypes.sizeof(info):
            self._error("查询模块页权限")
        return _Region(
            info.base or 0, info.size, info.allocation or 0, info.state, info.protect, info.kind
        )

    def read(self, handle, address: int, size: int) -> bytes:
        buffer = ctypes.create_string_buffer(size)
        count = ctypes.c_size_t()
        if (
            not self.kernel.ReadProcessMemory(handle, address, buffer, size, ctypes.byref(count))
            or count.value != size
        ):
            self._error("读取微信模块内存")
        return buffer.raw

    def write(self, handle, address: int, data: bytes):
        if data not in (b"\x00", b"\x01"):
            raise AccessibilityError("无障碍 gate 写入必须是单字节 0 或 1")
        count = ctypes.c_size_t()
        buffer = ctypes.create_string_buffer(data, 1)
        if (
            not self.kernel.WriteProcessMemory(handle, address, buffer, 1, ctypes.byref(count))
            or count.value != 1
        ):
            self._error("写入微信无障碍 gate")


def _section(pe, rva: int, size: int, flags: int):
    matches = [
        section
        for section in pe.sections
        if section.VirtualAddress <= rva
        and rva + size
        <= section.VirtualAddress + max(section.Misc_VirtualSize, section.SizeOfRawData)
        and section.Characteristics & 0xE0000000 == flags
    ]
    return matches[0] if len(matches) == 1 else None


def _locate(pe) -> tuple[int, tuple[tuple[int, bytes, str], ...]]:
    """字节搜索只提供候选；异常表函数内反汇编决定指令边界和操作数。"""
    categories = []
    for section in pe.sections:
        if section.Characteristics & 0xE0000000 == 0x40000000:
            data = section.get_data()
            categories.extend(
                section.VirtualAddress + match.start()
                for match in re.finditer(re.escape(QT_CATEGORY), data)
            )
    if len(categories) != 1:
        raise AccessibilityError("Qt 无障碍分类字符串必须唯一")
    category = categories[0]
    directory = pe.OPTIONAL_HEADER.DATA_DIRECTORY[3]
    if (
        not directory.Size
        or directory.Size % 12
        or _section(pe, directory.VirtualAddress, directory.Size, 0x40000000) is None
    ):
        raise AccessibilityError("Weixin.dll 缺少可核验的异常目录")
    # AMD64 RUNTIME_FUNCTION 每项三个 DWORD；边界核验只需起止 RVA。
    table = pe.get_data(directory.VirtualAddress, directory.Size)
    if len(table) != directory.Size:
        raise AccessibilityError("Weixin.dll 异常目录长度不完整")
    functions = [(start, end) for start, end, _ in struct.iter_unpack("<III", table)]
    if not functions or any(
        start >= end or (index and start < functions[index - 1][1])
        for index, (start, end) in enumerate(functions)
    ):
        raise AccessibilityError("Weixin.dll 缺少可核验的函数边界")
    from bisect import bisect_right

    starts = [start for start, _ in functions]
    decoder = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_64)
    decoder.detail = True
    decoded = {}

    def function_at(rva):
        index = bisect_right(starts, rva) - 1
        if index < 0:
            return None
        start, end = functions[index]
        if (
            not start <= rva < end
            or end - start > MAX_FUNCTION_SIZE
            or _section(pe, start, end - start, 0x60000000) is None
        ):
            return None
        if start not in decoded:
            instructions = list(decoder.disasm(pe.get_data(start, end - start), start))
            if not instructions or instructions[-1].address + instructions[-1].size != end:
                decoded[start] = {}
            else:
                decoded[start] = {instruction.address: instruction for instruction in instructions}
        return decoded[start]

    def reachable(instructions, entry=None):
        if not instructions:
            return set()
        pending = [min(instructions) if entry is None else entry]
        visited = set()
        while pending:
            address = pending.pop()
            if address in visited or address not in instructions:
                continue
            visited.add(address)
            instruction = instructions[address]
            if instruction.group(capstone.CS_GRP_RET) or instruction.id in (
                x86_const.X86_INS_INT3,
                x86_const.X86_INS_UD2,
            ):
                continue
            if instruction.group(capstone.CS_GRP_JUMP):
                if instruction.operands and instruction.operands[0].type == x86_const.X86_OP_IMM:
                    target = instruction.operands[0].imm
                    if (
                        min(instructions) <= target <= max(instructions)
                        and target not in instructions
                    ):
                        return set()
                    pending.append(target)
                if instruction.id == x86_const.X86_INS_JMP:
                    continue
            pending.append(address + instruction.size)
        return visited

    xrefs = []
    raw_candidates = []
    for section in pe.sections:
        if section.Characteristics & 0xE0000000 != 0x60000000:
            continue
        data = section.get_data()
        for match in re.finditer(
            rb"[\x48-\x4f]\x8d[\x05\x0d\x15\x1d\x25\x2d\x35\x3d]....", data, re.DOTALL
        ):
            rva = section.VirtualAddress + match.start()
            if rva + 7 + struct.unpack_from("<i", match.group(), 3)[0] != category:
                continue
            instructions = function_at(rva)
            instruction = instructions.get(rva) if instructions else None
            if (
                instruction
                and instruction.id == x86_const.X86_INS_LEA
                and len(instruction.operands) == 2
            ):
                operand = instruction.operands[1]
                if (
                    operand.type == x86_const.X86_OP_MEM
                    and operand.mem.base == x86_const.X86_REG_RIP
                    and instruction.address + instruction.size + operand.mem.disp == category
                ):
                    xrefs.append(instruction)
        raw_candidates.extend(
            section.VirtualAddress + match.start()
            for match in re.finditer(
                rb"\x48\x85\xc9(?:\x74.|\x0f\x84....)\x80\x3d....\x00(?:\x74.|\x0f\x84....)",
                data,
                re.DOTALL,
            )
        )
    candidates = []
    for rva in raw_candidates:
        nearby = [xref for xref in xrefs if abs(xref.address - rva) <= CODE_NEIGHBORHOOD]
        if not nearby:
            continue
        instructions = function_at(rva)
        if not instructions or rva not in reachable(instructions):
            continue
        gate_start = min(instructions)
        sequence = []
        cursor = rva
        for _ in range(4):
            instruction = instructions.get(cursor)
            if instruction is None:
                break
            sequence.append(instruction)
            cursor += instruction.size
        if len(sequence) != 4 or [item.id for item in sequence] != [
            x86_const.X86_INS_TEST,
            x86_const.X86_INS_JE,
            x86_const.X86_INS_CMP,
            x86_const.X86_INS_JE,
        ]:
            continue
        test, first_jump, compare, second_jump = sequence
        if len(test.operands) != 2 or any(
            operand.type != x86_const.X86_OP_REG or operand.reg != x86_const.X86_REG_RCX
            for operand in test.operands
        ):
            continue
        if len(compare.operands) != 2:
            continue
        memory, immediate = compare.operands
        if (
            memory.type != x86_const.X86_OP_MEM
            or memory.size != 1
            or memory.mem.base != x86_const.X86_REG_RIP
            or memory.mem.index != 0
            or immediate.type != x86_const.X86_OP_IMM
            or immediate.imm != 0
        ):
            continue
        gate = compare.address + compare.size + memory.mem.disp
        if _section(pe, gate, 1, 0xC0000000) is None:
            continue
        if (
            any(
                len(jump.operands) != 1
                or jump.operands[0].type != x86_const.X86_OP_IMM
                or jump.operands[0].imm not in instructions
                for jump in (first_jump, second_jump)
            )
            or first_jump.operands[0].imm != second_jump.operands[0].imm
        ):
            continue
        rejected = reachable(instructions, first_jump.operands[0].imm)
        if not any(instructions[address].group(capstone.CS_GRP_RET) for address in rejected):
            continue
        related = {}
        for xref in nearby:
            caller = function_at(xref.address)
            live = reachable(caller)
            if xref.address not in live:
                continue
            calls = [
                caller[address]
                for address in live
                if caller[address].id == x86_const.X86_INS_CALL
                and len(caller[address].operands) == 1
                and caller[address].operands[0].type == x86_const.X86_OP_IMM
                and caller[address].operands[0].imm == gate_start
            ]
            if any(xref.address in reachable(caller, call.address + call.size) for call in calls):
                related[min(caller)] = caller
        if not related:
            continue
        # 比对完整函数，覆盖建立入口可达性、共同拒绝路径及 Qt 调用关系的指令。
        related[gate_start] = instructions
        samples = []
        for start, function in sorted(related.items()):
            last = function[max(function)]
            samples.append((start, pe.get_data(start, last.address + last.size - start), "code"))
        samples.append((category, QT_CATEGORY, "read"))
        candidates.append((gate, tuple(samples)))
    if len(candidates) != 1:
        raise AccessibilityError("Qt 无障碍 gate 结构候选必须唯一")
    gate, samples = candidates[0]
    for block in getattr(pe, "DIRECTORY_ENTRY_BASERELOC", ()):
        for entry in block.entries:
            if entry.type and any(
                start - 7 <= entry.rva < start + len(data) for start, data, _ in samples
            ):
                raise AccessibilityError("Qt 无障碍核验样本包含重定位")
    return gate, samples


def _load_image(path: str) -> _Image:
    try:
        with open(path, "rb") as source:
            before = os.fstat(source.fileno())
            data = source.read()
            after = os.fstat(source.fileno())
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ) or len(data) != before.st_size:
            raise AccessibilityError("Weixin.dll 在核验期间发生变化")
        with pefile.PE(data=data, fast_load=True) as pe:
            if (
                pe.FILE_HEADER.Machine != 0x8664
                or pe.OPTIONAL_HEADER.Magic != 0x20B
                or not pe.FILE_HEADER.Characteristics & 0x2000
            ):
                raise AccessibilityError("Weixin.dll 必须是 AMD64 PE64 DLL")
            header_end = pe.sections[-1].get_file_offset() + 40 if pe.sections else 0
            size = pe.OPTIONAL_HEADER.SizeOfImage
            if not 0 < len(
                pe.sections
            ) <= 96 or not 0 < header_end <= pe.OPTIONAL_HEADER.SizeOfHeaders <= min(
                size, len(data)
            ):
                raise AccessibilityError("Weixin.dll PE 范围无效")
            previous_end = pe.OPTIONAL_HEADER.SizeOfHeaders
            for section in pe.sections:
                span = max(section.Misc_VirtualSize, section.SizeOfRawData)
                if (
                    section.VirtualAddress < previous_end
                    or section.VirtualAddress + span > size
                    or section.PointerToRawData + section.SizeOfRawData > len(data)
                ):
                    raise AccessibilityError("Weixin.dll 节范围无效")
                previous_end = section.VirtualAddress + span
            pe.parse_data_directories(directories=[5])
            gate, samples = _locate(pe)
            return _Image(data[:header_end], size, gate, samples)
    except AccessibilityError:
        raise
    except Exception:
        raise AccessibilityError("读取或解析 Weixin.dll 无障碍结构失败") from None


def _check_range(backend, handle, module: _Module, rva: int, size: int, mode: str):
    start = module.base + rva
    end = start + size
    if (
        module.base <= 0
        or module.size <= 0
        or rva < 0
        or size <= 0
        or end > module.base + module.size
        or end > 0x7FFFFFFFFFFF
    ):
        raise AccessibilityError("微信模块地址超出安全边界")
    allowed = {"read": (0x02, 0x04, 0x08, 0x20, 0x40, 0x80), "code": (0x20,), "gate": (0x04,)}[mode]
    cursor = start
    while cursor < end:
        region = backend.region(handle, cursor)
        if (
            region.state != MEM_COMMIT
            or region.kind != MEM_IMAGE
            or region.allocation != module.base
            or region.protect not in allowed
            or not region.base <= cursor < region.base + region.size
        ):
            raise AccessibilityError("微信模块页归属或权限不符合核验条件")
        cursor = min(end, region.base + region.size)


def _validate(backend, handle, module: _Module, image: _Image):
    if module.size != image.size:
        raise AccessibilityError("内存与磁盘 Weixin.dll 映像大小不一致")
    for rva, size, mode in (
        (0, len(image.header), "read"),
        (image.gate_rva, 1, "gate"),
        *((rva, len(data), mode) for rva, data, mode in image.samples),
    ):
        _check_range(backend, handle, module, rva, size, mode)
        if not backend.mapped_matches(handle, module.base + rva, module.path):
            raise AccessibilityError("内存 Weixin.dll 映射身份不一致")
    memory_header = bytearray(backend.read(handle, module.base, len(image.header)))
    base_offset = struct.unpack_from("<I", image.header, 0x3C)[0] + 24 + 24
    if len(memory_header) != len(image.header):
        raise AccessibilityError("内存与磁盘 Weixin.dll PE 头不一致")
    preferred_base = struct.unpack_from("<Q", image.header, base_offset)[0]
    loaded_base = struct.unpack_from("<Q", memory_header, base_offset)[0]
    # 加载器可将 PE64 ImageBase 更新为实际映射基址，其余头字段必须逐字一致。
    if loaded_base not in (preferred_base, module.base):
        raise AccessibilityError("内存 Weixin.dll ImageBase 与映射基址不一致")
    memory_header[base_offset : base_offset + 8] = image.header[base_offset : base_offset + 8]
    if memory_header != image.header:
        raise AccessibilityError("内存与磁盘 Weixin.dll PE 头不一致")
    for rva, data, _ in image.samples:
        if backend.read(handle, module.base + rva, len(data)) != data:
            raise AccessibilityError("内存与磁盘无障碍 gate 代码或分类样本不一致")


def _verify(verify: Callable[[], bool]) -> bool:
    try:
        return bool(verify())
    except Exception:
        raise AccessibilityError("无障碍控件能力验证回调失败") from None


def enable_for_window(hwnd: int, verify: Callable[[], bool]) -> bool:
    """能力已可用时返回 False；核验后实际写入并生效时返回 True。

    ``verify`` 在任何进程操作前调用，写入后再次调用。调用方可在回调中重新获取
    UIA 控件。失败均抛出 AccessibilityError，写入尝试后的失败会恢复并回读原值；
    若恢复未得到确认，异常明确包含「回滚失败」。调用方须串行化同一窗口的调用。
    """
    if _verify(verify):
        return False
    if isinstance(hwnd, bool) or not isinstance(hwnd, int) or not 0 < hwnd <= 0x7FFFFFFFFFFF:
        raise AccessibilityError("微信窗口句柄无效")
    backend = None
    handle = None
    try:
        backend = _Backend()
        pid = backend.pid(hwnd)
        handle = backend.open(pid)
        if ntpath.basename(backend.exe(handle)).casefold() not in ("weixin.exe", "wechat.exe"):
            raise AccessibilityError("目标窗口不属于微信进程")
        modules = backend.modules(handle)
        if len(modules) != 1 or ntpath.basename(modules[0].path).casefold() != "weixin.dll":
            raise AccessibilityError("目标进程必须加载唯一 Weixin.dll")
        module = modules[0]
        image = _load_image(module.path)
        _validate(backend, handle, module, image)
        address = module.base + image.gate_rva
        original = backend.read(handle, address, 1)
        if original not in (b"\x00", b"\x01"):
            raise AccessibilityError("无障碍 gate 值必须是 0 或 1")
        if original == b"\x01":
            raise AccessibilityError("无障碍 gate 已为 1，但控件能力验证失败")
        if backend.pid(hwnd) != pid:
            raise AccessibilityError("微信窗口所属进程在核验期间变化")
        # 写入前复核代码、映射和 gate，缩小模块卸载或其它写者造成的竞争窗口。
        _validate(backend, handle, module, image)
        if backend.read(handle, address, 1) != original:
            raise AccessibilityError("无障碍 gate 在核验期间发生变化")
        try:
            backend.write(handle, address, b"\x01")
            if backend.read(handle, address, 1) != b"\x01":
                raise AccessibilityError("无障碍 gate 写入回读不一致")
            if not _verify(verify):
                raise AccessibilityError("启用后无障碍控件能力验证失败")
        except BaseException as error:
            try:
                _validate(backend, handle, module, image)
                backend.write(handle, address, original)
                if backend.read(handle, address, 1) != original:
                    raise AccessibilityError("回滚回读不一致")
            except BaseException:
                raise AccessibilityError("无障碍 gate 回滚失败，目标内存状态未确认") from None
            if isinstance(error, AccessibilityError):
                raise error from None
            if isinstance(error, Exception):
                raise AccessibilityError("无障碍启用失败，gate 已回滚") from None
            raise
        return True
    except AccessibilityError:
        raise
    except Exception:
        raise AccessibilityError("微信无障碍启用失败") from None
    finally:
        if handle is not None:
            pending = sys.exception()
            try:
                backend.close(handle)
            except Exception:
                if isinstance(pending, AccessibilityError):
                    raise AccessibilityError(f"{pending}；释放微信进程句柄失败") from None
                raise AccessibilityError("释放微信进程句柄失败") from None
