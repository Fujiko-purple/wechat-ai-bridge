# -*- coding: utf-8 -*-
"""routers/status.py —— status 域（P4-A：模块级路由 + Depends 依赖包）

路由是**模块级函数**，依赖由 _dep=Depends(_shared.deps) 注入（**每个 app 一份**，见 routers/_shared.py）。
⚠️ deps() 的 request 参数必须有 : Request 注解，否则 FastAPI 当查询参数用（422）。
⚠️ 注入参数名用 _dep：正文里叫 d 的局部变量很常见，会撞名。
"""

import logging
import os
import time

from fastapi import APIRouter, Depends, HTTPException, Query

from admin.routers import _shared
from app import group_names as _group_names
from app import readonly as _readonly

router = APIRouter()
log = logging.getLogger("webapp.status")


def _account_status_fields(app, cfg) -> dict:
    """只读/账号守卫字段（**每个请求现算**，不进 5 秒缓存）。

    口径与 bot.py 的启动守卫完全一致（app/readonly.py 单一实现）：
      · expected = app.state.account_id（BOT_USE_SELECTED=1 时由 check_account 写入）
      · 没走过守卫（默认启动）-> expected=""，按当前登录号/selected 现算，只做展示
      · 走过守卫且启动时没有账号 -> strict：后来补账号也不显示可发（发送闸同样拒绝）

    失败一律 fail closed：返回 readonly=true + status_error，绝不因为读不到 accounts
    就显示"可收发"。
    """
    boot_reason = str(getattr(app.state, "readonly_reason", "") or "")
    try:
        from admin.routers.accounts import _registry_path
        path = _registry_path(app, cfg)
        expected = str(getattr(app.state, "account_id", "") or "")
        guard = bool(getattr(app.state, "readonly_guard", False))
        st = _readonly.evaluate(path, expected_account=expected,
                                strict_expected=bool(guard and not expected))
        return {
            "login_state": str(st.get("login_state") or "locked"),
            # ⚠️ readonly 的语义是「本进程真的挂了只读闸」，不是「账号现在不能发」：
            #   不设 BOT_USE_SELECTED 时 bot 仍走旧 sender（没有只读闸），这里必须
            #   报 false —— 否则默认启动的页面会凭空多一个「只读（未登录）」，
            #   等于改了默认行为。login_state / account 仍然照实反映 accounts。
            "readonly": bool(guard and st.get("readonly")),
            "readonly_reason": (str(st.get("readonly_reason") or "") if guard else ""),
            "account": str(st.get("account") or ""),
            # 排障/前端提示用（不是判定依据）
            "login_account": str(st.get("login_account") or ""),
            "account_state": str(st.get("account_state") or ""),
            "boot_readonly_reason": boot_reason,
            # 前端开关：只有走过 BOT_USE_SELECTED 守卫的进程才认上面四个字段；
            # 默认模式（false）继续用 /api/accounts 的旧渲染，避免默认界面发生变化。
            "readonly_guard": guard,
        }
    except Exception as exc:                                  # noqa: BLE001
        log.warning("读取账号状态失败（/api/status 按只读返回）：%s: %s",
                    type(exc).__name__, exc)
        guard = bool(getattr(app.state, "readonly_guard", False))
        return {
            # 默认模式（没挂闸）读不到 accounts 也只报登录不可用，不谎报只读模式
            "login_state": "locked", "readonly": guard,
            "readonly_reason": "status_error" if guard else "", "account": "",
            "login_account": "", "account_state": "",
            "boot_readonly_reason": boot_reason,
            "readonly_guard": guard,
        }


def _reader_backend_info(app) -> dict:
    """当前读通道状态（**每个请求现算**：降级随时可能发生，不能吃 5 秒缓存）。

    优先 app.state.runtime.reader（热切后是新运行时），否则 app.state.reader
    （默认启动由 bot.py start_webapp(reader=wf) 写入）。
    """
    try:
        reader = None
        runtime = getattr(app.state, "runtime", None)
        if runtime is not None:
            reader = getattr(runtime, "reader", None)
        if reader is None:
            reader = getattr(app.state, "reader", None)
        from access.reader import reader_backend_status
        return reader_backend_status(reader)
    except Exception as exc:                                  # noqa: BLE001
        log.warning("读取读通道状态失败（按 alpha 展示）：%s: %s",
                    type(exc).__name__, exc)
        return {"backend": "alpha", "kind": "", "degraded": False,
                "note": "Alpha", "reason": "", "fallback_error": "",
                "data_dir": "", "keys_json": ""}


