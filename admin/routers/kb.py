# -*- coding: utf-8 -*-
"""routers/kb.py —— kb 域（P4-A：模块级路由 + Depends 依赖包）

路由是**模块级函数**，依赖由 _dep=Depends(_shared.deps) 注入（**每个 app 一份**，见 routers/_shared.py）。
⚠️ deps() 的 request 参数必须有 : Request 注解，否则 FastAPI 当查询参数用（422）。
⚠️ 注入参数名用 _dep：正文里叫 d 的局部变量很常见，会撞名。
"""

import inspect
import json
import os
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from admin.routers import _shared

router = APIRouter()


@router.get("/api/kb")
def api_kb_list(category: str = Query(""), q: str = Query(""),
                group_id: str | None = Query(None), source: str = Query(""),
                enabled: str = Query(""), sort: str = Query(""), tag: str = Query(""),
                fields: str = Query("full"), _dep=Depends(_shared.deps)):
    """列表 / 搜索 / 筛选。管理页要能看到被禁用的条目，所以 enabled_only=False。

    范围语义（**不传 group_id 和传空串是不一样的**）：
      * 不传 group_id            -> 全局 + config 里所有群的并集（页面首次打开不该空白）
      * group_id=""              -> 只看全局条目
      * group_id="xxx@chatroom"  -> 该群 + 全局（_dep.store 的 kb_list 语义）

    审核用筛选（task-25）：source=extracted 只看 AI 挖的、enabled=false 只看停用的、
    sort=updated|created|title|category 排序（默认不排 = _dep.store 的顺序）。
    """
    q = (q or "").strip()
    category = (category or "").strip()
    explicit = group_id is not None
    gid = (group_id or "").strip() if explicit else ""
    account_scope = _dep._kb_scope(_dep.cfg)
    allowed = set(account_scope.get("ids") or ())
    scoped = bool(account_scope.get("scoped"))
    # 2026-10-17（Bug B）：显式指定了「当前账号没加入的群」-> 不查、不显示（也不假装空库）。
    outside = bool(scoped and explicit and gid and gid not in allowed)

    if outside:
        scope, scopes = "group", []
    elif explicit and gid:
        scope, scopes = "group", [gid, ""]
    elif explicit:
        scope, scopes = "global", [""]
    else:
        scope, scopes = "all", [""] + _dep._known_groups(_dep.store, _dep.cfg)

    rows: list[dict] = []
    seen: set = set()
    for g in scopes:
        if q:
            part = _dep._call(_dep._fn("kb_search"), q, _dep.KB_LIMIT, g, False) or []
        else:
            part = _dep._call(_dep._fn("kb_list"), g, category or None, False) or []
        for r in part:
            key = r.get("id")
            if key is None:
                key = (r.get("group_id"), r.get("category"), r.get("title"))
            if key in seen:
                continue
            seen.add(key)
            if category and _dep._s(r.get("category")) != category:
                continue
            if not _dep._kb_row_allowed(r, account_scope):
                continue
            rows.append(r)


    # 正文只在点开详情/编辑时用 GET /api/kb/{id} 单独拉。
    _full = _dep._s(fields).lower() != "summary"
    items = [_dep._kb_row(r, full=_full, query=q) for r in rows]

    # ---- 审核用筛选（task-25）：先聚合 source 供下拉用，再过滤 ----
    src_agg: dict = {}
    for r in items:
        s = r.get("source") or "unknown"
        src_agg[s] = src_agg.get(s, 0) + 1
    sources = [{"source": k, "count": v}
               for k, v in sorted(src_agg.items(), key=lambda kv: (-kv[1], kv[0]))]

    src_filter = [x.strip() for x in (source or "").split(",") if x.strip()]
    if src_filter:
        items = [r for r in items if (r.get("source") or "unknown") in src_filter]
    en = (enabled or "").strip().lower()
    if en in ("true", "1", "yes"):
        items = [r for r in items if r.get("enabled")]
    elif en in ("false", "0", "no"):
        items = [r for r in items if not r.get("enabled")]

    # ---- 「大块」子筛选（task-45）----
    # 先把当前分类下的 tag 聚合出来给前端渲染按钮，再按 tag 过滤。
    # 聚合放在 source/状态 过滤**之后**、tag 过滤**之前** ——
    # 这样「全部 N」和各块条数跟用户当前看到的集合一致（没加别的筛选时就等于分类总数）。
    tag_agg: dict = {}
    for r in items:
        for t in _dep._kb_tags(r):
            tag_agg[t] = tag_agg.get(t, 0) + 1
    tags = [{"tag": k, "count": v}
            for k, v in sorted(tag_agg.items(), key=lambda kv: (-kv[1], kv[0]))]
    tag_total = len(items)
    want_tag = (tag or "").strip()
    if want_tag:
        items = [r for r in items if want_tag in _dep._kb_tags(r)]

    if sort == "title":
        items.sort(key=lambda r: (r.get("title") or ""))
    elif sort == "category":
        items.sort(key=lambda r: ((r.get("category") or ""), -(r.get("updated_at") or 0)))
    elif sort == "created":
        items.sort(key=lambda r: -(r.get("created_at") or 0))
    elif sort == "updated":
        items.sort(key=lambda r: -(r.get("updated_at") or 0))

    cats = _dep._kb_categories(_dep.store, _dep.cfg)     # 只查分类名，不再为它拉一遍全表（见函数注释）
    return {"items": items, "count": len(items), "query": q, "category": category,
            "sources": sources, "source": _dep._s(source), "enabled_filter": en, "sort": _dep._s(sort),
            "tags": tags, "tag": want_tag, "tag_total": tag_total,
            "bulk_notes": _dep._kb_bulk_notes(),      # 确认框直接显示这段文案（单一来源）
            "group_id": gid, "scope": scope, "categories": cats,
            "account_scope": account_scope,
            "outside_account": outside,
            "outside_note": ("这个群不在当前账号的群列表里；它的专属条目不会显示、也不会计数。"
                             if outside else ""),
            "members": items if category == _dep.MEMBER_CATEGORY else []}

