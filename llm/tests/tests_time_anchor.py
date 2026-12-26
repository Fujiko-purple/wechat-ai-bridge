# -*- coding: utf-8 -*-
"""时间锚点回归：只给本轮模型，不写 history。"""
from __future__ import annotations
import os, sys
from pathlib import Path
BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("WXBOT_TEST", "1")
from llm.brain import _time_anchor_text  # noqa: E402

OK, BAD = [], []
def check(cond, name):
    (OK if cond else BAD).append(name)

def main():
    check(_time_anchor_text([], now_ts=1000, question_ts=1000) == "", "1 无历史 -> 不注入")
    history = [
        {"role": "user", "content": "上一问", "ts": 1000},
        {"role": "assistant", "content": "上一答", "ts": 1005},
    ]
    text = _time_anchor_text(history, now_ts=1065, question_ts=1065)
    check("上一条用户消息" in text, "2 带最近用户时间")
    check("上一条机器人回复" in text, "2 带最近机器人时间")
    check("约 1 分钟前" in text, "2 带相对间隔")
    check("本轮提问" in text, "2 带本轮提问时间")
    only_user = _time_anchor_text([{"role": "user", "content": "问", "ts": 1000}], now_ts=1010)
    check("上一条用户消息" in only_user and "上一条机器人回复" not in only_user,
          "3 没有助手消息时只带用户")
    print("\n".join("  [OK] " + n for n in OK))
    print("\n".join("  [FAIL] " + n for n in BAD))
    print("\n[OK] 共 %d 项检查通过" % len(OK) if not BAD else "\n[FAIL]")
    return 1 if BAD else 0

if __name__ == "__main__":
    sys.exit(main())
