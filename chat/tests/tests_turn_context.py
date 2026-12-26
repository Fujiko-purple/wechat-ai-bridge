# -*- coding: utf-8 -*-
"""chat/turn_context.py 的行为测试（上下文构建 seam）。

只测接口：store.recent / adjacent_picker / retriever_factory / logger 都是注入的 fake；
不依赖 bot 全局，也不启动微信。
"""
import asyncio
import logging
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from chat.turn_context import TurnContextDeps, build_turn_context
from retrieval.contract import RetrieveResult

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


class Store:
    def __init__(self):
        self.calls = []

    def recent(self, gid, n):
        self.calls.append((gid, n))
        return [{"uid": "u1", "sender": "A", "content": "长" * 400, "ts": 1}]


class Retriever:
    def __init__(self, text="CTX", raise_it=False):
        self.text = text
        self.raise_it = raise_it
        self.requests = []

    async def retrieve(self, req):
        self.requests.append(req)
        if self.raise_it:
            raise RuntimeError("boom")
        return RetrieveResult(text=self.text)


class Logger:
    def __init__(self):
        self.info_records = []
        self.warning_records = []

    def info(self, msg, *args):
        self.info_records.append((msg, args))

    def warning(self, msg, *args):
        self.warning_records.append((msg, args))


def make_deps(*, store=None, retriever=None, picker=None, logger=None):
    seen = {}

    def factory(**kw):
        seen.update(kw)
        return retriever or Retriever()

    deps = TurnContextDeps(
        store=store,
        retriever_factory=factory,
        adjacent_picker=picker or (lambda msgs, **kw: [{"uid": "u1"}]),
        bot_names=["bot"],
        vector_search=None,
        recent_n=40,
        hit_n=12,
        adjacent_lookback=6,
        logger=logger or Logger(),
    )
    return deps, seen


def main():
    async def cases():
        store = Store()
        retriever = Retriever("命中上下文")
        logger = Logger()
        deps, seen = make_deps(store=store, retriever=retriever, logger=logger)
        text = await build_turn_context(group_id="g1", names={"wxid_a": "A"},
                                        speaker="A", sender_raw="wxid_a",
                                        question="问", deps=deps)
        check(text == "命中上下文", "返回 retriever.text")
        check(seen.get("keep_full_uids") == {"u1"}, "紧邻上文 uid 透传")
        check(seen.get("scope") == "context", "retriever scope=context")
        check(seen.get("store") is store, "store 透传")
        check(seen.get("recent_n") == 40, "recent_n 透传")
        check(seen.get("hit_n") == 12, "hit_n 透传")
        check(seen.get("bot_names") == ["bot"], "bot_names 透传")
        check(seen.get("member_names") == {"wxid_a": "A"}, "member_names 透传")
        check(seen.get("vector_search") is None, "vector_search 透传")
        check(store.calls and store.calls[0] == ("g1", 9), "store.recent 按群/回看窗口读")
        check(retriever.requests[0].query == "问", "RetrieveRequest 问句")
        check(retriever.requests[0].group_id == "g1", "RetrieveRequest 群")
        check(retriever.requests[0].scope == "context", "RetrieveRequest scope")
        check(bool(logger.info_records), "紧邻上文命中写 info")

        empty, _ = make_deps(store=None)
        got = await build_turn_context(group_id="g1", names={}, speaker="A",
                                       sender_raw="", question="问", deps=empty)
        check(got == "", "store=None -> 空上下文")

        warn_logger = Logger()
        boom, _ = make_deps(store=Store(), retriever=Retriever(raise_it=True),
                            logger=warn_logger)
        got = await build_turn_context(group_id="g1", names={}, speaker="A",
                                       sender_raw="", question="问", deps=boom)
        check(got == "", "retriever 异常 -> 降级为空上下文")
        check(any("检索上下文失败" in str(r[0]) for r in warn_logger.warning_records),
              "检索失败写 warning")

        def bad_picker(msgs, **kw):
            raise RuntimeError("picker boom")

        picker_logger = Logger()
        deps2, seen2 = make_deps(store=Store(), retriever=Retriever("仍可检索"),
                                  picker=bad_picker, logger=picker_logger)
        got = await build_turn_context(group_id="g1", names={}, speaker="A",
                                       sender_raw="", question="问", deps=deps2)
        check(got == "仍可检索", "紧邻上文失败不影响检索")
        check(seen2.get("keep_full_uids") == set(), "picker 失败 -> 空 uid 集合")
        check(any("紧邻上文失败" in str(r[0]) for r in picker_logger.warning_records),
              "紧邻上文失败写 warning")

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