@router.get("/api/kb/log/{log_id}")
def api_kb_log_detail(log_id: int, _dep=Depends(_shared.deps)):
    """单条日志的详情：动作/时间/操作者/标题/分类/范围/来源 + **完整正文**。

    正文来源优先级（**不假装有、也不留空**）：
      1. 条目还在 knowledge 表 -> 当前正文（并说明"下面是当前正文"）
      2. 有 before/after 快照 -> 用它（删除看删除前、修改看改前/改后）
      3. 都没有（快照功能之前的老记录）-> 如实写"历史记录没有留档正文"
    """
    get = getattr(_dep.store, "kb_log_get", None)
    if not callable(get):
        raise HTTPException(503, "store 还没有 kb_log_get（重启机器人后生效）")
    row = _dep._call(get, log_id)
    if not row:
        raise HTTPException(404, "没有这条日志：#%d" % log_id)
    # 2026-10-17（Bug B）：范围外群的历史日志也不给看（日志里有正文快照）。
    _scope = _dep._kb_scope(_dep.cfg)
    _gid = _dep._s(row.get("group_id"))
    if _scope.get("scoped") and _gid and _gid not in set(_scope.get("ids") or ()):
        raise HTTPException(404, "这条日志属于当前账号未加入的群")
    entry = None
    if row.get("entry_id"):
        for r in _dep._kb_all(_dep.store, _dep.cfg):
            if r.get("id") == row["entry_id"]:
                entry = _dep._kb_row(r)
                break
    before, after = row.get("before"), row.get("after")
    if entry is not None:
        state, content = "current", (entry.get("content") or "")
        note = "这条现在还在知识库里，下面是它当前的正文。"
    elif before:
        state, content = "snapshot", before
        note = ("这条已经从知识库删掉了。下面是删除前的正文快照"
                + ("（超长已截断）" if "已截断" in before else "") + "。")
    else:
        state, content = "missing", ""
        note = ("这条的历史记录没有留档正文 —— 快照功能是后来才加的，"
                "当时只记了标题/分类/来源。")
    # 2026-10-31（性能）：详情页不再同步扫 prompt JSONL 补来源/主回复 ——
    # 用户看的是基本元数据 + 正文；要看完整上下文点按钮走 /api/prompts/request（有缓存）。
    # 新记录写入时已带 source_text；旧记录没有就显示为空，不在这里做重扫描。
    return {"log": row, "entry": entry, "content": content, "content_state": state,
            "note": note, "before": before, "after": after,
            "reply_text": "",
            "still_exists": entry is not None,
            "group_id": row.get("group_id") or ""}


