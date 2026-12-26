# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import json
import logging
import random
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("features")

_CACHE = None       # feature 列表只发现一次（模块 import 本身也有缓存）
_LOCKS: dict = {}   # 每群一把 asyncio.Lock（2026-10-02）—— 同群共享，跨群互不阻塞


def enabled(cfg: Any) -> bool:
    """一键关：config.yaml 的 features.enabled=false -> 这一层整体不生效。"""
    try:
        return bool(((cfg or {}).get("features") or {}).get("enabled", True))
    except Exception:                                          # noqa: BLE001
        return True


# ================================================================ 按功能开关（2026-10-02 追加）
# 两种写法都认（**默认全开**：两个键都不写 = 行为和加这个功能之前一模一样）：
#     features.disabled = ["dice", "tarot:checkin"]      # 列表；"feature:kind" 精确到子命令
#     features.per      = {"dice": false, "tarot": {"checkin": false}}   # 映射
# ⚠️ 为什么需要 "feature:kind"：塔罗 / 运势 / 签到**是同一个 feature**（features/tarot/），
#    而页面上「签到」要和「塔罗+运势」分开关。kind 从 parse 结果里取（元组第一项 / dict 的
#    kind 字段）—— 所以这个机制对"parse 结果带子命令名"的 feature 通用，不带就只看 feature 名。

def _feat_sec(cfg: Any) -> dict:
    """取 features 段：传整份 CFG 或直接传 features 段都能用（本文件两种调用都有）。"""
    if isinstance(cfg, dict):
        sec = cfg.get("features")
        return sec if isinstance(sec, dict) else cfg
    return {}


def off_keys(cfg: Any) -> set:
    """**被关掉**的 key 集合（元素：feature 名，或 "feature:kind"）。坏配置一律当没关。"""
    out = set()
    sec = _feat_sec(cfg)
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


def cmd_kind(cmd: Any) -> str:
    """parse 结果的**子命令名**（没有就 ""）：("checkin", {}) -> "checkin"；{"kind": "hit"} -> "hit"。"""
    if isinstance(cmd, dict):
        return str(cmd.get("kind") or "").strip()
    if isinstance(cmd, (tuple, list)) and cmd and isinstance(cmd[0], str):
        return cmd[0].strip()
    return ""


def is_off(off: Any, name: str, kind: str = "") -> bool:
    """这个 feature（或它的某个子命令）被关掉了吗。"""
    if name in off:
        return True
    return bool(kind) and (name + ":" + kind) in off


# ================================================================ 按群开关（2026-10-02 追加：第三道闸）
# 背景：已经有 ① 全局总开关 features.enabled ② 按功能开关 features.disabled / features.per；
# 这里补 ③ **按群** —— 不在允许范围的群**直接 return None**（落回普通聊天，0 开销）。
# 配置只存 kv 的**一个键**（不写 config.yaml、代码里也没有"名单常量"，只有读不到配置时的**出厂默认**）：
#
#     feat:groups = {"mode": "allowlist"|"denylist", "allow": [...], "deny": [...], "new_default": bool}
#
# 判定（allow 优先于 deny；两个名单都没写的群看"新群默认"）：
#     ① 群在 allow -> 开
#     ② 群在 deny  -> 关
#     ③ 都不在     -> new_default（**没显式写**就按 mode 推：allowlist=false / denylist=true）
#   ↳ allowlist + new_default=false ⇔ 用户口径「只有 allow 里的群能玩」
#   ↳ denylist  + new_default=true  ⇔ 用户口径「除 deny 之外都能玩」
#   ↳ new_default 就是"以后加入的群"的默认开关（页面那个「以后新加的群默认」）。
#
# 出厂默认（**读不到配置时就用这套** —— 不是"第一次运行时写 kv"，那会引入时序问题）：

#     面板（routers/game.py 的 POST /api/game/groups）一保存才落 kv。
#
# ⚠️ 每条消息都要过这道闸 -> 读 kv 必须带 **5 秒内存缓存**（别每条消息都读库）。
#    按 store 身份分键：一个进程（尤其测试）会建好几个临时 Store，不分开会串味。
#    面板写完 -> 最多 5 秒内全部生效（不用重启机器人）。

GROUPS_KEY = "feat:groups"
GROUPS_TTL_SEC = 5.0
DEFAULT_GROUPS = {
    "mode": "allowlist",
    "allow": [],
    "deny": [],
    "new_default": False,                   # 以后新加入的群：默认关
}
_GROUPS_CACHE: dict = {}     # id(store) -> [store, 到期时刻, 策略]


def _g_bool(v: Any, default: bool = False) -> bool:
    """宽容解析 bool（值可能是手写 JSON / 面板来的）：认 true/false、1/0、yes/no、on/off；认不出用 default。"""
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


def _g_ids(v: Any) -> list:
    """名单 -> 去重保序的字符串列表（空串 / 非列表一律丢掉：坏配置当没有）。"""
    out: list = []
    if isinstance(v, (list, tuple, set)):
        for x in v:
            s = str(x if x is not None else "").strip()
            if s and s not in out:
                out.append(s)
    return out


