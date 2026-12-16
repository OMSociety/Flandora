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
    Mention,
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
    make_sent_event,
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
        self._cancelled = threading.Event()
        self._media_workers: set[threading.Thread] = set()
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

        昵称只用于展示；是否为自己以登录标识为准。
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

    @staticmethod
    def should_ignore(data):
        """显示名不能证明自发。群里使用实际发言人，缺失时才看会话标识。"""
        store = RUNTIME.store
        my_wxid = getattr(store, "my_wxid", "") or ob_ids.SELF.wxid()
        sender = data.get("sender") or data.get("talkerId") or data.get("sessionId")
        return (
            data.get("outgoing") is True
            or bool(my_wxid and sender == my_wxid)
            or not (data.get("content") or "").strip()
        )

    def _start_media_worker(self, process, message):
        # 只有收件线程登记、回收这些任务。停止时它负责等在途推送结束后才退出。
        self._media_workers = {t for t in self._media_workers if t.is_alive()}
        worker = threading.Thread(target=process, args=(message,), daemon=True)
        worker.start()
        self._media_workers.add(worker)

    def join_media_workers(self):
        for worker in self._media_workers:
            worker.join()
        self._media_workers.clear()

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
            self._start_media_worker(self.process_image_message, message)
            return
        if message.kind is ContentKind.EMOJI:
            self._start_media_worker(self.process_emoji_message, message)
            return

        # 文件与视频常比消息晚几秒才落盘：本体没到就交给独立线程等一等
        if (
            data.get("msgType") in MEDIA_KINDS
            and not data.get("attachment")
            and not message.attachments
        ):
            self._start_media_worker(self.process_media_message, message)
            return

        # 撤回与拍一拍不是聊天正文：转成 notice 事件，别混进 message 流
        notice = self._notice_for(message)
        if notice is not None:
            self._deliver(notice, f"通知 {notice['notice_type']}")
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

    @staticmethod
    def _deliver(event: dict, label: str) -> None:
        """消息与通知都按本条实际投递结果记一次，不按客户端数累加。"""
        try:
            sent = push_event(event)
        except Exception as exc:
            log.error("推送异常 [%s]，本条已丢弃（不会重试）: %s", label, exc)
            events.bump("dropped")
            return
        if sent > 0:
            log.info("已推送至 %d 个 OneBot 客户端 [%s]", sent, label)
            events.bump("pushed")
        else:
            log.warning("无 OneBot 客户端接收 [%s]，本条未推送", label)
            events.bump("dropped")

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

    @staticmethod
    def _quote_is_self(message: InboundMessage, segments: list[Segment]) -> bool:
        """已认领的号以本会话的方向为准，否则只认明确的作者 ID，不猜群显示名。"""
        if message.quote is None:
            return False
        if segments and isinstance(segments[0], Reply) and segments[0].message_id:
            record = ob_ids.message_ids().lookup(segments[0].message_id)
            if record:
                return record["talker"] == message.chat.handle and record["outgoing"]
        wxid = ob_ids.SELF.wxid()
        return bool(wxid) and message.quote.sender == wxid

    def _inbound_segments(self, message: InboundMessage, text: str) -> list[Segment]:
        """把一条收到的消息还原成领域段。

        引用在前（客户端据此拿到被引消息的 message_id），正文里的真 @ 拆成 at 段，
        其余保持文本。还原不出来的一律留在原文里，不改写内容——被引的是自己发的
        消息时不往正文里塞 @，那件事由事件的 ``reply_to_self`` 如实带出，要不要
        当成「在跟我说话」由客户端决定。
        """
        segments: list[Segment] = []
        reply = ob_inbound.reply_segment(
            message.quote,
            lambda sid: ob_ids.message_by_server(sid, talker=message.chat.handle),
        )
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

        这里按服务端号回查同一个会话的本地库：被引的是机器人自己发的消息时，先尝试
        认领发件编号（客户端手里拿的是那个号，不能另发一个）；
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

        sender_handle = str(row.get("sender") or "")
        me = ob_ids.SELF.wxid()
        outgoing = bool(me and sender_handle == me)
        if not sender_handle or (row.get("outgoing") and not outgoing):
            return None
        if not message.chat.is_group and not outgoing and sender_handle != message.chat.handle:
            return None

        text = str(row.get("text") or "")
        timestamp = int(row.get("create_time") or 0)
        message_id = 0
        if outgoing and row.get("kind") == "text" and text:
            bound = ob_ids.bind_pending_outgoing(
                message.chat.handle or "",
                quote.server_id,
                float(row.get("create_time") or 0),
                text=text,
            )
            if bound is not None:
                message_id = bound
                log.debug(f"[OB11] 被引消息 {quote.server_id} 复用发送时的 message_id={bound}")
        if not message_id:
            message_id = self._message_id_for(
                message.chat.handle or "", row.get("local_id"), quote.server_id, outgoing=outgoing
            )
        try:
            archive = ob_store.message_store()
            if archive.get(message_id) is not None:
                log.debug(f"[OB11] 被引消息 {quote.server_id} 已在存档里，保持原样")
                return message_id
            if outgoing:
                event = make_sent_event(
                    message_id=message_id,
                    contact_handle=message.chat.handle,
                    is_group=message.chat.is_group,
                    group_name=message.chat.name,
                    timestamp=timestamp,
                    texts=[text],
                )
            else:
                names = self.resolve_names(message.chat.handle)
                sender = SenderRef(
                    handle=sender_handle, nickname=names.get(sender_handle) or sender_handle
                )
                event = render_message_event(
                    Message(
                        chat=message.chat,
                        sender=sender,
                        segments=(Text(text=text),) if text else (),
                        message_id=message_id,
                        timestamp=timestamp,
                    ),
                    config.OB_MESSAGE_FORMAT,
                )
            archive.save_event(event)
        except Exception as e:  # noqa: BLE001 - 存档失败就别给客户端一个取不到的号
            log.error(f"[OB11] 被引消息未能存档（message_id={message_id}）：{e}")
            return None
        log.debug(f"[OB11] 被引消息 {quote.server_id} 补档为 message_id={message_id}")
        return message_id

    @staticmethod
    def _bind_outgoing_server(talker: str, server_id: str, sent_at: float, text: str) -> None:
        """把自己发出的一条消息绑到服务端号上。

        客户端引用机器人自己的消息时，`<refermsg><svrid>` 指的就是这个号；绑上之后
        `get_msg` 回得出原文，客户端「引用了机器人」的唤醒也就自然成立。启动补报会把
        已经绑过的号再报一次，这里按服务端号先查，认领过的不再动。
        """
        if not text or ob_ids.message_by_server(str(server_id), talker=talker) is not None:
            return
        bound = ob_ids.bind_pending_outgoing(
            str(talker), str(server_id), float(sent_at or 0.0), text=text
        )
        if bound is not None:
            log.debug(f"[OB11] 出站消息 {bound} 绑上服务端号 {server_id}")

    @staticmethod
    def _message_id_for(
        session_handle: str, local_id, server_id: str = "", *, outgoing=False
    ) -> int:
        """取这条消息的 OneBot message_id。

        有本地库行号就按 (会话, 行号) 幂等分配——同一条消息任何时候取都是同一个号；
        图片/表情这类注入的条目没有行号，现发一个新号。
        """
        try:
            lid = int(local_id or 0)
        except (TypeError, ValueError):
            lid = 0
        if lid > 0:
            return ob_ids.ensure_message_id(
                session_handle, lid, server_id=server_id or "", outgoing=outgoing
            )
        return ob_ids.allocate_message_id(session_handle, outgoing=outgoing)

    def _entry_for(self, data: dict) -> InboundMessage:
        """把一条收件消息整理成领域消息。

        每条消息各一份，不做跨消息合并；群名去掉微信附加的 "(3)" 人数后缀。
        图片与表情依收件源给出的类别和文件路径识别，明确为文字时不解析媒体字段。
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
        kind, media = classify(content, data.get("msgType"))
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
            attachments=_attachment_segments(data.get("attachment"))
            if data.get("msgType") in MEDIA_KINDS
            else (),
            raw=data,
        )

    def _push_entry(self, message: InboundMessage):
        """把一条领域消息渲染成 OneBot 事件推给已连接的客户端。"""
        if self._cancelled.is_set():
            return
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
            outgoing_event = Message(
                chat=message.chat,
                sender=message.sender,
                segments=tuple(segments),
                message_id=message_id,
                timestamp=message.timestamp,
                mentioned=is_group
                and any(
                    isinstance(seg, Mention) and seg.user_id == ob_ids.SELF.user_id()
                    for seg in segments
                ),
                reply_to_self=self._quote_is_self(message, segments),
            )
            # 入口可以各自选择数组或 CQ 字符串；归档与广播分别在下游投影。
            event = render_message_event(outgoing_event, "array")
            issue = _media_fallback(message)
            # 文件可能在读取收件源与真正渲染之间失效；以最终可交付的段为准。
            if images and not any(seg["type"] == "image" for seg in event["message"]):
                issue = f"{message.text}：本地文件不可用"
                fallback = tuple(seg for seg in segments if not isinstance(seg, (Image, Emoji)))
                outgoing_event = replace(outgoing_event, segments=(*fallback, Text(message.text)))
                event = render_message_event(outgoing_event, "array")
            if issue:
                log.warning("[媒体降级] %s，按文字处理", issue, extra={"media_issue": issue})
            card = message.raw.get("card")
            if card:
                event["card"] = card
            if is_group:
                ob_ids.remember_name(ob_ids.contact_id(session_handle), contact)
                ob_ids.remember_name(user_id, message.sender.nickname)
            else:
                ob_ids.remember_name(user_id, contact)

            if not self._cancelled.is_set():
                self._deliver(event, contact)

        except Exception as e:
            log.error(f"推送消息异常 [{contact}]，本条已丢弃（不会重试）: {e}")
            events.bump("dropped")

    def _ingest(self, data):
        """一条消息进入桥接链路的唯一入口。

        收件源只负责把消息整理成统一形态，去重、过滤与推送都在这里，
        这样换收件源不会影响后面的链路。
        """
        raw_id = data.get("rawid", "")
        # 暂缺正文的记录还可能补齐，不能抢占它的去重号。
        if not (data.get("content") or "").strip():
            return False
        if raw_id:
            if raw_id in self.processed_ids:
                return False
            self.processed_ids.add(raw_id)
        if self.should_ignore(data):
            return False
        if data.get("sessionType", "") == "group" or "@chatroom" in data.get("sessionId", ""):
            content = data.get("content", "")
            log.info(f"收到群消息 [{data.get('sourceName', '')}]: {content[:60]}")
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
        self._cancelled = cancelled = LIFECYCLE.cancellation()
        try:
            source = wx_source.build_source(on_outgoing=self._bind_outgoing_server)
        except Exception as e:  # noqa: BLE001
            log.error(f"本地库收件源启动失败：{e}")
            return

        try:
            source.prime()
            if cancelled.is_set():
                return
            RUNTIME.publish_store(cancelled, source.store)
            wrong_key_rounds = 0
            while not cancelled.is_set():
                try:
                    for data in source.poll():
                        if cancelled.is_set():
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
                    cancelled.wait(max(1.0, source.poll_seconds))
                    continue
                except Exception as e:  # noqa: BLE001
                    log.warning(f"轮询本地库出错：{e}")
                cancelled.wait(source.poll_seconds)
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
        while not self._cancelled.is_set():
            store = RUNTIME.store
            if store is not None:
                attachment = resolve_attachment(store, raw)
                if attachment:
                    message = replace(message, attachments=_attachment_segments(attachment))
                    break
            if time.monotonic() >= deadline:
                break
            self._cancelled.wait(MEDIA_POLL_SECONDS)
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
