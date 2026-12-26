# -*- coding: utf-8 -*-
"""routers/ai.py —— ai 域（P4-A：模块级路由 + Depends 依赖包）

路由是**模块级函数**，依赖由 _dep=Depends(_shared.deps) 注入（**每个 app 一份**，见 routers/_shared.py）。
⚠️ deps() 的 request 参数必须有 : Request 注解，否则 FastAPI 当查询参数用（422）。
⚠️ 注入参数名用 _dep：正文里叫 d 的局部变量很常见，会撞名。
"""

import inspect
import json
import os
import re
import tempfile
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from datetime import datetime
import httpx
from admin.routers import _shared
from net import egress as _egress

router = APIRouter()

# ==========================================================================================
# 🔴 2026-10-18（Tavily 接入）：search 段的「扩展子键」保活层
# ------------------------------------------------------------------------------------------
# webapp._norm_search 是**白名单**（enabled/provider/model/base_url/timeout/chain）：
#   · _load_ai_settings 读的时候丢未知子键；
#   · _save_ai_settings 写的时候又用 _norm_search(…, {}) 重建 search —— 再丢一次。
# 所以只在 search 段里加 provider_mode / tavily_api_key 不够：用户改一次模型，Key 就会被静默清掉。
# 本文件自己的 /api/search/settings 是**直读直写**（不经过 _norm_search），但其它 AI 设置保存
# （改服务商/模型/故障转移）会经过。为了**不改 webapp.py 的其它逻辑**，这里做两件事：
#   1. 读：_load_ai_settings 之后把磁盘上被丢掉的扩展子键补回来；
#   2. 写：保存后如果落盘文件里扩展子键没了，就补回去（只在真有 Tavily 字段时多写一次）。
# ⚠️ 新增 search 子键时记得同步 _SEARCH_EXTRA_KEYS（本文件唯一维护点）。
# ==========================================================================================
# 2026-10-18（搜索供应商链）：search_chain + 三家 Key 也是「扩展子键」，同样要保活。
_SEARCH_EXTRA_KEYS = ("provider_mode", "tavily_api_key",
                      "search_chain", "exa_api_key", "parallel_api_key")

#: 搜索供应商链的类型白名单 / 上限（与 llm/web_tools.py 同一套口径）
_SEARCH_CHAIN_TYPES = ("tavily", "exa", "parallel", "model")
_SEARCH_CHAIN_MAX = 4
_SEARCH_CHAIN_LABELS = {"tavily": "Tavily", "exa": "Exa",
                        "parallel": "Parallel", "model": "模型链"}


def _ai_settings_file_dict(cfg) -> dict:
    """直接读 ai_settings.json 顶层对象（坏文件/不存在 -> 空字典，绝不抛）。"""
    try:
        p = _shared.ai_settings_path(cfg)
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:                                        # noqa: BLE001 - 读不到就走默认
        return {}


def _raw_search_section(cfg) -> dict:
    """磁盘上的 search 段原文（绕过 _norm_search 白名单）。"""
    sec = _ai_settings_file_dict(cfg).get("search")
    return sec if isinstance(sec, dict) else {}


def _load_settings_keep_search(_dep) -> dict:
    """_load_ai_settings + 把 search 段被白名单丢掉的扩展子键补回来。"""
    cur = _dep._load_ai_settings(_dep.cfg)
    raw = _raw_search_section(_dep.cfg)
    sec = dict(cur.get("search") or {})
    for k, v in raw.items():
        if k not in sec:                 # 已知键仍以 _norm_search 的结果为准
            sec[k] = v
    cur["search"] = sec
    return cur


def _write_ai_settings_file(cfg, data: dict) -> None:
    """原子写 ai_settings.json（与 webapp._save_ai_settings 同规矩：先 tmp 再 replace）。"""
    path = _shared.ai_settings_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".ai-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, ensure_ascii=False, indent=2))
    os.replace(tmp, path)


def _save_settings_keep_search(_dep, cur, changed_aux=None, only_ttfb=False):
    """保存 AI 设置，并保住 search 段的扩展子键（没有扩展子键时**完全走原路径**）。"""
    sec = cur.get("search") if isinstance(cur.get("search"), dict) else {}
    extras = {k: sec[k] for k in _SEARCH_EXTRA_KEYS if k in sec}
    _dep._save_ai_settings(_dep.cfg, cur, changed_aux, only_ttfb=only_ttfb)
    if not extras:
        return
    data = _ai_settings_file_dict(_dep.cfg)
    if not data:
        # 读不到刚落盘的文件：**绝不能**拿一个空对象重建（会把整份设置冲掉）；只警告。
        _dep.log.warning("补写 search 扩展字段跳过：读不到 ai_settings.json（Tavily 配置可能丢失）")
        return
    saved = data.get("search") if isinstance(data.get("search"), dict) else {}
    if all(saved.get(k) == v for k, v in extras.items()):
        return
    keep = dict(saved)
    keep.update(extras)
    data["search"] = keep
    try:
        _write_ai_settings_file(_dep.cfg, data)
    except Exception as e:                                   # noqa: BLE001 - 已经保存成功，补写失败只警告
        _dep.log.warning("补写 search 扩展字段失败（Tavily 配置可能丢失）：%s: %s",
                         type(e).__name__, e)


def _model_entry(m: dict) -> dict:
    """下拉/标红用的最小模型形状（不把能力/时长等内部字段带到链视图里）。"""
    return {"id": m.get("id") or "", "name": m.get("name") or m.get("id") or "",
            "enabled": bool(m.get("enabled", True)),
            "available": bool(m.get("available", True))}


def _model_state(_dep, provider: dict, split: dict, mid) -> tuple:
    """(是否失效, 人话原因)。**只有远端目录已知时才判「下架」** —— 没拉过不乱删。"""
    mid = _dep._s(mid)
    if not mid:
        return False, ""
    raw_ids = {_dep._s(m.get("id")) for m in (provider.get("models") or [])
               if isinstance(m, dict)}
    if mid not in raw_ids:
        return True, "不在该服务商的已启用列表里"
    if split.get("catalog_known"):
        valid_ids = {_dep._s(m.get("id")) for m in (split.get("models") or [])}
        if mid not in valid_ids:
            return True, "已从厂商模型列表消失"
    return False, ""


def _first_model_for(_dep, provider: dict, split: dict) -> str:
    """这家第一个**可显示**模型；一个都没有时才回落到原始列表（会同时被判失效）。"""
    ms = split.get("models") or []
    if not ms:
        ms = [m for m in (provider.get("models") or []) if isinstance(m, dict)]
    return _dep._s(ms[0].get("id")) if ms else ""


def _tool_mode_of(base_url: str, mid: str, manual, sig_path: str = "", sig=None) -> dict:

    try:
        import llm.brain as _b
        return _b.tool_mode_for(base_url, mid, manual=manual,
                                sig_path=sig_path, sig=sig)
    except Exception:  # noqa: BLE001
        return {"tool_mode": "unknown", "tool_mode_src": "unknown"}


def _model_entry_tools(_dep, provider: dict, m: dict, sig_path: str, sig) -> dict:
    """下拉用的模型形状 + tool_mode 两字段（其余字段保持 _model_entry 原样）。"""
    e = _model_entry(m)
    e.update(_tool_mode_of(_dep._s(provider.get("base_url")), e["id"],
                           m.get("tool_calls"), sig_path, sig))
    return e


def _manual_tool_flag(_dep, provider: dict, mid: str):
    """这家服务商里该模型的手动 tool_calls 标记（没有就 None = 未声明）。"""
    for m in ((provider or {}).get("models") or []):
        if isinstance(m, dict) and _dep._s(m.get("id")) == mid:
            return m.get("tool_calls")
    return None

