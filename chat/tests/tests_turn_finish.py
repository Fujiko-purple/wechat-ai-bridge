# -*- coding: utf-8 -*-
"""chat/turn_finish.py 的收尾行为测试（全 fake，不发网络）。"""
import asyncio
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from chat.turn_finish import TurnFinishDeps, finish_turn

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


class St:
    label = "群"
    gid = "g1"

    def __init__(self):
        self.history = []


class Stickers:
    def __init__(self):
        self.items_data = [{"file": "a.webp", "source": "whale", "sent_count": 2}]
        self.bumped = []

    def pick(self, tag):
        return Path("a.webp")

    def items(self):
        return self.items_data

    def bump(self, name):
        self.bumped.append(name)
        return 3


class Sender:
    def __init__(self):
        self.images = []

    async def send_image(self, gid, path):
        self.images.append((gid, path))
        return True


class Store:
    def __init__(self):
        self.rows = []
        self.kv = {}

    def add_message(self, gid, msg):
        self.rows.append((gid, msg))
        return True

    def kv_get(self, k, default=""):
        return self.kv.get(k, default)

    def kv_set(self, k, v):
        self.kv[k] = v


class PromptLog:
    def current_request_id(self):
        return "rid"


def make(store, stickers=None, sender=None):
    calls = {"sent": 0, "summary": 0, "replied": 0, "seq": 1}

    def mark_sent(sp, st):
        calls["sent"] += 1

    async def roll(st):
        calls["summary"] += 1

    def mark_replied(st, gid, uid):
        calls["replied"] += 1

    def seq():
        v = calls["seq"]
        calls["seq"] += 1
        return v

    deps = TurnFinishDeps(
        stickers=stickers or Stickers(), sender=sender or Sender(), store=store,
        bot_name="小助手", self_wxid="wxid_self", prompt_log=PromptLog(),
        next_reply_seq=seq, mark_sent=mark_sent, maybe_roll_summary=roll,
        mark_replied=mark_replied, log=logging.getLogger("test"),
        sleep=lambda s: asyncio.sleep(0), rng=SimpleNamespace(uniform=lambda a, b: 0),
        clock=lambda: 1000.0,
    )
    return deps, calls


def main():
    async def cases():
        st = St()
        store = Store()
        deps, calls = make(store)
        await finish_turn(st=st, speaker="A", reply="答", question="问", uid="u1",
                          parts=["答"], sent_ok=False, sent_ts=100, emo_tag="", deps=deps)
        check(store.rows == [] and st.history == [], "失败不写库/历史")
        check(calls["sent"] == 0, "失败不 mark_sent")

        st = St(); store = Store(); deps, calls = make(store)
        await finish_turn(st=st, speaker="A", reply="答", question="问", uid="u1",
                          parts=["答"], sent_ok=True, sent_ts=100, emo_tag="", deps=deps)
        check(len(store.rows) == 1, "文本写一条")
        check(calls["replied"] == 1, "文字发送后标记已回")
        check(len(st.history) == 2, "历史写入问/答")
        check(st.history[0].get("ts") == 100 and st.history[1].get("ts") == 100,
              "历史写入问/答时间（缺省用 sent_ts）")
        check(calls["sent"] == 1 and calls["summary"] == 1, "mark_sent + 摘要")
        # 2026-12-08：历史**写时落库**（重启回放，不再猜配对）
        import json as _json
        _saved = _json.loads(store.kv.get("history:g1") or "[]")
        check(len(_saved) == 2 and _saved[0]["role"] == "user" and _saved[1]["role"] == "assistant",
              "历史落库 history:g1（问/答两条）")
        check(_saved[0]["content"] == "A：问" and _saved[1]["content"] == "答",
              "落库内容与 history 一致")

        # 当前轮 question 可带引用；写入 history 的 user 内容只保留用户实际打的字
        st = St(); store = Store(); deps, calls = make(store)
        await finish_turn(
            st=st, speaker="A", reply="答",
            question="【引用 小助手 的话：旧回复】\n新问题",
            history_question="新问题", uid="u2",
            parts=["答"], sent_ok=True, sent_ts=100, emo_tag="", deps=deps)
        check(st.history[0]["content"] == "A：新问题",
              "history_question 不把引用原文写进 history")

        st = St(); store = Store(); sender = Sender(); stickers = Stickers()
        deps, calls = make(store, stickers, sender)
        await finish_turn(st=st, speaker="A", reply="答", question="", uid="u1",
                          parts=["答"], sent_ok=True, sent_ts=100, emo_tag="嘲讽", deps=deps)
        check(len(store.rows) == 2, "表情也写一条")
        check(sender.images == [("g1", "a.webp")], "表情发送")
        check(stickers.bumped == ["a.webp"], "表情计数")
        check(len(st.history) == 1, "无 question 只写 assistant")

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
