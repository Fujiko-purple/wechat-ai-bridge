# -*- coding: utf-8 -*-
"""routers/messages.py —— messages 域（P4-A：模块级路由 + Depends 依赖包）

路由是**模块级函数**，依赖由 _dep=Depends(_shared.deps) 注入（**每个 app 一份**，见 routers/_shared.py）。
⚠️ deps() 的 request 参数必须有 : Request 注解，否则 FastAPI 当查询参数用（422）。
⚠️ 注入参数名用 _dep：正文里叫 d 的局部变量很常见，会撞名。
"""

import asyncio
import inspect
import json
import os
import re
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from admin import pool_data as _pool
from admin.routers import _shared

router = APIRouter()

#: 图片 md5 只从 <img ...> 标签里取（emoji/appmsg 里也可能有 md5，但 kind 不是 image）。
#: 两个正则都在**模块级**编译一次：列表一次 200 行 × 每次刷新，不能每行 re.compile。
_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_MD5_ATTR_RE = re.compile(r"\bmd5\s*=\s*[\"']([0-9a-fA-F]{32})[\"']", re.IGNORECASE)


def media_ref_of(kind: str, content: str):

    if str(kind or "").strip().lower() != "image":
        return None
    text = content if isinstance(content, str) else ""
    if not text:
        return None
    for tag in _IMG_TAG_RE.findall(text):
        hit = _MD5_ATTR_RE.search(tag)
        if hit:
            return hit.group(1).lower()
    return None


@router.get("/api/messages")
def api_messages(group_id: str = Query(""), limit: int = Query(_shared.MSG_DEFAULT_LIMIT),
                 offset: int = Query(0), _dep=Depends(_shared.deps)):
    """最近消息，新的在前。offset 用于"加载更早"。"""
    gid = (group_id or "").strip() or _dep._bot_group_id()
    if not gid:
        raise HTTPException(400, "没给 group_id，config.yaml 里也没有 bot.groups（或旧的 bot.group_id）")
    limit = _dep._as_int(limit, _shared.MSG_DEFAULT_LIMIT, 1, _dep.MSG_MAX_LIMIT)
    offset = _dep._as_int(offset, 0, 0)

    # ---- 数据源：公共池优先，旧 store 只读回退（degraded）----------------
    # 池里这个群有数据 -> 池是权威；有 group_memberships active 标签的账号

    # 池里没有这个群 -> 回退旧 bot.db（响应标 degraded=true）。
    keys = _pool.account_keys(_dep.cfg)
    rows = None
    total = None
    source = "pool"
    degraded = False
    reason = ""
    try:
        with _pool.pool_conn() as pconn:
            if gid in _pool.pool_group_ids(pconn, [gid]):
                rows = _pool.recent(pconn, gid, offset + limit, keys)
                total = _pool.count(pconn, gid, keys)
            else:
                reason = "pool_empty"
    except _pool.PoolUnavailable as exc:
        reason = "pool_missing" if not _pool.pool_exists() else "pool_error"
        try:
            _dep.log.info("读池失败（回退旧库 %s）：%s", reason, exc)
        except Exception:          # noqa: BLE001 - 日志失败不影响回退
            pass

    if rows is None:
        source = "legacy"
        degraded = True
        rows = _dep._call(_dep._fn("recent"), gid, offset + limit) or []

    window = rows[max(0, len(rows) - offset - limit): len(rows) - offset] if offset else rows
    # 展示层归一化（2026-10-18）：池里的 content 是微信原始 XML，直接给页面会满屏 <msg>。
    # 只加 kind/text/content_raw 三个展示字段；content 仍是原文（存储语义不动）。
    items = []
    for _r in reversed(window):
        _item = _dep._msg_row(_r)
        _item.update(_pool.display_fields(_r))
        # 图片行带 md5 引用（前端据此打 GET /api/media?ref=…；列表里绝不解密/读盘）。
        # ⚠️ **每一行都有** media_ref 键，取不到就是 None —— 前端按 null 判断，
        #    不许时有时无（老版本没有这个键，前端两种情况都要能活）。
        _item["media_ref"] = media_ref_of(_item.get("kind"),
                                          _item.get("content_raw") or _item.get("content"))
        items.append(_item)
    # 🔴 task-112：给机器人自己的回复带上 request_id —— 前端据此显示「看上下文」入口
    #    （老消息没有这个字段 -> 入口隐藏，不报错）。一次查询，代价可忽略。
    try:
        rid_map = _dep._call(_dep._fn("request_ids_for"), gid, [x["uid"] for x in items]) or {}
    except HTTPException:
        rid_map = {}
    for x in items:
        x["request_id"] = _dep._s(rid_map.get(x["uid"]))
    if source != "pool":
        total = None
        if _dep._has("count"):
            try:
                total = _dep._call(_dep._fn("count"), gid)
            except HTTPException:
                pass
    # 🔴 2026-12-06（前端审计 D-21）：has_more 原来是 `len(rows) >= offset + limit`，
    # 而 rows 最多就只有 offset+limit 条 —— 余量正好用尽时永远报「还能往前翻」，
    # 用户点一次「加载更多」白跑一趟（页面显示"到头了"却是下一拍才知道）。
    # ⭐ 有 total（池路径现算）就以 total 为准；只有旧库回退路径没有 total 时才退化用条数比较。
    if total is not None:
        has_more = (offset + len(items)) < total
    else:
        has_more = len(rows) > offset + limit
    return {"group_id": gid, "items": items, "count": len(items), "limit": limit,
            "offset": offset, "total": total, "has_more": has_more,
            # 数据源与降级（页面/排障用；旧前端忽略即可）
            "source": source, "degraded": degraded, "degraded_reason": reason,
            "account_id": keys[0] if keys else "", "account_keys": keys}