def _models_payload(_dep) -> dict:
    """「可用/启用模型」的唯一后端视图 —— 所有模型下拉都从这里取数。

    providers[].models        = 已启用 **且** 厂商仍返回的模型（下拉只认它）
    providers[].missing_models = 已启用但厂商列表里已消失（前端标红提示）
    """
    d = _load_settings_keep_search(_dep)
    provs = [p for p in (d.get("providers") or []) if p.get("enabled", True)]
    act = _dep._active_provider(_dep.cfg, d)
    act_id = _dep._s((act or {}).get("id"))
    act_model = _dep._s(d.get("active_model"))
    splits = {_dep._s(p.get("id")): _dep._split_provider_models(_dep.cfg, p) for p in provs}
    # 2026-10-18：模型能力状态要能看出「native tools / 文本协议 / 未知」。
    #   签名 = 设置文件 mtime：内存里的自动判定会随用户手动保存立即作废（手动 > 自动）。
    _sig_path = str(_shared.ai_settings_path(_dep.cfg))
    try:
        _sig = _shared.ai_settings_path(_dep.cfg).stat().st_mtime
    except OSError:
        _sig = None
    providers = []
    for p in provs:
        pid = _dep._s(p.get("id"))
        sp = splits.get(pid) or {}
        providers.append({
            "id": pid, "name": p.get("name") or pid,
            "catalog_known": bool(sp.get("catalog_known")),
            "catalog_count": int(sp.get("catalog_count") or 0),
            "catalog_fetched_at": int(sp.get("catalog_fetched_at") or 0),
            "catalog_age_sec": sp.get("catalog_age_sec"),
            "model_count": len(sp.get("models") or []),
            "missing_count": len(sp.get("missing_models") or []),
            "models": [_model_entry_tools(_dep, p, m, _sig_path, _sig)
                        for m in (sp.get("models") or [])],
            "missing_models": [_model_entry_tools(_dep, p, m, _sig_path, _sig)
                                for m in (sp.get("missing_models") or [])],
        })
    active_bad, active_reason = _model_state(
        _dep, act or {}, splits.get(act_id) or {"catalog_known": False}, act_model)
    # 2026-10-18：当前模型实际走哪条工具路径（native / text / unknown）。
    _active_tool = _tool_mode_of(
        _dep._s((act or {}).get("base_url")), act_model,
        _manual_tool_flag(_dep, act or {}, act_model), _sig_path, _sig) if act_model else {}
    return {"ok": True, "providers": providers, "active_provider": act_id,
            "active_model": act_model, "active_model_missing": active_bad,
            "active_model_missing_reason": active_reason,
            "active_tool_mode": _active_tool.get("tool_mode", ""),
            "active_tool_mode_src": _active_tool.get("tool_mode_src", ""),
            "catalog_known": any(x["catalog_known"] for x in providers)}


def _failover_view(_dep):
    """当前链：显式的 failover.chain 优先；没有就按老规则算出来给用户看（**但不写盘**）。

    ⚠️ 失效模型**不静默回落**：原来 mid 不在列表里就直接换成这家第一个，用户根本不知道
    自己配的模型已经下架；现在原样保留 + model_missing=true，前端标红让用户改选/移除。
    """
    d = _load_settings_keep_search(_dep)
    provs = [p for p in (d.get("providers") or []) if p.get("enabled", True)]
    by_id = {p["id"]: p for p in provs}
    act = _dep._active_provider(_dep.cfg, d)
    splits = {_dep._s(p.get("id")): _dep._split_provider_models(_dep.cfg, p) for p in provs}
    # failover 不在 _load_ai_settings 的规范化字段集里，必须从原始文件读，
    # 否则用户存了顺序、页面读回来还是空的（每项显示默认链）。
    explicit = []
    try:
        _p = _shared.ai_settings_path(_dep.cfg)
        if _p.is_file():
            _raw = json.loads(_p.read_text(encoding="utf-8"))
            if isinstance(_raw.get("failover"), dict):
                explicit = _raw["failover"].get("chain") or []
    except Exception as e:  # noqa: BLE001
        _dep.log.warning("读 failover.chain 失败（按默认规则处理）：%s", e)
    chain, seen = [], set()
    if explicit:
        for item in explicit:
            pid, mid = _dep._s(item.get("provider")), _dep._s(item.get("model"))
            p = by_id.get(pid)
            if not p:
                continue                      # 停用/删掉的服务商 -> 跳过，不崩
            sp = splits.get(pid) or {"catalog_known": False}
            mid = mid or _first_model_for(_dep, p, sp)
            if not mid:
                continue
            bad, why = _model_state(_dep, p, sp, mid)
            # 🔴 2026-10-11：**必须带上 ttfb_timeout** —— 以前这里只挑 provider/model/name，
            #    用户填的"50s"在后端文件里存着、却在读回时被这一行丢掉，界面又显示成默认 15。
            _rec = {"provider": pid, "model": mid, "name": p.get("name") or pid,
                    "model_missing": bool(bad), "missing_reason": why}
            if item.get("ttfb_timeout") is not None:
                _rec["ttfb_timeout"] = item["ttfb_timeout"]
            chain.append(_rec)
            seen.add(pid)
    if not explicit or (act and act.get("id") not in seen):
        if act and act.get("id"):
            pid = act["id"]
            sp = splits.get(pid) or {"catalog_known": False}
            mid = _dep._s(d.get("active_model")) or _first_model_for(_dep, act, sp)
            bad, why = _model_state(_dep, act, sp, mid)
            chain.insert(0, {"provider": pid, "model": mid, "name": act.get("name") or pid,
                             "model_missing": bool(bad), "missing_reason": why})
            seen.add(pid)
    # 老规则兜底只用于**没有显式链**的默认视图；显式链是用户明确编辑的，
    # 不能再把用户已经移除的已启用服务商自动追加回来（否则保存后尾行会复活）。
    if not explicit:
        for p in provs:                        # 老规则兜底：其余服务商按文件顺序补上
            if p["id"] in seen:
                continue
            sp = splits.get(p["id"]) or {"catalog_known": False}
            mid = _first_model_for(_dep, p, sp)
            if mid:
                bad, why = _model_state(_dep, p, sp, mid)
                chain.append({"provider": p["id"], "model": mid, "name": p.get("name") or p["id"],
                              "model_missing": bool(bad), "missing_reason": why})
                seen.add(p["id"])
    # 切换记录（agent-a-store 写进 kv）
    day = datetime.now().strftime("%Y-%m-%d")
    cnt, last = "", ""
    for key in ("failover:count:" + day, "failover:last"):
        fn = _dep._fn("kv_get")
        try:
            val = fn(key, "") if callable(fn) else ""
        except Exception:  # noqa: BLE001
            val = ""
        if key.startswith("failover:count"):
            cnt = val
        else:
            last = val
    payload = _models_payload(_dep)
    payload.pop("ok", None)
    payload.update({"explicit": bool(explicit), "chain": chain,
                    "active": act.get("id") if act else "",
                    "today_count": cnt or "0", "last": last})
    return payload

def _follow_chain_note(_dep) -> str:
    """跟故障转移链的那些辅助功能（滚动摘要等）—— 链一改就得提一句，免得用户不知道它受影响。"""
    try:
        aux = (_load_settings_keep_search(_dep).get("aux") or {})
        nm = {"summary": "滚动摘要", "digest": "群成员动态", "plan": "检索规划"}
        hit = [nm.get(k, k) for k, v in aux.items()
               if isinstance(v, dict) and str(v.get("mode") or "") == "chain"]
        return ("\n跟这条链的：" + "、".join(hit)) if hit else ""
    except Exception:                                          # noqa: BLE001
        return ""

@router.get("/api/ai/models")
def api_ai_models(_dep=Depends(_shared.deps)):

    return _models_payload(_dep)

