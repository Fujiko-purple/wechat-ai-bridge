# -*- coding: utf-8 -*-
"""feature 注册表：**只做发现，不建依赖**（2026-10-01）。

⚠️ 这里**不许** import 任何 feature 模块 —— 全靠 importlib 按名字加载，
   这样一个 feature 炸了只影响它自己（load 永不抛）。
"""
from __future__ import annotations

import importlib
from typing import Any, List

# 新增一个 feature = 往这个元组加一行（模块名，位于 features/ 下）。
#   ⚠️ **不要把语义绑在某一行的位置上**（"xx 放最后"这种话一改名单就过时）：
#     · ongoing 钩子对**所有** feature 各跑一轮（见 host.run），"有活跃状态的先答"靠的是
#       钩子本身返回 None 表示"与我无关"，**不靠**把某个 feature 排在最后；
#     · 命令词表之间**互不影响**：各 feature 各认各的（parse 互不误判），顺序只决定"谁先被问到"，
#       所以加/移 feature 都不会顶掉别人 —— 真要防的是两个 feature 认同一句话（那才需要排优先级）。
NAMES: tuple = ("dice", "tarot", "blackjack")


def load(log: Any = None) -> List[Any]:
    """按名字 import 并校验契约，返回 FEATURE 列表。**永不抛**。

    校验：必须暴露 FEATURE，且有 name / parse / handle 三个属性。
    任何一步失败 -> 只 warning，跳过这一个（机器人照常跑）。
    """
    out: List[Any] = []
    for name in NAMES:
        try:
            mod = importlib.import_module("games." + name)
        except Exception as e:                                 # noqa: BLE001
            if log is not None:
                log.warning("feature %s 加载失败（忽略，不影响机器人）：%s: %s",
                            name, type(e).__name__, e)
            continue
        feat = getattr(mod, "FEATURE", None)
        if feat is None:
            if log is not None:
                log.warning("feature %s 没有 FEATURE 出口（忽略）", name)
            continue
        missing = [a for a in ("name", "parse", "handle") if not hasattr(feat, a)]
        if missing:
            if log is not None:
                log.warning("feature %s 缺 %s（忽略）", name, "/".join(missing))
            continue
        out.append(feat)
    return out
