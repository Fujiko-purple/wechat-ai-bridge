# -*- coding: utf-8 -*-
"""压缩水位（trigger / keep）的唯一解析口径（2026-10-25 下沉）。

历史原因：bot.py 与 llm/brain.py 各写了一份一模一样的 _summary_window：
kv['summary_window']（网页可调）> behavior 配置 > 48/28。
两份各读各的，任何一边改默认值/钳制规则都会漂移 —— 这是典型的「状态两个源」。
现在只留这一份；bot 与 Brain 都从这里取。

⚠️ 纯函数：只读传入的 cfg / store，不 import app / llm，不产生全局副作用。
"""
import json


def summary_window(cfg, store) -> tuple[int, int]:
    """返回 (trigger, keep)。

    - cfg: behavior 配置字典（summary_trigger_messages / summary_keep_messages）
    - store: 有 kv_get 就用网页设置覆盖；None 也能工作
    - 钳制：trigger >= 4；keep 在 2 ~ trigger-2（必须给增长留空隙）
    """
    cfg = cfg or {}
    # 不用 `or 48`：0 是调用方显式给的值（虽然会被下面的钳制抬到 4），
    # 保持与旧 bot._summary_window 一致；非法类型继续抛错，避免静默吞配置错误。
    trig = int(cfg.get("summary_trigger_messages", 48))
    keep = int(cfg.get("summary_keep_messages", 28))
    if store is not None:
        try:
            raw = store.kv_get("summary_window")
            d = json.loads(raw) if isinstance(raw, str) and raw.strip() else None
            if isinstance(d, dict):
                trig = int(d.get("trigger") or trig)
                keep = int(d.get("keep") or keep)
        except Exception:                                        # noqa: BLE001
            pass
    return max(4, trig), max(2, min(keep, trig - 2))
