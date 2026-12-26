# -*- coding: utf-8 -*-
"""实时信息工具：查天气 + 查热搜（web_tools.py）

为什么必须有这个：模型的知识是**过期**的。问它"今天天气""此刻热搜"，
不给工具它只能编 —— 编天气是最糟的结果。所以这里的重点不是功能，而是**防幻觉**：
查不到时 text 必须明确写"查不到，别编"。

数据源（都是免费、无 key、不装额外库，只用 httpx）：
  · 天气   wttr.in            https://wttr.in/<城市>?format=j1&lang=zh
  · 热搜   百度热搜（可用）    https://top.baidu.com/api/board?platform=wise&tab=realtime
            ⚠️ 微博 403、知乎 401，都不可用，别再试。

接口（冻结，不许改名）：
    web_tools(default_city: str = "北京", remember: bool = True) -> list[dict]   # 塞进 OpenAI tools 参数
        remember=False = 只构建、**不写全局状态**（routers 里的只读接口用，见中-3）
    build_tools(default_city: str = "") -> list[dict]        # 只构建，不套覆盖层、不写全局（只读接口用）
    async execute(name: str, arguments) -> dict              # 执行一次调用
        arguments 可以是 JSON 字符串或 dict
        返回 {"ok": bool, "data": ..., "text": str, "error": str}

只做网络请求 + 内存缓存：不建表、不碰知识库、不调 LLM。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time  # noqa: F401
from pathlib import Path
from legacy_paths import LEGACY_ROOT, CONFIG_PATH, DATA_DIR, V2_ROOT
# 🔴 多账号（第 3 步）：联网搜索读的模型设置也走 accounts.paths.resolve("ai_settings")，
#    和 Brain / webapp 的模型页保持**同一个判据**（按号文件 -> 回落 data/ai_settings.json）。
from app import account_paths as _account_paths
from typing import Any
from urllib.parse import quote

import httpx
import yaml

from prompts import prompt_log  # 搜索记账带 request_id（用量行可点跳上下文）
from openai import AsyncOpenAI

log = logging.getLogger("bot")     # 与 registry.py 同一个 logger（覆盖层的问题要能在日志里看到）

HERE = LEGACY_ROOT
try:
    CFG = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
except Exception as _e:            # 配置坏了也不能让工具直接起不来
    print(f"[warn] web_tools 读 config.yaml 失败：{type(_e).__name__} {_e}")
    CFG = {}

# 🔴 中-2（2026-10-05 复审修）：这段以前在 HERE 之前，而且是**静默降级** ——

#    网页改的说明**静默不生效**（routers/persona.py 却是硬 import，同环境会 500：一边静默一边 500）。
#    现在照 _probe_load 的写法：先把项目根塞进 sys.path，再 import；失败**留 warning**，不再无声。
try:
    from llm import registry  # 工具说明的覆盖层（2026-10-05）
except Exception as _e:                          # noqa: BLE001
    registry = None
    log.warning("工具说明覆盖层不可用（网页改的说明不会生效）：%s: %s", type(_e).__name__, _e)

# 🔴 2026-10-06：搜索助手的系统提示词也要能网页改 —— 项目根已在上面塞进 sys.path，直接 import。
#    这里**不做静默降级**：import 失败说明项目根不对，宁可当场炸，也别让网页改的提示词悄悄不生效。
from prompts import prompt_files  # 搜索提示词的文件覆盖（data/search_sys.txt）

# ---------------------------------------------------------------- 配置

DEFAULT_CITY = os.environ.get("BOT_DEFAULT_CITY") or "北京"
TIMEOUT = 8.0                      # 单个请求最长 8 秒（要求：超时要短）
CACHE_TTL = 600                    # 10 分钟缓存（天气 / 热搜）
SEARCH_CACHE_TTL = 3600            # 搜索要花钱，缓存久一点（1 小时）
SEARCH_CACHE_KV = "search_cache"   # 搜索缓存落 kv —— 重启就丢太亏了（task-53）
SEARCH_CACHE_MAX = 300             # kv 里最多留多少条
DAILY_LIMIT_FAIL = ("今天这个群的联网搜索次数用完了（每群每天 %d 次），明天再问。"
                    "这条别编，直接说今天搜得太多了")
HOT_TOP_N = 10                     # 热搜只取前 10 条
HOT_MAX_CHARS = 30                 # 每条截断到 30 字

WEATHER_URL = "https://wttr.in/{city}"                 # 测试里会替换成坏域名
HOT_URL = "https://top.baidu.com/api/board"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

WEATHER_FAIL = "天气服务暂时查不到，别编，直接说查不到"

# ---------------- 联网搜索 ----------------
# 思路：搜索能力**跟主模型解耦**。主模型用户随便换（DeepSeek/GLM/Kimi），
# web_search 内部固定调一个"支持搜索"的模型，这样接哪个 AI 都能搜。
#

#   · 国家超算 https://api.scnet.cn/api/llm/v1
#       Qwen3.8-Flash + {"enable_search": true}  -> 真搜出赛果，约 10 秒  ✅ 默认用它
#       Qwen3.8-Max   + enable_search            -> 也能搜，约 16~28 秒
#       GLM-5.x + web_search 工具 / Kimi + $web_search -> 返回空内容或"我来搜一下"，不可用


SEARCH_TIMEOUT = 45.0
SEARCH_FAIL = "搜索服务暂时查不到，别编，直接说查不到"
# ---------------- Tavily 独立搜索（2026-10-18）----------------
# 背景：所有服务商都没有稳定的联网搜索（aistudio-cl 不认 enable_search / *-search 变体 429 /
# 公益站凭证失效 / wb 反代不支持）。所以把「搜索」和「模型」解耦：配置了 Tavily Key 时
# 直接调 Tavily 的搜索 API，不再绕模型；没配 Key 时**完全**退回上面的模型链（老逻辑不动）。
TAVILY_URL = "https://api.tavily.com/search"
TAVILY_TIMEOUT = 20.0              # Tavily 单次搜索最多等 20 秒（比模型链短：它是纯搜索接口）
TAVILY_MAX_RESULTS = 5
TAVILY_SNIPPET_MAX = 400           # 每条结果的 content 截断（给模型看的，不是存档）
# ---------------- 搜索供应商链（2026-10-18）----------------
# 背景：单一 Tavily 也会挂（限流 429 / 超时 / 5xx 抖动）。用户要求「像模型链一样」：
#   多供应商 + **按顺序试** + 某家失败**自动换下一家** + 模型链兜底。
# 口径（与接口 admin/routers/ai.py 同一份白名单/上限）：
#   search.search_chain = [{"type": "tavily"|"exa"|"parallel"|"model"}, ...]
#   1~4 项，顺序即优先级；同一 type 只能出现一次。
EXA_URL = "https://api.exa.ai/search"
EXA_TIMEOUT = 20.0
EXA_MAX_RESULTS = 5
PARALLEL_URL = "https://api.parallel.ai/v1/search"
PARALLEL_TIMEOUT = 30.0
SNIPPET_MAX = TAVILY_SNIPPET_MAX  # 三家共用：每条结果给模型看的摘要截断
SEARCH_CHAIN_MAX = 4              # 链最多 4 项（接口校验 / 运行时解析同一上限）
SEARCH_CHAIN_TYPES = ("tavily", "exa", "parallel", "model")
SEARCH_CHAIN_LABELS = {"tavily": "Tavily", "exa": "Exa",
                       "parallel": "Parallel", "model": "模型链"}
SEARCH_CHAIN_TIMEOUTS = {"tavily": TAVILY_TIMEOUT, "exa": EXA_TIMEOUT,
                         "parallel": PARALLEL_TIMEOUT}
# 🔴 2026-10-06（用户要求）：这段系统提示词改成**网页可改**（模型页 ·「联网搜索」卡片 -> /api/search_sys）。
#    出厂原文搬进了 prompt_files.SEARCH_DEFAULT（**唯一源**），这里只留**别名** ——
#    别在本文件再抄一份（抄两份必然漂移）。生效文本**每次现读**：prompt_files.search_text()。
#    ⚠️ 探测（网页「测试搜索能力」）与实际搜索**共用它** —— 保存完点测试，用的就是新的那版。
SEARCH_SYS = prompt_files.SEARCH_DEFAULT
_search_cache: dict = {}
PROBE_TTL = 6 * 3600          # 探测结果缓存 6 小时（探测一次好几秒，绝不能每次搜都探）
_probe_cache: dict = {}
_probe_loaded = False

# 三种业界写法的参数（探测与实际搜索共用同一份，避免两边漂移）
SEARCH_STRATEGIES = {

    # 🔴 2026-10-06（用户：国家超算已删 -> 改用公益站的可搜索模型）：**模型自带搜索** ——

    #    放最前，但 ok 判据加硬：只有**模型名带 search 标记**时才承认它「能搜」（否则任何模型

    "native": lambda: {},
    "enable_search": lambda: {"enable_search": True, "enable_thinking": False},
    "zhipu_web_search": lambda: {"tools": [{"type": "web_search",
                                            "web_search": {"enable": True}}]},
    "kimi_dollar_web_search": lambda: {"tools": [{"type": "builtin_function",
                                                  "function": {"name": "$web_search"}}]},
}


def _cfg_ai() -> dict:
    a = CFG.get("ai")
    return a if isinstance(a, dict) else {}


def _ai_settings_raw() -> dict:
    try:
        # 多账号（第 3 步）：路径由 resolve 决定（不设 BOT_ACCOUNT 时仍是 data/ai_settings.json）。
        d = json.loads(_account_paths.read_path(
            "ai_settings", base_dir=DATA_DIR.parent).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _find_prov(provs: list, pid: str = "", url: str = "", enabled_only: bool = False):
    # 🔴 2026-10-06（交叉验证）：「自动」模式曾落到**已停用**的国家超算 ✗ -> 搜索目标查找可要求 enabled ✓
    if enabled_only:
        provs = [x for x in provs if x.get("enabled", True)]
        if not provs:
            return {}
    if pid:
        for p in provs:
            if str(p.get("id")) == str(pid):
                return p if isinstance(p, dict) else {}
    if url:
        u = url.rstrip("/")
        for p in provs:
            if str(p.get("base_url") or "").rstrip("/") == u:
                return p if isinstance(p, dict) else {}
    return {}


def _parse_search_chain(fsec, provs):
    """联网搜索的自定义链（2026-10-10）：search.chain -> 可直接打的列表。
    口径同 aux：provider 按 id 或 name 认得、只要启用的；找不到/没模型 -> 跳过。"""
    out = []
    for it in ((fsec or {}).get('chain') or [])[:8]:
        if not isinstance(it, dict):
            continue
        pid = str(it.get('provider') or '').strip()
        mid = str(it.get('model') or '').strip()
        p = _find_prov(provs, pid, enabled_only=True) if pid else None
        if p is None:
            continue
        b = str(p.get('base_url') or '')
        if not b:
            continue
        if not mid:
            ms = p.get('models') or []
            _f = ms[0] if ms else ''
            # 原始 providers 的 models 是**对象数组**（{id,name,...}）—— 直接 str() 会存成 dict 字符串
            mid = str(_f.get('id') if isinstance(_f, dict) else _f or '')
        if not mid:
            continue
        _recS = {'base_url': b, 'api_key': str(p.get('api_key') or ''), 'model': mid,
                    # 重要-6（审计）：链成员也要带**探测出来的策略**，否则智谱/Kimi 这类靠
                    #   tools=[{type:web_search}] 的家配成备选后「备而不搜」—— 正是要顶上的那一家。
                    'via': str(p.get('name') or pid),
                    'strategy': (probe_cached(b, mid) or {}).get('strategy') or 'enable_search'}
        # 🔴 2026-10-11：与 brain._parse_chain 同口径 —— 链里每家可带自己的 timeout（秒）。
        #    不写这个键 = 用全局 st['timeout']（行为与加它之前一字不差）。
        try:
            _tvS = float(it.get('timeout') or 0)
            if 1.0 <= _tvS <= 300.0:
                _recS['timeout'] = _tvS
        except (TypeError, ValueError):
            pass
        out.append(_recS)
    return out


def _norm_search_chain(raw) -> list:
    """把配置 / 接口传来的「供应商链」规整成 [{"type": ...}, ...]。

    规则（接口校验与运行时解析**同一套**，避免两处口径不一致）：
      · type 白名单：tavily / exa / parallel / model；
      · 去重（保留第一次出现）—— 同一家不用试两遍；
      · 最多 SEARCH_CHAIN_MAX(4) 项；不认识的项直接丢弃。
    """
    out, seen = [], set()
    for it in (raw or []):
        t = it.get("type") if isinstance(it, dict) else it
        t = str(t or "").strip().lower()
        if t not in SEARCH_CHAIN_TYPES or t in seen:
            continue
        seen.add(t)
        out.append({"type": t})
        if len(out) >= SEARCH_CHAIN_MAX:
            break
    return out


def _legacy_search_mode(fsec: dict, pid: str) -> str:
    """老配置的 provider_mode（native / tavily）；兼容 provider == "tavily"。"""
    mode = str((fsec or {}).get("provider_mode") or "").strip().lower()
    if mode in ("native", "tavily"):
        return mode
    return "tavily" if str(pid or "").strip().lower() == "tavily" else "native"


def _effective_search_chain(fsec: dict, mode: str) -> list:
    """这一次搜索真正要按顺序试的链。

    新配置：search.search_chain（1~4 项，顺序即优先级）。
    老配置兼容（没有 search_chain）：按 provider_mode 合成 ——
      · tavily -> [tavily, model]（Tavily 优先、模型链兜底）
      · native -> [model]
    """
    chain = _norm_search_chain((fsec or {}).get("search_chain"))
    if chain:
        return chain
    if mode == "tavily":
        return [{"type": "tavily"}, {"type": "model"}]
    return [{"type": "model"}]


def _search_settings() -> dict:
    """解析搜索配置。

    优先级：**data/ai_settings.json 的 search 段（网页上配的）** > config.yaml 的 ai.search_*。
    这样用户换服务商只要在网页上点，不用手改 config.yaml。

    返回里带 main（主服务商）和 fixed 标志：
      · fixed=False（搜索服务商 = "自动"）-> 允许"优先主服务商、不支持再回落"
      · fixed=True （用户明确选了某家）    -> 只用那家
    """
    ai = _cfg_ai()
    raw = _ai_settings_raw()
    fsec = raw.get("search") if isinstance(raw.get("search"), dict) else {}
    provs = [p for p in (raw.get("providers") or []) if isinstance(p, dict)]

    enabled = bool(fsec.get("enabled", ai.get("search_enabled", True)))
    model = str(fsec.get("model") or ai.get("search_model") or "Qwen3.8-Flash").strip()
    pid = str(fsec.get("provider") or "").strip()
    timeout = float(fsec.get("timeout") or ai.get("search_timeout") or SEARCH_TIMEOUT)
    # —— 独立搜索供应商的 Key（2026-10-18：Tavily / Exa / Parallel 三家）——
    # 明文只活在服务端配置里；接口永不回明文（只回 has_*_key）。
    tavily_api_key = str(fsec.get("tavily_api_key") or "").strip()
    exa_api_key = str(fsec.get("exa_api_key") or "").strip()
    parallel_api_key = str(fsec.get("parallel_api_key") or "").strip()
    keys = {"tavily": tavily_api_key, "exa": exa_api_key, "parallel": parallel_api_key}

    # 2026-10-18（搜索供应商链）：走哪条路由 **只由 search_chain 决定**——
    # 老配置没有 search_chain 时按 provider_mode 合成（tavily -> [tavily, model]，
    # native -> [model]），行为与接入 Tavily 之前保持一致（Tavily 优先、模型链兜底）。
    # ⚠️ 不再是「有 Key 就优先」：那样切回模型链必须清 Key（状态两个源）。
    provider_mode = _legacy_search_mode(fsec, pid)
    search_chain = _effective_search_chain(fsec, provider_mode)
    # tavily_enabled 只表示「Tavily 在链里且配了 Key」（老字段，保留给调用方/页面回显）
    tavily_enabled = bool(tavily_api_key and any(x["type"] == "tavily" for x in search_chain))
    main_p = _find_prov(provs, str(raw.get("active_provider") or ""))
    main = {
        "base_url": str(main_p.get("base_url") or ai.get("base_url") or ""),
        "api_key": str(main_p.get("api_key") or ai.get("api_key") or ""),
        "model": str(raw.get("active_model") or ai.get("model") or ""),
        "name": str(main_p.get("name") or "主服务商"),
    }

    base = str(fsec.get("base_url") or ai.get("search_base_url") or "").strip()   # 🔴 死字段改活（网页上配的优先 ✓）
    key = str(ai.get("search_api_key") or "").strip()
    chosen = (_find_prov(provs, pid, enabled_only=True) if pid
              else _find_prov(provs, "", base, enabled_only=True))   # 只认启用的 ✓
    if chosen:
        base = str(chosen.get("base_url") or base)
        key = str(chosen.get("api_key") or key)
    if not base:
        base = main["base_url"]
    if not key:
        key = main["api_key"]
    return {
        "enabled": enabled,
        "base_url": base, "api_key": key, "model": model,
        "timeout": timeout, "fixed": bool(pid), "provider": pid,
        "via": str(chosen.get("name") or "config.ai"),
        "main": main,
        "chain": _parse_search_chain(fsec, provs),
        # —— 搜索供应商链（消费点：web_search 的按链尝试）——
        "search_chain": search_chain,
        "keys": keys,
        # —— Tavily / Exa / Parallel 的 Key（明文本进程内存里用，绝不出接口）——
        "tavily_api_key": tavily_api_key,
        "exa_api_key": exa_api_key,
        "parallel_api_key": parallel_api_key,
        "tavily_enabled": tavily_enabled,
        "provider_mode": provider_mode,
    }


def _strategy_body(strategy: str) -> dict:
    fn = SEARCH_STRATEGIES.get(strategy) or SEARCH_STRATEGIES["enable_search"]
    return fn()


def _pick_search_target(st: dict) -> dict:
    """决定这一次搜索实际走哪个端点。

    ① 用户在下拉里**固定**选了某家 -> 就用那家
    ② 「自动」模式：**只有探测缓存说主服务商支持搜索**时才优先用它；
       否则用配置里的搜索服务商。
       ⚠️ 绝不在这里现场探测 —— 一次探测好几秒还要花钱，会让每条回复都变慢。
          缓存由网页上的「测试搜索能力」按钮或显式调用 probe_search_backends() 填充。
    """
    main = st.get("main") or {}
    if not st.get("fixed") and main.get("base_url") and main.get("model"):
        pr = probe_cached(main["base_url"], main["model"])
        if pr and pr.get("ok"):
            return {"base_url": main["base_url"], "api_key": main["api_key"],
                    "model": main["model"],
                    "via": "%s（主服务商）" % (main.get("name") or "主服务商"),
                    "strategy": pr.get("strategy") or "enable_search"}
    pr = probe_cached(st["base_url"], st["model"])
    return {"base_url": st["base_url"], "api_key": st["api_key"], "model": st["model"],
            "via": st["via"], "strategy": (pr or {}).get("strategy") or "enable_search"}


# ---------------- 探测缓存（存 kv 表，重启不丢）----------------

def _probe_db_path() -> str:
    st = CFG.get("store") if isinstance(CFG.get("store"), dict) else {}
    return str((st or {}).get("db_path") or (DATA_DIR / "bot.db"))


def _probe_load() -> None:
    global _probe_loaded, _probe_cache
    if _probe_loaded:
        return
    _probe_loaded = True
    try:
        from storage.store import Store
        with Store(_probe_db_path()) as s:
            raw = s.kv_get("search_probe_cache", "") or ""
        if raw.strip().startswith("{"):
            d = json.loads(raw)
            if isinstance(d, dict):
                _probe_cache = d
    except Exception:
        _probe_cache = {}


def _probe_save() -> None:
    try:
        from storage.store import Store
        with Store(_probe_db_path()) as s:
            s.kv_set("search_probe_cache", json.dumps(_probe_cache, ensure_ascii=False))
    except Exception:
        pass


def _remember_probe(base_url: str, model: str, best, query: str = "") -> None:

    #    拿回来的还是上次那条缓存（界面显示新问题、结果却是旧的 ✗）。默认问题用空串 ✓
    _probe_load()
    _probe_cache["%s|%s|%s" % (str(base_url).rstrip("/"), model, (query or "").strip())] = {
        "ok": bool(best and best.get("ok")),
        "strategy": (best or {}).get("strategy") or "enable_search",
        "seconds": (best or {}).get("seconds"),
        "ts": time.time(),
    }
    _probe_save()


def _probe_ts(v) -> float:
    """缓存条目的时间戳容脏（复验问题②）：ts 缺失/是字符串/条目不是 dict 都不许抛 ——
    web_search 的契约是「绝不抛给调用方」。"""
    try:
        return float((v or {}).get("ts") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0.0


def probe_cached(base_url: str, model: str, ttl: float = PROBE_TTL, query: str = ""):
    """取**已缓存**的探测结果；没探过/过期返回 None（这里绝不现场探）。

    query 语义与 _remember_probe 一致：空串 = 内置时效性问题（「自动」模式走这条 ✓）。
    复验问题③：键里带 query，所以用户在面板填自定义问题探测过之后，链成员查空 query 会落空 ——
    精确键不命中时**按 base|model| 前缀取最新的一条**兜底。"""
    _probe_load()
    _base = str(base_url).rstrip("/")
    hit = _probe_cache.get("%s|%s|%s" % (_base, model, (query or "").strip()))
    if hit is None:
        _prefix = "%s|%s|" % (_base, model)
        _best = None
        for _k, _v in (_probe_cache or {}).items():
            if isinstance(_k, str) and _k.startswith(_prefix) and isinstance(_v, dict):
                if _best is None or _probe_ts(_v) > _probe_ts(_best):
                    _best = _v
        hit = _best
    if hit and (time.time() - _probe_ts(hit)) < ttl:
        return hit
    return None


def clear_probe_cache() -> None:
    global _probe_cache
    _probe_cache = {}
    _probe_save()


#: 搜索/探测用的 AsyncOpenAI 缓存（2026-10-10）。原来**每次调用都新建且从不关闭**：

#: 见 tools_extra.py 的性能审计）。这两处都跑在 bot 的**主 loop** 里、进程不退 loop 不关，
#: 所以直接复用最省事（key 含 timeout —— 它是构造参数，不能混用）。
_SEARCH_CLIENTS: dict = {}


def _search_client(base_url: str, api_key: str, timeout: float):
    k = (str(base_url), float(timeout))
    c = _SEARCH_CLIENTS.get(k)
    if c is None:
        c = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=timeout)
        _SEARCH_CLIENTS[k] = c
    return c


def _fail(text: str, error: str = "") -> dict:
    return {"ok": False, "data": None, "text": text, "error": error}

# wttr.in 的风向是 16 方位英文缩写，转成中文再给模型
WIND_CN = {
    "N": "北", "NNE": "北偏东", "NE": "东北", "ENE": "东偏北",
    "E": "东", "ESE": "东偏南", "SE": "东南", "SSE": "南偏东",
    "S": "南", "SSW": "南偏西", "SW": "西南", "WSW": "西偏南",
    "W": "西", "WNW": "西偏北", "NW": "西北", "NNW": "北偏西",
    "C": "无风",
}
HOT_FAIL = "热搜榜暂时查不到，别编，直接说查不到"

# 调用方通过 web_tools(default_city=...) 传进来的默认城市
_active_city: str = DEFAULT_CITY
_cache: dict[str, tuple[float, Any]] = {}


# ---------------------------------------------------------------- 缓存

def clear_cache() -> None:
    """清空缓存（自测用）"""
    _cache.clear()


# 🔴 失败结果**不能**按正常 TTL 缓存！

#    **同一个查询连续 10 分钟都报「查不到」**，看起来像"搜索坏了"。
#    （用户那次「什么情况」有一部分就是这个）
#    现在：失败只缓存 60 秒 —— 既不反复打已经挂掉的接口，又不会锁死 10 分钟。
FAIL_CACHE_TTL = 60.0


def _entry_ttl(value: Any, ttl: float = None) -> float:
    """失败结果的 TTL 一定要短 —— 否则一次瞬时超时会让同一个查询锁死很久。"""
    if isinstance(value, dict) and value.get("ok") is False:
        return FAIL_CACHE_TTL
    return float(ttl or CACHE_TTL)


def _cache_get(key: str, ttl: float = None, allow_disk: bool = False):
    item = _cache.get(key)
    if item:
        ts, value = item[0], item[1]
        if (time.time() - ts) < _entry_ttl(value, ttl):
            return value
    if allow_disk:
        _search_cache_load()
        d = _search_disk.get(key)
        if isinstance(d, dict):
            ts, value = float(d.get("ts") or 0), d.get("value")
            if (time.time() - ts) < _entry_ttl(value, ttl):
                _cache[key] = (ts, value)          # 回填内存，下次更快
                return value
    return None


def _cache_put(key: str, value: Any, persist: bool = False) -> None:
    _cache[key] = (time.time(), value)
    if persist:
        _search_cache_load()
        _search_disk[key] = {"ts": time.time(), "value": value}
        _search_cache_save()


# ---------------- 搜索缓存落 kv（task-53：重启不丢 + query 归一化）----------------

_search_disk: dict = {}
_search_disk_loaded = False


def _with_store(fn, default=None):
    """开一次 store 执行 fn；**任何异常都吞掉并返回 default**（工具不能因此崩）。"""
    try:
        from storage.store import Store
        with Store(_probe_db_path()) as s:
            return fn(s)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] web_tools 访问 store 失败（忽略）：{type(e).__name__} {e}")
        return default


def _search_cache_load() -> None:
    global _search_disk_loaded, _search_disk
    if _search_disk_loaded:
        return
    _search_disk_loaded = True
    raw = _with_store(lambda s: s.kv_get(SEARCH_CACHE_KV, ""), "") or ""
    if raw.strip().startswith("{"):
        try:
            d = json.loads(raw)
            if isinstance(d, dict):
                _search_disk = d
        except Exception:
            _search_disk = {}


def _search_cache_save() -> None:
    """顺手清过期项 + 控制条数，再写回 kv。"""
    global _search_disk
    now = time.time()
    alive = [(k, v) for k, v in _search_disk.items()
             if isinstance(v, dict)
             and (now - float(v.get("ts") or 0)) < _entry_ttl(v.get("value"), SEARCH_CACHE_TTL)]
    alive.sort(key=lambda kv: -float(kv[1].get("ts") or 0))
    _search_disk = dict(alive[:SEARCH_CACHE_MAX])
    _with_store(lambda s: s.kv_set(SEARCH_CACHE_KV, json.dumps(_search_disk, ensure_ascii=False)))


def clear_search_cache() -> None:
    """清空搜索缓存（内存 + kv）—— 自测用"""
    global _search_disk
    _cache.clear()
    _search_disk = {}
    _with_store(lambda s: s.kv_set(SEARCH_CACHE_KV, "{}"))


def norm_query(q: str) -> str:
    """query 归一化：去所有空白 + 转小写 + 去首尾标点。

    群聊里「KPL 冠军 」「kpl冠军」「kpl 冠军。」重复率很高，
    不归一化就是三条缓存、三次花钱。
    """
    s = re.sub(r"\s+", "", q or "").lower()
    return s.strip("，。？！,.?!、；;：:~～-—【】[]()（）\"'")


# ---------------- 当前群上下文（记账 + 日限都要知道是哪个群）----------------

_active_group: str = ""


def set_context(group_id: str = "") -> None:
    """brain.py 在**执行工具之前**调一次，把当前群告诉 web_tools。

    execute(name, arguments) 只有两个参数（冻结签名），塞不下 group_id，
    所以照 set_default_city 的做法用一个模块级上下文。
    不设也能跑：会用一个全局桶（限流/记账仍然生效，只是按群区分不了）。
    """
    global _active_group
    _active_group = str(group_id or "").strip()


def set_default_city(city: str) -> None:
    """设置默认城市（brain.py 也可以直接调这个）"""
    global _active_city
    if city and str(city).strip():
        _active_city = str(city).strip()


# ---------------------------------------------------------------- 工具定义

def build_tools(default_city: str = "") -> list[dict]:
    """**只构建**工具数组：不套覆盖层、**不改任何全局状态**（中-3：只读接口专用）。

    🔴 2026-10-05 复审：GET /api/tool_desc 以前走的是 web_tools()，而 web_tools() 会
       set_default_city() 写模块级 _active_city —— 一个只读接口在改运行期的默认城市，
       卡片里 get_weather 显示的默认城市也可能和真机不一致。只读路径一律改走这里。
    default_city 为空时沿用当前生效值（_active_city），与 web_tools() 的语义一致。
    """
    # ⚠️ city 现在**没有工具再用**（天气摘掉后）：保留这行是给恢复用的 —— 定义加回来立刻生效，
    #    也维持 build_tools(default_city) 的签名语义（web_tools() 与 routers 都照这个签名调）。
    city = str(default_city or "").strip() or _active_city
    # 🔴 2026-10-06（用户要求：只留 web_search 一个联网工具）：get_weather / get_hot_topics
    #    的**工具定义已摘掉** —— 模型看不到，就不会再想着调它们。下面 web_search 是唯一剩下的。
    #    ⚠️ 函数体**一个都没删**：get_weather() / get_hot_topics() / execute() 里的分发都还在本文件
    #    （tests/pipeline/test_web_tools.py 会直接调 W.execute("get_weather", …) 验真能查到天气；
    #      哪天想恢复，把这两个定义加回来即可）。
    out: list[dict] = []
    if _search_settings()["enabled"]:
        out.append({
            "type": "function",
            "function": {
                "name": "web_search",
                "description": (
                    "联网搜索，查模型知识里没有的、时效性强的信息。"
                    "凡是问「最近 / 最新 / 今天 / 昨天」的比赛结果、比分、谁赢了、"
                    "刚出的新闻、新版本更新、某人最近怎么样，必须先调这个，"
                    "绝对不要凭记忆回答（你的知识是过期的，会答错）。"
                    "⚠️ 问常识、聊天、群里的人和事、让它评价/闲聊，不要用这个工具。"
                    "赛程表 / 今天有没有比赛 / 几点开打 / 谁出战 / 名单 / 活动公告 / 版本或卡池更新 —— 这些同样必须查，"
                    "哪怕你「记得」有这么回事（你记得的只是旧印象，今天的具体安排你不知道）。"
                    "群里天天聊的赛事（KPL / 王者荣耀等）也不例外：越熟的话题越要查当天的，别拿旧赛程糊弄。"
                    "拿不准要不要查时：先查（搜一次很便宜，答错很贵）。"
                    "搜不到时会明确告诉你查不到，那就老实说查不到，别改口编。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "搜索关键词，例如「KPL 2026 春季赛 总决赛 结果」",
                        }
                    },
                    "required": ["query"],
                },
            },
        })
    return out


def web_tools(default_city: str = DEFAULT_CITY, remember: bool = True) -> list[dict]:
    """返回 OpenAI tools 数组里的元素列表（和 learn.save_memory_tool() 同构）。

    调用时顺便记住 default_city —— 这样 execute(name, arguments) 在 city 缺省时
    也能用上同一个默认城市（execute 只有两个参数，没法再传）。
    ⚠️ remember=False = 只构建、**不写全局状态**（routers 里的只读接口用，见中-3）。
    """
    if remember:
        set_default_city(default_city)
    out = build_tools(default_city)
    # 🔴 2026-10-05（用户要求：所有工具调用提示词可在网页改）：出口处统一套一层**说明覆盖** ——
    #    比逐个工具动手术稳（web_search 是条件追加的，这里一起覆盖到）。默认文案仍在本文件里（单一来源 ✓）。
    if registry is not None:
        for _t in out:
            _fn = _t.get("function") or {}
            if _fn.get("name"):
                _fn["description"] = registry.desc_for(str(_fn["name"]), str(_fn.get("description") or ""))
    return out


# ---------------------------------------------------------------- 解析入参

def _as_args(arguments) -> dict:
    """arguments 可能是 JSON 字符串、dict、None —— 一律容错成 dict"""
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, (str, bytes)):
        s = (arguments.decode("utf-8", "ignore") if isinstance(arguments, bytes)
             else arguments).strip()
        if not s:
            return {}
        try:
            obj = json.loads(s)
        except Exception:
            return {}
        return obj if isinstance(obj, dict) else {}
    return {}


def _fail(text: str, error: str = "") -> dict:
    return {"ok": False, "data": None, "text": text, "error": error}


# ---------------------------------------------------------------- 天气

def _weather_desc(cc: dict) -> str:
    """天气现象取中文。

    wttr.in 只有 lang=zh-cn 才会返回 lang_zh-cn 字段（lang=zh 返回的还是英文），
    所以这里优先挑字段名带 lang 且内容含中文的那个，最后才退回英文 weatherDesc。
    """
    for key, val in (cc or {}).items():
        if not str(key).startswith("lang") or not isinstance(val, list) or not val:
            continue
        s = str((val[0] or {}).get("value") or "").strip()
        if s and re.search(r"[\u4e00-\u9fff]", s):
            return s
    return ((cc.get("weatherDesc") or [{}])[0].get("value") or "").strip() or "未知"


def _parse_weather(data: dict, city: str) -> tuple:
    """wttr.in 的 j1 JSON -> (text, data)"""
    cc = (data.get("current_condition") or [{}])[0]
    desc = _weather_desc(cc)
    area = (data.get("nearest_area") or [{}])[0]
    area_name = ((area.get("areaName") or [{}])[0].get("value") or "").strip()
    # 用户给的是中文城市名就沿用（wttr 回的是拼音，中文机器人念拼音很怪）
    name = city if re.search(r"[\u4e00-\u9fff]", city) else (area_name or city)
    today = (data.get("weather") or [{}])[0]

    temp = cc.get("temp_C")
    feels = cc.get("FeelsLikeC")
    hum = cc.get("humidity")
    wind = cc.get("windspeedKmph")
    wind_dir = WIND_CN.get((cc.get("winddir16Point") or "").strip().upper(), "")
    tmin, tmax = today.get("mintempC"), today.get("maxtempC")

    bits = [f"{name} 现在：{desc}，{temp}°C"]
    if feels not in (None, ""):
        bits.append(f"体感 {feels}°C")
    if hum not in (None, ""):
        bits.append(f"湿度 {hum}%")
    if wind not in (None, ""):
        bits.append(f"风 {wind_dir}{wind}km/h".replace("km/hkm/h", "km/h"))
    text = "，".join(bits)
    if tmin not in (None, "") and tmax not in (None, ""):
        text += f"；今日 {tmin}~{tmax}°C"

    payload = {
        "city": name, "desc": desc, "temp_c": temp, "feels_c": feels,
        "humidity": hum, "wind_kmph": wind, "wind_dir": wind_dir,
        "today_min_c": tmin, "today_max_c": tmax,
    }
    return text, payload


# ---------------------------------------------------------------- HTTP 连接复用
# 🔴 性能审计【中8】：原来这两处（天气 / 热搜）都是 async with httpx.AsyncClient(...) —— 每次调用

#    这两条路前面有 10 分钟缓存挡着，频率低；但**缓存一过期就是一次 +2 秒**，而且它占着一个
#    worker 线程（bot 与网页同进程同事件循环）。
#    ⚠️ client 参数与改前**逐字一致**：timeout=TIMEOUT(8s) / follow_redirects=True / UA 头。
#    照 weflow_client._client() 抄：懒加载 + 按**事件循环**缓存（测试脚本会反复 asyncio.run，
#    换了循环必须换 client，否则 "Event loop is closed"）。
_CLIENT = None
_CLIENT_LOOP_KEY = 0


def _http_client():
    """拿一个**复用**的 AsyncClient（懒加载 + 按事件循环缓存）。"""
    global _CLIENT, _CLIENT_LOOP_KEY
    loop_key = id(asyncio.get_running_loop())
    if _CLIENT is None or _CLIENT_LOOP_KEY != loop_key or _CLIENT.is_closed:
        _CLIENT = httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True,
                                    headers={"User-Agent": UA})
        _CLIENT_LOOP_KEY = loop_key
    return _CLIENT


async def aclose_http() -> None:
    """关掉复用的 client（测试 / 优雅退出用）。不调也没关系：进程退出自然回收。"""
    global _CLIENT, _CLIENT_LOOP_KEY
    c, _CLIENT, _CLIENT_LOOP_KEY = _CLIENT, None, 0
    if c is not None and not c.is_closed:
        try:
            await c.aclose()
        except Exception:                                        # noqa: BLE001
            pass


async def _fetch_weather(city: str) -> dict:
    url = WEATHER_URL.format(city=quote(city, safe=""))
    cli = _http_client()
    r = await cli.get(url, params={"format": "j1", "lang": "zh-cn"})
    r.raise_for_status()
    return r.json()


async def get_weather(city: str = "") -> dict:
    city = (city or "").strip() or _active_city
    key = f"weather:{city}"
    hit = _cache_get(key)
    if hit is not None:
        return hit
    try:
        data = await asyncio.wait_for(_fetch_weather(city), timeout=TIMEOUT)
        text, payload = _parse_weather(data or {}, city)
        if not text:
            raise ValueError("解析不到天气字段")
        out = {"ok": True, "data": payload, "text": text, "error": ""}
    except asyncio.TimeoutError:
        out = _fail(WEATHER_FAIL, f"timeout>{TIMEOUT}s")
    except Exception as e:                       # 网络挂了也不能抛出去打断对话
        out = _fail(WEATHER_FAIL, f"{type(e).__name__}: {e}"[:200])
    _cache_put(key, out)        # 失败会被 _cache_get 按 FAIL_CACHE_TTL(60s) 处理
    return out


# ---------------------------------------------------------------- 热搜

def _parse_hot(data: dict) -> list:
    """百度热搜 JSON -> 词条列表（去重保序）"""
    words, seen = [], set()
    for card in ((data or {}).get("data") or {}).get("cards") or []:
        for item in card.get("content") or []:
            for sub in item.get("content") or []:
                w = str((sub or {}).get("word") or "").strip()
                if w and w not in seen:
                    seen.add(w)
                    words.append(w[:HOT_MAX_CHARS])
    return words


async def _fetch_hot() -> dict:
    cli = _http_client()                     # 与 _fetch_weather 共用同一个复用 client
    r = await cli.get(HOT_URL, params={"platform": "wise", "tab": "realtime"})
    r.raise_for_status()
    return r.json()


async def get_hot_topics() -> dict:
    key = "hot"
    hit = _cache_get(key)
    if hit is not None:
        return hit
    try:
        data = await asyncio.wait_for(_fetch_hot(), timeout=TIMEOUT)
        words = _parse_hot(data)
        if not words:
            raise ValueError("解析不到热搜条目")
        top = words[:HOT_TOP_N]
        text = "百度热搜（实时，前%d）：\n" % len(top) + "\n".join(
            f"{i}. {w}" for i, w in enumerate(top, 1))
        out = {"ok": True, "data": {"count": len(words), "top": top},
               "text": text, "error": ""}
    except asyncio.TimeoutError:
        out = _fail(HOT_FAIL, f"timeout>{TIMEOUT}s")
    except Exception as e:
        out = _fail(HOT_FAIL, f"{type(e).__name__}: {e}"[:200])
    _cache_put(key, out)
    return out


# ---------------------------------------------------------------- 联网搜索


# ---------------- 记账 + 每日上限（task-53）----------------

def _record_search_usage(resp, model: str, kind: str = "search", provider: str = "") -> None:
    """把这一次搜索的 token 写进 usage 表（kind 默认 'search'）。

    以前搜索**完全不记账** → 用量面板看不到搜索花了多少，用户问「搜索花多少钱」查不到。
    失败只警告，绝不影响搜索本身。

    🔴 2026-10-06（用户发现）：网页上的【测试搜索能力】也是**真发请求、真花钱** ——
       它走 kind='search_probe'（用量页显示「搜索测试」）。别再只记真搜索那一条路 ✗。
    """
    u = getattr(resp, "usage", None)
    if u is None:
        return
    pt = int(getattr(u, "prompt_tokens", 0) or 0)
    ct = int(getattr(u, "completion_tokens", 0) or 0)
    tt = int(getattr(u, "total_tokens", 0) or 0)
    # 🔴 2026-10-07：带上当前轮的 request_id —— 用量页 search 行才能**点击跳转**那一轮的上下文
    _rid = ""
    try:
        _rid = prompt_log.current_request_id() or ""
    except Exception:                                # noqa: BLE001
        _rid = ""
    # 2026-11-30：耗时跟着 resp 过来（走 run_chat 的调用会带上 _bot_elapsed_ms），
    # 用量页「用时」列才不会是空的。拿不到就 None（显示「—」）。
    _ems = getattr(resp, "_bot_elapsed_ms", None)
    _with_store(lambda s: s.usage_add(model, kind, pt, ct,
                                      total_tokens=tt or None,
                                      group_id=_active_group, speaker="", provider=provider,
                                      request_id=_rid, elapsed_ms=_ems))


def search_daily_limit() -> int:
    """每群每天的搜索上限；0 = 不限。"""
    ai = _cfg_ai()
    try:
        return int(ai.get("search_daily_limit", 50) or 0)
    except (TypeError, ValueError):
        return 50


def _day_key() -> str:
    """键里带日期 = **惰性重置**：日期一变 key 就变了，天然归零，不需要定时任务。"""
    return "search:day:%s:%s" % (_active_group or "-", time.strftime("%Y-%m-%d"))


def search_used_today() -> int:
    """今天这个群已经搜了多少次。"""
    v = _with_store(lambda s: s.kv_get(_day_key(), "0"), "0")
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _bump_search_used() -> int:
    """记一次（+1），返回加完后的值。"""
    def fn(s):
        k = _day_key()
        cur = int(s.kv_get(k, "0") or 0) + 1
        s.kv_set(k, str(cur))
        return cur
    return int(_with_store(fn, 0) or 0)


# ---------------- Tavily 独立搜索（2026-10-18）----------------

def _render_hits(rows: list, query: str, provider: str, answer: str = ""):
    """三家的**同一套**输出格式（用户定版）：先摘要（有才加），再逐条
    「标题 / URL / [日期] / 摘要」，每条内容截断 SNIPPET_MAX(400) 字。

    返回 (text, data)；没有可用结果返回 None。
    """
    if not rows:
        return None
    label = SEARCH_CHAIN_LABELS.get(provider, provider)
    parts = []
    if answer:
        parts.append("%s 摘要：%s" % (label, answer))
    for i, r in enumerate(rows, 1):
        parts.append("%d. %s" % (i, r["title"]))
        if r.get("url"):
            parts.append("URL：" + r["url"])
        if r.get("published"):
            parts.append("日期：" + r["published"])
        if r.get("content"):
            parts.append("摘要：" + r["content"])
    text = "\n".join(parts).strip()
    payload = {"query": query, "provider": provider, "count": len(rows),
               "answer": answer, "results": rows}
    return text, payload


def _format_tavily(data: dict, query: str):
    """Tavily 的 JSON -> (给模型看的 text, 结构化 data)；没有可用结果返回 None。"""
    results = [x for x in ((data or {}).get("results") or []) if isinstance(x, dict)]
    rows = []
    for r in results:
        title = str(r.get("title") or "").strip()
        url = str(r.get("url") or "").strip()
        content = str(r.get("content") or "").strip()[:SNIPPET_MAX]
        if not (title or url or content):
            continue
        rows.append({"title": title or "(无标题)", "url": url, "content": content})
    answer = str((data or {}).get("answer") or "").strip()
    return _render_hits(rows, query, "tavily", answer)


def _format_exa(data: dict, query: str):
    """Exa 的 JSON -> (text, data)。

    Exa 返回 {"results": [{title, url, text, publishedDate, author}]}，**没有 answer**
    （所以 text 直接从第 1 条开始，与 Tavily 无摘要时同构）。
    """
    results = [x for x in ((data or {}).get("results") or []) if isinstance(x, dict)]
    rows = []
    for r in results:
        title = str(r.get("title") or "").strip()
        url = str(r.get("url") or "").strip()
        content = str(r.get("text") or r.get("content") or "").strip()[:SNIPPET_MAX]
        published = str(r.get("publishedDate") or r.get("published_date") or "").strip()
        author = str(r.get("author") or "").strip()
        if not (title or url or content):
            continue
        row = {"title": title or "(无标题)", "url": url, "content": content}
        if published:
            row["published"] = published
        if author:
            row["author"] = author
        rows.append(row)
    return _render_hits(rows, query, "exa")


def _format_parallel(data: dict, query: str):
    """Parallel 的 JSON -> (text, data)。

    返回 {"results": [{url, title, publish_date, excerpts: [...]}]}：
    excerpts 可能多条，拼成一段再截断 400 字；publish_date 可能为 null。
    """
    results = [x for x in ((data or {}).get("results") or []) if isinstance(x, dict)]
    rows = []
    for r in results:
        title = str(r.get("title") or "").strip()
        url = str(r.get("url") or "").strip()
        excerpts = r.get("excerpts") or []
        if isinstance(excerpts, str):
            excerpts = [excerpts]
        content = "\n".join(str(x).strip() for x in excerpts if str(x).strip())[:SNIPPET_MAX]
        published = str(r.get("publish_date") or r.get("publishedDate") or "").strip()
        if not (title or url or content):
            continue
        row = {"title": title or "(无标题)", "url": url, "content": content}
        if published:
            row["published"] = published
        rows.append(row)
    return _render_hits(rows, query, "parallel")


async def _tavily_search(query: str, api_key: str) -> dict:
    """真发一次 Tavily 搜索。失败让调用方统一转成「查不到，别编」。"""
    body = {"api_key": api_key, "query": query,
            "max_results": TAVILY_MAX_RESULTS,
            "include_answer": True, "search_depth": "basic"}
    # 复用天气/热搜那个按事件循环缓存的 client（构造一次要 0.6~2.7 秒，别每次搜都新建）；
    # timeout 用**单次请求覆盖**（client 默认 8 秒，是给天气的）。
    cli = _http_client()
    resp = await asyncio.wait_for(
        cli.post(TAVILY_URL, json=body, timeout=TAVILY_TIMEOUT), timeout=TAVILY_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        raise ValueError("Tavily 返回不是 JSON 对象")
    parsed = _format_tavily(data, query)
    if parsed is None:
        raise ValueError("Tavily 空结果（results 为空）")
    text, payload = parsed
    log.info("🌐 Tavily 搜索 → %d 条结果", payload["count"])
    return {"ok": True, "data": payload, "text": text, "error": ""}


async def _search_exa(query: str, api_key: str) -> dict:
    """真发一次 Exa 搜索（POST https://api.exa.ai/search，header x-api-key）。

    失败（429 / 5xx / 超时 / 空结果）一律抛给调用方 —— web_search 的链会换下一家，
    所以这里**不需要**也不该自己吞异常。
    """
    body = {"query": query, "numResults": EXA_MAX_RESULTS,
            "contents": {"text": {"maxCharacters": SNIPPET_MAX}}}
    cli = _http_client()
    resp = await asyncio.wait_for(
        cli.post(EXA_URL, json=body, headers={"x-api-key": api_key},
                 timeout=EXA_TIMEOUT), timeout=EXA_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        raise ValueError("Exa 返回不是 JSON 对象")
    parsed = _format_exa(data, query)
    if parsed is None:
        raise ValueError("Exa 空结果（results 为空）")
    text, payload = parsed
    log.info("🌐 Exa 搜索 → %d 条结果", payload["count"])
    return {"ok": True, "data": payload, "text": text, "error": ""}


async def _search_parallel(query: str, api_key: str) -> dict:

    body = {"search_queries": [query], "objective": query}
    cli = _http_client()
    resp = await asyncio.wait_for(
        cli.post(PARALLEL_URL, json=body, headers={"x-api-key": api_key},
                 timeout=PARALLEL_TIMEOUT), timeout=PARALLEL_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        raise ValueError("Parallel 返回不是 JSON 对象")
    parsed = _format_parallel(data, query)
    if parsed is None:
        raise ValueError("Parallel 空结果（results 为空）")
    text, payload = parsed
    log.info("🌐 Parallel 搜索 → %d 条结果", payload["count"])
    return {"ok": True, "data": payload, "text": text, "error": ""}


#: 链里 type -> 具体搜索实现（model 单独走 _search_via_model）
_PROVIDER_SEARCHERS = {"tavily": _tavily_search, "exa": _search_exa,
                       "parallel": _search_parallel}


async def _search_via_model(query: str, st: dict) -> dict:
    """原来的「模型链搜索」路径（从 web_search 里原样抽出，行为不变）。

    返回 {ok, data, text, error}；**不写缓存、不计数** —— 缓存与日限由 web_search
    的整条供应商链共用（一次搜索算一次）。
    """
    q = query
    target = _pick_search_target(st)

    async def _run(_tmo_run):
        cli = _search_client(target["base_url"], target["api_key"], _tmo_run)

        #    00:00~08:00 窗口「今天」会系统性差一天）-> 每次现算北京时间写进 system ✓
        _now = time.strftime("%Y年%m月%d日 %H:%M（%A）", time.localtime())
        # 🔴 2026-10-06：**每次现读**（prompt_files.search_text()）—— 网页保存的提示词下一次搜索即生效。
        _sys = prompt_files.search_text() + f"\n6. 当前北京时间是 {_now} —— 回答里的「今天/现在/最新」一律以此为准。"
        resp = await cli.chat.completions.create(
            model=target["model"],
            messages=[{"role": "system", "content": _sys},
                      {"role": "user", "content": f"请联网搜索并回答：{q}"}],
            temperature=0.2,
            max_tokens=600,

            #   enable_search=True  —— 真正的联网开关（平台去搜，结果回填）

            #        基线            total=2014  completion=231  reasoning=290字  正文=69字
            #        enable_thinking=False  total=1851  completion=104  reasoning=0  正文=165字
            #     既省一半 completion token，**正文还更长**（思考会挤掉正文预算）。
            #     ⚠️ Qwen/通义系参数名是 enable_thinking；如果换别家要改这里，
            #        probe_search_backends() 会告诉你那家支不支持。
            extra_body=_strategy_body(target["strategy"]),
        )
        # 花了钱就记 —— 哪怕后面正文解析失败、超时，这次调用也已经计费了
        _record_search_usage(resp, target["model"], provider=(target.get("via") or st.get("provider") or ""))
        return (resp.choices[0].message.content or "").strip()

    # 2026-10-10（交叉审计 P0）：**重写成显式 for 循环**。
    #   旧版用 for/else 且 text 只在循环里赋值 —— 「没配链/只配主家」时 _tgs[:-1] 为空 ->
    #   直接进 else -> 紧接的 if not text 抛 UnboundLocalError（被下面 except 吞掉）
    #   -> **一次请求都不发**，线上表现为永远「搜索服务暂时查不到」；最后一家也永远轮不到。
    _tgs = (st.get("chain") or []) or [target]
    text = ""
    _last = ""
    for _i, _t in enumerate(_tgs):
        target = _t
        # 🔴 2026-10-11：**每家自己的超时优先**（网页上逐行配的），没配才用全局 st['timeout']。
        #    与 brain/kb_plan 同一个口径：链项 timeout 是"这一家最多等多久"，各家互不侵占。
        try:
            _tmo_i = float((_t or {}).get("timeout") or 0) or float(st["timeout"])
        except (TypeError, ValueError):
            _tmo_i = float(st["timeout"])
        try:
            text = await asyncio.wait_for(_run(_tmo_i), timeout=_tmo_i)
        except asyncio.TimeoutError:
            text = ""
            _last = "timeout>%ss" % _tmo_i
        except Exception as _e:                                # noqa: BLE001
            text = ""
            _last = "%s: %s" % (type(_e).__name__, _e)
        if text:
            break
        log.warning("🔎 联网搜索第 %d/%d 家「%s」失败（%s），换下一家",
                    _i + 1, len(_tgs), (_t or {}).get("via") or (_t or {}).get("model"), str(_last)[:80])
    # 2026-10-10（复验问题①）：这里**不再重试一次** —— 循环已经覆盖了全部成员（含最后一家），

    #   用户体感是失败要多等一个超时、还多花一次钱。
    if not text:
        return _fail(SEARCH_FAIL, str(_last or "搜索模型返回空内容")[:200])
    return {"ok": True,
            "data": {"query": q, "model": target["model"], "via": target["via"],
                     "strategy": target["strategy"]},
            "text": text, "error": ""}


async def web_search(query: str) -> dict:
    """联网搜索。失败一律 ok=False + 「查不到，别编」，绝不抛异常、绝不编造。

    2026-10-18（搜索供应商链）：按 search.search_chain 的顺序**逐家尝试** ——
    某家失败（超时 / 429 / 5xx / 空结果 / 没配 Key）自动换下一家；type=model 走原
    模型链；全链失败才返回 SEARCH_FAIL。缓存与日限**整条链共用**（缓存键不变，
    一次搜索算一次），所以换家重试不会多算次数。
    """
    q = (query or "").strip()
    if not q:
        return _fail("搜索关键词为空，别编，直接说查不到", "empty_query")
    # 归一化 key：大小写 / 空格 / 尾部标点都不算新查询（群聊里重复问概率很高）
    key = "search:" + norm_query(q)
    hit = _cache_get(key, ttl=SEARCH_CACHE_TTL, allow_disk=True)
    if hit is not None:
        return hit                       # 命中缓存：不花钱，也不占日限

    st = _search_settings()
    if not st["enabled"]:
        out = _fail("联网搜索已关闭，别编，直接说查不到", "search_disabled")
        _cache_put(key, out, persist=True)
        return out

    # 🔴 上限**前置判断**：在调模型之前就拦住 —— 这是唯一能真正省钱的位置（借 affection 的模式）
    limit = search_daily_limit()
    if limit > 0 and search_used_today() >= limit:
        return _fail(DAILY_LIMIT_FAIL % limit, "daily_limit")
    _bump_search_used()                 # 整条链算一次搜索（换家重试不再加）

    # 🔴 2026-10-18（搜索供应商链）：按链顺序试 —— 某家失败自动换下一家，模型链兜底。
    #    链的解析（含老配置兼容）在 _search_settings：没有 search_chain 时按 provider_mode
    #    合成（tavily -> [tavily, model]；native -> [model]）。
    chain = st.get("search_chain") or [{"type": "model"}]
    keys = st.get("keys") or {}
    out = _fail(SEARCH_FAIL, "搜索链为空")
    _last = "搜索链为空"
    _ok = False
    for _i, _item in enumerate(chain, 1):
        _type = str((_item or {}).get("type") or "model").strip().lower()
        _label = SEARCH_CHAIN_LABELS.get(_type, _type)
        if _type == "model":
            # 模型链项：走原逻辑（内部还有自己的第 1/2/3 家模型链）
            try:
                out = await _search_via_model(q, st)
            except Exception as e:                            # noqa: BLE001
                out = _fail(SEARCH_FAIL, "%s: %s" % (type(e).__name__, str(e)[:160]))
        else:
            _key = str(keys.get(_type) or "")
            _fn = _PROVIDER_SEARCHERS.get(_type)
            if _fn is None:
                _last = "不认识的搜索家：%s" % _type
                log.warning("🌐 搜索链第 %d/%d 家 %s → 不认识，跳过", _i, len(chain), _label)
                continue
            if not _key:
                # 链里点了这一家但没配 Key：跳过（不装死，明说一句便于排查）
                _last = "%s 没配 Key" % _label
                log.warning("🌐 搜索链第 %d/%d 家 %s → 未配置 Key，跳过", _i, len(chain), _label)
                continue
            try:
                out = await _fn(q, _key)
            except asyncio.TimeoutError:
                out = _fail(SEARCH_FAIL, "timeout>%ss" % SEARCH_CHAIN_TIMEOUTS.get(_type, 20.0))
            except Exception as e:                            # noqa: BLE001 - HTTP/解析/网络都不能打断对话
                out = _fail(SEARCH_FAIL, "%s: %s" % (type(e).__name__, str(e)[:160]))
        if out.get("ok") and str(out.get("text") or "").strip():
            _data = out.get("data") or {}
            _what = ("%s 条结果" % _data["count"]) if _data.get("count") else (
                _data.get("via") or _data.get("model") or "有内容")
            log.info("🌐 搜索链第 %d/%d 家 %s → ok（%s）", _i, len(chain), _label, _what)
            _ok = True
            break
        _last = str(out.get("error") or "空结果")
        # 异常文本可能带换行（httpx 的报错就是多行）—— 单行化，保证「每家一行」好排查
        _why_log = " ".join(_last.split())[:120]
        log.warning("🌐 搜索链第 %d/%d 家 %s → 失败：%s，换下一家",
                    _i, len(chain), _label, _why_log)
    if not _ok:
        # 全链失败：统一「查不到，别编」（失败只缓存 60 秒，见 _cache_get 的 FAIL_CACHE_TTL）
        out = _fail(SEARCH_FAIL, str(_last or "搜索链全部失败")[:200])
    # 成功缓存 1 小时并**落 kv**（重启不丢）；失败 60 秒（以前无条件按 10 分钟缓存，
    # 一次瞬时超时会让同一个查询连续 10 分钟报「查不到」）
    _cache_put(key, out, persist=True)
    return out


PROBE_QUERY = "今天北京的天气和气温是多少度？另外现在百度热搜第一名是什么？最新一场KPL比赛比分是多少？"   # 🔴 2026-10-06（用户要求）：混合多信源的时效性问题 —— 天气+热搜+比分，靠记忆蒙不出来，真联网才答得全 ✓


async def probe_search_backends(base_url: str = "", api_key: str = "",
                                models: list = None, timeout: float = 60.0,
                                max_tokens: int = 400,
                                strategies: list = None,
                                stop_on_first_ok: bool = False,
                                query: str = "") -> list:
    """探测哪些模型真的透传了搜索能力（给网页「模型」tab 的"测试搜索能力"用）。

    依次试三种业界写法：
      1. enable_search=True                （通义/百炼系）
      2. tools=[{type: web_search}]         （智谱系）
      3. tools=[{type: builtin_function, function: {$web_search}}]  （Kimi 系）
    返回 [{model, strategy, ok, seconds, snippet, error}]
    """
    st = _search_settings()
    base = (base_url or st["base_url"]).strip()
    key = (api_key or st["api_key"]).strip()
    # 🔴 2026-10-06（用户要求）：网页那个「测试查询内容」框 —— **输什么就按什么搜**；
    #    留空才用内置的时效性问题（PROBE_QUERY）。
    probe_q = (query or "").strip() or PROBE_QUERY
    if models is None:
        models = [st["model"]]
    names = strategies or list(SEARCH_STRATEGIES.keys())
    STRATS = [(n, SEARCH_STRATEGIES[n]()) for n in names if n in SEARCH_STRATEGIES]
    results = []

    async def one(model: str, tag: str, extra: dict):
        cli = _search_client(base, key, timeout)
        t0 = time.time()
        try:
            r = await cli.chat.completions.create(
                model=model,
                # 🔴 2026-10-06：**带上那段系统提示词** —— 探测与真搜索**同一条路**（同源提示词）。
                # 🔴 2026-10-06（用户要求）：user 这条 = 网页上那个「测试查询内容」框
                #    （probe_q：输什么就搜什么；留空 = 内置的时效性问题）。
                messages=[{"role": "system", "content": prompt_files.search_text()},
                          {"role": "user", "content": probe_q}],
                max_tokens=max_tokens, temperature=0.2, extra_body=extra)
            # 🔴 2026-10-06（用户发现「搜索测试也要记账」）：探测**每次请求都真花钱** ——
            #    照真搜索**同一位置**记（拿到 resp 立刻记：后面就算解析失败/报错，钱也已经花了）。
            _record_search_usage(r, model, kind="search_probe", provider=st.get("provider") or "")
            txt = (r.choices[0].message.content or "").strip()
            low = txt[:200]
            # 判据：有内容、且不是"我没法联网 / 没查到"这类托词。
            # 🔴 2026-10-06：上面加了提示词之后，**搜不到的模型会照提示词回「没查到相关结果」**
            #    （那句本来是给真搜索兜底的）—— 不把它算托词的话，不能搜的模型会全变成 ok=True ✗
            refuse = any(w in low for w in ("无法联网", "不能联网", "没有实时", "还未举行",
                                            "我的知识截止", "无法获取实时",
                                            "没查到相关结果", "没有查到相关结果"))
            ok = bool(txt) and not refuse

            #    gcli-gemini-3.8-flash / gcli-gemini-3.1-flash-lite 都 ok=True ✗），只有模型名自带
            #    search 标记（公益站的 -search 变体）才算真能搜 ✓。
            if ok and tag == "native" and "search" not in str(model).lower():
                ok = False
            return {"model": model, "strategy": tag, "ok": ok,
                    "seconds": round(time.time() - t0, 1),
                    "snippet": low[:160].replace("\n", " "),
                    "error": "" if txt else "空内容"}
        except Exception as e:
            return {"model": model, "strategy": tag, "ok": False,
                    "seconds": round(time.time() - t0, 1), "snippet": "",
                    "error": f"{type(e).__name__}: {str(e)[:120]}"}

    for m in models:
        best = None
        for tag, extra in STRATS:
            r = await one(m, tag, extra)
            results.append(r)
            if r["ok"] and best is None:
                best = r
                if stop_on_first_ok:
                    break
        # 探测结果落地缓存：下次搜索就能"优先用主服务商"而不用现场再探一遍
        _remember_probe(base, m, best, query=query)
    return results


# ---------------------------------------------------------------- 入口

async def execute(name: str, arguments) -> dict:
    """执行一次工具调用。绝不抛异常 —— 出错也要返回 ok=False 的 dict。"""
    try:
        args = _as_args(arguments)
        if name == "get_weather":
            return await get_weather(str(args.get("city") or ""))
        if name == "get_hot_topics":
            return await get_hot_topics()
        if name == "web_search":
            return await web_search(str(args.get("query") or ""))
        return _fail(f"没有这个工具：{name}", "unknown_tool")
    except Exception as e:                        # 兜底：任何意外都不许打断对话
        return _fail("工具执行出错，别编，直接说查不到", f"{type(e).__name__}: {e}"[:200])


if __name__ == "__main__":                        # 手动试一下
    async def _demo():
        for nm, ar in (("get_weather", {"city": "北京"}),
                       ("get_weather", {}),
                       ("get_hot_topics", {}),
                       ("nope", {})):
            res = await execute(nm, ar)
            print(f"--- {nm} {ar} -> ok={res['ok']} err={res['error']!r}")
            print(res["text"])
            print()
    asyncio.run(_demo())
