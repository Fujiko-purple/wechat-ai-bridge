# -*- coding: utf-8 -*-


import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from legacy_paths import LEGACY_ROOT

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse

from admin.routers import _shared

router = APIRouter()
_shared_deps = _shared.deps


def _deps(request: Request):
    """本域自己的依赖入口（多一步：把 data/features.json 里存的开关合并进 cfg）。

    ⚠️ request 必须有 : Request 注解（口径同 _shared.deps）—— 否则 FastAPI 会把它当查询参数（422）。
    ⚠️ 只包本域：不改 _shared.deps（别的域不受影响，也不会拿到 features 的副作用）。
    """
    dep = _shared_deps(request)
    try:
        _apply_saved(dep)
    except Exception as e:                                     # noqa: BLE001
        dep.log.warning("合并 features 开关存档失败（忽略，用 cfg 现状）：%s", e)
    return dep

HIST_KEEP = 20                      # features/blackjack 的历史窗口（只给页面口径用，不依赖它必须等于 20）
ACT = "@我 要牌 / @我 停牌"
_RESULT_LABEL = {"win": "赢", "lose": "输", "bust": "爆牌", "push": "平局"}
_SUIT_GLYPH = {"S": "♠", "H": "♥", "D": "♦", "C": "♣"}
_TEN_RANKS = ("10", "J", "Q", "K")
_KINDS = ("g", "d", "hist", "w")

USE_KEY = "feat:use"                # features/host.py 写的新计数键（**一个键**，滚动窗口）
USE_PREFIX = "feat:use:"          # 老计数键（每群每天一个键）：**只读兼容**，不再写、也不双写
FUN_PREFIX = "fun:"               # features/tarot 的键：fun:<kind>:<群ID>:<人>
USE_DAYS = 7                      # 页面上的「近 7 天」
USE_KEEP_DAYS = 30                # 逐日表的窗口 = 只留最近 30 天（与 features/host.py::USE_KEEP_DAYS 对齐）

#: features/tarot 的 kind -> 中文（页面标签；权威定义在 features/tarot/commands.py 的 KIND_LABEL）
FUN_KIND_LABEL = {"tarot": "抽塔罗", "fortune": "看运势", "checkin": "签到"}

#: 页面上的 4 个开关。
#: ⚠️ 塔罗 / 运势 / 签到是**同一个 feature**（features/tarot/），所以用 "tarot:<kind>"
#:    精确到子命令 —— features/host.py 的 off_keys/is_off 认这种 key（两边口径有回归钉住）。
SWITCHES = (
    {"key": "blackjack", "label": "21点", "keys": ["blackjack"],
     "desc": "开一局 / 要牌 / 停牌 / 战绩 / 只读建议"},
    {"key": "tarot", "label": "塔罗 + 运势", "keys": ["tarot:tarot", "tarot:fortune"],
     "desc": "抽塔罗 / 看今日运势（每人每天一次）"},
    {"key": "checkin", "label": "签到", "keys": ["tarot:checkin"],
     "desc": "每日签到 / 连续天数"},
    {"key": "dice", "label": "掷骰子", "keys": ["dice"],
     "desc": "d20 / 3d6 之类的骰子，纯本地随机"},
)
SWITCH_BY_KEY = {s["key"]: s for s in SWITCHES}

#: 按群开关（第三个维度，2026-10-02 追加）：**kv 一个键**，JSON。
#: 结构 {"mode","allow","deny","new_default"} —— 判定见 _groups_allowed()。
#: 🔴 不写 config.yaml、代码里也没有"名单常量"；下面 DEFAULT_GROUPS 只是**读不到配置时的出厂默认**
#:    （所以默认值不落盘、不参与时序 —— 面板一保存才写进 kv）。
GROUPS_KEY = "feat:groups"

#: 出厂默认（**必须与 features/host.py::DEFAULT_GROUPS 一致**；回归 test_game_panel.py 有对拍断言）
DEFAULT_GROUPS = {"mode": "allowlist", "allow": [],
                  "deny": [], "new_default": False}

#: 按群的功能开关（第二级，2026-10-02 第四件事）：**kv 一个键**，JSON。
#: 结构 {"<群ID>": {"blackjack": true, "tarot": false, "checkin": true, "dice": false}}
#:   · key 就是页面上那 4 个开关（SWITCHES 的 key），管哪几个 off 键见每个开关的 keys；
#:   · 值必须是 bool；坏值 / 不认识的 key 一律**当没写过**（回落全局兜底，别把坏配置当"关"）；
#:   · **没写过的群 / 功能 -> 回落全局兜底**（cfg 的 features.disabled / features.per + 存档）。
#: 🔴 只在**带 group_id** 的请求里用它；不带 group_id 的老写法还是那套全局写口（向后兼容）。
PER_KEY = "feat:per"

#: mode -> 没显式写 new_default 时的默认（白名单 = 新群默认关；黑名单 = 新群默认开）
GROUP_MODE_ND = {"allowlist": False, "denylist": True}

#: 页面上那两个口径（切 mode 时面板会顺手把「新群默认」改成该口径的常规值，可再手动改）
GROUP_MODES = (
    {"key": "allowlist", "label": "白名单", "nd": False,
     "desc": "只有名单里标「开」的群能玩；没列到的群看「以后新加的群默认」"},
    {"key": "denylist", "label": "黑名单", "nd": True,
     "desc": "名单里标「关」的群不能玩，别的群都能玩；没列到的群看「以后新加的群默认」"},
)
GROUP_MODE_SET = {m["key"]: m for m in GROUP_MODES}


# ================================================================ 小工具（纯函数）

def _d(v) -> dict:
    return v if isinstance(v, dict) else {}


def _cards(v) -> list:
    return [str(x) for x in v] if isinstance(v, (list, tuple)) else []


def _now() -> float:
    return time.time()


def _day_str(ts) -> str:
    """本地 YYYY-MM-DD（与 commands.day_str 同口径；只为判断"这份当天计数是不是今天的"）。"""
    return datetime.fromtimestamp(float(ts)).date().isoformat()


def _week_str(ts) -> str:
    """本地 ISO 周，例 2026-W40（与 commands.week_str 同口径；只为判断战绩是不是本周的）。"""
    y, w, _ = datetime.fromtimestamp(float(ts)).isocalendar()
    return "%04d-W%02d" % (int(y), int(w))


def _parse(raw, default):
    """kv 里的 JSON 字符串 -> 对象；空串/None/"None"/坏 JSON 一律当"没有这个键"。"""
    s = raw if isinstance(raw, str) else ("" if raw is None else str(raw))
    s = s.strip()
    if not s or s == "None":
        return default
    try:
        v = json.loads(s)
    except (TypeError, ValueError):
        return default
    return default if v is None else v


def _card_value(card):
    """(点数, 是不是 A)。J/Q/K/10 都算 10，A 先算 11（口径同 commands.card_value）。"""
    rank = str(card)[1:]
    if rank == "A":
        return 11, True
    if rank in _TEN_RANKS:
        return 10, False
    try:
        return int(rank), False
    except (TypeError, ValueError):
        return 0, False


def _hand_value(cards):
    """(best, soft) —— **显示用**，照 commands.hand_value 的口径：A 先算 1，能升就升。

    ⚠️ 这里**不是**规则内核（判分/黑杰克/庄家补牌都在 features/blackjack）；
       唯一目的是让页面上能显示"♠A ♥9 = 20 点（软）"。
    """
    total, aces = 0, 0
    for c in _cards(cards):
        v, is_ace = _card_value(c)
        if is_ace:
            total += 1
            aces += 1
        else:
            total += v
    soft = False
    while aces > 0 and total + 10 <= 21:
        total += 10
        aces -= 1
        soft = True
    return total, soft


def _glyph(card) -> str:
    c = str(card)
    return _SUIT_GLYPH.get(c[:1], "?") + c[1:]


def _fmt_cards(cards) -> str:
    cs = _cards(cards)
    return " ".join(_glyph(c) for c in cs)


