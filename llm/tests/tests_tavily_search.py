# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import logging
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

os.environ.setdefault("WXBOT_TEST", "1")

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

import httpx                                                 # noqa: E402
import llm.web_tools as W                                    # noqa: E402

RESULTS = {"pass": 0, "fail": 0}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


class FakeStore:
    """web_tools 用到的 kv / usage_add 的最小实现（内存，绝不碰真 bot.db）。"""

    def __init__(self):
        self.kv = {}
        self.usage = []

    def kv_get(self, key, default=""):
        return self.kv.get(key, default)

    def kv_set(self, key, value):
        self.kv[key] = value

    def usage_add(self, *a, **kw):
        self.usage.append((a, kw))


class FakeTavilyClient:
    """替代 httpx.AsyncClient：记录请求，按类变量返回成功/失败/超时。"""

    calls = []
    payload = None
    status = 200
    timeout = False

    def __init__(self, *a, **k):
        self.is_closed = False

    async def post(self, url, json=None, timeout=None):
        type(self).calls.append({"url": url, "json": json, "timeout": timeout})
        if type(self).timeout:
            raise asyncio.TimeoutError()
        return FakeTavilyResponse(type(self).payload, type(self).status)

    async def aclose(self):
        self.is_closed = True


class FakeTavilyResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            req = httpx.Request("POST", W.TAVILY_URL)
            raise httpx.HTTPStatusError(
                "HTTP %d" % self.status_code, request=req,
                response=httpx.Response(self.status_code, request=req))

    def json(self):
        return self._payload


class FakeCompletions:
    calls = []

    async def create(self, **kw):
        type(self).calls.append(kw)
        msg = SimpleNamespace(content="模型链搜到的内容：KPL 冠军是 XXX（mock）")
        return SimpleNamespace(
            choices=[SimpleNamespace(message=msg)],
            usage=SimpleNamespace(prompt_tokens=11, completion_tokens=22, total_tokens=33))


class FakeOpenAI:
    """替代 _search_client 的返回值（模型链 fallback 用）。"""

    def __init__(self):
        self.chat = SimpleNamespace(completions=FakeCompletions())


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.msgs = []

    def emit(self, record):
        self.msgs.append(record.getMessage())


SETTINGS = {}
STORE = FakeStore()
LIMIT = [50]
CAP = Capture()


def _settings(key="", provider="", model="m-search", base_url="https://search.test/v1", chain=None, provider_mode=""):
    return {
        "providers": [{
            "id": "p1", "name": "主服务商", "enabled": True,
            "base_url": "https://main.test/v1", "api_key": "sk-main",
            "models": [{"id": "m-main"}],
        }],
        "active_provider": "p1", "active_model": "m-main",
        "search": {
            "enabled": True, "provider": provider, "model": model,
            "base_url": base_url, "timeout": 45,
            "chain": chain if chain is not None else [{"provider": "p1", "model": "m-main"}],
            **({"tavily_api_key": key} if key else {}),
            # 2026-10-18（搜索供应商链）：本文件只验 **Tavily 单家** 的行为 ——
            # 显式给 [tavily] 链，避免「Tavily 失败 -> 模型链兜底」把失败路径掩盖掉
            # （兜底/换家由 llm/tests/tests_search_chain.py 专门覆盖）。
            **({"search_chain": [{"type": "tavily"}]} if key else {}),
            # 2026-10-18：走哪条路由由 provider_mode 决定（Key 只是凭证）；

            **({"provider_mode": (provider_mode or "tavily")} if (key or provider_mode) else {}),
        },
    }


def _reset(new_settings=None):
    global SETTINGS, STORE
    SETTINGS.clear()
    SETTINGS.update(new_settings or _settings())
    STORE = FakeStore()
    W._cache.clear()
    W._search_disk = {}
    W._search_disk_loaded = False
    W._probe_loaded = True
    W._probe_cache = {}
    W._CLIENT = None
    W._CLIENT_LOOP_KEY = 0
    W._active_group = ""
    FakeTavilyClient.calls = []
    FakeTavilyClient.payload = None
    FakeTavilyClient.status = 200
    FakeTavilyClient.timeout = False
    FakeCompletions.calls = []
    CAP.msgs = []


def _run(coro):
    return asyncio.run(coro)