def groups_default() -> dict:
    """出厂默认策略（**每次拷贝一份**：调用方会就地改 allow / deny）。"""
    return {"mode": DEFAULT_GROUPS["mode"], "allow": list(DEFAULT_GROUPS["allow"]),
            "deny": list(DEFAULT_GROUPS["deny"]), "new_default": bool(DEFAULT_GROUPS["new_default"])}


def groups_from(raw: Any) -> dict:
    """kv 原始值（JSON 字符串 / dict）-> 规整策略；读不到 / 坏 JSON / 空 -> **出厂默认**。

    ⚠️ routers/game.py::_groups_from 是**同一口径的另一份实现**（页面侧不许 import features.*）——
       回归 test_game_panel.py 有"两边对拍"的断言钉住，别让它漂。
    """
    if isinstance(raw, str):
        s = raw.strip()
        if not s or s == "None":
            return groups_default()
        try:
            raw = json.loads(s)
        except (TypeError, ValueError):
            return groups_default()
    if not isinstance(raw, dict):
        return groups_default()
    mode = str(raw.get("mode") or "").strip().lower()
    if mode not in ("allowlist", "denylist"):
        mode = str(DEFAULT_GROUPS["mode"])
    nd = raw.get("new_default")
    if nd is None:
        nd = (mode == "denylist")               # 没写 -> 按 mode 推（黑名单口径 = 默认全开）
    return {"mode": mode, "allow": _g_ids(raw.get("allow")), "deny": _g_ids(raw.get("deny")),
            "new_default": _g_bool(nd, mode == "denylist")}


def groups_policy_clear() -> None:
    """清按群开关的内存缓存（测试 / 手工排查用；正式路径靠 5 秒 TTL 自然过期）。"""
    _GROUPS_CACHE.clear()


def groups_policy(store: Any, now: float = 0.0, logger: Any = None) -> dict:
    """读 feat:groups（**5 秒内存缓存**）。store=None / 读失败 / 没这个键 -> 出厂默认。"""
    if store is None:
        return groups_default()
    t = float(now or time.time())
    ent = _GROUPS_CACHE.get(id(store))
    if ent is not None and ent[0] is store and t < ent[1]:
        return ent[2]
    try:
        raw = store.kv_get(GROUPS_KEY, "")
    except Exception as e:                                     # noqa: BLE001
        (logger or log).warning("按群开关读取失败（这一条按出厂默认）：%s: %s", type(e).__name__, e)
        return groups_default()
    pol = groups_from(raw)
    if len(_GROUPS_CACHE) > 8:                                 # 顺手清过期项：测试会建很多临时 Store
        for k in [k for k, v in _GROUPS_CACHE.items() if t >= v[1]]:
            _GROUPS_CACHE.pop(k, None)
    _GROUPS_CACHE[id(store)] = [store, t + GROUPS_TTL_SEC, pol]
    return pol


def group_allowed(pol: Any, gid: Any) -> bool:
    """纯函数：这个群在这份策略下能不能玩（allow 优先 deny；都不在 -> 新群默认）。"""
    g = str(gid if gid is not None else "").strip()
    if not g:
        return True                                            # 拿不到群 ID 就不拦（fail-open）
    p = pol if isinstance(pol, dict) else groups_default()
    if g in (p.get("allow") or []):
        return True
    if g in (p.get("deny") or []):
        return False
    return bool(p.get("new_default"))


def group_ok(store: Any, gid: Any, now: float = 0.0, logger: Any = None) -> bool:
    """③ 按群闸：这个群现在能不能玩。**永不抛**。

    store=None（测试 / 降级）-> True：读不到任何配置就 fail-open（和本文件别处一致），
    否则"kv 挂了"会让**所有群**的玩法一起消失 —— 那是比"多回一句"坏得多的失败。
    """
    if store is None:
        return True
    return group_allowed(groups_policy(store, now, logger), gid)


# ================================================================ 按群的功能开关（2026-10-02 追加：第二级）

#   别的群没关，应该显示启动的。」—— 那排开关原来是**全局**的，切群不变，看着自相矛盾。
#
# 两级语义（**别搞反**）：
#   ① 第一级 = **群总开关** feat:groups（见上）：这个群能不能玩**任何**功能。群关 -> 全部不响应；
#   ② 第二级 = **功能开关** feat:per（这一节）：针对当前这个群，**逐个功能**开 / 关。
#   组合闸：**群开 且 该群该功能开 -> 才响应**；任一关 -> 落回普通 AI。
#
# 配置只存 kv 的**一个键**（不写 config.yaml、也不"每群一个键"—— 键数有界）：
#     feat:per = {"<群ID>": {"blackjack": true, "tarot": false, "checkin": true, "dice": false}}
#   · key 是**页面上那 4 个开关**（switch key），细粒度映射见 PER_SWITCHES
#     （例：tarot 这个开关同时管 tarot:tarot 与 tarot:fortune 两个子命令）；
#   · 值必须是**真的 bool**（面板写的都是 JSON bool）；认不出的一律**当没写过**——
#     坏配置宁可回落全局，也不能被当成"关掉"（否则手抖写坏一个字符 = 某个玩法静默消失）；
#   · **没写过的群 / 功能 -> 回落全局兜底**（features.disabled / features.per / config.yaml）——
#     这就是向后兼容：老配置、老测试、面板没点过的群，行为跟加这个功能之前**完全一样**。
#
# ⚠️ 每条消息都要过这道闸 -> 读 kv 必须带 **5 秒内存缓存**（照 groups_policy 的范式：按 store 身份
#    分键 —— 一个进程/测试会建好几个临时 Store，不分开会串味）。面板写完 -> 最多 5 秒全部生效。

