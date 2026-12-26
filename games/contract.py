# -*- coding: utf-8 -*-
"""features 接缝的**契约**（2026-10-01）。

这里只有两个 dataclass，**只 import 标准库** —— 因为它要被所有 feature 引用。

⚠️ 纪律（test_features_seam.py 的边界守卫会扫 AST）：
   features/** 只许 import 标准库 + features.contract / features.registry + 同级 features 模块。
   这条不是洁癖：正因为 feature 拿不到 bot 的全局，它才能被单独测试、被整块删除。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable


@dataclass
class FeatureCtx:

    store: Any
    send: Callable[[str], Awaitable[None]]
    cfg: dict
    log: Any
    gid: str
    speaker: str
    label: str
    brain: Any = None
    rng: Any = None
    kv: Any = None
    lock: Any = None
    now: float = 0.0


@dataclass
class Reply:

    text: str = ""
    hint: str = ""
    image: str = ""
    image_note: str = ""      # image 的说明（发图记历史用；见类文档）
