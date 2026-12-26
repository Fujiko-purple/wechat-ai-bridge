# -*- coding: utf-8 -*-
"""流式响应累加 / 假响应拼装 / 空响应预算判断（2026-10-19 从 llm/brain.py 抽出）。

整块纯函数（只依赖 chunk/resp 的形状与 _EmptyResponse），没有模块级可变状态；
brain.py 保留同名 import，内部与外部行为逐字不变。
"""
from __future__ import annotations

from types import SimpleNamespace

from llm.support.errors import _EmptyResponse

# 🔴 task-130：空响应重试时**预算放大的上限**。


#      但被吃满一次就是真金白银）。
_MAX_RETRY_BUDGET = 30000


def _empty_needs_budget(e: BaseException) -> bool:
    """这次空响应是不是**被预算截断**的（finish_reason=length）？

    ⭐ 只有这种才值得「加预算重试」—— 模型确实在生成、只是思考把额度吃光了。
    finish=stop 却空 = 模型真没吐，加预算没用 -> 别浪费那一次。
    """
    if not isinstance(e, _EmptyResponse):
        return False
    resp = getattr(e, "resp", None)
    try:
        return str(getattr(resp.choices[0], "finish_reason", "") or "") == "length"
    except Exception:                                    # noqa: BLE001
        # 兜底：诊断串里写着 finish=length 也算（没有 resp 时）
        return "finish=length" in str(getattr(e, "diag", "") or "")


def _absorb_chunk(acc: dict, chunk) -> None:

    acc["chunks"] += 1
    acc["last"] = chunk
    u = getattr(chunk, "usage", None)
    if u is not None:
        acc["usage"] = u                    # 带 usage 的那块通常 choices 是空的
    choices = getattr(chunk, "choices", None) or []
    if not choices:
        return
    ch = choices[0]
    fr = getattr(ch, "finish_reason", None)
    if fr:
        acc["finish"] = fr
    d = getattr(ch, "delta", None)
    if d is None:
        return
    c = getattr(d, "content", None)
    if c:
        acc["content"].append(c)
    r = getattr(d, "reasoning_content", None) or getattr(d, "reasoning", None)
    if r:
        acc["reason"].append(r)
    for frag in (getattr(d, "tool_calls", None) or []):
        idx = int(getattr(frag, "index", 0) or 0)
        slot = acc["tools"].setdefault(idx, {"id": "", "name": "", "args": []})
        fid = getattr(frag, "id", None)
        if fid:
            slot["id"] = fid
        fn = getattr(frag, "function", None)
        if fn is None:
            continue
        nm = getattr(fn, "name", None)
        if nm:
            slot["name"] = nm
        a = getattr(fn, "arguments", None)
        if a:
            slot["args"].append(a)


def _fake_resp(acc: dict, meta: dict | None = None):
    r"""把流式累加结果拼成**和非流式一样的假 resp**。

    这是压风险的关键设计：下游（工具循环 / _record_usage / _empty_diag / reply）
    **一行都不用改**，因为形状完全一致：
      resp.choices[0].message.content / .tool_calls / .reasoning_content
      resp.choices[0].finish_reason
      resp.usage（拿不到就是 None -> 记账标「未知」）

    · content 空 -> None（和 openai SDK 一致，判「空响应」的逻辑才认得出）
    · tool_calls 按 index 拼 id/name/arguments
    """
    tools = []
    for idx in sorted(acc["tools"]):
        s = acc["tools"][idx]
        tools.append(SimpleNamespace(
            id=s["id"] or f"call_{idx}", type="function",
            function=SimpleNamespace(name=s["name"], arguments="".join(s["args"]))))
    text = "".join(acc["content"])
    msg = SimpleNamespace(role="assistant", content=text or None,
                          tool_calls=tools or None,
                          reasoning_content=("".join(acc["reason"]) or None))
    choice = SimpleNamespace(index=0, message=msg, finish_reason=acc["finish"] or "stop")
    resp = SimpleNamespace(choices=[choice], usage=acc["usage"], model="")
    resp._stream_meta = dict(meta or {})
    resp._last_chunk = acc["last"]          # 空响应诊断要记"最后一个 chunk 的结构"
    return resp
