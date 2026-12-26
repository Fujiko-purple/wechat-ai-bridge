# -*- coding: utf-8 -*-


import argparse
import asyncio
import logging
import re
import sqlite3
import sys
import time
import types

try:                       # 🔴 task-107：能记就记（没装也不影响动态生成）
    from prompts import prompt_log
except Exception:          # noqa: BLE001
    prompt_log = None
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from legacy_paths import CONFIG_PATH, DATA_DIR, DEFAULTS_DIR, V2_ROOT

import yaml
from openai import AsyncOpenAI

# 🔴 2026-12-01：画像里的 `- wxid：` 行只给本模块的 member_wxids() 用；
#    喂给模型的「静态画像」要剥掉（模型看 wxid 没有意义）。llm.context 无重依赖，可顶层引。
from llm.context import strip_wxid_lines


#    「LLM 失败」的原因打到了 stdout，而 bot.log 里只剩下一句「失败」。
#    复用 bot 的 logger（名字就是 'bot'），这样它才真的进日志文件。
_log = logging.getLogger("bot")

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

try:
    CFG = yaml.safe_load((CONFIG_PATH).read_text(encoding="utf-8")) or {}
except Exception as _e:
    print(f"[warn] 读 config.yaml 失败：{type(_e).__name__} {_e}")
    CFG = {}

CAT_MEMBER = "群成员"
CAT_DIGEST = "群成员动态"


def resolve_ref_ts(ref_ts: int, all_msgs: list, args=None, env=None) -> tuple:
    """🔴 task-155：解析「参考时间」（= 窗口落在哪个月）。返回 (ref_ts, 错误, 月份)。

    ⚠️ 抽成**纯函数**是为了能断言 —— 那个坑正是「逻辑对了、入口没接线」：
    month 不显式（忘了设/被别处覆盖）就会**悄悄退回**「最后一条消息所在月」。
    ⭐ 现在回填 14 个月全靠它切 -> 必须有断言盯着（见 tests/test_digest_month.py）。
    """
    import os as _os
    # ⚠️ args 既可能是 **dict**（内部 _opts 造的那个）也可能是 namespace —— 两种都要认
    if isinstance(args, dict):
        _argm = str(args.get("month") or "")
    else:
        _argm = str(getattr(args, "month", "") or "")
    _mo = (_argm
           or (_os.environ if env is None else env).get("WXBOT_DIGEST_MONTH", "")
           or "").strip()
    if not _mo:
        return int(ref_ts or 0), "", ""
    _in = [int(m.get("ts") or 0) for m in all_msgs
           if time.strftime("%Y-%m", time.localtime(int(m.get("ts") or 0))) == _mo]
    if not _in:
        return int(ref_ts or 0), "%s 这个月没有消息" % _mo, _mo
    return max(_in), "", _mo


def _month_bounds(ts: int) -> tuple:
    """🔴 task-155（用户要「按时间段留档」）：**严格按月切** -> (起始, 结束, "YYYY-MM")。

    ⚠️ 严格 = 该月 1 日 00:00:00 ~ 该月最后一天 23:59:59（两边都卡死）。
    为什么不把「上月尾巴」并进来：那样 8 月条和 9 月条会**重复同一批事**；
    而 8 月那条会由回填从 messages **重建**（原始数据都在）-> 不需要借尾巴。
    ⚠️ 用**本地时区**（ts 存的就是本地时间，和 fmt_ts / 网页一致）。
    """
    import calendar as _cal
    import time as _t
    lt = _t.localtime(int(ts or 0))
    start = int(_t.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 0, 0, 0, -1)))
    last_day = _cal.monthrange(lt.tm_year, lt.tm_mon)[1]
    end = int(_t.mktime((lt.tm_year, lt.tm_mon, last_day, 23, 59, 59, 0, 0, -1)))
    return start, end, "%04d-%02d" % (lt.tm_year, lt.tm_mon)
DEFAULT_GID = str((CFG.get("bot") or {}).get("group_id") or "demo@chatroom")
BOT_NAME = str((CFG.get("bot") or {}).get("name") or "小助手")


def norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "").lower()


def fmt_ts(ts: int) -> str:
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "时间未知"


def parse_json(raw: str):
    """从模型输出里抠 JSON（容忍 markdown 代码块 / 前后废话）"""
    fence = chr(96) * 3
    raw = (raw or "").strip()
    if raw.startswith(fence):
        raw = raw[len(fence):]
    if raw.endswith(fence):
        raw = raw[:-len(fence)]
    raw = raw.strip()
    if raw[:4].lower() == "json":
        raw = raw[4:].strip()
    try:
        import json as _json
        return _json.loads(raw)
    except Exception:
        pass
    start = raw.find("{")
    if start == -1:
        return None
    depth, instr, esc = 0, False, False
    for i, ch in enumerate(raw[start:], start):
        if instr:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                instr = False
            continue
        if ch == '"':
            instr = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    import json as _json
                    return _json.loads(raw[start:i + 1])
                except Exception:
                    return None
    return None


def name_alias_map(profiles: dict) -> dict:

    BAD = ("不适用", "机器人自身", "样本不足", "未知", "待补充", "无")

    def ok(a: str) -> bool:
        return (bool(a) and len(a) <= 12
                and not any(b in a for b in BAD)
                and not re.search(r"[（）()\[\]（）]", a))

    m = {}
    for cur, content in profiles.items():
        if cur == BOT_NAME:
            continue                       # 机器人自己的画像不参与称呼对照
        for line in (content or "").splitlines():
            mm = re.match(r"^- 曾用名：(.*)$", line)
            if mm:
                for old in re.split(r"[、（(]", mm.group(1))[0].split("、"):
                    if ok(old.strip()) and old.strip() != cur:
                        m[old.strip()] = cur
            mm = re.match(r"^- 现用微信昵称：([^（(\s]+)", line)
            if mm and ok(mm.group(1)) and mm.group(1) != cur:
                m[mm.group(1)] = cur
            mm = re.match(r"^- 外号：(.*)$", line)
            if mm:
                for a in re.split(r"[、,，]", mm.group(1)):
                    a = re.sub(r"（.*?）", "", a).strip()
                    if ok(a) and a != cur:
                        m[a] = cur
    return m


def quote_ok(quote: str, evidence: str) -> bool:
    """quote 是否能在证据里逐字找到。

    先整句比；模型偶尔会多抄少抄几个字，退一步取其中**最长的一段 5 字以上连续原文**
    再比 —— 仍然要求逐字命中，不会放过编造。
    """
    q = norm(quote)
    if len(q) >= 4 and q in evidence:
        return True
    runs = sorted(re.findall(r"[\u4e00-\u9fff]{5,}", q), key=len, reverse=True)
    for run in runs[:3]:
        if run in evidence:
            return True
    return False


def fmt_day(ts: int) -> str:
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")
    except Exception:
        return "未知"


# ---------------------------------------------------------------- 取数

def load_all_messages(store, gid: str) -> list:
    """整表拉出来再在内存里筛。store 的冻结接口没有"按人按时间"查询，
    用 recent(n) 拿全量是 API 干净的做法（3.5 万条内存无压力）。"""
    rows = store.recent(gid, 300000)   # 现在库里有 6 万条，上限要够大，别截断
    rows.sort(key=lambda r: int(r.get("ts") or 0))
    return rows


def member_profiles(store, gid: str) -> dict:

    out = {}
    for r in store.kb_list(gid, category=CAT_MEMBER, enabled_only=False):
        if r.get("title"):
            out[r["title"]] = r.get("content") or ""
    return out


def member_wxids(profiles: dict, msgs: list | None = None) -> dict:

    out = {}
    for name, content in (profiles or {}).items():
        m = re.search(r"^-\s*wxid[：:]\s*([A-Za-z0-9_\-]+)", content or "", re.M)
        if m and name:
            out[name] = m.group(1).strip()
    missing = [n for n in (profiles or {}) if n not in out]
    if missing and msgs:
        seen: dict = defaultdict(Counter)
        for m in msgs:
            sp = str(m.get("speaker") or "").strip()
            se = str(m.get("sender") or "").strip()
            if sp and se.startswith("wxid_"):
                seen[sp][se] += 1
        for name in missing:
            c = seen.get(name)
            if c:
                out[name] = c.most_common(1)[0][0]
    return out


