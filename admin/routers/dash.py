# -*- coding: utf-8 -*-
"""routers/dash.py —— 仪表盘**总览聚合**（首页唯一接口，2026-12-07）

为什么要有它：首页原来为了凑一屏要打 /api/usage + /api/usage/detail + /api/messages +
/api/groups 四五个接口，每 60 秒一轮。这里合并成一条**只读**的 /api/dash/overview，
字段契约见 .scratch/dash-overview-contract.md（前端按那份渲染）。

纪律（和契约一一对应，别在这里「顺手」加东西）：
  · 本文件**不写 SQL** —— 全部走 storage/store.py 新加的聚合方法，router 只做装配；
  · 不做成本估算（项目没有单价数据）；cost_per_reply 只是「每次回复平均多少 token」；
  · **读不到给 null，不许给 0**（项目铁律）：所以每个 store 调用各自 try，
    失败的那块给 None，而不是假装「今天是 0」；
  · 时区一律**本地自然日**（_dep._today_start_ts()），与 /api/usage 完全一致。
"""

import time

from fastapi import APIRouter, Depends, HTTPException, Query

from admin.routers import _shared

router = APIRouter()

#: 首页「今日带」要单独点名的 kind（各给一个 *_calls 计数）。
_CALLS_KINDS = ("reply", "toolplan", "kbplan", "summary", "digest")


def _opt_int(v):
    """可空的整数：None 原样是 None（读不到不许变成 0）。"""
    return None if v is None else int(v)


def _opt_num(v):
    """可空的比例/成本：None 原样是 None，其余保留 1 位小数。"""
    return None if v is None else round(float(v), 1)


def _pcts(values):
    """一组 token 数 -> 合计**正好** 100.0 的占比（1 位小数，最大余数法）。

    各自 round 会让合计变成 99.9 / 100.1 —— 首页的占比条加起来不是 100% 就露馅了。
    分母为 0（今天没调用）-> 全 None：占比算不出来，不是 0。
    """
    total = sum(int(v or 0) for v in values)
    if total <= 0:
        return [None] * len(values)
    units = [int(round(int(v or 0) * 1000.0 / total)) for v in values]
    drift = 1000 - sum(units)
    if drift:
        units[max(range(len(values)), key=lambda i: int(values[i] or 0))] += drift
    return [round(u / 10.0, 1) for u in units]


def _per_reply(total_tokens, reply_calls):
    """每次回复平均烧多少 token。reply_calls=0 -> **None**（那段时间没回复过，不是 0）。"""
    calls = int(reply_calls or 0)
    return round(int(total_tokens or 0) / calls, 1) if calls else None


def _sum_rows(rows, key):
    return sum(int(r.get(key) or 0) for r in rows or [])


def _find_kind(rows, kind):
    """按 kind 取那一行（kind 是一次 GROUP BY 出来的，最多一行）；没有就 None。"""
    for r in rows or []:
        if str(r.get("kind") or "") == kind:
            return r
    return None


