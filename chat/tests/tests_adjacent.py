# -*- coding: utf-8 -*-
"""chat/adjacent.py 紧邻上文纯函数回归（2026-10-25 下沉）。"""
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from chat.adjacent import pick_adjacent_full_text

RESULTS = {"pass": 0, "fail": 0}


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def is_asker(sender, asker, asker_wxid, names):
    return sender == "A" and asker == "A"


def case_pick():
    now = 1000.0
    msgs = [
        {"sender": "A", "content": "长" * 400, "ts": now - 20},
        {"sender": "B", "content": "别人的" * 100, "ts": now - 15},
        {"sender": "A", "content": "短", "ts": now - 10},
        {"sender": "A", "content": "长" * 500, "ts": now - 5},
        {"sender": "A", "content": "这一问", "ts": now},
    ]
    out = pick_adjacent_full_text(msgs, is_asker=is_asker, asker="A", now=now,
                                  min_chars=300, keep=2, window=300, lookback=6,
                                  question="这一问")
    check(len(out) == 2, "只挑提问人自己的 2 条长消息")
    check(out[0]["content"] == "长" * 400 and out[1]["content"] == "长" * 500,
          "按时间顺序返回")
    check(all(m["sender"] == "A" for m in out), "不带别人/机器人")


def case_window():
    now = 1000.0
    msgs = [{"sender": "A", "content": "长" * 400, "ts": now - 301}]
    out = pick_adjacent_full_text(msgs, is_asker=is_asker, asker="A", now=now,
                                  min_chars=300, window=300)
    check(out == [], "超出时间窗 -> 不带")


def case_lookback():
    now = 1000.0
    msgs = [{"sender": "A", "content": "长" * 400, "ts": now - 1},
            {"sender": "B", "content": "x", "ts": now},
            {"sender": "B", "content": "x", "ts": now},
            {"sender": "B", "content": "x", "ts": now},
            {"sender": "B", "content": "x", "ts": now},
            {"sender": "B", "content": "x", "ts": now},
            {"sender": "B", "content": "x", "ts": now},
            {"sender": "B", "content": "x", "ts": now}]
    out = pick_adjacent_full_text(msgs, is_asker=is_asker, asker="A", now=now,
                                  min_chars=300, lookback=2)
    check(out == [], "超出 lookback -> 不带")


def main():
    case_pick()
    case_window()
    case_lookback()
    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