def _mark_health_reader(health, info) -> list:
    """健康卡里标注读通道（默认 alpha 不动；local/degraded 才改）。

    为什么不新加一行：健康卡是「服务连通性」表，Alpha 挂了那一行仍然该显示
    连不上；这里只把**名字**标注成已降级，再补 note，读者一眼能看出
    「读消息已由本地只读接手，不是没读」。
    """
    rows = [dict(h) if isinstance(h, dict) else h for h in (health or [])]
    backend = str((info or {}).get("backend") or "alpha")
    if backend not in ("local", "degraded"):
        return rows
    label = "已降级本地只读" if backend == "degraded" else "本地只读"
    marked = False
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "")
        if not marked and ("读取" in name or "WeFlow" in name):
            row["name"] = "%s（%s）" % (name, label)
            note = str(row.get("note") or "").strip()
            row["note"] = (note + " · " + label) if note else label
            marked = True
    if not marked:
        rows.insert(0, {"name": "读取通道（%s）" % label,
                        "target": str((info or {}).get("data_dir") or "本地只读"),
                        "host": "", "port": 0, "ok": True, "ms": None,
                        "note": label})
    return rows


def _apply_live_group_names(out: dict, dep) -> dict:

    rows = out.get("groups") or []
    alias_by_id = {dep._s(r.get("group_id")): dep._s(r.get("alias")) for r in rows}
    for r in out.get("messages_by_group") or []:
        gid = dep._s(r.get("group_id"))
        if gid not in alias_by_id:
            alias_by_id[gid] = dep._s(r.get("alias"))

    def _label(gid, old):
        gid = dep._s(gid)
        if not gid:
            return old
        return dep._group_name(gid, alias_by_id.get(gid, ""))

    if rows:
        out["groups"] = [{**r, "label": _label(r.get("group_id"), r.get("label"))}
                         for r in rows]
    mbg = out.get("messages_by_group")
    if mbg:
        out["messages_by_group"] = [{**r, "label": _label(r.get("group_id"), r.get("label"))}
                                    for r in mbg]
    gid = dep._s(out.get("group_id"))
    if gid:
        out["group_label"] = _label(gid, out.get("group_label"))
    return out


def _resolved_bot_name(app, cfg) -> str:

    from accounts import resolve_display_name
    acct = str(getattr(getattr(app, "state", None), "account_id", "") or "").strip()
    if not acct:
        acct = (os.environ.get("BOT_ACCOUNT") or "").strip()
    try:
        return resolve_display_name(acct, cfg)
    except Exception:                                            # noqa: BLE001 - 状态页不能因改名 500
        bot = (cfg or {}).get("bot") if isinstance(cfg, dict) else None
        return str((bot or {}).get("name") or "")


def _apply_reader_fields(out: dict, app) -> dict:
    """写 reader_backend / 健康卡标注，返回**新 dict**（不污染 5 秒响应缓存）。"""
    info = _reader_backend_info(app)
    backend = str(info.get("backend") or "alpha")
    data = dict(out)
    data["reader_backend"] = backend
    data["reader_backend_note"] = str(info.get("note") or {
        "local": "本地只读", "degraded": "已降级本地只读"}.get(backend, "Alpha"))
    data["reader_degraded"] = bool(info.get("degraded"))
    data["reader_fallback_reason"] = str(info.get("reason") or "")
    data["reader_fallback_error"] = str(info.get("fallback_error") or "")
    if backend in ("local", "degraded"):
        rows = _mark_health_reader(out.get("health"), info)
        data["health"] = rows
        data["health_total"] = len(rows)
        data["health_ok"] = sum(1 for h in rows
                                if isinstance(h, dict) and h.get("ok"))
    return data


