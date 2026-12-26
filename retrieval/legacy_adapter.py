# -*- coding: utf-8 -*-
"""legacy 检索适配器（retrieval/legacy_adapter.py）—— 把旧 Python 检索包成 contract.Retriever。

## 铁律：默认路径**逐字节等价**

LegacyRetriever.retrieve() 的正文只有一句「按原样调用 kb_plan.plan_and_load(...)」：
不重排、不二次检索、不改注入文本、不额外早退。等价性由三层保证：

  1. 唯一的检索入口还是 plan_and_load（旧链路里 brain.reply 调的就是它）；
  2. 规划/兜底顺序由旧函数自己决定 —— 适配器**不许**在它前面插任何判断
     （尤其「句面兜底（关键词硬命中）必须早于 need==false 早退」这条：
       硬命中在 plan_query 里把 need 强制改成 True，早退在 plan_and_load 里 ——
       适配器如果先看 need 再决定查不查，就会把这个兜底整条跳过）；
  3. 适配器只**读**两个旁路记录口（prompt_log.KB_PLAN / KB_HITS）来填
     plan / items / trace —— 读口子不改变任何检索行为（render_kb 本来就是为
     「这一轮注入了哪几条」写的，见 prompts/prompt_log.py）。

## 能力边界（诚实标注，不假装做到）

  · items：来自 KB_HITS 命中明细（**默认开**，ai.prompt_log_kb_hits）。
    关掉时 items 为空、trace.items_source="disabled"，text 不受影响。
    正文由 store.kb_by_uids(命中 id) 补一次只读查询 —— 明细口子刻意不存正文；
    补不到时 item.text="" 且 meta.text_available=False。
  · plan.domains / plan.classes：旧实现没有这两个维度，恒为空列表；
    plan.entities = 关键词硬命中表命中的专名（旧实现的「确定性专名」）；
    plan.keywords = 规划器 queries。
  · top_k：0 = 不动（用 brain.kb_top_n，等价性默认路径）；>0 时用一个透明代理
    只给 load_knowledge 传 top_n，其余属性原样转发 —— 这是**显式请求**，不是默认路径。
  · need_hint / deadline_ms：旧实现**不遵守**（遵守就会改变既有超时/判断行为），
    只在 trace 里记 honored=False。
  · 异常：plan_and_load 内部已兜住所有规划异常；适配器**不吞**意外异常
    （旧调用点会原样抛给 reply 的调用方，这里保持同样的失败语义）。
    只有「事后抽取 plan/items」这一步的异常会被吞掉：text 已经拿到，不能因为
    记明细失败就让回复炸掉 —— 此时 degraded=True、error_code="legacy_postprocess_error"。

## 消息上下文检索（scope="context"）

app/bot.py 还有一类检索：retrieve.build_context（最近聊天 + 相关历史 + 知识库段）。
它不是知识库规划检索，但同样要「可整体替换」，所以走**同一个壳**：
LegacyContextRetriever 只做一次 asyncio.to_thread(retrieve.build_context, ...) 原样转发，
参数（recent_n/hit_n/bot_names/member_names/vector_search/keep_full_uids）由调用方构造时给定。

它额外请求 build_context(return_trace=True)，把候选/选中/预算丢弃/注入分段放进
RetrieveResult.trace（正文只有 <=180 字 snippet）；trace["full_context"] 保持原有
未截断副本行为。检索异常不抛出，而是返回 degraded=True + error_code 的空结果 + trace。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from prompts import prompt_log
from retrieval.contract import (
    SCOPE_CONTEXT, SCOPE_KB, RetrieveItem, RetrieveRequest, RetrieveResult,
    empty_plan,
)
from retrieval.legacy import kb_plan, retrieve

log = logging.getLogger("retrieval.legacy_adapter")

__all__ = ["IMPL", "LegacyContextRetriever", "LegacyRetriever"]

#: 实现名（配置 retrieval.impl 的取值）
IMPL = "legacy"

#: KB_PLAN 里这些键要进 trace（**不搬** input/sys/coarse：那是完整提示词与候选全文）
_TRACE_PLAN_KEYS = ("need", "queries", "hard", "ms", "skipped", "src", "model",
                    "provider", "error", "coarse_error", "min_cos", "filtered", "raw")


class _TopKBrain:
    """只改写 load_knowledge 的 top_n，其余属性**原样转发**给真 brain。

    为什么需要它：plan_and_load 不接受 top_k（它调 brain.load_knowledge 时不传 top_n）。
    为了「显式 top_k」还能走同一条旧链路，用一个透明代理把 top_n 补进去；
    top_k=0（默认路径）时**根本不构造这个代理**，保证逐字节等价。
    """

    __slots__ = ("_brain", "_top_k")

    def __init__(self, brain: Any, top_k: int) -> None:
        self._brain = brain
        self._top_k = int(top_k)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._brain, name)

    def load_knowledge(self, query, group_id: str = "", speaker: str = "",
                       history=None, kb_queries=None):
        return self._brain.load_knowledge(
            query, top_n=self._top_k, group_id=group_id, speaker=speaker,
            history=history, kb_queries=kb_queries)


def _ctx_get(var) -> Any:
    """读 contextvar 口子；读不到一律 None（**不许**因为记明细影响检索）。"""
    try:
        return var.get()
    except Exception:                                          # noqa: BLE001
        return None


def _plan_from_legacy(bp: dict | None) -> dict:
    """旧 KB_PLAN -> 契约 plan（五个键固定；没有的维度给空列表）。"""
    plan = empty_plan()
    if not isinstance(bp, dict):
        return plan
    need = bp.get("need")
    plan["need"] = need if isinstance(need, bool) else None
    plan["entities"] = [str(x) for x in (bp.get("hard") or []) if str(x or "").strip()]
    plan["keywords"] = [str(x) for x in (bp.get("queries") or []) if str(x or "").strip()]
    # domains / classes：旧实现没有这两个维度 -> 保持空（不许编）
    return plan


def _trace_plan(bp: dict | None) -> dict:
    """KB_PLAN 的**瘦身快照**（trace 用；丢掉完整 prompt 与候选全文）。"""
    if not isinstance(bp, dict):
        return {}
    out = {}
    for k in _TRACE_PLAN_KEYS:
        if k in bp:
            v = bp[k]
            out[k] = v if k not in ("raw",) else str(v or "")[:200]
    out["input_chars"] = len(str(bp.get("input") or ""))
    out["sys_chars"] = len(str(bp.get("sys") or ""))
    out["coarse_count"] = len(bp.get("coarse") or [])
    return out


def _items_from_kb_hits(brain: Any, hits_meta: dict | None) -> tuple[list, dict]:
    """KB_HITS 命中明细 -> 契约 items（正文用 store.kb_by_uids 补一次只读查询）。"""
    hits = [h for h in ((hits_meta or {}).get("hits") or []) if isinstance(h, dict)]
    ids: list = []
    for h in hits:
        rid = h.get("id")
        if rid is not None and rid not in ids:
            ids.append(rid)
    rows: dict = {}
    store = getattr(brain, "store", None) if brain is not None else None
    fn = getattr(store, "kb_by_uids", None)
    enriched = False
    if ids and callable(fn):
        try:
            for r in (fn(ids, enabled_only=False) or []):
                if isinstance(r, dict):
                    rows[r.get("id")] = r
            enriched = True
        except Exception as e:                                 # noqa: BLE001
            log.warning("legacy 适配器：补条目正文失败（items.text 留空）：%s", e)
    items: list = []
    for h in hits:
        rid = h.get("id")
        row = rows.get(rid) or {}
        body = str(row.get("content") or "")
        cos = h.get("cos")
        cat = str(h.get("category") or "").strip()
        items.append(RetrieveItem(
            text=body,
            score=(float(cos) if cos is not None else 0.0),
            source=("kb:" + cat) if cat else "kb",
            entry_id=rid,
            meta={
                "title": str(h.get("title") or ""),
                "category": cat,
                "rank": int(h.get("rank") or 0),
                "chars": int(h.get("chars") or 0),
                "truncated": bool(h.get("truncated")),
                "exact": bool(h.get("exact")),
                "cos": (float(cos) if cos is not None else None),
                "group_id": str(row.get("group_id") or ""),
                "tags": str(row.get("tags") or ""),
                "text_available": bool(body),
            },
        ))
    return items, {"enriched": enriched, "ids": ids}


class LegacyRetriever:
    """旧知识库检索（LLM 规划 -> 双路检索 -> 渲染注入）的适配器。

    用法：
        await build_retriever(brain=brain).retrieve(RetrieveRequest(query=..., ...))
    """

    impl = IMPL

    def __init__(self, brain: Any = None, **kw: Any) -> None:
        # 多余 kw 忽略（工厂会把调用方参数原样透传；v2 换实现时签名可能不同）
        self._brain = brain
        self._kw = dict(kw)

    async def retrieve(self, req: RetrieveRequest) -> RetrieveResult:
        if not isinstance(req, RetrieveRequest):
            raise TypeError("LegacyRetriever.retrieve 需要 RetrieveRequest，收到 %r"
                            % (type(req).__name__,))
        if req.scope != SCOPE_KB:
            raise ValueError("LegacyRetriever 只处理 scope=%r，收到 %r"
                             % (SCOPE_KB, req.scope))
        t0 = time.perf_counter()
        brain = self._brain
        if brain is None:
            return RetrieveResult(
                items=[], plan=empty_plan(), trace={"impl": IMPL, "scope": SCOPE_KB},
                degraded=True, error_code="legacy_no_brain", text="")

        # ① 旁路口子快照（**只读**；用于判断这一轮到底写没写、有没有上一轮的残留）
        before_plan = _ctx_get(prompt_log.KB_PLAN)
        before_hits = _ctx_get(prompt_log.KB_HITS)

        # ② **原样**调用旧入口 —— 规划/兜底/注入顺序全在它里面，适配器不插判断
        target = _TopKBrain(brain, req.top_k) if int(req.top_k or 0) > 0 else brain
        text = await kb_plan.plan_and_load(
            target, req.query, group_id=req.group_id, speaker=req.speaker,
            history=req.history, summary=req.summary)
        text = str(text or "")
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

        # ③ 事后抽取（失败不许影响 text）
        plan = empty_plan()
        trace: dict = {
            "impl": IMPL,
            "scope": SCOPE_KB,
            "elapsed_ms": elapsed_ms,
            "top_k": int(req.top_k or 0),
            "top_k_source": ("request" if int(req.top_k or 0) > 0 else "impl_default"),
            "need_hint": req.need_hint,
            "need_hint_honored": False,
            "deadline_ms": req.deadline_ms,
            "deadline_honored": False,
            "history_turns": len(req.history or []),
            "summary_chars": len(req.summary or ""),
        }
        degraded = False
        error_code = ""
        try:
            after_plan = _ctx_get(prompt_log.KB_PLAN)
            bp = dict(after_plan) if (isinstance(after_plan, dict)
                                      and after_plan is not before_plan) else None
            plan = _plan_from_legacy(bp)
            trace["plan_source"] = "kb_plan" if bp is not None else "unchanged_or_missing"
            trace["legacy_plan"] = _trace_plan(bp)
            if bp:
                skipped = str(bp.get("skipped") or "")
                perr = str(bp.get("error") or "")
                if skipped == "entry_error":
                    degraded = True
                    error_code = "legacy_plan_entry_error"
                elif perr:
                    degraded = True
                    error_code = "legacy_plan_failed"

            after_hits = _ctx_get(prompt_log.KB_HITS)
            if not prompt_log.kb_hits_enabled():
                items, info = [], {"enriched": False, "ids": []}
                trace["items_source"] = "disabled"
            elif not isinstance(after_hits, dict) or after_hits is before_hits:
                items, info = [], {"enriched": False, "ids": []}
                trace["items_source"] = "no_render"
            else:
                items, info = _items_from_kb_hits(brain, after_hits)
                trace["items_source"] = "kb_hits"
            trace["items_enriched"] = bool(info.get("enriched"))
            trace["items_count"] = len(items)
            if isinstance(after_hits, dict) and after_hits is not before_hits:
                trace["kb_dropped"] = int(after_hits.get("dropped") or 0)
                trace["kb_dropped_items"] = list(after_hits.get("dropped_items") or [])
                trace["kb_budget"] = int(after_hits.get("budget") or 0)
                trace["kb_used"] = int(after_hits.get("used") or 0)
        except Exception as e:                                 # noqa: BLE001
            # text 已经拿到了 —— 明细抽取失败只降级标记，绝不让回复炸掉
            log.warning("legacy 适配器：事后抽取 plan/items 失败（text 不受影响）：%s", e)
            items = []
            plan = empty_plan()
            degraded = True
            error_code = "legacy_postprocess_error"
            trace["postprocess_error"] = "%s: %s" % (type(e).__name__, e)

        return RetrieveResult(items=items, plan=plan, trace=trace,
                              degraded=degraded, error_code=error_code, text=text)


class LegacyContextRetriever:
    """消息上下文检索（retrieve.build_context）的适配器（scope="context"）。

    ⚠️ 参数在**构造时**给（bot.py 的 RET/NAMES/VECTOR_SEARCH/_adj_uids 都是模块级状态），
    request 只带 query/group_id/speaker。行为 = 原来那句 asyncio.to_thread(build_context, ...)。
    """

    impl = IMPL

    def __init__(self, store: Any = None, recent_n: int = 40, hit_n: int = 12,
                 bot_names: list | None = None, member_names: dict | None = None,
                 vector_search: Any = None, keep_full_uids: set | None = None,
                 **kw: Any) -> None:
        self.store = store
        self.recent_n = recent_n
        self.hit_n = hit_n
        self.bot_names = bot_names
        self.member_names = member_names
        self.vector_search = vector_search
        self.keep_full_uids = keep_full_uids
        self._kw = dict(kw)

    async def retrieve(self, req: RetrieveRequest) -> RetrieveResult:
        if not isinstance(req, RetrieveRequest):
            raise TypeError("LegacyContextRetriever.retrieve 需要 RetrieveRequest，收到 %r"
                            % (type(req).__name__,))
        if req.scope != SCOPE_CONTEXT:
            raise ValueError("LegacyContextRetriever 只处理 scope=%r，收到 %r"
                             % (SCOPE_CONTEXT, req.scope))
        t0 = time.perf_counter()
        # 与 bot.py 原来的调用**逐参数一致**（唯一区别：这层壳在原调用点外面）
        # return_trace=True 只多带回一份只读 trace；text/full_text 逐字节不变。
        try:
            text, full_text, ctx_trace = await asyncio.to_thread(
                retrieve.build_context, self.store, req.group_id, req.query,
                recent_n=self.recent_n,
                hit_n=self.hit_n,
                kb="",
                bot_names=self.bot_names,
                member_names=self.member_names,
                vector_search=self.vector_search,
                keep_full_uids=self.keep_full_uids,
                return_full=True,
                return_trace=True,
            )
        except Exception as e:                                 # noqa: BLE001
            # 检索失败不能静默：降级为空上下文，但 trace 必须留下失败原因。
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            log.warning("上下文检索异常（降级为空上下文）：%s", e)
            err = "%s: %s" % (type(e).__name__, e)
            trace = {
                "impl": IMPL, "scope": SCOPE_CONTEXT,
                "stage": "context_retrieval", "invoked_by": "system",
                "query": str(req.query or ""), "group_id": str(req.group_id or ""),
                "strategy": "hybrid" if self.vector_search is not None else "gram",
                "recent_n": self.recent_n, "hit_n": self.hit_n,
                "hit_max_chars": getattr(retrieve, "_HIT_MAX_CHARS", 0),
                "vector": bool(self.vector_search),
                "elapsed_ms": elapsed_ms, "chars": 0,
                "recent": [],
                "candidates": {"gram": [], "vector": [], "exact": [], "mention": []},
                "selected": [], "dropped": [],
                "injection": {"chars": 0, "sections": {"recent": 0, "hits": 0, "kb": 0}},
                "keep_full_uids": len(self.keep_full_uids or ()),
                "full_context": "",
                "degraded": True,
                "error_code": "context_retrieval_exception",
                "error": err[:300],
            }
            return RetrieveResult(
                items=[], plan=empty_plan(), trace=trace,
                degraded=True, error_code="context_retrieval_exception", text="")

        text = str(text or "")
        trace = dict(ctx_trace) if isinstance(ctx_trace, dict) else {}
        trace.update({
            "impl": IMPL, "scope": SCOPE_CONTEXT,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "chars": len(text),
            "keep_full_uids": len(self.keep_full_uids or ()),
            "full_context": str(full_text or ""),
        })
        degraded = bool(trace.get("degraded"))
        error_code = str(trace.get("error_code") or "")
        return RetrieveResult(
            items=[], plan=empty_plan(), trace=trace,
            degraded=degraded, error_code=error_code, text=text)
