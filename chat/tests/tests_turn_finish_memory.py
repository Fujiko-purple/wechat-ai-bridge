# -*- coding: utf-8 -*-
"""chat/tests/tests_turn_finish_memory.py —— 发送成功后的记忆收尾挂点（2026-10-29）。

契约（08 §7 / 审计 P1-8）：Memory Worker 挂在**发送成功之后**；
  · sent_ok=False -> **不跑**（没发出去的回复不该被记住）；
  · 只 submit、不 await（不能拖慢发送链路）；
  · 提交失败/worker 抛异常 -> 只 warning，历史/入库/摘要照常；
  · memory_worker=None（默认）-> 行为与改动前完全一致。

跑法：python -m chat.tests.tests_turn_finish_memory
"""
import asyncio
import logging
import os
import sys
from types import SimpleNamespace

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from chat.turn_finish import TurnFinishDeps, finish_turn

OK, BAD = [], []


def ok(cond, name):
    (OK if cond else BAD).append(name)


class St:
    label = "群"
    gid = "g1"

    def __init__(self):
        self.history = []


class Store:
    def __init__(self):
        self.rows = []

    def add_message(self, gid, msg):
        self.rows.append((gid, msg))
        return True


class PromptLog:
    def current_request_id(self):
        return "rid-1"


class Worker:
    def __init__(self, *, raises=False):
        self.calls = []
        self.raises = raises

    def submit(self, **kw):
        self.calls.append(dict(kw))
        if self.raises:
            raise RuntimeError("worker 炸了")
        return "task"


def make(store, *, worker=None, order=None):
    calls = {"sent": 0, "summary": 0, "replied": 0}

    def mark_replied(st, gid, uid):
        calls["replied"] += 1
        if order is not None:
            order.append("replied")

    async def roll(st):
        calls["summary"] += 1

    if worker is not None and order is not None:
        orig_submit = worker.submit

        def submit(**kw):
            order.append("submit")
            return orig_submit(**kw)
        worker.submit = submit

    deps = TurnFinishDeps(
        stickers=SimpleNamespace(pick=lambda tag: None, items=lambda: [], bump=lambda n: 0),
        sender=SimpleNamespace(send_image=None), store=store,
        bot_name="小助手", self_wxid="wxid_self", prompt_log=PromptLog(),
        next_reply_seq=lambda: 1, mark_sent=lambda sp, st: None,
        maybe_roll_summary=roll, mark_replied=mark_replied,
        log=logging.getLogger("test"), memory_worker=worker,
        sleep=lambda s: asyncio.sleep(0), rng=SimpleNamespace(uniform=lambda a, b: 0),
        clock=lambda: 1000.0,
    )
    return deps


async def main():
    print("\n1) 发送成功 -> 提交一次收尾（参数齐全）")
    st, store, worker = St(), Store(), Worker()
    deps = make(store, worker=worker)
    await finish_turn(st=st, speaker="A", reply="答", question="问", uid="u1",
                      parts=["答"], sent_ok=True, sent_ts=100, emo_tag="", deps=deps)
    ok(len(worker.calls) == 1, "1 提交了 1 次")
    kw = worker.calls[0]
    ok(kw.get("group_id") == "g1" and kw.get("speaker") == "A", "1 带群/说话人")
    ok(kw.get("question") == "问" and kw.get("reply") == "答", "1 带用户原话 + 最终回复")
    ok(kw.get("uid") == "u1", "1 带 uid（幂等键之一）")
    ok(kw.get("request_id") == "rid-1", "1 带 request_id（幂等键之一）")
    ok(len(store.rows) == 1 and len(st.history) == 2, "1 入库/历史照常")

    print("\n2) 发送失败 -> 不跑收尾")
    st, store, worker = St(), Store(), Worker()
    await finish_turn(st=st, speaker="A", reply="答", question="问", uid="u1",
                      parts=["答"], sent_ok=False, sent_ts=100, emo_tag="", deps=make(store, worker=worker))
    ok(worker.calls == [], "2 sent_ok=False 时一次都不提交")
    ok(store.rows == [] and st.history == [], "2 失败也不写库/历史")

    print("\n3) worker 抛异常 -> 只 warning，收尾照常")
    st, store, worker = St(), Store(), Worker(raises=True)
    raised = None
    try:
        await finish_turn(st=st, speaker="A", reply="答", question="问", uid="u1",
                          parts=["答"], sent_ok=True, sent_ts=100, emo_tag="",
                          deps=make(store, worker=worker))
    except Exception as e:                                       # noqa: BLE001
        raised = e
    ok(raised is None, "3 finish_turn 没有向外抛")
    ok(len(store.rows) == 1 and len(st.history) == 2, "3 入库/历史照常完成")

    print("\n4) 顺序：先把回复标记已回，再提交收尾")
    order = []
    st, store, worker = St(), Store(), Worker()
    await finish_turn(st=st, speaker="A", reply="答", question="问", uid="u1",
                      parts=["答"], sent_ok=True, sent_ts=100, emo_tag="",
                      deps=make(store, worker=worker, order=order))
    ok(order[:2] == ["replied", "submit"], "4 mark_replied 在 submit 之前（实际 %s）" % order)

    print("\n5) 没有 worker（默认）-> 行为不变")
    st, store = St(), Store()
    await finish_turn(st=st, speaker="A", reply="答", question="问", uid="u1",
                      parts=["答"], sent_ok=True, sent_ts=100, emo_tag="", deps=make(store))
    ok(len(store.rows) == 1 and len(st.history) == 2, "5 不传 worker 完全照旧")

    print("\n".join("  [OK] " + n for n in OK))
    if BAD:
        print("\n".join("  [FAIL] " + n for n in BAD))
        print("\n[FAIL] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)))
        return 1
    print("\n[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