def _hand_text(cards) -> str:
    """`♠A ♥9 = 20 点（软）` —— 与 commands.hand_label 同形（页面直接用）。"""
    cs = _cards(cards)
    if not cs:
        return "（空手）"
    v, soft = _hand_value(cs)
    tag = "（爆）" if v > 21 else ("（软）" if soft else "")
    return "%s = %d 点%s" % (_fmt_cards(cs), v, tag)


# ================================================================ 读 kv（只读）

def _kv_rows(dep, prefix):
    """一次 kv_list 拿前缀下全部键；返回 {key: value}；store 没有 kv_list 时返回 None（走 kv_get 兜底）。"""
    if not dep._has("kv_list"):
        return None
    try:
        rows = dep._call(dep._fn("kv_list"), prefix) or []
    except HTTPException as e:
        dep.log.warning("kv_list(%s) 失败：%s", prefix, e.detail)
        return None
    out = {}
    for r in rows:
        if isinstance(r, dict) and r.get("key"):
            out[str(r["key"])] = r.get("value")
    return out


def _kv_json(dep, key, default):
    """读一个键并解析 JSON（store 没有 kv_get / 读失败 -> default，页面降级成空态而不是 500）。"""
    if not dep._has("kv_get"):
        return default
    try:
        raw = dep._call(dep._fn("kv_get"), key, "")
    except HTTPException as e:
        dep.log.warning("kv_get(%s) 失败：%s", key, e.detail)
        return default
    return _parse(raw, default)


def _scope_ids(dep):

    try:
        scope = dep._group_scope(dep.cfg)
    except Exception as e:                      # noqa: BLE001 - 群范围坏了也要能开页面
        dep.log.warning("解析当前账号群范围失败（本页退回旧行为）：%s: %s",
                        type(e).__name__, e)
        return None
    if not scope.get("scoped"):
        return None
    return set(scope.get("ids") or [])


def _in_scope(dep, gid) -> bool:
    """这个群在**当前账号**的群里吗（没有账号上下文 -> 不做限制，旧行为）。"""
    ids = _scope_ids(dep)
    return True if ids is None else (_txt(gid) in ids)


def _scoped_map(dep, mapping):
    """按当前账号的群过滤一个 {群ID: ...} 映射（没有账号上下文 -> 原样返回）。"""
    ids = _scope_ids(dep)
    if ids is None:
        return mapping
    return {k: v for k, v in (mapping or {}).items() if _txt(k) in ids}


def _known_ids(dep) -> list:
    """当前账号已知的群（**复用现成的**：routers/groups.py 用的同一套 helper）。"""
    out = []
    try:
        for g in dep._known_groups(dep.store, dep.cfg) or []:
            g = dep._s(g)
            if g and g not in out:
                out.append(g)
    except Exception as e:                      # noqa: BLE001 - 列群失败也要给页面一个空态
        dep.log.warning("列已知群失败（忽略）：%s", e)
    return out


def _label(dep, gid, conf) -> str:

    meta = next((x for x in conf if _d(x).get("id") == gid), None)
    alias = dep._s(_d(meta).get("alias") or _d(meta).get("label")) if meta else ""
    if not alias:
        alias = dep._s(dep._cfg_get(dep.cfg, "web", "group_names", gid, default=""))
    return dep._group_name(gid, alias)


def _scan(dep) -> dict:
    """所有 bj: 键 -> {gid: {"g":.., "d":.., "hist":.., "w":..}}。

    优先一次 kv_list("bj:")（1 次查询拿全）；
    kv_list 不可用（老 store / 测试桩）时按已知群逐个 kv_get 兜底 —— 两条路返回同一个形状。
    """
    snap = {}
    rows = _kv_rows(dep, "bj:")
    if rows is not None:
        for key, raw in rows.items():
            parts = str(key).split(":", 2)
            if len(parts) != 3 or parts[0] != "bj" or parts[2] == "":
                continue
            kind, gid = parts[1], parts[2]
            if kind not in _KINDS:
                continue
            e = snap.setdefault(gid, {})
            e[kind] = _parse(raw, None if kind == "g" else ({}, [], {}))
        return snap
    for gid in _known_ids(dep):
        snap[gid] = {"g": _kv_json(dep, "bj:g:" + gid, None),
                     "d": _kv_json(dep, "bj:d:" + gid, {}),
                     "hist": _kv_json(dep, "bj:hist:" + gid, []),
                     "w": _kv_json(dep, "bj:w:" + gid, {})}
    return snap


def _all_ids(dep, *snaps) -> list:

    out = []
    for snap in snaps:
        for gid in (snap or {}).keys():
            if gid and gid not in out:
                out.append(gid)
    for gid in _known_ids(dep):
        if gid and gid not in out:
            out.append(gid)
    ids = _scope_ids(dep)
    if ids is not None:
        out = [gid for gid in out if gid in ids]
    return out


