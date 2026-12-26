# -*- coding: utf-8 -*-
"""群聊消息的纯函数工具层（无状态 · 不依赖 bot 的模块级可变全局）。

从 app/bot.py 抽出的纯函数按职责分组：
  · names.py    说话人显示名 / 提问人判定
  · media.py    图片/表情/引用解析、图片数据有效性
  · ids.py      原始消息 id / 跨通道内容指纹
  · segments.py 回复分段均匀合并

bot.py 里保留同名 re-export（from chat.xxx import ...），外部 import 路径不变。
⚠️ 触发判断（@/引用）**没有搬**：looks_triggering 依赖运行时绑定的 NAMES / wf /
   get_self_wxid()，搬走会出现「状态两个源」，按硬约束保留在 bot.py。
"""