@router.get("/api/ai/failover")
def api_failover_get(_dep=Depends(_shared.deps)):
    """故障转移视图：主家/备用链 + 下拉要用的全部模型 + 今天切了几次。"""
    return _failover_view(_dep)

@router.put("/api/ai/failover")
def api_failover_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    """写显式 failover.chain（只动这一个键，**其它设置原样保留**）。"""
    raw = payload.get("chain")
    if not isinstance(raw, list):
        raise HTTPException(400, "chain 必须是数组：[{provider, model}, ...]")
    d = _load_settings_keep_search(_dep)
    by_id = {p["id"]: p for p in (d.get("providers") or [])}
    chain = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        pid, mid = _dep._s(item.get("provider")), _dep._s(item.get("model"))
        p = by_id.get(pid)
        if not p:
            raise HTTPException(400, "服务商不存在：" + pid)
        sp = _dep._split_provider_models(_dep.cfg, p)
        raw_ids = {_dep._s(m.get("id")) for m in (p.get("models") or [])
                   if isinstance(m, dict)}
        if mid and mid not in raw_ids:
            raise HTTPException(400, "「%s」里没有模型 %s" % (pid, mid))
        if not mid:
            mid = _first_model_for(_dep, p, sp)
        # 🔴 2026-10-18：已从厂商消失的模型**不许再存进链**。以前只校验「在不在本地
        #    启用列表」，而旧模型恰恰还留在启用列表里 -> 存得进去、运行时 404。
        if mid and sp.get("catalog_known"):
            valid_ids = {_dep._s(m.get("id")) for m in (sp.get("models") or [])}
            if mid not in valid_ids:
                raise HTTPException(
                    400, "模型已不存在（厂商列表里没有）：%s/%s。请先改选或移除这一行" % (pid, mid))
        _rec = {"provider": pid, "model": mid}
        # 🔴 2026-10-11（用户要求）：每家可配自己的时长（首字节超时，秒）。
        #    范围外/没填 -> **不带这个键** = 清掉模型级设置、走「服务商级 > 全局」回退。
        _t = item.get("ttfb_timeout")
        if isinstance(_t, (int, float)) and 1 <= float(_t) <= 300:
            _rec["ttfb_timeout"] = round(float(_t), 1)
        chain.append(_rec)
    raw_settings = {}
    try:
        p2 = _shared.ai_settings_path(_dep.cfg)
        if p2.is_file():
            raw_settings = json.loads(p2.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raw_settings = {}
    fo = raw_settings.get("failover") if isinstance(raw_settings.get("failover"), dict) else {}
    fo = dict(fo)
    if chain:
        fo["chain"] = chain
    else:
        fo.pop("chain", None)              # 清空 = 回到老规则（用户显式操作）
    raw_settings["failover"] = fo          # 只动 failover 这一个键
    # 🔴 2026-10-11：**同时**把时长落到 providers[].models[].ttfb_timeout —— 那才是
    #    brain._ttfb_of() 读的模型级（三级回退最优先一级）。写在 chain 项里只是给界面回读。
    _want = {(_c["provider"], _c["model"]): _c.get("ttfb_timeout") for _c in chain}
    for _p in (raw_settings.get("providers") or []):
        for _m in (_p.get("models") or []):
            _k = (_p.get("id"), _m.get("id"))
            if _k not in _want:
                continue
            if _want[_k]:
                _m["ttfb_timeout"] = _want[_k]
            else:
                _m.pop("ttfb_timeout", None)      # 留空 = 清掉，回到服务商级/全局
    _shared.ai_settings_path(_dep.cfg).write_text(json.dumps(raw_settings, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
    _dep.log.warning("故障转移链已更新：%s%s",
                     " → ".join("%s/%s%s" % (c["provider"], c["model"],
                                         (" %ss" % (int(c["ttfb_timeout"]) if float(c["ttfb_timeout"]) == int(float(c["ttfb_timeout"])) else c["ttfb_timeout"]))
                                         if c.get("ttfb_timeout") else "")
                                    for c in chain) or "（清空，回到默认规则）",
                     _follow_chain_note(_dep))
    return {"ok": True, "view": _failover_view(_dep)}

def _resolve_provider(_dep, pid: str = ""):
    """按 id 取服务商；不传 = 当前服务商。返回 (settings, provider or None)。"""
    cur = _load_settings_keep_search(_dep)
    provs = cur.get("providers") or []
    if pid:
        for p in provs:
            if p.get("id") == pid:
                return cur, p
        return cur, None
    return cur, _dep._active_provider(_dep.cfg, cur)

def _is_loopback_url(url: str) -> bool:
    """兼容旧测试/调用；真正的判定在 net.egress。"""
    return _egress.is_local_url(url)


def _fetch_models_for(_dep, provider: dict, force: bool) -> dict:
    """拉某个服务商的 /v1/models（每家单独缓存 10 分钟）。

    ⚠️ 仍然**不写 ai_settings.json**（勾选由前端决定），但会把这次成功拿到的模型 id
       落到 ai_models_catalog.json —— 下拉要靠它判断「已启用的模型厂商还在不在」。
    """
    base = _dep._s(provider.get("base_url")).rstrip("/")
    key = _dep._s(provider.get("api_key"))
    if not base:
        return {"ok": False, "provider_id": _dep._s(provider.get("id")),
                "error": "这个服务商还没填 API 地址"}
    url = base + "/models"
    cache_key = _dep._s(provider.get("id")) + "|" + base + "|" + _dep._mask_key(key)
    raw_models, cached, age = None, False, 0
    with _dep._AI_MODELS_LOCK:
        hit = _dep._AI_MODELS_CACHE.get(cache_key)
        if hit:
            age = int(time.time() - hit["ts"])
            if not force and age < _dep.AI_MODELS_TTL_SEC:
                raw_models = [dict(m) for m in hit["models"]]
                cached = True
    if raw_models is None:
        headers = {"Authorization": "Bearer " + key} if key else {}
        try:
            # egress 统一决定：本地直连，外部走系统代理。
            with _egress.sync_client(url, timeout=_dep.FETCH_TIMEOUT_SEC) as cli:
                resp = cli.get(url, headers=headers)
            if resp.status_code != 200:
                return {"ok": False, "url": url, "provider_id": _dep._s(provider.get("id")),
                        "error": "HTTP %d：%s" % (resp.status_code, resp.text[:200])}
            raw = resp.json()
        except Exception as e:  # noqa: BLE001 - 服务商没起来是常态，回人话
            return {"ok": False, "url": url, "provider_id": _dep._s(provider.get("id")),
                    "error": "%s：%s" % (type(e).__name__, e)}
        items = raw.get("data") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            items = raw.get("models") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            return {"ok": False, "url": url, "error": "返回里没有 data/models 数组"}
        raw_models = []
        for m in items:
            if isinstance(m, dict):
                nm = _dep._norm_model(m)              # 不继承本地 enabled，勾选由前端决定
                if nm["id"]:
                    raw_models.append(nm)
        with _dep._AI_MODELS_LOCK:
            _dep._AI_MODELS_CACHE[cache_key] = {"ts": time.time(),
                                           "models": [dict(m) for m in raw_models]}
    # 成功拉取 -> 落盘一份远端目录（只存 id/base_url/时间戳）。缓存命中时通常不重复写；
    # 但如果目录文件被删了/刚升级还没有，缓存命中也补写一次（否则下拉会退回"不判失效"）。
    catalog_saved = False
    try:
        _cat_known = bool(_dep._ai_models_catalog_state(_dep.cfg, provider).get("known"))
    except Exception:  # noqa: BLE001
        _cat_known = False
    if not cached or not _cat_known:
        try:
            catalog_saved = bool(_dep._save_ai_models_catalog(
                _dep.cfg, provider, [m["id"] for m in raw_models]))
        except Exception as e:  # noqa: BLE001 - 目录只是展示依据，写失败不能拖垮拉取
            _dep.log.warning("保存模型目录失败（不影响本次拉取）：%s", e)
    saved = {m["id"] for m in (provider.get("models") or [])}
    models = [dict(m, added=(m["id"] in saved)) for m in raw_models]
    models.sort(key=lambda x: (not x["added"], x["id"]))
    _dep.log.info("可用模型：%d 个（%s）%s，其中已启用 %d 个",
             len(models), url, "（缓存 %ds）" % age if cached else "（刚拉取）",
             sum(1 for m in models if m["added"]))
    return {"ok": True, "provider_id": _dep._s(provider.get("id")), "url": url,
            "count": len(models), "added_count": sum(1 for m in models if m["added"]),
            "cached": cached, "age_sec": age, "ttl_sec": int(_dep.AI_MODELS_TTL_SEC),
            "catalog_saved": catalog_saved, "models": models}

def _legacy_search_mode(sec: dict) -> str:
    """老配置的 provider_mode（native / tavily）；兼容 provider == "tavily"。"""
    sec = sec if isinstance(sec, dict) else {}
    mode = str(sec.get("provider_mode") or "").strip().lower()
    if mode in ("native", "tavily"):
        return mode
    if str(sec.get("provider") or "").strip().lower() == "tavily":
        return "tavily"
    return "native"


def _search_chain_tolerant(sec: dict) -> list:
    """读配置里的链（**宽容**：坏项 / 未知 type / 重复项直接丢，绝不让页面 500）。"""
    out, seen = [], set()
    for it in ((sec or {}).get("search_chain") or []):
        t = it.get("type") if isinstance(it, dict) else it
        t = str(t or "").strip().lower()
        if t not in _SEARCH_CHAIN_TYPES or t in seen:
            continue
        seen.add(t)
        out.append({"type": t})
        if len(out) >= _SEARCH_CHAIN_MAX:
            break
    return out


def _effective_search_chain(sec: dict) -> list:
    """这次搜索真正会按顺序试的链（与 llm/web_tools._effective_search_chain 同一口径）。

    老配置没有 search_chain 时按 provider_mode 合成：
      · tavily -> [tavily, model]（Tavily 优先、模型链兜底）
      · native -> [model]
    """
    chain = _search_chain_tolerant(sec)
    if chain:
        return chain
    if _legacy_search_mode(sec) == "tavily":
        return [{"type": "tavily"}, {"type": "model"}]
    return [{"type": "model"}]


def _search_chain_view(sec: dict) -> list:
    """GET 用的**脱敏**链：每项只有 type + configured（绝不回任何 Key 明文）。"""
    sec = sec if isinstance(sec, dict) else {}
    have = {"tavily": bool(str(sec.get("tavily_api_key") or "").strip()),
            "exa": bool(str(sec.get("exa_api_key") or "").strip()),
            "parallel": bool(str(sec.get("parallel_api_key") or "").strip()),
            "model": True}
    return [{"type": it["type"], "configured": bool(have.get(it["type"]))}
            for it in _effective_search_chain(sec)]


def _norm_api_key(kind: str, value) -> str:
    """校验并规整一家搜索供应商的 Key；空串 = 清除。坏格式 -> 400（绝不落盘）。"""
    key = str(value if value is not None else "").strip()
    if not key:
        return ""
    if kind == "tavily":
        if (not key.startswith("tvly-")) or len(key) <= len("tvly-") \
                or len(key) > 256 or any(ch.isspace() for ch in key):
            raise HTTPException(400, "Tavily API Key 格式不对：应以 tvly- 开头（例如 tvly-xxxxxxxx）")
    elif kind == "exa":

        if len(key) != 36 or "-" not in key or any(ch.isspace() for ch in key) \
                or key.startswith("-") or key.endswith("-"):
            raise HTTPException(400, "Exa API Key 格式不对：应为 36 位 UUID 形状"
                                     "（含 -，例如 00000000-0000-4000-8000-000000000001）")
    elif kind == "parallel":

        if len(key) < 40 or not re.fullmatch(r"[A-Za-z0-9_-]+", key):
            raise HTTPException(400, "Parallel API Key 格式不对：应为 40 位以上的字母数字（可含 - _）")
    return key


def _search_provider_mode(sec: dict) -> str:
    """搜索服务商模式：tavily / native（**只读派生**，返回给页面看）。

    2026-10-18（搜索供应商链）：走哪条路**只看 search_chain**；provider_mode 保留为
    兼容字段（老脚本 / 老页面仍会读它），值由链头派生 —— 避免「状态两个源」。
    """
    chain = _effective_search_chain(sec)
    return "tavily" if chain and chain[0]["type"] == "tavily" else "native"


@router.get("/api/search/settings")
def api_search_settings_get(_dep=Depends(_shared.deps)):
    """联网搜索（web_search）的运行配置：ai_settings.json 的 search 段。

    消费点是 tools/web_tools._search_settings —— 每次搜索现读，改完下一轮搜索即生效。
    人设页「联网工具说明」卡的就地面板读写这里（与搜索探测 /api/ai/search/test 同一份配置）。

    🔴 2026-10-18（搜索供应商链）：**绝不回明文 Key**，只回 has_tavily_key /
       has_exa_key / has_parallel_key（界面据此显示「已配置」）；search_chain 是
       **脱敏视图**（每项只有 type + configured），顺序即优先级。
    """
    cur = _load_settings_keep_search(_dep)
    sec = cur.get("search") if isinstance(cur.get("search"), dict) else {}
    _tkey = _dep._s(sec.get("tavily_api_key")).strip()
    _ekey = _dep._s(sec.get("exa_api_key")).strip()
    _pkey = _dep._s(sec.get("parallel_api_key")).strip()
    provs = [{"id": _dep._s(p.get("id")), "name": _dep._s(p.get("name")) or _dep._s(p.get("id")),
              "enabled": p.get("enabled", True),
              "models": [m.get("id") for m in _dep._split_provider_models(_dep.cfg, p)["models"]
                         if isinstance(m, dict)]}
             for p in (cur.get("providers") or []) if isinstance(p, dict)]
    return {"enabled": bool(sec.get("enabled", True)),
            "provider": _dep._s(sec.get("provider")),
            # 2026-10-10：备选链要回给前端，否则界面永远显示不出来（踩过）
            "chain": [x for x in (sec.get("chain") or []) if isinstance(x, dict)][:8],
            "model": _dep._s(sec.get("model")),
            "providers": provs,
            "active_provider": _dep._s(cur.get("active_provider")),
            "active_model": _dep._s(cur.get("active_model")),
            # —— 搜索供应商链（2026-10-18）：脱敏链 + 三家 Key 的「配没配」——
            "search_chain": _search_chain_view(sec),
            "has_tavily_key": bool(_tkey),
            "has_exa_key": bool(_ekey),
            "has_parallel_key": bool(_pkey),
            # —— 兼容字段（老页面/老脚本）：模式由链头派生；Tavily 是否真的会被用到 ——
            "provider_mode": _search_provider_mode(sec),
            "tavily_enabled": bool(_tkey and any(
                it["type"] == "tavily" for it in _effective_search_chain(sec)))}

@router.put("/api/search/settings")
def api_search_settings_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    """改联网搜索配置（写 ai_settings.json 的 search 段）—— 每次搜索现读，下一轮即生效。"""
    import json as _json
    cur = _load_settings_keep_search(_dep)
    provs = cur.get("providers") or []
    sec = cur.get("search") if isinstance(cur.get("search"), dict) else {}
    enabled = bool(payload.get("enabled", sec.get("enabled", True)))
    pid = _dep._s(payload.get("provider")).strip()
    model = _dep._s(payload.get("model")).strip()
    # 老调用（模型链保存）一定会带 provider；Tavily 的「切模式 / 存 Key」只发部分字段，
    # 不能因为没带 provider 就把已经选好的模型链清空（数据要保留，切回来还能用）。
    _pid_sent = "provider" in payload
    # 🔴 2026-10-18（搜索供应商链）：provider_mode 是**兼容字段** ——
    #    只传它（老页面 / 老脚本）时换算成链（tavily -> [tavily, model]；native -> [model]）；
    #    同一个请求里也带了 search_chain 时以链为准（下面的链块后处理）。
    if "provider_mode" in payload:
        _mode = _dep._s(payload.get("provider_mode")).strip().lower()
        if _mode not in ("native", "tavily"):
            raise HTTPException(400, "provider_mode 只能是 native 或 tavily")
        sec["provider_mode"] = _mode
        if "search_chain" not in payload:
            sec["search_chain"] = ([{"type": "tavily"}, {"type": "model"}]
                                   if _mode == "tavily" else [{"type": "model"}])
        # 兼容清理：provider 字段曾被写成 "tavily"（它不是模型服务商）
        if _dep._s(sec.get("provider")) == "tavily":
            sec["provider"] = ""
    # 三家搜索供应商的 Key：空串 = 清除；非空按各家格式校验（坏 Key 400、绝不落盘）。
    # ⚠️ 响应/日志里永不出现 Key 明文（GET 只回 has_*_key）。
    for _kind, _field in (("tavily", "tavily_api_key"),
                          ("exa", "exa_api_key"),
                          ("parallel", "parallel_api_key")):
        if _field not in payload:
            continue
        _new_key = _norm_api_key(_kind, payload.get(_field))
        if not _new_key:
            sec.pop(_field, None)
        else:
            sec[_field] = _new_key
    # 2026-10-10（审计重要-5）：chain 要**在 if pid 之外**处理 —— 否则用户选「跟 config.yaml」
    #   （provider 空）时，新增的备选会被静默丢弃（不报错也不生效），界面与实际不一致。
    if isinstance(payload.get("chain"), list):

        #    chain 项要**带上各自的 timeout**（web_tools 会读它当这一家的超时）。
        _ch0 = []
        for _x in payload["chain"]:
            if not isinstance(_x, dict):
                continue
            _r0 = dict(_x)
            try:
                _tv0 = float(_r0.get("timeout") or 0)
                if 1.0 <= _tv0 <= 300.0:
                    _r0["timeout"] = _tv0
                else:
                    _r0.pop("timeout", None)
            except (TypeError, ValueError):
                _r0.pop("timeout", None)
            _ch0.append(_r0)
        sec["chain"] = _ch0[:8]

    #    界面上这个框都没有。web_tools._search_settings 会读它当全局兜底。
    if "timeout" in payload:
        try:
            _t1 = float(payload.get("timeout") or 0)
            if 5.0 <= _t1 <= 300.0:
                sec["timeout"] = _t1
        except (TypeError, ValueError):
            pass
    # 🔴 2026-10-18（搜索供应商链）：链的**唯一写入口** —— 顺序即优先级，最多 4 项。
    #    · 未知 type -> 400（不猜、不静默丢，否则页面显示与实际不一致）；
    #    · 重复 type 去重（同一家不用试两遍）；
    #    · 空链 -> 400（至少留一家，避免把搜索配成永远失败）。
    if "search_chain" in payload:
        _chain_raw = payload.get("search_chain")
        if not isinstance(_chain_raw, list):
            raise HTTPException(400, "search_chain 必须是数组")
        if len(_chain_raw) > _SEARCH_CHAIN_MAX:
            raise HTTPException(400, "搜索链最多 %d 项" % _SEARCH_CHAIN_MAX)
        _chain_new, _seen = [], set()
        for _it in _chain_raw:
            _t = _it.get("type") if isinstance(_it, dict) else _it
            _t = _dep._s(_t).strip().lower()
            if _t not in _SEARCH_CHAIN_TYPES:
                raise HTTPException(400, "搜索链里的类型不支持：%r（只能是 tavily / exa / "
                                         "parallel / model）" % _t)
            if _t in _seen:
                continue
            _seen.add(_t)
            _chain_new.append({"type": _t})
        if not _chain_new:
            raise HTTPException(400, "搜索链至少要有一家")
        sec["search_chain"] = _chain_new
        # 镜像老字段：链头是 tavily 才算 tavily（具体路由只认链，这里只为老页面回显）
        sec["provider_mode"] = "tavily" if _chain_new[0]["type"] == "tavily" else "native"
    if pid and _pid_sent:
        if pid == "tavily":

            # 不能走下面的 providers 列表校验）。
            sec["provider"] = "tavily"
            sec["provider_mode"] = "tavily"
            # 老口径 provider=tavily：没显式带链时换算成 tavily 优先 + 模型链兜底
            if "search_chain" not in payload:
                sec["search_chain"] = [{"type": "tavily"}, {"type": "model"}]
            if model:
                sec["model"] = model
        else:
            prov = next((p for p in provs if _dep._s(p.get("id")) == pid), None)
            if prov is None:
                raise HTTPException(400, "aux/search.provider 不在服务商列表里：" + pid)
            if prov.get("enabled") is False:
                raise HTTPException(400, "这家服务商已停用（先在服务商列表启用）")
            sec["provider"] = pid
            if model:
                sec["model"] = model
            if _dep._s(prov.get("base_url")):
                sec["base_url"] = _dep._s(prov.get("base_url"))
    else:
        if _pid_sent:
            sec["provider"] = ""                 # 空 = 跟 config.yaml 的 search_*（自动/主家探测）
        if model:
            sec["model"] = model
    sec["enabled"] = enabled
    cur["search"] = sec
    # 原子写回（保留其它键）—— 与 _save_ai_settings 同规矩
    import tempfile
    path = _shared.ai_settings_path(_dep.cfg)
    try:
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".ai-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(_json.dumps(cur, ensure_ascii=False, indent=2))
        os.replace(tmp, path)
    except Exception as e:                       # noqa: BLE001
        raise HTTPException(500, "写 ai_settings.json 失败：" + str(e))
    _dep.log.info("联网搜索配置已更新：enabled=%s provider=%r model=%r chain=%s mode=%s"
                  "（key：tavily=%s exa=%s parallel=%s；每次搜索现读，下一轮即生效）",
                  enabled, sec.get("provider"), sec.get("model"),
                  " → ".join(it["type"] for it in _effective_search_chain(sec)),
                  _search_provider_mode(sec),
                  "已配置" if _dep._s(sec.get("tavily_api_key")).strip() else "未配置",
                  "已配置" if _dep._s(sec.get("exa_api_key")).strip() else "未配置",
                  "已配置" if _dep._s(sec.get("parallel_api_key")).strip() else "未配置")
    return {"ok": True, "timeout": sec.get("timeout"), "enabled": enabled, "provider": sec.get("provider", ""),
            "model": sec.get("model", ""),
            # Key 明文绝不回传 —— 前端只需要知道「配没配」
            "search_chain": _search_chain_view(sec),
            "provider_mode": _search_provider_mode(sec),
            "has_tavily_key": bool(_dep._s(sec.get("tavily_api_key")).strip()),
            "has_exa_key": bool(_dep._s(sec.get("exa_api_key")).strip()),
            "has_parallel_key": bool(_dep._s(sec.get("parallel_api_key")).strip())}

@router.post("/api/ai/search/test")
async def api_search_test(payload: dict = Body(default={}), _dep=Depends(_shared.deps)):
    """真发**一次最小**搜索请求，判断这家服务商/模型是否透传了搜索。

    省钱做法：max_tokens 压到 64，而且**一试成功就停**（不再试另外两种写法）。
    结果会写进探测缓存 —— 之后 web_search 就能"优先用主服务商"而不用再探。
    """
    cur = _load_settings_keep_search(_dep)
    provs = cur.get("providers") or []
    sec = cur.get("search") or {}
    pid = _dep._s(payload.get("provider")).strip() or _dep._s(sec.get("provider")) \
        or _dep._s(cur.get("active_provider"))
    prov = next((p for p in provs if p["id"] == pid), None)
    if not prov:
        raise HTTPException(404, "没有这个服务商：" + pid)
    if not _dep._s(prov.get("base_url")):
        raise HTTPException(400, "这家服务商没填地址（base_url）")
    model = _dep._s(payload.get("model")).strip() or _dep._s(sec.get("model")) or _dep._first_model_id(prov)
    if not model:
        raise HTTPException(400, "这家服务商还没有模型，先点「获取可用模型」")
    try:
        import llm.web_tools as web_tools
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, "加载 web_tools 失败：" + str(e))
    try:

        #    以前漏了 query，后端永远用内置 PROBE_QUERY，而界面显示的「搜索内容」是回显请求体
        #    -> 界面写着「今天kpl赛程」、结果却是内置问题的答案（界面撒谎 ✗）。
        results = await web_tools.probe_search_backends(
            base_url=prov["base_url"], api_key=_dep._s(prov.get("api_key")),
            models=[model], max_tokens=64, stop_on_first_ok=True,
            query=_dep._s(payload.get("query")))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, "探测失败：" + str(e))
    best = next((r for r in results if r.get("ok")), None) or (results[0] if results else {})
    return {
        "provider": prov["id"], "provider_name": prov["name"], "model": model,
        "ok": bool(best.get("ok")),
        "seconds": best.get("seconds"),
        "strategy": best.get("strategy") or "",
        "snippet": best.get("snippet") or "",
        "error": best.get("error") or "",
        "message": (("✅ 可用（%ss）" % best.get("seconds")) if best.get("ok")
                    else "❌ 这家不支持搜索：" + (best.get("error") or "没有返回可用结果")),
        "tried": results,
    }

@router.get("/api/ai/settings")
def api_ai_settings_get(_dep=Depends(_shared.deps)):
    """当前 AI 设置（api_key 永远只回打码串）。"""
    return _dep._ai_settings_view(_dep.cfg)

@router.put("/api/ai/settings")
def api_ai_settings_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    """保存到 data/ai_settings.json（新格式：providers 列表）。

    · providers[].api_key 为空/缺省 = **不改动**（前端只看到打码串）
    · providers[].models 传了就以它为准（面板"确定"时提交该服务商的启用列表）
    · 兼容旧的顶层 provider / models 字段（= 当前服务商），老调用不会突然失效
    """
    cur = _load_settings_keep_search(_dep)
    old_by_id = {p["id"]: p for p in (cur.get("providers") or [])}
    _changed_aux = None          # 🔴 本次真正改动的辅助功能（只报它们，见 _save_ai_settings）
    # 🔴 task-143：aux（辅助任务用哪家）—— **只在 payload 带了 aux 时才动它**
    #    （task-136 的教训：老前端 PUT 一次就把新字段抹掉 -> 这里不传就原样保留）
    if "aux" in payload:
        _prev_aux = dict(cur.get("aux") or {})        # ★ 必须在改动前取
        _aux, _err = _dep._norm_aux(payload.get("aux"), cur, validate=True)
        if _err:
            raise HTTPException(400, _err)

        #    接口 500 会让前端 S.ai 变空，之后任何一次保存都把空值写回，

        #    所以：某项在请求体里全空、而服务端原来有值 -> 保持原样 + warning。
        _prev0 = dict(cur.get("aux") or {})
        _sent0 = set((payload.get("aux") or {}).keys())      # 只认**真传了**的 key
        for _k0 in _sent0:
            _v0 = (_aux or {}).get(_k0) or {}
            _empty0 = (not str((_v0 or {}).get("provider") or "").strip()
                       and not str((_v0 or {}).get("mode") or "").strip()
                       and not ((_v0 or {}).get("chain") or []))
            _had0 = _prev0.get(_k0) or {}
            _hadval0 = (str(_had0.get("provider") or "").strip()
                        or str(_had0.get("mode") or "").strip()
                        or (_had0.get("chain") or []))
            if _empty0 and _hadval0:
                _aux[_k0] = _had0
                _dep.log.warning("aux.%s 收到空值而服务端有配置 -> 保持原样（防前端状态丢失）", _k0)

        #    所以 update(_aux) 与直接替换等价 —— 必须**只覆盖请求体里真传了的 key**。
        _merged = dict(_prev0)
        for _k1 in (payload.get("aux") or {}).keys():
            if _k1 in _aux:
                _merged[_k1] = _aux[_k1]
        cur["aux"] = _merged
        # 🔴 2026-10-11（用户："保存检索规划就只显示检索规划的链路"）：只报**真变了**的功能
        # 🔴 2026-10-11（D 报告：卡片按钮没把"保存的是哪张卡"告诉后端，无改动的保存
        #    会落回通用兜底句）：前端显式带 _aux_only -> 无条件只报那个功能。

        _only = str(payload.get("_aux_only") or "").strip()
        _changed_aux = [_only] if (_only and _only in _aux) else [
            k for k in (payload.get("aux") or {}) if _prev_aux.get(k) != _aux.get(k)]
    if isinstance(payload.get("providers"), list):
        new_provs = []
        for p in payload["providers"]:
            if not isinstance(p, dict):
                continue
            pid = _dep._s(p.get("id")).strip()
            prev = old_by_id.get(pid) or {}
            merged = dict(prev)
            merged.update({k: v for k, v in p.items() if k != "api_key"})
            merged["id"] = pid or _dep._slug_id(_dep._s(p.get("name")), {x["id"] for x in new_provs})
            np_ = _dep._norm_provider(merged)
            if not _dep._s(p.get("api_key")).strip():
                np_["api_key"] = _dep._s(prev.get("api_key"))       # 空 = 保留原钥匙
            if "models" not in p:
                np_["models"] = prev.get("models") or []
            new_provs.append(np_)
        cur["providers"] = new_provs

    #    否则前端发得出去、后端静默吞掉、GET 也不返回 -> 输入框永远空、用户以为保存成功了。
    if "ttfb_timeout" in payload:
        _t0 = _dep._as_float(payload["ttfb_timeout"], 0.0, 0.0)
        cur["ttfb_timeout"] = min(_t0, 300.0) if _t0 else 0.0
    # 🔴 2026-10-11（用户：保存故障转移时不该冒出整页那句）：保存故障转移会顺带发一次只带
    #    ttfb_timeout 的请求（主回复默认时长）—— 那不是整页保存，不该打「AI 设置已保存：C:\…（8 个
    #    服务商，当前服务商…，挡位…）」+ 三条辅助链那一大段（与这次操作无关）。
    if set(payload.keys()) == {"ttfb_timeout"}:
        _save_settings_keep_search(_dep, cur, only_ttfb=True)   # 日志只报这一句，不打整页那段
        return _dep._ai_settings_view(_dep.cfg)
    if "active_provider" in payload:
        ap = _dep._s(payload["active_provider"]).strip()
        if ap and not any(p["id"] == ap for p in (cur.get("providers") or [])):
            raise HTTPException(404, "没有这个服务商：" + ap)
        cur["active_provider"] = ap
    if "active_model" in payload:
        cur["active_model"] = _dep._s(payload["active_model"]).strip()
    if "reasoning_effort" in payload:
        eff = _dep._s(payload["reasoning_effort"]).strip().lower()
        if eff not in _dep.REASONING_EFFORTS:
            raise HTTPException(400, "reasoning_effort 只能是 "
                                + " / ".join(x or "不声明" for x in _dep.REASONING_EFFORTS))
        cur["reasoning_effort"] = eff
    for k in ("temperature", "image_temperature"):
        if k in payload:
            cur[k] = min(2.0, max(0.0, _dep._as_float(payload[k], cur[k], 0.0)))
    # 🔴 2026-12-06（用户）：**本地不再写死输出上限**。
    #    · max_tokens：**0 = 自动**（厂商声明了就用厂商的；没声明就不发这个参数），
    #      正数 = 用户明确要的预算。上界只防手滑（2,000,000 够所有厂商声明的天花板），

    #    · image_max_tokens：看图专用小预算**保持不变**（1~32000，按「看图」调过的）。
    if "max_tokens" in payload:
        cur["max_tokens"] = _dep._as_int(payload["max_tokens"], cur["max_tokens"], 0, 2000000)
    if "image_max_tokens" in payload:
        cur["image_max_tokens"] = _dep._as_int(
            payload["image_max_tokens"], cur["image_max_tokens"], 1, 32000)
    if "search" in payload:
        cur["search"] = _dep._norm_search(payload["search"], cur.get("search") or {})
        # search 段的扩展子键不在 _norm_search 白名单里：这里显式接住（空串/None = 清除）
        _sent_search = payload.get("search")
        if isinstance(_sent_search, dict):
            for _ek in _SEARCH_EXTRA_KEYS:
                if _ek not in _sent_search:
                    continue
                _ev = _sent_search.get(_ek)
                if _ev is None or (isinstance(_ev, str) and not _ev.strip()):
                    cur["search"].pop(_ek, None)
                else:
                    cur["search"][_ek] = _ev
    # ---- 兼容旧调用：顶层 provider / models 作用于"当前服务商" ----
    if "providers" not in payload:
        ap = _dep._s(cur.get("active_provider"))
        for p in (cur.get("providers") or []):
            if p["id"] != ap:
                continue
            if isinstance(payload.get("provider"), dict):
                src = payload["provider"]
                for k in ("name", "base_url", "protocol"):
                    if _dep._s(src.get(k)).strip():
                        p[k] = _dep._s(src[k]).strip()
                if _dep._s(src.get("api_key")).strip():
                    p["api_key"] = _dep._s(src["api_key"]).strip()
            if isinstance(payload.get("models"), list):
                prev_by_id = {x.get("id"): x for x in (p.get("models") or [])}
                p["models"] = []
                for m in payload["models"]:
                    if isinstance(m, dict) and _dep._s(m.get("id")).strip():
                        # 传 prev：这类端点的 capabilities 常是 null，
                        # 没有 prev 就会把用户原有的能力设置刷成 false。
                        nm = _dep._norm_model(m, prev_by_id.get(_dep._s(m.get("id")).strip()))
                        nm["added"] = True
                        p["models"].append(nm)
            break
    _save_settings_keep_search(_dep, cur, _changed_aux)
    return _dep._ai_settings_view(_dep.cfg)

@router.post("/api/ai/providers")
def api_ai_provider_add(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    """新增一个服务商（【+ 添加提供方】/【+ 添加自定义提供方】都用它）。"""
    cur = _load_settings_keep_search(_dep)
    provs = cur.get("providers") or []
    name = _dep._s(payload.get("name")).strip() or "新服务商"
    pid = _dep._s(payload.get("id")).strip() or _dep._slug_id(name, {p["id"] for p in provs})
    if any(p["id"] == pid for p in provs):
        raise HTTPException(400, "服务商 id 已存在：" + pid)
    provs.append(_dep._norm_provider({
        "id": pid, "name": name,
        "base_url": _dep._s(payload.get("base_url")).strip(),
        "api_key": _dep._s(payload.get("api_key")),
        "protocol": _dep._s(payload.get("protocol")).strip() or "openai-completions",
        "enabled": bool(payload.get("enabled", True)),
        "models": [],
    }))
    cur["providers"] = provs
    _save_settings_keep_search(_dep, cur)
    _dep.log.info("新增服务商：%s（id=%s）", name, pid)
    return {"ok": True, "id": pid, "settings": _dep._ai_settings_view(_dep.cfg)}

@router.put("/api/ai/providers/{pid}")
def api_ai_provider_update(pid: str, payload: dict = Body(...), _dep=Depends(_shared.deps)):
    """改服务商（含 enabled 开关 = 「已禁用区」里启用回来）。"""
    cur = _load_settings_keep_search(_dep)
    for p in (cur.get("providers") or []):
        if p["id"] != pid:
            continue
        for k in ("name", "base_url", "protocol"):
            if k in payload and _dep._s(payload[k]).strip():
                p[k] = _dep._s(payload[k]).strip()
        if _dep._s(payload.get("api_key")).strip():
            p["api_key"] = _dep._s(payload["api_key"]).strip()
        if "enabled" in payload:
            p["enabled"] = bool(payload["enabled"])
        if isinstance(payload.get("models"), list):
            p["models"] = []
            for m in payload["models"]:
                if isinstance(m, dict) and _dep._s(m.get("id")).strip():
                    nm = _dep._norm_model(m)
                    nm["added"] = True
                    p["models"].append(nm)
        if not p["enabled"] and _dep._s(cur.get("active_provider")) == pid:
            # 停用的正好是当前服务商 -> 自动切到另一家，并且**连模型一起换**
            # （否则会出现"当前服务商 A + 当前模型属于 B"的错配，机器人会拿 A 的地址发 B 的模型名）
            nxt = next((x for x in cur["providers"] if x["enabled"]), None)
            if nxt:
                cur["active_provider"] = nxt["id"]
                cur["active_model"] = _dep._first_model_id(nxt)
        _save_settings_keep_search(_dep, cur)
        _dep.log.info("服务商已更新：%s", pid)
        return {"ok": True, "settings": _dep._ai_settings_view(_dep.cfg)}
    raise HTTPException(404, "没有这个服务商：" + pid)

@router.delete("/api/ai/providers/{pid}")
def api_ai_provider_delete(pid: str, hard: bool = Query(False), _dep=Depends(_shared.deps)):
    """默认**软删除**（enabled=false，进「已禁用的提供方」区，可再启用）。

    ?hard=true 才是真删（DSH 也是软删，别把用户配好的钥匙弄丢）。
    """
    cur = _load_settings_keep_search(_dep)
    for p in (cur.get("providers") or []):
        if p["id"] != pid:
            continue
        if hard:
            cur["providers"] = [x for x in cur["providers"] if x["id"] != pid]
        else:
            p["enabled"] = False
        if _dep._s(cur.get("active_provider")) == pid:
            nxt = next((x for x in (cur.get("providers") or []) if x.get("enabled")), None)
            if nxt:
                cur["active_provider"] = nxt["id"]
                cur["active_model"] = _dep._first_model_id(nxt)
        _save_settings_keep_search(_dep, cur)
        _dep.log.warning("服务商已%s：%s", "彻底删除" if hard else "停用（可在「已禁用的提供方」里启用回来）", pid)
        return {"ok": True, "hard": bool(hard), "settings": _dep._ai_settings_view(_dep.cfg)}
    raise HTTPException(404, "没有这个服务商：" + pid)

@router.post("/api/ai/probe-caps")
async def api_ai_probe_caps(payload: dict = Body(default={}), _dep=Depends(_shared.deps)):
    """【探测能力】task-95：对若干模型发 2-3 个**最小请求**，探出 vision / tool_calls / reasoning。

    · **纯预览，不落盘** —— 前端拿到结果后走正常的保存流程（用户可反悔）
    · **手动设置 > 探测 > 内置表 > 未知**：手填过（非 null）的**跳过探测**，省额度也不覆盖用户
    · 🔴 单个模型探测失败 -> 该项为 null（未知），**整体不报错**（不能阻断流程）
    """
    cur, prov = _resolve_provider(_dep, _dep._s((payload or {}).get("provider_id")))
    if prov is None:
        return {"ok": False, "error": "找不到服务商"}
    base = _dep._s(prov.get("base_url")).rstrip("/")
    key = _dep._s(prov.get("api_key"))
    if not base:
        return {"ok": False, "error": "这个服务商还没填地址"}
    want = [ _dep._s(x) for x in ((payload or {}).get("model_ids") or []) if _dep._s(x) ]
    models = [m for m in (prov.get("models") or [])
              if isinstance(m, dict) and (not want or _dep._s(m.get("id")) in want)]
    if not models:
        return {"ok": False, "error": "没有要探测的模型"}
    try:
        timeout = float((payload or {}).get("timeout") or 20.0)
    except (TypeError, ValueError):
        timeout = 20.0
    timeout = max(5.0, min(60.0, timeout))

    import llm.brain as _b
    import asyncio as _aio

    async def one(m: dict) -> dict:
        mid = _dep._s(m.get("id"))
        # 手填过的不覆盖（manual > probed）
        manual = {k: m.get(k) for k in ("vision", "tool_calls", "reasoning")}
        if all(manual.get(k) is not None for k in manual):
            return {"id": mid, "skipped": "manual", "requests": 0,
                    "caps": _b.resolve_caps(manual, None, mid)}
        try:
            pr = await _b.probe_model_caps(base, key, mid, timeout=timeout)
        except Exception as e:  # noqa: BLE001  探测绝不能炸掉整个接口
            pr = {"ok": False, "vision": None, "tool_calls": None, "reasoning": None,
                  "requests": 0, "error": "%s: %s" % (type(e).__name__, e)}
        return {"id": mid, "skipped": "", "requests": int(pr.get("requests") or 0),
                "ok": bool(pr.get("ok")), "error": _dep._s(pr.get("error")),
                "probed": {"vision": pr.get("vision"), "tool_calls": pr.get("tool_calls"),
                           "reasoning": pr.get("reasoning")},
                "detail": pr.get("detail") or {},
                "caps": _b.resolve_caps(manual, pr, mid)}

    # 并发 3：够快，又不会把端点打崩
    sem = _aio.Semaphore(3)

    async def guarded(m):
        async with sem:
            return await one(m)

    try:
        results = await _aio.gather(*[guarded(m) for m in models])
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "探测过程出错：%s" % e}

    total = sum(r.get("requests") or 0 for r in results)
    _dep.log.info("🔎 能力探测：%d 个模型 / 共发 %d 个请求", len(results), total)
    return {"ok": True, "base_url": base, "results": results,
            "requests_total": total}

@router.post("/api/ai/providers/{pid}/fetch-models")
def api_ai_provider_fetch(pid: str, payload: dict = Body(default={}), _dep=Depends(_shared.deps)):
    """拉**指定服务商**的可用模型（每家单独缓存）。"""
    _cur, p = _resolve_provider(_dep, pid)
    if p is None:
        return {"ok": False, "error": "没有这个服务商：" + pid}
    return _fetch_models_for(_dep, p, bool((payload or {}).get("force")))

@router.post("/api/ai/fetch-models")
def api_ai_fetch_models(payload: dict = Body(default={}), _dep=Depends(_shared.deps)):
    """【获取可用模型】兼容入口：provider_id 缺省 = 当前服务商。

    真正的实现在 _fetch_models_for(_dep)（每家单独缓存 10 分钟、纯预览不落盘）。
    """
    _cur, p = _resolve_provider(_dep, _dep._s((payload or {}).get("provider_id")))
    if p is None:
        return {"ok": False, "error": "找不到服务商"}
    return _fetch_models_for(_dep, p, bool((payload or {}).get("force")))

@router.post("/api/ai/test")
def api_ai_test(payload: dict = Body(default={}), _dep=Depends(_shared.deps)):
    """【测试连接】：用当前（或表单里的）配置真发一次极短请求，返回耗时 + 回复。"""
    cur, prov = _resolve_provider(_dep, _dep._s((payload or {}).get("provider_id")))
    if prov is None:
        return {"ok": False, "error": "没有这个服务商：" + _dep._s(payload.get("provider_id"))}
    model = _dep._s(payload.get("model")).strip() or _dep._s(cur.get("active_model"))
    eff = _dep._s(payload.get("reasoning_effort", cur.get("reasoning_effort"))).strip().lower()
    if eff not in _dep.REASONING_EFFORTS:
        raise HTTPException(400, "reasoning_effort 只能是 "
                            + " / ".join(x or "不声明" for x in _dep.REASONING_EFFORTS))
    if not model:
        return {"ok": False, "error": "还没选模型"}
    base = _dep._s(prov.get("base_url")).rstrip("/")
    key = _dep._s(prov.get("api_key"))
    if not base:
        return {"ok": False, "error": "这个服务商还没填 API 地址"}
    # 🔴 2026-10-18：挡位按模型族归一 —— 与主链路 llm/brain._chat 同一条规则。
    #   实战：aistudio-cl 的 ais-* 只认 high/low/medium/minimal/none，全局挡位 max 直接 400
    #   「Invalid reasoning_effort: max」—— 这里不归一的话「测试连接」永远报错，
    #   用户会以为模型不能用（其实主链路已经会自动改 high）。
    eff_sent = eff
    if eff:
        try:
            from llm.brain import effort_for_model
            eff_sent = effort_for_model(base, model, eff)
        except Exception:                                     # noqa: BLE001 - 归一失败照旧发原值
            eff_sent = eff
    temp = min(2.0, max(0.0, _dep._as_float(payload.get("temperature", cur["temperature"]),
                                       cur["temperature"], 0.0)))
    # max_tokens 别太小：推理型模型会把预算全花在思考上，content 就是空的。

    #   · deepseek-v4.1-flash + high：24 个 token 全被 reasoning 吃掉；
    #   · ais-gemini-3.8-flash + high：说一句「收到」就用了 118 reasoning + 1 正文
    #     —— 128 预算是「险过」（total=126/128），换句话就可能空正文。
    # 所以这里给 512：思考型模型也有余量，钱可以忽略（一次几百 token）。
    body = {
        "model": model, "temperature": temp, "max_tokens": 512,
        "messages": [{"role": "user", "content": "只回两个字：收到"}],
    }
    if eff_sent:
        body["reasoning_effort"] = eff_sent   # "" = 不声明该参数（传 off 服务端会 400）
    headers = {"Authorization": "Bearer " + key} if key else {}
    t0 = time.time()
    try:
        with _egress.sync_client(base + "/chat/completions",
                                 timeout=_dep.TEST_TIMEOUT_SEC) as cli:
            r = cli.post(base + "/chat/completions", json=body, headers=headers)
        ms = int((time.time() - t0) * 1000)
        if r.status_code != 200:
            return {"ok": False, "ms": ms, "model": model, "reasoning_effort": eff_sent,
                    "reasoning_effort_requested": eff,
                    "error": "HTTP %d：%s" % (r.status_code, r.text[:300])}
        data = r.json()
        reply, thinking = "", ""
        try:
            msg = data["choices"][0]["message"] or {}
            reply = _dep._s(msg.get("content"))
            thinking = _dep._s(msg.get("reasoning_content") or msg.get("reasoning"))
        except Exception:  # noqa: BLE001
            reply = ""
        return {"ok": True, "ms": ms, "model": model, "reasoning_effort": eff_sent,
                "reasoning_effort_requested": eff,
                "reply": reply[:500], "thinking": thinking[:300],
                "usage": (data.get("usage") or {})}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "ms": int((time.time() - t0) * 1000), "model": model,
                "reasoning_effort": eff_sent, "reasoning_effort_requested": eff,
                "error": "%s：%s" % (type(e).__name__, e)}
