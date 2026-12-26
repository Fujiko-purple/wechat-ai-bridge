# -*- coding: utf-8 -*-
"""R1 检索规划：链上每家单独留痕；输出被 max_tokens 截断要当失败换下一家。"""
from __future__ import annotations

import asyncio
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from retrieval.legacy import kb_plan as K


def _run(fake_one, chain, cfg=None):
    """跑一次 plan_query，返回 (out, attempts, usage_rows, seen_kwargs)。"""
    rows, seen = [], []
    old = (K._chain, K._ask_one, K._record_usage)

    async def wrapped(messages, base, key, model, tmo, **kw):
        seen.append(dict(kw))
        return await fake_one(messages, base, key, model, tmo, **kw)

    try:
        K._chain = lambda _cfg: chain
        K._ask_one = wrapped
        K._record_usage = lambda model, provider, ok, error, **kw: rows.append(
            (model, provider, ok, error, kw.get("usage"), kw.get("elapsed_ms")))
        out = asyncio.run(K.plan_query("测试", [], "", cfg or {"kb_plan": True},
                                       group_id="g", speaker="s"))
    finally:
        K._chain, K._ask_one, K._record_usage = old
    return out, list(K._LAST_ATTEMPTS), rows, seen


CHAIN2 = [("u1", "k1", "m1", "第一家", 30.0), ("u2", "k2", "m2", "第二家", 40.0)]


def case_all_fail():
    print("1) 空正文 + 超时：各家单独留痕")

    async def fake_one(messages, base, key, model, tmo, **kw):
        if model == "m1":
            K._LAST_USAGE = {"prompt": 100, "completion": 20, "total": 120}
            K._LAST_FINISH_REASON = "stop"
            return ""
        K._LAST_USAGE = None
        K._LAST_FINISH_REASON = ""
        raise TimeoutError()

    out, attempts, rows, _seen = _run(fake_one, CHAIN2)
    checks = [
        (out == {"need": None, "queries": []}, "全部失败 -> need=None"),
        (len(attempts) == 2, "保留两次尝试"),
        (attempts[0]["provider"] == "第一家" and attempts[0]["error"] == "返回空正文",
         "第一家空正文单独留痕"),
        (attempts[1]["provider"] == "第二家" and attempts[1]["error"] == "TimeoutError",
         "第二家超时单独留痕"),
        (len(rows) == 2, "用量表写两行"),
        (rows[0][2] is False and rows[0][4]["total"] == 120, "空正文那家的 token 仍记账"),
        (rows[1][2] is False and rows[1][4] == {}, "超时那家标记 token 未知"),
        # 🔴 2026-11-30：用量页「用时」列 —— kbplan 是独立记账的，得自己带耗时过来
        (isinstance(rows[0][5], int) and rows[0][5] >= 0, "记账带 elapsed_ms（成功/空正文那家）"),
        (isinstance(rows[1][5], int) and rows[1][5] >= 0, "记账带 elapsed_ms（超时那家也算）"),
    ]
    return checks


def case_truncated():
    print("2) finish_reason=length：截断当失败，换下一家")
    calls = []

    async def fake_one(messages, base, key, model, tmo, **kw):
        calls.append(model)
        K._LAST_USAGE = {"prompt": 7000, "completion": kw.get("max_tokens") or 0,
                         "total": 7000 + (kw.get("max_tokens") or 0)}
        if model == "m1":
            K._LAST_FINISH_REASON = "length"        # 被截断
            return '{"need": true, "query": "影之刃'
        K._LAST_FINISH_REASON = "stop"
        return '{"need": true, "queries": ["影之刃零 发售日期"]}'

    out, attempts, rows, seen = _run(fake_one, CHAIN2)
    checks = [
        (calls == ["m1", "m2"], "截断后继续试下一家（没有直接退回原句检索）"),
        (out.get("need") is True and out.get("queries") == ["影之刃零 发售日期"],
         "第二家正常输出被采用"),
        (attempts[0]["ok"] is False and "截断" in attempts[0]["error"],
         "截断那家留痕写明被截断"),
        (attempts[1]["ok"] is True, "第二家记成功"),
        (rows[0][2] is False and rows[1][2] is True, "用量两行一失败一成功"),
        (seen and seen[0].get("max_tokens") is None,
         "默认不传 max_tokens（用模型自己的最大输出额度）"),
    ]
    return checks


def case_cfg_override():
    print("3) ai.kb_plan_max_tokens 可覆盖上限")

    async def fake_one(messages, base, key, model, tmo, **kw):
        K._LAST_USAGE = None
        K._LAST_FINISH_REASON = "stop"
        return '{"need": false, "queries": []}'

    _out, _a, _r, seen = _run(fake_one, CHAIN2[:1],
                              cfg={"kb_plan": True, "kb_plan_max_tokens": 3200})
    checks = [
        (seen and seen[0].get("max_tokens") == 3200, "配置值透传到请求 max_tokens"),
        (K.max_tokens_of({"kb_plan_max_tokens": 50}) is None,
         "配置过小（<200）回落到不传"),
        (K.max_tokens_of({}) is None, "默认 max_tokens_of 返回 None（不传）"),
    ]
    return checks


def main():
    checks = case_all_fail() + case_truncated() + case_cfg_override()
    bad = [name for cond, name in checks if not cond]
    for cond, name in checks:
        print("  [%s] %s" % ("OK" if cond else "FAIL", name))
    if bad:
        print("[FAIL] %d/%d 项失败" % (len(bad), len(checks)))
        return 1
    print("[OK] 共 %d 项检查通过" % len(checks))
    return 0


if __name__ == "__main__":
    sys.exit(main())
