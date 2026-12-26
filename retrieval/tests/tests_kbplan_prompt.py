# -*- coding: utf-8 -*-
"""检索规划提示词：当前句必须是判断锚点，且不内置具体领域例子。"""
from __future__ import annotations

import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from retrieval.legacy.kb_plan import _SYS, build_messages, parse_plan


def main():
    q = "这游戏才刚出来吧 你怎么好像很了解的样子"
    msgs = build_messages(
        q, ["EDG进四强了？", "KPL 赛事"], "",
        coarse=[{"id": 1, "category": "测试", "title": "旧话题", "snippet": "旧内容"}],
        memo="旧摘要")
    user = msgs[1]["content"]
    checks = [
        (user.startswith("【当前这句】\n" + q), "当前句在 user 最前面"),
        (user.index(q) < user.index("【最近聊天"), "当前句先于最近聊天"),
        (user.index(q) < user.index("【群聊备忘"), "当前句先于备忘"),
        (user.index(q) < user.index("【知识库里可能相关"), "当前句先于候选"),
        (user.count("【当前这句】") == 1, "当前句只出现一次"),
        ("【最后确认】" in user and ("当前句：" + q) in user, "末尾重复当前句锚定确认"),
        ("紧邻上一条" in _SYS, "系统提示要求解析紧邻指代"),
        ("不能反向决定当前话题" in _SYS, "系统提示禁止背景反向决定话题"),
        (all(x not in _SYS for x in ("KPL", "EDG", "影之刃零", "云帆纪行")),
         "系统提示不含具体领域例子"),
        # 2026-11-16：模型会输出纯文本（need=true + 编号检索式），必须能降级解析
        (parse_plan("need=true\n检索式：\n1. 成员甲一 示例伙伴 灵魂\n2. 示例伙伴 小助手 有灵魂")[0] is True,
         "纯文本 need=true 能解析出 need"),
        (parse_plan("need=true\n检索式：\n1. 成员甲一 示例伙伴 灵魂\n2. 示例伙伴 小助手 有灵魂")[1]
         == ["成员甲一 示例伙伴 灵魂", "示例伙伴 小助手 有灵魂"], "纯文本编号检索式被提取"),
        (parse_plan("need=false\n检索式：无") == (False, []), "纯文本 need=false 能解析"),
        (parse_plan('{"need": true, "queries": ["云帆纪行 角色"]}')
         == (True, ["云帆纪行 角色"]), "JSON 仍然照旧"),
        (parse_plan("我不知道") == (None, []), "认不出的输出 -> 没结论"),
    ]
    bad = [name for cond, name in checks if not cond]
    for cond, name in checks:
        print("  [%s] %s" % ("OK" if cond else "FAIL", name))
    if bad:
        print("[FAIL] %d/%d 项失败" % (len(bad), len(checks)))
        return 1
    print("[OK] 共 %d 项检查通过" % len(checks))
    return 0


if __name__ == "__main__":
    sys.exit(main())
