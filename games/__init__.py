# -*- coding: utf-8 -*-
"""features/ —— 自包含功能的**插座**（2026-10-01）

为什么要这层：项目已经长到 webapp.py::create_app 1990 行、bot.py::handle 402 行、
bot.py 60 个模块级全局。新功能（小游戏、抽卡、押注…）如果继续往核心文件里塞，
只会越来越难改、越来越难测。所以留一层**插座**：

    · 一个 feature = 一个自包含的小包（例：features/dice/）
    · 依赖**全部由 bot.py 注入**（features/contract.py 的 FeatureCtx）
    · feature **禁止** import bot / brain / store / webapp / sender（有回归守着）
    · 于是：feature 能脱离机器人单测，也能**整块删掉**而不影响机器人

新增一个 feature 只要两步：
    ① 建 features/<名字>/（parse 命中 + handle 返回 Reply）
    ② 在 features/registry.py 的 NAMES 里加一行

⚠️ 纪律的守卫在 test_features_seam.py（边界 AST 扫描 + 契约 + 接点 + 一键关）。"""

# 刻意不在这里 import 任何 feature —— registry 负责按需发现。
