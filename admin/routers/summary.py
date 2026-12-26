# -*- coding: utf-8 -*-
"""routers/summary.py —— summary 域（P4-A：模块级路由 + Depends 依赖包）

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


@router.get("/api/summary")
def api_summary_get(_dep=Depends(_shared.deps)):
    rows = _dep._call(_dep._fn("kv_list"), "conv_summary:") or []
    conf = _dep._bot_groups(_dep.cfg)
    ids = _dep._known_groups(_dep.store, _dep.cfg)
    # 2026-10-17：当前账号不在的群，摘要一律不返回（切号后别把别的号的群摘要画出来）
    _scope = _dep._group_scope(_dep.cfg)
    _allowed = set(_scope.get("ids") or []) if _scope.get("scoped") else None

    def _name(gid):
        meta = next((x for x in conf if x["id"] == gid), None)
        alias = ((meta.get("alias") or meta.get("label")) if meta
                 else _dep._s(_dep._cfg_get(_dep.cfg, "web", "group_names", gid, default="")))
        return _dep._group_name(gid, alias)

    out = []
    for r in rows:
        gid = _dep._s(r.get("key"))[len("conv_summary:"):]
        if not gid or gid.startswith("segs:"):
            continue                      # 那个键是 conv_summary_segs:<gid>
        if _allowed is not None and gid not in _allowed:
            continue                      # 当前账号不在这个群 -> 隐藏（不报错）
        text = _dep._s(r.get("value"))
        try:
            segs = json.loads(_dep._s(_dep._call(_dep._fn("kv_get"), "conv_summary_segs:" + gid, "")) or "[]")
            nsegs = len(segs) if isinstance(segs, list) else 0
        except Exception:                                 # noqa: BLE001
            nsegs = 0
        # ⚠️ 字段名按 Lead 定的契约（d-web 照这个做前端，别自己改）:
        #    group / group_name / chars / updated_at / **has_summary** / text
        out.append({"group": gid, "group_name": _name(gid), "text": text,
                    "chars": len(text), "has_summary": bool(text.strip()),
                    "segs_count": nsegs,
                    "updated_at": int(r.get("updated_at") or 0)})
    _all_groups = [{"id": g, "name": _name(g)} for g in ids]
    for gid in ids:                       # 还没有摘要的群也列出来（前端好显示「还没压过」）
        if not any(x["group"] == gid for x in out):
            out.append({"group": gid, "group_name": _name(gid), "text": "", "chars": 0,
                        "has_summary": False, "segs_count": 0, "updated_at": 0})
    # groups = 所有已知群（含没摘要的），前端可用它铺「空卡」
    return {"items": out, "groups": _all_groups, "count": len(out), "available": True}

@router.put("/api/summary")
def api_summary_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    gid = _dep._s(payload.get("group")) or _dep._bot_group_id()
    if not gid:
        raise HTTPException(400, "没有群 id（group 也没给）")
    _scope = _dep._group_scope(_dep.cfg)
    if _scope.get("scoped") and gid not in set(_scope.get("ids") or []):
        raise HTTPException(400, "当前账号不在群 %s，不能改它的摘要" % gid)
    text = payload.get("text")
    if not isinstance(text, str):
        raise HTTPException(400, "text 必须是字符串")
    text = text.strip()
    if len(text) > _dep._SUMMARY_MAX:
        raise HTTPException(400, "摘要太长（%d > %d）" % (len(text), _dep._SUMMARY_MAX))
    segs = [text] if text else []
    _dep._call(_dep._fn("kv_set"), "conv_summary:" + gid, text)
    _dep._call(_dep._fn("kv_set"), "conv_summary_segs:" + gid,
          json.dumps(segs, ensure_ascii=False))
    _dep.log.info("📝 群聊摘要被手改：%s -> %d 字（segs=%d）", gid, len(text), len(segs))
    return {"ok": True, "group": gid, "chars": len(text), "segs": len(segs)}
