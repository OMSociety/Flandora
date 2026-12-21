"""出站动作与执行。

一条客户端消息先由 ``send_plan.plan_message`` 规划成若干动作，再由 ``execute``
统一执行：OneBot 的 ``send_msg`` 与面板的测试发送都走这一条路径，两边不会
再各写一套「先发文字、再发图片、失败怎么算」的逻辑。

发送器只通过 ``domain.window.Sender`` 协议调用；这里不读配置、不认识 OneBot
字段——base64 内联数据、客户端附件目录这类协议细节在准备阶段就解成了本地
文件路径。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum

from .message import SegmentKind
from .window import Sender

log = logging.getLogger("flandora.send")


class SendStatus(StrEnum):
    SENT = "sent"
    SUBMITTED = "submitted"
    FAILED = "failed"
    REFUSED = "refused"


@dataclass(frozen=True)
class SendOutcome:
    """一条动作的执行结果。

    发送器返回状态、未确认原因和冲突标记。只有执行层知道原始段类型，
    由它补上 ``label``，并仅在 SENT 时将 ``text`` 填为归档文案。
    ``draft_conflict`` 表示必须停止同批后续动作。
    """

    status: SendStatus
    label: str = ""
    text: str = ""
    draft_conflict: bool = False


@dataclass(frozen=True)
class MentionTarget:
    """一个要 @ 的成员：整数 ID 优先，没有 ID 时按名字匹配名册。"""

    qq: int | None
    name: str


@dataclass(frozen=True)
class SendText:
    text: str
    label: str = "文字"


@dataclass(frozen=True)
class SendMention:
    targets: tuple[MentionTarget, ...]
    text: str


@dataclass(frozen=True)
class SendMedia:
    """一个已经落到本地文件的媒体段。"""

    kind: SegmentKind
    path: str
    name: str = ""


SendAction = SendText | SendMention | SendMedia

_MENTION_LABEL = "文字+@"

# 媒体段的「人话名字」与出站记录文案：语音/视频只能以文件形式投递，记录里
# 仍按语音/视频归类，面板与监控看到的是同一条消息的形状。
_MEDIA_LABEL = {
    SegmentKind.IMAGE: ("图片", "[图片]"),
    SegmentKind.EMOJI: ("表情", "[表情]"),
    SegmentKind.FILE: ("文件", "[文件]"),
    SegmentKind.VOICE: ("语音（文件形式）", "[语音]"),
    SegmentKind.VIDEO: ("视频（文件形式）", "[视频]"),
}


def execute(
    actions: Sequence[SendAction],
    sender: Sender,
    resolve_mention: Callable[[tuple[MentionTarget, ...]], tuple[list[str], str]],
    contact: str,
) -> list[SendOutcome]:
    """按顺序执行动作，逐条返回结果。

    ``contact`` 是要搜索的微信会话显示名：发送器的每个方法都要它，所以它属于
    本次执行的上下文，而不是某条动作的字段。只有 SENT 可登记为已确认消息。
    """
    outcomes: list[SendOutcome] = []
    blocked = False
    # 同一次 execute 的各段共用发送器锁与隔离窗口绑定；窗口失效后，
    # 后续动作不得改绑其他实例。
    with sender.send_batch():
        for action in actions:
            started = time.monotonic()
            if isinstance(action, SendText):
                name = action.label
            elif isinstance(action, SendMention):
                name = _MENTION_LABEL
            else:
                name, record = _MEDIA_LABEL.get(action.kind, (str(action.kind), ""))
            if blocked:
                outcomes.append(
                    SendOutcome(SendStatus.REFUSED, name, "前段会话或草稿冲突，本段未执行")
                )
                continue
            if isinstance(action, SendText):
                outcome = sender.send_text(contact, action.text)
                record = action.text
            elif isinstance(action, SendMention):
                names, problem = resolve_mention(action.targets)
                if problem:
                    outcomes.append(SendOutcome(SendStatus.REFUSED, name, problem))
                    continue
                outcome = sender.send_mention_text(contact, names, action.text)
                record = f"@{' @'.join(names)} {action.text}".strip()
            else:
                if action.kind not in _MEDIA_LABEL:
                    # 规划层不产这两种段；真出现了也不能假装发出去。
                    reason = f"不支持的消息段 {action.kind}"
                    outcomes.append(SendOutcome(SendStatus.REFUSED, name, reason))
                    continue
                if action.kind in (SegmentKind.IMAGE, SegmentKind.EMOJI):
                    outcome = sender.send_image(contact, action.path)
                else:
                    outcome = sender.send_file(contact, action.path)
            text = record if outcome.status is SendStatus.SENT else outcome.text
            outcomes.append(replace(outcome, label=name, text=text))
            blocked = outcome.draft_conflict
            # 每条动作用了多少时间：客户端觉得「发得慢」时，这里能直接看出是打字、贴图还是搜索会话慢
            log.debug("%s 用时 %.0f ms（%s）", name, (time.monotonic() - started) * 1000, contact)
    return outcomes
