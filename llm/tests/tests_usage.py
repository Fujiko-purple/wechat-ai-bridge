# -*- coding: utf-8 -*-
"""llm/usage.py 的 token 记账测试（全 fake store，不碰数据库）。"""
import logging
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from llm.usage import record_usage

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


class Store:
    def __init__(self, raise_it=False):
        self.calls = []
        self.raise_it = raise_it

    def usage_add(self, *args, **kwargs):
        if self.raise_it:
            raise RuntimeError("db boom")
        self.calls.append((args, kwargs))


class Usage:
    prompt_tokens = 10
    completion_tokens = 20
    total_tokens = 30


class Resp:
    usage = Usage()


class RespNoUsage:
    usage = None


class Logger:
    def __init__(self):
        self.warnings = []

    def warning(self, msg, *args):
        self.warnings.append((msg, args))


def main():
    store = Store()
    record_usage(store, model="m1", kind="reply", resp=Resp(),
                 group_id="g1", speaker="A", provider="p",
                 current_request_id=lambda: "req-auto")
    check(len(store.calls) == 1, "有 store -> 记一次")
    args, kw = store.calls[0]
    check(args == ("m1", "reply", 10, 20), "token 三元组")
    check(kw["total_tokens"] == 30, "total_tokens")
    check(kw["tokens_known"] is True, "有 usage -> 已知")
    check(kw["request_id"] == "req-auto", "request_id 现取")
    check(kw["group_id"] == "g1" and kw["speaker"] == "A", "群/说话人")

    store2 = Store()
    record_usage(store2, model="m1", kind="reply", resp=RespNoUsage(),
                 request_id="explicit", current_request_id=lambda: "auto")
    _, kw2 = store2.calls[0]
    check(kw2["tokens_known"] is False, "无 usage -> 未知（不记 0）")
    check(kw2["request_id"] == "explicit", "显式 request_id 优先")

    store3 = Store()
    record_usage(store3, model="m1", kind="reply", resp=None,
                 current_request_id=lambda: "auto")
    _, kw3 = store3.calls[0]
    check(kw3["tokens_known"] is False, "resp=None -> 未知")
    check(kw3["total_tokens"] is None, "无 total -> None")

    # 🔴 2026-11-30：耗时（这次调用用了多久）要跟 resp 一起过来
    class RespTimed(Resp):
        _bot_elapsed_ms = 1500

    store4 = Store()
    record_usage(store4, model="m1", kind="reply", resp=RespTimed())
    _, kw4 = store4.calls[0]
    check(kw4["elapsed_ms"] == 1500, "耗时跟着 resp 过来（_bot_elapsed_ms）")

    store5 = Store()
    record_usage(store5, model="m1", kind="reply", resp=RespTimed(), elapsed_ms=42)
    _, kw5 = store5.calls[0]
    check(kw5["elapsed_ms"] == 42, "显式 elapsed_ms 优先")

    store6 = Store()
    record_usage(store6, model="m1", kind="reply", resp=Resp())
    _, kw6 = store6.calls[0]
    check(kw6["elapsed_ms"] is None, "没有耗时 -> None（由 store 落成 0）")

    class OldStore:
        """老 store / 老测试桩：usage_add 没有 elapsed_ms 参数。"""
        def __init__(self):
            self.calls = []

        def usage_add(self, *args, **kwargs):
            if "elapsed_ms" in kwargs:
                raise TypeError("unexpected keyword argument 'elapsed_ms'")
            self.calls.append(kwargs)

    os_ = OldStore()
    record_usage(os_, model="m1", kind="reply", resp=RespTimed())
    check(len(os_.calls) == 1, "老 store 没有 elapsed_ms 参数 -> 去掉它再记（绝不丢账）")

    check(Store().calls == [], "无调用时干净")
    logger = Logger()
    record_usage(Store(raise_it=True), model="m1", kind="reply", resp=Resp(),
                 logger=logger)
    check(bool(logger.warnings), "记账异常只 warning")

    empty_logger = Logger()
    record_usage(None, model="m1", kind="reply", resp=Resp(), logger=empty_logger)
    check(not empty_logger.warnings, "store=None 静默返回")

    if BAD:
        print("[FAIL] %d/%d 项失败" % (len(BAD), len(OK) + len(BAD)))
        for n in BAD:
            print("  -", n)
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
