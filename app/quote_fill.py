# -*- coding: utf-8 -*-

from __future__ import annotations

import logging
import re

log = logging.getLogger("quote_fill")


_WINDOW = 90
#: 拉多少条 REST 消息来找配对（引用那张图本身可能要更大窗口，那是 quoted_image 的事）
_LIMIT = 12

_FIELDS = ("content", "rawContent", "parsedContent", "quote", "localType", "localId",
           "createTime", "isSend", "serverId")


def _visible_text(content: str) -> str:
    """去掉 @提及 之后的可见正文："@小助手" -> ""；"@小助手 看图" -> "看图"。"""
    return re.sub(r"@[^\s@]{1,24}", "", str(content or "")).strip()


def needed(raw: dict) -> bool:
    """要不要补：只补「SSE 事件 + 没有引用信息 + 去掉 @ 后没正文」这一种。"""
    if not isinstance(raw, dict) or raw.get("event") != "message.new":
        return False
    if raw.get("quote") or raw.get("rawContent"):
        return False                            # 已经有引用信息（轮询那份）-> 不动
    return not _visible_text(raw.get("content") or "")


async def filled(raw: dict, wf) -> dict:
    """需要就返回**补全后的** raw；任何异常都**原样返回**（底线：不许把消息搞丢）。"""
    try:
        if not needed(raw):
            return raw
        gid = str(raw.get("sessionId") or "")
        if not gid:
            return raw
        data = await wf.messages(gid, limit=_LIMIT)
        items = data.get("messages") if isinstance(data, dict) else data
        if not isinstance(items, list) or not items:
            return raw
        want = int(raw.get("timestamp") or 0)
        best, best_gap = None, None
        for it in items:
            if not isinstance(it, dict) or not (it.get("quote") or it.get("rawContent")):
                continue                        # 只要**带引用信息**的那份
            try:
                gap = abs(int(it.get("createTime") or 0) - want)
            except (TypeError, ValueError):
                continue
            if gap > _WINDOW:
                continue
            if best_gap is None or gap < best_gap:
                best, best_gap = it, gap
        if not best:
            log.info("SSE 副本没有可见正文，但 WeFlow 最近 %d 条里没有带引用的配对（群 %s）",
                     _LIMIT, gid)
            return raw
        out = dict(raw)
        for k in _FIELDS:
            v = best.get(k)
            if v not in (None, "", [], {}):
                out[k] = v
        log.info("📎 SSE 副本缺引用信息 -> 已用轮询副本补全（时间差 %ss）：%r",
                 best_gap, str(out.get("content") or "")[:40])
        return out
    except Exception as e:                                     # noqa: BLE001
        log.warning("补全 SSE 副本失败（按原样处理，不影响其它逻辑）：%s", e)
        return raw
