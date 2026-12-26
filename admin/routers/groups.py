# -*- coding: utf-8 -*-
"""routers/groups.py —— groups 域（P4-A：模块级路由 + Depends 依赖包）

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

from admin import pool_data as _pool
from admin.routers import _shared
from app import group_names as _group_names

router = APIRouter()


# ============================================================
# 本地群信息（contact.db / session.db）—— 不依赖 Alpha
# ============================================================
def _local_group_info(_dep):
    """当前账号的本地群信息读取器（get_local_info 进程级缓存）。

    取不到（没有账号上下文 / 没有 accounts.json / 没有数据源）返回 None，
    调用方照旧走池/旧库 —— 页面绝不会因为本地库不可用而报错。
    """
    try:
        from access.local_reader import get_local_info, resolve_local_paths
        from accounts import group_authority as _ga
    except Exception:                        # noqa: BLE001 - 本地来源是可选的
        return None
    cfg = getattr(_dep, "cfg", None)
    keys = _pool.account_keys(cfg)
    if not keys:
        return None
    try:
        row = _ga.load_account(keys[0], registry_path=_ga.registry_path(cfg))
    except Exception:                        # noqa: BLE001
        row = None
    if not isinstance(row, dict):
        return None
    subject = str(row.get("subject_id") or keys[0] or "").strip()
    location = ""
    for source in row.get("sources") or []:
        if isinstance(source, dict) and str(source.get("role") or "session") == "session":
            location = str(source.get("location") or "")
            break
    if not location:
        return None
    data_dir, keys_json = resolve_local_paths(location, subject)
    if not data_dir or not os.path.isdir(data_dir):
        return None
    # 没有 key 缓存就别建实例（否则每次请求都要白读一遍库、还会留临时目录）
    if not (keys_json and os.path.isfile(keys_json)):
        return None
    try:
        return get_local_info(data_dir, keys_json or None)
    except Exception:                        # noqa: BLE001
        return None


def _name_source(gid, local_names, real_name, alias) -> str:
    """群名来自哪里（可观测字段，页面/排查用）。"""
    if gid in (local_names or {}):
        return "local"
    if real_name:
        return "reader"
    if alias:
        return "alias"
    return "id"


@router.get("/api/groups")
def api_groups(fresh: int = Query(0), _dep=Depends(_shared.deps)):
    """群列表：config 的主群 + 知识库里出现过的群（冻结接口没有"列出所有群"）。

    ?fresh=1 绕过缓存（点【刷新】/重试按钮时用）。
    """
    hit, cached = _dep._resp_cache_get("groups", _dep.GROUPS_TTL_SEC, force=bool(fresh))
    if hit:
        return cached
    gid = _dep._bot_group_id()
    conf = _dep._bot_groups(_dep.cfg)
    ids = _dep._known_groups(_dep.store, _dep.cfg)

    # ---- 数据源：公共池优先，旧 store 只读回退（degraded）----------------
    # 池里这个群有数据 -> 条数按**当前账号**过滤（可能 0 条，也不回退旧库，避免串号）；
    # 池里没有这个群 -> 回退旧 bot.db 的 count（标 degraded）。群成员数来自 v2 名册。
    keys = _pool.account_keys(_dep.cfg)
    pool_groups: set = set()
    pool_counts: dict = {}
    pool_members: dict = {}
    pool_reason = ""
    try:
        with _pool.pool_conn() as pconn:
            pool_groups = _pool.pool_group_ids(pconn, ids)
            pool_counts = _pool.group_counts(pconn, ids, keys)
            pool_members = _pool.member_counts(pconn, ids)
    except _pool.PoolUnavailable as exc:
        pool_reason = "pool_missing" if not _pool.pool_exists() else "pool_error"
        try:
            _dep.log.info("读池失败（群列表回退旧库 %s）：%s", pool_reason, exc)
        except Exception:                    # noqa: BLE001
            pass

    # ---- 群名/成员：本地 contact.db 优先（不依赖 Alpha），池/旧库兜底 ------
    local_names: dict = {}
    local_members: dict = {}
    local_error = ""
    info = _local_group_info(_dep)
    if info is not None:
        try:
            local_names = info.group_names() or {}
            local_members = info.member_counts() or {}
        except Exception as exc:             # noqa: BLE001 - 本地库坏了就退回池
            local_error = "%s: %s" % (type(exc).__name__, exc)
            _dep.log.debug("本地群信息读取失败（退回池/旧库）：%s", local_error)
    # 本地群名顺手写进 resolver（群改名后页面无需等下一次 300s 刷新；
    # note_name 只在真的变化时 bump 版本号，前端已有机制会重拉）
    resolver = _group_names.get_resolver()
    for gid_, name_ in local_names.items():
        try:
            resolver.note_name(gid_, name_)
        except Exception:                    # noqa: BLE001
            pass

    degraded_groups = []
    out = []
    for g in ids:
        meta = next((x for x in conf if x["id"] == g), None)

        alias = ((meta.get("alias") or meta.get("label")) if meta
                 else _dep._s(_dep._cfg_get(_dep.cfg, "web", "group_names", g, default="")))
        label = _dep._group_name(g, alias)
        if g in pool_groups:
            n = int(pool_counts.get(g, 0))
            src = "pool"
        else:
            n = None
            if _dep._has("count"):
                try:
                    n = _dep._call(_dep._fn("count"), g)
                except HTTPException:
                    pass
            src = "legacy"
            degraded_groups.append(g)
        # 成员数：本地 chatroom_member 优先（实时、不依赖同步），池名册兜底
        if g in local_members:
            members = int(local_members[g])
            members_source = "local"
        elif g in pool_members:
            members = int(pool_members[g])
            members_source = "pool"
        else:
            members = None
            members_source = ""
        out.append({
            "group_id": g,
            "label": label,
            "name": label,                      # 兼容旧字段名
            "sandbox": bool(meta["sandbox"]) if meta else False,
            "messages": n,

            "members": members,
            "members_source": members_source,
            # 群名来源（local=本地库 / reader=Alpha 或本地读通道 / alias=配置 / id=兜底）
            "name_source": _name_source(
                g, local_names, resolver.real_name(g), alias),
            "source": src,
            "is_main": g == _dep._main_gid(_dep.cfg, gid),
        })
    # 任务 C：带上群名版本号（与 /api/status 的 group_names_version 同源）。前端拿它判断
    # 「群名变过没有」；缓存命中的那份版本可能略旧，但前端比较的是 /api/status 的实时值。
    payload = {"items": out, "count": len(out),
               "group_names_version": _group_names.get_version(),
               # 数据源/降级（页面提示用；旧前端忽略即可）
               "source": ("legacy" if not pool_groups
                          else ("mixed" if degraded_groups else "pool")),
               "degraded": bool(degraded_groups),
               "degraded_reason": pool_reason if degraded_groups else "",
               "degraded_groups": degraded_groups,
               "account_id": keys[0] if keys else "",
               "account_keys": keys,
               # 群信息数据源（页面提示/排查用）：local=本地库，pool=名册
               "members_source": ("local" if local_members else
                                  ("pool" if pool_members else "")),
               "local_groups": len(local_names),
               "local_error": local_error}
    _dep._resp_cache_put("groups", payload)
    return payload


@router.get("/api/groups/members")
async def api_group_members(group_id: str = Query(""), _dep=Depends(_shared.deps)):

    gid = str(group_id or "").strip()
    if not gid:
        raise HTTPException(400, "group_id 必填")
    label = _dep._group_name(gid)
    info = _local_group_info(_dep)
    local_members: list = []
    local_error = ""
    if info is not None:
        try:
            local_members = info.group_members(gid) or []
        except Exception as exc:             # noqa: BLE001
            local_error = "%s: %s" % (type(exc).__name__, exc)
    if local_members:
        return {"group_id": gid, "group_name": label,
                "count": len(local_members), "source": "local",
                "members": local_members, "error": ""}

    # ---- Alpha 兜底（reader.group_members 是 async；5 秒拿不到就如实报错）----
    reader = getattr(getattr(_dep, "app", None), "state", None)
    reader = getattr(reader, "reader", None)
    fn = getattr(reader, "group_members", None)
    error = local_error
    if callable(fn):
        try:
            members = await asyncio.wait_for(fn(gid), timeout=5.0)
            cleaned = []
            for member in members or []:
                if not isinstance(member, dict):
                    continue
                wxid = str(member.get("wxid") or member.get("username") or "").strip()
                if not wxid:
                    continue
                display = str(member.get("displayName") or member.get("nickname")
                              or member.get("remark") or wxid).strip() or wxid
                cleaned.append({**member, "wxid": wxid, "displayName": display,
                                "groupNickname": member.get("groupNickname") or display})
            if cleaned:
                return {"group_id": gid, "group_name": label,
                        "count": len(cleaned), "source": "alpha",
                        "members": cleaned, "error": ""}
            error = error or "Alpha 返回空成员"
        except Exception as exc:             # noqa: BLE001 - 兜底失败如实返回
            error = "%s: %s" % (type(exc).__name__, exc)
    else:
        error = error or "没有可用的群成员来源（本地库无 key / 读通道不可用）"
    return {"group_id": gid, "group_name": label, "count": 0,
            "source": "unavailable", "members": [], "error": error}
