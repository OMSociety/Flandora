"""启动查新与面板共用 GitHub Latest 正式发布入口，后台检查失败不影响启动。"""

import logging
import re
import threading
import urllib.request

from . import __version__

log = logging.getLogger("flandora")

REPO = "OMSociety/Flandora"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
TIMEOUT = 5.0
_VERSION = re.compile(r"v?(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")
_opener = urllib.request.urlopen


def parse_version(text) -> tuple:
    """仅接受三段式正式版本号；标签可带小写 v 前缀。"""
    if not isinstance(text, str) or not _VERSION.fullmatch(text):
        return ()
    return tuple(map(int, text.removeprefix("v").split(".")))


def is_newer(candidate, current) -> bool:
    left, right = parse_version(candidate), parse_version(current)
    return bool(left and right and left > right)


def latest_tag(timeout: float) -> str:
    """GitHub 的 Latest 重定向由仓库指定，不依赖发布标题、订阅顺序或匿名 API 配额。"""
    request = urllib.request.Request(
        f"{RELEASES_PAGE}/latest", headers={"User-Agent": f"Flandora/{__version__}"}
    )
    with _opener(request, timeout=timeout) as response:
        url = response.geturl()
    prefix = f"{RELEASES_PAGE}/tag/"
    tag = url.removeprefix(prefix)
    if not url.startswith(prefix) or not tag.startswith("v") or not parse_version(tag):
        raise ValueError("GitHub 未返回 Flandora 正式版标签")
    return tag


def check(timeout: float = TIMEOUT):
    """有新版本返回 (版本号, 页面链接)；无更新或网络异常返回 None。"""
    try:
        tag = latest_tag(timeout)
    except Exception as exc:
        log.debug("后台查新失败：%s: %s", type(exc).__name__, exc)
        return None
    if not is_newer(tag, __version__):
        return None
    version = tag.removeprefix("v")
    url = f"{RELEASES_PAGE}/tag/{tag}"
    log.info("发现新版本 %s（当前 %s）：%s", version, __version__, url)
    return version, url


def check_async(timeout: float = TIMEOUT) -> threading.Thread:
    """后台查一次，结果写进 ``RUNTIME.update_available``。返回线程便于测试等待。"""

    def worker():
        found = check(timeout=timeout)
        if found:
            latest, url = found
            from .runtime import RUNTIME

            RUNTIME.update_available = {
                "version": latest,
                "latest": latest,
                "current": __version__,
                "url": url,
            }

    thread = threading.Thread(target=worker, name="update-check", daemon=True)
    thread.start()
    return thread
