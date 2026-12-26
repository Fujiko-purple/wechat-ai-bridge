# -*- coding: utf-8 -*-
"""llm/provider_loop.py 的最小成功路径测试（全 fake runtime/client）。"""
import asyncio
import logging
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("WXBOT_TEST", "1")

from llm.provider_loop import run_chat, _only_label

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


class _Msg:
    content = "ok"
    tool_calls = None


class _Client:
    class chat:
        class completions:
            @staticmethod
            async def create(**kwargs):
                return SimpleNamespace(choices=[SimpleNamespace(message=_Msg())])


class _RT:
    time = time
    asyncio = asyncio
    log = logging.getLogger("test")
    stream_reply = False
    max_retries = 0
    retry_timeout_same = False
    _last_provider = None
    _RETRY_BACKOFF = 0

    def _ensure_tools_watchdog(self):
        pass

    def _settings_tool_sig(self):
        return None, None

    def _provider_chain(self):
        return [{"name": "P", "base_url": "http://p", "api_key": "k", "model": "m"},
                {"name": "wb2api", "base_url": "http://127.0.0.1:7863/v1", "api_key": "k", "model": "cn:deepseek-v4.1-flash"}]

    def _client_for(self, base, key, retries=0):
        return _Client()

    def _read_active_caps(self, base, model):
        return {"vision": True}

    def _attach_images(self, messages, pics, note):
        return messages

    def _prompt_log_record(self, *a, **k):
        pass

    def _breaker_ok(self, p):
        pass

    def _record_switch(self, a, b, why):
        pass

    def _record_usage(self, *a, **k):
        pass

    def _brief_error(self, e):
        return str(e)

    def _prov_name(self, p):
        return p.get("name", "")

    def _aux_label(self):
        return ""

    def _read_ai_settings(self):
        raise AttributeError("_read_ai_settings")


class _RegionErr(Exception):
    """模拟服务端 403 + 原文（openai SDK 的 APIStatusError 形状）。"""
    status_code = 403

    def __init__(self):
        super().__init__("Error code: 403 - {'error': {'message': 'Region not supported.'}}")


class _FailClient:
    class chat:
        class completions:
            @staticmethod
            async def create(**kwargs):
                raise _RegionErr()


class _FailRT(_RT):
    """失败路径用的最小运行时：单家、不可重试、把记录抓下来。"""

    def __init__(self):
        self.rec = {}
        self.usages = []

    def _provider_chain(self):
        return [{"name": "P", "base_url": "http://p", "api_key": "k", "model": "m"}]

    def _client_for(self, base, key, retries=0):
        return _FailClient()

    def _is_timeout(self, e):
        return False

    def _retryable(self, e):
        return False

    def _breaker_fail(self, p, e):
        pass

    def _record_usage(self, *a, **k):
        self.usages.append(k)

    def _prompt_log_record(self, messages, kw, **kwargs):
        self.rec = kwargs

    def __getattr__(self, name):
        # 失败路径会摸到很多可选成员（_tools_reject_reason 等）；这里统一给个空实现，
        # 免得测试桩为了一个布尔判断膨胀。（只兜私有名，公开名缺失仍然报错）
        if name.startswith("_"):
            return lambda *a, **k: None
        raise AttributeError(name)