def _prev_version(store, title: str) -> str:
    """本月已经写进去的那一版正文（没有就空串）。

    两个用处：① 作为「本月上一版」喂进 prompt 做合并（防漏）；② 判断"本月是不是**已经
    有真摘要**"——有的话降级占位**不准覆盖**它。
    """
    try:
        row = next((r for r in store.kb_list("", category=CAT_DIGEST, enabled_only=False)
                    if r.get("title") == title), None)
        return str((row or {}).get("content") or "")
    except Exception as e:                                    # noqa: BLE001
        _log.warning("读本月上一版失败（当没有）：%s", e)
        return ""


def _index_messages(all_msgs: list, profiles: dict, aliases: dict,
                    since: int, until: int) -> tuple:

    wx2name: dict = {}
    for n, w in member_wxids(profiles, all_msgs).items():
        wx2name.setdefault(w, n)
    name2canon = dict(aliases or {})
    for n in profiles:
        name2canon.setdefault(n, n)

    def owner(m: dict) -> str:
        w = str(m.get("sender") or "").strip()
        if w and w in wx2name:
            return wx2name[w]
        sp = str(m.get("speaker") or "").strip()
        return name2canon.get(sp, sp)

    counts = Counter(owner(x) for x in all_msgs)
    by_speaker = defaultdict(list)
    for m in all_msgs:
        t0 = int(m.get("ts") or 0)
        if since <= t0 <= until:                  # ⭐ 严格在**本月**之内
            by_speaker[owner(m)].append(m)
    return by_speaker, counts, owner


def _last_day(all_msgs: list, owner, name: str) -> str:
    """这个人最后一次发言是哪天（占位标记里用；没有就空串，绝不抛）。"""
    try:
        mine = [x for x in all_msgs if owner(x) == name]
        return fmt_day(int(mine[-1].get("ts") or 0)) if mine else ""
    except Exception:                                         # noqa: BLE001
        return ""


def _short_marker(ym: str, since: int, until: int, n: int,
                  threshold: int, last_day: str) -> str:

    return ("【待重跑 · 不是摘要】本月 %s（%s ~ %s）他在这个窗口里只有 %d 条发言"
            "——%s。等他重新开口后会自动被真摘要替换。"
            % (ym, fmt_day(since), fmt_day(until), n,
               ("他最后一次发言是 %s" % last_day) if last_day else "他在库里没有任何发言"))


def kb_blob(store, gid: str) -> str:
    """群知识库全文，给模型理解梗/游戏/赛事用的"""
    parts = []
    for r in store.kb_list(gid, enabled_only=False):
        if r.get("category") in (CAT_DIGEST,):
            continue
        parts.append(f"{r.get('title')}：{r.get('content')}")
    return "\n".join(parts)


# ---------------------------------------------------------------- LLM

# 提示词两层文件（2026-10-06 用户拍板「自定义全落 data/ 下方便统一管理」—— 和
# kb_plan_sys.txt / tail_reminder.txt 完全同构，不再走 kv）：
#   · 你的自定义 = data/digest_prompt.md（管理台保存就写它；清空保存 = 删掉它）
#   · 出厂默认   = defaults/digest_prompt.md（原文一字没改；「恢复出厂」的回退参照）
# 🔴 生效方式 = **每轮 generate 现读**（保存下一次刷新即生效，不用重启、不用任何缓存失效动作）；
#    两层都没有 -> 内置兜底，绝不空转。
_DIGEST_FILE = DEFAULTS_DIR / "digest_prompt.md"
DIGEST_DATA_FILE = DATA_DIR / "digest_prompt.md"


def digest_prompt() -> str:
    """当前生效的群成员动态系统提示词：data 自定义 > 出厂文件 > 内置兜底。失败一律回落，绝不抛。"""
    for f in (DIGEST_DATA_FILE, _DIGEST_FILE):
        try:
            if f.is_file():
                txt = f.read_text(encoding="utf-8").rstrip("\r\n")
                if txt.strip():
                    return txt
        except OSError as e:                                  # noqa: BLE001
            _log.warning("读 %s 失败（试下一层）：%s", f.name, e)
    return _DIGEST_PROMPT_FALLBACK


def reset_factory_prompt(text: str) -> None:
    """把 text **写为新出厂基线**（管理台【同步到出厂】用，2026-10-06 用户要求）。

    · 用户的痛点：改了 N 版后点「恢复出厂默认」，回去的永远是最老的原版 —— 等于没有真正的
      「我认可的版本」。这个函数 = 「认可当前内容为新基线」：defaults 更新成 text。
    · 同时删掉自定义文件 —— 刚认可的内容就是新出厂，自定义文件使命完成；不删的话
      界面会一直显示「（自定义）」，其实内容和出厂一字不差（状态最干净）。
    · 之后无论再改多少次、改多坏，「恢复出厂默认」回去的都是这份 ✓
    · ⚠️ defaults 在 git 里 —— 被覆盖后 git diff 可见、可版本回退（真反悔门在 git，不在管理台）。
    """
    t = str(text or "")
    if not t.strip():
        raise ValueError("新出厂基线的内容不能为空")
    _DIGEST_FILE.parent.mkdir(parents=True, exist_ok=True)
    _DIGEST_FILE.write_text(t, encoding="utf-8")
    DIGEST_DATA_FILE.unlink(missing_ok=True)


# 内置兜底：出厂文件也读不到时用（防"文件被删 -> 提示词变空、摘要全废"）。不是日常来源。
_DIGEST_PROMPT_FALLBACK = (
    '你在为一个微信群的成员维护"这个人最近在干嘛"的记忆摘要。只根据给出的材料写 100~200 字摘要，'
    '一个字都不许编、不许推测；每个具体事实都要能在材料里逐字找到出处。'
    '输出 JSON：{"summary": "…", "facts": [{"claim": "…", "quote": "逐字原文"}]}。只输出 JSON。'
)


_CEIL = 16000          # 预算天花板（也是默认值）


def _chain_head(settings: dict) -> dict:
    """主链第一家（= ai_settings 里的 current 服务商 + current 模型）。

    🔴 task-145：给"群成员动态跟故障转移顺序"用 —— 它没有换家循环，只能取链头。
    找不到就返回 {}（调用方保持原样，绝不因此跑不了）。
    """
    try:
        provs = (settings or {}).get("providers") or []
        pid = str((settings or {}).get("active_provider") or "").strip()
        p = next((x for x in provs if isinstance(x, dict) and str(x.get("id") or "") == pid),
                 next((x for x in provs if isinstance(x, dict)
                       and x.get("enabled") is not False), None))
        if not p:
            return {}
        mid = str((settings or {}).get("active_model") or "").strip()
        if not mid:
            mids = [str(m.get("id")) for m in (p.get("models") or [])
                    if isinstance(m, dict) and m.get("id")]
            mid = mids[0] if mids else ""
        return {"base_url": str(p.get("base_url") or ""),
                "api_key": str(p.get("api_key") or ""), "model": mid,
                "label": "%s｜%s" % (p.get("name") or p.get("id") or "?", mid or "?")}
    except Exception:                                         # noqa: BLE001
        return {}


def _configured_head(settings: dict, key: str = "digest") -> dict:

    try:
        import llm.brain as _b
        st = dict(settings or {})
        aux = dict(st.get("aux") or {})
        conf = dict(aux.get(key) or {})
        if not str(conf.get("provider") or "").strip():
            return {}
        conf.pop("mode", None)      # 去掉 chain，借 resolve_aux 的"指定单家"分支解析
        aux[key] = conf
        st["aux"] = aux
        r = _b.resolve_aux(st, key, base_url="", api_key="", model="")
        if r.get("configured") and r.get("base_url") and r.get("model"):
            return {"base_url": r["base_url"], "api_key": r["api_key"],
                    "model": r["model"], "label": r.get("label") or r["model"]}
    except Exception as e:                                    # noqa: BLE001
        _log.warning("解析 digest 链头失败（按主链跑）：%s", e)
    return {}


