# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import functools

#: per-群锁（模块级 · 按 gid 一把 · 有界：群数量级是常量 · 刻意不清理，同 _roll_lock）
_LOCKS: dict = {}


def lock_for(gid: str):
    """按群返回一把 asyncio.Lock（不用 store._lock：那是全局 RLock，会把网页一起卡住）。"""
    lk = _LOCKS.get(gid)
    if lk is None:
        lk = _LOCKS[gid] = asyncio.Lock()
    return lk


def gid_of(args: tuple, kwargs: dict, states) -> str:
    """从 handle() 的入参解析群 ID（和 handle 内部同一口径：sessionId 优先，REST 用 gid_hint）。

    拿不到 / 不在配置里的群 -> 空串（调用方**不加锁直接放行**：handle 自己会 return）。
    """
    raw = (args[0] if args else kwargs.get("raw_msg")) or {}
    gid = str(raw.get("sessionId") or "") if isinstance(raw, dict) else ""
    if not gid:
        gid = str(kwargs.get("gid_hint") or (args[1] if len(args) > 1 else "") or "")
    try:
        return gid if gid in states else ""
    except Exception:                                          # noqa: BLE001
        return ""


def serialized(states_getter):
    """装饰器：按群串行执行（states 用 getter 懒取，避免 bot 与模块循环 import）。

    用法：@serialized(lambda: STATES) + async def handle(...)。
    """
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            gid = gid_of(args, kwargs, states_getter())
            if not gid:
                return await fn(*args, **kwargs)
            async with lock_for(gid):
                return await fn(*args, **kwargs)
        return wrapper
    return deco
