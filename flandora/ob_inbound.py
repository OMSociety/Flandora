"""入站消息的结构化还原：把微信侧的 @ 与引用还原成消息段。

微信桌面端拿到的正文是一段扁平文本，两处结构只能从文本里认出来：

- **@ 提及**：真正的 @ 是「@昵称」后面跟一个 U+2005（四分之一空格）或 U+200B；
  用户手打的 `@昵称` 后面没有这个分隔符。这是区分「真 @」与「只是打了个 @」的
  唯一依据，实测本机库里 5 条带分隔符的消息全部是选中成员产生的提及。
  这两个字符本身只是标记而非内容：识别完就从输出的文本段里清掉，不给客户端看。
- **引用消息**：被引内容在 appmsg 的 `<refermsg>` 里，`<svrid>` 就是被引消息的
  服务端号，可用它回查 `message_id`，还原成 v11 的 `reply` 段。

还原不出来的部分一律保持原样：认不出的 @ 保留「@昵称」这段文字（只清掉后面那个
不可见的标记字符），查不到的引用 id 记 0，绝不猜测或丢弃。这里只产领域段，
OneBot 的字段形状由渲染层负责。
"""

from __future__ import annotations

import re

from . import ob_ids
from .domain.message import Mention, Reply, Segment, Text

# 微信用来标记「这是一个选中的提及」的分隔符（U+2005 见得多，U+200B 也见过）
MENTION_SEPARATORS = "\u2005\u200b"
# 空格可以是名字的一部分；不能越过下一个 @、换行或分隔符拼接候选。
_MENTION_RE = re.compile(rf"[@＠]([^@＠\r\n{MENTION_SEPARATORS}]{{1,64}})[{MENTION_SEPARATORS}]")
# 标记字符只用于识别，进不了客户端可见的文本
_MARKER_CLEANUP = str.maketrans("", "", MENTION_SEPARATORS)


def _push_text(segments: list[Segment], raw: str) -> None:
    """文本段入列前清掉标记字符；清完什么都不剩就不加空段。"""
    cleaned = raw.translate(_MARKER_CLEANUP)
    if cleaned:
        segments.append(Text(cleaned))


def split_mentions(text: str, resolve) -> list[Segment]:
    """把正文里真正的 @ 拆成 at 段。

    `resolve(昵称)` 返回该成员的 OneBot user_id；返回 0 表示认不出这个人，
    这一处 @ 保留「@昵称」这段文字，不做任何猜测。

    标记字符必须先用后清：它是判断「这是不是真 @」的唯一依据，清早了就再也认不出
    提及；输出的文本段里不留它。
    """
    segments: list[Segment] = []
    if not text:
        return segments
    pos = 0
    for match in _MENTION_RE.finditer(text):
        user_id = resolve(match.group(1))
        if not user_id:
            continue
        if match.start() > pos:
            _push_text(segments, text[pos : match.start()])
        segments.append(Mention(user_id=int(user_id), name=match.group(1)))
        pos = match.end()
    if pos < len(text):
        _push_text(segments, text[pos:])
    return segments


def reply_segment(quote, lookup) -> Reply | None:
    """把引用信息还原成 reply 段。

    `lookup(服务端号)` 返回被引消息的 message_id；查不到（那条消息没被本进程推送过）
    时 id 记 0——段本身仍在，客户端据此知道这是一条引用，只是没法按 id 取原文。
    """
    if quote is None or not quote.server_id:
        return None
    message_id = lookup(quote.server_id)
    return Reply(message_id=int(message_id or 0))


def resolve_from_names(names: dict, name: str) -> int:
    """按显示名查 user_id；没有或重名都返回 0（调用方据此保留原文）。

    `names` 是 wxid → 显示名 的映射（发送者本人视角的名字表）。重名的人不止一个时
    无法确定 @ 的是谁，宁可保留文本也不指错人。
    """
    if not name or not name.strip():
        return 0
    hits = [wxid for wxid, shown in names.items() if shown == name]
    if len(hits) != 1:
        return 0
    return ob_ids.contact_id(hits[0])