def digest_ai_config(base_url: str, api_key: str, model: str) -> dict:
    """群成员动态用哪家（task-143）：aux.digest 优先，空 = 跟主家。

    ⚠️ brain 是重模块，而且 **brain 会 import 本模块** -> 这里**函数内 import**，避免循环导入。
    任何异常都回落"跟主家"（绝不让动态因为配置读不出来而跑不了）。
    """
    try:
        import llm.brain as _b
        st = _b.read_ai_settings()
        a = _b.resolve_aux(st, "digest", base_url=base_url, api_key=api_key, model=model)
        if a.get("mode") == "chain":
            # 🔴 task-145：mode=chain（用户要"跟故障转移顺序"）。
            #    ⚠️ **这一条和滚动摘要不一样**：群成员动态是**自己建 AsyncOpenAI**、
            #       没有 _chat 那套故障转移循环 -> "跟链"只能落到**链头**：
            #       ai_settings 里的 current 服务商 + current 模型（= 主链第一家）。
            #       真要做到"依次轮询"，得给它加一层换家重试 —— 那是另一个改动，先不做。
            head = _chain_head(st)
            if head:
                a.update(head)          # base_url/model 仍填链头（仅供显示/兜底）
            # 🔴 task-146：现在**真的**按链轮询了（走 brain._chat 的故障转移）->
            #    label 如实写"按链轮询"；链头信息另外给，前端想问"第一个是哪个"用得上。
            a["label"] = "跟故障转移顺序（按链轮询）"
            a["chain_head"] = head or {}
        return a
    except Exception as e:                                # noqa: BLE001
        _log.warning("解析 aux.digest 失败（跟主家）：%s", e)
        return {"base_url": base_url, "api_key": api_key, "model": model,
                "fallback_to_main": True, "label": "", "configured": False}


def _make_chain_chat(store, group_id: str, log_fn=print):
    """mode=chain：给群成员动态造一个**走 brain 同一套故障转移**的调用函数。

    🔴 task-146（用户核心诉求：「多来源轮询，保证能回」）：
       摘要那条路本来就按链轮询，动态这条原来只能落链头（它自己建 AsyncOpenAI）——
       这是**不对称**。这里**复用 brain._chat**（不写第二套故障转移实现），
       于是链、重试、用量记账、prompt 记录全都和主回复一致。

    ⚠️ brain 会 import 本模块 -> 函数内 import，避免循环。
    ⚠️ 失败**不抛**（和主回复一样：链走完还失败就交给上层，别把整轮动态搞崩）。
    """
    try:
        import llm.brain as _b
        b = _b.Brain(dict(CFG.get("ai") or {}),
                     persona_path=str(DATA_DIR / "persona.md"),        # 唯一来源（defaults 那份只是模板）
                     kb_dir=str(DEFAULTS_DIR / "knowledge"), store=store)
    except Exception as e:                                    # noqa: BLE001
        _log.warning("构造故障转移调用失败（退回单家）：%s", e)
        return None

    # 🔴 链头（可配；**不配 = 行为完全不变**）：aux.digest.provider/model 即使
    #    mode=chain 也生效（resolve_aux 的 chain 分支会提前 return，见 _configured_head）。
    # 2026-10-09（收敛②）：改用 resolve_aux 的**自定义链** —— 与滚动摘要、检索规划同一个口径：
    #   aux.digest.chain 有内容 -> 按用户排的顺序依次试（brain._chat_chain）；
    #   没配 -> _chain 为空，走下面原来的「链头 + 主链」行为，一字不变。
    _chain = []
    try:
        _auxd = _b.resolve_aux(_b.read_ai_settings(), "digest")
        _chain = list(_auxd.get("chain") or [])
        _head = (_configured_head(_b.read_ai_settings()) if not _chain else {})
    except Exception:                                         # noqa: BLE001
        _head = {}
    if _chain:
        log_fn("🧩 群成员动态按**自定义链**依次试 %d 家：%s"
               % (len(_chain), " -> ".join(str(x.get("label") or "?") for x in _chain)))
    elif _head:
        log_fn("🧩 群成员动态链头：先试「%s」，失败再按主链轮询" % _head["label"])

    def _record_ok(resp, prov) -> None:

        try:
            b._record_usage(resp, "digest", group_id=str(group_id or ""),
                            model=str((prov or {}).get("model") or ""),
                            provider=str((prov or {}).get("name") or ""), ok=True)
        except Exception as e:                                # noqa: BLE001
            _log.warning("digest 记账失败（不影响生成）：%s", e)

    async def _chain_chat(messages, **kw):
        kw.setdefault("kind", "digest")
        if group_id:
            kw.setdefault("group_id", group_id)
        if _chain:
            # 自定义链：按用户顺序依次试；全挂**照旧**退回主链轮询（不丢故障转移）
            try:
                resp, prov = await b._chat_chain(messages, _chain, aux_key="digest", **kw)
                _record_ok(resp, prov)
                return resp, prov
            except Exception as e:                            # noqa: BLE001
                _log.warning("digest 自定义链全挂（%s）-> 退回按主链轮询", type(e).__name__)
        if _head:
            # 先试链头（只这一次）；失败**照旧**按主链轮询 -> 不丢故障转移
            try:
                resp, prov = await b._chat(
                    messages, only_provider=(_head["base_url"], _head["api_key"],
                                             _head["model"]), **kw)
                _record_ok(resp, prov)
                return resp, prov
            except Exception as e:                            # noqa: BLE001
                _log.warning("digest 链头「%s」失败（%s）-> 退回按主链轮询",
                             _head.get("label") or "?", type(e).__name__)
        resp, prov = await b._chat(messages, **kw)
        _record_ok(resp, prov)
        return resp, prov

    return _chain_chat


