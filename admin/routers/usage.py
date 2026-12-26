# -*- coding: utf-8 -*-
"""routers/usage.py —— usage 域（P4-A：模块级路由 + Depends 依赖包）

路由是**模块级函数**，依赖由 _dep=Depends(_shared.deps) 注入（**每个 app 一份**，见 routers/_shared.py）。
⚠️ deps() 的 request 参数必须有 : Request 注解，否则 FastAPI 当查询参数用（422）。
⚠️ 注入参数名用 _dep：正文里叫 d 的局部变量很常见，会撞名。
"""

import asyncio
import inspect
import json
import os
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from admin.routers import _shared

router = APIRouter()


@router.get("/api/usage")
def api_usage(days: int = Query(14), _dep=Depends(_shared.deps)):
    """days: 1=今天 / N=最近 N 天 / 0=全部。"""
    days = _dep._as_int(days, 14, 0, 3650)
    if not _dep._has("usage_stats"):
        return {"available": False, "days": days,
                "hint": "store.py 还没有 usage_stats/usage_daily/usage_by_kind（等落地）",
                "total": None, "all_time": None, "today": None, "daily": [], "by_kind": []}

    if days == 1:
        since, label, n_days = _dep._today_start_ts(), "今天", 1
    elif days == 0:
        since, label, n_days = None, "全部", 0
    else:
        since, label, n_days = int(time.time()) - days * 86400, "最近 %d 天" % days, days

    daily_raw = []
    try:
        daily_raw = _dep._call(_dep._fn("usage_daily"), n_days if n_days else 365) or []
    except HTTPException as e:
        _dep.log.warning("usage_daily 失败：%s", e.detail)
    by_kind = []
    try:
        by_kind = _dep._call(_dep._fn("usage_by_kind"), since) or []
    except HTTPException as e:
        _dep.log.warning("usage_by_kind 失败：%s", e.detail)

    # 成功/失败分开的用量（a-store 的 usage_stats_split）：

    split = None
    fn_split = getattr(_dep.store, "usage_stats_split", None)
    if callable(fn_split):
        try:
            split = _dep._call(fn_split, since)
        except HTTPException as e:
            _dep.log.warning("usage_stats_split 失败：%s", e.detail)
    return {
        "available": True,
        "days": days,
        "label": label,
        "since_ts": since,
        "split": split,
        "total": _dep._usage_stats(_dep.store, since),
        "all_time": _dep._usage_stats(_dep.store, None),
        "today": _dep._usage_stats(_dep.store, _dep._today_start_ts()),
        "daily": _dep._fill_days(daily_raw, n_days),
        "by_kind": [_dep._usage_kind_row(k) for k in by_kind],
    }

@router.get("/api/usage/detail")
def api_usage_detail(days: int = Query(14), provider: str = Query(""), model: str = Query(""),
                     kind: str = Query(""), ok: str = Query(""), limit: int = Query(50),
                     offset: int = Query(0), _dep=Depends(_shared.deps)):
    """用量明细：时间 / 厂家 / 模型 / 输入 / 输出 / 合计 / 用途 / 群（task-67）。

    provider 字段由 agent-a-_dep.store 往 usage 表加；**老记录 provider 为空是正常的**，
    前端显示「—」，不要显示 None/空白。
    """
    # ⚠️ 数据访问走 agent-a-store 已经做好的那套（usage_recent / usage_count /
    # usage_facets / usage_by_provider / usage_by_model）—— 不自己另造一套接口。
    recent = getattr(_dep.store, "usage_recent", None)
    if not callable(recent):
        return {"available": False, "items": [], "total": 0,
                "providers": [], "models": [], "by_provider": [], "by_model": [],
                "hint": "store 还没有 usage_recent（等 agent-a-store 的用量明细落地）"}
    limit = _dep._as_int(limit, 50, 1, 500)
    offset = _dep._as_int(offset, 0, 0, 10 ** 9)
    kw = {"provider": _dep._s(provider), "model": _dep._s(model), "kind": _dep._s(kind)}
    # ok: "" = 全部 / "true" = 只看成功 / "false" = 只看失败（task-70）。
    # ⚠️ a-store 正在给 usage_recent 加 ok 参数 —— 这里**按他的签名过滤**，
    #    他还没加也不会报错；一加上就自动生效，前端不用改。
    ok_filter = None
    if _dep._s(ok).lower() in ("true", "1", "yes"):
        ok_filter = True
    elif _dep._s(ok).lower() in ("false", "0", "no"):
        ok_filter = False

    def _supported(fn, params):
        try:
            sig = inspect.signature(fn)
            names = set(sig.parameters)
            if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
                return dict(params)
            return {k: v for k, v in params.items() if k in names}
        except (TypeError, ValueError):
            return dict(params)

    kwargs = _supported(recent, dict(kw, ok=ok_filter)) if ok_filter is not None else _supported(recent, kw)
    kwargs = {k: v for k, v in kwargs.items() if v is not None}
    items = _dep._call(recent, limit=limit, offset=offset, **kwargs) or []
    items = [_dep._usage_row_view(x) for x in items]
    cnt = getattr(_dep.store, "usage_count", None)
    total = _dep._call(cnt, **_supported(cnt, kwargs)) if callable(cnt) else len(items)
    facets = _dep._call(getattr(_dep.store, "usage_facets")) if callable(getattr(_dep.store, "usage_facets", None)) else {}
    days_i = _dep._as_int(days, 14, 0, 3650)
    since = None if days_i == 0 else (
        _dep._today_start_ts() if days_i == 1 else int(time.time()) - days_i * 86400)
    by_prov = (_dep._call(getattr(_dep.store, "usage_by_provider"), since)
               if callable(getattr(_dep.store, "usage_by_provider", None)) else []) or []
    by_model = (_dep._call(getattr(_dep.store, "usage_by_model"), since)
                if callable(getattr(_dep.store, "usage_by_model", None)) else []) or []
    return {"available": True, "items": items, "total": int(total or 0), "days": days_i,
            "provider": kw["provider"], "model": kw["model"], "kind": kw["kind"], "ok": _dep._s(ok),
            "limit": limit, "offset": offset,
            "providers": (facets or {}).get("providers") or [],
            "models": (facets or {}).get("models") or [],
            "by_provider": by_prov, "by_model": by_model}
