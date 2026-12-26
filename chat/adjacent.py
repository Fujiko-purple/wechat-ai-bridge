# -*- coding: utf-8 -*-
"""紧邻上文挑选纯函数（2026-10-25 从 app/bot.py 下沉）。

从「提问人自己刚发的长消息」里挑出会被检索截断的几条，完整带给模型。
纯函数：is_asker 由调用方注入，不依赖 bot 的模块级全局。
"""
import time


def pick_adjacent_full_text(msgs, *, is_asker, asker: str = '', asker_wxid: str = '',
                            names: dict | None = None, now: float | None = None,
                            keep: int = 2, window: float = 300.0,
                            min_chars: int = 300, lookback: int = 6,
                            question: str = '') -> list[dict]:
    """挑出「紧邻上文」—— 提问人自己刚发的长消息，交给检索完整带上（不截断）。

    规则（宁可少带，也别改坏普通情况）：
      ① 只带提问人自己发的（is_asker）
      ② 只带会被截断的长消息（len >= min_chars）
      ③ 时间窗 + 只往回看几条（允许别人插一两句）
      ④ 最多 keep 条；再长由 retrieve 的 _KEEP_FULL_MAX 兜底
    """
    keep = max(1, int(keep))
    window = float(window)
    min_chars = int(min_chars)
    lookback = max(1, int(lookback))
    now = time.time() if now is None else float(now)
    q = str(question or '').strip()
    picked: list[dict] = []
    seen = 0
    for m in reversed(list(msgs or [])):
        if not isinstance(m, dict):
            continue
        seen += 1
        if seen > lookback + 1:                 # 再往前就不是刚才那句了
            break
        body = str(m.get('content') or '')
        if q and body.strip() == q:
            continue                            # 当前这一问本身
        if m.get('is_own'):
            continue                            # 机器人自己发的不用带
        if not is_asker(str(m.get('sender') or ''), asker, asker_wxid, names or {}):
            continue                            # 只带提问人自己发的
        try:
            ts = float(m.get('ts') or 0)
        except (TypeError, ValueError):
            ts = 0.0
        if window > 0 and ts > 0 and (now - ts) > window:
            continue                            # 超出时间窗
        if len(body) < min_chars:
            continue                            # 短消息本来不会截断 -> 不带
        picked.append(m)
        if len(picked) >= keep:
            break
    picked.reverse()                            # 按时间顺序（prompt 里也是这个顺序）
    return picked
