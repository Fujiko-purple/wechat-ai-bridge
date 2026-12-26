# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("WXBOT_TEST", "1")
BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from chat.turn_context import TurnContextDeps, build_turn_context  # noqa: E402
from prompts import prompt_log  # noqa: E402
from retrieval.contract import RetrieveResult  # noqa: E402

OK, BAD = [], []
GID = "g1"


def check(cond, name):
    (OK if cond else BAD).append(name)
    if not cond:
        print("  [FAIL] " + name)


class Store:
    def recent(self, gid, n):
        return [{"uid": "u1", "sender": "A", "content": "长" * 20, "ts": 1}]


class Logger:
    def __init__(self):
        self.warnings = []

    def info(self, msg, *args):
        pass

    def warning(self, msg, *args):
        self.warnings.append((msg, args))


class Retriever:
    def __init__(self, *, text="CTX", trace=None, raise_it=False):
        self.text = text
        self.trace = dict(trace or {})
        self.raise_it = raise_it
        self.requests = []

    async def retrieve(self, req):
        self.requests.append(req)
        if self.raise_it:
            raise RuntimeError("retriever boom")
        return RetrieveResult(text=self.text, trace=dict(self.trace))


def make_deps(retriever, *, logger=None):
    def factory(**kw):
        return retriever

    return TurnContextDeps(
        store=Store(),
        retriever_factory=factory,
        adjacent_picker=lambda msgs, **kw: [],
        bot_names=["小助手"],
        vector_search=None,
        recent_n=40,
        hit_n=12,
        adjacent_lookback=6,
        logger=logger or Logger(),
    )


def all_records():
    prompt_log.flush(3.0)
    root = Path(str(prompt_log.stats()["dir"]))
    out = []
    for path in sorted(root.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except Exception:                                  # noqa: BLE001
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out


def records_for(rid):
    return [r for r in all_records() if r.get("request_id") == rid]


def base_trace():
    return {
        "impl": "legacy",
        "scope": "context",
        "stage": "context_retrieval",
        "invoked_by": "system",
        "query": "问",
        "recent_n": 40,
        "hit_n": 12,
        "hit_max_chars": 2400,
        "vector": False,
        "recent": [],
        "candidates": {"gram": [], "vector": [], "exact": [], "mention": []},
        "selected": [],
        "dropped": [],
        "injection": {"chars": 3, "sections": {"recent": 0, "hits": 3, "kb": 0}},
        "degraded": False,
        "error_code": "",
        "full_context": "未截断完整原文",
    }


async def scene_success():
    prompt_log.set_request_id("r-ctx-ok")
    retriever = Retriever(text="CTX", trace=base_trace())
    deps = make_deps(retriever)
    text = await build_turn_context(group_id=GID, names={}, speaker="A",
                                    sender_raw="", question="问", deps=deps)
    check(text == "CTX", "成功：返回 retriever.text（不受记录影响）")
    recs = records_for("r-ctx-ok")
    check(len(recs) == 1, "成功：恰好一条 context_retrieval 记录")
    rec = recs[0] if recs else {}
    check(rec.get("kind") == "context_retrieval", "成功：kind=context_retrieval")
    check(rec.get("request_id") == "r-ctx-ok", "成功：request_id 自动取自 contextvar")
    check(rec.get("group") == GID and rec.get("group_id") == GID,
          "成功：group/group_id 都是本轮群")
    check(rec.get("query") == "问", "成功：记录 query")
    check(isinstance(rec.get("elapsed"), (int, float)), "成功：记录 elapsed")
    trace = rec.get("trace") or {}
    check(trace.get("scope") == "context" and trace.get("stage") == "context_retrieval",
          "成功：trace 带 scope/stage")
    check(trace.get("injection", {}).get("chars") == len(text),
          "成功：trace 注入字符数与 text 一致")
    check("full_context" not in trace,
          "成功：context_retrieval trace 只留 snippet，不复制 full_context")
    check("full_context" not in rec,
          "成功：记录没有自动复制一份 full_context")


async def scene_empty():
    prompt_log.set_request_id("r-ctx-empty")
    empty_trace = dict(base_trace())
    empty_trace.update({"injection": {"chars": 0,
                                      "sections": {"recent": 0, "hits": 0, "kb": 0}}})
    retriever = Retriever(text="", trace=empty_trace)
    text = await build_turn_context(group_id=GID, names={}, speaker="A",
                                    sender_raw="", question="无命中", deps=make_deps(retriever))
    check(text == "", "0 命中：返回空文本")
    recs = records_for("r-ctx-empty")
    check(len(recs) == 1, "0 命中：仍写一条记录（不静默）")
    rec = recs[0] if recs else {}
    check(rec.get("trace", {}).get("selected") == [], "0 命中：trace.selected 为空")
    check(rec.get("ok") is True, "0 命中：ok=True（不是失败）")


async def scene_exception():
    prompt_log.set_request_id("r-ctx-boom")
    logger = Logger()
    retriever = Retriever(raise_it=True)
    text = await build_turn_context(group_id=GID, names={}, speaker="A",
                                    sender_raw="", question="会炸", deps=make_deps(retriever, logger=logger))
    check(text == "", "异常：返回空上下文（旧降级行为）")
    recs = records_for("r-ctx-boom")
    check(len(recs) == 1, "异常：仍写且只写一条记录")
    rec = recs[0] if recs else {}
    trace = rec.get("trace") or {}
    check(rec.get("ok") is False, "异常：ok=False")
    check(bool(rec.get("error")), "异常：记录 error")
    check(trace.get("degraded") is True, "异常：trace.degraded=True")
    check(trace.get("error_code") == "context_retrieval_exception",
          "异常：trace.error_code 稳定")
    check("RuntimeError" in str(trace.get("error") or ""), "异常：trace.error 带异常类型")
    check(any("检索上下文失败" in str(x[0]) for x in logger.warnings),
          "异常：仍然写 warning 日志")


async def scene_record_failure():
    prompt_log.set_request_id("r-ctx-recordfail")
    original = prompt_log.record

    def boom(**kwargs):
        raise RuntimeError("record boom")

    prompt_log.record = boom
    try:
        retriever = Retriever(text="仍返回", trace=base_trace())
        text = await build_turn_context(group_id=GID, names={}, speaker="A",
                                        sender_raw="", question="问", deps=make_deps(retriever))
    finally:
        prompt_log.record = original
    check(text == "仍返回", "记录抛异常：检索文本照常返回")


async def main():
    prompt_log.configure(enabled=True, directory=str(Path(tempfile.mkdtemp(prefix="ctx-trace-"))),
                         auto_cleanup=False, kb_hits=False)
    await scene_success()
    await scene_empty()
    await scene_exception()
    await scene_record_failure()
    prompt_log.configure(enabled=False)
    if BAD:
        print("[FAIL] %d/%d 项失败" % (len(BAD), len(OK) + len(BAD)))
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