def _usage_cutoff(day) -> str:
    """滚动窗口**最早那一天**（含）：day - (USE_KEEP_DAYS-1) 天；解析不了 -> ""（= 没有窗口）。"""
    try:
        d = datetime.strptime(_txt(day), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return ""
    return (d - timedelta(days=USE_KEEP_DAYS - 1)).isoformat()


def _usage_in_window(day, anchor) -> bool:
    """这个日期在「最近 USE_KEEP_DAYS 天」窗口里吗（含 anchor 当天）—— 合并老键时用它筛。"""
    cut, d = _usage_cutoff(anchor), _txt(day)
    return bool(cut) and cut <= d <= _txt(anchor)


def _usage_add(out, gid, day, counts) -> None:
    """把一个日期桶并进 out[群][日期]（脏值跳过；同名累加）。"""
    if not gid or not day or not isinstance(counts, dict):
        return
    bucket = out.setdefault(str(gid), {}).setdefault(str(day), {})
    for name, n in counts.items():
        try:
            bucket[str(name)] = bucket.get(str(name), 0) + int(n or 0)
        except (TypeError, ValueError):
            continue


def _scan_usage(dep, now=0.0) -> dict:
    """使用计数 -> {gid: {date: {名字: 次数}}}（**新键 + 老键合并**，只取最近 30 天）。

    🔴 新格式：kv 的 **一个键** feat:use = {"<群ID>": {"<日期>": {名字: n, "sum": n}}}
       （features/host.py::bump_usage 写；只留最近 USE_KEEP_DAYS 天，键数恒为 1）。
    🔴 老格式 feat:use:<群ID>:<日期>（**每群每天一个键**）**不删、也不双写**：kv 没有删除接口，
       那些行删不掉 —— 所以在**读**的时候把 30 天内的老键合并进来，页面数字一点都不丢。
    ⚠️ 值与名字都当脏数据看：坏 JSON / 非数字一律跳过，绝不让页面 500。
    ⚠️ kv_list 不可用（老 store / 测试桩）时至少把新键那一个读出来（它才是现在的写法）。
    """
    out = {}
    anchor = _day_str(now or _now())
    rows = _kv_rows(dep, USE_KEY)       # 一次 kv_list("feat:use") 同时拿到新键与老键（老键 = 新键 + ":"）
    if rows is None:
        rows = {USE_KEY: _kv_raw(dep, USE_KEY)}
    for key, raw in rows.items():
        key = str(key)
        if key == USE_KEY:
            data = _parse(raw, {})
            if not isinstance(data, dict):
                continue
            for gid, days in data.items():
                for day, counts in _d(days).items():
                    if _usage_in_window(day, anchor):
                        _usage_add(out, gid, day, counts)
            continue
        if not key.startswith(USE_PREFIX):
            continue
        parts = key.split(":", 3)
        if len(parts) != 4 or parts[0] != "feat" or parts[1] != "use" or not parts[2] or not parts[3]:
            continue
        if _usage_in_window(parts[3], anchor):
            _usage_add(out, parts[2], parts[3], _parse(raw, {}))
    return out


def _merge_usage(all_usage) -> dict:
    """{gid: {date: {名字: n}}} -> {date: {名字: n}}（全群合计，给页面顶部用）。"""
    out = {}
    for days in _d(all_usage).values():
        for day, counts in _d(days).items():
            cur = out.setdefault(str(day), {})
            for name, n in _d(counts).items():
                try:
                    cur[str(name)] = cur.get(str(name), 0) + int(n or 0)
                except (TypeError, ValueError):
                    continue
    return out


def _scan_fun(dep) -> dict:
    """fun: 前缀 -> {gid: {kind: {人: 原始值}}}。

    🔴 键格式的权威说明在 features/tarot/__init__.py:11-13（照它解析，别猜）：
        fun:tarot:<群ID>:<人>       = 'YYYY-MM-DD'   今天抽过没
        fun:fortune:<群ID>:<人>     = 'YYYY-MM-DD'   今天看过运势没
        fun:checkin:<群ID>:<人>     = 'YYYY-MM-DD'   今天签到没
        fun:streak:<群ID>:<人>      = 字符串整数     连续签到天数
        fun:lastcheckin:<群ID>:<人> = 'YYYY-MM-DD'   上次签到日期
    ⚠️ split(":", 3)：群 ID 不含冒号（...@chatroom），**人名里可以有冒号** -> 剩下的整段都算人名。
    """
    out = {}
    rows = _kv_rows(dep, FUN_PREFIX)
    if rows is None:
        return out
    for key, raw in rows.items():
        parts = str(key).split(":", 3)
        if len(parts) != 4 or parts[0] != "fun" or not parts[2] or not parts[3]:
            continue
        kind = parts[1]
        if kind not in ("tarot", "fortune", "checkin", "streak", "lastcheckin"):
            continue
        out.setdefault(parts[2], {}).setdefault(kind, {})[parts[3]] = raw
    return out


# ================================================================ 按功能开关（2026-10-02 追加）
# 页面上 4 个开关；真正"关掉"要写进 cfg["features"]（features/host.py 读它决定跳过谁）：
#     features.disabled = ["dice", "tarot:checkin"]      # 列表
#     features.per      = {"dice": false, ...}           # 映射（两种写法 host 都认）
# ⚠️ 本文件**不 import features.***（那层必须能整块删掉）—— 所以这里自己解析一遍，
#    口径与 features/host.py::off_keys 一致；回归 test_game_panel.py 有"两边一致"的断言。
# 🔴 改的是**同一个 cfg dict**（webapp 与 bot 同进程、同一份 CFG）-> 免重启立即生效；
#    同时落盘 data/features.json（重启后由本域的 _deps 合并回 cfg）。

def _off_from(sec) -> set:
    """features 段 -> 被关掉的 key 集合（口径同 features/host.py::off_keys）。坏配置当没关。"""
    out = set()
    if not isinstance(sec, dict):
        return out
    raw = sec.get("disabled")
    if isinstance(raw, (list, tuple, set)):
        for x in raw:
            s = str(x or "").strip()
            if s:
                out.add(s)
    per = sec.get("per")
    if isinstance(per, dict):
        for k, v in per.items():
            k = str(k or "").strip()
            if not k:
                continue
            if v is False:
                out.add(k)
            elif isinstance(v, dict):
                for k2, v2 in v.items():
                    if v2 is False:
                        out.add(k + ":" + str(k2 or "").strip())
    return out


def _features_path(dep):
    """开关存档路径：web.features_file 可覆盖（测试用临时目录），默认 <项目>/data/features.json。"""
    custom = dep._s(dep._cfg_get(dep.cfg, "web", "features_file", default=""))
    if custom:
        return Path(custom)
    return Path(str(dep.BASE_DIR)) / "data" / "features.json"


def _saved_off(dep) -> set:
    """data/features.json 里存的 off（文件不在 / 坏了 -> 空集，**绝不让页面 500**）。"""
    try:
        p = _features_path(dep)
        if not p.is_file():
            return set()
        data = json.loads(p.read_text(encoding="utf-8"))
        raw = data.get("off") if isinstance(data, dict) else None
        if not isinstance(raw, (list, tuple)):
            return set()
        return {str(x).strip() for x in raw if str(x or "").strip()}
    except Exception as e:                                     # noqa: BLE001
        dep.log.warning("读 features 开关存档失败（忽略，按 cfg 现状）：%s", e)
        return set()


def _apply_saved(dep) -> None:
    """把存档**合并**进 cfg["features"]["disabled"]（幂等）—— 同进程的 bot 下一句就看得到。

    · 只加不减：config.yaml 里手写的禁用项不会被抹掉；
    · cfg 不是 dict（测试传 None）-> 静默跳过（页面照样能看状态）。
    """
    saved = _saved_off(dep)
    if not saved or not isinstance(getattr(dep, "cfg", None), dict):
        return
    sec = dep.cfg.get("features")
    if not isinstance(sec, dict):
        sec = {}
        dep.cfg["features"] = sec
    cur = sec.get("disabled")
    cur = [str(x).strip() for x in cur if str(x or "").strip()] if isinstance(cur, (list, tuple)) else []
    merged = sorted(set(cur) | saved)
    if merged != sorted(set(cur)):
        sec["disabled"] = merged


def _off_now(dep) -> set:
    """当前生效的 off = cfg 里的 ∪ 存档里的。"""
    sec = dep.cfg.get("features") if isinstance(getattr(dep, "cfg", None), dict) else None
    return _off_from(sec) | _saved_off(dep)


# ---- 按群的功能开关（2026-10-02 第四件事）----------------------------------
# 语义（两级，**别搞反**）：① 群总开关 feat:groups = 这个群能不能玩任何功能；
# ② 功能开关 feat:per = **针对这个群**逐个功能开 / 关。组合闸：群开 且 该群该功能开 -> 才响应。
# ⚠️ 本文件**不 import features.***（那层必须能整块删掉）—— 所以口径自己实现一份，
#    与 features/host.py::per_from / off_with_group 对拍（回归 test_game_panel.py 钉住）。

def _per_bool(v):
    """宽容解析开关值：认 true/false、1/0、yes/no、on/off；**认不出 -> None**（= 当没写过）。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    s = _txt(v).lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    return None


def _per_from(raw) -> dict:
    """kv 原始值（JSON 字符串 / dict）-> {群ID: {开关key: bool}}。

    坏 JSON / 不是 dict / 空 -> {}（**整份当没写过** = 全部回落全局兜底）。
    单个群的值不是 dict、key 不认识、值认不出 -> 那一项丢掉（坏配置宁可回落，不许当"关"）。

    ⚠️ 口径与 features/host.py::per_from 一致（两份实现，回归对拍；别只改一边）。
    """
    if isinstance(raw, str):
        s = raw.strip()
        if not s or s == "None":
            return {}
        try:
            raw = json.loads(s)
        except (TypeError, ValueError):
            return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for gid, val in raw.items():
        g = _txt(gid)
        if not g or not isinstance(val, dict):
            continue
        one = {}
        for sk, v in val.items():
            k = _txt(sk)
            if k not in SWITCH_BY_KEY:
                continue
            b = _per_bool(v)
            if b is not None:
                one[k] = b
        if one:
            out[g] = one
    return out


def _per_map(dep) -> dict:
    """读 kv 的 feat:per -> {群ID: {开关key: bool}}（读不到 / 坏 -> {} = 全部回落全局兜底）。"""
    return _per_from(_kv_raw(dep, PER_KEY))


def _group_off(off_base, per_group) -> set:
    """**纯函数**：全局兜底 off + 这个群显式写过的开关 -> 这个群**实际生效**的 off。

    kv 里写过的（群, 功能）：开 -> 摘掉、关 -> 加上（**覆盖全局兜底**）；没写过的原样保留全局。
    """
    out = set(off_base or ())
    for sk, on in _d(per_group).items():
        for k in (SWITCH_BY_KEY.get(sk, {}).get("keys") or ()):
            if on:
                out.discard(k)
            else:
                out.add(k)
    return out


def _switch_items(off, per_group) -> list:
    """**纯函数**：4 个开关的状态（on=false 就是关着；partial=只关了一半的子命令）。

    source="group" = 这个群的 kv 里**显式写过**这个开关（面板上点过）；
    source="global" = 没写过，回落全局兜底（config.yaml / data/features.json）—— 页面上要能看出来。
    """
    per_group = _d(per_group)
    out = []
    for s in SWITCHES:
        hit = [k for k in s["keys"] if k in off]
        out.append({"key": s["key"], "label": s["label"], "desc": s["desc"],
                    "on": not hit, "partial": bool(hit) and len(hit) < len(s["keys"]),
                    "keys": list(s["keys"]), "off_keys": hit,
                    "source": "group" if s["key"] in per_group else "global",
                    "explicit": s["key"] in per_group})
    return out


def _features_view(dep, gid="") -> dict:
    """页面顶部要的开关状态（含总开关、存档位置）。

    gid 给了 -> **按群视角**：那 4 个开关在**这个群**的实际状态（kv 的 feat:per 覆盖全局兜底），
               外加 group_on（这个群的群总开关 —— 关着时页面上那排要画成禁用态）、group_label。
    gid 空   -> **全局兜底视角**（老行为，向后兼容）。
    """
    g = _txt(gid)
    sec = dep.cfg.get("features") if isinstance(getattr(dep, "cfg", None), dict) else None
    master = bool(sec.get("enabled", True)) if isinstance(sec, dict) else True
    per = _per_map(dep)
    one = _d(per.get(g)) if g else {}
    out = {"master": master, "switches": _switch_items(_group_off(_off_now(dep), one) if g else _off_now(dep), one),
           "off": sorted(_group_off(_off_now(dep), one) if g else _off_now(dep)),
           "file": str(_features_path(dep)), "keys": [s["key"] for s in SWITCHES],
           "scope": "group" if g else "global", "per_key": PER_KEY,
           "note": "开关立即生效；**带 group_id 时这一排是那个群的**（存 kv 的 %s 一个键，"
                   "没写过的群 / 功能回落全局兜底：config.yaml 的 features.disabled / features.per "
                   "与 data/features.json）。" % PER_KEY}
    if g:
        out["group_id"] = g
        out["group_label"] = _label(dep, g, dep._bot_groups(dep.cfg) or [])
        out["group_on"] = _groups_allowed(_groups_policy(dep), g)   # 群总开关：关 -> 这排禁用
        out["from_kv"] = g in per
    return out


# ================================================================ 按群开关（2026-10-02 追加）
# 页面上「哪些群可以玩」那一块；真正"这个群能不能玩"由 features/host.py::group_ok 判（同一口径）。
#     配置：**kv 一个键** feat:groups = {"mode","allow","deny","new_default"}（JSON）
#     🔴 不写 config.yaml、代码里没有名单常量 —— 下面 DEFAULT_GROUPS 只是**读不到配置时的出厂默认**
#        （默认值不落盘：面板一保存才写 kv，所以没有"第一次运行写库"那种时序问题）。
#     ⚠️ 本文件**不 import features.***（那层必须能整块删掉）—— 所以口径自己实现一份，
#        与 features/host.py::groups_from / group_allowed 对拍（回归 test_game_panel.py 钉住）。
#     生效延迟：接缝侧读 kv 有 5 秒缓存 -> 面板改完**最多 5 秒**全部生效，不用重启机器人。

def _groups_default() -> dict:
    """出厂默认策略（**每次拷贝一份** —— 调用方会就地改 allow / deny）。"""
    return {"mode": DEFAULT_GROUPS["mode"], "allow": list(DEFAULT_GROUPS["allow"]),
            "deny": list(DEFAULT_GROUPS["deny"]), "new_default": bool(DEFAULT_GROUPS["new_default"])}


def _groups_bool(v, default=False) -> bool:
    """宽容解析 bool（值是手写 JSON / 面板来的）：认 true/false、1/0、yes/no、on/off。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    s = str(v if v is not None else "").strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    return bool(default)


def _groups_ids(v) -> list:
    """名单 -> 去重保序的字符串列表（空串 / 非列表一律丢掉：坏配置当没有）。"""
    out = []
    if isinstance(v, (list, tuple, set)):
        for x in v:
            s = _txt(x)
            if s and s not in out:
                out.append(s)
    return out


def _txt(v) -> str:
    """本文件要的"转字符串并去空白"（和 _dep._s 同口径；纯函数，方便单测）。"""
    return str(v if v is not None else "").strip()


def _groups_from(raw) -> dict:
    """kv 原始值（JSON 字符串 / dict）-> 规整策略；读不到 / 坏 JSON / 空 -> **出厂默认**。

    ⚠️ 口径与 features/host.py::groups_from 一致（两份实现，回归对拍；别只改一边）。
    new_default：写了就用它；没写就按 mode 推（白名单 -> 关、黑名单 -> 开）。
    """
    if isinstance(raw, str):
        s = raw.strip()
        if not s or s == "None":
            return _groups_default()
        try:
            raw = json.loads(s)
        except (TypeError, ValueError):
            return _groups_default()
    if not isinstance(raw, dict):
        return _groups_default()
    mode = _txt(raw.get("mode")).lower()
    if mode not in GROUP_MODE_SET:
        mode = DEFAULT_GROUPS["mode"]
    nd = raw.get("new_default")
    if nd is None:
        nd = GROUP_MODE_ND.get(mode, False)
    return {"mode": mode, "allow": _groups_ids(raw.get("allow")), "deny": _groups_ids(raw.get("deny")),
            "new_default": _groups_bool(nd, GROUP_MODE_ND.get(mode, False))}


def _groups_allowed(pol, gid) -> bool:
    """纯函数：这个群在这份策略下能不能玩（**allow 优先 deny**；两个名单都没写 -> 新群默认）。"""
    g = _txt(gid)
    if not g:
        return True                                   # 拿不到群 ID 就不拦（口径同 features/host.py）
    p = pol if isinstance(pol, dict) else _groups_default()
    if g in (p.get("allow") or []):
        return True
    if g in (p.get("deny") or []):
        return False
    return bool(p.get("new_default"))


def _kv_raw(dep, key) -> str:
    """读一个键的原值（store 没有 kv_get / 读失败 -> ""，页面降级成"没有这个键"，不 500）。"""
    if not dep._has("kv_get"):
        return ""
    try:
        return dep._s(dep._call(dep._fn("kv_get"), key, ""))
    except HTTPException as e:
        dep.log.warning("kv_get(%s) 失败：%s", key, e.detail)
        return ""


def _groups_policy(dep) -> dict:
    """当前生效的按群策略（读 kv；读不到 = 出厂默认，**不写库**）。"""
    return _groups_from(_kv_raw(dep, GROUPS_KEY))


def _groups_flip(pol, gid, on) -> dict:
    """把一个群设为开 / 关：开进 allow、关进 deny，并从另一个名单里摘掉（判定无歧义）。"""
    g = _txt(gid)
    out = {"mode": pol.get("mode") or DEFAULT_GROUPS["mode"],
           "new_default": bool(pol.get("new_default")),
           "allow": [x for x in (pol.get("allow") or []) if x != g],
           "deny": [x for x in (pol.get("deny") or []) if x != g]}
    (out["allow"] if on else out["deny"]).append(g)
    return out


def _groups_view(dep) -> dict:

    raw = _kv_raw(dep, GROUPS_KEY)
    pol = _groups_from(raw)
    conf = dep._bot_groups(dep.cfg) or []
    ones, zeros = set(pol["allow"]), set(pol["deny"])
    items = []
    for gid in _all_ids(dep, _scan(dep), _scan_usage(dep), _scan_fun(dep)):
        why = "allow" if gid in ones else ("deny" if gid in zeros else "new_default")
        items.append({"group_id": gid, "label": _label(dep, gid, conf), "on": _groups_allowed(pol, gid),
                      "why": why, "is_main": gid == dep._main_gid(dep.cfg, dep._bot_group_id())})
    items.sort(key=lambda x: (not x["is_main"], not x["on"], x["label"]))     # 主群在前、开的在前
    # 视图里的白/黑名单也只留当前账号的群（多余的是历史残留，忽略但不销毁）
    visible = {x["group_id"] for x in items}
    scoped = _scope_ids(dep) is not None
    allow = [x for x in pol["allow"] if x in visible] if scoped else list(pol["allow"])
    deny = [x for x in pol["deny"] if x in visible] if scoped else list(pol["deny"])
    raw_view = (json.dumps({"mode": pol["mode"], "allow": allow, "deny": deny,
                            "new_default": bool(pol["new_default"])}, ensure_ascii=False)
                if scoped else raw)
    return {"available": True, "key": GROUPS_KEY, "raw": raw_view, "from_kv": bool(_txt(raw)),
            "mode": pol["mode"], "mode_label": GROUP_MODE_SET.get(pol["mode"], {}).get("label", pol["mode"]),
            "modes": [dict(m) for m in GROUP_MODES],
            "new_default": pol["new_default"], "allow": allow, "deny": deny,
            "on": sum(1 for x in items if x["on"]), "total": len(items), "groups": items,
            "scope": "account" if scoped else "global",
            "note": "配置存在 kv 的 %s（一个键，JSON）——**不写 config.yaml、也没有硬编码名单**；"
                    "读不到就用出厂默认（所有群默认关闭）。"
                    "改完最多 5 秒全部生效（机器人侧读配置有 5 秒缓存），不用重启。" % GROUPS_KEY}


# ================================================================ 视图（纯函数，方便测试）

def _current_view(g):

    g = _d(g)
    if not g.get("v"):
        return None
    seat = _cards(g.get("seat"))
    dealer = _cards(g.get("dealer"))
    turn = "" if g.get("turn") is None else str(g.get("turn"))
    result = "" if g.get("result") is None else str(g.get("result"))
    if turn not in ("", "over"):
        status = "playing"
    elif turn == "over" or result:
        status = "over"
    else:
        status = "idle"
    over = status != "playing"
    shown = dealer if over else dealer[:1]
    sv, ssoft = _hand_value(seat)
    dv, dsoft = _hand_value(shown)
    return {
        "player": "" if g.get("player") is None else str(g.get("player")),
        "seat": seat, "seat_text": _fmt_cards(seat), "seat_label": _hand_text(seat),
        "seat_total": sv, "seat_soft": ssoft,
        "dealer": shown, "dealer_hidden": max(0, len(dealer) - len(shown)),
        "dealer_text": _fmt_cards(shown), "dealer_label": _hand_text(shown),
        "dealer_total": dv, "dealer_soft": dsoft,
        "turn": turn, "status": status, "result": result,
        "result_label": _RESULT_LABEL.get(result, result),
        "hits": int(g.get("hits") or 0), "adv": int(g.get("adv") or 0),
        "ts": int(float(g.get("ts") or 0)), "epoch": float(g.get("epoch") or 0),
        "seq": int(g.get("seq") or 0), "pos": int(g.get("pos") or 0),
        "deck_len": len(_cards(g.get("deck"))), "dealer_owner": g.get("dealer_owner"),
        "act": ACT,
    }


def _today_view(d, now) -> dict:
    """当天计数（bj:d）。date 不是今天的 -> is_today=false（跨天后旧数据还躺在 kv 里，页面要能说清）。"""
    d = _d(d)
    date = "" if d.get("date") is None else str(d.get("date"))
    n = _d(d.get("n"))
    players = [{"speaker": str(k), "games": int(v or 0)} for k, v in n.items()]
    players.sort(key=lambda x: (-x["games"], x["speaker"]))
    advice = 0
    for v in _d(d.get("a")).values():
        try:
            advice += int(v or 0)
        except (TypeError, ValueError):
            pass
    return {"date": date, "is_today": date == _day_str(now),
            "games": sum(x["games"] for x in players), "players": players,
            "advice": advice, "advice_total": int(d.get("asum") or 0)}


def _all_of(rec, allmap, speaker):
    """累计战绩：**有就显示、没有就不显示**（另一个工程师在给 bj:w 加 all）。

    认两种落法：① 每人记录里的 rec["all"]；② 顶层 w["all"][speaker]（并行映射）。
    ⚠️ 顶层 w["all"] 不是按人映射（例如全群合计 {"w":..,"l":..}）时**忽略**。
    """
    cand = rec.get("all")
    if not isinstance(cand, dict):
        cand = _d(allmap).get(speaker)
    if not isinstance(cand, dict) or not cand:
        return None
    out = {}
    for k in ("w", "l", "p", "streak", "best", "games"):
        if k in cand:
            try:
                out[k] = int(cand.get(k) or 0)
            except (TypeError, ValueError):
                out[k] = 0
    return out or None


def _records(w) -> list:
    """按人战绩（bj:w）-> [{speaker, week:{w,l,p,streak,best}(, all:{...})}]，赢多的在前。"""
    w = _d(w)
    n = _d(w.get("n"))
    allmap = w.get("all")
    out = []
    for sp, rec in n.items():
        rec = _d(rec)
        wk = {}
        for k in ("w", "l", "p", "streak", "best"):
            try:
                wk[k] = int(rec.get(k) or 0)
            except (TypeError, ValueError):
                wk[k] = 0
        row = {"speaker": str(sp), "week": wk, "games": wk["w"] + wk["l"] + wk["p"]}
        a = _all_of(rec, allmap, sp)
        if a:
            row["all"] = a
        out.append(row)
    out.sort(key=lambda r: (-r["week"]["w"], r["week"]["l"], r["speaker"]))
    return out


def _hist_items(hist, limit) -> list:
    """最近 N 局（**最新在前**）。每一局都带整副发牌序 d（"点开看牌序"用）。"""
    items = []
    for e in reversed(hist if isinstance(hist, list) else []):
        e = _d(e)
        seat, dealer = _cards(e.get("seat")), _cards(e.get("dealer"))
        deck = str(e.get("d") or "").split()
        res = "" if e.get("r") is None else str(e.get("r"))
        sv, _s1 = _hand_value(seat)
        dv, _s2 = _hand_value(dealer)
        items.append({"ts": int(float(e.get("t") or 0)),
                      "player": "" if e.get("p") is None else str(e.get("p")),
                      "result": res, "result_label": _RESULT_LABEL.get(res, res),
                      "seat": seat, "seat_text": _fmt_cards(seat), "seat_label": _hand_text(seat),
                      "seat_total": sv,
                      "dealer": dealer, "dealer_text": _fmt_cards(dealer),
                      "dealer_label": _hand_text(dealer), "dealer_total": dv,
                      "deck": deck, "deck_len": len(deck),
                      "pos": int(e.get("pos") or 0)})
        if len(items) >= limit:
            break
    return items


def _usage_buckets(raw) -> dict:
    """原始名字计数 -> 页面上 4 个开关的桶。

    ⚠️ 「塔罗+运势」= tarot:tarot + tarot:fortune（**不含 tarot:checkin**）；
        feature 级别的 "tarot" 计数故意不参与任何桶（否则签到会被算进塔罗里，数字对不上）。
    """
    raw = _d(raw)
    out = {}
    for s in SWITCHES:
        n = 0
        for k in s["keys"]:
            try:
                n += int(raw.get(k) or 0)
            except (TypeError, ValueError):
                continue
        out[s["key"]] = n
    return out


def _usage_row_total(raw) -> int:

    raw = _d(raw)
    try:
        n = int(raw.get("sum") or 0)
    except (TypeError, ValueError):
        n = 0
    return max(n, sum(_usage_buckets(raw).values()))


def _usage_rows(entries, days) -> list:
    """把 {date: {名字: n}} 按给定日期列表铺成逐日行（顺序照 days；倒序由调用方决定）。"""
    out = []
    for d in days:
        raw = _d(_d(entries).get(d))
        out.append({"date": d, "counts": _usage_buckets(raw), "total": _usage_row_total(raw)})
    return out


def _usage_view(entries, now) -> dict:

    entries = _d(entries)
    today = datetime.fromtimestamp(float(now)).date()
    days = [(today - timedelta(days=i)).isoformat() for i in range(USE_DAYS - 1, -1, -1)]
    window = [(today - timedelta(days=i)).isoformat() for i in range(USE_KEEP_DAYS - 1, -1, -1)]
    rows = _usage_rows(entries, days)
    week = {s["key"]: 0 for s in SWITCHES}
    for r in rows:
        for k, v in r["counts"].items():
            week[k] = week.get(k, 0) + v
    daily = [r for r in _usage_rows(entries, window) if r["total"] > 0]
    daily.reverse()                                       # 倒序：最近的那天在最上面
    today_key = today.isoformat()
    return {"date": today_key, "today": _usage_buckets(entries.get(today_key)),
            "week": week, "week_total": sum(week.values()),
            "days": rows, "daily": daily, "week_days": USE_DAYS, "keep_days": USE_KEEP_DAYS,
            "raw_today": _d(entries.get(today_key))}


def _fun_card(raw):
    """fun:tarot / fun:fortune 的值：正常是 'YYYY-MM-DD'；**万一将来写成 JSON（带牌面）也认**。"""
    s = str(raw if raw is not None else "").strip()
    if s.startswith("{"):
        obj = _parse(s, None)
        if isinstance(obj, dict):
            date = str(obj.get("date") or "").strip()
            name = str(obj.get("name") or "").strip()
            if name:
                return date, {"name": name, "en": str(obj.get("en") or ""),
                              "reversed": bool(obj.get("reversed"))}
            return date, None
    return s, None


#: 塔罗牌面图（2026-10-04 落地）：只认 assets/tarot/ 下 ^[a-z0-9_]+(_reversed)?\.jpg$ 白名单文件。
#: 为什么要有它：面板原来靠 web/tarot/ 的**重复拷贝**借静态挂载兜底（44 文件 4.68MB、三源并存）；
#: 这里给唯一权威 assets/tarot/ 开一条白名单路由 -> 删掉那份拷贝，前端 TAROT_IMG_BASE='/tarot/' 不变。
_TAROT_CARD_RE = re.compile(r"^[a-z0-9_]+(_reversed)?\.jpg$")
_TAROT_CARD_DIR = LEGACY_ROOT / "assets" / "tarot"


@router.get("/tarot/{name}")
def api_tarot_card(name: str):
    """一张塔罗牌面（正位 / 逆位各一份预生成 jpg）。白名单 + 不含路径分隔符 -> 天然防目录穿越。"""
    if not _TAROT_CARD_RE.match(str(name or "")):
        raise HTTPException(404, "没有这张牌面")
    p = _TAROT_CARD_DIR / str(name)
    if not p.is_file():
        raise HTTPException(404, "牌面文件不在")
    return FileResponse(str(p), media_type="image/jpeg")

def _tarot_view(fun, now) -> dict:
    """今天谁抽了塔罗 / 看了运势。

    🔴 牌面：2026-10-04 起抽完把 kv 覆写成 JSON（date/name/en/reversed）-> card 字段有值；
       老值（纯 'YYYY-MM-DD'）读出来 card=None，页面照旧只列"谁抽了"，**绝不编牌面**。
    """
    today = datetime.fromtimestamp(float(now)).date().isoformat()
    fun = _d(fun)
    items = []
    for kind in ("tarot", "fortune"):
        for sp, raw in sorted(_d(fun.get(kind)).items()):
            date, card = _fun_card(raw)
            if date != today:
                continue
            items.append({"speaker": str(sp), "kind": kind,
                          "kind_label": FUN_KIND_LABEL.get(kind, kind), "date": date, "card": card})
    items.sort(key=lambda x: (x["kind"] != "tarot", x["speaker"]))
    has_card = any(x["card"] for x in items)
    if not items:
        note = "今天还没人抽塔罗 / 看运势"
    elif has_card:
        note = ("牌面已落盘（同一个 kv 键写成 JSON：date / name / en / reversed）—— "
                "点缩略图可看原图")
    else:
        note = ("kv 只记日期（fun:tarot:<群ID>:<人> = 'YYYY-MM-DD'）：能看出「谁今天抽了」，"
                "但牌面与正逆位没有落盘，所以列不出抽到哪张")
    return {"date": today, "items": items, "count": len(items),
            "has_card": has_card, "note": note}


def _checkin_view(fun, now) -> dict:
    """连续签到天数排行（fun:streak = 天数，fun:lastcheckin = 上次签到日期）。

    ⚠️ 只会出现"签过至少一次"的人（没签过的人 kv 里没有键，无法凭空列出）。
    """
    today = datetime.fromtimestamp(float(now)).date().isoformat()
    fun = _d(fun)
    streaks, lasts = _d(fun.get("streak")), _d(fun.get("lastcheckin"))
    items = []
    for sp, raw in streaks.items():
        try:
            n = int(str(raw or "0").strip() or 0)
        except (TypeError, ValueError):
            n = 0
        last = str(lasts.get(sp, "") or "").strip()
        items.append({"speaker": str(sp), "streak": max(0, n), "last": last,
                      "checked_today": last == today, "days_ago": _days_ago(last, today)})
    items.sort(key=lambda x: (-x["streak"], x["speaker"]))
    for i, it in enumerate(items):
        it["rank"] = i + 1
    return {"date": today, "items": items, "count": len(items),
            "checked_today": sum(1 for x in items if x["checked_today"])}


def _days_ago(last: str, today: str) -> int:
    """'YYYY-MM-DD' 距今天几天（解析不了 -> -1）。"""
    try:
        return (datetime.strptime(today, "%Y-%m-%d").date()
                - datetime.strptime(str(last), "%Y-%m-%d").date()).days
    except (TypeError, ValueError):
        return -1


def _group_view(dep, gid, conf, snap, now, usage=None, fun=None) -> dict:
    """一个群的一块（当前局 + 当天 + 本周战绩 + 历史 + 今日使用 + 塔罗/签到）。"""
    e = _d(snap.get(gid))
    cur = _current_view(e.get("g"))
    w = _d(e.get("w"))
    wk = "" if w.get("week") is None else str(w.get("week"))
    hist = e.get("hist") if isinstance(e.get("hist"), list) else []
    today = _today_view(e.get("d"), now)
    recs = _records(w)
    last = _hist_items(hist[-1:], 1)
    use = _usage_view(_d(usage).get(gid), now)
    tarot = _tarot_view(_d(fun).get(gid), now)
    checkin = _checkin_view(_d(fun).get(gid), now)
    return {
        "group_id": gid, "label": _label(dep, gid, conf),
        "is_main": gid == dep._main_gid(dep.cfg, dep._bot_group_id()),
        "current": cur,
        "today": today,
        "week": {"week": wk, "is_current": wk == _week_str(now), "current": _week_str(now)},
        "records": recs,
        "hist_count": len(hist), "hist_limit": HIST_KEEP,
        "last": last[0] if last else None,
        "usage": use, "tarot": tarot, "checkin": checkin,
        "has_data": bool(cur or hist or recs or today["games"]
                         or use["week_total"] or tarot["count"] or checkin["count"]),
    }


# ================================================================ 路由

@router.get("/api/game/stats")
def api_game_stats(_dep=Depends(_deps)):
    """群内玩法总览（**只读**）：每群 当前牌局 / 当天计数 / 战绩 / 最近对局 / 今日与近 7 天
    使用次数 / 塔罗今天谁抽了 / 签到连续天数排行 —— 外加顶层 features（4 个功能开关的状态）。

    没有数据时不 500：群列表按配置照给，字段留空（前端显示"还没人玩过"）。
    """
    now = _now()
    conf = _dep._bot_groups(_dep.cfg) or []
    snap = _scan(_dep)
    usage = _scoped_map(_dep, _scan_usage(_dep))      # 2026-10-17：只统计当前账号的群
    fun = _scan_fun(_dep)
    groups = [_group_view(_dep, gid, conf, snap, now, usage, fun)
              for gid in _all_ids(_dep, snap, usage, fun)]
    # 有数据的、正在打的排前面（页面第一眼看到的就是当前这局）
    groups.sort(key=lambda x: (not x["has_data"],
                               (x["current"] or {}).get("status") != "playing", x["label"]))
    totals = {
        "rounds": sum(g["hist_count"] for g in groups),
        "week_rounds": sum(sum(r["games"] for r in g["records"])
                           for g in groups if g["week"]["is_current"]),
        "active": sum(1 for g in groups if (g["current"] or {}).get("status") == "playing"),
        "players": len({r["speaker"] for g in groups for r in g["records"]}),
        "groups": len(groups),
        "groups_with_data": sum(1 for g in groups if g["has_data"]),
        "advice_today": sum(g["today"]["advice"] for g in groups if g["today"]["is_today"]),
        "usage_today": sum(g["usage"]["today"].get("blackjack", 0) + g["usage"]["today"].get("tarot", 0)
                           + g["usage"]["today"].get("checkin", 0) + g["usage"]["today"].get("dice", 0)
                           for g in groups),
        "tarot_today": sum(g["tarot"]["count"] for g in groups),
        "checkin_today": sum(g["checkin"]["checked_today"] for g in groups),
    }
    feats = _features_view(_dep)
    # 全群合计（**不带 group_id 的全局视角**）：页面选中某个群时那一行改用它自己那份
    # （GET /api/game/features?group_id=… 回的 usage 就是那个群的 —— 口径跟功能开关一致）。
    feats["usage"] = _usage_view(_merge_usage(usage), now)
    feats["usage_scope"] = "global"
    return {"available": True, "groups": groups, "totals": totals, "features": feats,
            "hist_limit": HIST_KEEP, "now": int(now),
            "note": "只读（使用次数 / 塔罗 / 签到都是读 kv）；这里的 features 是**全局兜底**视角"
                    "（带 group_id 调 /api/game/features 才是某个群的实际开关，存 kv 的 feat:per）；"
                    "「清空当前局」只清 bj:g，战绩（bj:w）与最近对局（bj:hist）不动"}


@router.get("/api/game/features")
def api_game_features(group_id: str = Query(""), _dep=Depends(_deps)):
    """只看开关 + 今日/近 7 天使用次数（页面一加载就拉它，同时把存档合并进 cfg）。

    · `?group_id=xxx` -> **这个群**的 4 个功能开关状态（kv 的 feat:per；没写过的回落全局兜底），
      外加 group_on（这个群的总开关 —— 关着 = 页面上那排要画成禁用态）、group_label、from_kv；
      **不带 group_id** -> **全局兜底**（老行为，向后兼容）。
    · usage：**带 group_id 时就是这个群的计数**（页面那行「使用次数」跟随左边选中的群 ——
      原来写的是"全群合计"，和功能开关的按群口径自相矛盾，2026-10-02 用户点名的毛病）；
      **不带 = 全群合计**（向后兼容）。不论哪种都带 usage_scope（"group" / "global"）。

    ⚠️ 单独的接口（不是 /stats 的一部分）：**页面/任何一次调用都会触发 _deps 里的存档合并**，
       所以机器人重启后，迟早会被这一次调用带回正确状态。
    """
    g = _dep._s(group_id).strip()
    if g and not _in_scope(_dep, g):
        # 当前账号不在这个群（切号后的迟到请求 / 手写 URL）：明确拒绝，别回别的账号群的开关
        raise HTTPException(404, "当前账号不在群 %s（群列表按当前账号过滤）" % g)
    usage = _scoped_map(_dep, _scan_usage(_dep))      # 2026-10-17：合计只算当前账号的群
    d = _features_view(_dep, g)
    d["usage"] = _usage_view(_d(usage).get(g) if g else _merge_usage(usage), _now())
    d["usage_scope"] = "group" if g else "global"
    return d


@router.post("/api/game/features")
def api_game_features_set(payload: dict = Body(default={}), _dep=Depends(_deps)):
    """按功能开关（页面上那 4 个）。

    body 三种写法：
        {"group_id": "xxx@chatroom", "key": "dice", "on": false}      # ★ 按群（页面走这条）
        {"group_id": "xxx@chatroom", "switches": {"dice": false}}     # 按群批量
        {"key": "dice", "on": false} / {"switches": {...}}            # 不带群 = 全局兜底（老行为）

    ★ 带 **group_id**：只写 **kv 的 feat:per**（一个键，JSON）—— **不碰 config.yaml、
      不碰 data/features.json、不碰 bj:***；没写过的群 / 功能照旧回落全局兜底。
      机器人那条链路读它（5 秒缓存）-> 最多 5 秒生效，不用重启。
      · 语义是"这个群的这个功能"的偏好；**群总开关关着时它仍然不生效**（组合闸：群开 且 功能开）。
      · 不校验 group_id 是不是"认识的群"（页面只会传现成的群；写一个陌生 ID 也不会影响别的群）。
    ⚠️ 不带 group_id（老调用 / 老测试口径）：还是老那套**全局**写口 —— 就地改
      cfg["features"]["disabled"]（bot 读同一份 cfg -> 免重启生效）并落盘 data/features.json。
    """
    payload = _d(payload)
    gid = _txt(payload.get("group_id"))
    changes = {}
    if isinstance(payload.get("switches"), dict) and payload.get("switches"):
        changes = {str(k): v for k, v in payload["switches"].items()}
    else:
        k = _dep._s(payload.get("key")).strip()
        if not k:
            raise HTTPException(400, "缺少 key（例：{\"group_id\": \"xxx@chatroom\", \"key\": \"dice\", \"on\": false}）")
        changes[k] = payload.get("on")
    bad = [k for k in changes if k not in SWITCH_BY_KEY]
    if bad:
        raise HTTPException(400, "不认识的功能：%s（可选：%s）"
                            % (", ".join(bad), ", ".join(SWITCH_BY_KEY)))
    for k, v in changes.items():
        if not isinstance(v, bool):
            raise HTTPException(400, "%s 的开关值必须是 true / false" % k)

    if gid:                                      # ★ 按群：只写 kv 的 feat:per 这一个键
        if not _in_scope(_dep, gid):
            raise HTTPException(400, "当前账号不在群 %s，不能改它的功能开关" % gid)
        if not _dep._has("kv_set"):
            raise HTTPException(501, "store 还没有 kv_set()（等 store 落地后再联调）")
        per = _per_map(_dep)
        one = dict(per.get(gid) or {})
        for k, v in changes.items():
            one[k] = bool(v)
        per[gid] = one
        _dep._call(_dep._fn("kv_set"), PER_KEY, json.dumps(per, ensure_ascii=False))
        st = _features_view(_dep, gid)
        st["usage"] = _usage_view(_d(_scan_usage(_dep)).get(gid), _now())   # 这个群的计数
        st["usage_scope"] = "group"
        st["saved"] = True
        st["changed"] = changes
        _dep.log.warning("群内玩法：「%s」的功能开关改成 %s（只写 kv 的 %s 一个键；最多 5 秒生效）",
                         gid, changes, PER_KEY)
        return st

    if not isinstance(getattr(_dep, "cfg", None), dict):
        raise HTTPException(501, "配置不可写（cfg 不是 dict）—— 这个页面改不了开关")

    off = _off_now(_dep)
    for k, v in changes.items():
        for key in SWITCH_BY_KEY[k]["keys"]:
            if v:
                off.discard(key)
            else:
                off.add(key)
    sec = _dep.cfg.get("features")
    if not isinstance(sec, dict):
        sec = {}
        _dep.cfg["features"] = sec
    sec["disabled"] = sorted(off)                # 🔴 就地生效（同一个 dict）
    path = _features_path(_dep)
    saved = True
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"off": sorted(off), "updated": int(time.time())},
                                   ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    except Exception as e:                                     # noqa: BLE001
        saved = False
        _dep.log.warning("写 features 开关存档失败（本次只在内存生效）：%s", e)
    st = _features_view(_dep)
    st["usage"] = _usage_view(_merge_usage(_scan_usage(_dep)), _now())
    st["usage_scope"] = "global"
    st["saved"] = saved
    st["changed"] = changes
    _dep.log.warning("群内玩法：管理台把开关改成了 %s（cfg + %s）", changes, path)
    return st


