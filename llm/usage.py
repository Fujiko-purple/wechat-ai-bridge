# -*- coding: utf-8 -*-
"""token 用量记账（llm/usage.py）。

从 Brain._record_usage 抽出：失败调用也要记（token 真花了）；没有 usage 时
tokens_known=False，绝不把未知记成 0；记账失败绝不能影响主流程。
"""
from __future__ import annotations

import logging
from typing import Any, Callable

log = logging.getLogger("bot")


def record_usage(store: Any, *, model: str, kind: str, resp: Any,
                 group_id: str = "", speaker: str = "", provider: str = "",
                 ok: bool = True, error: str = "", request_id: str = "",
                 elapsed_ms: int | None = None,
                 current_request_id: Callable[[], str] | None = None,
                 logger: logging.Logger = log) -> None:
    """记一次 token 用量；任何异常只 warning，不向调用方抛。

    elapsed_ms = **这次调用从发出到收完用了多久**（2026-11-30 用户要：用量明细里能看
    "这次卡了多久"）。成功路径的记账由调用方做（provider_loop 不重复记），所以耗时
    挂在那份响应对象上（`_bot_elapsed_ms`）跟着 resp 过来；显式传的正数优先。
    """
    if store is None:
        return
    try:
        u = getattr(resp, "usage", None) if resp is not None else None
        pt = int(getattr(u, "prompt_tokens", 0) or 0) if u is not None else 0
        ct = int(getattr(u, "completion_tokens", 0) or 0) if u is not None else 0
        tt = int(getattr(u, "total_tokens", 0) or 0) if u is not None else 0
        rid = request_id or (current_request_id() if current_request_id else "")
        if elapsed_ms is None and resp is not None:
            elapsed_ms = getattr(resp, "_bot_elapsed_ms", None)
        kw = dict(total_tokens=tt or None, group_id=group_id, speaker=speaker,
                  provider=str(provider or ""), ok=bool(ok), error=str(error or ""),
                  tokens_known=(u is not None), request_id=rid)
        try:
            store.usage_add(model, kind, pt, ct, elapsed_ms=elapsed_ms, **kw)
        except TypeError:
            # 老 store / 测试桩没有 elapsed_ms 参数 -> 去掉它再记一次。
            # **绝不能因为多一个字段就把这笔记账丢掉**（那正是"漏账"）。
            store.usage_add(model, kind, pt, ct, **kw)
    except Exception as e:                                        # noqa: BLE001
        logger.warning("记录 token 用量失败（不影响回复）：%s", e)