async def llm_json(ai, model: str, system: str, user: str,
                   max_tokens: int = _CEIL, tries: int = 2, chain_chat=None,
                   meta: dict | None = None) -> dict:
    # 🔴 task-124：预算**自适应**。会思考的模型把 token 全花在 reasoning 上时，
    #    content 会是空的（finish_reason=length）—— 这时**别只重试同样的预算**，

    # 🔴 task-135（边界审计，三处静默失败一起修）：
    #    · max_tokens=None/<=0 -> 归一成天花板（原来直接 TypeError 崩）
    #    · tries<=0 -> 归一成 1（原来**一次都不调**、静默返回 {}）
    #    · 加倍**不再吃掉唯一那次重试**（原来 tries=1 时加倍完就结束 -> 静默丢记录）
    #      -> 加倍成功后**额外**多给一次机会（最多多一次）
    try:
        budget = int(max_tokens)
    except (TypeError, ValueError):
        budget = 0
    # 🔴 2026-11-14（用户定）：**传 0 = 不设输出上限**，由模型自己决定（= 它的最大输出）。
    #    只有显式给了正数才发 max_tokens 字段。
    _no_cap = budget <= 0
    if _no_cap:
        budget = _CEIL
    tries = max(1, int(tries or 1))
    _bumped = False
    _bonus = 0
    attempt = -1
    while True:
        attempt += 1
        if attempt >= tries + _bonus:
            break
        # 🔴 task-107：群成员动态也进 prompt 记录（kind=digest）——
        #    用户要看"它每次基于什么提示词和上下文回答"，动态这条也算；

        #    prompt_log 内部只入队（微秒级）+ 测试进程自动改写临时目录，失败也绝不抛。
        _rec = {"kind": "digest", "group": "", "speaker": "", "provider": "",
                "model": model, "attempt": attempt + 1, "attempts": [], "tools": [],
                "chars": len(system or "") + len(user or ""),
                "msgs": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
                "reply": "", "ok": False, "error": "", "usage": None, "elapsed": 0.0}
        _t0 = time.time()
        try:
            _msgs = [{"role": "system", "content": system},
                     {"role": "user", "content": user}]
            _prov = None
            _kw = {"temperature": 0.3 if attempt == 0 else 0.1}
            if not _no_cap:
                _kw["max_tokens"] = budget
            if chain_chat is not None:
                # 🔴 task-146：复用 brain 的故障转移（链里各家依次试，成功即止）
                resp, _prov = await chain_chat(_msgs, **_kw)
            else:
                resp = await ai.chat.completions.create(model=model, messages=_msgs, **_kw)
            if _prov:
                # 记下**真正回答的那家**（用量页/排查都用得上）
                _rec["provider"] = str((_prov or {}).get("name") or "")
                _rec["model"] = str((_prov or {}).get("model") or model)
            _content = resp.choices[0].message.content or ""
            _finish = getattr(resp.choices[0], "finish_reason", "") or ""
            _reason = getattr(resp.choices[0].message, "reasoning_content", None) or ""
            _u = getattr(resp, "usage", None)
            _rec.update({"ok": True, "reply": _content[:4000],
                         "elapsed": round(time.time() - _t0, 2),
                         "usage": ({"prompt": getattr(_u, "prompt_tokens", None),
                                    "completion": getattr(_u, "completion_tokens", None),
                                    "total": getattr(_u, "total_tokens", None)}
                                   if _u is not None else None)})
            obj = parse_json(_content)
            if isinstance(obj, dict):
                _record_prompt(_rec)
                # 🔴 2026-11-14（用户）：写库要记下**真正回答的那家/那个模型**，不能显示「—」
                if meta is not None:
                    meta["provider"] = str(_rec.get("provider") or "")
                    meta["model"] = str(_rec.get("model") or model)
                return obj
            # 🔴 task-124 核心：**content 空 + finish_reason=length = 思维链把预算吃光了**

            if not _content.strip() and _finish == "length" and not _bumped and budget < _CEIL:
                _old_b = budget
                budget = min(max(budget * 6, 4000), _CEIL)
                _bumped = True
                _bonus = 1               # 🔴 task-135：加倍**额外**给一次，别吃掉原本的重试
                _rec["error"] = ("content 空（finish_reason=length；思维链 %d 字吃光 %d tokens）"
                                 "-> 预算提到 %d 重试" % (len(_reason), _old_b, budget))
                _log.warning("  [%s] %s", model, _rec["error"])
                _record_prompt(_rec)
                continue
            if not _content.strip():
                _rec["error"] = ("content 空（finish_reason=%s；思维链 %d 字 / 预算 %d）"
                                 % (_finish or "?", len(_reason), budget))
                # ⚠️ 终态失败**也必须喊出来** —— 只在「加倍」那步 warning 的话，
                #    重试再失败就又变静默了（第一次真机跑就是这么漏掉一个人的）。
                _log.warning("  [%s] %s", model, _rec["error"])
            else:
                _rec["error"] = "返回的不是 JSON"
        except Exception as e:
            _rec.update({"error": f"{type(e).__name__}：{e}"[:300],
                         "elapsed": round(time.time() - _t0, 2)})

            _log.warning("  LLM 调用失败：%s %s", type(e).__name__, e)
        _record_prompt(_rec)
    return {}


def _record_prompt(rec: dict) -> None:
    """把一条 digest 调用交给 prompt_log（没装/关掉/出错都静默）。"""
    try:
        if prompt_log is not None:
            prompt_log.record(**rec)
    except Exception:                                        # noqa: BLE001
        pass


def grounding_ratio(summary: str, evidence: str) -> float:
    """摘要的"落地率"：摘要里的 2~3 字片段有多大比例能在材料里找到。

    这是个**防编造**的自动闸门：编出来的内容（人名、赛事、事情）几乎不可能
    在材料里命中，落地率会明显掉下来。
    """
    grams = set()
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", summary or ""):
        for n in (2, 3):
            for i in range(len(run) - n + 1):
                grams.add(run[i:i + n])
    if not grams:
        return 1.0
    hit = sum(1 for g in grams if g in evidence)
    return hit / len(grams)


def sample_messages(msgs: list, cap: int) -> list:
    """发言太多时按时间均匀抽样，既覆盖整段时间又控制 prompt 长度"""
    if cap <= 0 or len(msgs) <= cap:
        return msgs
    step = len(msgs) / float(cap)
    return [msgs[min(len(msgs) - 1, int(i * step))] for i in range(cap)]


async def build_digest(ai, model: str, name: str, profile: str, msgs: list,
                       kb: str, args, aliases: dict = None, chain_chat=None,
                       window_label: str = "", prev: str = "",
                       day_text: str = "", meta: dict | None = None) -> tuple:
    """返回 (摘要正文, 引用校验率, 是否被标记, 事实条数)

    防编造靠两件事：① prompt 要求每个事实都配逐字原文；
    ② 程序真的去他本人的发言里逐字比对，对不上的比例高了就重试并在库里打标记。
    """
    picked = sample_messages(msgs, args.sample)
    first, last = fmt_day(msgs[0].get("ts")), fmt_day(msgs[-1].get("ts"))
    # 🔴 2026-11-14：新增「当天整段群聊」—— 模型要看到对话上下文（谁在跟谁说话、前后因果），
    #    不能只给他自己那几句孤立的发言。
    day_lines = str(day_text or "").strip()
    if not day_lines:
        day_lines = "\n".join(f"[{fmt_ts(m.get('ts'))}] {m.get('speaker') or '?'}："
                             f"{str(m.get('content') or '')[:200]}" for m in picked)
    user = (
        f"【成员】{name}\n\n"
        f"【静态画像】\n{strip_wxid_lines(profile)[:800] or '（暂无）'}\n\n"
        f"【今天群里的完整聊天（{first} ~ {last}，按时间顺序）】\n{day_lines}\n\n"
        f"【他{window_label or (chr(26368) + chr(36817) + str(args.days) + chr(22825))}的发言：共 {len(msgs)} 条】\n"
        + "\n".join(f"[{fmt_ts(m.get('ts'))}] {str(m.get('content') or '')[:600]}" for m in picked) +
        f"\n\n【群知识库摘录（供理解梗和人物）】\n{kb[:6000]}"
    )
    # 🔴 bug2 附带：DIGEST_PROMPT 从第一天就说「第 4 样东西 = 称呼对照表」，
    #    但 aliases 这个参数**从来没被用进 prompt**（死参数）—— 现在真的给它。
    if aliases:
        user += ("\n\n【称呼对照表（正文里出现旧名/外号时，摘要一律用现名）】\n"
                 + "、".join(f"{o}->{c}" for o, c in sorted(aliases.items())))
    # 🔴 task-155（Lead 纠正）：**防漏做在输入侧** —— 把本月上一版喂给模型去**合并**，
    if prev:
        user += ("\n\n【该成员本月已有的事件流（默认不许改）】\n" + str(prev) +
                 "\n-> 规则：默认原样保留上面每一行。只允许两种改动，且必须写明对象：\n"
                 "   · 「MM-DD · 更正 MM-DD · ……」（后面推翻前面时）\n"
                 "   · 「MM-DD · 合并 MM-DD~MM-DD · ……」（同一件事说重复了）\n"
                 "   除此之外不许删行、不许改写旧行。")

    evidence = norm(" ".join(str(m.get("content") or "") for m in msgs))

    async def attempt(extra: str = "") -> tuple:
        data = await llm_json(ai, model, digest_prompt(), user + extra,
                              max_tokens=args.max_tokens, chain_chat=chain_chat,
                              meta=meta)
        if not isinstance(data, dict):
            return "", 0.0, 0, 0
        summary = str(data.get("summary") or "").strip()
        facts = data.get("facts") or []
        ok = 0
        for f in facts:
            if quote_ok(str((f or {}).get("quote") or ""), evidence):
                ok += 1
        return summary, (ok / len(facts) if facts else 0.0), ok, len(facts)

    summary, ratio, ok, total = await attempt()
    flagged = False
    if summary and (ratio < args.min_grounding or total == 0):
        print(f"    引用校验 {ok}/{total}（{ratio:.2f}）偏低，重试一次")
        s2, r2, ok2, t2 = await attempt(
            "\n\n（注意：上一版有些事实找不到逐字出处，可能编造了。"
            "这次请更严格：只写能逐字抄出原文的事实，宁可写短一点。）")
        if s2 and r2 > ratio:
            summary, ratio, ok, total = s2, r2, ok2, t2
        if ratio < args.min_grounding or total == 0:
            flagged = True
    return summary, ratio, flagged, total


