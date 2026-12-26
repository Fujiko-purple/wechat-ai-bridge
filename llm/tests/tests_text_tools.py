# -*- coding: utf-8 -*-
"""llm/tests_text_tools.py —— 文本协议工具调用（2026-10-18）

场景：pg-gemini 这类模型不支持 native tools（400），
用文本协议 [tool] {json} 让它们也能用工具：
  模型输出 [tool] -> 解析 -> registry.call_tool -> 结果喂回 -> 再回答（最多 3 轮）

覆盖：
1) 解析：单工具 / 多工具 / 非法 JSON / 无标记
2) 执行：kb（mock registry）/ 未知工具 / 执行异常
3) 结果：JSON 文本化、截断
4) 提示常量含协议关键字
"""
import asyncio
import json
import sys

sys.path.insert(0, ".")

import llm.brain as brain_mod
from llm.brain import Brain, _TEXT_TOOL_HINT

OK, BAD = [], []


def ok(cond, name):
    (OK if cond else BAD).append(name)


class Fake(Brain):
    def __init__(self):
        self.store = object()
        self.model = "pg-gemini-3.8-flash"
        self.account_id = ""
        self.sandbox_groups = set()

    def _memory_target(self, group_id):
        return ""


async def main():
    f = Fake()

    # 1) 解析：单工具
    t = '先说点啥\n[tool] {"name":"kb","args":{"query":"猫"}}'
    clean, calls = f._extract_text_tools(t)
    ok("[tool]" not in clean, "1 标记被剥离")
    ok("先说点啥" in clean, "1 正文保留")
    ok(len(calls) == 1 and calls[0]["name"] == "kb", "1 解析出 kb")
    ok(calls[0]["args"]["query"] == "猫", "1 参数正确")

    # 2) 解析：多工具
    t = '[tool] {"name":"kb","args":{"query":"a"}}\n中间\n[tool] {"name":"summary","args":{}}'
    clean, calls = f._extract_text_tools(t)
    ok(len(calls) == 2, "2 解析出 2 个")
    ok(calls[0]["name"] == "kb" and calls[1]["name"] == "summary", "2 名字正确")

    # 3) 解析：非法 JSON 丢弃
    t = '回复\n[tool] {not json}'
    clean, calls = f._extract_text_tools(t)
    ok("[tool]" not in clean, "3 非法标记被剥离")
    ok(len(calls) == 0, "3 非法 JSON 丢弃")

    # 4) 解析：无标记
    t = "普通回复没有工具"
    clean, calls = f._extract_text_tools(t)
    ok(clean == t and len(calls) == 0, "4 无标记原样")

    # 5) 执行：kb（mock registry.call_tool）
    from app import tool_registry as tr
    called = {}

    async def fake_call(name, args, account_id="", group_id="", **kw):
        called["name"], called["args"], called["group"] = name, args, group_id
        return {"items": [{"title": "猫", "content": "猫是动物"}], "count": 1}

    orig = tr.DEFAULT_REGISTRY.call_tool
    tr.DEFAULT_REGISTRY.call_tool = fake_call
    try:
        res = await f._run_text_tools([{"name": "kb", "args": {"query": "猫"}}], "g1", "alice")
        ok(called.get("name") == "kb", "5 调用 registry.call_tool")
        ok(called.get("group") == "g1", "5 group_id 传递")
        ok("猫是动物" in res, "5 结果文本含内容")
    finally:
        tr.DEFAULT_REGISTRY.call_tool = orig

    # 6) 执行：未知工具
    res = await f._run_text_tools([{"name": "no_such_tool", "args": {}}], "g1", "alice")
    ok("未知工具" in res, "6 未知工具提示")

    # 7) 执行：异常不崩
    async def boom(name, args, account_id="", group_id="", **kw):
        raise RuntimeError("boom")

    tr.DEFAULT_REGISTRY.call_tool = boom
    try:
        res = await f._run_text_tools([{"name": "kb", "args": {}}], "g1", "alice")
        ok("boom" in res or "执行失败" in res, "7 异常被捕获")
    finally:
        tr.DEFAULT_REGISTRY.call_tool = orig

    # 8) 结果截断（>4000 -> 截断）
    big = {"text": "x" * 6000}
    tr.DEFAULT_REGISTRY.call_tool = None
    async def big_call(name, args, account_id="", group_id="", **kw):
        return big
    tr.DEFAULT_REGISTRY.call_tool = big_call
    try:
        res = await f._run_text_tools([{"name": "kb", "args": {}}], "g1", "alice")
        ok(len(res) < 6500, "8 结果截断")
    finally:
        tr.DEFAULT_REGISTRY.call_tool = orig

    # 9) 提示常量
    ok("[tool]" in _TEXT_TOOL_HINT and "kb" in _TEXT_TOOL_HINT, "9 提示常量正确")

    print("\n".join("  [OK] " + n for n in OK))
    print("\n".join("  [FAIL] " + n for n in BAD))
    print("\n[OK] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)) if not BAD
          else "\n[FAIL] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)))
    return 1 if BAD else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
