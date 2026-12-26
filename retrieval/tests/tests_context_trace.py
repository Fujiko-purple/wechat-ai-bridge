# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from retrieval.contract import (CONTEXT_TRACE_KEYS, RetrieveRequest,  # noqa: E402
                                SCOPE_CONTEXT)
from retrieval.legacy import retrieve  # noqa: E402
from retrieval.legacy_adapter import LegacyContextRetriever  # noqa: E402

OK, BAD = [], []
GID = "demo@chatroom"


def check(cond, name):
    (OK if cond else BAD).append(name)
    if not cond:
        print("  [FAIL] " + name)


class Store:
    """只实现 build_context 需要的 recent/search/search_exact。"""

    def __init__(self, msgs=None):
        self.msgs = [dict(m) for m in (msgs or make_msgs())]

    def recent(self, group_id, n=30):
        return self.msgs[-max(0, int(n)):] if n else []

    def search(self, group_id, query, limit=20, exclude_uids=None):
        terms = retrieve.extract_terms(query)
        excl = {str(x) for x in (exclude_uids or ())}
        rows = []
        for m in self.msgs:
            if str(m.get("uid")) in excl:
                continue
            content = str(m.get("content") or "")
            if any(t in content for t in terms):
                rows.append(dict(m))
        return rows[:max(0, int(limit))]

    def search_exact(self, group_id, phrase, limit=20, exclude_uids=None):
        excl = {str(x) for x in (exclude_uids or ())}
        rows = [dict(m) for m in self.msgs
                if str(m.get("uid")) not in excl and phrase in str(m.get("content") or "")]
        return rows[:max(0, int(limit))]


def make_msgs():
    return [
        {"uid": "old1", "ts": 10, "speaker": "老A", "content": "蓝星遥是云帆纪行的主角"},
        {"uid": "old2", "ts": 11, "speaker": "老B", "content": "蓝星遥后来和谁结婚了"},
        {"uid": "recent1", "ts": 20, "speaker": "新A", "content": "今天天气真好"},
        {"uid": "recent2", "ts": 21, "speaker": "新B", "content": "在吗在吗"},
    ]


def build(store=None, *, question="蓝星遥是谁", **kw):
    return retrieve.build_context(
        store or Store(), GID, question,
        recent_n=kw.pop("recent_n", 2), hit_n=kw.pop("hit_n", 2),
        bot_names=kw.pop("bot_names", ["小助手"]),
        vector_search=kw.pop("vector_search", None),
        **kw)


def assert_trace_base(trace, text):
    check(set(CONTEXT_TRACE_KEYS) <= set(trace), "trace 契约键齐全")
    check(trace["query"] == "蓝星遥是谁", "trace.query 是原问题")
    check(trace["scope"] == "context", "trace.scope=context")
    check(trace["stage"] == "context_retrieval", "trace.stage=context_retrieval")
    check(trace["invoked_by"] == "system", "trace.invoked_by=system")
    check(isinstance(trace["recent"], list), "trace.recent 是列表")
    check(isinstance(trace["selected"], list), "trace.selected 是列表")
    check(isinstance(trace["dropped"], list), "trace.dropped 是列表")
    check(trace["injection"]["chars"] == len(text), "trace.injection.chars == len(text)")
    check(isinstance(json.dumps(trace, ensure_ascii=False), str),
          "trace 可 JSON 序列化（记录层可直接落盘）")
    snippets = [m.get("snippet", "") for m in trace["recent"]]
    for key in ("candidates",):
        for rows in (trace.get(key) or {}).values():
            snippets.extend(m.get("snippet", "") for m in rows)
    snippets.extend(m.get("snippet", "") for m in trace["selected"])
    snippets.extend(m.get("snippet", "") for m in trace["dropped"])
    check(all(len(s) <= retrieve._TRACE_SNIPPET_CHARS for s in snippets),
          "所有 trace snippet <= 180 字")


def test_normal_gram():
    store = Store()
    default = build(store)
    text, full, trace = build(store, return_full=True, return_trace=True)
    check(text == default, "return_trace 不改变注入文本（逐字节）")
    check(isinstance(full, str) and full != "", "return_full 仍返回完整原文")
    check(trace["vector"] is False and trace["strategy"] == "gram",
          "vector 关闭：strategy=gram / vector=False")
    check(trace["recent_n"] == 2 and trace["hit_n"] == 2,
          "trace 记录 recent_n / hit_n")
    check(trace["hit_max_chars"] == retrieve._HIT_MAX_CHARS,
          "trace 记录 hit_max_chars")
    check(len(trace["recent"]) == 2, "trace.recent 条数与 recent 输入一致")
    check(all({"uid", "ts", "speaker", "snippet"} <= set(m) for m in trace["recent"]),
          "recent 条目字段 uid/ts/speaker/snippet")
    check(trace["candidates"]["vector"] == [] and trace["candidates"]["exact"] == [],
          "纯 2-gram 路径 vector/exact 候选为空")
    check(any(m["uid"] == "old1" for m in trace["candidates"]["gram"]),
          "gram 候选包含命中的 old1")
    check(trace["selected"], "trace.selected 非空")
    check(all({"uid", "rank", "score", "sources", "snippet"} <= set(m)
              for m in trace["selected"]),
          "selected 条目字段 uid/rank/score/sources/snippet")
    check(any(m["uid"] == "old1" for m in trace["selected"]),
          "selected 包含 old1")
    check(trace["selected"][0]["snippet"] in text,
          "selected snippet 出现在注入文本里")
    assert_trace_base(trace, text)
    check(trace["injection"]["full_chars"] == len(full),
          "trace 记录完整原文长度")
    check(trace["injection"]["sections"]["recent"] > 0
          and trace["injection"]["sections"]["hits"] > 0,
          "injection 分段记录 recent/hits 字数")