PER_KEY = "feat:per"
PER_TTL_SEC = 5.0

#: 页面开关 key -> 它管的那几个 off 键（元素：feature 名，或 "feature:kind"）。
#: ⚠️ 与 routers/game.py::SWITCHES 的 keys **必须一一对应**（两份实现，回归 test_game_panel.py 对拍）。
PER_SWITCHES = (
    ("blackjack", ("blackjack",)),
    ("tarot", ("tarot:tarot", "tarot:fortune")),
    ("checkin", ("tarot:checkin",)),
    ("dice", ("dice",)),
)
PER_SWITCH_KEYS = dict(PER_SWITCHES)
_PER_CACHE: dict = {}     # id(store) -> [store, 到期时刻, {群ID: {开关key: bool}}]


def _per_bool(v: Any):
    """宽容解析开关值：认 true/false、1/0、yes/no、on/off；**认不出 -> None**（= 当没写过，回落全局）。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    s = str(v if v is not None else "").strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    return None


def per_from(raw: Any) -> dict:
    """kv 原始值（JSON 字符串 / dict）-> {群ID: {开关key: bool}}。

    坏 JSON / 不是 dict / 空 -> {}（**整份当没写过** = 全部回落全局兜底）。
    单个群的值不是 dict、key 不认识、值认不出 -> 那一项丢掉（坏配置宁可回落，不许当"关"）。

    ⚠️ routers/game.py::_per_from 是**同一口径的另一份实现**（页面侧不许 import features.*）——
       回归 test_game_panel.py 有"两边对拍"的断言钉住，别让它漂。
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
    out: dict = {}
    for gid, val in raw.items():
        g = str(gid if gid is not None else "").strip()
        if not g or not isinstance(val, dict):
            continue
        one: dict = {}
        for sk, v in val.items():
            k = str(sk if sk is not None else "").strip()
            if k not in PER_SWITCH_KEYS:
                continue
            b = _per_bool(v)
            if b is not None:
                one[k] = b
        if one:
            out[g] = one
    return out


def per_policy_clear() -> None:
    """清按群功能开关的内存缓存（测试 / 手工排查用；正式路径靠 5 秒 TTL 自然过期）。"""
    _PER_CACHE.clear()


def per_policy(store: Any, now: float = 0.0, logger: Any = None) -> dict:
    """读 feat:per（**5 秒内存缓存**）。store=None / 读失败 / 没这个键 -> {}（= 全部回落全局）。"""
    if store is None:
        return {}
    t = float(now or time.time())
    ent = _PER_CACHE.get(id(store))
    if ent is not None and ent[0] is store and t < ent[1]:
        return ent[2]
    try:
        raw = store.kv_get(PER_KEY, "")
    except Exception as e:                                     # noqa: BLE001
        (logger or log).warning("按群功能开关读取失败（全部回落全局兜底）：%s: %s", type(e).__name__, e)
        return {}
    data = per_from(raw)
    if len(_PER_CACHE) > 8:                                    # 顺手清过期项：测试会建很多临时 Store
        for k in [k for k, v in _PER_CACHE.items() if t >= v[1]]:
            _PER_CACHE.pop(k, None)
    _PER_CACHE[id(store)] = [store, t + PER_TTL_SEC, data]
    return data


def per_of(store: Any, gid: Any, now: float = 0.0, logger: Any = None) -> dict:
    """这个群**显式写过**的开关（返回副本；没写过 -> {}，调用方回落全局）。"""
    g = str(gid if gid is not None else "").strip()
    if not g:
        return {}
    return dict(per_policy(store, now, logger).get(g) or {})


def off_with_group(off: Any, store: Any, gid: Any, now: float = 0.0, logger: Any = None) -> set:
    """把「这个群的功能开关」叠加到全局兜底之上 -> 这个群**实际生效**的 off 集合。

    · kv 里显式写过的（群, 功能）：开 -> 从 off 里摘掉、关 -> 加进 off（**覆盖全局兜底**）；
    · 没写过的群 / 功能：原样保留全局那份 —— 这就是向后兼容（老配置 / 老测试语义不变）。
    store=None / 读不到 -> 原样返回全局那份（**fail-open**，和本文件别处一致）。
    """
    out = set(off or ())
    per = per_of(store, gid, now, logger)
    for sk, on in per.items():
        for k in (PER_SWITCH_KEYS.get(sk) or ()):
            if on:
                out.discard(k)
            else:
                out.add(k)
    return out


