"""把微信本地库接成 bridge 的收件源。

这里直接读微信自己的库：
不依赖任何第三方插件，微信也不必交给别的程序控制。

消息的新旧靠每个会话的 local_id 游标判断。首次启动时把游标推到当前值，
不重放历史（需要重放时把 wx_backfill_seconds 设成正数）；启动之后才出现的会话
（陌生人第一次来信、新加群、删掉又重建的会话）按同一个分界处理：分界之前算历史，
分界之后——也就是程序正跑着的时候到的——照常推送。

另有一道按消息年龄的闸（stale_seconds）：微信重新登录时会把离线期间的消息一次性同步进
本地库，这些行的 local_id 是新的、create_time 却是当初的发送时刻，只看游标会把它们当成
新消息逐条推出去。发送时间早于闸线的消息游标照常前进、但不推送。
"""

import json
import logging
import os
import re
import time

from . import config, wechat_account, wx_crypto, wx_emoticon, wx_store
from .domain.content import IMAGE_PLACEHOLDER
from .wx_image_key import aes_key_from_payload
from .wx_store import WxStoreError, is_official_username
from .wxkey.store import KeyStore, KeyStoreError

log = logging.getLogger("flandora")

MAX_BATCH = 200  # 单次轮询每个会话最多取多少条
PRIME_LIMIT = 500  # 计算回填起点时最多往前看多少条
OUTGOING_BACKFILL = 200  # 启动时每个会话最多回看多少条，用来补报已发消息的服务端号


class WxSourceError(Exception):
    """收件源起不来（口令缺失/账号不对/依赖缺失）。"""


def default_key_file() -> str:
    """口令文件默认位置：可写数据目录下的 ``wx_key.dat``。

    扩展名是 .dat 而非 .hex：内容是 DPAPI 密文（见 wxkey.store），不是明文。
    """
    return os.path.join(config.data_dir(), "wx_key.dat")


def default_image_key_file() -> str:
    """图片密钥默认位置：可写数据目录下的 ``wx_image_key.json``。

    图片 AES 密钥是账号级的，且只在微信解码图片那几秒驻留内存。它与数据库口令
    分开存：缺它只影响图片，不影响文本通道。
    """
    return os.path.join(config.data_dir(), "wx_image_key.json")


def default_work_dir() -> str:
    base = os.path.dirname(config.CONFIG_FILE) or "."
    return os.path.join(base, "wx_cache")


def load_passphrase(path: str = None) -> bytes:
    """读口令，并确认它属于当前登录的账号。

    口令文件是 DPAPI 加密的，只有生成它的那个 Windows 账户解得开；换账户或
    换机器会解不开，这时给出「重新取钥」的指引，而不是把底层错误直接抛给用户。
    """
    path = path or config.WX_KEY_FILE or default_key_file()
    if not os.path.isfile(path):
        raise WxSourceError(f"找不到微信口令文件 {path}。请在面板的「接入向导」中检查基础配置。")

    store = KeyStore(path)
    try:
        stored = store.load()
    except KeyStoreError as e:
        raise WxSourceError(str(e)) from e
    if stored is None:
        raise WxSourceError(f"口令文件为空：{path}")

    # 账号对不上时直接报错，不拿旧口令去解新账号的库——那样只会得到
    # 「页面校验失败」，看不出真正原因是换了账号。
    current = wechat_account.current_account(config.WECHAT_FILES_ROOT or None)
    if current is not None and stored.wxid and current.wxid != stored.wxid:
        raise WxSourceError(
            f"口令属于账号 {stored.wxid}，当前登录的是 {current.wxid}。"
            f"请在面板的「接入向导」中核对账号与已保存的配置。"
        )
    return stored.passphrase


#: 带本体文件的消息类别：语音（解成 WAV）、文件、视频
MEDIA_KINDS = ("voice", "file", "video")