# ---------------------------------------------------------------- 主流程

def _result_tag(status: str, ratio, flagged: bool) -> str:
    """一行日志的标签。⚠️ 必须**惰性**：short/keep/failed 时 ratio 是 None，
       写成 dict 字面量会把 f"{ratio:.2f}" 也求值 -> TypeError（踩过一次）。"""
    if status == "ok":
        return f"引用校验 {ratio:.2f}" + (" ⚠️ 已标记" if flagged else "")
    return {"short": "本月发言不足 -> 只写「待重跑」标记（不当摘要）",
            "keep": "本月已有真摘要 -> 不覆盖",
            "failed": "AI 失败 -> **不写库**"}.get(status, str(status))


def _opts(**kw):
    """给 build_digest / one() 用的极简 options 容器（跟 argparse 出来的 args 同形）"""
    # 🔴 task-124：max_tokens 原来是 **700** —— 对**会思考的模型**远远不够：

    #    finish_reason=length 且 content **一个字都没有** -> 解析失败 -> 这条动态被跳过。


    #       16000 才过。max_tokens 是**上限不是花费**（按实际生成计费），所以给足 ——
    #       宁可上限大，也不要因为「舍不得给」而让整条动态写不进去。
    #       llm_json 里的**自适应加倍**仍然保留，兜底显式传小值的情况。
    d = dict(db=str(DATA_DIR / "bot.db"), group=DEFAULT_GID, days=30, member=None,
             # 🔴 2026-10-19：抽样 250 -> 400（窗口 1800 条时只有 13.5% 进上下文，
             #    13.5% -> 21.7%；digest 每天只跑一次，多 150 条的成本可忽略）。
             min_messages=1, sample=400, max_tokens=0, min_grounding=0.55,
             concurrency=4, prune=False, dry_run=False,
            month="")            # 🔴 task-155：指定自然月 "YYYY-MM"（空=按最后一条消息所在月）
    d.update(kw)
    return types.SimpleNamespace(**d)


def _main_output_budget(fallback: int = _CEIL) -> int:

    try:
        import llm.brain as _b
        n = int((_b.read_ai_settings() or {}).get("max_tokens") or 0)
        if n > 0:
            return n
    except Exception as e:                                    # noqa: BLE001
        _log.warning("读主回复预算失败（回落 %s）：%s", fallback, e)
    try:
        return int(fallback or 0)
    except (TypeError, ValueError):
        return 0


