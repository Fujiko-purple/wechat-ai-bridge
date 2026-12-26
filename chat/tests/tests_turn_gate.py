# -*- coding: utf-8 -*-
"""chat/turn_gate.py 的准入闸门测试（全注入，不碰 bot 全局）。"""
import asyncio
import logging
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from chat.turn_gate import TurnGateDeps, should_skip_turn

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


class Logger:
    def __init__(self):
        self.infos = []

    def info(self, msg, *args):
        self.infos.append((msg, args))


def make_deps(**over):
    calls = {"stash": [], "account": 0, "rate": 0, "cool": 0, "quiet": 0}

    def quiet():
        calls["quiet"] += 1
        return over.get("quiet", False)

    def cooling(sp):
        calls["cool"] += 1
        return over.get("cooling", False)

    def rate():
        calls["rate"] += 1
        return over.get("rate", True)

    async def account():
        calls["account"] += 1
        return over.get("account", True)

    def stash(sp, msg, raw, q):
        calls["stash"].append((sp, msg, raw, q))

    logger = Logger()
    deps = TurnGateDeps(
        quiet_hours=quiet,
        user_cooling=cooling,
        rate_ok=rate,
        account_ok=account,
        skip_probability=over.get("skip_probability", 0.0),
        rng=lambda: over.get("random", 0.99),
        pending_after_cooldown=over.get("pending", True),
        stash_pending=stash,
        logger=logger,
    )
    return deps, calls, logger


def main():
    async def cases():
        deps, calls, logger = make_deps(quiet=True)
        got = await should_skip_turn(speaker="A", msg={}, raw_msg={},
                                    question="q", deps=deps)
        check(got is True, "夜间静默 -> 跳过")
        check(not calls["stash"], "夜间静默不排队")
        check(bool(logger.infos), "夜间静默写 info")

        deps, calls, _ = make_deps(cooling=True)
        got = await should_skip_turn(speaker="A", msg={"m": 1}, raw_msg={"r": 1},
                                    question="q", deps=deps)
        check(got is True, "冷却中 -> 跳过")
        check(calls["stash"] == [("A", {"m": 1}, {"r": 1}, "q")], "冷却中存 pending")

        # 🔴 2026-11-25（用户定）：@/引用 严格按群里到达顺序回 -> 触发消息不受冷却影响
        deps, calls, _ = make_deps(cooling=True)
        got = await should_skip_turn(speaker="A", msg={}, raw_msg={},
                                    question="q", trigger="@", deps=deps)
        check(got is False, "触发消息(@)冷却中也放行 -> 进串行队列按顺序回")
        check(not calls["stash"], "触发消息不进 pending（不会被排到队尾/被覆盖）")

        deps, calls, _ = make_deps(cooling=True)
        got = await should_skip_turn(speaker="A", msg={}, raw_msg={},
                                    question="q", trigger="引用", deps=deps)
        check(got is False and not calls["stash"], "引用消息同样放行、不排队")

        deps, calls, _ = make_deps(cooling=False)
        got = await should_skip_turn(speaker="A", msg={}, raw_msg={},
                                    question="q", trigger="@", deps=deps)
        check(got is False and calls["cool"] == 0, "没冷却时触发消息不查冷却（零多余调用）")

        deps, calls, _ = make_deps(cooling=True, pending=False)
        got = await should_skip_turn(speaker="A", msg={}, raw_msg={},
                                    question="q", deps=deps)
        check(got is True and not calls["stash"], "pending 开关关 -> 不排队")

        deps, calls, _ = make_deps(rate=False)
        got = await should_skip_turn(speaker="A", msg={}, raw_msg={},
                                    question="q", deps=deps)
        check(got is True, "限频 -> 跳过")
        check(calls["account"] == 0, "限频后不再查账号")

        deps, calls, _ = make_deps(account=False)
        got = await should_skip_turn(speaker="A", msg={}, raw_msg={},
                                    question="q", deps=deps)
        check(got is True, "账号失效 -> 跳过")

        deps, calls, logger = make_deps(skip_probability=1.0, random=0.0)
        got = await should_skip_turn(speaker="A", msg={}, raw_msg={},
                                    question="q", deps=deps)
        check(got is True, "随机装死 -> 跳过")
        check(any("随机装死" in str(r[0]) for r in logger.infos), "随机装死写 info")

        deps, calls, _ = make_deps(skip_probability=0.1, random=0.5)
        got = await should_skip_turn(speaker="A", msg={}, raw_msg={},
                                    question="q", deps=deps)
        check(got is False, "全部放行 -> 继续")

    asyncio.run(cases())
    if BAD:
        print("[FAIL] %d/%d 项失败" % (len(BAD), len(OK) + len(BAD)))
        for n in BAD:
            print("  -", n)
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
