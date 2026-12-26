# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from chat.segments import send_delays, split_reply_parts, with_mention


@dataclass(frozen=True)
class TurnSendDeps:
    cfg: dict
    reply_with_at: bool
    send_text: Callable[[str], Awaitable[bool]]
    usage_store: Any
    logger: logging.Logger
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    rng: Any = random


@dataclass(frozen=True)
class SendTextResult:
    sent_ok: bool
    parts: list


async def send_text_parts(*, label: str, group_id: str, speaker: str, reply: str,
                          deps: TurnSendDeps) -> SendTextResult:
    """按空行拆段并逐条发送；返回是否成功和实际分段。"""
    try:
        _max_parts = int(deps.cfg.get("reply_max_parts", 20))
    except (TypeError, ValueError):
        _max_parts = 20
    parts, _before = split_reply_parts(reply, _max_parts)
    if _before > len(parts):
        deps.logger.info(f"[{label}] 分段 {_before} 段超过安全阀 {_max_parts} -> "
                         f"均匀合并成 {len(parts)} 条（不挤成一条巨块）")

    sent_ok = True
    _budget = float(deps.cfg.get("reply_burst_total_cap", 15.0))
    delays, _squeezed = send_delays(
        parts,
        delay_min=deps.cfg["reply_delay_min"], delay_max=deps.cfg["reply_delay_max"],
        cps=deps.cfg.get("reply_typing_cps", 9.0), cap=deps.cfg.get("reply_delay_cap", 6.0),
        burst_total_cap=_budget, rng=deps.rng)
    if _squeezed:
        deps.logger.info(f"[{label}] 共 {len(parts)} 条 -> 压缩连发间隔"
                         f"（总等待控制在 {_budget:.0f} 秒内，第一条仍等 {delays[0]:.1f}s）")
    for i, part in enumerate(parts):
        if i == 0:
            part = with_mention(part, speaker, deps.reply_with_at)
        delay = delays[i]
        _mt = {"等待": "%.1fs" % delay}
        if len(parts) > 1:
            _mt["序"] = "%d/%d" % (i + 1, len(parts))
        deps.logger.info(f"[{label}] 等待 {delay:.1f}s 后发送"
                         + (f"（第 {i+1}/{len(parts)} 条）" if len(parts) > 1 else ""),
                         extra={"metrics": _mt})
        await deps.sleep(delay)
        sent_ok = await deps.send_text(part)
        if not sent_ok:
            deps.logger.warning(f"[{label}] 第 {i+1}/{len(parts)} 条发送失败 -> 1 秒后重试一次")
            await deps.sleep(1.0)
            sent_ok = await deps.send_text(part)
        if not sent_ok:
            deps.logger.error(f"[{label}] 🚨 回复没能发出去（第 {i+1}/{len(parts)} 条 / {len(part)} 字）"
                              f"—— 用户 @ 了但收不到，已记入用量明细")
            if deps.usage_store is not None:
                try:
                    deps.usage_store.usage_add(
                        "", "send_fail", 0, 0, group_id=group_id, speaker=speaker,
                        provider="", ok=False,
                        error=f"发送失败（第 {i+1}/{len(parts)} 条）：{part[:80]}",
                        tokens_known=False)
                except Exception as e:                             # noqa: BLE001
                    deps.logger.warning(f"把发送失败记进用量时出错（不影响主流程）：{e}")
            deps.logger.warning(f"[{label}] 第 {i+1} 条发送失败，后面的不发了")
            break
    return SendTextResult(sent_ok=sent_ok, parts=parts)
