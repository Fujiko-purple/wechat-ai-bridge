# -*- coding: utf-8 -*-
"""feature：掷骰子（**示范接缝用的最小功能**，2026-10-01）。

它刻意做得很小，但把接缝的形状演示全了：
    · parse 是纯函数（commands.py），闲聊不误判
    · handle 只碰注入进来的 ctx（send / log / rng），不 import 项目任何模块
    · 返回 Reply(text=...) -> 自己组织语言、0 token（要 AI 说话就返回 Reply(hint=...)）
    · 随机源走 ctx.rng（测试注入固定值 -> 结果可复现）
"""
from __future__ import annotations

import random
from typing import Any, Optional

from games.contract import Reply
from games.dice import commands


class DiceFeature:
    name = "dice"

    def parse(self, text: str) -> Optional[dict]:
        return commands.parse(text)

    async def handle(self, ctx: Any, cmd: dict) -> Optional[Reply]:
        n, faces = int(cmd["n"]), int(cmd["faces"])
        rng = ctx.rng or random
        rolls = [rng.randint(1, faces) for _ in range(n)]
        total = sum(rolls)

        if n == 1:
            body = "%d（d%d）" % (total, faces)
            if faces == 20 and total == 20:
                body += " —— 大成功！"
            elif faces == 20 and total == 1:
                body += " —— 大失败…"
        else:
            body = "%d = %s（%dd%d）" % (total, " + ".join(str(x) for x in rolls), n, faces)

        ctx.log.info("[%s] 🎲 %s -> %s", ctx.label, cmd.get("raw"), body)
        return Reply(text="🎲 " + body)


FEATURE = DiceFeature()