# ================================================================ 「这个功能开不开」的唯一出口

#    以前只查了全局 enabled（bot.py::_features_ctx），绕过了**群闸**与**功能闸** ——


#    所以三道闸的**顺序与口径**收进下面两个函数：任何不走 host.run 的功能入口都必须调 feat_on()，
#    **不许自己拼 off_keys / off_with_group** —— 判据分叉就是下一只同类 bug。

def eff_off(cfg: Any, store: Any, gid: Any, now: float = 0.0, logger: Any = None) -> set:
    """这个群**实际生效**的 off 集合 = 全局兜底（off_keys）叠加该群 feat:per（off_with_group）。

    ⚠️ 全项目**只有这一处**拼这两级（host.run 与 feat_on 都走它）—— 别再抄一份。
    """
    return off_with_group(off_keys(cfg), store, gid, now, logger)


def feat_on(cfg: Any, store: Any, gid: Any, name: str, kind: str = "",
            now: float = 0.0, logger: Any = None) -> bool:
    """**这个功能现在开不开** —— 三道闸的唯一实现（顺序与 host.run 里那三道完全一致）。

    ① 全局 features.enabled -> ② 按群 feat:groups（group_ok）-> ③ 该群该功能（eff_off + is_off）。
    store=None（测试 / 降级）-> ②③ 按本文件一贯的 fail-open：读不到配置就不挡。
    用途：**不走 host.run 的功能入口**（现有唯一调用点 = bot.py::_features_ctx，AI 兜底开局）。
    """
    if not enabled(cfg):
        return False
    if not group_ok(store, gid, now, logger):
        return False
    return not is_off(eff_off(cfg, store, gid, now, logger), name, kind)


# ================================================================ 同群同功能冷却（2026-10-04 追加）

#   就被当成指令，又抽一张牌发出去，一直发。硬拦（is_own -> bot.py::handle -> selfmsg.py）是第一道；
#   这里是**第二道**：同一个「群 + 功能(+子命令)」在 N 秒内最多响应一次。


#
# 配置（config.yaml -> features 段；不写就用下面的生产默认）：
#     cooldown_seconds: 60                 # 全局窗口（秒），0 = 关
#     cooldown: {"tarot:tarot": 120}       # 可选：按 "feature" 或 "feature:kind" 覆盖
#     cooldown_force: true                 # ⚠️ 只给测试用，见下
#
# 🔴 为什么**测试进程默认关**：存量功能测试（test_features_tarot / test_feat_use_counting /
#    test_game_panel…）会在**同一秒**里对同一个群连触发同一个功能 —— 那是"多个用例"，不是刷屏。
#    窗口一开这些测试全红，而它们守的是别的东西。所以：
#       · 生产进程（python bot.py）：走配置值（不写 = COOLDOWN_DEFAULT_SEC = 60 秒）；
#       · 测试进程（python tests/.../test_*.py）：恒 0，**除非**显式写 cooldown_force: true ——
#         要验证冷却本身的测试就用后者（tests/pipeline/test_selfmsg_governance.py）。
#
# 存法：kv **一个键** COOLDOWN_KEY = {"<群ID>": {"<feature>:<kind>": ts}}（键数恒为 1、值有界）。
#   ⚠️ 读-判断-写**一气呵成、中间不许 await**（asyncio 单线程 -> 天然原子），照 bump_usage 的范式。
#   ⚠️ 只拦 **parse 那条路（新命令）**；ongoing（局中「要牌/停牌」）**不拦** —— 那是一局的续，
#      被限流这局就打不下去了（那条路另有 is_own 硬拦兜底）。

COOLDOWN_KEY = "feat:cooldown"
COOLDOWN_DEFAULT_SEC = 60.0
COOLDOWN_KEEP_SEC = 86400.0        # 值里只留最近 1 天（写入顺手裁，值大小有界）


def _is_test_process() -> bool:
    """本进程是不是测试。

    ⚠️ 判据**与 prompt_log._is_test_run / brain.is_test_process 同一条**（pytest / argv / 路径）。
       这里只能复刻一份：features/** 不许 import 项目模块（test_features_seam.py A 段守卫）。
       回归里有钉子盯着"两份判据结论一致"（tests/pipeline/test_selfmsg_governance.py）。
    """
    if "pytest" in sys.modules:
        return True
    try:
        a0 = str((sys.argv or [""])[0] or "").replace("\\", "/")
    except Exception:                                          # noqa: BLE001
        return False
    return a0.rsplit("/", 1)[-1].startswith("test_") or "/tests/" in a0