def _plog_reply(records: list[dict]) -> str:
    """从 prompt 记录里取本轮主回复（上下文卡片里那块「主回复」正文）。"""
    _order = {"reply": 0, "memory_judge": 1}
    for rec in sorted(records or [], key=lambda r: _order.get(str(r.get("kind") or ""), 9)):
        if str(rec.get("kind") or "") not in ("reply", "memory_judge"):
            continue
        text = str(rec.get("reply") or "").strip()
        if text:
            return text[:8000]
    return ""


def _plog_source(records: list[dict]) -> str:
    """从 prompt 记录里取【当前用户问题】；取不到就返回空，不猜。"""
    # R4 的【当前用户问题】后面紧跟【我的最终回复】，最容易切干净；
    # toolplan 那条后面还会追加工具目录/任务，放最后兜底。
    _order = {"memory_judge": 0, "reply": 1, "toolplan": 2, "kbplan": 3}
    for rec in sorted(records or [], key=lambda r: _order.get(str(r.get("kind") or ""), 9)):
        for msg in (rec.get("msgs") or []):
            if not isinstance(msg, dict):
                continue
            text = str(msg.get("content") or "")
            if "【当前用户问题】" not in text:
                continue
            body = text.split("【当前用户问题】", 1)[1]
            for end in ("【我的最终回复】", "【任务】", "\n\n工具目录：",
                        "\n\n工具规划任务：", "\n\n当前任务："):
                idx = body.find(end)
                if idx >= 0:
                    body = body[:idx]
            body = body.strip()
            if body and not body.startswith("（对方 @ 了你但没打字"):
                return body[:4000]
    return ""

@router.get("/api/kb/log")
def api_kb_log(days: int = Query(0), action: str = Query(""), actor: str = Query(""),
               source: str = Query(""), request_id: str = Query(""),
               limit: int = Query(200), offset: int = Query(0), _dep=Depends(_shared.deps)):
    """知识库「收录日志」：谁、什么时候、把什么写进/改出/删出了知识库（task-26）。

    days=0 不限时间；action 支持逗号分隔（add,update,delete,enable,disable）；
    actor: web / bot / build_kb / digest / unknown —— **actor='bot' 就是机器人自己学的**。
    """

    #    -> **500 且把异常文本原样回给前端**。这里先夹到合理范围（0 = 不限时间）。
    try:
        days = int(days or 0)
    except (TypeError, ValueError):
        days = 0
    if days < 0:
        days = 0
    elif days > 36500:                  # 100 年：够用且远离 int64 溢出
        days = 36500
    if not callable(getattr(_dep.store, "kb_log", None)):
        return {"items": [], "count": 0, "total": 0, "available": False,
                "stats": {}, "actors": [], "note": "store 还没有 kb_log（重启机器人后生效）"}
    rows = _dep._call(getattr(_dep.store, "kb_log"), days=days, action=action, actor=actor,
                 source=source, request_id=request_id, limit=limit, offset=offset) or []
    cnt_fn = getattr(_dep.store, "kb_log_count", None)
    total = (_dep._call(cnt_fn, days=days, action=action, actor=actor, source=source)
             if callable(cnt_fn) else len(rows))
    st_fn = getattr(_dep.store, "kb_log_stats", None)
    stats = _dep._call(st_fn) if callable(st_fn) else {}
    actors = sorted({_dep._s(r.get("actor")) for r in rows})
    return {"items": rows, "count": len(rows), "total": int(total or 0),
            "available": True, "stats": stats, "actors": actors,
            "days": days, "action": _dep._s(action), "actor_filter": _dep._s(actor), "source": _dep._s(source),
            "limit": limit, "offset": offset}

