# -*- coding: utf-8 -*-
"""一轮对话的准入闸门（chat/turn_gate.py）。

从 app/bot.py 的 _gate_turn 抽出：夜间静默 / 冷却 / 限频 / 账号失效 / 随机装死。
模块只依赖注入的回调；不读 bot 的 BH、st 或全局时钟。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Awaitable, Callable


@dataclass(frozen=True)
class TurnGateDeps:
    """准入闸门的显式依赖（由 app 装配层提供）。"""

    quiet_hours: Callable[[], bool]
    user_cooling: Callable[[str], bool]
    rate_ok: Callable[[], bool]
    account_ok: Callable[[], Awaitable[bool]]
    skip_probability: float
    rng: Callable[[], float]
    pending_after_cooldown: bool
    stash_pending: Callable[[str, dict, object, str], None]
    logger: logging.Logger


async def should_skip_turn(*, speaker: str, msg: dict, raw_msg: object,
                           question: str, trigger: str = "",
                           deps: TurnGateDeps) -> bool:

    if deps.quiet_hours():
        deps.logger.info("夜间静默，不回")
        return True
    if not trigger and deps.user_cooling(speaker):
        # 只有非触发消息才受冷却影响（触发消息要严格按顺序回，见上面 docstring）
        if deps.pending_after_cooldown:
            deps.stash_pending(speaker, msg, raw_msg, question)
        return True
    if not deps.rate_ok():
        return True
    if not await deps.account_ok():
        return True
    if deps.rng() < deps.skip_probability:
        deps.logger.info("本次随机装死（模拟真人）")
        return True
    return False
