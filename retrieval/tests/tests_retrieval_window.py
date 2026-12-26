# -*- coding: utf-8 -*-
"""retrieval/window.py 的检索窗口解析（2026-12-02：前端可调）。

守四件事：默认 40/12；config 生效；kv 覆盖 config；越界钳制 / 坏值回落。
"""
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from retrieval.window import (DEFAULT_HIT_N, DEFAULT_RECENT_N, HIT_MAX,  # noqa: E402
                              RECENT_MAX, retrieval_window)

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


class FakeStore:
    def __init__(self, raw=None):
        self.raw = raw

    def kv_get(self, key, default=""):
        if key != "retrieval_window":
            return default
        return default if self.raw is None else self.raw


def main():
    check(DEFAULT_RECENT_N == 40 and DEFAULT_HIT_N == 12, "内置默认 40 / 12")
    check(retrieval_window({}, None) == (40, 12), "空配置 -> 40 / 12")
    check(retrieval_window(None, None) == (40, 12), "cfg 为 None 也不炸")

    check(retrieval_window({"recent_n": 80, "hit_n": 20}, None) == (80, 20),
          "config.yaml 生效")

    kv = FakeStore('{"recent_n": 60, "hit_n": 8}')
    check(retrieval_window({"recent_n": 80, "hit_n": 20}, kv) == (60, 8),
          "kv 覆盖 config（网页改完为止）")

    check(retrieval_window({"recent_n": 1, "hit_n": 0}, None) == (5, 1),
          "下界钳制（5 / 1）")
    check(retrieval_window({"recent_n": 9999, "hit_n": 999}, None) == (RECENT_MAX, HIT_MAX),
          "上界钳制（500 / 100）")
    check(retrieval_window({"recent_n": "abc", "hit_n": None}, None) == (40, 12),
          "坏值回落默认")
    check(retrieval_window({}, FakeStore("not json")) == (40, 12),
          "kv 是坏 JSON -> 回落配置")
    check(retrieval_window({}, FakeStore('{"recent_n": 0}')) == (40, 12),
          "kv 里 0 当没写（回落默认）")

    if BAD:
        print("[FAIL] %d/%d 项失败" % (len(BAD), len(OK) + len(BAD)))
        for n in BAD:
            print("  -", n)
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
