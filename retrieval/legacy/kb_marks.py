# -*- coding: utf-8 -*-
"""给候选行挂「分数下限」要用的两个信号（2026-10-04）。

为什么单独一个模块：store.kb_search_hybrid 已经 2800+ 行、**体积棘轮**盯着（存量超标文件不许变大），
而这段逻辑与「检索」本身无关 —— 只是把两个信号挂上去，给 kb_plan.filter_by_min_cos 用：
  · _cos   = 这条在向量腿里的余弦（0~1 有绝对意义，阈值就卡它）；
  · _exact = 命中「精确匹配锁定」（整串 query 出现在 title/content/tags，或 ≥2 词落在 title/tags）
             —— 精确词（串题 / 蓝星遥）享受阈值豁免，不然会被误杀。
⚠️ 私有字段（下划线开头）：渲染 prompt 只看 content/title/tags，记录的 kb_hits 是显式挑字段的
   -> 两个字段都不会漏进模型输入、也不会进 prompt 记录。
"""
from __future__ import annotations


def attach(rows: list, vec_hits, lock_ids) -> list:
    """原地挂标记后返回这些行（拿不到余弦的就不挂 -> 那种条目不会被阈值砍）。"""
    cos_of: dict = {}
    try:
        for h in (vec_hits or []):
            uid = str(h.get("uid") or "")
            if uid.startswith("kb:"):
                cos_of[uid[3:]] = float(h.get("score") or 0.0)
    except Exception:                                          # noqa: BLE001
        cos_of = {}
    out = list(rows or [])
    for r in out:
        rid = str(r.get("id"))
        if rid in cos_of:
            r["_cos"] = cos_of[rid]
        if r.get("id") in lock_ids:
            r["_exact"] = True
    return out