async def generate(db_path: str = "", group: str = DEFAULT_GID, days: int = 30,
                   member: str = None, min_messages: int = 1, sample: int = 400,
                   max_tokens: int = 0, min_grounding: float = 0.55,
                   concurrency: int = 4, prune: bool = False,
                   dry_run: bool = False, log=print) -> dict:
    """跑一轮摘要生成，返回 {"ok", "refreshed", "members", "error"}。

    **命令行（main）和 bot.py 的后台定时任务共用这一份** —— 不会两边逻辑漂移。
    不 argparse、不 sys.exit：出问题返回 ok=False，让调用方决定怎么办。

    max_tokens：<=0 = 跟主回复同一个预算（ai_settings.max_tokens，用户 2026-11-30 定）；
    显式给正数才另开小灶（CLI 回填老月份时想省一点可以用）。
    """
    try:
        _budget = int(max_tokens or 0)
    except (TypeError, ValueError):
        _budget = 0
    if _budget <= 0:
        _budget = _main_output_budget()
    args = _opts(db=db_path or str(DATA_DIR / "bot.db"), group=group, days=days,
                 member=member, min_messages=min_messages, sample=sample,
                 max_tokens=_budget, min_grounding=min_grounding,
                 concurrency=concurrency, prune=prune, dry_run=dry_run)
    sys.path.insert(0, str(V2_ROOT))
    try:
        from storage.store import Store
    except Exception as e:
        return {"ok": False, "refreshed": 0, "members": 0,
                "error": f"无法导入 store：{type(e).__name__} {e}"}
    if not hasattr(Store, "kb_upsert"):
        return {"ok": False, "refreshed": 0, "members": 0, "error": "store 还没有 kb_upsert()"}

    with Store(args.db) as store:
        all_msgs = load_all_messages(store, args.group)
        if not all_msgs:
            return {"ok": False, "refreshed": 0, "members": 0,
                    "error": f"{args.db} 的 messages 表里没有 {args.group} 的消息"}
        ref_ts = int(all_msgs[-1].get("ts") or 0)          # 用最后一条消息当"现在"
        # 🔴 task-155：--month YYYY-MM -> 把"现在"挪到**该月内最后一条消息**（完全无视别的月）
        #    用途：试跑/回填历史月份（否则窗口永远是"最后一条消息那个月"）
        ref_ts, _mo_err, _mo = resolve_ref_ts(ref_ts, all_msgs, args)
        if _mo_err:
            return {"ok": False, "refreshed": 0, "members": 0, "error": _mo_err}
        # 🔴 task-155：改成**按自然月**取窗口（严格切，不带上月尾巴）
        since, until, ym = _month_bounds(ref_ts)
        # 🔴 2026-11-14：**只处理“上次跑完之后的新消息”**（当月内）。
        #    没有这一层的话，每天都会把整月重跑一遍：又慢、又容易把旧细节压掉。
        try:
            _last = int(store.kv_get("digest:last_ts", "0") or 0)
        except Exception:                                      # noqa: BLE001
            _last = 0
        win_since = max(int(since), int(_last)) if int(_last) >= int(since) else int(since)
        if int(_last) <= 0:
            # 第一次跑（还没有游标）：只处理**今天**，别把整月重跑一遍（那会很贵）
            import datetime as _dt
            _d = _dt.datetime.fromtimestamp(int(ref_ts))
            win_since = max(int(since), int(_d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()))
        if win_since > int(until):
            win_since = int(until) - 86400
        profiles = member_profiles(store, args.group)
        aliases = name_alias_map(profiles)
        kb = kb_blob(store, args.group)
        if aliases:
            log("称呼对照：" + "、".join(f"{o}->{c}" for o, c in sorted(aliases.items())))

        members = [t for t in profiles if t != BOT_NAME]
        if args.member:
            members = [m for m in members if m == args.member]
            if not members:
                return {"ok": False, "refreshed": 0, "members": 0,
                        "error": f"画像里没有成员「{args.member}」；现有：{'、'.join(profiles)}"}
        # 🔴 取数口径（bug2）：按**人**归并（见 _index_messages），不是按"这一刻的显示名"
        by_speaker, _cnt, _owner = _index_messages(all_msgs, profiles, aliases, win_since, until)
        # 🔴 2026-11-14：**只处理今天说过话的人** —— 没说话的成员一律跳过，
        #    不写库、不动 updated_at（否则收录日志每天都会给他记一条“修改”）。
        # ⚠️ 必须用 **窗口内** 的条数（by_speaker），_cnt 是**历史总条数**，用它等于没过滤
        members = [m for m in members if by_speaker.get(m)]
        members.sort(key=lambda m: -len(by_speaker.get(m) or []))
        if not members:
            log("今天没有画像成员发言，跳过（不改任何记录）")

        log(f"库 {args.db}｜群 {args.group}｜参考时间 {fmt_ts(ref_ts)}"
            f"（数据最后一刻）｜**本月 {ym}**：{fmt_day(since)} ~ {fmt_day(until)}")
        log(f"成员 {len(members)} 人，静态画像 {len(profiles)} 份，知识库 {len(kb)} 字符")

        # 🔴 task-143（用户要求）：群成员动态**用哪家可配**（ai_settings.json 的 aux.digest）。
        #    空 = 跟主家 -> **行为完全不变**；指定了就用那家 + 那个模型。
        _ai = digest_ai_config(CFG["ai"]["base_url"], CFG["ai"]["api_key"], CFG["ai"]["model"])
        _has_chain = bool(_ai.get("chain") or [])   # 配了链就要走 brain 那条路
        if _ai["configured"]:
            log(f"🧩 群成员动态用「{_ai['label']}」（aux.digest 指定，不跟主家）")
        ai = AsyncOpenAI(base_url=_ai["base_url"], api_key=_ai["api_key"])
        model = _ai["model"]
        # 🔴 task-146：mode=chain -> **复用 brain 的故障转移**（多来源轮询，保证能回）
        chain_chat = None
        # P0 审计：闸门原来只看 mode=="chain"（那种配置下 chain 恒空）+ 配了链却不构造 -> 死分支。
        # 现在：配了链也构造（函数内部自处理「有链走链 / 没链走链头+主链」）。
        if _ai.get("mode") == "chain" or _has_chain:
            chain_chat = _make_chain_chat(store, args.group, log)
            if chain_chat is not None:
                if _has_chain:
                    log("🧩 群成员动态：**按自定义链依次试**（aux.digest.chain）")
                else:
                    log("🧩 群成员动态：**按故障转移顺序轮询**（aux.digest.mode=chain）")
            else:
                log("⚠️ 动态的故障转移没建起来 -> 退回单家（日志里有原因）")
        sem = asyncio.Semaphore(max(1, args.concurrency))

        # 🔴 bug3：每条结果都带一个**状态**，主循环只认 ok/short 才写库 ——
        #    "AI 失败（超时/空/解析不出）绝不写库"从此是一条**有断言盯着的契约**，
        #    不再依赖"body 恰好是空串"这种巧合（:failed 那条就是靠巧合成立的）。
        #    · ok     = 真摘要        -> 写
        #    · short  = 本月发言不足  -> 只写「待重跑」标记（**不伪装成摘要**）

        #    · failed = AI 失败       -> **不写**
        # 当天整段群聊（给模型看对话上下文）—— 只取本窗口内的，按时间排序
        _day_msgs = [m for m in all_msgs if win_since <= int(m.get("ts") or 0) <= until]
        _day_msgs.sort(key=lambda m: int(m.get("ts") or 0))
        day_text = "\n".join(
            f"[{fmt_ts(m.get('ts'))}] {m.get('speaker') or '?'}：{str(m.get('content') or '')[:300]}"
            for m in _day_msgs)
        log(f"当天窗口 {fmt_day(win_since)} ~ {fmt_day(until)}：{len(_day_msgs)} 条消息，"
            f"其中 {len([m for m in _day_msgs if _owner(m) in members])} 条来自画像成员")

        async def one(name: str):
            msgs = by_speaker.get(name, [])
            _meta: dict = {}
            async with sem:
                _pv = _prev_version(store, "%s · %s" % (name, ym))
                if len(msgs) < args.min_messages:      # 🔴 bug3：降级不许伪装成摘要（文案见 _short_marker）
                    if _pv and "【待重跑" not in _pv:
                        log("  [%s] 本月已有真摘要（%d 字）—— 样本不足也**不覆盖**"
                            % (name, len(_pv)))
                        return name, "", None, False, len(msgs), "keep", _meta
                    return name, _short_marker(ym, since, until, len(msgs), int(args.min_messages),
                                               _last_day(all_msgs, _owner, name)), \
                        None, False, len(msgs), "short", _meta
                if _pv:
                    log("  [%s] 本月已有一版（%d 字）-> 作为输入喂进去合并" % (name, len(_pv)))
                # 去掉旧记录里的「（…依据 N 条发言）」抬头，别让模型把它当正文抄回来
                _pv_body = _pv
                if _pv.startswith("（") and "\n" in _pv:
                    _pv_body = _pv.split("\n", 1)[1]
                summary, ratio, flagged, nfacts = await build_digest(
                    ai, model, name, profiles.get(name, ""), msgs, kb, args, aliases,
                    chain_chat=chain_chat,
                    window_label="本月 %s（%s ~ %s）" % (ym, fmt_day(since), fmt_day(until)),
                    prev=_pv_body, day_text=day_text, meta=_meta)
                if not summary:
                    # 空输出 = 模型判断“今天没什么值得记的”，**不写库、不改旧记录**
                    return name, "", None, False, len(msgs), "empty", _meta
                # 缩水保护：新版明显短于旧版、又没写「更正/合并」-> 多半是模型把旧内容压掉了
                if _pv and len(summary) < len(_pv) * 0.6 \
                        and "更正" not in summary and "合并" not in summary:
                    log("  [%s] 新版 %d 字 < 旧版 %d 字的 60%%（且无更正/合并）-> 保留旧版"
                        % (name, len(summary), len(_pv)))
                    return name, "", None, False, len(msgs), "shrink_guard", _meta
                head = f"（更新 {time.strftime('%m-%d %H:%M', time.localtime(ref_ts))} · 本月 {ym}）"
                body = head + "\n" + summary
                if flagged:
                    body += f"\n（注：自动引用校验率偏低 {ratio:.2f}，请人工复核）"
                return name, body, ratio, flagged, len(msgs), "ok", _meta

        results = await asyncio.gather(*(one(m) for m in members)) if members else []
        if not args.dry_run:
            try:
                store.kv_set("digest:last_ts", str(int(ref_ts)))
            except Exception as _e:                                # noqa: BLE001
                log("  记录 digest:last_ts 失败（下轮会重跑同一窗口）：%s" % _e)

    written = 0
    for name, body, ratio, flagged, n, status, _meta in results:
        tag = _result_tag(status, ratio, flagged)
        log(f"  [{name}] 窗口内 {n} 条 — {tag}")
        # 🔴🔴 bug3 第一道闸门：写库白名单 = 只有 ok / short；AI 失败在这里断掉
        if args.dry_run or status not in ("ok", "short") or not body:
            continue
        with Store(args.db) as store:
            # 🔴 task-104：**必须传 actor** —— kb_upsert 的默认值是 "unknown"，

            #    ⚠️ 只能填网页映射表（admin/web/js/pages/47-kblog.js 的 ACTOR_LABEL）里有的值：
            #       bot / web / build_kb / digest / unknown —— 'digest' 对应「脚本·成员摘要」。
            # 🔴 task-155：**一条 = 一个成员 × 一个自然月**（title 带月份）
            #    · 同月 -> 覆盖重写（输入含上一版，防漏）· 新月 -> 新建（title 不同天然新增）
            #    · 滑出窗口的旧月**不动** = 自动定型，无需额外逻辑
            _title = "%s · %s" % (name, ym)
            _tags = "群成员动态,%s" % name
            # 🔴 task-155（Lead 纠正）：上一版**不拼进输出**了 —— 它已经在"输入侧合并"里被吸收；
            #    拼进来会越长越长、还会干扰下一次的模型阅读。
            # 🔴 2026-11-14（用户）：必须记下**真正回答的模型**，否则收录日志里是「—」，不可追溯
            _used_model = str((_meta or {}).get("model") or model or "")
            # 🔴 2026-11-17（用户）：内容一字没变就别写 —— 否则收录日志天天多一条
            #    「修改（持平）」，看日志的人以为是真改动。
            _cur = store._conn.execute(
                "SELECT content FROM knowledge WHERE group_id='' AND category=? AND title=?",
                (CAT_DIGEST, _title)).fetchone()
            if _cur is not None and str(_cur[0] or "").strip() == str(body or "").strip():
                log("  [%s] 内容没变，跳过写入" % name)
                continue
            store.kb_upsert(CAT_DIGEST, _title, body, group_id="", tags=_tags,
                            source="digest", actor="digest", model=_used_model)
            # ⚠️ 今天那条纪律：内容改了 -> 向量必须重建（索引器只判断"有没有向量行"）
            try:
                _r = store._conn.execute(
                    "SELECT id FROM knowledge WHERE group_id='' AND category=? AND title=?",
                    (CAT_DIGEST, _title)).fetchone()
                if _r:
                    from storage.store import _emb_store_uid as _eu
                    with store._lock:
                        store._conn.execute("DELETE FROM embeddings WHERE uid=?",
                                             (_eu("knowledge", "", str(_r[0])),))
                        store._conn.commit()
                    log("  [%s] 向量已置为待重建（内容改了）" % name)
            except Exception as _e:                                # noqa: BLE001
                log("  [%s] ⚠️ 清旧向量失败（不影响写入）：%s" % (name, _e))
        written += 1

    # 2026-10-10（用户看到 ERROR）：这个 client 原来**从不关闭**。本函数跑在 asyncio.run()
    #   起的**独立 loop** 里（bot.py 的 _start_member_digest_thread 起线程调它），loop 一关、
    #   GC 再去调 httpx 的 aclose 就报 RuntimeError: Event loop is closed（日志里每天一条）。
    #   生成流程到此结束（后面只剩写库/prune），**在这里关** —— 两个 return 分支都能覆盖。
    try:
        await ai.close()
    except Exception:                                          # noqa: BLE001
        pass

    if args.dry_run:
        log(f"(dry-run，未写库；本应写入 "
            f"{sum(1 for r in results if r[5] in ('ok', 'short'))} 条)")
        return {"ok": True, "refreshed": 0, "members": len(members), "dry_run": True,
                "would_write": sum(1 for r in results if r[5] in ("ok", "short")),
                "error": ""}

    removed = 0
    if args.prune:
        # 🔴🔴 2026-09-30 修一个「跑一次就删光」的严重 bug（逻辑审计抓到）：
        #    task-155 把 title 改成 **「成员 · YYYY-MM」**（:709），但这里的保留集合还是**裸人名**
        #    -> "成员丙" 永远不等于 "成员丙 · 2026-09" -> **70 条全命中删除条件**（含本轮刚写的）。
        #    ⚠️ 而且 prune 在**写库之后**跑，等于"刚写完就删"。
        # ⭐ 修法两层：
        #    ① **按成员前缀判**，不是整串 title 比 —— 而且**旧月份的条目必须留**
        #       （那是回填出来的 14 个月历史，删了就没了）；prune 的本意只是
        #       「把**已经不在配置里的成员**的动态清掉」。
        #    ② **防呆**：一次要删的超过该分类的一半就**不删**并大声告警 ——
        #       宁可留着（人工看一眼），也不让一个逻辑错把历史抹掉。
        keep_names = {str(r[0]) for r in results}

        def _member_of(title: str) -> str:
            return str(title or "").split(" · ")[0].strip()

        with Store(args.db) as store:
            _all = list(store.kb_list("", category=CAT_DIGEST, enabled_only=False))
            _victims = [row for row in _all if _member_of(row.get("title")) not in keep_names]
            if _all and len(_victims) * 2 > len(_all):
                log("🔴 prune 想删 %d/%d 条（超过一半）—— **不删**，先人工确认：%s"
                    % (len(_victims), len(_all),
                       "、".join(str(r.get("title"))[:24] for r in _victims[:5])))
            else:
                for row in _victims:
                    if store.kb_delete(row["id"]):
                        removed += 1
                        log("  prune 删掉：%s" % str(row.get("title"))[:40])
    # 🔴 task-124：**数字异常要自己喊出来** —— 原来这里只 INFO 一句「5 人 / 写入 1 条」，


    failed = [str(r[0]) for r in results if r[5] == "failed"]
    if failed:
        _log.warning("⚠️ 群成员动态：%d 人里 **%d 人没写成功**（%s）—— "
                     "日志别再当「已刷新 %d 人」糊过去，先看上面每条的失败原因",
                     len(members), len(failed), "、".join(failed[:8]), len(members))
    return {"ok": True, "refreshed": written, "members": len(members),
            "failed": failed, "pruned": removed, "error": ""}


