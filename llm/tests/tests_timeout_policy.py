# -*- coding: utf-8 -*-

import asyncio
import os
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import yaml                                                     # noqa: E402

import llm.brain as brain                                       # noqa: E402

RESULTS = {"pass": 0, "fail": 0}


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def case_resolve():
    rt, st = brain._resolve_timeouts({})
    check((rt, st) == (60.0, 60.0), "缺省 -> 整段 60s / 卡住判定 60s（老行为）")

    rt, st = brain._resolve_timeouts({"request_timeout": 0})
    check(rt == 0.0, "request_timeout=0 -> 整段不限（哨兵 0.0，不退回默认）")
    check(st == 120.0, "整段不限时 stall_timeout 缺省 120s")

    rt, st = brain._resolve_timeouts({"request_timeout": -5})
    check(rt == 0.0, "负数也当不限（不是退回默认值）")

    rt, st = brain._resolve_timeouts({"request_timeout": 0, "stall_timeout": 45})
    check((rt, st) == (0.0, 45.0), "整段不限 + 显式 stall_timeout=45")

    rt, st = brain._resolve_timeouts({"request_timeout": 33})
    check((rt, st) == (33.0, 33.0), "正整数 -> 老行为，stall 缺省跟它一样")

    rt, st = brain._resolve_timeouts({"request_timeout": 33, "stall_timeout": 0})
    check((rt, st) == (33.0, 33.0), "stall_timeout=0 无效 -> 回落到 request_timeout（httpx 不认 0）")

    rt, st = brain._resolve_timeouts({"request_timeout": "abc"})
    check((rt, st) == (60.0, 60.0), "脏值 -> 默认值，不抛异常")


def case_total_left():
    class _B:
        request_timeout = 0.0

    check(brain.Brain._total_left(_B(), 0.0) == 0.0,
          "整段不限 -> _total_left 返回 0（= _wait_or_timeout 一直等）")

    class _B2:
        request_timeout = 10.0

    left = brain.Brain._total_left(_B2(), time.perf_counter())
    check(9.0 < left <= 10.0, "有上限 -> 返回剩余预算（%.2fs）" % left)


def case_wait_unlimited():
    class _B:
        pass

    b = _B()
    b._wait_or_timeout = brain.Brain._wait_or_timeout.__get__(b, _B)

    async def slow():
        await asyncio.sleep(0.05)
        return "done"

    async def run():
        # timeout=0 -> 不设闸门，必须等到 coro 自己完成（而不是立刻超时）
        return await b._wait_or_timeout(slow(), 0, lambda: RuntimeError("不该超时"))

    out = asyncio.run(run())
    check(out == "done", "timeout=0 时 _wait_or_timeout 一直等（不超时）")


def case_make_client():
    c = brain._make_client("http://127.0.0.1:8788/v1", "k", max_retries=0, timeout=0)
    check(float(c.timeout.read) == 60.0, "timeout=0 传给 httpx 时换成默认值（不是 0，不抛异常）")
    c2 = brain._make_client("http://127.0.0.1:8788/v1", "k", max_retries=0, timeout=0.5)
    check(float(c2.timeout.read) == 0.5, "正常值原样透传")


def case_live_config():
    cfg = yaml.safe_load((BASE / "config.yaml").read_text(encoding="utf-8"))
    ai = (cfg or {}).get("ai") or {}
    check(ai.get("request_timeout") == 0,
          "线上 config.yaml ai.request_timeout == 0（整段不限；改回正整数 = 反悔）")
    check(float(ai.get("stall_timeout") or 0) > 0,
          "线上 config.yaml 配了 stall_timeout（卡住才换家）")
    check(bool(ai.get("stream_reply")), "流式开着（首字节保护靠它生效）")


def main():
    print("== _resolve_timeouts ==");      case_resolve()
    print("== _total_left ==");            case_total_left()
    print("== _wait_or_timeout(0) ==");    case_wait_unlimited()
    print("== _make_client ==");           case_make_client()
    print("== 线上口径 ==");               case_live_config()
    print("\n[%s] 共 %d 项检查通过，%d 项失败"
          % ("OK" if not RESULTS["fail"] else "FAIL",
             RESULTS["pass"], RESULTS["fail"]))
    return 1 if RESULTS["fail"] else 0


if __name__ == "__main__":
    sys.exit(main())
