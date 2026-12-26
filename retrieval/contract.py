# -*- coding: utf-8 -*-
"""检索契约（retrieval/contract.py）—— v2 检索层**唯一对外接口**。

设计目标（本项目核心目标「找得准」的接口基础）：
    调用方（llm/brain.py、app/bot.py）只认本文件的类型，**不知道**底下是
    旧 Python 检索（retrieval/legacy）还是 v2 检索实现。
    换实现 = 改配置 retrieval.impl（或显式 kind），调用点一个字不动。

三件东西：

    RetrieveRequest   一次检索的输入（问句 / 群 / 说话人 / 条数预算 / 提示 / 截止）
    RetrieveResult    一次检索的输出（**注入文本** + 命中条目 + 规划 + 轨迹 + 降级信息）
    Retriever         实现协议：async retrieve(req) -> RetrieveResult

字段口径（v2 必须遵守；legacy 适配器按能力尽力填，填不了的在 trace 里**明说**）：

    result.text        注入 prompt 的唯一字符串（调用方只消费它）。
                       —— 原有链路对 prompt 的注入是**整段字符串**（知识库段 + 对话块 +
                       画像段 + 动态段，段间 "\\n\\n"）。逐字节等价的第一判据就是它；
                       v2 也必须产出同一形状的注入文本，而不是让调用方自己拼。
    result.items       命中条目，按**注入顺序**排列：
                         text      条目正文（实现拿不到正文时为空串，meta 里标 text_available）
                         score     相关性分（单调即可，legacy 用余弦，没有就是 0.0）
                         source    来源标签（legacy: "kb:<分类>"；v2 自定，但要稳定）
                         entry_id  知识库 id / 消息 uid（可空）
                         meta      实现私有附加信息（标题/排名/是否截断/是否精确锁定…）
    result.plan        规划器结论，**五个键固定**：
                         need      bool | None（None = 没判/没规划）
                         domains   list[str]（legacy 没有这个维度 -> 恒空）
                         classes   list[str]（同上）
                         entities  list[str]（legacy = 关键词硬命中表命中的专名）
                         keywords  list[str]（检索式；legacy = 规划器 queries）
    result.trace       可追溯信息（耗时/走了哪条路/降级原因/旧实现的原始规划快照…）。
                       **不得放敏感信息**（密钥、完整 prompt 不进这里）。
                       scope="context" 额外遵守 CONTEXT_TRACE_KEYS：query/strategy/
                       候选/选中/预算丢弃/注入分段/降级都要留痕；正文只存
                       <=180 字 snippet，不重复存整段原文。
    result.degraded    True = 这次走了降级路径（规划失败 / 回落到字面 / 明细拿不到…）。
                       调用方**不需要**因此改变行为 —— 文本仍是可用的。
    result.error_code  空串 = 正常；否则是**稳定**的短错误码（给日志/监控，不给人看）。

⚠️ 兼容性约定
    · top_k = 0 表示「用实现自己的默认预算」（legacy = brain.kb_top_n）。
    · need_hint / deadline_ms 是**提示**：legacy 不改变既有行为（忽略），
      但必须在 trace 里如实记录 "ignored"，不许假装遵守。
    · history / summary / scope 是**对题目字段的扩展**（默认值 = 旧行为）：
      legacy 规划器需要最近聊天和群聊备忘，否则等价性无从谈起；
      scope="context" 是 app/bot.py 的消息上下文检索（另一类检索，同一套壳）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, TypedDict, runtime_checkable

__all__ = [
    "CONTEXT_TRACE_KEYS", "ITEM_KEYS", "PLAN_KEYS", "SCOPE_CONTEXT", "SCOPE_KB",
    "SCOPES", "RetrieveItem", "RetrievePlan", "RetrieveRequest", "RetrieveResult",
    "Retriever", "empty_plan",
]

#: 知识库检索（默认）
SCOPE_KB = "kb"
#: 消息上下文检索（app/bot.py 的第二类检索）
SCOPE_CONTEXT = "context"
SCOPES = (SCOPE_KB, SCOPE_CONTEXT)

#: plan 的五个固定键（**顺序也是契约的一部分**：报告/测试按它渲染）
PLAN_KEYS = ("need", "domains", "classes", "entities", "keywords")
#: item 的五个固定键
ITEM_KEYS = ("text", "score", "source", "entry_id", "meta")

#: context scope 的 trace 必填键（scope="context" 的实现必须填齐；缺失 = 没留痕）。
#: 正文只允许有界 snippet（<=180 字），不得复制整段原文；结构见
#: retrieval/legacy/retrieve.py::build_context 的 return_trace 文档。
CONTEXT_TRACE_KEYS = (
    "query", "scope", "stage", "invoked_by",
    "recent_n", "hit_n", "hit_max_chars", "vector",
    "recent", "candidates", "selected", "dropped", "injection",
    "degraded", "error_code",
)


class RetrieveItem(TypedDict):
    """一条命中（形状固定；meta 可放实现私有字段）。"""

    text: str
    score: float
    source: str
    entry_id: str | int | None
    meta: dict


class RetrievePlan(TypedDict):
    """规划器结论（五个键固定，缺的用空列表/None 表示「没有这个维度」）。"""

    need: bool | None
    domains: list[str]
    classes: list[str]
    entities: list[str]
    keywords: list[str]


def empty_plan(need: bool | None = None) -> RetrievePlan:
    """空规划（各实现拿不到规划时用它，保证五个键齐全）。"""
    return {
        "need": need,
        "domains": [],
        "classes": [],
        "entities": [],
        "keywords": [],
    }


@dataclass
class RetrieveRequest:
    """一次检索的输入。

    ⚠️ 前六个字段是题目定的契约；history/summary/scope 是**扩展**（默认值 = 旧行为）。
    """

    query: str
    group_id: str = ""
    speaker: str = ""
    #: 期望条数；**0 = 用实现的默认预算**（legacy = brain.kb_top_n，逐字节等价的前提）
    top_k: int = 0
    #: 调用方对「要不要查」的提示（legacy 不据此改变行为，只记 trace）
    need_hint: bool | None = None
    #: 整次检索的截止（毫秒，None = 不限）；legacy 不改变既有超时，只记 trace
    deadline_ms: int | None = None
    # ---- 以下为扩展字段 ----
    #: 最近对话历史（legacy 规划器只取其中的 user 问句）
    history: list | None = None
    #: 群聊备忘/摘要（legacy 规划器的 memo）
    summary: str = ""
    #: "kb"（默认）| "context"
    scope: str = SCOPE_KB

    def __post_init__(self) -> None:
        scope = str(self.scope or SCOPE_KB).strip().lower()
        if scope not in SCOPES:
            raise ValueError(
                "RetrieveRequest.scope 只支持 %r，收到 %r" % (SCOPES, self.scope))
        self.scope = scope
        if self.query is None:
            self.query = ""
        self.query = str(self.query)
        self.group_id = str(self.group_id or "")
        self.speaker = str(self.speaker or "")
        try:
            self.top_k = int(self.top_k or 0)
        except (TypeError, ValueError):
            raise ValueError("RetrieveRequest.top_k 必须是整数（0 = 用实现默认），收到 %r"
                             % (self.top_k,)) from None
        if self.top_k < 0:
            raise ValueError("RetrieveRequest.top_k 不能为负：%r" % (self.top_k,))
        if self.deadline_ms is not None:
            try:
                self.deadline_ms = int(self.deadline_ms)
            except (TypeError, ValueError):
                raise ValueError("RetrieveRequest.deadline_ms 必须是整数或 None，收到 %r"
                                 % (self.deadline_ms,)) from None
            if self.deadline_ms <= 0:
                raise ValueError("RetrieveRequest.deadline_ms 必须为正数：%r"
                                 % (self.deadline_ms,))
        if not self.summary:
            self.summary = ""


@dataclass
class RetrieveResult:
    """一次检索的输出（调用方只消费 text；其余字段用于追溯/监控/换实现）。"""

    items: list[RetrieveItem] = field(default_factory=list)
    plan: RetrievePlan = field(default_factory=lambda: empty_plan())
    trace: dict = field(default_factory=dict)
    degraded: bool = False
    error_code: str = ""
    #: 注入 prompt 的唯一字符串（见模块 docstring 的说明）
    text: str = ""

    @property
    def ok(self) -> bool:
        """正常 = 没降级、没错误码。"""
        return not self.degraded and not self.error_code

    def to_dict(self) -> dict:
        """可 JSON 序列化的纯字典（报告/日志/测试用；trace 必须可序列化）。"""
        return {
            "text": self.text,
            "items": [dict(x) for x in (self.items or [])],
            "plan": {k: self.plan.get(k) for k in PLAN_KEYS},
            "trace": dict(self.trace or {}),
            "degraded": bool(self.degraded),
            "error_code": str(self.error_code or ""),
        }


@runtime_checkable
class Retriever(Protocol):
    """检索实现协议 —— **唯一接口**。

    实现方只需要：async def retrieve(req: RetrieveRequest) -> RetrieveResult
    同步/阻塞实现请自己在内部丢线程（不要阻塞事件循环）。
    """

    async def retrieve(self, req: RetrieveRequest) -> RetrieveResult:
        ...
