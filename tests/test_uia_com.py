"""COM 初始化：线程池里发消息的线程必须先接上 COM，才拿得到微信窗口。

uiautomation 的每次控件调用都走 COM。发消息跑在线程池的工作线程上，这些线程从没
初始化过 COM，`ControlFromHandle` 会直接报「尚未调用 CoInitialize」——真机上表现为
文字发送一律失败。这里只验「每个线程初始化一次」这件事，不启动微信。
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from flandora import uia_sender  # noqa: E402


@pytest.mark.parametrize("hr", [0, -2147417850], ids=["initialized", "already-mta"])
def test_ensure_com_initializes_once_per_thread(monkeypatch, hr):
    """线程已有别的套间（RPC_E_CHANGED_MODE）时也不反复初始化。"""
    initialize = Mock(return_value=hr)
    windll = SimpleNamespace(ole32=SimpleNamespace(CoInitializeEx=initialize))
    monkeypatch.setattr(uia_sender, "ctypes", SimpleNamespace(windll=windll))
    monkeypatch.setattr(uia_sender, "_com_ready", threading.local())

    uia_sender.ensure_com()
    uia_sender.ensure_com()
    initialize.assert_called_once_with(None, 0x2)

    worker = threading.Thread(target=uia_sender.ensure_com)
    worker.start()
    worker.join()
    assert initialize.call_args_list == [call(None, 0x2)] * 2