@router.get("/api/game/groups")
def api_game_groups(_dep=Depends(_deps)):

    return _groups_view(_dep)


@router.post("/api/game/groups")
def api_game_groups_set(payload: dict = Body(default={}), _dep=Depends(_deps)):
    """按群开关（页面「哪些群可以玩」那一块）。body 三种写法（可以一起给）：

        {"group_id": "demo@chatroom", "on": true}      # 单个群
        {"groups": {"<群ID>": false, ...}}                     # 批量
        {"new_default": true} / {"mode": "denylist"}           # 新群默认 / 口径

    🔴 只写 **kv 的 feat:groups**（JSON 一个键）——不碰 config.yaml、不碰 bj:*、不碰 data/features.json。
    机器人那条链路读它（5 秒缓存）-> **最多 5 秒**全部生效，不用重启。
    ⚠️ 只给 mode 不给 new_default 时，顺手把「新群默认」设成该口径的常规值
       （白名单 -> 关、黑名单 -> 开）；返回里带上 new_default 现值，面板照它重画。
    """
    payload = _d(payload)
    pol = _groups_policy(_dep)                       # 读不到 = 出厂默认（下面只在用户改动处以它为基础）
    changes = {}
    if isinstance(payload.get("groups"), dict) and payload.get("groups"):
        changes = {_txt(k): v for k, v in payload["groups"].items() if _txt(k)}
    elif payload.get("group_id") is not None:
        gid = _txt(payload.get("group_id"))
        if not gid:
            raise HTTPException(400, "缺少 group_id（例：{\"group_id\": \"xxx@chatroom\", \"on\": false}）")
        changes[gid] = payload.get("on")
    if changes:
        bad_val = sorted(k for k, v in changes.items() if not isinstance(v, bool))
        if bad_val:
            raise HTTPException(400, "开关值必须是 true / false：%s" % "、".join(bad_val))
        ids = _scope_ids(_dep)
        if ids is not None:
            # 🔴 2026-10-17：写 feat:groups 只允许当前账号的群（别的号的群残留 -> 明确拒绝）
            outside = sorted(k for k in changes if k not in ids)
            if outside:
                raise HTTPException(
                    400, "当前账号不在这些群，不能改它们的开关：%s（当前账号的群：%s）"
                         % ("、".join(outside), "、".join(sorted(ids)) or "（无）"))
        else:
            known = set(_all_ids(_dep, _scan(_dep), _scan_usage(_dep), _scan_fun(_dep)))
            unknown = sorted(k for k in changes if k not in known)
            if unknown:
                raise HTTPException(404, "未知群：%s（群要先在配置或 kv 里出现过，才改得了它的开关）"
                                    % "、".join(unknown))
    want_nd = payload.get("new_default")
    if want_nd is not None and not isinstance(want_nd, bool):
        raise HTTPException(400, "new_default 必须是 true / false")
    want_mode = payload.get("mode")
    if want_mode is not None:
        want_mode = _txt(want_mode).lower()
        if want_mode not in GROUP_MODE_SET:
            raise HTTPException(400, "不认识的 mode：%s（可选：%s）"
                                % (want_mode, "、".join(GROUP_MODE_SET)))
    if not changes and want_nd is None and want_mode is None:
        raise HTTPException(400, "什么都没改：给 group_id+on、groups、new_default 或 mode 之一")
    if not _dep._has("kv_set"):
        raise HTTPException(501, "store 还没有 kv_set()（等 store 落地后再联调）")

    for gid, on in changes.items():
        pol = _groups_flip(pol, gid, bool(on))
    if want_mode is not None:
        pol["mode"] = want_mode
        # 口径变了：用户没显式指定「新群默认」就跟着口径走（白名单关 / 黑名单开），面板会显示现值
        pol["new_default"] = GROUP_MODE_ND.get(want_mode, False) if want_nd is None else bool(want_nd)
    elif want_nd is not None:
        pol["new_default"] = bool(want_nd)

    raw = json.dumps(pol, ensure_ascii=False)
    _dep._call(_dep._fn("kv_set"), GROUPS_KEY, raw)
    st = _groups_view(_dep)
    st["saved"] = True
    st["changed"] = {k: bool(v) for k, v in changes.items()}
    st["changed_mode"] = want_mode
    st["changed_new_default"] = want_nd
    _dep.log.warning("群内玩法：管理台按群开关改成 %s（kv %s；最多 5 秒全部生效）", raw, GROUPS_KEY)
    return st


