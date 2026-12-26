# -*- coding: utf-8 -*-

from __future__ import annotations

import json

#: ① 层：群里最近的聊天（背景）——「不一定要回应，只是让你知道上下文」
DEFAULT_RECENT_N = 40
#: ② 层：与问题相关的历史命中
DEFAULT_HIT_N = 12

RECENT_MIN, RECENT_MAX = 5, 500
HIT_MIN, HIT_MAX = 1, 100


def retrieval_window(cfg, store) -> tuple[int, int]:
    """返回 (recent_n, hit_n)。

    · cfg: config.yaml 的 retrieval 段（recent_n / hit_n）
    · store: 有 kv_get 就用网页设置（kv['retrieval_window']）覆盖；None 也能工作
    · 钳制：recent_n 5~500、hit_n 1~100（前端也校验，这里再兜一层）
    """
    cfg = cfg or {}
    try:
        recent = int(cfg.get("recent_n", DEFAULT_RECENT_N))
    except (TypeError, ValueError):
        recent = DEFAULT_RECENT_N
    try:
        hit = int(cfg.get("hit_n", DEFAULT_HIT_N))
    except (TypeError, ValueError):
        hit = DEFAULT_HIT_N
    if store is not None:
        try:
            raw = store.kv_get("retrieval_window")
            d = json.loads(raw) if isinstance(raw, str) and raw.strip() else None
            if isinstance(d, dict):
                recent = int(d.get("recent_n") or recent)
                hit = int(d.get("hit_n") or hit)
        except Exception:                                        # noqa: BLE001
            pass
    return (max(RECENT_MIN, min(recent, RECENT_MAX)),
            max(HIT_MIN, min(hit, HIT_MAX)))
