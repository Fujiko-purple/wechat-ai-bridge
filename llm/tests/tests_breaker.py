# -*- coding: utf-8 -*-
"""llm/breaker.py 回归（2026-10-25 从 Brain 下沉后的状态机单测）。"""
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from llm.breaker import Breaker

RESULTS = {"pass": 0, "fail": 0}


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


class Log:
    def __init__(self):
        self.items = []
    def info(self, *a, **k):
        self.items.append(("info", a[0] if a else ""))
    def warning(self, *a, **k):
        self.items.append(("warn", a[0] if a else ""))


def case_breaker():
    p = {"name": "prov", "base_url": "http://x", "model": "m1"}
    now = [1000.0]
    log = Log()
    b = Breaker({"breaker_fails": 2, "breaker_cooldown": 60, "breaker_cooldown_max": 300},
                log=log, clock=lambda: now[0])
    check(b.open(p) is False, "初始未熔断")
    b.fail(p, RuntimeError("boom"))
    check(b.open(p) is False, "失败 1 次不熔断")
    b.fail(p, RuntimeError("boom"))
    check(b.open(p) is True, "连续 2 次 -> 熔断")
    st = b.state()[0]
    check(st["open_for"] == 60.0 and st["cooldown"] == 120.0, "冷却 60s / 下次 120s")
    now[0] += 61
    check(b.open(p) is False, "冷却结束 -> 半开放行")
    b.fail(p, RuntimeError("half-open"))
    check(b.open(p) is True, "半开再失败 -> 立即重新熔断")
    check(b.state()[0]["cooldown"] == 240.0, "冷却翻倍到 240s")
    now[0] += 241
    b.open(p)
    b.fail(p, RuntimeError("x"))
    check(b.state()[0]["cooldown"] == 300.0, "冷却封顶 300s")
    b.ok(p)
    check(b.state() == [], "成功 -> 清零")


def case_disabled():
    log = Log()
    b = Breaker({"use_breaker": False}, log=log, clock=lambda: 0)
    p = {"name": "prov", "base_url": "http://x", "model": "m1"}
    b.fail(p, RuntimeError("x"))
    check(b.open(p) is False and b.state() == [], "关闭时完全不动状态")


def main():
    case_breaker()
    case_disabled()
    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