@router.get("/api/game/history")
def api_game_history(group_id: str = Query(""), limit: int = Query(HIST_KEEP),
                     _dep=Depends(_deps)):
    """某个群最近 N 局（**最新在前**）：ts / 谁 / 结果 / 座位牌 / 庄家牌 / 发牌序。

    group_id 必填（**不猜群** —— 悄悄返回主群的数据会让人看错群）；
    群未知不报错，返回空列表 + known=false（页面显示"这个群没有牌局记录"）。
    """
    gid = _dep._s(group_id).strip()
    if not gid:
        raise HTTPException(400, "缺少 group_id")
    limit = _dep._as_int(limit, HIST_KEEP, 1, 200)
    snap = _scan(_dep)
    conf = _dep._bot_groups(_dep.cfg) or []
    known = gid in _all_ids(_dep, snap)
    # 2026-10-17：当前账号不在这个群 -> 不返回它的历史（也不报错，页面照常画空态）
    hist = _d(snap.get(gid)).get("hist") if known else None
    hist = hist if isinstance(hist, list) else []
    items = _hist_items(hist, limit)
    return {"group_id": gid, "label": _label(_dep, gid, conf), "known": known,
            "in_scope": _in_scope(_dep, gid),
            "limit": limit, "count": len(items), "total": len(hist), "items": items}


