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
    def __init__(self):
        self.kv = {}
        self.usage = []

    def kv_get(self, key, default=""):
        return self.kv.get(key, default)

    def kv_set(self, key, value):
        self.kv[key] = value

    def usage_add(self, *a, **kw):
        self.usage.append((a, kw))


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            req = httpx.Request("POST", "https://fake.test/")
            raise httpx.HTTPStatusError(
                "HTTP %d" % self.status_code, request=req,
                response=httpx.Response(self.status_code, request=req))

    def json(self):
        return self._payload


class FakeHTTPClient:
    """替代 httpx.AsyncClient：按 URL 返回预设行为，并记录每次请求。"""

    calls = []
    routes = {}     # url -> {"status": 200, "payload": {...}, "timeout": False}

    def __init__(self, *a, **k):
        self.is_closed = False

    async def post(self, url, json=None, timeout=None, headers=None):
        type(self).calls.append({"url": url, "json": json, "timeout": timeout,
                                 "headers": dict(headers or {})})
        beh = type(self).routes.get(url) or {}
        if beh.get("timeout"):
            raise asyncio.TimeoutError()
        return FakeResponse(beh.get("payload"), beh.get("status", 200))

    async def aclose(self):
        self.is_closed = True


class FakeCompletions:
    calls = []
    text = "模型链搜到的内容（mock）"
    fail = False

    async def create(self, **kw):
        type(self).calls.append(kw)
        if type(self).fail:
            raise RuntimeError("model down")
        msg = SimpleNamespace(content=type(self).text)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=msg)],
            usage=SimpleNamespace(prompt_tokens=11, completion_tokens=22, total_tokens=33))


class FakeOpenAI:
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

EXA_OK = {"results": [
    {"title": "Exa 标题A", "url": "https://exa.test/1", "text": "E" * 450,
     "publishedDate": "2026-10-18T00:00:00.000Z", "author": "某作者"},
    {"title": "Exa 标题B", "url": "https://exa.test/2", "text": "短内容"},
]}
PAR_OK = {"results": [
    {"url": "https://par.test/1", "title": "Parallel 标题A",
     "publish_date": "2026-10-17", "excerpts": ["第一段摘要", "第二段摘要"]},
]}
TAV_OK = {"answer": "Tavily 摘要内容",
          "results": [{"title": "Tavily 标题", "url": "https://tav.test/1", "content": "内容"}]}


def _settings(chain=None, tavily="", exa="", parallel="", provider_mode="",
              model="m-search", base_url="https://search.test/v1", model_chain=None):
    sec = {
        "enabled": True, "provider": "", "model": model,
        "base_url": base_url, "timeout": 5,
        "chain": model_chain if model_chain is not None else [{"provider": "p1", "model": "m-main"}],
    }
    if chain is not None:
        sec["search_chain"] = chain
    if provider_mode:
        sec["provider_mode"] = provider_mode
    if tavily:
        sec["tavily_api_key"] = tavily
    if exa:
        sec["exa_api_key"] = exa
    if parallel:
        sec["parallel_api_key"] = parallel
    return {
        "providers": [{
            "id": "p1", "name": "主服务商", "enabled": True,
            "base_url": "https://main.test/v1", "api_key": "sk-main",
            "models": [{"id": "m-main"}],
        }],
        "active_provider": "p1", "active_model": "m-main",
        "search": sec,
    }


def _reset(new_settings):
    global SETTINGS, STORE
    SETTINGS.clear()
    SETTINGS.update(new_settings)
    STORE = FakeStore()
    W._cache.clear()
    W._search_disk = {}
    W._search_disk_loaded = False
    W._probe_loaded = True
    W._probe_cache = {}
    W._CLIENT = None
    W._CLIENT_LOOP_KEY = 0
    W._active_group = ""
    FakeHTTPClient.calls = []
    FakeHTTPClient.routes = {}
    FakeCompletions.calls = []
    FakeCompletions.text = "模型链搜到的内容（mock）"
    FakeCompletions.fail = False
    CAP.msgs = []


def _fail_routes():
    FakeHTTPClient.routes = {
        W.EXA_URL: {"status": 200, "payload": {"results": []}},
        W.PARALLEL_URL: {"status": 200, "payload": {"results": []}},
        W.TAVILY_URL: {"status": 200, "payload": {"results": []}},
    }


def _run(coro):
    return asyncio.run(coro)