# ---------------------------------------------------------------- 自动刷新调度
# bot.py 起一个后台线程跑 run_scheduler()；下面的判断逻辑都是纯函数，方便单测。

def last_generated_at(db_path: str = "") -> int:
    """「群成员动态」里最新一条的 updated_at（= 上次生成时间）；没有就 0。"""
    path = db_path or str(DATA_DIR / "bot.db")
    try:
        con = sqlite3.connect(path, timeout=5.0)
        try:
            row = con.execute(
                "SELECT MAX(updated_at) FROM knowledge WHERE category=? AND source='digest'",
                (CAT_DIGEST,)).fetchone()
            return int(row[0] or 0) if row else 0
        finally:
            con.close()
    except Exception:
        return 0


def count_messages_since(db_path: str = "", group: str = DEFAULT_GID,
                         since_ts: int = 0) -> int:
    """窗口内该群有多少条发言（只读、一次 COUNT，给"太冷清就别刷"的判断用）。

    🔴 task-103④：群成员动态改成**每天**一轮之后，得防"这天根本没人说话还去调 LLM"
    —— 用现成的消息表数一下就行，不查向量、不读全表。
    """
    path = db_path or str(DATA_DIR / "bot.db")
    try:
        con = sqlite3.connect(path, timeout=5.0)
        try:
            row = con.execute(
                "SELECT COUNT(*) FROM messages WHERE group_id = ? AND ts >= ?",
                (str(group or ""), int(since_ts or 0))).fetchone()
            return int(row[0] or 0) if row else 0
        finally:
            con.close()
    except Exception:
        return 0


def decide_refresh(enabled: bool, last_ts: int, now_ts: float, refresh_days) -> tuple:
    """要不要刷新 —— **纯函数**，返回 (bool, 人话理由)。"""
    if not enabled:
        return False, "配置里关了（member_digest.enabled=false），完全不跑"
    try:
        rd = float(refresh_days)
    except (TypeError, ValueError):
        rd = 7.0
    if rd <= 0:
        return True, "refresh_days<=0，设成每次都刷"
    if not last_ts:
        return True, "还没有生成过动态，先跑一次"
    age = (float(now_ts) - float(last_ts)) / 86400.0
    if age >= rd:
        return True, f"已经 {age:.1f} 天没更新（≥ {rd:g} 天）"
    return False, f"还新（{age:.1f} 天前，< {rd:g} 天）"


def run_once(db_path: str = "", days: int = 30, log=print, **kw) -> dict:
    """同步跑一轮（给后台线程用）。**任何异常都吞掉并返回 ok=False**，绝不冒泡。"""
    try:
        return asyncio.run(generate(db_path=db_path, days=days, log=log, **kw))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "refreshed": 0, "members": 0,
                "error": f"{type(e).__name__}: {e}"}


