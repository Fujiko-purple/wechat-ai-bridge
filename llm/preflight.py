# -*- coding: utf-8 -*-
"""方案 A · 第 2/4 次共享的**上下文前缀**（llm/preflight.py，2026-10-30）。

依据 docs/00_契约/09_三段调用方案A.md §2：第 2 次（工具规划）与第 4 次（记忆判断）
共享同一段上下文，但**不共享工具权限**。顺序沿用现有上下文结构，不另造一套：

    【第一部分 · 群里最近的聊天（按时间顺序）】
    【这段对话之前聊过的内容（已压缩成备忘）】
    【完整上下文对话内容】
    【细检索 / 知识库注入】
    【当前用户问题】

边界
====
· **只做字符串拼装**：不读库、不调模型、不发网络；
· 主回复人设 / 系统附加 / 表情标签**不进入**这段前缀（契约 §2 / §4）；
· R2/R4 共享前缀**不再额外按字符截断**（用户 2026-10-31 明确要求）；底层检索仍保留自己的条数/文本预算；
· 两段前缀逐字节一致：Brain 每轮只算一次，R2 直接用、R4 从 request_id 取同一份
  （见 memory/worker.py 的 remember_prefix / pop_prefix）。

为什么由 Brain 算、而不是各阶段自己拼
====================================
R1 的 _kb.text、context、summary、history 只在 Brain.reply 里同时可见；
让 R2/R4 各自再拼一遍必然漂移（顺序、截断、空白都会不一样）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "CONTEXT_TAG",
    "DEFAULT_CONTEXT_CHARS",
    "DEFAULT_FINE_CHARS",
    "DEFAULT_RECENT_CHARS",
    "DEFAULT_SUMMARY_CHARS",
    "FIRST_TAG",
    "FINE_TAG",
    "QUESTION_TAG",
    "SECTION_TAGS",
    "SUMMARY_TAG",
    "SharedPrefix",
    "build_shared_prefix",
    "render_history",
    "split_first_part",
]

#: build_context() 里第一部分的头（**逐字复制**，别改 —— 要靠它拆分已有上下文）
FIRST_TAG = "【第一部分 · 群里最近的聊天（按时间顺序）】"
SUMMARY_TAG = "【这段对话之前聊过的内容（已压缩成备忘）】"
CONTEXT_TAG = "【完整上下文对话内容】"
FINE_TAG = "【细检索 / 知识库注入】"
QUESTION_TAG = "【当前用户问题】"

#: 顺序就是契约 §2 的顺序（测试按这个顺序钉住）
SECTION_TAGS: tuple[str, ...] = (FIRST_TAG, SUMMARY_TAG, CONTEXT_TAG, FINE_TAG, QUESTION_TAG)

# 2026-10-31：用户明确要求 R2/R4 不做字符截断，全部上下文都带上。
# 0 = 不限制（见 _bound / render_history）；不再按 2k/8k/12k 截断。
DEFAULT_RECENT_CHARS = 0
DEFAULT_SUMMARY_CHARS = 0
DEFAULT_CONTEXT_CHARS = 0
DEFAULT_FINE_CHARS = 0

#: 单条历史渲染上限；0 = 不截断（与共享前缀的 0 语义一致）
DEFAULT_HISTORY_ITEM_CHARS = 0


def _bound(text: Any, limit: int) -> str:
    """按字符截断；limit <= 0 = 不截断（用户明确要求 R2/R4 全量）。"""
    body = str(text or "").strip()
    if not body:
        return ""
    cap = int(limit or 0)
    if cap <= 0 or len(body) <= cap:
        return body
    return body[:cap] + "…（已截断）"


def render_history(history: list | None, *, item_chars: int = DEFAULT_HISTORY_ITEM_CHARS,
                   limit: int = DEFAULT_RECENT_CHARS) -> str:
    """把最近对话渲染成"对方/小助手：…"的行；**不包含 system**（契约 §2）。"""
    rows: list[str] = []
    for item in (history or []):
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip().lower()
        if role == "system":
            continue
        content = " ".join(str(item.get("content") or "").split())
        if not content:
            continue
        try:
            from chat.media import _appmsg_text
            content = _appmsg_text(content)
        except Exception:                                # noqa: BLE001
            pass
        who = "小助手" if role == "assistant" else "对方"
        cap = int(item_chars or 0)
        rows.append("%s：%s" % (who, content if cap <= 0 else content[:cap]))
    return _bound("\n".join(rows), limit)


def split_first_part(context: str) -> tuple[str, str]:
    """把 build_context() 的输出拆成（第一部分的**正文**, 其余）。

    没有【第一部分】时前者为空（调用方用 history 兜底）。
    ⚠️ 只按**固定标题**切，不做启发式 —— 标题改了这里必须同步（常量在文件头）。
    """
    text = str(context or "").strip()
    if not text.startswith(FIRST_TAG):
        return "", text
    rest = text[len(FIRST_TAG):]
    cut = len(rest)
    for tag in ("【第二部分", "【你记得的事】"):
        idx = rest.find(tag)
        if idx >= 0:
            cut = min(cut, idx)
    return rest[:cut].strip(), rest[cut:].strip()


@dataclass
class SharedPrefix:
    """R2/R4 共享前缀的原料（全部由 Brain.reply 从**已有**数据取出）。"""

    question: str = ""
    history: list = field(default_factory=list)
    summary: str = ""
    context: str = ""
    fine: str = ""
    now: str = ""
    recent_chars: int = DEFAULT_RECENT_CHARS
    summary_chars: int = DEFAULT_SUMMARY_CHARS
    context_chars: int = DEFAULT_CONTEXT_CHARS
    fine_chars: int = DEFAULT_FINE_CHARS


def build_shared_prefix(parts: SharedPrefix) -> str:
    """按契约 §2 的顺序拼共享前缀；空段**整段省略**（不留空标题）。"""
    first_raw, rest_context = split_first_part(parts.context)
    first = first_raw or render_history(parts.history, limit=parts.recent_chars)
    blocks: list[str] = []
    for tag, body in (
        (FIRST_TAG, _bound(first, parts.recent_chars)),
        (SUMMARY_TAG, _bound(parts.summary, parts.summary_chars)),
        (CONTEXT_TAG, _bound(rest_context, parts.context_chars)),
        (FINE_TAG, _bound(parts.fine, parts.fine_chars)),
    ):
        if body:
            blocks.append(tag + "\n" + body)
    question = str(parts.question or "").strip()
    blocks.append(QUESTION_TAG + "\n" + (question or "（空）"))
    return "\n\n".join(blocks)
