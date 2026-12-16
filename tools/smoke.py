# -*- coding: utf-8 -*-
"""发布前验收：交付物身份、运行态与自启项一次核完。

只读默认，不会碰正在跑的服务。``--live`` 才会向桥接发停止信号、等它收尾，
用来验证「停止后端口释放、进程退出」这条契约——这会停掉你正在用的实例。

用法：

    python tools/smoke.py                  只读核对（身份、端口、自启项、打包自检）
    python tools/smoke.py --live           额外做一次真实停止，验证收尾与端口释放
    python tools/smoke.py --payload <目录>  指定要核对的载荷（默认 dist/Flandora-v<版本>）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANAGER_DIR = ROOT / "manager"
for entry in (str(ROOT), str(MANAGER_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import bridge  # noqa: E402  manager/bridge.py：端口探测与进程状态
import paths  # noqa: E402  manager/paths.py：安装目录、端口、日志

BUILD_INFO_NAME = "build-info.json"


def payload_files(root: Path) -> dict[str, str]:
    """载荷里随包分发的文件与 sha256；``data/`` 是运行时可写状态，不参与身份核对。"""
    files: dict[str, str] = {}
    if not root.is_dir():
        return files
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel == BUILD_INFO_NAME or rel.startswith("data/"):
            continue
        files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def identity_problems(payload: Path, head: str) -> list[str]:
    """载荷身份：build-info 能读、提交对得上、每个文件的 sha256 与记录一致。"""
    info_path = payload / BUILD_INFO_NAME
    if not info_path.is_file():
        return [f"载荷里没有 {BUILD_INFO_NAME}：这个包说不出对应哪个提交"]
    try:
        info = json.loads(info_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return [f"{BUILD_INFO_NAME} 读不出来：{e}"]
    problems: list[str] = []
    if info.get("commit") != head:
        problems.append(f"包里的提交 {info.get('commit')} 与当前 HEAD {head} 不一致")
    if info.get("dirty"):
        problems.append("这个包是在未提交改动上打的（build-info 里 dirty 为真）")
    recorded = info.get("files")
    if not isinstance(recorded, dict):
        return problems + [f"{BUILD_INFO_NAME} 里没有 files 清单"]
    actual = payload_files(payload)
    problems += [f"缺少记录里的 {name}" for name in sorted(set(recorded) - set(actual))]
    problems += [f"清单外的文件 {name}" for name in sorted(set(actual) - set(recorded))]
    problems += [
        f"{name} 的 sha256 与记录不一致"
        for name in sorted(set(recorded) & set(actual))
        if recorded[name] != actual[name]
    ]
    return problems


def port_states(ob_port: int, web_port: int) -> list[tuple[str, int, bool, int | None]]:
    """两个端口的现状：(标签, 端口, 是否在听, 监听 PID)。"""
    states = []
    for label, port in (("OneBot", ob_port), ("面板", web_port)):
        listening = bridge.port_is_listening(port)
        pid = bridge.find_listening_pid(port) if listening else None
        states.append((label, port, listening, pid))
    return states


def describe_ports(states: list[tuple[str, int, bool, int | None]]) -> list[str]:
    return [
        f"{label} {port}：" + (f"在听（PID {pid}）" if listening else "没在听")
        for label, port, listening, pid in states
    ]


def autostart_report(payload: Path | None = None) -> tuple[list[str], list[str]]:
    """开机自启项现状；返回（描述行，问题）。"""
    try:
        from flandora import autostart
    except Exception as e:  # noqa: BLE001  取不到自启模块就判失败，不静默跳过
        return [], [f"读不到自启模块：{e}"]
    status = autostart.status()
    command = status.get("command")
    candidate = status.get("candidate_command")
    if payload is not None:
        # 验收脚本从源码启动，不能拿源码管理器入口冒充待验收载荷的入口。
        exe = payload.resolve() / autostart.MANAGER_EXE
        candidate = f'"{exe}"' if exe.is_file() else None
    lines = [
        f"自启项：{'已设置' if status.get('enabled') else '未设置'}",
        f"指向：{command or '（无）'}",
        f"预期：{candidate or '（找不到管理器入口）'}",
    ]
    problems: list[str] = []
    if status.get("enabled"):
        if not candidate:
            problems.append("找不到预期的管理器入口")
        elif command != candidate:
            problems.append("已登记的自启命令与预期入口不一致")
        command = command or ""
        match = re.fullmatch(r'\s*"([^"\r\n]+)"(?:\s+"([^"\r\n]+)")?\s*', command)
        if match:
            targets = [target for target in match.groups() if target is not None]
        elif re.fullmatch(r'[^\s"]+', command.strip()):
            targets = [command.strip()]
        else:
            targets = []
            problems.append(f"自启项命令格式无法识别：{command}")
        for target in targets:
            if not Path(target).is_file():
                problems.append(f"自启项指向的文件不存在：{target}")
    if payload is None and status.get("reason"):
        lines.append(f"说明：{status['reason']}")
    return lines, problems


def build_check() -> tuple[str, bool]:
    """跑一次 ``build.py --check``：版本、清单、前端产物、安装脚本引用。"""
    done = subprocess.run(
        [sys.executable, str(ROOT / "build.py"), "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    lines = (done.stdout or "").strip().splitlines()
    if done.returncode == 0:
        return (lines[-1] if lines else "没有输出"), True
    # 失败时把完整输出带出来：真正的问题行常在 stderr 的「检查不通过：N 项」之后
    detail = "\n".join(lines)
    err = (done.stderr or "").strip()
    if err:
        detail = (detail + "\n" + err).strip()
    return (detail or "没有输出"), False


@contextmanager
def _watch_process(pid: int):
    """用同一只进程句柄核对程序路径和退出，避免 PID 复用或无权查询时误判。"""
    if not paths.IS_WINDOWS:
        raise OSError("仅 Windows 支持进程核验")
    import _winapi
    import ctypes
    from ctypes import wintypes

    image = ctypes.WinDLL("kernel32", use_last_error=True).QueryFullProcessImageNameW
    image.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    image.restype = wintypes.BOOL
    # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
    handle = _winapi.OpenProcess(0x1000 | 0x100000, False, pid)
    try:
        buf = ctypes.create_unicode_buffer(32768)
        length = wintypes.DWORD(len(buf))
        if not image(handle, 0, buf, ctypes.byref(length)):
            raise ctypes.WinError(ctypes.get_last_error())

        def exited() -> bool:
            return _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_OBJECT_0

        yield Path(buf.value), exited
    finally:
        _winapi.CloseHandle(handle)


def stop_and_wait(payload: Path, timeout: float = 30.0) -> tuple[bool, str]:
    """停止事件全机共用，只有两个监听端口都能归到目标载荷时才允许发送。"""
    from flandora import stop_request

    try:
        ports = paths.read_config_ports(payload / "data" / "config.json")
        before = port_states(*ports)
        pid = before[0][3]
        if len(set(ports)) != 2 or not pid or before[1][3] != pid:
            return False, "未验证：停止前两个端口没有可确认的同一监听进程"
        with _watch_process(pid) as (image, exited):
            target = payload / "Flandora-Bridge.exe"
            if not target.is_file() or image.resolve() != target.resolve() or exited():
                return False, "未验证：监听进程与目标桥接不符或已退出"
            if not stop_request.request():
                return False, "发送停止信号失败（命名事件不可用）"
            start = time.monotonic()
            while True:
                released = not any(bridge.port_is_listening(port) for port in ports)
                stopped = exited()
                elapsed = time.monotonic() - start
                if (released and stopped) or elapsed >= timeout:
                    port_result = "端口已释放" if released else "端口未释放"
                    process_result = "进程已退出" if stopped else "进程未退出"
                    return (
                        released and stopped,
                        f"{elapsed:.1f}s：{port_result}，{process_result}（PID {pid}）",
                    )
                time.sleep(0.3)
    except (OSError, ValueError) as exc:
        return False, f"未验证：无法核实载荷配置或进程状态（{exc}）"


def git_head() -> str:
    try:
        done = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return "unknown"
    return done.stdout.strip() if done.returncode == 0 else "unknown"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Flandora 发布前验收")
    parser.add_argument("--live", action="store_true", help="真实停止一次桥接，验证收尾")
    parser.add_argument("--payload", type=Path, default=None, help="要核对的载荷目录")
    args = parser.parse_args(argv)

    from flandora import __version__

    payload = args.payload or (ROOT / "dist" / f"Flandora-v{__version__}")
    results: list[tuple[bool | None, str, list[str]]] = []

    problems = identity_problems(payload, git_head())
    results.append(
        (not problems, f"交付物身份（{payload.name}）", problems or ["提交与 sha256 都与记录一致"])
    )

    try:
        ports = paths.read_config_ports(payload / "data" / "config.json")
        results.append((None, "运行态端口", describe_ports(port_states(*ports))))
    except (OSError, ValueError) as exc:
        results.append((False, "运行态端口", [f"未验证：{exc}"]))

    lines, problems = autostart_report(payload)
    results.append((not problems, "开机自启项", lines + problems))

    summary, ok = build_check()
    results.append((ok, "打包自检", [summary]))

    if args.live:
        ok, detail = stop_and_wait(payload)
        results.append((ok, "停止桥接并收尾", [detail]))

    checked = failed = 0
    for ok, title, lines in results:
        state = "INFO" if ok is None else "OK" if ok else "FAIL"
        print(f"[{state}] {title}")
        for line in lines:
            print(f"       {line}")
        checked += ok is not None
        failed += ok is False
    print(f"\n{checked} 项检查，{failed} 项失败")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
