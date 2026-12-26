# -*- coding: utf-8 -*-
"""summary_window / summary_roll 下沉回归（2026-10-25）。"""
import asyncio
import json
import os
import sys
from collections import deque
from types import SimpleNamespace

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from app import summary_roll
from memory.summary_window import summary_window

RESULTS = {"pass": 0, "fail": 0}


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


class Store:
    def __init__(self):
        self.kv = {}
    def kv_get(self, k, default=""):
        return self.kv.get(k, default)
    def kv_set(self, k, v):
        self.kv[k] = v


class Brain:
    def __init__(self, result="新摘要段", delay=0.0):
        self.calls = []
        self.result = result
        self.delay = delay
    async def summarize_conversation(self, prev, early, group_id=""):
        self.calls.append((prev, list(early), group_id))
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.result


def case_window():
    check(summary_window({}, None) == (48, 28), "默认 48/28")
    check(summary_window({"summary_trigger_messages": 100, "summary_keep_messages": 28}, None) == (100, 28),
          "behavior 配置 100/28")
    s = Store(); s.kv_set("summary_window", json.dumps({"trigger": 80, "keep": 32, "x": 1}))
    check(summary_window({}, s) == (80, 32), "kv 覆盖 behavior")
    check(summary_window({"summary_trigger_messages": 5, "summary_keep_messages": 99}, None) == (5, 3),
          "钳制：keep <= trigger-2")
    check(summary_window({"summary_trigger_messages": 0, "summary_keep_messages": 0}, None) == (4, 2),
          "显式 0 保留旧语义（钳到 4/2）")
    try:
        summary_window({"summary_trigger_messages": "bad"}, None)
        check(False, "非法类型应抛 ValueError")
    except ValueError:
        check(True, "非法类型抛 ValueError（不静默吞配置错误）")


def case_capacity():
    # 🔴 2026-12-08（用户拍板）：历史**不设上限** —— 压缩失败/重启都不许丢老消息。
    #    以前这里扩到 trigger+8（108），那仍是上限：满了 append 会静默顶掉最老的。
    st = SimpleNamespace(label="群", history=deque(range(56), maxlen=56))
    summary_roll._ensure_history_capacity(st, 100, _Log())
    check(st.history.maxlen is None, "有限上限（56）-> 改成无上限")
    check(list(st.history) == list(range(56)), "去上限时一条不丢")
    st.history.append("a")
    st.history.append("b")
    check(len(st.history) == 58 and st.history[0] == 0,
          "去上限后 append 不再顶掉最早两条")
    st2 = SimpleNamespace(label="群", history=deque(range(200), maxlen=None))
    summary_roll._ensure_history_capacity(st2, 100, _Log())
    check(st2.history.maxlen is None and len(st2.history) == 200,
          "本来就是无上限：原样不动、不截断")


def _hist(n):

    return [{"role": "user" if i % 2 == 0 else "assistant",
             "content": "m%d" % i, "ts": 1000 + i} for i in range(n)]


def case_roll():
    store = Store()
    store.kv_set("summary_window", json.dumps({"trigger": 100, "keep": 28}))
    brain = Brain()
    st = SimpleNamespace(label="群", gid="g1", history=deque(_hist(100), maxlen=108),
                         summary="", summary_segs=[])
    asyncio.run(summary_roll.maybe_roll_summary(st, store=store, brain=brain, cfg={}, log=_Log()))
    check(len(brain.calls) == 1, "达到 100 条触发一次压缩")
    check(len(brain.calls[0][1]) == 72, "100/28 时压缩 72 条")
    check(len(st.history) == 28, "压缩后保留 28 条")
    check(st.summary == "新摘要段", "摘要写回 st.summary")
    check(store.kv.get("conv_summary:g1") == "新摘要段", "落库 conv_summary")
    # 2026-12-08：弹出后把新历史落库（重启回放用）
    _saved = json.loads(store.kv.get("history:g1") or "[]")
    check(len(_saved) == 28, "压缩后落库 history:g1 = 28 条")
    check(all(x.get("role") in ("user", "assistant") for x in _saved),
          "落库条目形状正确（脱敏成 role/content/ts）")
    check(json.loads(store.kv.get("conv_summary_segs:g1")) == ["新摘要段"], "落库 segs")


def case_empty_summary():
    store = Store()
    store.kv_set("summary_window", json.dumps({"trigger": 100, "keep": 28}))
    brain = Brain(result="")
    st = SimpleNamespace(label="群", gid="g1", history=deque(range(100), maxlen=108),
                         summary="", summary_segs=[])
    asyncio.run(summary_roll.maybe_roll_summary(st, store=store, brain=brain, cfg={}, log=_Log()))
    check(len(brain.calls) == 1, "空摘要也调用了一次模型")
    check(len(st.history) == 100 and st.summary == "", "空摘要 -> 不弹历史、不写摘要")
    check("conv_summary:g1" not in store.kv, "空摘要不落库")


def case_two_segments():
    store = Store()
    store.kv_set("summary_window", json.dumps({"trigger": 100, "keep": 28}))
    brain = Brain(result="新段")
    st = SimpleNamespace(label="群", gid="g1", history=deque(range(100), maxlen=108),
                         summary="旧段\n近段", summary_segs=["旧段", "近段"])
    asyncio.run(summary_roll.maybe_roll_summary(st, store=store, brain=brain, cfg={}, log=_Log()))
    check(brain.calls[0][0] == "旧段", "压缩只把最老那段交给模型")
    check(st.summary_segs == ["新段", "近段"], "最近一段原样保留")
    check(st.summary == "新段\n近段", "两段拼接正确")


def case_concurrent():
    store = Store()
    store.kv_set("summary_window", json.dumps({"trigger": 100, "keep": 28}))
    brain = Brain(delay=0.05)
    st = SimpleNamespace(label="群", gid="g1", history=deque(range(100), maxlen=108),
                         summary="", summary_segs=[])

    async def _run():
        await asyncio.gather(
            summary_roll.maybe_roll_summary(st, store=store, brain=brain, cfg={}, log=_Log()),
            summary_roll.maybe_roll_summary(st, store=store, brain=brain, cfg={}, log=_Log()),
        )

    asyncio.run(_run())
    check(len(brain.calls) == 1, "同群并发只压一次")
    check(len(st.history) == 28, "并发后仍保留 28 条（不会被弹空）")


class _Log:
    def info(self, *a, **k):
        pass
    def warning(self, *a, **k):
        pass


def main():
    case_window()
    case_capacity()
    case_roll()
    case_empty_summary()
    case_two_segments()
    case_concurrent()
    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