def tick(cfg: dict, db_path: str = "", now_ts: float = None, log=print,
         runner=None) -> tuple:
    """一个调度周期：判断要不要刷 + 真去刷。返回 (did_run, reason)。

    runner 可注入（单测用），默认 run_once —— 所以测试不会真花钱调 LLM。
    """
    md = (cfg or {}).get("member_digest") or {}
    if not isinstance(md, dict):
        md = {}
    enabled = bool(md.get("enabled", True))
    days = int(md.get("days", 30) or 30)
    refresh_days = md.get("refresh_days", 7)
    # 🔴 task-103④：发言太少的窗口就别刷（默认 30 条）。
    #    动态改成每天一轮之后，冷清的日子很多 —— 没聊什么就没有"近期动态"可归纳，
    #    白跑一轮还花钱（虽然走 wb 反代不花公益站，但也没必要）。
    min_group_msgs = int(md.get("min_group_messages", 30) or 0)
    group = str(md.get("group") or DEFAULT_GID)

    last = last_generated_at(db_path)
    now_ts = time.time() if now_ts is None else now_ts
    should, why = decide_refresh(enabled, last, now_ts, refresh_days)
    if not should:
        log(f"📝 群成员动态{why}，跳过")
        return False, why

    if min_group_msgs > 0:
        try:
            win_days = max(1, int(float(refresh_days)))      # 窗口 = 刷新周期（=1 就是"当天"）
        except (TypeError, ValueError):
            win_days = 1
        n_msgs = count_messages_since(db_path, group, int(now_ts) - win_days * 86400)
        if n_msgs < min_group_msgs:
            why = f"最近 {win_days} 天只有 {n_msgs} 条发言（< {min_group_msgs}），太冷清"
            log(f"📝 群成员动态{why}，跳过")
            return False, why

    log(f"📝 群成员动态{why}，开始刷新（窗口 {days} 天）…")
    # ⚠️ 这里**不能**碰 args：tick() 是给**调度器**调的（形参里没有 argparse 的 args）。
    #    审计抓到过我在这里误加过两行 `if getattr(args, "month", ...)` ->
    #    每天到点 NameError，被 run_scheduler 的 except 吞掉 -> **群成员动态静默死亡** ✗
    #    （--month 只在 main() 那条 CLI 路走环境变量；调度路不需要它）
    fn = runner or (lambda: run_once(db_path=db_path, days=days, log=log, group=group))
    try:
        res = fn() or {}
    # 这里用 BaseException：tick 只在**守护线程**里跑，收不到 KeyboardInterrupt，
    # 但 SystemExit / 各种 BaseException 也不能让它把机器人带崩 —— 失败只记 warning。
    except BaseException as e:  # noqa: BLE001
        log(f"⚠️ 群成员动态刷新失败（不影响机器人跑）：{type(e).__name__} {e}")
        return False, f"异常：{type(e).__name__}: {e}"
    if not res.get("ok"):
        log(f"⚠️ 群成员动态刷新未成功（不影响机器人跑）：{res.get('error')}")
        return False, str(res.get("error") or "失败")
    log(f"📝 群成员动态已刷新（{res.get('members', 0)} 人 / 写入 {res.get('refreshed', 0)} 条）")
    return True, why


def run_scheduler(cfg: dict, db_path: str = "", log=print, stop=None,
                  sleep=time.sleep, now=time.time, runner=None) -> None:
    """后台定时刷新循环（bot.py 在**线程**里跑它）。

    · 靠"上次生成时间"判断，所以**重启不会重复花钱**（一周内第二次启动直接跳过）
    · 第一次检查延后 startup_delay 秒 —— 等机器人完全起来再干活，别拖慢启动
    · 循环体整个套 try/except：**任何异常只记 warning，绝不冒泡**（不能影响主流程）
    """
    md = (cfg or {}).get("member_digest") or {}
    if not isinstance(md, dict):
        md = {}
    if not md.get("enabled", True):
        log("📝 群成员动态自动刷新：配置里关掉了，不启动")
        return
    startup_delay = float(md.get("startup_delay", 60) or 0)
    check_every = float(md.get("check_interval", 6 * 3600) or 21600)

    # 🔴 中7（审计）：原来 `time.sleep(21600)` **不可打断** —— 关停时要等最多 6 小时才退出；
    #    而且 `_DIGEST_STOP` 全仓库没人 `.set()` -> 停不掉。
    #
    # ⚠️⚠️ 契约（踩过一次，别改回去）：**一次 `_nap` 必须只调一次注入的 `sleep`**。
    #    test_digest_schedule 的 E 段就是靠「注入的 fake_sleep 被调第 3 次时 set stop」来驱动循环的；
    #    2026-09-27 曾把它改成**无条件** `stop.wait(secs)` -> 绕开了注入的 sleep
    #    -> 测试里 stop 永远不被 set -> `stop.wait(21600)` 真的等 6 小时 -> 套件卡死 300 秒 ✗
    #    ⭐ 所以分成两种情形：
    #      · **生产**（用默认 time.sleep，没注入）-> 走 `stop.wait`，关停时立刻醒 ✓
    #      · **单测注入过 sleep** -> 走注入的那个，保持「一次 _nap 一次 sleep」的轮次语义 ✓
    def _nap(secs: float) -> None:
        if stop is not None and sleep is time.sleep:
            stop.wait(secs)          # 生产：可中断（关停立刻返回）
        else:
            sleep(secs)              # 注入过 sleep（单测）：保持轮次语义

    _consec_fail = 0
    if startup_delay > 0 and not (stop is not None and stop.is_set()):
        _nap(startup_delay)
    while not (stop is not None and stop.is_set()):
        try:
            tick(cfg, db_path=db_path, now_ts=now(), log=log, runner=runner)
            _consec_fail = 0
        # 同上：守护线程里的任何异常都不许冒泡（否则线程静默死掉，动态再也不刷新）
        except BaseException as e:  # noqa: BLE001
            # 🔴 中7：**连续失败要能看见**（今天第三次"异常隔离+不可观测=静默失效"：
            #    forge 传错参 · tick 里 args —— 都只留一行会被 38MB 日志淹掉的 warning）。
            _consec_fail += 1
            log("⚠️ 群成员动态调度出错（连续第 %d 次 · 忽略，下轮再试）：%s %s"
                % (_consec_fail, type(e).__name__, e))
            try:
                from storage.store import Store as _St
                with _St(db_path or str(DATA_DIR / "bot.db")) as _s:
                    _s.kv_set("digest:stat:err", str(
                        int(_s.kv_get("digest:stat:err") or 0) + 1))
            except Exception:                                  # noqa: BLE001
                pass
            if _consec_fail >= 3:
                log(f"🔴 群成员动态**连续失败 {_consec_fail} 次**了 —— 这不是偶发，去查上面第一条异常")
        if stop is not None and stop.is_set():
            break
        _nap(check_every)
    log("📝 群成员动态自动刷新：已停止")


async def main() -> None:
    ap = argparse.ArgumentParser(description="群成员近期动态摘要")
    ap.add_argument("--db", default=str(DATA_DIR / "bot.db"), help="SQLite 路径")
    ap.add_argument("--group", default=DEFAULT_GID, help="消息来源群（默认单群配置或示例群）")
    ap.add_argument("--days", type=int, default=30, help="取最近多少天的发言")
    ap.add_argument("--member", default=None, help="只处理这个昵称")
    ap.add_argument("--month", default="",
                    help="🔴 task-155：只处理这个自然月 YYYY-MM（空=最后一条消息所在月）")
    ap.add_argument("--min-messages", type=int, default=1,
                    help="少于这么多条就写「样本不足」，不生成摘要")
    ap.add_argument("--sample", type=int, default=400, help="喂给模型的发言最多抽样多少条")
    # 🔴 2026-11-30（用户定）：默认 **0 = 跟主回复同一个预算**（ai_settings.max_tokens），
    #    跟调度器那条路完全一致 —— 不给后台摘要另开小预算（16000 会被 reasoning 吃光）。
    #    想省一点再显式传正数（例如老月份回填）。
    ap.add_argument("--max-tokens", type=int, default=0)
    ap.add_argument("--min-grounding", type=float, default=0.55,
                    help="摘要落地率低于这个值就重试并在库上打标记")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--prune", action="store_true", help="清掉名单里已不存在的人的旧摘要")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不写库")
    a = ap.parse_args()
    # 🔴 task-155：--month 走环境变量传（generate 里读；不改一串签名）
    if getattr(a, "month", ""):
        __import__("os").environ["WXBOT_DIGEST_MONTH"] = str(a.month)
    res = await generate(db_path=a.db, group=a.group, days=a.days, member=a.member,
                         min_messages=a.min_messages, sample=a.sample,
                         max_tokens=a.max_tokens, min_grounding=a.min_grounding,
                         concurrency=a.concurrency, prune=a.prune, dry_run=a.dry_run)
    if not res.get("ok"):
        print(f"[FAIL] {res.get('error')}")
        sys.exit(1)
    if res.get("dry_run"):
        pass          # generate() 里已经 log 过了，别打两遍
    else:
        print(f"已写入 {res.get('refreshed', 0)} 条 category={CAT_DIGEST}"
              f"（group_id='' 全局，source='digest'）")
        if res.get("pruned"):
            print(f"prune 完成，清理 {res['pruned']} 条")


if __name__ == "__main__":
    asyncio.run(main())
