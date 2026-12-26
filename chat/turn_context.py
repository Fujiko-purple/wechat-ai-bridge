# -*- coding: utf-8 -*-
"""一轮对话的上下文构建（chat/turn_context.py）。

从 app/bot.py 的 _build_turn_context 抽出：检索 + 紧邻上文属于同一件事，
调用方只给这一轮的 group_id / names / 问题与显式依赖；模块不读 bot 全局。

接口（唯一 seam）：
    deps = TurnContextDeps(store=..., retriever_factory=..., adjacent_picker=..., ...)
    text = await build_turn_context(group_id=..., names=..., speaker=..., ...,
                                    question=..., deps=deps)

行为与旧实现一致：
  · 先从 store 取最近消息，挑出提问人紧邻的长消息，完整带进检索；
  · 再构造 scope="context" 的 retriever；失败降级为空上下文，不抛。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable

from retrieval.contract import SCOPE_CONTEXT, RetrieveRequest, Retriever
from chat.protocol_clean import strip_embedded_protocol
from prompts import prompt_log

#: store.recent 至少往回多取几条；与人工配置的 ADJ_LOOKBACK 无关。
MIN_RECENT = 6


@dataclass(frozen=True)
class TurnContextDeps:
    """上下文构建的显式依赖（由 app 装配层提供；不隐藏 retriever 构造参数）。"""

    store: Any
    retriever_factory: Callable[..., Retriever]
    adjacent_picker: Callable[..., list]
    bot_names: Any
    vector_search: Any
    recent_n: int
    hit_n: int
    adjacent_lookback: int
    logger: logging.Logger


def _base_context_trace(*, question: str, group_id: str,
                        deps: TurnContextDeps, degraded: bool,
                        error_code: str = "") -> dict:
    """context_retrieval 记录的兜底形状（与 contract.CONTEXT_TRACE_KEYS 对齐）。"""
    hit_n = int(getattr(deps, "hit_n", 0) or 0)
    recent_n = int(getattr(deps, "recent_n", 0) or 0)
    vector_search = getattr(deps, "vector_search", None)
    return {
        "query": str(question or ""),
        "scope": SCOPE_CONTEXT,
        "stage": "context_retrieval",
        "invoked_by": "system",
        "group_id": str(group_id or ""),
        "strategy": "hybrid" if vector_search is not None else "gram",
        "recent_n": recent_n,
        "hit_n": hit_n,
        "hit_max_chars": 0,
        "budget": {"hit_n": hit_n, "hit_max_chars": 0},
        "vector": bool(vector_search),
        "recent": [],
        "candidates": {"gram": [], "vector": [], "exact": [], "mention": []},
        "selected": [],
        "dropped": [],
        "injection": {"chars": 0, "sections": {"recent": 0, "hits": 0, "kb": 0}},
        "degraded": bool(degraded),
        "error_code": str(error_code or ""),
    }


def _normalize_context_trace(trace: dict, *, question: str, group_id: str,
                             deps: TurnContextDeps, degraded: bool,
                             error_code: str = "") -> dict:
    """保证记录里 trace 的契约键齐全；不修改 retriever 返回的原 dict。"""
    out = dict(trace or {})
    for key, value in _base_context_trace(
            question=question, group_id=group_id, deps=deps,
            degraded=degraded, error_code=error_code).items():
        out.setdefault(key, value)
    out["query"] = str(out.get("query") or question or "")
    out["group_id"] = str(out.get("group_id") or group_id or "")
    out["scope"] = str(out.get("scope") or SCOPE_CONTEXT)
    out["stage"] = str(out.get("stage") or "context_retrieval")
    out["invoked_by"] = str(out.get("invoked_by") or "system")
    out["degraded"] = bool(out.get("degraded") or degraded)
    out["error_code"] = str(out.get("error_code") or error_code or "")
    return out


def _record_context_retrieval(*, group_id: str, question: str, trace: dict,
                              elapsed: float, ok: bool, error: str = "") -> None:
    """写一条 kind=context_retrieval 的 prompt 记录；记录失败绝不影响回复。"""
    try:
        # full_context 是给“完整原文”查看的未截断副本，已经在回复记录里；
        # 这里再存一遍会让 context_retrieval 记录膨胀，且违背 trace 只存 snippet 的约定。
        safe_trace = {k: v for k, v in dict(trace or {}).items() if k != "full_context"}
        prompt_log.record(
            kind="context_retrieval",
            group=str(group_id or ""),
            group_id=str(group_id or ""),
            query=str(question or ""),
            trace=safe_trace,
            elapsed=round(float(elapsed or 0.0), 2),
            ok=bool(ok),
            error=str(error or "")[:800],
        )
    except Exception:                                        # noqa: BLE001
        pass


async def build_turn_context(*, group_id: str, names: dict, speaker: str,
                             sender_raw: str, question: str,
                             deps: TurnContextDeps) -> str:
    """构建本轮检索上下文；任何检索失败都降级为空串（旧行为）。

    检索完成后写一条 kind="context_retrieval" 的 prompt 记录（request_id 自动取自
    contextvar）。记录只入 prompt_log 队列，不参与模型调用、不改变返回文本；
    成功/0 命中/异常/降级各写且只写一条。
    """
    if deps.store is None:
        return ""
    recorded = False
    t0 = 0.0
    try:
        # 紧邻上文：提问人自己刚发的长消息，检索时完整带上（不截断）。
        # 必须丢线程：SQLite 的 LIKE 检索没有索引，在协程里跑会阻塞事件循环。
        _adj_uids: set = set()
        try:
            _rec = await asyncio.to_thread(
                deps.store.recent, group_id, max(MIN_RECENT, deps.adjacent_lookback + 3))
            _adj = deps.adjacent_picker(
                _rec, asker=speaker, asker_wxid=sender_raw,
                names=names, question=question)
            _adj_uids = {str(m.get("uid") or "") for m in _adj if m.get("uid")}
            if _adj:
                deps.logger.info(
                    "📜 紧邻上文完整带上 %d 条（%s）—— 不截断（task-129）",
                    len(_adj), "、".join(str(m.get("speaker") or "?") for m in _adj))
        except Exception as e:                                    # noqa: BLE001
            deps.logger.warning("算紧邻上文失败（按普通截断处理，不影响回复）：%s", e)

        t0 = time.perf_counter()
        try:
            retriever = deps.retriever_factory(
                scope=SCOPE_CONTEXT,
                store=deps.store,
                recent_n=deps.recent_n,
                hit_n=deps.hit_n,
                bot_names=deps.bot_names,          # 必须传：「b说你蠢」要召回「机器人好蠢」
                member_names=names,                # 点名加权
                vector_search=deps.vector_search,  # 混合检索；None = 退回纯 2-gram
                keep_full_uids=_adj_uids,          # 紧邻上文完整带上；空集合 = 旧行为
            )
            result = await retriever.retrieve(
                RetrieveRequest(query=question, group_id=group_id, speaker=speaker,
                                scope=SCOPE_CONTEXT))
        except Exception as e:
            # 检索异常也要留痕：降级为空上下文，但记录里带 degraded/error_code。
            elapsed = time.perf_counter() - t0
            trace = _normalize_context_trace(
                {}, question=question, group_id=group_id, deps=deps,
                degraded=True, error_code="context_retrieval_exception")
            trace["error"] = ("%s: %s" % (type(e).__name__, e))[:300]
            _record_context_retrieval(
                group_id=group_id, question=question, trace=trace,
                elapsed=elapsed, ok=False,
                error=str(trace.get("error_code") or ""))
            recorded = True
            raise

        elapsed = time.perf_counter() - t0
        trace = _normalize_context_trace(
            getattr(result, "trace", {}) or {},
            question=question, group_id=group_id, deps=deps,
            degraded=bool(getattr(result, "degraded", False)),
            error_code=str(getattr(result, "error_code", "") or ""))
        # 历史库里可能残留旧版 emit_answer 协议；保留上下文正文，只拆协议壳。
        # trace 的注入字数按**模型实际收到的文本**校正（正常情况下两者相同）。
        final_text = strip_embedded_protocol(result.text)
        injection = trace.get("injection")
        if not isinstance(injection, dict):
            injection = {"chars": 0, "sections": {"recent": 0, "hits": 0, "kb": 0}}
            trace["injection"] = injection
        injection["chars"] = len(final_text)
        # 先落记录再 set_full_context：避免 prompt 记录自动复制一份完整原文。
        _record_context_retrieval(
            group_id=group_id, question=question, trace=trace,
            elapsed=elapsed,
            ok=(not bool(trace.get("degraded"))
                and not str(trace.get("error_code") or "")),
            error=str(trace.get("error_code") or ""))
        recorded = True

        # 供网页「完整原文」查看：模型实际用的是预算内文本，这里是未截断副本。
        _full = str((getattr(result, "trace", {}) or {}).get("full_context") or "")
        if _full:
            prompt_log.set_full_context(_full)
        return final_text
    except Exception as e:                                        # noqa: BLE001
        if not recorded:
            elapsed = (time.perf_counter() - t0) if t0 else 0.0
            trace = _normalize_context_trace(
                {}, question=question, group_id=group_id, deps=deps,
                degraded=True, error_code="context_retrieval_exception")
            trace["error"] = ("%s: %s" % (type(e).__name__, e))[:300]
            _record_context_retrieval(
                group_id=group_id, question=question, trace=trace,
                elapsed=elapsed, ok=False,
                error=str(trace.get("error_code") or ""))
        deps.logger.warning(f"检索上下文失败（降级为无上下文）：{e}")
        return ""
