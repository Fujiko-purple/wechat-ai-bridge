# -*- coding: utf-8 -*-

import json

DEFAULT_SECONDS = 180.0
MIN_SECONDS = 0.0          # 0 = 关闭自动带图
MAX_SECONDS = 3600.0       # 一小时；再长就等于「永远带」，没必要

# 最多带几张（2026-12-06 用户：「最大数量好像写死在代码里面 是 3 张 多的就不能一起带过去了」）。
# 口径同上：kv["img_window"].max_count（网页可调）> img.keep > 3；**每轮现读**。
# 上限 10 张：再多也不该一次性塞给模型（又贵又容易答非所问）。
DEFAULT_KEEP = 3
MIN_KEEP = 1
MAX_KEEP = 10


def img_window_seconds(cfg, store) -> float:
    """返回时间窗（秒）。cfg=behavior 段；store 有 kv_get 就用网页设置覆盖；None 也能工作。"""
    cfg = cfg or {}
    try:
        val = float(cfg.get("image_asker_window_seconds", DEFAULT_SECONDS))
    except (TypeError, ValueError):
        val = DEFAULT_SECONDS
    if store is not None:
        try:
            raw = store.kv_get("img_window")
            d = json.loads(raw) if isinstance(raw, str) and raw.strip() else None
            if isinstance(d, dict) and d.get("asker_seconds") is not None:
                val = float(d.get("asker_seconds"))
        except Exception:                                        # noqa: BLE001 - 脏 kv 不影响回复
            pass
    return max(MIN_SECONDS, min(float(val), MAX_SECONDS))


def img_max_count(cfg, store) -> int:
    """最多带几张「提问人自己刚发的图」。cfg=config.yaml 的 img 段；store 有 kv_get 就用网页设置覆盖。

    与 img_window_seconds 读**同一个 kv 键**（img_window 里两个字段：asker_seconds / max_count），
    所以两个设置必须合并写、不能互相覆盖（见 admin/routers/prompts.py 的 PUT）。
    """
    cfg = cfg or {}
    try:
        val = int(cfg.get("keep", DEFAULT_KEEP) or DEFAULT_KEEP)
    except (TypeError, ValueError):
        val = DEFAULT_KEEP
    if store is not None:
        try:
            raw = store.kv_get("img_window")
            d = json.loads(raw) if isinstance(raw, str) and raw.strip() else None
            if isinstance(d, dict) and d.get("max_count") is not None:
                val = int(d.get("max_count"))
        except Exception:                                    # noqa: BLE001 - 脏 kv 不影响回复
            pass
    return max(MIN_KEEP, min(int(val), MAX_KEEP))
