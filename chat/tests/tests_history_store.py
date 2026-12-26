# -*- coding: utf-8 -*-
"""chat/history_store.py 回归：历史写时落库 / 读时回放（2026-12-08）。

为什么要有这套测试：修的是「重启后猜配对配错问题」「压缩失败涨出来的历史丢了」两个
线上现象。落库形状、异常兜底、以及"绝不因为故障而丢历史"这三条必须钉死。
"""
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from chat import history_store

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)
    print("  [%s] %s" % ("OK" if cond else "FAIL", name))


class Store:
    def __init__(self):
        self.kv = {}

    def kv_get(self, k, default=""):
        return self.kv.get(k, default)

    def kv_set(self, k, v):
        self.kv[k] = v


class BrokenStore:
    """没有任何 kv 方法的假 store：落库必须静默失败，不能把回复链带崩。"""


def case_roundtrip():
    s = Store()
    rows = [{"role": "user", "content": "成员丙：在吗", "ts": 100},
            {"role": "assistant", "content": "在的", "ts": 101}]
    check(history_store.save(s, "g1", rows) is True, "落库成功返回 True")
    got = history_store.load(s, "g1")
    check(got == rows, "回放与落库逐字段一致")
    check(history_store.key("g1") == "history:g1", "键形状 history:<群id>")


def case_no_truncate():
    """绝不截断内容：超长回复也要原样存下来。"""
    s = Store()
    long_text = "长" * 5000
    rows = [{"role": "assistant", "content": long_text, "ts": 1}]
    history_store.save(s, "g1", rows)
    got = history_store.load(s, "g1")
    check(len(got) == 1 and got[0]["content"] == long_text, "5000 字回复原样回放（不截断）")


def case_shapes():
    s = Store()
    rows = [{"role": "user", "content": "a", "ts": "7"},
            {"role": "system", "content": "不该收", "ts": 1},
            "不是 dict",
            {"role": "assistant", "content": None, "ts": 2},
            {"role": "assistant", "content": "b"}]
    history_store.save(s, "g1", rows)
    got = history_store.load(s, "g1")
    check([x["content"] for x in got] == ["a", "b"], "只收 user/assistant 且有正文的条目")
    check(got[0]["ts"] == 7 and got[1]["ts"] == 0, "ts 归一成 int；缺失记 0")


def case_broken():
    check(history_store.save(BrokenStore(), "g1", [{"role": "user", "content": "x"}]) is False,
          "store 没有 kv_set -> 返回 False、不抛")
    check(history_store.load(BrokenStore(), "g1") == [], "store 没有 kv_get -> 返回空、不抛")
    s = Store()
    s.kv["history:g1"] = "{坏 JSON"
    check(history_store.load(s, "g1") == [], "坏 JSON -> 返回空、不抛")
    s.kv["history:g1"] = '{"a": 1}'
    check(history_store.load(s, "g1") == [], "不是数组 -> 返回空")
    check(history_store.save(None, "g1", []) is False, "store=None -> False")
    check(history_store.save(Store(), "", []) is False, "没群 id -> False")


def case_empty():
    s = Store()
    check(history_store.save(s, "g1", []) is True, "空历史也写（回放时就是空）")
    check(history_store.load(s, "g1") == [], "空历史回放为空列表")
    check(history_store.load(Store(), "nope") == [], "没有记录 -> 空列表（调用方退回旧逻辑）")


def main():
    print("A) 落库/回放")
    case_roundtrip()
    case_no_truncate()
    case_shapes()
    print("B) 异常兜底（绝不抛、绝不带崩回复链）")
    case_broken()
    print("C) 空/缺失")
    case_empty()
    print()
    if BAD:
        print("[FAIL] %d 项失败：%r" % (len(BAD), BAD))
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