def main():
    async def cases():
        rt = _RT()
        resp, prov = await run_chat(rt, [{"role": "user", "content": "hi"}],
                                    kind="", group_id="g", speaker="s")
        check(resp.choices[0].message.content == "ok", "成功返回响应")
        check(prov["model"] == "m", "返回实际服务商")
        check(rt._last_provider is prov, "记录 last_provider")
        check(rt._last_provider is not None, "last_provider 非空")
        # 🔴 2026-11-30：成功响应要把耗时挂上（调用方记 usage 时自动带上，网页才有时用列）
        check(isinstance(getattr(resp, "_bot_elapsed_ms", None), int),
              "成功响应自带 _bot_elapsed_ms（给用量记账用）")

    asyncio.run(cases())

    # 🔴 2026-11-25：失败的**服务端原文**必须落进 records（attempts/usage），
    #    不能只剩一个「密钥无效」——那天就是因为只存了分类，才查不到 Region not supported。
    async def fail_case():
        rt2 = _FailRT()
        try:
            await run_chat(rt2, [{"role": "user", "content": "hi"}], kind="reply", group_id="g", speaker="s")
        except Exception:
            pass
        att = (rt2.rec.get("attempts") or [{}])[0]
        check("Region not supported" in str(att.get("error") or ""),
              "attempts 里带服务端原文（不是只有「密钥无效」）")
        check("地区不支持" in str(att.get("error") or ""), "attempts 里仍带分类（给人看）")
        check("Region not supported" in str(rt2.rec.get("error") or ""),
              "prompt_log 顶层 error 也带原文")
        check(any("Region not supported" in str(u.get("error") or "") for u in rt2.usages),
              "用量记账的 error 也带原文")
        check(any(u.get("elapsed_ms") is not None for u in rt2.usages),
              "失败记账也带 elapsed_ms（卡了多久要看得见）")

    asyncio.run(fail_case())

    # 🔴 2026-11-30（用户定，B 方案）：厂商声明的输出上限比自己给的大 -> 用厂商的（只升不降）
    class _CaptureClient:
        last = {}

        class chat:
            class completions:
                @staticmethod
                async def create(**kwargs):
                    _CaptureClient.last = dict(kwargs)
                    return SimpleNamespace(choices=[SimpleNamespace(message=_Msg())])

    class _VendorRT(_RT):
        def __init__(self, limit):
            self._limit = limit

        def _client_for(self, base, key, retries=0):
            return _CaptureClient()

        async def _vendor_output_limit(self, p):
            return self._limit

    async def vendor_case():
        _CaptureClient.last = {}
        await run_chat(_VendorRT(65536), [{"role": "user", "content": "hi"}], max_tokens=32000)
        check(_CaptureClient.last.get("max_tokens") == 65536,
              "厂商上限 65536 > 本地 32000 -> 用厂商的")

        _CaptureClient.last = {}
        await run_chat(_VendorRT(None), [{"role": "user", "content": "hi"}], max_tokens=32000)
        check(_CaptureClient.last.get("max_tokens") == 32000,
              "读不到厂商上限 -> 保持本地 32000")

        _CaptureClient.last = {}
        await run_chat(_VendorRT(4000), [{"role": "user", "content": "hi"}], max_tokens=32000)
        check(_CaptureClient.last.get("max_tokens") == 32000,
              "厂商上限更小 -> 不降（不然会被 400）")

    asyncio.run(vendor_case())

    # 🔴 2026-12-06（用户贴面板日志「达到输出上限」）：ProviderLoopRuntime 只转发**白名单**
    #    (PROVIDER_LOOP_FIELDS) 里的名字 —— 名字漏写，getattr(rt, 名字, None) 直接是 None，
    #    调用点**静默跳过**，一个字都不报。「厂商输出上限」就是这么死的：方法早在 Brain 上，
    #    白名单没写 -> 永远发本地 32000；ais 声明 gemini-4-hydrogen=65536，思考档位 max 把
    #    32000 吃满（reasoning=32000 / reply=0）-> 上游 finish=MAX_TOKENS。
    #    这条用例同时锁「能拿到」和「真被用上」，只测 callable 还会漏掉行为。
    from llm.provider_loop import ProviderLoopRuntime

    class _FieldBrain(_RT):
        def __init__(self, limit=None):
            self._limit = limit

        async def _vendor_output_limit(self, provider):
            return self._limit

        def _client_for(self, base, key, retries=0):
            return _CaptureClient()

        def _read_ai_settings(self):
            return {"providers": []}

    _prt = ProviderLoopRuntime(_FieldBrain(), globals())
    check(callable(getattr(_prt, "_vendor_output_limit", None)),
          "ProviderLoopRuntime 转发 _vendor_output_limit（漏了 = 厂商上限永不生效）")
    check(getattr(_prt, "_read_ai_settings", None) is not None,
          "ProviderLoopRuntime 转发 _read_ai_settings（用量「厂家」回落要靠它）")

    async def proxied_case():
        _CaptureClient.last = {}
        await run_chat(ProviderLoopRuntime(_FieldBrain(65536), globals()),
                       [{"role": "user", "content": "hi"}], max_tokens=32000)
        check(_CaptureClient.last.get("max_tokens") == 65536,
              "经运行时代理调用，厂商上限照样顶上去（不是只在裸 runtime 上生效）")

    asyncio.run(proxied_case())

    # 🔴 2026-12-06（用户）：**本地不写死输出上限** —— 没填预算时，
    #    厂商声明了就用厂商的；厂商也没声明就**根本不发这个参数**（交给上游默认），
    #    绝不再兜一个 32000 上去（那个数会把正文掐成 0 字）。
    async def auto_case():
        _CaptureClient.last = {}
        await run_chat(_VendorRT(None), [{"role": "user", "content": "hi"}])
        check("max_tokens" not in _CaptureClient.last,
              "没填预算 + 厂商没声明 -> 请求里没有 max_tokens（不是 32000）")

        _CaptureClient.last = {}
        await run_chat(_VendorRT(65536), [{"role": "user", "content": "hi"}])
        check(_CaptureClient.last.get("max_tokens") == 65536,
              "没填预算 + 厂商 65536 -> 用厂商的")

    asyncio.run(auto_case())

    # 2026-11-11：辅助任务锁单家时，厂家要显示用户配的名字，不是 host
    rt = _RT()
    check(_only_label(rt, "http://127.0.0.1:7863/v1", "cn:deepseek-v4.1-flash")
          == "wb2api｜cn:deepseek-v4.1-flash", "单家调用用服务商名当厂家（走主链）")
    check(_only_label(rt, "http://10.9.9.9:1/v1", "m") == "10.9.9.9:1｜m",
          "设置里没有这家 -> 回落 host")
    if BAD:
        print("[FAIL] %d/%d" % (len(BAD), len(OK) + len(BAD)))
        for n in BAD:
            print("  -", n)
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