@router.get("/api/dash/overview")
def api_dash_overview(days: int = Query(7), _dep=Depends(_shared.deps)):
    """仪表盘总览（只读聚合）。days = 1..30（越界自动夹住，首页只有 7/14/30 三档）。

    一次给齐：今天 / 昨天同一时刻（同比）/ 响应耗时分布 / 滚动 24 小时 / 按天成本 /
    按 kind·model 的今日占比 / 今日群活跃。前端 60 秒节流自己控制，这里不做缓存。
    """
    days = _dep._as_int(days, 7, 1, 30)
    now = int(time.time())

    # store 还没有这套聚合 -> 明确说「不可用」（镜像 /api/usage），别让前端以为「今天全是 0」。
    need = ("usage_kind_span", "usage_stats_span", "usage_latency", "usage_hourly",
            "usage_daily_cost", "messages_activity", "usage_by_kind", "usage_by_model")
    missing = [n for n in need if not _dep._has(n)]
    if missing:
        return {"available": False,
                "hint": "store.py 还没有 %s（等落地）" % " / ".join(missing),
                "now_ts": now, "days": days, "today": None, "prev": None,
                "latency": None, "hourly": [], "daily": [], "by_kind": [],
                "by_model": [], "activity": None}

    def _call(name, *args):
        """调一个 store 聚合方法；**失败返回 None**（调用方据此给 null，而不是 0）。"""
        try:
            return _dep._call(_dep._fn(name), *args)
        except HTTPException as e:
            _dep.log.warning("dash/%s 失败：%s", name, e.detail)
            return None

    today_start = _dep._today_start_ts()
    prev_start = today_start - 86400
    prev_end = now - 86400          # 昨天此刻：两边**时长相同**，同比才有意义

    # ---------------- 今天 / 昨天 -------------
    kind_rows = _call("usage_kind_span", today_start)
    prev_kind = _call("usage_kind_span", prev_start, prev_end)
    prev_stats = _call("usage_stats_span", prev_start, prev_end)

    today = None
    if kind_rows is not None:
        reply_row = _find_kind(kind_rows, "reply") or {}
        today = {
            "since_ts": today_start,
            "requests": _sum_rows(kind_rows, "requests"),
            "prompt_tokens": _sum_rows(kind_rows, "prompt_tokens"),
            "completion_tokens": _sum_rows(kind_rows, "completion_tokens"),
            "total_tokens": _sum_rows(kind_rows, "total_tokens"),
            "ok_requests": _sum_rows(kind_rows, "ok_requests"),
            "fail_requests": _sum_rows(kind_rows, "fail_requests"),
            # 失败的调用也真花了钱：这两项单独给（首页异常条要拿它算失败率/失败花费）
            "fail_total_tokens": _sum_rows(kind_rows, "fail_total_tokens"),
            # 「花了多少 token 不知道」的次数（超时/连不上没有 resp）—— 不能混进 0 里
            "unknown_requests": _sum_rows(kind_rows, "unknown_requests"),
            # kind=reply 的输入/输出分开：首页要显示「问 / 答」各自多少 token
            "reply_prompt_tokens": int(reply_row.get("prompt_tokens") or 0),
            "reply_completion_tokens": int(reply_row.get("completion_tokens") or 0),
        }
        for k in _CALLS_KINDS:
            today[k + "_calls"] = int((_find_kind(kind_rows, k) or {}).get("requests") or 0)
        today["cost_per_reply"] = _per_reply(today["total_tokens"], today["reply_calls"])

    prev = None
    if prev_stats is not None and prev_kind is not None:
        prev_reply_calls = int((_find_kind(prev_kind, "reply") or {}).get("requests") or 0)
        prev_total = int(prev_stats.get("total_tokens") or 0)
        prev = {"requests": int(prev_stats.get("requests") or 0),
                "total_tokens": prev_total,
                "reply_calls": prev_reply_calls,
                "fail_requests": _sum_rows(prev_kind, "fail_requests"),
                "cost_per_reply": _per_reply(prev_total, prev_reply_calls)}

    # ---------------- 响应耗时（近 24 小时滚动，不是自然日）----------------
    raw_lat = _call("usage_latency", now - 86400)
    latency = None
    if raw_lat is not None:
        latency = {
            "n": int(raw_lat.get("n") or 0),
            "avg_ms": _opt_int(raw_lat.get("avg_ms")),
            "p50_ms": _opt_int(raw_lat.get("p50_ms")),
            "p90_ms": _opt_int(raw_lat.get("p90_ms")),
            "max_ms": _opt_int(raw_lat.get("max_ms")),
            "buckets": [{"key": str(b.get("key") or ""),
                         "label": str(b.get("label") or ""),
                         "n": int(b.get("n") or 0),
                         "pct": _opt_num(b.get("pct"))}
                        for b in (raw_lat.get("buckets") or [])],
            "slowest": [{"ts": int(r.get("ts") or 0), "ms": int(r.get("ms") or 0),
                         "model": str(r.get("model") or ""),
                         "request_id": str(r.get("request_id") or ""),
                         "speaker": str(r.get("speaker") or ""),
                         "group_id": str(r.get("group_id") or "")}
                        for r in (raw_lat.get("slowest") or [])],
        }

    # ---------------- 滚动 24 小时 / 按天 / 按 kind / 按 model ----------------
    hourly = [{"hour": int(r.get("hour") or 0), "hh": str(r.get("hh") or ""),
               "calls": int(r.get("calls") or 0),
               "replies": int(r.get("replies") or 0),
               "tokens": int(r.get("tokens") or 0)}
              for r in (_call("usage_hourly") or [])]

    daily = [{"date": str(r.get("date") or ""),
              "requests": int(r.get("requests") or 0),
              "total_tokens": int(r.get("total_tokens") or 0),
              "reply_calls": int(r.get("reply_calls") or 0),
              "cost_per_reply": _opt_num(r.get("cost_per_reply"))}
             for r in (_call("usage_daily_cost", days) or [])]

    # by_kind / by_model 复用既有冻结方法（usage_by_kind / usage_by_model），不另造 SQL。
    by_kind = [{"kind": str(r.get("kind") or "unknown"),
                "requests": int(r.get("requests") or 0),
                "total_tokens": int(r.get("total_tokens") or 0)}
               for r in (_call("usage_by_kind", today_start) or [])]
    kind_pcts = _pcts([x["total_tokens"] for x in by_kind])
    for i, x in enumerate(by_kind):
        x["pct"] = kind_pcts[i]

    by_model = [{"model": str(r.get("model") or ""),    # 老记录是空串 -> 页面显示「—」，不硬造
                 "requests": int(r.get("requests") or 0),
                 "total_tokens": int(r.get("total_tokens") or 0),
                 "fail_requests": int(r.get("fail_requests") or 0)}
                for r in (_call("usage_by_model", today_start) or [])]
    model_pcts = _pcts([x["total_tokens"] for x in by_model])
    for i, x in enumerate(by_model):
        x["pct"] = model_pcts[i]

    # ---------------- 群活跃（label 用实时群名合并）----------------
    raw_act = _call("messages_activity", today_start)
    activity = None
    if raw_act is not None:
        labels = {}
        try:
            # 实时群名（微信里改过名也立刻反映）；配置里的 label 只是回退，见 _bot_groups 的说明
            for g in _dep._bot_groups(_dep.cfg) or []:
                gid = str(g.get("id") or "").strip()
                if gid:
                    labels[gid] = str(g.get("label") or "").strip()
        except Exception as e:                       # noqa: BLE001 - 群名解析失败不许拖垮首页
            _dep.log.warning("dash/群名解析失败（回退 group_id）：%s: %s",
                             type(e).__name__, e)
        groups = []
        for g in raw_act.get("groups") or []:
            gid = str(g.get("group_id") or "")
            groups.append({
                "group_id": gid,
                # 库里存在、配置里没有的群 -> label 直接用 group_id（绝不显示空白）
                "label": labels.get(gid) or gid,
                "messages": int(g.get("messages") or 0),
                "own": int(g.get("own") or 0),
                "last_ts": int(g.get("last_ts") or 0),
                "last_text": str(g.get("last_text") or ""),    # 原样，**不截断**
                "last_speaker": str(g.get("last_speaker") or ""),
                "last_own": bool(g.get("last_own")),
            })
        activity = {"since_ts": today_start,
                    "last_msg_ts": _opt_int(raw_act.get("last_msg_ts")),
                    "last_own_ts": _opt_int(raw_act.get("last_own_ts")),
                    "messages": int(raw_act.get("messages") or 0),
                    "own": int(raw_act.get("own") or 0),
                    "other": int(raw_act.get("other") or 0),
                    "groups": groups}

    return {"available": True, "now_ts": now, "days": days,
            "today": today, "prev": prev, "latency": latency, "hourly": hourly,
            "daily": daily, "by_kind": by_kind, "by_model": by_model,
            "activity": activity}