def main():
    global SETTINGS, STORE
    tmp = tempfile.mkdtemp(prefix="wxb-tavily-")
    old_root = os.environ.get("WXBOT_DATA_ROOT")
    os.environ["WXBOT_DATA_ROOT"] = str(Path(tmp) / "data")

    old_raw = W._ai_settings_raw
    old_store = W._with_store
    old_search_client = W._search_client
    old_limit = W.search_daily_limit
    old_client = W.httpx.AsyncClient
    old_level = W.log.level

    def fake_raw():
        return SETTINGS

    def fake_store(fn, default=None):
        return fn(STORE)

    W._ai_settings_raw = fake_raw
    W._with_store = fake_store
    W.search_daily_limit = lambda: LIMIT[0]
    W.httpx.AsyncClient = FakeTavilyClient
    W.log.addHandler(CAP)
    W.log.setLevel(logging.INFO)

    try:
        # ============ 1. 配置解析 ============
        print("\n1) _search_settings：Key / tavily_enabled")
        _reset(_settings())
        st = W._search_settings()
        ok(st.get("tavily_api_key") == "" and st.get("tavily_enabled") is False,
           "无 Key 无 provider=tavily -> 不启用")
        _reset(_settings(key=("tvly-" + "abc" + "1" * 5)))
        st = W._search_settings()
        ok(st.get("tavily_api_key") == ("tvly-" + "abc" + "1" * 5) and st.get("tavily_enabled") is True,
           "有 Key -> 回 Key 且 tavily_enabled=True")
        _reset(_settings(provider="tavily"))
        st = W._search_settings()
        ok(st.get("tavily_enabled") is False and st.get("provider_mode") == "tavily",
           "模式 tavily 但没 Key -> 不启用（退回模型链）")

        # ============ 2. Tavily 成功 ============
        print("\n2) Tavily 成功：answer + results -> 文本；content 截断 400")
        _reset(_settings(key=("tvly-" + "abc" + "1" * 5)))
        FakeTavilyClient.payload = {
            "answer": "KPL 2026 春季赛总决赛冠军是 XXX。",
            "results": [
                {"title": "标题A", "url": "https://a.test/1", "content": "A" * 450},
                {"title": "标题B", "url": "https://b.test/2", "content": "B" * 10},
            ],
        }
        out = _run(W.web_search("KPL 冠军"))
        ok(out.get("ok") is True, "ok=True")
        text = out.get("text") or ""
        ok("Tavily 摘要：KPL 2026 春季赛总决赛冠军是 XXX。" in text, "先给 Tavily 摘要 answer")
        ok("1. 标题A" in text and "URL：https://a.test/1" in text, "逐条给标题 / URL")
        ok(("摘要：" + "A" * 400) in text and ("A" * 401) not in text,
           "content 每条截断到 400 字")
        ok(out["data"].get("count") == 2 and out["data"].get("provider") == "tavily",
           "data.count=2 / provider=tavily")
        call = FakeTavilyClient.calls[0]
        ok(call["url"] == "https://api.tavily.com/search", "POST https://api.tavily.com/search")
        ok(call["json"].get("api_key") == ("tvly-" + "abc" + "1" * 5)
           and call["json"].get("query") == "KPL 冠军"
           and call["json"].get("max_results") == 5
           and call["json"].get("include_answer") is True
           and call["json"].get("search_depth") == "basic",
           "请求体：api_key/query/max_results=5/include_answer/search_depth=basic")
        ok(call["timeout"] == 20.0, "超时 20 秒")
        ok(any("🌐 Tavily 搜索 → 2 条结果" in m for m in CAP.msgs),
           "成功日志：🌐 Tavily 搜索 → N 条结果")
        ok(STORE.kv.get(W._day_key()) == "1", "Tavily 也计入日限（搜索次数 +1）")
        ok(len(STORE.usage) == 0, "Tavily 不写 token 用量（没有模型 token）")

        # ============ 3. HTTP 500 ============
        print("\n3) HTTP 500 -> ok=False + 查不到别编 + warning")
        _reset(_settings(key=("tvly-" + "abc" + "1" * 5)))
        FakeTavilyClient.status = 500
        out = _run(W.web_search("KPL 500"))
        ok(out.get("ok") is False and out.get("text") == W.SEARCH_FAIL,
           "ok=False 且 text 是 SEARCH_FAIL（查不到，别编）")
        ok("HTTPStatusError" in (out.get("error") or ""), "error 带异常类型")
        ok(any("🌐 搜索链第 1/1 家 Tavily → 失败" in m and "HTTPStatusError" in m
               for m in CAP.msgs), "失败 warning 带 reason（搜索链日志）")

        # ============ 4. 空结果 ============
        print("\n4) 空结果 -> ok=False")
        _reset(_settings(key=("tvly-" + "abc" + "1" * 5)))
        FakeTavilyClient.payload = {"answer": "只有摘要没有条目", "results": []}
        out = _run(W.web_search("空结果"))
        ok(out.get("ok") is False and out.get("text") == W.SEARCH_FAIL,
           "results 为空 -> 查不到（不拿摘要冒充结果）")
        ok("空结果" in (out.get("error") or ""), "error 标明空结果")

        # ============ 5. 超时 ============
        print("\n5) 超时 -> ok=False（reason 带 timeout）")
        _reset(_settings(key=("tvly-" + "abc" + "1" * 5)))
        FakeTavilyClient.timeout = True
        out = _run(W.web_search("超时"))
        ok(out.get("ok") is False and "timeout" in (out.get("error") or ""),
           "超时 -> ok=False / error 带 timeout")
        ok(any("🌐 搜索链第 1/1 家 Tavily → 失败" in m for m in CAP.msgs),
           "超时也打 warning（搜索链日志）")

        # ============ 6. 无 Key -> 模型链 fallback ============
        print("\n6) 无 Key -> 完全回落到模型链（Tavily 一次都不发）")
        _reset(_settings(key=""))
        old_sc = W._search_client
        W._search_client = lambda base_url, api_key, timeout: FakeOpenAI()
        try:
            out = _run(W.web_search("无 Key 查询"))
        finally:
            W._search_client = old_sc
        ok(out.get("ok") is True, "模型链路径 ok=True（老逻辑没被破坏）")
        ok("模型链搜到的内容" in (out.get("text") or ""), "text 来自模型链")
        ok(FakeTavilyClient.calls == [], "Tavily 请求次数 = 0")
        ok(len(FakeCompletions.calls) == 1, "模型链 chat.completions 调用 1 次")

        # ============ 7. 日限拦截 ============
        print("\n7) 日限拦截：到上限直接返回，不发请求")
        _reset(_settings(key=("tvly-" + "abc" + "1" * 5)))
        LIMIT[0] = 1
        STORE.kv[W._day_key()] = "1"
        try:
            out = _run(W.web_search("超限查询"))
        finally:
            LIMIT[0] = 50
        ok(out.get("ok") is False and out.get("error") == "daily_limit",
           "error=daily_limit")
        ok("联网搜索次数用完" in (out.get("text") or ""), "文案是日限用完")
        ok(FakeTavilyClient.calls == [], "被拦截时 Tavily 一次都不发")

        # ============ 8. 缓存命中 ============
        print("\n8) 缓存命中：第二次不再发请求（内存 + 落盘）")
        _reset(_settings(key=("tvly-" + "abc" + "1" * 5)))
        FakeTavilyClient.payload = {
            "answer": "缓存摘要",
            "results": [{"title": "缓存标题", "url": "https://cache.test/1", "content": "缓存内容"}],
        }
        first = _run(W.web_search("缓存查询"))
        ok(first.get("ok") is True and len(FakeTavilyClient.calls) == 1, "第一次真发 1 次")
        # 清掉内存缓存，只留落盘缓存 -> 验证 allow_disk 命中，且不再发请求
        W._cache.clear()
        FakeTavilyClient.calls = []
        FakeTavilyClient.status = 500          # 万一又发请求，会失败 —— 能区分缓存
        second = _run(W.web_search("缓存查询"))
        ok(second.get("ok") is True and second.get("text") == first.get("text"),
           "第二次命中缓存，结果一致")
        ok(FakeTavilyClient.calls == [], "缓存命中后不再发请求")
        ok(STORE.usage == [], "缓存命中也不写 token 用量")

    finally:
        W._ai_settings_raw = old_raw
        W._with_store = old_store
        W._search_client = old_search_client
        W.search_daily_limit = old_limit
        W.httpx.AsyncClient = old_client
        W.log.removeHandler(CAP)
        W.log.setLevel(old_level)
        if old_root is None:
            os.environ.pop("WXBOT_DATA_ROOT", None)
        else:
            os.environ["WXBOT_DATA_ROOT"] = old_root

    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败"
              % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
