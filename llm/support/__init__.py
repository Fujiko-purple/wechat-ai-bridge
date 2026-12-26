# -*- coding: utf-8 -*-
"""llm 调用的纯工具层（无状态 · 不依赖模块级可变全局）。

从 llm/brain.py 抽出的纯函数按职责分组：
  · errors.py     异常定义 / 错误摘要 / 空响应诊断
  · caps.py       模型能力内置表 / 能力合并 / 错误分类 / 服务商命名
  · effort.py     reasoning_effort 挡位兼容
  · images.py     带图消息拼接 / 图片数据有效性
  · text_tools.py 行为提醒 / prompt 字符数 / 上下文弹窗载荷

每个模块都在 brain.py 里原样 re-export（from llm.support.xxx import ...），
既有 import / 测试 / 调用方路径全部不变。
"""
