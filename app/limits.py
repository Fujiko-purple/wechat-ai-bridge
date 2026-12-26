# -*- coding: utf-8 -*-

from __future__ import annotations

import collections
import time

__all__ = ["AccountLimits"]


class AccountLimits:
    """一个账号的限频状态（每分钟 / 每小时 / 每天窗口 + 每个说话人的冷却时刻）。

    · `rate_ok()` 与迁移前 bot.rate_ok() 的同一条判定顺序、同一句日志；
    · `mark_sent()` 与迁移前 bot.mark_sent() 完全一致（三个窗口一起 +1）；
    · `cooling_left()` 与迁移前 bot._cooling_left() 完全一致；
    · `reset()` 只清计数（给测试/人工重置用，热切走"新建对象"，不用它继承）。
    """

    def __init__(self):
        self.user_last: dict[str, float] = {}
        self.sent_min: collections.deque = collections.deque()
        self.sent_hour: collections.deque = collections.deque()
        self.sent_day: collections.deque = collections.deque()

    # ---------- 判定 ----------
    def rate_ok(self, bh=None, *, logger=None, now=None) -> bool:
        """账号级限频判定（跨群共享）。bh = behavior 段（缺省空字典 = 不限制）。"""
        bh = bh if isinstance(bh, dict) else {}
        now = time.time() if now is None else float(now)
        for q, window in ((self.sent_min, 60), (self.sent_hour, 3600),
                          (self.sent_day, 86400)):
            while q and now - q[0] > window:
                q.popleft()
        # ⚠️ 与迁移前一致：配置缺项 -> KeyError（配置坏就该炸），不做静默兜底
        limits = (
            ("分钟", self.sent_min, 60, bh["max_replies_per_minute"]),
            ("小时", self.sent_hour, 3600, bh["max_replies_per_hour"]),
            ("天", self.sent_day, 86400, bh["max_replies_per_day"]),
        )
        for label, q, window, lim in limits:
            if len(q) >= lim:
                if logger is not None:
                    logger.warning("触发限频：%s内已回 %d/%s 条，还需等 %.0f 秒",
                                   label, len(q), lim, window - (now - q[0]))
                return False
        return True

    def mark_sent(self, speaker: str = "", *, now=None) -> float:
        """记一次成功发送：三个窗口 +1，并记下说话人的冷却时刻。返回该时刻。"""
        now = time.time() if now is None else float(now)
        self.sent_min.append(now)
        self.sent_hour.append(now)
        self.sent_day.append(now)
        if speaker:
            self.user_last[speaker] = now
        return now

    def cooling_left(self, speaker: str, cooldown: float, *, now=None) -> float:
        """冷却还剩几秒（<=0 = 可以回）。与迁移前 _cooling_left 同口径。"""
        try:
            cd = float(cooldown)
        except (TypeError, ValueError):
            cd = 0.0
        if cd <= 0:
            return 0.0
        last = self.user_last.get(speaker, 0.0)
        if not last:
            return 0.0
        now = time.time() if now is None else float(now)
        return cd - (now - last)

    # ---------- 维护 ----------
    def reset(self) -> None:
        """清空全部计数（测试/人工重置；热切换号不用它 —— 新运行时本来就是新对象）。"""
        self.user_last.clear()
        self.sent_min.clear()
        self.sent_hour.clear()
        self.sent_day.clear()

    def snapshot(self) -> dict:
        """只读快照（排障 / describe 用；不触发清理）。"""
        return {
            "user_last": len(self.user_last),
            "sent_min": len(self.sent_min),
            "sent_hour": len(self.sent_hour),
            "sent_day": len(self.sent_day),
        }

    def describe(self) -> dict:
        return self.snapshot()
