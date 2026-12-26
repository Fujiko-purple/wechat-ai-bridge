# -*- coding: utf-8 -*-
"""llm/tool_runtime.py 的文本工具执行测试（全 fake 后端）。"""
import asyncio
import logging
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from llm.tool_runtime import TextToolDeps, apply_text_memory, run_text_tools

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


class Registry:
    def __init__(self):
        self.calls = []

    async def call_tool(self, name, args, account, group_id=""):
        self.calls.append((name, args, account, group_id))
        return {"ok": True, "text": "结果"}


class Web:
    def __init__(self):
        self.ctx = None
        self.calls = []

    def set_context(self, group_id):
        self.ctx = group_id

    async def execute(self, name, args):
        self.calls.append((name, args, self.ctx))
        return {"ok": True, "text": "网页"}


class Learn:
    def __init__(self, raise_it=False):
        self.calls = []
        self.raise_it = raise_it

    async def execute(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.raise_it:
            raise RuntimeError("learn boom")
        return {"action": "add", "title": "t", "message": "ok"}


def make_deps(*, learn=None, registry=None):
    return TextToolDeps(
        registry=registry or Registry(), account_id="acct", web_tools=Web(),
        learn=learn or Learn(), store=object(), memory_target=lambda gid: "",
        request_id=lambda: "rid", model="m", logger=logging.getLogger("test"),
    )


def main():
    async def cases():
        deps = make_deps()
        out = await run_text_tools([{"name": "kb", "args": {"q": "x"}},
                                    {"name": "web_search", "args": {"q": "y"}}],
                                   group_id="g1", speaker="A", deps=deps)
        check("工具 kb 结果" in out and "工具 web_search 结果" in out, "两个工具都执行")
        check(deps.registry.calls[0] == ("kb", {"q": "x"}, "acct", "g1"), "registry 参数")
        check(deps.web_tools.calls[0][2] == "g1", "web 上下文")
        check("(没有结果)" == await run_text_tools([], speaker="", deps=make_deps()), "空调用")

        learn = Learn()
        deps = make_deps(learn=learn)
        out = await run_text_tools([{"name": "save_memory", "args": {"text": "x"}}],
                                   group_id="g1", speaker="A", deps=deps)
        check("工具 save_memory 结果" in out, "save_memory 执行")
        check(learn.calls[0][1]["request_id"] == "rid", "request_id 透传")

        out = await run_text_tools([{"name": "unknown"}], speaker="A", deps=make_deps())
        check("未知工具" in out, "未知工具返回错误文本")

        out = await run_text_tools([{"name": "kb"}, {"name": "kb"}, {"name": "kb"}],
                                   speaker="A", deps=make_deps())
        check(out.count("工具 kb 结果") == 2, "最多执行 2 个调用")

        learn = Learn(raise_it=False)
        deps = make_deps(learn=learn)
        got = await apply_text_memory("答", group_id="g1", speaker="A",
                                      payload='{"title":"x"}', deps=deps)
        check(got == "答", "apply 返回 clean text")
        check(len(learn.calls) == 1, "payload 交给 learn")

        deps = make_deps(learn=Learn(raise_it=True))
        got = await apply_text_memory("答", group_id="g1", speaker="A",
                                      payload='{"title":"x"}', deps=deps)
        check(got == "答", "learn 异常不影响文本")
        check(await apply_text_memory("答", group_id="g1", speaker="A",
                                      payload=None, deps=deps) == "答", "payload=None 原样返回")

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
