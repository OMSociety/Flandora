# -*- coding: utf-8 -*-
"""管理器要知道的路径、端口与解释器。

这里只回答"东西在哪儿"，不掺行为：进程启停在 bridge.py，托盘在 tray.py。
开机自启不归管理器管 —— 那个开关在网页面板里，实现在 flandora/autostart.py。
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

IS_WINDOWS = sys.platform == "win32"


def install_dir() -> Path:
    """安装根目录：打包后是 exe 所在目录，源码形态是仓库根。

    onefile 打包把代码解到临时目录，``__file__`` 指向那里面，不能用来定位桥接与
    ``data/``；冻结形态一律问 ``sys.executable``。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return HERE.parent


BRIDGE_DIR = install_dir()


def ensure_bridge_importable() -> None:
    """源码形态下 flandora/ 和 manager/ 同级；冻结形态直接用包内模块。"""
    root = str(BRIDGE_DIR)
    if not getattr(sys, "frozen", False) and root not in sys.path:
        sys.path.insert(0, root)


ensure_bridge_importable()
from flandora.config import ConfigStore, fields, paths  # noqa: E402

CONFIG_FILE = Path(paths.find_config_path())
DATA_DIR = CONFIG_FILE.parent
BRIDGE_LOG = DATA_DIR / "flandora.log"
DEFAULT_OB_PORT = fields.default_of("ob_server_port")
DEFAULT_WEB_PORT = fields.default_of("web_port")


def bridge_exe() -> Path:
    """打包后的桥接主程序（与 data/ 同级）。"""
    name = "Flandora-Bridge.exe" if IS_WINDOWS else "Flandora-Bridge"
    return BRIDGE_DIR / name


def bridge_main() -> Path:
    """桥接入口：有打包好的 exe 就用它，源码形态跑仓库根的 run_bridge.py。"""
    exe = bridge_exe()
    return exe if exe.exists() else (BRIDGE_DIR / "run_bridge.py")


def _read_network(config_file: Path) -> tuple[int, int, bool]:
    """一份只读快照；仅校验管理器用到的字段，不初始化 OneBot 网络。"""
    raw = ConfigStore(str(config_file), generate=False).read_raw()

    def value(key: str):
        return fields.clean_field(key, raw.get(key, fields.default_of(key))).value

    return value("ob_server_port"), value("web_port"), value("webui_tls")


def read_config_ports(config_file: Path | None = None) -> tuple[int, int]:
    """管理器启动探测容许配置损坏；显式指定载荷的验收调用需报告读盘错误。"""
    try:
        ob, web, _ = _read_network(config_file or CONFIG_FILE)
    except (OSError, ValueError):
        if config_file is not None:
            raise
        return DEFAULT_OB_PORT, DEFAULT_WEB_PORT
    return ob, web


def panel_address() -> tuple[int, str]:
    """端口和协议来自同一次读取；读不到配置时不能猜测使用 HTTP。"""
    _, port, tls = _read_network(CONFIG_FILE)
    scheme = "https" if tls else "http"
    return port, f"{scheme}://127.0.0.1:{port}"


def python_for_scripts() -> Path:
    """跑 run_bridge.py 用的解释器：管理器自己跑在哪个解释器上就用哪个。

    优先同级目录的 pythonw.exe（源码形态下不会弹控制台窗口）。
    """
    exe = Path(sys.executable)
    if IS_WINDOWS:
        windowed = exe.with_name("pythonw.exe")
        if windowed.exists():
            return windowed
    return exe
