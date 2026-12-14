"""
桥接核心模块：Flandora 类。

职责：
1. 从微信本地库收件（WxLocalSource 轮询，见 wx_source）
2. 把收件字典整理成领域消息，交给 ob_protocol 渲染成 OneBot 事件
3. 两道去重：本地库 rawid（`processed_ids`）与自回环（推送过的不再当收件）

一条收件消息对应一个事件：合并、排队与回复策略都属于客户端，桥接不替它决定。
"""

import logging
import re
import threading
import time
from dataclasses import replace

from . import config, ob_ids, ob_inbound, ob_store, wx_crypto, wx_emoticon, wx_source
from .domain.content import EMOJI_PLACEHOLDER, IMAGE_PLACEHOLDER, ContentKind, classify
from .domain.message import (
    ChatKind,
    ChatRef,
    Emoji,
    File,
    Image,
    InboundMessage,
    Message,
    QuoteRef,
    Reply,
    Segment,
    SenderRef,
    Text,
    Video,
    Voice,
)
from .ob_protocol import (
    make_poke_event,
    make_recall_event,
    push_event,
    render_message_event,
)
from .runtime import LIFECYCLE, RUNTIME, events
from .wx_source import MEDIA_KINDS, resolve_attachment

log = logging.getLogger("flandora")

# 微信给群名挂的 "(3)" 人数后缀：搜索会话时用不上，推事件前剥掉
_GROUP_COUNT_SUFFIX = re.compile(r"\s*\(\d+\)\s*$")


def _attachment_segments(attachment) -> tuple:
    """收件源给的附件描述 → 领域段；没有或类别不认识返回空元组。"""
    if not attachment or not attachment.get("path"):
        return ()
    path = str(attachment["path"])
    kind = attachment.get("kind")
    if kind == "voice":
        return (Voice(path=path),)
    if kind == "video":
        return (Video(path=path),)
    if kind == "file":
        return (File(path=path, name=str(attachment.get("name") or "")),)
    return ()


# 表情密钥只在微信渲染表情那几秒驻留内存，第一次遇到表情要现扫（本机实测约 3 秒）。
# 表情消息本来就跑在独立线程上，所以这里等一会儿不会拖慢后面的消息；等到了就带图推送，
# 等不到仍按占位文本上报——客户端只会看到一种结果，不会先收到文本再收到图。
EMOJI_WAIT_SECONDS = 5.0
# 文件与视频的本体比消息晚落盘：最多等这么久，每隔 MEDIA_POLL_SECONDS 看一次
MEDIA_WAIT_SECONDS = 30
MEDIA_POLL_SECONDS = 1.5


def _media_fallback(message: InboundMessage) -> str:
    """只按收件源的类型判断，用户手打的「[图片]」不是取件失败。"""
    if message.media or message.attachments:
        return ""
    kind = message.raw.get("msgType")
    if kind == "image":
        reason = message.raw.get("imageIssue")
        if reason not in ("缺少媒体标识", "图片配置未就绪", "读取异常"):
            reason = "无可用的本地副本"
        return f"图片：{reason}"
    if kind == "emoji":
        return "表情：未能还原" if message.raw.get("emojiMd5") else "表情：缺少媒体标识"
    label = {"voice": "语音", "file": "文件", "video": "视频"}.get(kind)
    return f"{label}：未取得本地文件" if label else ""


def _quote_ref(quote) -> QuoteRef | None:
    """引用信息 → 领域对象；没有服务端号就没有可还原的引用。"""
    if not isinstance(quote, dict):
        return None
    server_id = str(quote.get("server_id") or "").strip()
    if not server_id:
        return None
    return QuoteRef(
        server_id=server_id,
        sender=str(quote.get("sender") or ""),
        name=str(quote.get("name") or ""),
    )


# ============ 桥接核心 ============


