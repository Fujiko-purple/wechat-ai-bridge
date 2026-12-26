# -*- coding: utf-8 -*-
"""模型级熔断器（2026-10-25 从 llm/brain.py 下沉）。

键是 (base_url, model)，不是只按厂商：某个模型坏了，同家另一个模型往往还是好的。
语义：连续 N 次真失败 -> 熔断 cooldown 秒；冷却结束半开一次；半开再失败 -> 冷却翻倍，封顶。
纯状态机，不依赖 Brain：配置/时钟/日志都显式传入，方便单测。
"""
import time

from llm.support.errors import error_record


class Breaker:
    def __init__(self, cfg, *, log, clock=time.monotonic):
        cfg = cfg or {}
        self.log = log
        self.clock = clock
        self.use = bool(cfg.get("use_breaker", True))
        self.skip = bool(cfg.get("breaker_skip", True))
        self.fails_trigger = max(1, int(cfg.get("breaker_fails", 2) or 2))
        try:
            self.cooldown = float(cfg.get("breaker_cooldown", 60) or 60)
        except (TypeError, ValueError):
            self.cooldown = 60.0
        try:
            self.cooldown_max = float(cfg.get("breaker_cooldown_max", 300) or 300)
        except (TypeError, ValueError):
            self.cooldown_max = 300.0
        # (base_url, model) -> {fails, open_until, cooldown, half_open}
        self._state = {}

    @staticmethod
    def key(prov: dict) -> tuple:
        return (str((prov or {}).get("base_url") or ""), str((prov or {}).get("model") or ""))

    def open(self, prov: dict) -> bool:
        """当前是否在冷却期；冷却结束 -> 半开一次。"""
        if not self.use:
            return False
        st = self._state.get(self.key(prov))
        if not st or not st.get("open_until"):
            return False
        if st["open_until"] > self.clock():
            return True
        st["open_until"] = 0.0
        st["half_open"] = True
        self.log.info(f"♻️ 服务商「{prov.get('name')}」/ {prov.get('model')} 冷却结束，再试一次")
        return False

    def fail(self, prov: dict, err: BaseException | None = None) -> None:
        """记一次真失败（超时/连不上/5xx/429/空响应/400 都算）。"""
        if not self.use:
            return
        key = self.key(prov)
        st = self._state.setdefault(key, {"fails": 0, "open_until": 0.0, "cooldown": self.cooldown})
        st["fails"] = int(st.get("fails") or 0) + 1
        if st.get("half_open") or st["fails"] >= self.fails_trigger:
            cd = min(float(st.get("cooldown") or self.cooldown), self.cooldown_max)
            st["open_until"] = self.clock() + cd
            st["cooldown"] = min(cd * 2, self.cooldown_max)
            st["fails"] = 0
            st["half_open"] = False
            why = f"（{error_record(err, log=True)}）" if err is not None else ""
            self.log.warning(f"⚡ 服务商「{prov.get('name')}」/ {prov.get('model')} 已熔断"
                             f"（连续 {self.fails_trigger} 次失败{why}），冷却 {cd:.0f} 秒内跳过")

    def ok(self, prov: dict) -> None:
        """成功 -> 计数清零（半开试成功就恢复）。"""
        st = self._state.pop(self.key(prov), None)
        if st and (st.get("fails") or st.get("open_until")):
            self.log.info(f"♻️ 服务商「{prov.get('name')}」/ {prov.get('model')} 已恢复正常")

    def state(self) -> list[dict]:
        """当前熔断状态（网页/排障用）。"""
        now = self.clock()
        out = []
        for (base, model), st in self._state.items():
            out.append({"base_url": base, "model": model,
                        "fails": int(st.get("fails") or 0),
                        "open_for": round(max(0.0, float(st.get("open_until") or 0) - now), 1),
                        "cooldown": st.get("cooldown")})
        return out