@router.get("/api/kb/blocks")
def api_kb_blocks(preview: int = Query(3), _dep=Depends(_shared.deps)):
    """知识库「一块一块」的一级页：按分类汇总（用户要"一屏看完全貌"）。

    每块给：分类名、条目数、启用数、范围分布（全局 N / 各群 N）、前几条预览；按条目数降序。
    """
    # 2026-10-17（Bug B）：分层/计数只算**当前账号的群 + 全局**（_kb_all 已按范围查，
    # 这里再断言一次 —— 防止以后有人换 store 实现时把范围外的群漏回来）。
    account_scope = _dep._kb_scope(_dep.cfg)
    rows = [r for r in _dep._kb_all(_dep.store, _dep.cfg)
            if _dep._kb_row_allowed(r, account_scope)]
    preview = _dep._as_int(preview, 3, 0, 10)
    gmeta = {g["id"]: g for g in _dep._bot_groups(_dep.cfg)}
    cats: dict = {}
    scope_total: dict = {}

    for r in rows:
        cat = _dep._s(r.get("category")) or "未分类"
        gid = _dep._s(r.get("group_id"))
        blk = cats.get(cat)
        if blk is None:
            blk = cats[cat] = {"category": cat, "count": 0, "enabled": 0,
                               "scopes": {}, "srcs": {}, "preview": [], "updated_at": 0}
        blk["count"] += 1
        src = _dep._s(r.get("source")) or "unknown"
        blk["srcs"][src] = blk["srcs"].get(src, 0) + 1
        if r.get("enabled", 1):
            blk["enabled"] += 1
        blk["scopes"][gid] = blk["scopes"].get(gid, 0) + 1
        scope_total[gid] = scope_total.get(gid, 0) + 1
        blk["updated_at"] = max(blk["updated_at"], _dep._as_int(r.get("updated_at"), 0))
        if len(blk["preview"]) < preview:
            blk["preview"].append({
                "id": r.get("id"),
                "title": _dep._s(r.get("title")),
                "group_id": gid,
                "content_head": _dep._s(r.get("content")).replace(chr(10), " ")[:70],
            })

    def _scope(gid, n):
        m = gmeta.get(gid)
        if not gid:
            return {"group_id": "", "label": "全局", "sandbox": False, "count": n}
        alias = (m.get("alias") or m.get("label")) if m else ""
        return {"group_id": gid, "label": _dep._group_name(gid, alias),
                "sandbox": bool(m["sandbox"]) if m else False, "count": n}

    blocks = []
    for cat, b in cats.items():
        blocks.append({
            "category": cat, "count": b["count"], "enabled": b["enabled"],
            "updated_at": b["updated_at"], "preview": b["preview"],
            "scopes": [_scope(g, n) for g, n in
                       sorted(b["scopes"].items(), key=lambda kv: -kv[1])],
            # 来源分布：一级页就能看出"这一类里有多少是 AI 挖的（需要审）"
            "sources": [{"source": k, "count": v} for k, v in
                        sorted(b["srcs"].items(), key=lambda kv: (-kv[1], kv[0]))],
        })
    blocks.sort(key=lambda b: (-b["count"], b["category"]))
    return {
        "blocks": blocks,
        "total": len(rows),
        "category_count": len(blocks),
        "scopes": [_scope(g, n) for g, n in sorted(scope_total.items(), key=lambda kv: -kv[1])],
        "account_scope": account_scope,
        "note": ("只统计当前账号的群 + 全局；账号没加入的群（如实验群）整层隐藏。"
                 if account_scope.get("scoped") else ""),
    }

@router.get("/api/kb/{kb_id}")
def api_kb_one(kb_id: int, _dep=Depends(_shared.deps)):
    """单条完整内容（含正文）—— 列表走摘要模式后，点开详情/编辑时用这个拉正文。"""
    for r in _dep._kb_all(_dep.store, _dep.cfg):
        if r.get("id") == kb_id:
            return {"ok": True, "item": _dep._kb_row(r, full=True)}
    raise HTTPException(404, "没有这条知识：#%d" % kb_id)