def resolve_attachment(store, data: dict) -> dict:
    """按收件字典找语音、文件、视频的本体；还没有返回空字典。

    返回 ``{"kind": "voice|file|video", "path": 路径, "name": 展示名}``。
    """
    kind = data.get("msgType")
    talker = str(data.get("sessionId") or "")
    local_id = int(data.get("localId") or 0)
    try:
        if kind == "voice":
            path = store.voice_wav(talker, local_id, data.get("serverId", ""))
            name = ""
        elif kind == "video":
            path = store.video_path(talker, local_id)
            name = ""
        elif kind == "file":
            card = data.get("card") or {}
            name = str(card.get("title") or "")
            path = store.file_path(name, data.get("timestamp"), int(card.get("size") or 0))
        else:
            return {}
    except Exception as exc:  # noqa: BLE001 - 取不到本体只是退回文字，不该拦住这条消息
        log.debug("取 %s 本体失败：%s", kind, exc)
        return {}
    return {"kind": kind, "path": path, "name": name or os.path.basename(path)} if path else {}


class WxLocalSource:
    """轮询本地库，产出统一形态的消息字典。"""

    def __init__(
        self,
        store,
        backfill_seconds: int = 0,
        poll_seconds: float = 0.5,
        on_outgoing=None,
        image_key_watch=None,
        ignore_official: bool = True,
        stale_seconds: int = 0,
    ):
        self.store = store
        self.backfill_seconds = max(0, int(backfill_seconds or 0))
        # 0 = 不按年龄过滤；开了回填就不能比回填窗口更严，否则窗口里的消息会被自己挡掉
        stale = max(0, int(stale_seconds or 0))
        self.stale_seconds = max(stale, self.backfill_seconds) if stale else 0
        self.poll_seconds = max(0.2, float(poll_seconds or 0.5))
        self.cursors = {}
        # 初见时固定 (末行号, 时间分界)，跨批或读取重试时不平移窗口。
        self._initial_ranges: dict[str, tuple[int, int]] = {}
        self.names = {}
        # 本进程开始收件的时刻：启动之后新出现的会话靠它划分「历史」与「刚到的」
        self.started_at = int(time.time())
        self._primed = False
        # 自己发出的消息不推送（防自回环），但要把它的服务端号与发出时刻交给上层
        # 绑号：客户端引用机器人自己的消息时，靠那个号回查得到原文。
        self.on_outgoing = on_outgoing
        # 取钥向导写盘晚于桥接启动时，靠它把新密钥接进正在跑的库读取，不必重启桥接
        self.image_key_watch = image_key_watch
        # 官方会话（微信团队、服务通知、公众号）会自动回话，来回停不下来；默认不收
        self.ignore_official = bool(ignore_official)

    # ---------- 启动 ----------

    def prime(self):
        """记录各会话当前进度。回填模式下调到 backfill 窗口的起点。"""
        self.names = self.store.display_names()
        now = int(time.time())
        cutoff = now - self.backfill_seconds
        replayed = 0
        for s in self.store.sessions():
            username = s["username"]
            if self.ignore_official and is_official_username(username):
                continue
            latest = int(s["last_local_id"] or 0)
            cursor = latest
            if self.backfill_seconds > 0 and latest:
                # 从会话尾部取，窗口落在最近多少条之内；从头部取会让大会话的回填静默落空
                msgs = self.store.recent_messages(username, limit=PRIME_LIMIT)
                fresh = [m for m in msgs if (m["create_time"] or 0) >= cutoff]
                if fresh:
                    cursor = min(int(m["local_id"]) for m in fresh) - 1
                    self._initial_ranges[username] = (latest, cutoff)
                    replayed += len(fresh)
                    if len(fresh) == len(msgs) == PRIME_LIMIT:
                        log.warning(
                            "会话 %s 的回填窗口超过 %d 条，只回放最近 %d 条",
                            username,
                            PRIME_LIMIT,
                            PRIME_LIMIT,
                        )
            self.cursors[username] = cursor
        self._primed = True
        if replayed:
            log.info(f"本地库收件：回填窗口 {self.backfill_seconds} 秒，涉及 {replayed} 条历史消息")
        else:
            log.info(f"本地库收件：已就位，{len(self.cursors)} 个会话从当前位置开始")
        sent = self._backfill_outgoing()
        if sent:
            log.info(f"本地库出站号：补报 {sent} 条已发消息，只认领同会话内唯一匹配的文字")

    # ---------- 轮询 ----------

    def poll(self):
        """取回新消息。返回统一形态的字典列表，只含对方发来的消息。

        每轮都把五个库过一遍：文件没动就跳过解密（mtime 判据在 store 里），动了才解
        那几十毫秒。不能用会话表的进度当「有没有新消息」的判据——折叠或免打扰的群，
        微信隔一阵才把进度写回会话表，靠它判断会平白迟十几秒才收到消息。
        """
        if not self._primed:
            self.prime()
        self.store.refresh()
        self._adopt_new_image_key()
        # 轮询以整轮列表交付；任一会话的异常逸出，先前会话的进度也不能提交。
        cursors = self.cursors.copy()
        outgoing = []
        out = []
        now = int(time.time())
        stale_cutoff = now - self.stale_seconds if self.stale_seconds else 0
        cutoff = now - self.backfill_seconds if self.backfill_seconds else self.started_at
        for s in self.store.sessions():
            username = s["username"]
            if self.ignore_official and is_official_username(username):
                continue
            cursor = cursors.get(username)
            if cursor is None:
                # 会话是本进程跑起来之后才出现的。启动时那份名单里没有它，显示名要现取
                # 一次，否则群里只会显示 123456@chatroom 这类原始 ID，桥接也学不到群名。
                try:
                    self.names.update(self.store.display_names())
                except Exception as e:  # noqa: BLE001 - 名字只影响展示，读不到不该挡住收件
                    log.debug("新会话 %s 的显示名读取失败：%s", username, e)
                boundary = self._initial_ranges.setdefault(
                    username, (int(s["last_local_id"] or 0), cutoff)
                )
                cursor = self._boundary_cursor(username, *boundary)
                if cursor is None:
                    continue
                cursors[username] = cursor
                log.info(
                    f"本地库收件：新会话 {self.names.get(username) or username}，"
                    f"从 local_id {cursor} 之后开始读"
                )
            try:
                msgs = self.store.messages(username, cursor, limit=MAX_BATCH)
            except WxStoreError as e:
                log.debug("读取 %s 的消息失败：%s", username, e)
                continue
            stale = []
            initial_end, initial_cutoff = self._initial_ranges.get(username, (0, 0))
            for m in msgs:
                cursors[username] = max(cursors[username], m["local_id"])
                if m["outgoing"]:
                    outgoing.append((username, m))
                    continue
                sent_at = m["create_time"] or 0
                if m["local_id"] <= initial_end and sent_at < initial_cutoff:
                    continue
                if stale_cutoff and sent_at and sent_at < stale_cutoff:
                    stale.append(sent_at)
                    continue
                out.append(self._to_data(s, m))
            if stale:
                log.info(
                    f"本地库收件：{self.names.get(username) or username} 有 {len(stale)} 条"
                    f"发送时间早于 {self.stale_seconds} 秒的消息（多为离线期间同步进来的，"
                    f"最老 {int(time.time()) - min(stale)} 秒前），不推送"
                )
        self.cursors = cursors
        self._initial_ranges = {
            name: boundary
            for name, boundary in self._initial_ranges.items()
            if cursors.get(name, -1) < boundary[0]
        }
        for username, msg in outgoing:
            self._report_outgoing(username, msg)
        return out

    def _report_outgoing(self, username: str, msg) -> None:
        """只用明确的文字原文认领服务端号，不能拿媒体占位文字匹配。"""
        if self.on_outgoing is None:
            return
        server_id = str(msg.get("server_id") or "")
        if not server_id:
            return
        try:
            text = str(msg.get("text") or "") if msg.get("kind") == "text" else ""
            self.on_outgoing(username, server_id, float(msg.get("create_time") or 0), text)
        except Exception as e:  # noqa: BLE001 - 绑号只影响引用回查，不该挡住收件
            log.debug("出站服务端号上报失败（%s）：%s", username, e)

    def _backfill_outgoing(self) -> int:
        """启动时补报已经发出去的消息。

        轮询只看游标之后的新行，重启前发出的消息永远等不到上报，客户端引用它们时回查
        不到原文。这里按会话回看尾部若干条，把带服务端号的出站行报一遍。上层用会话、
        发出时刻与原文核对，已绑定或无法唯一认领的消息不改绑。
        """
        if self.on_outgoing is None:
            return 0
        reported = 0
        for s in self.store.sessions():
            username = s["username"]
            try:
                msgs = self.store.recent_messages(username, limit=OUTGOING_BACKFILL)
            except WxStoreError as e:
                log.debug("读取 %s 的近期消息失败：%s", username, e)
                continue
            for m in msgs:
                if not m["outgoing"] or not str(m.get("server_id") or ""):
                    continue
                self._report_outgoing(username, m)
                reported += 1
        return reported

    def _boundary_cursor(self, username: str, latest: int, cutoff: int) -> int | None:
        """新会话从窗口内最小行号开始读；无法确定时保留分界，下一轮重试。

        分界与 :meth:`prime` 同一口径——不开回填是「本进程启动的时刻」，开了回填是
        「最近 backfill_seconds 秒」。分界之前的算历史，不重放；分界之后的照常推，
        所以「让会话第一次现身的那条消息」不会丢。

        只回看尾部 PRIME_LIMIT 条：新会话的存量通常很短，一次查询就够找到分界；
        存量比这还长（旧会话以新面孔出现）时索性跳过更早的部分，不为了找分界
        把整段历史读一遍。
        """
        if latest <= 0:
            return 0
        start = max(0, latest - PRIME_LIMIT)
        try:
            msgs = self.store.messages(username, start, limit=PRIME_LIMIT)
        except WxStoreError as e:
            log.debug("读取新会话 %s 的历史失败：%s", username, e)
            return None
        initial = [m for m in msgs if m["local_id"] <= latest]
        fresh = [m["local_id"] for m in initial if (m["create_time"] or 0) >= cutoff]
        if fresh:
            return min(fresh) - 1
        return max((m["local_id"] for m in initial), default=start)

    def _to_data(self, session, msg):
        username = session["username"]
        is_group = bool(session["is_group"])
        chat_name = self.names.get(username) or username
        who = self.names.get(msg["sender"]) or msg["sender"] or chat_name

        data = {
            "rawid": f"wxlocal:{username}:{msg['local_id']}",
            "timestamp": msg["create_time"] or int(time.time()),
            "content": msg["text"],
            "sourceName": chat_name,
            "talkerName": who if is_group else chat_name,
            "talkerId": username,
            "sessionId": username,
            "sessionType": "group" if is_group else "private",
            "groupName": chat_name if is_group else "",
            "sender": msg["sender"],
            "senderName": who,
            "msgType": msg["kind"],
            "localId": msg["local_id"],
            # 服务端号是引用消息唯一的回查键（<refermsg><svrid> 就是它）
            "serverId": msg.get("server_id", ""),
            "quote": msg.get("quote") or {},
            # 撤回与拍一拍带结构化字段，桥接据此发 notice 而不是当聊天正文
            "revoke": msg.get("revoke") or {},
            "pat": msg.get("pat") or {},
            # 卡片、文件、位置、名片的结构化内容；正文里已有同样信息的文字版
            "card": msg.get("card") or {},
        }

        # 语音、文件、视频：本体在就带上路径。文件与视频常比消息晚几秒才落盘，
        # 此时拿不到不要紧，桥接会在独立线程里再等（见 resolve_attachment）。
        if msg["kind"] in MEDIA_KINDS:
            attachment = resolve_attachment(self.store, data)
            if attachment:
                data["attachment"] = attachment

        # 图片与表情：能解出文件就把路径带上，下游据此读图；解不出就保留占位符文本。
        # 表情可能在后续等待中恢复，只有最终组装消息时才能判断是否降级。
        if msg["kind"] in ("image", "emoji"):
            path, issue = self._image_path_for(msg, username)
            if issue:
                data["imageIssue"] = issue
            if path:
                data["imagePath"] = path
                if msg["kind"] == "image":
                    # 占位符与 domain.content 的判定共用常量，改字面量时两边一起改
                    data["content"] = f"{IMAGE_PLACEHOLDER} {path}"
            if msg["kind"] == "emoji":
                # 表情密钥可能还在扫（本机实测约 3 秒）。这条消息会交给桥接的独立
                # 线程处理，md5 一并带过去，由那边决定等不等、等多久。
                m = re.search(r'md5="([0-9a-fA-F]{32})"', msg["text"] or "")
                if m:
                    data["emojiMd5"] = m.group(1).lower()
        return data

    def _image_path_for(self, msg, talker: str = "") -> tuple[str, str]:
        """按消息内容里的 md5 还原图片，返回路径和本条消息的诊断分类。

        `talker` 是这条消息所在的会话：资源库里的消息序号是会话内的，缺了它就会
        把别的会话的同号图片当成这条消息的图。

        表情（贴纸）不进资源库，走表情缓存那条路：md5 → 本地 Emoticon 缓存 →
        账号 seed 派生密钥解密 → wxgf/HEVC 或 GIF/PNG 本体。
        """
        body = msg.get("text") or ""
        m = re.search(r'md5="([0-9a-fA-F]{32})"', body)
        if not m:
            return "", "缺少媒体标识"
        md5 = m.group(1).lower()
        if msg.get("kind") == "emoji":
            try:
                return wx_emoticon.image_for(md5), ""
            except wx_emoticon.EmoticonError as exc:
                log.debug("表情还原失败：%s", exc)
                return "", ""
        if not self.store.image_ready():
            return "", "图片配置未就绪"
        try:
            path = self.store.extract_image(md5, int(msg.get("local_id") or 0), talker=talker)
            return (path, "") if path else ("", "无可用的本地副本")
        except Exception as exc:  # noqa: BLE001 - 单张图失败不该影响整条消息
            log.debug("图片还原失败：%s", exc)
            return "", "读取异常"

    def _adopt_new_image_key(self):
        """取钥向导在桥接启动之后才写盘时，把新密钥接进来（文件没变就跳过）。"""
        watch = self.image_key_watch
        if watch is None or self.store.image_ready():
            return
        try:
            aes, xor = watch()
        except Exception as exc:  # noqa: BLE001 - 缺密钥只影响图片，文字消息照走
            log.debug("重读图片密钥失败：%s", exc)
            return
        if not aes:
            return
        self.store.image_key = aes
        self.store.image_xor_key = xor
        log.info("图片密钥已生效，后续图片直接解出文件")

    def contacts(self):
        """用于日志/界面：当前会话的展示名。"""
        return dict(self.names)