def main():
    global SETTINGS, STORE
    tmp = tempfile.mkdtemp(prefix="wxb-chain-")
    old_root = os.environ.get("WXBOT_DATA_ROOT")
    os.environ["WXBOT_DATA_ROOT"] = str(Path(tmp) / "data")

    old_raw = W._ai_settings_raw
    old_store = W._with_store
    old_search_client = W._search_client
    old_limit = W.search_daily_limit
    old_client = W.httpx.AsyncClient
    old_level = W.log.level

    W._ai_settings_raw = lambda: SETTINGS
    W._with_store = lambda fn, default=None: fn(STORE)
    W.search_daily_limit = lambda: LIMIT[0]
    W.httpx.AsyncClient = FakeHTTPClient
    W._search_client = lambda base_url, api_key, timeout: FakeOpenAI()
    W.log.addHandler(CAP)
    W.log.setLevel(logging.INFO)

    try:
        # ============ 1. 链解析 ============
        print("\n1) _search_settings：search_chain 解析 + 老配置合成")
        _reset(_settings())
        st = W._search_settings()
        ok([x["type"] for x in st["search_chain"]] == ["model"],
           "没有链 + native -> [model]")
        _reset(_settings(provider_mode="tavily", tavily=("tvly-" + "abc" + "1" * 5)))
        st = W._search_settings()
        ok([x["type"] for x in st["search_chain"]] == ["tavily", "model"],
           "老配置 provider_mode=tavily -> [tavily, model]（Tavily 优先、模型链兜底）")
        ok(st["keys"] == {"tavily": ("tvly-" + "abc" + "1" * 5), "exa": "", "parallel": ""},
           "keys 里带三家 Key")
        _reset(_settings(chain=[{"type": "exa"}, {"type": "parallel"},
                                {"type": "model"}],
                         exa="e" * 36, parallel="p" * 40))
        st = W._search_settings()
        ok([x["type"] for x in st["search_chain"]] == ["exa", "parallel", "model"],
           "显式链按顺序原样解析")
        ok(st["keys"]["exa"] == "e" * 36 and st["keys"]["parallel"] == "p" * 40,
           "exa/parallel Key 读出来了")
        _reset(_settings(chain=[{"type": "exa"}, {"type": "BING"},
                                {"type": "exa"}, "model", {"type": "tavily"}]))
        st = W._search_settings()
        ok([x["type"] for x in st["search_chain"]] == ["exa", "model", "tavily"],
           "未知 type 丢弃 / 重复去重 / 字符串项也认")
        _reset(_settings(chain=[{"type": t} for t in
                                ("tavily", "exa", "parallel", "model", "exa")]))
        st = W._search_settings()
        ok(len(st["search_chain"]) == 4, "最多 4 项")

        # ============ 2. tavily 失败 -> exa 成功 ============
        print("\n2) 链顺序：tavily 429 -> exa 成功")
        _reset(_settings(chain=[{"type": "tavily"}, {"type": "exa"}, {"type": "model"}],
                         tavily=("tvly-" + "abc" + "1" * 5), exa="00000000-0000-4000-8000-000000000001"))
        FakeHTTPClient.routes = {
            W.TAVILY_URL: {"status": 429, "payload": {}},
            W.EXA_URL: {"status": 200, "payload": EXA_OK},
        }
        out = _run(W.web_search("KPL 冠军"))
        ok(out.get("ok") is True, "ok=True（换到 Exa 成功）")
        ok("Exa 标题A" in (out.get("text") or ""), "text 来自 Exa")
        ok(out["data"].get("provider") == "exa", "data.provider=exa")
        urls = [c["url"] for c in FakeHTTPClient.calls]
        ok(urls == [W.TAVILY_URL, W.EXA_URL], "按链顺序先 Tavily 再 Exa（模型链没被调用）")
        ok(len(FakeCompletions.calls) == 0, "模型链一次都没调用")
        ok(any("🌐 搜索链第 1/3 家 Tavily → 失败" in m and "429" in m for m in CAP.msgs),
           "Tavily 失败日志带 429")
        ok(any("🌐 搜索链第 2/3 家 Exa → ok" in m for m in CAP.msgs),
           "Exa 成功日志：🌐 搜索链第 2/3 家 Exa → ok")

        # ============ 3. exa 失败 -> parallel 成功 ============
        print("\n3) 链顺序：exa 超时 -> parallel 成功")
        _reset(_settings(chain=[{"type": "exa"}, {"type": "parallel"}, {"type": "model"}],
                         exa="00000000-0000-4000-8000-000000000001",
                         parallel=("test-" + "x" * 35)))
        FakeHTTPClient.routes = {
            W.EXA_URL: {"timeout": True},
            W.PARALLEL_URL: {"status": 200, "payload": PAR_OK},
        }
        out = _run(W.web_search("今天北京天气"))
        ok(out.get("ok") is True and out["data"].get("provider") == "parallel",
           "Exa 超时 -> Parallel 成功")
        ok("Parallel 标题A" in (out.get("text") or ""), "text 来自 Parallel")
        ok(any("🌐 搜索链第 1/3 家 Exa → 失败" in m and "timeout" in m for m in CAP.msgs),
           "Exa 超时日志带 timeout")
        ok(not any("模型链" in m and "→ ok" in m for m in CAP.msgs), "模型链没被用到")

        # ============ 4. 全链失败 ============
        print("\n4) 全链失败 -> SEARCH_FAIL（不编）")
        _reset(_settings(chain=[{"type": "tavily"}, {"type": "exa"},
                                {"type": "parallel"}, {"type": "model"}],
                         tavily=("tvly-" + "abc" + "1" * 5),
                         exa="00000000-0000-4000-8000-000000000001",
                         parallel=("test-" + "x" * 35)))
        FakeHTTPClient.routes = {
            W.TAVILY_URL: {"status": 500, "payload": {}},
            W.EXA_URL: {"status": 429, "payload": {}},
            W.PARALLEL_URL: {"status": 503, "payload": {}},
        }
        FakeCompletions.fail = True
        out = _run(W.web_search("全挂查询"))
        ok(out.get("ok") is False and out.get("text") == W.SEARCH_FAIL,
           "ok=False 且 text=SEARCH_FAIL（查不到，别编）")
        ok(len(FakeHTTPClient.calls) == 3 and len(FakeCompletions.calls) == 1,
           "三家外部 + 模型链各试了一次")
        ok(sum(1 for m in CAP.msgs if "→ 失败" in m) == 4,
           "四家每家一行失败日志（便于排查）")
        ok(STORE.kv.get(W._day_key()) == "1", "整条链只算一次日限")

        # ============ 5. 空结果 / 没配 Key ============
        print("\n5) 空结果换下一家；没配 Key 的那家跳过（不发请求）")
        _reset(_settings(chain=[{"type": "exa"}, {"type": "parallel"}, {"type": "model"}],
                         exa="00000000-0000-4000-8000-000000000001",
                         parallel=("test-" + "x" * 35)))
        FakeHTTPClient.routes = {
            W.EXA_URL: {"status": 200, "payload": {"results": []}},
            W.PARALLEL_URL: {"status": 200, "payload": PAR_OK},
        }
        out = _run(W.web_search("空结果查询"))
        ok(out.get("ok") is True and out["data"].get("provider") == "parallel",
           "Exa 空结果 -> Parallel 成功")
        ok(any("空结果" in m for m in CAP.msgs), "空结果也打失败日志并换家")
        # parallel 没配 Key（上面的 settings 只有 exa）—— 这条其实有 Key；下面专门验跳过
        _reset(_settings(chain=[{"type": "exa"}, {"type": "model"}], tavily=("tvly-" + "abc" + "1" * 5)))
        FakeHTTPClient.routes = {}
        out = _run(W.web_search("没配 key 的查询"))
        ok(out.get("ok") is True and "模型链搜到的内容" in (out.get("text") or ""),
           "Exa 没配 Key -> 直接跳到模型链")
        ok(FakeHTTPClient.calls == [], "没配 Key 的那家一次请求都不发")
        ok(any("未配置 Key，跳过" in m for m in CAP.msgs), "日志说明「未配置 Key，跳过」")

        # ============ 6. 格式化 ============
        print("\n6) 各后端格式化：Exa / Parallel / 空结果")
        text, payload = W._format_exa(EXA_OK, "q")
        ok("1. Exa 标题A" in text and "URL：https://exa.test/1" in text,
           "Exa：标题 / URL")
        ok("日期：2026-10-18T00:00:00.000Z" in text, "Exa：publishedDate -> 日期行")
        ok(("摘要：" + "E" * 400) in text and ("E" * 401) not in text,
           "Exa：text 每条截断 400")
        ok(payload["count"] == 2 and payload["provider"] == "exa"
           and payload["results"][0]["published"] == "2026-10-18T00:00:00.000Z"
           and payload["results"][0]["author"] == "某作者",
           "Exa：结构化 data 带 published / author")
        ok(W._format_exa({"results": []}, "q") is None, "Exa 空结果 -> None")
        text, payload = W._format_parallel(PAR_OK, "q")
        ok("1. Parallel 标题A" in text and "URL：https://par.test/1" in text,
           "Parallel：标题 / URL")
        ok("日期：2026-10-17" in text, "Parallel：publish_date -> 日期行")
        ok("摘要：第一段摘要" in text and "第二段摘要" in text,
           "Parallel：多条 excerpts 拼成一段")
        ok(payload["count"] == 1 and payload["results"][0]["published"] == "2026-10-17",
           "Parallel：结构化 data 带 published")
        ok(W._format_parallel({"results": [{"excerpts": []}]}, "q") is None,
           "Parallel 空条目 -> None")
        ok(W._format_parallel({"results": []}, "q") is None, "Parallel 空结果 -> None")

        # ============ 7. 请求契约 ============
        print("\n7) 请求契约：Exa / Parallel 的 URL / header / body")
        _reset(_settings(chain=[{"type": "exa"}, {"type": "parallel"}],
                         exa="00000000-0000-4000-8000-000000000001",
                         parallel=("test-" + "x" * 35)))
        FakeHTTPClient.routes = {W.EXA_URL: {"status": 429, "payload": {}},
                                 W.PARALLEL_URL: {"status": 200, "payload": PAR_OK}}
        _run(W.web_search("契约查询"))
        by_url = {c["url"]: c for c in FakeHTTPClient.calls}
        exa = by_url[W.EXA_URL]
        ok(exa["headers"].get("x-api-key") == "00000000-0000-4000-8000-000000000001",
           "Exa：header x-api-key")
        ok(exa["json"].get("query") == "契约查询"
           and exa["json"].get("numResults") == 5
           and exa["json"].get("contents") == {"text": {"maxCharacters": 400}},
           "Exa：body query / numResults=5 / contents.text.maxCharacters=400")
        ok(exa["timeout"] == W.EXA_TIMEOUT == 20.0, "Exa：超时 20 秒")
        par = by_url[W.PARALLEL_URL]
        ok(par["headers"].get("x-api-key") == ("test-" + "x" * 35),
           "Parallel：header x-api-key")
        ok(par["json"].get("search_queries") == ["契约查询"]
           and par["json"].get("objective") == "契约查询",
           "Parallel：body search_queries / objective")
        ok("max_results" not in par["json"] and "numResults" not in par["json"],
           "Parallel：不带 max_results（实测会 422）")
        ok(par["timeout"] == W.PARALLEL_TIMEOUT == 30.0, "Parallel：超时 30 秒")

        # ============ 8. 模型链项 ============
        print("\n8) type=model：走原模型链逻辑（可作为兜底）")
        _reset(_settings(chain=[{"type": "exa"}, {"type": "model"}],
                         exa="00000000-0000-4000-8000-000000000001"))
        FakeHTTPClient.routes = {W.EXA_URL: {"status": 500, "payload": {}}}
        out = _run(W.web_search("模型兜底"))
        ok(out.get("ok") is True and "模型链搜到的内容" in (out.get("text") or ""),
           "Exa 失败 -> 模型链项成功")
        ok(out["data"].get("model") == "m-main", "data 里带模型链实际用的 model")
        ok(len(FakeCompletions.calls) == 1, "模型链调用 1 次")
        ok(any("🌐 搜索链第 2/2 家 模型链 → ok" in m for m in CAP.msgs),
           "模型链项也有「搜索链第 N 家」日志")
        ok(len(STORE.usage) == 1, "模型链那次调用照常记账")

        # ============ 9. 缓存 / 日限共用 ============
        print("\n9) 缓存与日限整条链共用")
        _reset(_settings(chain=[{"type": "tavily"}, {"type": "exa"}],
                         tavily=("tvly-" + "abc" + "1" * 5),
                         exa="00000000-0000-4000-8000-000000000001"))
        FakeHTTPClient.routes = {W.TAVILY_URL: {"status": 200, "payload": TAV_OK}}
        first = _run(W.web_search("缓存链查询"))
        ok(first.get("ok") is True and len(FakeHTTPClient.calls) == 1, "第一次只打 Tavily 就成功")
        ok(STORE.kv.get(W._day_key()) == "1", "一次搜索 = 一次日限（链里只成功一家）")
        W._cache.clear()          # 只留落盘缓存
        FakeHTTPClient.calls = []
        FakeHTTPClient.routes = {W.TAVILY_URL: {"status": 500, "payload": {}}}
        second = _run(W.web_search("缓存链查询"))
        ok(second.get("ok") is True and second.get("text") == first.get("text"),
           "缓存键不变：换链配置后仍命中同一条缓存")
        ok(FakeHTTPClient.calls == [], "缓存命中不再发请求")
        ok(STORE.kv.get(W._day_key()) == "1", "缓存命中不占日限")

        # ============ 10. 老配置兼容（端到端兜底） ============
        print("\n10) 老配置 provider_mode=tavily：Tavily 失败后模型链兜底")
        _reset(_settings(provider_mode="tavily", tavily=("tvly-" + "abc" + "1" * 5)))
        FakeHTTPClient.routes = {W.TAVILY_URL: {"status": 500, "payload": {}}}
        out = _run(W.web_search("老配置兜底"))
        ok(out.get("ok") is True and "模型链搜到的内容" in (out.get("text") or ""),
           "合成链 [tavily, model] 真的会兜底（老配置行为可预期）")
        ok([c["url"] for c in FakeHTTPClient.calls] == [W.TAVILY_URL],
           "Tavily 打了 1 次（失败）")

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