@router.post("/api/kb/bulk")
def api_kb_bulk(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    """知识库批量删除 / 启用 / 停用（task-25）。

    ⚠️ **删除是不可逆的**，而且 build_kb.py 是"从聊天记录重建知识库"的 ——
       下次重跑会把 extracted 的条目**重新挖出来**。所以文案里必须提醒"拿不准就用停用"。
    """
    action = _dep._s(payload.get("action")).strip()
    raw_ids = payload.get("ids")
    if action not in ("delete", "enable", "disable"):
        raise HTTPException(400, "action 只能是 delete / enable / disable")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(400, "ids 不能为空")
    ids = [_dep._as_int(i, -1) for i in raw_ids]
    ids = [i for i in ids if i >= 0]
    if not ids:
        raise HTTPException(400, "ids 里没有合法的知识 id")

    # 2026-10-17（Bug B）：批量操作也只能碰**当前账号范围内的条目** ——
    # 范围外的 id 不静默跳过，而是进 failed 说明原因（页面能看见，不假装成功）。
    scope = _dep._kb_scope(_dep.cfg)
    visible = {r.get("id") for r in _dep._kb_all(_dep.store, _dep.cfg)}
    changed, failed = 0, []
    for kb_id in ids:
        if scope.get("scoped") and kb_id not in visible:
            failed.append({"id": kb_id, "why": "不属于当前账号的群"})
            continue
        try:
            if action == "delete":
                ok = _dep._call(_dep._fn("kb_delete"), kb_id, actor="web")
            else:
                ok = _dep._call(_dep._fn("kb_update"), kb_id, actor="web", enabled=(action == "enable"))
        except HTTPException as e:
            failed.append({"id": kb_id, "why": _dep._s(e.detail)})
            continue
        if ok:
            changed += 1
        else:
            failed.append({"id": kb_id, "why": "没有这条"})
    note = _dep._kb_bulk_note(action)
    _dep.log.warning("知识库批量%s：请求 %d 条，成功 %d 条", action, len(ids), changed)
    return {"ok": True, "action": action, "requested": len(ids), "changed": changed,
            "failed": failed, "note": note}

@router.post("/api/kb")
def api_kb_add(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    category = _dep._s(payload.get("category")).strip() or "未分类"
    title = _dep._s(payload.get("title")).strip()
    content = _dep._s(payload.get("content")).strip()
    tags = _dep._s(payload.get("tags")).strip()
    group_id = _dep._s(payload.get("group_id")).strip()
    scope = _dep._kb_scope(_dep.cfg)
    if group_id and scope.get("scoped") and group_id not in set(scope.get("ids") or ()):
        raise HTTPException(400, "不能把知识写到当前账号未加入的群：" + group_id)
    if not title:
        raise HTTPException(400, "标题不能为空")
    if not content:
        raise HTTPException(400, "内容不能为空")
    kb_id = _dep._call(_dep._fn("kb_add"), category, title, content,
                  group_id=group_id, tags=tags, source="manual", actor="web")
    return {"ok": True, "id": kb_id}

@router.put("/api/kb/{kb_id}")
def api_kb_update(kb_id: int, payload: dict = Body(...), _dep=Depends(_shared.deps)):
    # 范围外的条目 = 对当前账号不存在（不暴露它的存在/内容）
    if not any(r.get("id") == kb_id for r in _dep._kb_all(_dep.store, _dep.cfg)):
        raise HTTPException(404, "没有这条知识（id=" + str(kb_id) + "）")
    fields = {}
    for k in ("title", "content", "tags", "category", "enabled"):
        if k in payload:
            fields[k] = bool(payload[k]) if k == "enabled" else _dep._s(payload[k])
    if not fields:
        raise HTTPException(400, "没有要修改的字段")
    if not _dep._call(_dep._fn("kb_update"), kb_id, actor="web", **fields):
        raise HTTPException(404, "没有这条知识（id=" + str(kb_id) + "）")
    return {"ok": True, "id": kb_id, "fields": sorted(fields)}

@router.delete("/api/kb/{kb_id}")
def api_kb_delete(kb_id: int, _dep=Depends(_shared.deps)):
    if not any(r.get("id") == kb_id for r in _dep._kb_all(_dep.store, _dep.cfg)):
        raise HTTPException(404, "没有这条知识（id=" + str(kb_id) + "）")
    if not _dep._call(_dep._fn("kb_delete"), kb_id, actor="web"):
        raise HTTPException(404, "没有这条知识（id=" + str(kb_id) + "）")
    return {"ok": True, "id": kb_id}
