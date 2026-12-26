# -*- coding: utf-8 -*-
"""llm/tool_loop.py 的工具结果写回 smoke（全 fake registry/chat）。"""
import asyncio
import os
import sys
from types import SimpleNamespace

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from llm.tool_loop import run_memory_tools

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


class _RT:
    learn_max_calls = 4
    store = object()
    model = "m"
    account_id = "a"

    def _memory_target(self, gid):
        return ""

    async def _chat(self, msgs, **kw):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="最终回复"))]), {"model": "m"}

    def _record_usage(self, *a, **k):
        pass

    def _request_extra(self):
        return {}


def tc(name, args):
    return SimpleNamespace(id="t1", function=SimpleNamespace(name=name, arguments=args))


def main():
    async def cases():
        from app import tool_registry as tr
        old = tr.DEFAULT_REGISTRY.call_tool

        async def fake_call(name, args=None, account_id=None, **kwargs):
            return {"ok": True, "count": 1, "items": [{"text": "命中"}]}

        tr.DEFAULT_REGISTRY.call_tool = fake_call
        try:
            msgs = []
            out = await run_memory_tools(_RT(), msgs, SimpleNamespace(content=""),
                                         [tc("search", '{"query":"x"}')],
                                         0.7, 128, group_id="g", speaker="s", extra={})
        finally:
            tr.DEFAULT_REGISTRY.call_tool = old
        check(out == "最终回复", "返回二跳最终回复")
        check(msgs[-1]["role"] == "tool", "写回 role=tool")
        check(msgs[-1]["tool_call_id"] == "t1", "tool_call_id 对应")
        check("命中" in msgs[-1]["content"], "结果写回")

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