def cooldown_seconds(cfg: Any, name: str = "", kind: str = "", test: Any = None) -> float:
    """这个「功能(+子命令)」的冷却窗口（秒）；0 = 关。

    test=None -> 自动判（测试进程恒 0，除非显式 cooldown_force）；测试可传 test=False 模拟生产。
    读不到 / 坏值 -> 生产默认 60；显式写 0 -> 关（一键回退）。
    """
    if test is None:
        test = _is_test_process()
    sec = _feat_sec(cfg)
    if test and not _g_bool(sec.get("cooldown_force"), False):
        return 0.0
    raw: Any = None
    cd = sec.get("cooldown")
    if isinstance(cd, dict):
        for k in (("%s:%s" % (name, kind)) if kind else "", name):
            if k and k in cd:
                raw = cd[k]
                break
    if raw is None:
        raw = sec.get("cooldown_seconds", COOLDOWN_DEFAULT_SEC)
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return COOLDOWN_DEFAULT_SEC


def _cd_key(name: str, kind: str) -> str:
    return ("%s:%s" % (name, kind)) if kind else str(name)


def cooldown_left(store: Any, gid: Any, name: str, kind: str, sec: float,
                  now: float = 0.0, logger: Any = None) -> float:
    """还剩多少秒（<= 0 = 可以响应）。**只读不写**。store=None / 坏了 -> 0（fail-open）。"""
    if store is None or not gid or sec <= 0:
        return 0.0
    t = float(now or time.time())
    try:
        raw = store.kv_get(COOLDOWN_KEY, "")
        data = json.loads(raw) if str(raw or "").strip() else {}
        if not isinstance(data, dict):
            return 0.0
        last = (data.get(str(gid)) or {}).get(_cd_key(name, kind))
        return max(0.0, float(last or 0) + float(sec) - t)
    except Exception as e:                                     # noqa: BLE001
        (logger or log).warning("冷却读取失败（这一次放行）：%s: %s", type(e).__name__, e)
        return 0.0