def test_zero_hits():
    text, trace = build(Store(), question="完全不存在的词", return_trace=True)
    check(trace["query"] == "完全不存在的词", "0 命中仍记录 query")
    check(trace["candidates"]["gram"] == [] and trace["selected"] == [],
          "0 命中：候选/选中为空")
    check(trace["dropped"] == [], "0 命中：没有 budget 丢弃")
    check(trace["degraded"] is False and trace["error_code"] == "",
          "0 命中不是降级，error_code 为空")
    check(trace["injection"]["chars"] == len(text), "0 命中仍有注入字符数 trace")


def test_vector_on():
    def vector_search(group_id, question, limit):
        return [{"uid": "v1", "ts": 30, "speaker": "向量A",
                 "content": "蓝星遥在另一条历史里出现"}][:limit]

    text, trace = build(Store(), vector_search=vector_search, hit_n=3,
                        return_trace=True)
    check(trace["vector"] is True and trace["strategy"] == "hybrid",
          "vector 开启：strategy=hybrid / vector=True")
    check(trace["candidates"]["vector"],
          "vector 候选非空")
    check(trace["candidates"]["vector"][0]["uid"] == "v1",
          "vector 候选记录 uid")
    check(any(m["uid"] == "v1" for m in trace["selected"]),
          "vector 命中进入 selected")
    check(any("vector" in (m.get("sources") or []) for m in trace["selected"]),
          "selected.sources 标出 vector 来源")
    check(trace["injection"]["chars"] == len(text),
          "vector 路径注入字符数一致")


def test_budget_dropped():
    text, trace = build(Store(), hit_max_chars=1, return_trace=True)
    check(bool(trace["dropped"]), "预算不足：dropped 非空")
    check(all(d.get("reason") == "budget" for d in trace["dropped"]),
          "dropped.reason=budget")
    check(all("is_context" in d and "snippet" in d for d in trace["dropped"]),
          "dropped 记录 is_context/snippet")
    check(len(trace["selected"]) >= len(trace["dropped"]),
          "selected 保留 RRF 结果，dropped 只说明预算丢弃")
    check(trace["injection"]["chars"] == len(text),
          "预算丢弃后注入字符数仍一致")


def test_return_shapes():
    store = Store()
    full_only = build(store, return_full=True)
    check(isinstance(full_only, tuple) and len(full_only) == 2,
          "只 return_full=True 仍返回二元组（兼容）")
    trace_only = build(store, return_trace=True)
    check(isinstance(trace_only, tuple) and len(trace_only) == 2
          and isinstance(trace_only[1], dict),
          "只 return_trace=True 返回 (text, trace)")
    both = build(store, return_full=True, return_trace=True)
    check(isinstance(both, tuple) and len(both) == 3,
          "return_full + return_trace 返回三元组")


async def test_adapter():
    store = Store()
    direct = build(store)
    retriever = LegacyContextRetriever(
        store=store, recent_n=2, hit_n=2, bot_names=["小助手"],
        member_names=None, vector_search=None, keep_full_uids=set())
    res = await retriever.retrieve(RetrieveRequest(
        query="蓝星遥是谁", group_id=GID, speaker="A", scope=SCOPE_CONTEXT))
    check(res.text == direct, "adapter text 与直接 build_context 逐字节一致")
    check(res.trace.get("scope") == SCOPE_CONTEXT, "adapter trace.scope=context")
    check(set(CONTEXT_TRACE_KEYS) <= set(res.trace), "adapter trace 契约键齐全")
    check(res.trace.get("injection", {}).get("chars") == len(res.text),
          "adapter trace 注入字符数与 text 一致")
    check(isinstance(json.dumps(res.to_dict(), ensure_ascii=False), str),
          "adapter RetrieveResult.to_dict 可 JSON 序列化")
    check("full_context" in res.trace and res.trace["full_context"] != "",
          "adapter 保持 trace.full_context 行为")
    check(res.degraded is False and res.error_code == "",
          "adapter 正常路径 degraded=False / error_code 为空")


async def test_adapter_exception():
    original = retrieve.build_context

    def boom(*args, **kwargs):
        raise RuntimeError("trace 测试用异常")

    retrieve.build_context = boom
    try:
        res = await LegacyContextRetriever(
            store=Store(), recent_n=2, hit_n=2, vector_search=None,
            bot_names=["小助手"]).retrieve(RetrieveRequest(
                query="会炸", group_id=GID, scope=SCOPE_CONTEXT))
    finally:
        retrieve.build_context = original
    check(res.degraded is True, "adapter 异常：degraded=True")
    check(res.error_code == "context_retrieval_exception",
          "adapter 异常：稳定 error_code")
    check(res.text == "", "adapter 异常：文本降级为空串")
    check(set(CONTEXT_TRACE_KEYS) <= set(res.trace), "adapter 异常：trace 键齐全")
    check(res.trace.get("degraded") is True
          and res.trace.get("error_code") == "context_retrieval_exception",
          "adapter 异常：trace 记录 degraded/error_code")
    check("RuntimeError" in str(res.trace.get("error") or ""),
          "adapter 异常：trace 记录异常类型")


def main():
    test_normal_gram()
    test_zero_hits()
    test_vector_on()
    test_budget_dropped()
    test_return_shapes()
    asyncio.run(test_adapter())
    asyncio.run(test_adapter_exception())
    if BAD:
        print("[FAIL] %d/%d 项失败" % (len(BAD), len(OK) + len(BAD)))
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