def today_replies(gid: str, _dep):
    """今日回复数（机器人自己发的条数）。返回 (值, 来源说明)。"""
    since = _dep._today_start_ts()
    fn = getattr(_dep.store, "count_since", None)
    if callable(fn):
        for attempt in (lambda: fn(gid, since, True),
                        lambda: fn(group_id=gid, since_ts=since, is_own=True),
                        lambda: fn(gid, since)):
            try:
                return _dep._as_int(attempt(), 0), "exact"
            except TypeError:
                continue
            except Exception as e:  # noqa: BLE001
                _dep.log.warning("count_since 调用失败：%s", e)
                break
    # 兜底：扫最近的消息估算（store 没有时间过滤接口时）
    try:
        rows = _dep._call(_dep._fn("recent"), gid or _dep._bot_group_id(), 800) or []
    except HTTPException:
        return None, "unavailable"
    n = sum(1 for r in rows if bool(r.get("is_own")) and _dep._as_int(r.get("ts"), 0) >= since)
    return n, "recent"


@router.get("/api/status")
def api_status(fresh: int = Query(0), _dep=Depends(_shared.deps)):
    """机器人是否在跑 + 计数 + 今日回复 + 服务健康 + 累计 token + 看门狗状态。

    ?fresh=1 绕过缓存（用户点【刷新】、或写操作之后）。
    ⚠️ 看门狗状态也在里面 —— 缓存 5 秒不会影响"关页面停服"的判断：
       那个靠 POST /api/heartbeat 武装，跟这个 GET 无关。
    """
    hit, cached = _dep._resp_cache_get("status", _dep.STATUS_TTL_SEC, force=bool(fresh))
    if hit:
        # ⚠️ 命中缓存也要把**实时项**重算一遍（watchdog / logs / uptime / pid）——
        #    watchdog 关乎「关页面停服」，滞后 5 秒可能误事。

        #    所以缓存条目里 watchdog 未必是 None —— 真正靠的是这里每次重算（别删这几行）。
        out = dict(cached)
        # 账号/只读状态**每次现算**：boot 时 check_account 才写 app.state，
        # 早于它的缓存条目不能把「只读（未登录）」盖成旧值。
        out.update(_account_status_fields(_dep.app, _dep.cfg))
        out = _apply_reader_fields(out, _dep.app)   # 读通道降级态每次现算
        # 群名 / 版本号同样**不进缓存**（缓存只缓存贵查询；见下面非缓存分支的注释）
        out = _apply_live_group_names(out, _dep)
        out["group_names_version"] = _group_names.get_version()
        out["watchdog"] = _dep.wd.status()
        out["logs"] = _dep.get_log_buffer().stats()
        _up = time.time() - _dep._START_TS
        out["uptime_sec"] = int(_up)
        out["uptime_text"] = _dep._dur_text(_up)
        out["pid"] = os.getpid()
        return out
    gid = _dep._bot_group_id()
    msgs_total = group_msgs = None
    try:
        msgs_total = _dep._call(_dep._fn("count"), None)
        if gid:
            group_msgs = _dep._call(_dep._fn("count"), gid)
    except HTTPException as e:
        _dep.log.warning("统计消息数失败：%s", e.detail)

    kb_total = kb_enabled = None
    persona_len = None
    if _dep._has("kb_list"):
        rows = _dep._kb_all(_dep.store, _dep.cfg)
        kb_total = len(rows)
        kb_enabled = sum(1 for r in rows if r.get("enabled", 1))
    try:
        # 🔴 2026-10-01：人设唯一来源是 data/persona.md（不再是 kv）—— 状态页要跟它一致
        from prompts import persona_store
        persona_len = len(persona_store.read_live().strip())
    except HTTPException:
        pass

    # 今日回复数：多群下按"所有群"统计（count_since(group_id=None)）
    today, today_src = today_replies(None, _dep)

    msgs_by_group = []
    for grp in _dep._bot_groups(_dep.cfg):
        n = None
        if _dep._has("count"):
            try:
                n = _dep._call(_dep._fn("count"), grp["id"])
            except HTTPException:
                pass
        # alias 是配置里手写的别名（兜底用）：实时重算 label 时不再回查注册表
        msgs_by_group.append({"group_id": grp["id"], "label": grp["label"],
                              "alias": grp.get("alias") or "",
                              "sandbox": grp["sandbox"], "messages": n})

    usage_all = _dep._usage_stats(_dep.store, None)
    usage_today = _dep._usage_stats(_dep.store, _dep._today_start_ts())
    health = _dep._health(_dep.cfg)
    up = time.time() - _dep._START_TS

    out = {
        # webapp 就跑在 bot.py 的进程里：页面能打开 == 机器人活着
        "running": True,
        "pid": os.getpid(),
        "started_at": int(_dep._START_TS),
        "uptime_sec": int(up),
        "uptime_text": _dep._dur_text(up),
        # 🔴 任务 B：bot_name 走 accounts.resolve_display_name（display_name > config > id）。
        # 以前这里直接读 config.bot.name -> 改了 accounts.json 的显示名，页头/表情库块名不变。
        "bot_name": _resolved_bot_name(_dep.app, _dep.cfg),
        # 触发名（微信里 @ 的那个名字）来自 config.bot.name + name_aliases，**不是**账号
        # 显示名。前端「怎么触发」的示例文案用它，才不会在改名后教错命令。
        "bot_trigger_name": _dep._s(_dep._cfg_get(_dep.cfg, "bot", "name", default="")),
        "name_aliases": [_dep._s(x) for x in (_dep._cfg_get(_dep.cfg, "bot", "name_aliases", default=[]) or [])],
        "group_id": gid,
        "group_label": next((g["label"] for g in _dep._bot_groups(_dep.cfg) if g["id"] == gid), gid),

        #    但它只是砂箱，不该当主群 —— 网页的群选择器默认选主群，

        "groups": [{"group_id": g["id"], "label": g["label"],
                    "alias": g.get("alias") or "", "sandbox": g["sandbox"],
                    "is_main": g["id"] == _dep._main_gid(_dep.cfg, gid)}
                   for g in _dep._bot_groups(_dep.cfg)],
        # 生效中的模型/接口：网页「模型」tab 存过就以 ai_settings.json 为准
        # （bot.py 也优先读它）—— 否则用户在网页上换了模型，仪表盘还显示旧名字。
        "model": _dep._ai_effective(_dep.cfg)[0],
        "model_config": _dep._s(_dep._cfg_get(_dep.cfg, "ai", "model", default="")),
        "model_source": _dep._ai_effective(_dep.cfg)[2],
        "reasoning_effort": _dep._ai_effective(_dep.cfg)[3],
        "ai_base_url": _dep._ai_effective(_dep.cfg)[1],
        "sender_mode": _dep._s(_dep._cfg_get(_dep.cfg, "sender", "mode", default="")),
        "messages_total": msgs_total,
        "messages_group": group_msgs,
        "messages_by_group": msgs_by_group,
        "kb_total": kb_total,
        "kb_enabled": kb_enabled,
        "persona_len": persona_len,
        "today_replies": today,
        "today_replies_source": today_src,
        "today_replies_note": ("精确" if today_src == "exact"
                               else ("" if today_src == "recent" else "不可用")),
        "health": health,
        "health_ok": sum(1 for h in health if h.get("ok")),
        "health_total": len(health),
        "usage": usage_all,
        "usage_today": usage_today,
        "usage_available": usage_all is not None,
        # ⚠️ watchdog / logs / uptime 这几项**不进缓存**（下面每次实时覆盖）：
        #    看门狗状态关乎"关页面停服"，滞后 5 秒可能误事。
        "watchdog": None,
        "logs": None,
        "web": {"host": _dep.app.state.host, "port": _dep.app.state.port},
    }
    out.update(_account_status_fields(_dep.app, _dep.cfg))
    _dep._resp_cache_put("status", out)          # 只缓存"算起来贵"的那部分
    out = _apply_reader_fields(out, _dep.app)    # 实时：读通道降级态 + 健康卡标注
    # 🔴 任务 C：群名 / 群名版本号都**不进缓存**（每次实时）。
    #    · label 实时重算：群改名后状态页/首页立刻看到新名（缓存只缓存贵查询）；
    #    · 版本号给前端：发现变了就用 ?fresh=1 重拉 /api/groups（它有 10 秒缓存）。
    out = _apply_live_group_names(out, _dep)
    out["group_names_version"] = _group_names.get_version()
    out["watchdog"] = _dep.wd.status()           # 每次实时
    out["logs"] = _dep.get_log_buffer().stats()
    up = time.time() - _dep._START_TS
    out["uptime_sec"] = int(up)
    out["uptime_text"] = _dep._dur_text(up)
    out["pid"] = os.getpid()
    return out
