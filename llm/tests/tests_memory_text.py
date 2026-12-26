# -*- coding: utf-8 -*-
"""llm/tests_memory_text.py —— 文本协议自动记忆（2026-10-18）

背景：pg-gemini 这类模型的通道不支持 tools 声明（直接 400），
自动记忆不能因此失效 —— 模型输出 [记住] {json} 由 _apply_text_memory 解析写库。

覆盖：
1) 无标记 -> 原样返回、不写库
2) 有标记 -> 剥离标记、调用 learn.execute（payload 正确）
3) 非法 JSON -> 剥离标记、不写库、不抛
4) 标记在中间 -> 只剥离标记、保留其余文本
5) learn.execute 抛异常 -> 回复不受影响（仍返回清理后文本）
"""
import asyncio
import sys

sys.path.insert(0, ".")

from llm.brain import Brain, _TEXT_MEMORY_HINT

OK = []
BAD = []


def ok(cond, name):
    (OK if cond else BAD).append(name)


class Fake(Brain):
    def __init__(self):
        self.store = object()
        self.model = "pg-gemini-3.8-flash"
        self.sandbox_groups = set()

    def _memory_target(self, group_id):
        return ""


async def main():
    calls = []
    raise_next = {"on": False}

    async def fake_execute(store, group_id, speaker, payload, request_id="", model=""):
        calls.append({"group": group_id, "speaker": speaker, "payload": payload})
        if raise_next["on"]:
            raise RuntimeError("boom")
        return {"success": True, "action": "added", "title": "T", "message": "ok"}

    import memory.learn as learn
    learn.execute = fake_execute

    f = Fake()

    # 1) 无标记
    t = "普通回复，没有标记"
    r = await f._apply_text_memory(t, "g1", "alice")
    ok(r == t, "1 无标记原样返回")
    ok(len(calls) == 0, "1 无标记不写库")

    # 2) 有标记
    t = '这是回复。\n[记住] {"kind":"人物事实","subject":"小明","content":"喜欢猫","action":"add"}'
    r = await f._apply_text_memory(t, "g1", "alice")
    ok(r == "这是回复。", "2 标记被剥离")
    ok(len(calls) == 1, "2 调用 learn.execute")
    ok(calls[0]["payload"].startswith('{"kind"'), "2 payload 是 JSON")
    ok('"subject":"小明"' in calls[0]["payload"], "2 payload 内容正确")

    # 3) 非法 JSON
    t = "回复\n[记住] {not json}"
    r = await f._apply_text_memory(t, "g1", "alice")
    ok("记住" not in r, "3 非法标记被剥离")
    ok(len(calls) == 1, "3 非法 JSON 不写库")

    # 4) 标记在中间
    t = '前文\n[记住] {"kind":"群梗","subject":"上道","content":"梗","action":"add"}\n后文'
    r = await f._apply_text_memory(t, "g1", "alice")
    ok("记住" not in r, "4 中间标记被剥离")
    ok("后文" in r, "4 其余文本保留")
    ok(len(calls) == 2, "4 写库一次")

    # 5) learn.execute 抛异常不影响回复
    raise_next["on"] = True
    t = '回复\n[记住] {"kind":"群事件","subject":"x","content":"y","action":"add"}'
    r = await f._apply_text_memory(t, "g1", "alice")
    ok(r == "回复", "5 异常时仍返回清理后文本")

    # 6) 提示常量存在且含协议关键字
    ok("[记住]" in _TEXT_MEMORY_HINT and "kind" in _TEXT_MEMORY_HINT, "6 提示常量正确")

    print("\n".join("  [OK] " + n for n in OK))
    print("\n".join("  [FAIL] " + n for n in BAD))
    print("\n[OK] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)) if not BAD
          else "\n[FAIL] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)))
    return 1 if BAD else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