class Flandora:
    """微信 ↔ OneBot v11 桥接器。"""

    def __init__(self, sender):
        self.sender = sender
        self.processed_ids = set()
        self.start_timestamp = int(time.time())
        self._member_cache = {}  # session_id → (缓存时间, 名册版本, {wxid: 显示名})
        self._nick_key = None  # (store, contact_revision)，换账号或通讯录更新就重读
        self._nick = ""
        self._warn_at = {}  # 告警节流：原因 → 上次记录时间

    def _warn_throttled(self, key: str, message: str) -> None:
        """同一原因的告警最多每分钟一条，避免通讯录长时间不可用时刷屏。"""
        now = time.monotonic()
        if now - self._warn_at.get(key, 0.0) < 60.0:
            return
        self._warn_at[key] = now
        log.warning(message)

    def self_nickname(self) -> str:
        """机器人自己的微信昵称（本地通讯录里自己那行），读不到返回空串。

        @ 识别与防自回环都以这个昵称为准，它随登录账号变化，所以不落配置。
        缓存按（收件源 store，``contact_revision``）记：改名后通讯录重新解密，
        版本号一变就重读；读不到时不记缓存，下次调用再试。
        """
        store = RUNTIME.store
        if store is None:
            return ""
        key = (store, getattr(store, "contact_revision", 0))
        if key != self._nick_key:
            try:
                nick = store.self_nickname() or ""
            except Exception as e:  # noqa: BLE001
                self._warn_throttled("nickname", f"读取自己昵称失败：{e}")
                return ""
            if not nick:
                self._warn_throttled("nickname", "通讯录里还没读到自己的昵称")
                return ""
            self._nick = nick
            self._nick_key = key
        return self._nick

    def should_ignore(self, data):
        content = data.get("content", "")
        nick = self.self_nickname()
        if nick and data.get("sourceName", "") == nick:
            return True
        # 防自回环第二道：按运行时服务的登录账号精确匹配（wxid 不随改名漂移）
        store = RUNTIME.store
        my_wxid = store.my_wxid if store is not None else ""
        if my_wxid and data.get("talkerId", "") == my_wxid:
            return True
        if not content or content.strip() == "":
            return True
        return False

    def _is_mentioned(self, data):
        """检测群消息是否 @ 了机器人。

        @ 在微信里就是正文的一部分（形如「@昵称」），没有独立的结构字段；
        比对的昵称取自本地通讯录里自己那行，改名或换号后不需要改配置。
        """
        content = data.get("content", "")
        if not content:
            return False

        nick = self.self_nickname()
        if nick:
            # 标准 @昵称（ASCII @）
            if f"@{nick}" in content:
                return True
            # 全角 @昵称（部分微信版本可能用全角符号）
            if f"＠{nick}" in content:
                return True

        # 日志：content 以 @ 开头但没匹配到自己昵称（读不到昵称时会一直走这里，便于排查）
        if (content.startswith("@") or content.startswith("＠")) and len(content) > 1:
            log.debug(
                f"content 以 @ 开头但未匹配自己昵称: content={content[:40]!r} self_nickname={nick!r}"
            )

        return False

    def emit_message(self, data: dict):
        """处理一条收件消息，立即组装成 OneBot 事件推送。

        合并多条、按时间窗排队、决定要不要回，都是客户端的活；桥接收到一条就
        报一条，不做延迟与拼接。
        """
        content = data.get("content", "")
        source_name = data.get("sourceName", "") or data.get("talkerName", "") or "未知"
        group_name_raw = data.get("groupName", "")

        message = self._entry_for(data)

        # 面板监控：记录收到的消息（含图片/表情），事件总线在核心侧（runtime.events）
        events.record_inbound(
            contact=(group_name_raw or source_name) if message.chat.is_group else source_name,
            sender=data.get("senderName", "")
            or data.get("sender", "")
            or data.get("sourceName", ""),
            kind="group" if message.chat.is_group else "private",
            text=content,
        )

        # 图片与表情包都要先把本地文件解出来，交给独立线程做，避免挡住轮询
        if message.kind is ContentKind.IMAGE:
            threading.Thread(
                target=self.process_image_message, args=(message,), daemon=True
            ).start()
            return
        if message.kind is ContentKind.EMOJI:
            threading.Thread(
                target=self.process_emoji_message, args=(message,), daemon=True
            ).start()
            return

        # 文件与视频常比消息晚几秒才落盘：本体没到就交给独立线程等一等
        if (
            data.get("msgType") in MEDIA_KINDS
            and not data.get("attachment")
            and not message.attachments
        ):
            threading.Thread(
                target=self.process_media_message, args=(message,), daemon=True
            ).start()
            return

        # 撤回与拍一拍不是聊天正文：转成 notice 事件，别混进 message 流
        notice = self._notice_for(message)
        if notice is not None:
            push_event(notice)
            log.info(
                f"[OB11] 通知事件已推送：{notice.get('notice_type')}"
                f"{'/' + notice['sub_type'] if notice.get('sub_type') else ''}"
            )
            return

        if message.chat.is_group:
            # 自动学习群名映射：若推送了真实群名（非 @chatroom 原始 ID），存入映射供发送时用。
            # 名字没变（同一个群继续来消息）就不重复记、不重复打日志，否则会把日志刷满；
            # 群里改名时名字变了，仍会留下 [群名学习] 这一行。
            if group_name_raw and not group_name_raw.endswith("@chatroom"):
                group_ob_id = ob_ids.contact_id(message.chat.handle)
                if ob_ids.lookup_name(group_ob_id) != group_name_raw.strip():
                    ob_ids.remember_name(group_ob_id, group_name_raw.strip())
                    log.info(f"[群名学习] {message.chat.handle} -> {group_name_raw}")

        self._push_entry(message)

    def _notice_for(self, message: InboundMessage):
        """把撤回与拍一拍从消息流里摘出来，转成 OneBot 通知事件。

        这两类在本地库里是独立行（`local_type=10000` 的 sysmsg、appmsg 子类型 62），
        照常当正文推上去会让客户端收到「[撤回了一条消息]」「[拍一拍] …」这种假消息，
        也没法据此更新会话状态。
        """
        revoke = message.raw.get("revoke") or {}
        pat = message.raw.get("pat") or {}
        if not revoke and not pat:
            return None
        group_id = ob_ids.contact_id(message.chat.handle) if message.chat.is_group else 0

        if revoke:
            nickname = str(revoke.get("nickname") or message.raw.get("senderName") or "").strip()
            wxid = self._wxid_for_name(message.chat.handle, nickname)
            user_id = ob_ids.contact_id(wxid) if wxid else 0
            return make_recall_event(
                group_id=group_id,
                user_id=user_id,
                operator_id=user_id,
                message_id=0,
                nickname=nickname,
            )

        from_wxid = str(pat.get("from") or "").strip()
        to_wxid = str(pat.get("to") or "").strip()
        return make_poke_event(
            group_id=group_id,
            user_id=ob_ids.contact_id(from_wxid) if from_wxid else 0,
            target_id=ob_ids.contact_id(to_wxid) if to_wxid else 0,
            suffix=str(pat.get("suffix") or "").strip(),
        )

    def _wxid_for_name(self, session_handle: str, name: str) -> str:
        """按显示名反查 wxid；重名或查不到都返回空串（宁可给 0 也不猜一个人）。"""
        if not name:
            return ""
        hits = [wxid for wxid, shown in self.resolve_names(session_handle).items() if shown == name]
        return hits[0] if len(hits) == 1 else ""

    def resolve_names(self, session_id: str) -> dict[str, str]:
        """解析会话成员 wxid → 显示名（按通讯录版本失效，最长 10 分钟）。

        名字统一取自本地库的 contact 表（备注名优先）。群里发言的人只要在联系人
        表里就能查到，查不到就退回 wxid。get_group_msg_history 用它还原历史发言人。
        缓存记下当时的 ``contact_revision``：改名、改备注、新人进群让通讯录重新
        解密后版本号变化，下一次调用就重读；版本号不变时沿用缓存（最长 10 分钟）。
        """
        store = RUNTIME.store
        if store is None:
            return {}
        revision = getattr(store, "contact_revision", 0)
        now = time.time()
        cached = self._member_cache.get(session_id)
        if cached and cached[1] == revision and now - cached[0] < 600:
            return cached[2]

        try:
            names = dict(store.display_names())
        except Exception as e:  # noqa: BLE001
            self._warn_throttled("names", f"读取联系人失败 (session={session_id}): {e}")
            return {}
        if not names:
            self._warn_throttled("names", "通讯录为空，成员名册暂不可用")
            return {}
        self._member_cache[session_id] = (now, revision, names)
        return names

    def _quote_is_self(self, quote: QuoteRef | None) -> bool:
        """被引消息是不是机器人自己发的。

        群里 ``<refermsg><fromusr>`` 是群标识（实测 139 条群里全是 ``xxx@chatroom``），
        被引那位的名字只在 ``<displayname>``；私聊里 ``<fromusr>`` 才是发送者 wxid。
        两条都认：wxid 相同，或群引用里显示名与自己一致。判定结果写进事件的
        ``reply_to_self``，不动正文。同群有人跟自己重名时这条标记会误报，客户端
        按它决定要不要响应时需要容忍这一点。
        """
        if quote is None:
            return False
        wxid = ob_ids.SELF.wxid()
        if wxid and quote.sender == wxid:
            return True
        if quote.sender and not quote.sender.endswith("@chatroom"):
            return False
        nick = self.self_nickname() or ob_ids.SELF.nickname()
        return bool(nick) and bool(quote.name) and quote.name == nick

    def _inbound_segments(self, message: InboundMessage, text: str) -> list[Segment]:
        """把一条收到的消息还原成领域段。

        引用在前（客户端据此拿到被引消息的 message_id），正文里的真 @ 拆成 at 段，
        其余保持文本。还原不出来的一律留在原文里，不改写内容——被引的是自己发的
        消息时不往正文里塞 @，那件事由事件的 ``reply_to_self`` 如实带出，要不要
        当成「在跟我说话」由客户端决定。群里的被引发送者藏在 ``<displayname>``，
        判定见 :meth:`_quote_is_self`。
        """
        segments: list[Segment] = []
        reply = ob_inbound.reply_segment(message.quote, ob_ids.message_by_server)
        if reply is not None and not reply.message_id:
            claimed = self._claim_quoted(message)
            if claimed is not None:
                reply = Reply(message_id=claimed)
        if reply is not None:
            segments.append(reply)
        names = self.resolve_names(message.chat.handle)
        segments.extend(
            ob_inbound.split_mentions(text, lambda name: ob_inbound.resolve_from_names(names, name))
        )
        return segments

    def _claim_quoted(self, message: InboundMessage) -> int | None:
        """被引的消息没进过存档时，从本地库把它补一份，返回它的 message_id。

        客户端引用一条 Flandora 没推过的消息（装桥接之前的老消息、自己在手机上发的、
        或启动补报还没轮到的那条）时，`<refermsg><svrid>` 查不到 message_id。按 0 回过去，
        客户端拿到 `get_msg(0)` 只能报「没有 message_id=0 的消息」。

        这里按服务端号回查同一个会话的本地库：被引的是机器人自己发的消息时，先按发出
        时刻把发送时就已经分好的号认领回来（客户端手里拿的是那个号，不能另发一个）；
        其余情况按 (会话, 行号) 幂等分配——同一条消息任何时候取都是同一个号。补上的
        这份进存档，引用段于是有了真号，`get_msg` 取得到原文。
        """
        quote = message.quote
        store = RUNTIME.store
        if quote is None or not quote.server_id or store is None:
            return None
        try:
            row = store.message_by_server(message.chat.handle or "", quote.server_id)
        except Exception as e:  # noqa: BLE001 - 补档失败不该拦住这条新消息
            log.warning(f"回查被引消息失败（server_id={quote.server_id}）：{e}")
            return None
        if row is None:
            log.debug(f"本地库里没有 server_id={quote.server_id} 的消息，引用段按 0 回")
            return None

        try:
            names = dict(store.display_names())
        except Exception as e:  # noqa: BLE001 - 昵称只是展示，取不到就用 wxid
            log.debug(f"读取联系人失败：{e}")
            names = {}
        sender_handle = str(row.get("sender") or "")
        if message.chat.is_group:
            sender = SenderRef(
                handle=sender_handle,
                nickname=names.get(sender_handle) or sender_handle or message.chat.name,
            )
        else:
            # 私聊里被引的只可能是对方或自己，直接用当前会话的发言人身份
            sender = message.sender

        message_id = 0
        if self._quote_is_self(quote):
            bound = ob_ids.bind_pending_outgoing(
                message.chat.handle or "", quote.server_id, float(row.get("create_time") or 0)
            )
            if bound is not None:
                message_id = bound
                log.debug(f"[OB11] 被引消息 {quote.server_id} 复用发送时的 message_id={bound}")
        if not message_id:
            message_id = self._message_id_for(
                message.chat.handle or "", row.get("local_id"), quote.server_id
            )
        text = str(row.get("text") or "")
        event = render_message_event(
            Message(
                chat=message.chat,
                sender=sender,
                segments=(Text(text=text),) if text else (),
                message_id=message_id,
                timestamp=int(row.get("create_time") or 0),
            ),
            config.OB_MESSAGE_FORMAT,
        )
        try:
            archive = ob_store.message_store()
            if archive.get(message_id) is not None:
                log.debug(f"[OB11] 被引消息 {quote.server_id} 已在存档里，保持原样")
                return message_id
            archive.save_event(event)
        except Exception as e:  # noqa: BLE001 - 存档失败就别给客户端一个取不到的号
            log.error(f"[OB11] 被引消息未能存档（message_id={message_id}）：{e}")
            return None
        log.debug(f"[OB11] 被引消息 {quote.server_id} 补档为 message_id={message_id}")
        return message_id

    @staticmethod
    def _bind_outgoing_server(talker: str, server_id: str, sent_at: float) -> None:
        """把自己发出的一条消息绑到服务端号上。

        客户端引用机器人自己的消息时，`<refermsg><svrid>` 指的就是这个号；绑上之后
        `get_msg` 回得出原文，客户端「引用了机器人」的唤醒也就自然成立。启动补报会把
        已经绑过的号再报一次，这里按服务端号先查，认领过的不再动。
        """
        if ob_ids.message_by_server(str(server_id)) is not None:
            return
        bound = ob_ids.bind_pending_outgoing(str(talker), str(server_id), float(sent_at or 0.0))
        if bound is not None:
            log.debug(f"[OB11] 出站消息 {bound} 绑上服务端号 {server_id}")

    @staticmethod
    def _message_id_for(session_handle: str, local_id, server_id: str = "") -> int:
        """取这条消息的 OneBot message_id。

        有本地库行号就按 (会话, 行号) 幂等分配——同一条消息任何时候取都是同一个号；
        图片/表情这类注入的条目没有行号，现发一个新号。
        """
        try:
            lid = int(local_id or 0)
        except (TypeError, ValueError):
            lid = 0
        if lid > 0:
            return ob_ids.ensure_message_id(session_handle, lid, server_id=server_id or "")
        return ob_ids.allocate_message_id(session_handle)

    def _entry_for(self, data: dict) -> InboundMessage:
        """把一条收件消息整理成领域消息。

        每条消息各一份，不做跨消息合并；群名去掉微信附加的 "(3)" 人数后缀。
        正文里的占位符分不出图片与表情时，以收件源给出的 ``imagePath`` 为准。
        """
        source_name = str(data.get("sourceName", "") or data.get("talkerName", "") or "未知")
        session_handle = str(data.get("sessionId", "") or source_name)
        group_name_raw = str(data.get("groupName", ""))
        is_group = (
            (data.get("sessionType", "") == "group")
            or bool(group_name_raw)
            or "@chatroom" in session_handle
        )
        sender_in_group = str(
            data.get("senderName", "") or data.get("sender", "") or data.get("sourceName", "")
        )
        if is_group:
            contact = _GROUP_COUNT_SUFFIX.sub("", group_name_raw or source_name).strip()
            chat = ChatRef(handle=session_handle, name=contact, kind=ChatKind.GROUP)
            # 发送者 wxid 是 ID 层的唯一依据：群消息里它才是「这个人」，
            # 昵称会改、同群可能重名，都不能当身份
            sender = SenderRef(
                handle=str(data.get("sender", "") or sender_in_group),
                nickname=sender_in_group or source_name,
            )
        else:
            chat = ChatRef(handle=session_handle, name=source_name, kind=ChatKind.PRIVATE)
            sender = SenderRef(handle=str(data.get("sender", "") or ""), nickname=source_name)

        content = str(data.get("content", ""))
        kind, media = classify(content)
        if kind in (ContentKind.IMAGE, ContentKind.EMOJI):
            # 收件源解出的文件路径优先；正文尾巴里的路径只作兜底
            path = str(data.get("imagePath") or "") or (media[0] if media else "")
            media = (path,) if path else ()
        if data.get("revoke"):
            kind = ContentKind.RECALL
        elif data.get("pat"):
            kind = ContentKind.POKE
        # 图片与表情包的正文只是「[图片] md5="…"」这类占位符：客户端拿到的是 image 段，
        # 正文里那串 md5 对谁都没用，所以只保留占位符本身
        if kind is ContentKind.IMAGE:
            text = IMAGE_PLACEHOLDER
        elif kind is ContentKind.EMOJI:
            text = EMOJI_PLACEHOLDER
        else:
            text = content
        return InboundMessage(
            chat=chat,
            sender=sender,
            text=text,
            kind=kind,
            media=tuple(media),
            quote=_quote_ref(data.get("quote")),
            local_id=int(data.get("localId") or 0),
            server_id=str(data.get("serverId") or ""),
            timestamp=int(data.get("timestamp") or 0),
            attachments=_attachment_segments(data.get("attachment")),
            raw=data,  # 原始数据，供 @ 检测等必须看原文的地方使用
        )

    def _push_entry(self, message: InboundMessage):
        """把一条领域消息渲染成 OneBot 事件推给已连接的客户端。"""
        contact = message.chat.name
        is_group = message.chat.is_group
        log.info(f"推送消息 [{'群' if is_group else '私'}|{contact}]")

        try:
            # OneBot 的 ID 全是整数：会话与发言人先经 ID 层换成稳定整数，
            # 原文字符串只在映射表里留底（发送时按它搜索微信会话）。
            session_handle = message.chat.handle or str(contact)
            sender_handle = message.sender.handle or session_handle
            user_id = ob_ids.contact_id(sender_handle)
            message_id = self._message_id_for(session_handle, message.local_id, message.server_id)

            # 正文保持原样：发言人、群名由事件的 sender/group 字段承载，是否 @ 了
            # 机器人由 is_mentioned 标记。提及的标记字符由 ob_inbound 在认出提及之后
            # 清掉——只有它知道哪一处 @ 是真提及，先清就再也认不出来了。
            # 图片拿到了可渲染的文件就不再带正文：正文此时只是「[图片]」占位符，
            # 客户端已经有 image 段可显示，再发一遍文本等于同一张图出现两次。
            # 表情包与图片都走 image 段，表情包额外带 sub_type=1（go-cqhttp 口径），
            # 客户端据此把它与普通图片分开显示。
            media_cls = Emoji if message.kind is ContentKind.EMOJI else Image
            images = [media_cls(path=path) for path in message.media]
            # 语音与视频同理：有了本体，「[语音] 2 秒」这类占位文字就不再重复；
            # 文件的正文带着文件名与大小，保留
            bare = bool(images) or any(isinstance(a, (Voice, Video)) for a in message.attachments)
            segments = self._inbound_segments(message, "" if bare else message.text)
            segments.extend(images)
            segments.extend(message.attachments)
            if issue := _media_fallback(message):
                log.warning("[媒体降级] %s，按文字处理", issue, extra={"media_issue": issue})

            event = render_message_event(
                Message(
                    chat=message.chat,
                    sender=message.sender,
                    segments=tuple(segments),
                    message_id=message_id,
                    timestamp=message.timestamp,
                    mentioned=is_group and self._is_mentioned(message.raw),
                    reply_to_self=self._quote_is_self(message.quote),
                ),
                config.OB_MESSAGE_FORMAT,
            )
            card = message.raw.get("card")
            if card:
                event["card"] = card
            if is_group:
                ob_ids.remember_name(ob_ids.contact_id(session_handle), contact)
                ob_ids.remember_name(user_id, message.sender.nickname)
            else:
                ob_ids.remember_name(user_id, contact)

            sent = push_event(event)
            if sent > 0:
                log.info(f"已推送至 {sent} 个 OneBot 客户端 [{contact}]")
                events.bump("pushed")
            else:
                # 没有客户端在线等于这条消息没有出口，如实记进丢弃计数（不重试）
                log.warning(f"无 OneBot 客户端在线 [{contact}]，本条未推送")
                events.bump("dropped")

        except Exception as e:
            log.error(f"推送消息异常 [{contact}]，本条已丢弃（不会重试）: {e}")
            events.bump("dropped")

    def _ingest(self, data):
        """一条消息进入桥接链路的唯一入口。

        收件源只负责把消息整理成统一形态，去重、过滤与推送都在这里，
        这样换收件源不会影响后面的链路。
        """
        raw_id = data.get("rawid", "")
        if raw_id:
            if raw_id in self.processed_ids:
                return False
            self.processed_ids.add(raw_id)
        if self.should_ignore(data):
            return False
        if data.get("sessionType", "") == "group" or "@chatroom" in data.get("sessionId", ""):
            content = data.get("content", "")
            log.info(f"收到群消息 [{data.get('sourceName', '')}]: {content[:60]}")
            log.info(f"   @={self._is_mentioned(data)}")
        else:
            log.info(f"收到: {data.get('sourceName', '')}: {data.get('content', '')[:50]}")
        self.emit_message(data)
        return True

    def listen_local_db(self):
        """轮询微信本地库收件。

        收件源只负责把消息整理成统一形态，去重与推送都交给 _ingest。
        收件源就绪时把本地库视图挂到运行时、停止时清空：昵称、名册与历史
        查询都只认这一份，不会读到上一次运行留下的 store。
        """
        try:
            source = wx_source.build_source(on_outgoing=self._bind_outgoing_server)
        except Exception as e:  # noqa: BLE001
            log.error(f"本地库收件源启动失败：{e}")
            return

        RUNTIME.store = source.store
        source.prime()
        wrong_key_rounds = 0
        try:
            while LIFECYCLE.should_continue():
                try:
                    for data in source.poll():
                        if not LIFECYCLE.should_continue():
                            break
                        self._ingest(data)
                    wrong_key_rounds = 0
                except wx_crypto.WrongKey:
                    # 微信正在写库时偶尔会这样。收件不该因此停摆：记一次、歇一拍接着轮询，
                    # 持续失败也可能是账号变更，不能仅凭单次失败断定配置失效。
                    wrong_key_rounds += 1
                    if wrong_key_rounds == 1 or wrong_key_rounds % 20 == 0:
                        log.warning(
                            "这一轮读库时口令校验不过（第 %d 次）；微信正在写库时常有，"
                            "若持续失败，请在面板的「接入向导」中核对账号与校验结果",
                            wrong_key_rounds,
                        )
                    time.sleep(max(1.0, source.poll_seconds))
                    continue
                except Exception as e:  # noqa: BLE001
                    log.warning(f"轮询本地库出错：{e}")
                time.sleep(source.poll_seconds)
        finally:
            RUNTIME.store = None
            log.info("本地库收件已停止")

    def process_image_message(self, message: InboundMessage):
        """处理图片消息：把收件侧已解出的图片按 OneBot image 段交给客户端。

        桥接不解读图片内容：图片原样下发，是否描述、如何描述由客户端决定。
        """
        source_name = str(message.raw.get("sourceName") or "未知")
        group_name = str(message.raw.get("groupName") or "")
        log.info(f"收到图片: {source_name}" + (f" (群:{group_name})" if group_name else ""))

        self._push_entry(message)

    def process_media_message(self, message: InboundMessage):
        """处理语音、文件、视频：等本体落盘（最多 MEDIA_WAIT_SECONDS），到了就带上，超时按文字推。

        跑在独立线程上，不挡收件轮询。等不到不是错误：大文件没自动下载、视频还没点开，
        正文里仍有文件名与大小。
        """
        raw = dict(message.raw)
        deadline = time.monotonic() + MEDIA_WAIT_SECONDS
        while True:
            store = RUNTIME.store
            if store is not None:
                attachment = resolve_attachment(store, raw)
                if attachment:
                    message = replace(message, attachments=_attachment_segments(attachment))
                    break
            if time.monotonic() >= deadline or not LIFECYCLE.should_continue():
                break
            time.sleep(MEDIA_POLL_SECONDS)
        self._push_entry(message)

    def process_emoji_message(self, message: InboundMessage):
        """处理表情包消息：以 image 段转发图片。

        是否解读表情含义由客户端决定，桥接只负责把图片交出去。收件时没解出文件的，
        在这里等密钥扫描（最多 EMOJI_WAIT_SECONDS）：跑在独立线程上，不挡收件轮询。
        """
        source_name = str(message.raw.get("sourceName") or "未知")
        group_name = str(message.raw.get("groupName") or "")
        log.info(f"收到表情包: {source_name}" + (f" (群:{group_name})" if group_name else ""))

        self._push_entry(self._with_emoji_image(message))

    def _with_emoji_image(self, message: InboundMessage) -> InboundMessage:
        """给还没解出文件的表情消息等一次密钥，拿到就把路径补进 media。"""
        if message.media:
            return message
        md5 = str(message.raw.get("emojiMd5") or "")
        if not md5:
            return message
        try:
            path = wx_emoticon.image_for(md5, wait=EMOJI_WAIT_SECONDS)
        except wx_emoticon.EmoticonError as exc:
            log.info("[表情] 还原失败：%s", exc)
            return message
        return replace(message, media=(path,))
