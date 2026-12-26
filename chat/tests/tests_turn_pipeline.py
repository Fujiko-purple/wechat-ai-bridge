# -*- coding: utf-8 -*-
"""chat/turn_pipeline.py 的入口 smoke（不启动 bot/不发消息）。"""
import asyncio
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from chat.turn_pipeline import handle_turn

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


class QF:
    async def filled(self, raw, wf):
        return raw


class RT:
    quote_fill = QF()
    wf = object()

    @staticmethod
    def normalize(msg):
        return msg

    @staticmethod
    def get_states():
        return {}


def main():
    async def cases():
        out = await handle_turn(RT(), {"sessionId": "unknown"}, force=False)
        check(out is None, "未配置群返回 None")

    asyncio.run(cases())
    if BAD:
        print("[FAIL] %d/%d" % (len(BAD), len(OK) + len(BAD)))
        for n in BAD:
            print("  -", n)
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