def load_image_key(current_wxid: str = "") -> tuple[bytes, int]:
    """读图片解码用的两把密钥。拿不到时返回 (b"", -1)，图片退回占位符。

    与数据库口令分开存：口令丢了整条通道都不能用，而图片密钥缺失只影响图片。
    所以这里不抛错，让文本消息照常走。

    AES 密钥落盘时可能是三种写法：DPAPI 密文（``aes_key_dpapi``，取钥时由本机写入，
    只有同一个 Windows 账户解得开），或手写的明文——32 位十六进制（16 字节二进制），
    或直接 16 个 ASCII 字符。实测微信用的是最后一种，三种都接受，避免手工填错就静默
    失效。

    **密钥是账号级的**：文件里记了取钥时的账号，与当前登录账号不一致时按「没有
    密钥」处理。否则切号后会拿旧密钥去解新账号的图，解出一堆随机字节再报解码
    失败——那既看不出真正原因，也白费每张图的解密开销。
    """
    path = config.WX_IMAGE_KEY_FILE or default_image_key_file()
    if not os.path.isfile(path):
        log.info("未配置图片密钥（%s），图片消息将以占位符形式转发", path)
        return b"", -1
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, ValueError) as exc:
        log.warning("图片密钥文件读不出来（%s）：%s", path, exc)
        return b"", -1

    owner = (payload.get("wxid") or "").strip()
    if owner and current_wxid and owner != current_wxid:
        log.warning(
            "图片密钥属于账号 %s，当前登录的是 %s：先按无密钥处理。"
            "要显示图片，请对新账号执行一次「取图片密钥」。",
            owner,
            current_wxid,
        )
        return b"", -1

    aes = aes_key_from_payload(payload)
    if not aes:
        return b"", -1
    try:
        xor_int = int(payload.get("xor_key", -1))
    except (TypeError, ValueError):
        xor_int = -1
    log.info(
        "已加载图片密钥（账号 %s），XOR 密钥%s",
        owner or "未知",
        "已配置" if xor_int >= 0 else "未配置（将自动反推）",
    )
    return aes, xor_int


