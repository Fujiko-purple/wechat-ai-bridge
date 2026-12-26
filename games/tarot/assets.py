# -*- coding: utf-8 -*-
r"""塔罗牌面：英文牌名 -> assets/tarot/<slug>[_reversed].jpg 的映射（2026-10-04）。

⚠️ **只用标准库** —— features/** 的边界守卫（test_features_seam.py 的 A 段）只放行
   标准库 + features.*；PIL 这类第三方库在 feature 里**不许 import**。
   所以**逆位不是运行时旋转**，而是构建期就预生成好（见 tools/build_tarot_assets.py）：
   抽到逆位 -> 直接发 <slug>_reversed.jpg，运行时零开销、零失败模式。

牌面来源：Wikimedia Commons 的 Rider-Waite-Smith（1909/1910，作者 Pamela Colman Smith
1951 年逝世 -> 公有领域），逐张来源与许可见 assets/tarot/SOURCES.md。
"""
from __future__ import annotations

import re
from pathlib import Path
from legacy_paths import LEGACY_ROOT

#: 牌面目录（相对本包定位，跟项目根在哪无关）
CARD_DIR = LEGACY_ROOT / "assets" / "tarot"


def slug(en: str) -> str:
    """英文牌名 -> 文件名主体（The Fool -> the_fool；Wheel of Fortune -> wheel_of_fortune）。

    ⚠️ **构建脚本与运行时共用这一份**（tools/build_tarot_assets.py import 它）——
       两边各写一份的话，改名那天图片就对不上了。
    """
    return re.sub(r"[^a-z0-9]+", "_", str(en or "").lower()).strip("_")


def image_for(card: dict) -> str:
    """抽到的那张牌 -> 牌面图片的**绝对路径**（正位/逆位各一份文件）。

    找不到文件时返回 空串：调用方据此**只发文字**，绝不允许因为缺图把解读也弄丢。
    """
    card = card or {}
    s = slug(card.get("en", ""))
    if not s:
        return ""
    name = f"{s}_reversed.jpg" if card.get("reversed") else f"{s}.jpg"
    p = CARD_DIR / name
    try:
        return str(p) if p.is_file() else ""
    except OSError:                                     # 目录不可读等 -> 当作没有图
        return ""