@router.post("/api/game/reset")
def api_game_reset(payload: dict = Body(default={}), _dep=Depends(_deps)):
    """清空**当前这一局**（页面上那个要二次确认的按钮）。

    🔴 只写一个键：kv 没有删除接口 -> kv_set("bj:g:<gid>", "")（墓碑法，features/blackjack
       的 _JSONKV 把空串当"没有这个键"）—— 效果等于"这个群现在没有牌局"，可以重新开局。
    🔴 **绝不动 bj:hist / bj:w / bj:d**：用户战绩不能因为"重开一局"被误删（页面上写明）。
    本来就没有牌局时**不写墓碑**（免得平白多一个 kv 键）。
    """
    gid = _dep._s((payload or {}).get("group_id")).strip()
    if not gid:
        raise HTTPException(400, "缺少 group_id")
    if len(gid) > 128:
        raise HTTPException(400, "group_id 太长")
    if not _dep._has("kv_set"):
        raise HTTPException(501, "store 还没有 kv_set()（等 store 落地后再联调）")
    if not _in_scope(_dep, gid):
        raise HTTPException(400, "当前账号不在群 %s，不能清空它的牌局" % gid)
    snap = _scan(_dep)
    if gid not in _all_ids(_dep, snap):
        raise HTTPException(404, "未知群：" + gid)
    key = "bj:g:" + gid
    if not _d(snap.get(gid)).get("g"):
        return {"ok": True, "group_id": gid, "cleared": False, "reason": "no_game",
                "note": "这个群当前没有牌局，什么都没改"}
    _dep._call(_dep._fn("kv_set"), key, "")
    _dep.log.warning("21点：管理台清空了 %s 的当前牌局（只清 bj:g，战绩/历史不动）", key)
    return {"ok": True, "group_id": gid, "cleared": True, "cleared_key": key,
            "kept": ["bj:d:" + gid, "bj:hist:" + gid, "bj:w:" + gid],
            "note": "只清了当前牌局状态（bj:g）；当天计数、最近对局、本周战绩都没有动"}