def cooldown_arm(store: Any, gid: Any, name: str, kind: str, now: float = 0.0,
                 logger: Any = None) -> bool:
    """命中一次 -> 记下时刻（同群同功能）。永不抛；失败只 warning。

    ⚠️ 读-改-写**中间不许 await**（asyncio 单线程 -> 天然原子），照 bump_usage 的范式。
    """
    if store is None or not gid:
        return False
    t = float(now or time.time())
    try:
        raw = store.kv_get(COOLDOWN_KEY, "")
        try:
            data = json.loads(raw) if str(raw or "").strip() else {}
        except (TypeError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        cutoff = t - COOLDOWN_KEEP_SEC          # 顺手裁：只留最近一天
        out: dict = {}
        for g, one in data.items():
            if not isinstance(one, dict):
                continue
            kept: dict = {}
            for k, v in one.items():
                try:
                    if float(v or 0) >= cutoff:
                        kept[str(k)] = v
                except (TypeError, ValueError):
                    continue
            if kept:
                out[str(g)] = kept
        g0 = str(gid)
        cur = out.get(g0)
        if not isinstance(cur, dict):
            cur = {}
        cur[_cd_key(name, kind)] = t
        out[g0] = cur
        store.kv_set(COOLDOWN_KEY, json.dumps(out, ensure_ascii=False))
        return True
    except Exception as e:                                     # noqa: BLE001
        (logger or log).warning("冷却写入失败（忽略，不影响回复）：%s: %s", type(e).__name__, e)
        return False


def cooldown_hit(cfg: Any, store: Any, gid: Any, name: str, kind: str = "", *,
                 now: float = 0.0, logger: Any = None, test: Any = None) -> bool:
    """**不走 host.run 的功能入口**的一步式闸：冷却中 -> False；否则记下这次并 True。

    现有唯一调用点 = bot.py::_features_ctx（AI 兜底开局）—— 那条路不经过 parse 循环，
    冷却得自己判；判据与 run 里那两行**完全同源**（都走 cooldown_seconds/left/arm），别各写一套。
    """
    sec = cooldown_seconds(cfg, name, kind, test=test)
    if sec <= 0:
        return True
    if cooldown_left(store, gid, name, kind, sec, now, logger) > 0:
        return False
    cooldown_arm(store, gid, name, kind, now, logger)
    return True


# ================================================================ 使用次数（2026-10-02 追加；同日第二版改成**有界**）
# 🔴 新格式（**一个键**）：kv: feat:use = JSON
#     {"<群ID>": {"<YYYY-MM-DD>": {"blackjack": n, "blackjack:start": n, "tarot": n,
#                                  "tarot:tarot": n, "tarot:checkin": n, "dice": n, "sum": n}}}
#   · 每个命中记两个桶：feature 名 + "feature:kind"（后者给页面拆分显示）；
#     **"sum" = 当天这个群命中了几次**（一次命中同时写 feature 与 feature:kind 两个桶，
#     所以 sum ≠ 桶的总和 —— 它是给「逐日表只列有玩的那天」用的那个数）。
#   · **只保留最近 USE_KEEP_DAYS(30) 天**：每次写入顺手裁掉更早的日期（滚动窗口）。

#     feat:use:<群ID>:<日期> 是**每群每天一个新键**，而 kv 没有删除接口（墓碑只清值、行还在）
#     -> 一年后 = 365 x 群数 行永远留着。现在键数恒为 1、值大小 = 群数 x 30 天。
#   · 兼容老键：老的 feat:use:<群ID>:<日期> **不删**（也删不掉）、**也不双写**（双写会翻倍）——
#     读取方（routers/game.py::_scan_usage）把 30 天内的老键**合并**进来；本文件只写新键。

USE_KEY = "feat:use"                 # 新：**一个键**（滚动窗口，见上）
USE_KEEP_DAYS = 30                   # 只保留最近 30 天（与 routers/game.py::USE_KEEP_DAYS 对齐）
_DAY_FMT = "%Y-%m-%d"


def day_str(now: float = 0.0) -> str:
    """本地日期 YYYY-MM-DD（口径同 features/tarot 的 commands._day_str）。"""
    return time.strftime(_DAY_FMT, time.localtime(float(now or time.time())))


def usage_key(gid: Any, day: str) -> str:
    """**老格式**的键（每群每天一个）—— 只留给读取方做兼容合并，写入一律走 USE_KEY。"""
    return "feat:use:%s:%s" % (str(gid or ""), day)


def usage_cutoff(day: str, keep: int = USE_KEEP_DAYS) -> str:
    """滚动窗口**最早那一天**（含）：day - (keep-1) 天；day 解析不了 -> ""（调用方当"没有窗口"）。"""
    try:
        d = datetime.strptime(str(day), _DAY_FMT).date()
    except (TypeError, ValueError):
        return ""
    return (d - timedelta(days=max(1, int(keep)) - 1)).isoformat()


def usage_trim(data: Any, day: str, keep: int = USE_KEEP_DAYS) -> dict:
    """把使用计数裁到 [day-(keep-1), day] 这个滚动窗口（**写的时候顺手做**）。

    ⚠️ 裁的是**整份**（所有群）：顺手把不玩了的群也裁掉，值大小才真的封顶。
    ⚠️ 未来日期（时钟跳变 / 手写脏数据）也裁掉 —— 它永远不在"最近 N 天"里。
    ⚠️ 认不出的结构（某个群的值不是 dict）**原样留着**：宁可占一点空间，也不猜着删。
    """
    cut = usage_cutoff(day, keep)
    today = str(day)
    out: dict = {}
    for gid, days in (data or {}).items():
        if not isinstance(days, dict):
            out[str(gid)] = days
            continue
        kept: dict = {}
        for d, bucket in days.items():
            ds = str(d or "")
            if cut and (ds < cut or ds > today):
                continue
            kept[ds] = bucket
        if kept:
            out[str(gid)] = kept
    return out


def bump_usage(store: Any, gid: Any, name: str, kind: str = "", now: float = 0.0,
               logger: Any = None) -> bool:
    """命中一次 -> 当天计数 +1。返回是否写成功（失败只 warning，**绝不影响回复**）。

    🔴 写的是**一个键** USE_KEY（不是老的"每群每天一个键"），顺手把窗口外的日期裁掉。
    ⚠️ 「读-改-写」从 kv_get 到 kv_set 之间**一口气做完、中间不许 await** —— asyncio 单线程，
       这一串就是天然原子的（同群另一个玩家插不进来）。所以这里**不许**改成 to_thread。
    store 为 None（测试/降级）、群或名字为空 -> 直接不记（fail-open）。
    """
    if store is None or not gid or not name:
        return False
    try:
        day = day_str(now)
        raw = store.kv_get(USE_KEY, "")
        try:
            data = json.loads(raw) if str(raw or "").strip() else {}
        except (TypeError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data = usage_trim(data, day)                  # 先裁：键数恒为 1、值大小有界
        g = str(gid)
        days = data.get(g)
        if not isinstance(days, dict):
            days = {}
        data[g] = days
        bucket = days.get(day)
        if not isinstance(bucket, dict):
            bucket = {}
        days[day] = bucket

        def _inc(k: str) -> None:
            try:
                bucket[k] = int(bucket.get(k) or 0) + 1
            except (TypeError, ValueError):
                bucket[k] = 1

        _inc(str(name))
        if kind:
            _inc("%s:%s" % (name, kind))
        _inc("sum")                                   # 当天这个群的命中次数（逐日表过滤用）
        store.kv_set(USE_KEY, json.dumps(data, ensure_ascii=False))
        return True
    except Exception as e:                                     # noqa: BLE001
        (logger or log).warning("使用计数失败（忽略，不影响回复）：%s: %s", type(e).__name__, e)
        return False


def _gid_lock(gid: Any):
    """每群一把 asyncio.Lock（**同一进程内**有效；娱乐功能不需要跨进程互斥）。

    ⚠️ 只在**同一个事件循环**里用（bot 与 webapp 共用一个 loop）。用不到就永远没人抢，
       所以"多给一把锁"没有代价 —— 比让 feature 自己去造锁（然后两个 feature 各锁一个）
       安全得多。
    """
    key = str(gid or "")
    lk = _LOCKS.get(key)
    if lk is None:
        lk = asyncio.Lock()
        _LOCKS[key] = lk
    return lk


class _Kv:

    __slots__ = ("_store",)

    def __init__(self, store: Any) -> None:
        self._store = store

    def get(self, key: str, default: Any = "") -> Any:
        return self._store.kv_get(key, default)

    def set(self, key: str, value: Any) -> Any:
        return self._store.kv_set(key, value)


def load(logger: Any = None) -> list:
    """发现 feature（**永不抛**；坏掉的只 warning）。"""
    global _CACHE
    if _CACHE is None:
        from games import registry
        _CACHE = registry.load(logger or log)
        (logger or log).info("🧩 features 已加载：%s",
                             [getattr(f, "name", "?") for f in _CACHE] or "（空）")
    return _CACHE


def _blank(rep: Any) -> bool:
    """判断"这次 feature 什么话都没说"（None，或 text / hint 都为空）。

    ⚠️ 加固（2026-10-02，对抗式验证抓到）：feature 返回**空的 Reply()** 时，bot.py 那边
       `_rep is not None` 成立 -> 走 `_send(getattr(_rep, "text", ""))` -> 发了个空串
       （_send 会把空串丢掉），**既没有回复、也没有落回 AI** —— 用户这条提问就被静默吞了。
       所以"空"必须在**接缝这一层**当成 None：继续试下一个 feature，最后落回 AI。
    ⚠️ 纯空白也算空（发出去和没说话一样）；prompt_log / 日志里能靠 warning 看出是谁干的。
    """
    if rep is None:
        return True
    text = str(getattr(rep, "text", "") or "")
    hint = str(getattr(rep, "hint", "") or "")
    # ⚠️ image（2026-10-04 加）也算"有话要说"：只发图、没有文字也是一次有效回复
    #    （漏了它 -> 只带图的 Reply 被当成空 -> 继续试下一个 feature -> 图永远发不出去）。
    image = str(getattr(rep, "image", "") or "")
    return not text.strip() and not hint.strip() and not image.strip()


async def send_reply_image(rep: Any, gid: Any, label: Any, tx: Any, logger: Any = None,
                          *, on_image: Any = None) -> bool:

    path = str(getattr(rep, "image", "") or "")
    if not path or tx is None:
        return False
    lg = logger or log
    try:
        p = Path(path)
        if not p.is_file():
            lg.warning("[%s] 要发的图片不存在（跳过发图，文字照发）：%s", label, p)
            return False
        await asyncio.sleep(random.uniform(0.6, 1.4))
        ok = await tx(gid, str(p))
        if ok:
            lg.info("[%s] 🖼️ 已发图：%s", label, p.name)
            if on_image is not None:
                try:
                    on_image(gid, str(p), str(getattr(rep, "image_note", "") or ""))
                except Exception as e:                         # noqa: BLE001
                    lg.warning("[%s] 发图记历史失败（不影响发送）：%s: %s", label, type(e).__name__, e)
        else:
            lg.warning("[%s] 发图失败（不影响文字回复）：%s", label, p.name)
        return bool(ok)
    except Exception as e:                                     # noqa: BLE001
        lg.warning("[%s] 发图异常（不影响文字回复）：%s: %s", label, type(e).__name__, e)
        return False


async def run(store: Any, st: Any, speaker: str, question: str, brain: Any,
              *, send: Any, cfg: Any, send_image: Any = None, logger: Any = None,
              on_image: Any = None) -> Optional[Any]:

    lg = logger or log
    if not enabled(cfg):
        return None
    # ③ **按群闸**（2026-10-02 追加）：不在允许范围的群 -> 直接落回普通聊天（0 开销）。
    #    ⚠️ 位置在 load() 之前：这道闸是**每群一份**的配置，读 kv 有 5 秒缓存 ≈ 0 开销；
    #       放前面还省掉了 feature 列表的发现。顺序：全局 -> 群 -> 功能（三道都要满足）。
    gid = getattr(st, "gid", "")
    if not group_ok(store, gid, logger=lg):
        return None
    try:
        feats = load(lg)
    except Exception as e:                                     # noqa: BLE001
        lg.warning("features 加载失败（忽略，不影响回复）：%s: %s", type(e).__name__, e)
        return None
    if not feats:
        return None
    try:
        from games.contract import FeatureCtx
    except Exception as e:                                     # noqa: BLE001
        lg.warning("features 契约导入失败（忽略）：%s: %s", type(e).__name__, e)
        return None

    label = getattr(st, "label", "")
    # ④ **按群的功能开关**（2026-10-02 第四件事）：全局兜底之上，叠加这个群在 kv 的 feat:per 里
    #    显式写过的开关（写过的**覆盖**全局；没写过的群 / 功能 -> 原样回落全局，向后兼容）。
    #    读带 5 秒缓存 ≈ 0 开销。组合闸：群总开关（上面那道）开 **且** 该群该功能开 -> 才响应。
    off = eff_off(cfg, store, gid, logger=lg)    # 唯一口径：AI 兜底那条路走 feat_on()，同一套判据

    async def _send(text: str) -> None:
        await send(st, speaker, text, question)

    # ⚠️ kv 是**同步**短包装（见 _Kv）：feature 里的「读-判断-写」中间不许 await，天然原子。
    #    store=None（测试/降级）时给 None —— feature 必须 fail-open，不许把回复卡死。
    ctx = FeatureCtx(store=store, send=_send, cfg=(cfg or {}).get("features") or {}, log=lg,
                     gid=gid, speaker=speaker, label=label, brain=brain,
                     kv=(_Kv(store) if store is not None else None),
                     lock=_gid_lock(gid), now=time.time())

    # ---- ongoing 钩子：**活跃状态优先**（2026-10-02）----
    #   语义：**只有真有活跃状态时才返回非 None**（例：某局牌还在等这个人下注）。
    #        返回 None = "这事跟我无关" -> 放行给下面的命令词表；
    #        若不管有没有状态都返回 Reply，就会把后面的 feature 全拦掉（签到被一局没在玩的游戏吃掉）。
    #   顺序：排在 parse 循环**之前** —— 状态机里的"下一步"优先级高于命令词表。
    for f in feats:
        hook = getattr(f, "ongoing", None)
        if hook is None:
            continue
        if is_off(off, getattr(f, "name", "?")):
            continue                     # ⑤/⑧ 关掉的（含"这个群关掉的"）连 ongoing 都不跑
        try:
            rep = await hook(ctx, question)
        except Exception as e:                                 # noqa: BLE001
            lg.warning("feature %s ongoing 失败（跳过它，继续试下一个）：%s: %s",
                       getattr(f, "name", "?"), type(e).__name__, e)
            continue
        if _blank(rep):
            # ⚠️ 空 Reply 同上：不拦（返回 None 才是"与我无关"的正常写法）
            if rep is not None:
                lg.warning("feature %s ongoing 返回空 Reply（当成没命中，继续试下一个）",
                           getattr(f, "name", "?"))
            continue
        bump_usage(store, gid, getattr(f, "name", ""), "", ctx.now, lg)   # ⑥ 命中计数
        await send_reply_image(rep, gid, label, send_image, lg,           # ⑩ 先发图 + ⑫ 记历史
                               on_image=on_image)
        return rep

    for f in feats:
        name = getattr(f, "name", "?")
        if is_off(off, name):
            continue                     # ⑤/⑧ 关掉的 feature（含"这个群关掉的"）连 parse 都不试
        try:
            cmd = f.parse(question)
        except Exception as e:                                 # noqa: BLE001
            lg.warning("feature %s 解析失败（忽略）：%s: %s", name, type(e).__name__, e)
            continue
        if not cmd:
            continue
        kind = cmd_kind(cmd)                                   # ⑤ 子命令开关（例："tarot:checkin"）
        if is_off(off, name, kind):
            continue
        # ⑪ 同群同功能冷却：**只在解析命中之后、真执行之前**判（解析不花钱，别白拦）
        _cd = cooldown_seconds(cfg, name, kind)
        if _cd > 0 and cooldown_left(store, gid, name, kind, _cd, ctx.now, lg) > 0:
            lg.info("feature %s%s 冷却中（同群 %.0f 秒内只响应一次）-> 这条不响应",
                    name, (":" + kind) if kind else "", _cd)
            continue
        try:
            rep = await f.handle(ctx, cmd)
        except Exception as e:                                 # noqa: BLE001
            # ⚠️ 一个 feature 抛异常 -> **只跳过它**，后面还有机会
            #    （对抗式验证抓到：原来这里直接 return，等于第一个 feature 抛了就整层失效）
            lg.warning("feature %s 执行失败（跳过它，继续试下一个）：%s: %s",
                       name, type(e).__name__, e)
            continue
        if _blank(rep):
            # ⚠️ 空 Reply（text / hint 都空）会被 bot 当成"命中" -> _send("") -> **这条提问静默消失**
            #    （对抗式验证抓到，加固 2026-10-02）。当成没命中：继续试下一个，最后落回 AI。
            #    rep is None 是正常情况（"我看懂了但这次不说话"），不 warning；空 Reply 才 warning。
            if rep is not None:
                lg.warning("feature %s 返回空 Reply（当成没命中，继续试下一个）", name)
            continue
        # 到这里 rep 一定是"有话要说"的 Reply
        bump_usage(store, gid, name, kind, ctx.now, lg)         # ⑥ 命中计数
        if _cd > 0:
            cooldown_arm(store, gid, name, kind, ctx.now, lg)   # ⑪ 命中才上锁（关掉时一个字都不写）
        await send_reply_image(rep, gid, label, send_image, lg,  # ⑩ 先发图（塔罗牌面）+ ⑫ 记历史
                               on_image=on_image)
        return rep
    return None
