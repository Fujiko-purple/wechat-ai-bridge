# -*- coding: utf-8 -*-
"""公共工具后端接线（阶段 7：把 search / summary / kb 从「待接线」接活）。

背景
====
app/tool_registry.py 里 search / summary / kb 三个内置工具声明为
uses_backend=True，执行时走通用适配器 _backend_call，要求调用方先
bind_backend(name, backend) 注入 backend(args, ctx) -> Any。
**在本次改动之前，全项目没有任何代码调用 bind_backend** —— 所以管理台「工具」页
把它们标成「待接线」，真正调用会 fail-closed 抛 ToolUnavailable
(code=backend_not_bound)。

本模块就是那层「接线」：把进程里已经建好的 store / brain 包成三个只读后端，
在启动链路里绑定到全局注册表 DEFAULT_REGISTRY。

三条铁律
========
1. **fail-closed**：依赖缺失（store/brain 为 None、store 没有对应方法、检索实现
   构造失败）时**不绑定**，并在返回值里写清原因。绝不注册一个「返回空列表」的假
   后端 —— 那会把「还没接线」伪装成「查不到」。
2. **只读**：三个后端只查库/读 kv/走既有检索契约，不写库、不发消息、不出网
   （search 的规划器若配置开启，会走 brain 既有的模型链路，和主回复检索同源）。
3. **不持有账号状态**：账号/群从每次调用的 ToolCallContext 取，后端闭包只捕获
   store/brain 这类进程级依赖，不缓存 per-account 结果。

三个工具
========
工具     数据来源                                                        返回
kb       store.kb_search(query, limit, group_id, enabled_only=True)      {items, count, ...}
summary  kv conv_summary:<group_id> / conv_summary_segs:<gid>            {group_id, summary, chars, ...}
search   retrieval.build_retriever(brain=...).retrieve(...)              {items, count, plan, ...}

用法::

    from app import tool_backends

    # 启动链路里（store/brain 建好之后）：
    info = tool_backends.bind_default_backends(store=store, brain=brain, cfg=CFG)
    # info = {"bound": [...], "rebound": [...], "skipped": [...], "wired": {...}, ...}

    # 独立管理台（只有 store、没有 brain）：
    tool_backends.bind_default_backends(store=store, brain=None, cfg=cfg)
    # -> kb/summary 绑定；search 跳过（brain_missing），仍然 fail-closed

幂等：重复调用用 replace=True 重绑（启动 + webapp 可能各调一次）。
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable, Mapping, Optional

from app import tool_registry as tr

log = logging.getLogger("tools.backends")

__all__ = ["bind_default_backends", "TOOL_NAMES", "DEFAULT_TOP_K", "MAX_TOP_K"]

#: 本模块负责接线的三个工具（顺序 = 管理台 public 组的声明顺序）
TOOL_NAMES = ("search", "summary", "kb")

#: 与 ToolSpec.parameters 的默认值保持一致
DEFAULT_TOP_K = 8
MAX_TOP_K = 50

#: 返回给模型的正文预算（工具结果会整段塞回对话，别把 8 条 4000 字正文原样灌进去）
KB_CONTENT_CHARS = 500
SEARCH_ITEM_CHARS = 600
SEARCH_TEXT_CHARS = 3000


# ====================================================================== 小工具
def _clip(text: Any, limit: int) -> tuple[str, bool, int]:
    """截断一段文本 -> (截后文本, 是否截了, 原长度)。limit<=0 = 不截。"""
    raw = str(text or "")
    n = len(raw)
    if limit > 0 and n > limit:
        return raw[:limit], True, n
    return raw, False, n


def _group_id(args: Mapping[str, Any], ctx: tr.ToolCallContext) -> str:
    """群 id：显式参数优先，空则用调用上下文里的当前群。"""
    got = str((args or {}).get("group_id") or "").strip()
    if got:
        return got
    return str(getattr(ctx, "group_id", "") or "").strip()


def _top_k(args: Mapping[str, Any], default: int = DEFAULT_TOP_K) -> int:
    """top_k 归一化：非法/缺省用默认，夹在 [1, 50]。"""
    try:
        value = int((args or {}).get("top_k") or default)
    except (TypeError, ValueError):
        value = default
    return max(1, min(MAX_TOP_K, value))


def _query(args: Mapping[str, Any], tool: str) -> str:
    """取 query；注册表已经校验过必填，这里再兜一道（直接调 backend 时也安全）。"""
    text = str((args or {}).get("query") or "").strip()
    if not text:
        raise tr.ToolArgumentError("缺少必填参数 query", tool=tool)
    return text


def _kb_item(row: Mapping[str, Any]) -> dict:
    """一条 knowledge 行 -> 给模型看的精简条目（正文截断，保留原长度）。"""
    content, cut, chars = _clip(row.get("content"), KB_CONTENT_CHARS)
    return {
        "id": row.get("id"),
        "group_id": str(row.get("group_id") or ""),
        "category": str(row.get("category") or ""),
        "title": str(row.get("title") or ""),
        "content": content,
        "content_chars": chars,
        "content_truncated": cut,
        "tags": str(row.get("tags") or ""),
        "source": str(row.get("source") or ""),
        "enabled": bool(row.get("enabled", True)),
        "updated_at": int(row.get("updated_at") or 0),
    }


def _search_item(item: Mapping[str, Any]) -> dict:
    """契约 RetrieveItem -> 给模型看的精简条目（保留 id/score/text 等题目字段）。"""
    meta = item.get("meta") if isinstance(item.get("meta"), Mapping) else {}
    text, cut, chars = _clip(item.get("text"), SEARCH_ITEM_CHARS)
    try:
        score = float(item.get("score") or 0.0)
    except (TypeError, ValueError):
        score = 0.0
    entry_id = item.get("entry_id")
    return {
        "id": entry_id,
        "entry_id": entry_id,
        "score": score,
        "source": str(item.get("source") or ""),
        "text": text,
        "text_chars": chars,
        "text_truncated": cut,
        "title": str(meta.get("title") or ""),
        "category": str(meta.get("category") or ""),
        "group_id": str(meta.get("group_id") or ""),
        "tags": str(meta.get("tags") or ""),
        "rank": meta.get("rank"),
        "exact": bool(meta.get("exact")),
    }


async def _kv_get(store: Any, key: str, default: str = "") -> str:
    """store.kv_get 放到线程里跑（sqlite 是阻塞调用，别堵事件循环）。"""
    out = await asyncio.to_thread(store.kv_get, key, default)
    return str(out or "")


# ====================================================================== kb
def _make_kb_backend(store: Any) -> Callable[..., Any]:
    """kb -> store.kb_search(...)，返回 {items, count, query, group_id, top_k}。"""

    async def backend(args: Mapping[str, Any], ctx: tr.ToolCallContext) -> dict:
        query = _query(args, "kb")
        gid = _group_id(args, ctx)
        top_k = _top_k(args)
        rows = await asyncio.to_thread(
            store.kb_search, query, limit=top_k, group_id=gid, enabled_only=True)
        items = [_kb_item(r) for r in (rows or []) if isinstance(r, Mapping)]
        return {
            "tool": "kb",
            "query": query,
            "group_id": gid,
            "top_k": top_k,
            "count": len(items),
            "items": items,
        }

    return backend


# ====================================================================== summary
def _make_summary_backend(store: Any) -> Callable[..., Any]:
    """summary -> kv 里的群滚动摘要；读不到返回空摘要 + 原因（不抛）。"""

    async def backend(args: Mapping[str, Any], ctx: tr.ToolCallContext) -> dict:
        gid = _group_id(args, ctx)
        out: dict = {
            "tool": "summary",
            "group_id": gid,
            "summary": "",
            "chars": 0,
            "has_summary": False,
            "segs_count": 0,
            "available": True,
            "reason": "",
        }
        if not gid:
            out.update(available=False, reason="no_group_id")
            return out
        try:
            text = (await _kv_get(store, "conv_summary:" + gid)).strip()
            raw_segs = await _kv_get(store, "conv_summary_segs:" + gid, "[]")
            try:
                segs = json.loads(raw_segs or "[]")
                nsegs = len(segs) if isinstance(segs, list) else 0
            except Exception:                                      # noqa: BLE001
                nsegs = 0
        except Exception as e:                                     # noqa: BLE001
            log.warning("读群摘要失败（group=%s）：%s", gid, e)
            out.update(available=False, reason="read_error",
                       error="%s: %s" % (type(e).__name__, e))
            return out
        out.update(
            summary=text,
            chars=len(text),
            has_summary=bool(text),
            segs_count=nsegs,
            reason="" if text else "no_summary",
        )
        return out

    return backend


# ====================================================================== search
def _make_search_backend(retriever: Any, store: Optional[Any], brain: Any,
                         cfg: Optional[Mapping[str, Any]]) -> Callable[..., Any]:
    """search -> retrieval 契约（build_retriever）检索，返回契约条目的精简版。"""

    async def backend(args: Mapping[str, Any], ctx: tr.ToolCallContext) -> dict:
        # 延迟 import：让管理台只绑 kb/summary 时不必拉起检索依赖
        from retrieval.contract import RetrieveRequest

        query = _query(args, "search")
        gid = _group_id(args, ctx)
        top_k = _top_k(args)

        # 群滚动摘要能给规划器提供「最近处境」，与主回复检索同源；读不到就空串
        summary = ""
        if store is not None and gid:
            try:
                summary = (await _kv_get(store, "conv_summary:" + gid)).strip()
            except Exception as e:                                 # noqa: BLE001
                log.debug("search 读群摘要失败（忽略，按空摘要检索）：%s", e)

        req = RetrieveRequest(query=query, group_id=gid, top_k=top_k, summary=summary)
        res = await retriever.retrieve(req)
        items = [_search_item(it) for it in (getattr(res, "items", None) or [])
                 if isinstance(it, Mapping)]
        text, cut, chars = _clip(getattr(res, "text", ""), SEARCH_TEXT_CHARS)
        try:
            plan = dict(getattr(res, "plan", None) or {})
        except Exception:                                          # noqa: BLE001
            plan = {}
        trace = getattr(res, "trace", None) or {}
        out = {
            "tool": "search",
            "query": query,
            "group_id": gid,
            "top_k": top_k,
            "count": len(items),
            "items": items,
            "plan": plan,
            "degraded": bool(getattr(res, "degraded", False)),
            "error_code": str(getattr(res, "error_code", "") or ""),
            "impl": str((trace or {}).get("impl") or "") if isinstance(trace, Mapping) else "",
        }
        if text:
            out.update(text=text, text_chars=chars, text_truncated=cut)
        return out

    return backend


def _build_default_retriever(brain: Any, cfg: Optional[Mapping[str, Any]]) -> Any:
    """按配置构造知识库检索实现（默认 legacy；v2 未实现时显式失败 -> 不绑定）。"""
    from retrieval import build_retriever
    kw: dict = {}
    if isinstance(cfg, Mapping):
        kw["cfg"] = dict(cfg)
    return build_retriever(brain=brain, **kw)


# ====================================================================== 绑定入口
def bind_default_backends(store: Any = None, brain: Any = None,
                          cfg: Optional[Mapping[str, Any]] = None, *,
                          retriever_factory: Optional[Callable[[], Any]] = None) -> dict:
    """给 search / summary / kb 绑定默认后端（幂等：已绑定则 replace=True 重绑）。

    参数
        store              storage.store.Store（kb 要有 kb_search；summary 要有 kv_get）
        brain              llm.brain.Brain（search 的检索契约要 brain；不传则 search 跳过）
        cfg                完整配置（传给 retrieval.build_retriever；None = 读 config.yaml）
        retriever_factory  测试用：无参可调用，返回实现了 async retrieve(req) 的对象；
                           给了就不调用 build_retriever。

    返回
        {
          "schema": "tool_backends.v1",
          "bound": ["kb", ...],        # 本次新绑定
          "rebound": [...],            # 本次覆盖已有绑定
          "skipped": [{"name", "reason", "error"?}, ...],
          "wired": {"search": bool, "summary": bool, "kb": bool},
          "executable": int,           # wired 的个数
          "summary": "中文一行摘要",
          "reason": "跳过原因拼接",
        }

    **依赖缺失时保持 fail-closed**：不绑定、写清 reason，不返回假成功。
    """
    bound: list = []
    rebound: list = []
    skipped: list = []

    def _skip(name: str, reason: str, error: Any = "") -> None:
        row = {"name": name, "reason": reason}
        if error:
            row["error"] = str(error)[:300]
        skipped.append(row)

    def _bind(name: str, backend: Callable[..., Any]) -> None:
        try:
            already = tr.has_backend(name)
            tr.bind_backend(name, backend, replace=True)
        except Exception as e:                                     # noqa: BLE001
            log.warning("绑定工具后端 %s 失败（保持 fail-closed）：%s", name, e)
            _skip(name, "bind_failed", "%s: %s" % (type(e).__name__, e))
            return
        (rebound if already else bound).append(name)

    # ---- kb：只要 store 有 kb_search ----
    if store is None:
        _skip("kb", "store_missing")
    elif not callable(getattr(store, "kb_search", None)):
        _skip("kb", "store_missing_kb_search")
    else:
        _bind("kb", _make_kb_backend(store))

    # ---- summary：只要 store 有 kv_get ----
    if store is None:
        _skip("summary", "store_missing")
    elif not callable(getattr(store, "kv_get", None)):
        _skip("summary", "store_missing_kv_get")
    else:
        _bind("summary", _make_summary_backend(store))

    # ---- search：需要 store + brain + 能构造出检索实现 ----
    if brain is None:
        _skip("search", "brain_missing")
    elif store is None:
        _skip("search", "store_missing")
    elif not callable(getattr(store, "kb_search", None)):
        _skip("search", "store_missing_kb_search")
    elif getattr(brain, "store", None) is None and not callable(retriever_factory):
        # 真检索实现要拿 brain.store 读知识库；没有 store 的脑只能用文件兜底，
        # 那不是「群聊知识库检索」—— fail-closed，不假装能查。
        _skip("search", "brain_store_missing")
    else:
        try:
            retriever = (retriever_factory() if callable(retriever_factory)
                         else _build_default_retriever(brain, cfg))
        except Exception as e:                                     # noqa: BLE001
            log.warning("构造检索实现失败（search 保持 fail-closed）：%s", e)
            _skip("search", "retriever_unavailable", "%s: %s" % (type(e).__name__, e))
        else:
            if retriever is None or not callable(getattr(retriever, "retrieve", None)):
                _skip("search", "retriever_invalid")
            else:
                _bind("search", _make_search_backend(retriever, store, brain, cfg))

    wired = {name: tr.has_backend(name) for name in TOOL_NAMES}
    names = bound + rebound
    summary = ("已绑定 " + "/".join(names)) if names else "未绑定任何工具后端"
    if skipped:
        summary += "；跳过 " + "、".join(
            "%s(%s)" % (row["name"], row["reason"]) for row in skipped)
    return {
        "schema": "tool_backends.v1",
        "bound": bound,
        "rebound": rebound,
        "skipped": skipped,
        "wired": wired,
        "executable": sum(1 for v in wired.values() if v),
        "summary": summary,
        "reason": "; ".join("%s=%s" % (row["name"], row["reason"]) for row in skipped),
    }