def _file_stamp(path: str):
    """文件的修改标记；读不到返回 None。"""
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def _image_key_watcher(current_wxid: str):
    """返回一个只在密钥文件变化时才真去重读的取值函数。

    桥接先起、向导后写盘是常规顺序：没有这层，那个进程直到重启都按「缺密钥」
    处理，图片一路以占位符发出去。
    """
    path = config.WX_IMAGE_KEY_FILE or default_image_key_file()
    seen = {"stamp": _file_stamp(path)}

    def watch():
        stamp = _file_stamp(path)
        if stamp is None or stamp == seen["stamp"]:
            return b"", -1
        seen["stamp"] = stamp
        return load_image_key(current_wxid)

    return watch


def build_source(key_file: str = None, on_outgoing=None) -> WxLocalSource:
    """按配置开一个收件源。

    ``on_outgoing(talker, server_id, sent_at, text)`` 是可选回调：轮询到自己发出的消息时，
    把服务端号、发出时刻与文字交给上层匹配 message_id（客户端引用机器人自己的消息时
    要用）；启动时还会按会话尾部补报一遍，重启之前发出的消息也绑得上。
    """
    root = config.WECHAT_FILES_ROOT or wechat_account.default_root()
    account = wechat_account.current_account(root)
    if account is None:
        raise WxSourceError(f"在 {root} 下找不到已登录的微信账号")
    if not account.data_dir:
        raise WxSourceError(f"账号 {account.wxid} 的数据目录不存在（可能还没登录完成）")

    passphrase = load_passphrase(key_file)
    image_key, image_xor = load_image_key(account.wxid)
    work_root = config.WX_WORK_DIR or default_work_dir()
    work_dir = os.path.join(work_root, account.wxid)

    store = wx_store.WxStore(
        account.data_dir,
        passphrase,
        work_dir,
        my_wxid=account.wxid,
        image_key=image_key,
        image_xor_key=image_xor,
    )
    try:
        store.refresh()
    except wx_crypto.WrongKey:
        raise WxSourceError(
            f"口令与账号 {account.wxid} 对不上。切换过微信账号后需要重新取一次钥"
        ) from None

    src = WxLocalSource(
        store,
        backfill_seconds=config.WX_BACKFILL_SECONDS,
        poll_seconds=config.WX_POLL_SECONDS,
        on_outgoing=on_outgoing,
        image_key_watch=_image_key_watcher(account.wxid),
        ignore_official=config.IGNORE_OFFICIAL_CHATS,
        stale_seconds=config.WX_STALE_SECONDS,
    )
    step = ", ".join(sorted(store._decrypted))
    log.info(
        f"本地库收件：账号 {account.wxid}，已解密 {step}，"
        f"图片{'可用' if store.image_ready() else '不可用（缺密钥）'}"
    )
    return src


def _selftest(argv):
    """python wx_source.py [口令文件] —— 打印一轮轮询会产出什么。"""
    src = build_source(argv[1] if argv[1:2] else None)
    src.prime()
    print(f"会话：{len(src.cursors)} 个")
    for name, cursor in src.cursors.items():
        print(f"  {src.names.get(name, name)[:24]:24s} {name:34s} 游标={cursor}")
    print("\n当前能取到的新消息（应为空）：")
    for d in src.poll():
        print(f"  [{d['msgType']}] {d['senderName']}: {d['content'][:40]}")
    return 0


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(_selftest(sys.argv))
