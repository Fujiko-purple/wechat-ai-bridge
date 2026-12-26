# -*- coding: utf-8 -*-
"""llm/context.py 的上下文选择纯函数测试。"""
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from llm.context import (history_for_turn, mentioned_names, render_profiles,
                         select_focus_rows)

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


def main():
    prof = {
        "虎": {"title": "虎", "content": "外号：示例别名、成员丁", "tags": "群成员"},
        "猫": {"title": "猫", "content": "安静", "tags": "群成员"},
    }
    digests = {
        "虎 · 2026-10": {"title": "虎 · 2026-10", "content": "上个月在打游戏"},
        "虎 · 2026-11": {"title": "虎 · 2026-11", "content": "这个月在打比赛"},
        "猫 · 2026-10": {"title": "猫 · 2026-10", "content": "最近在看书"},
    }
    rows, digs = select_focus_rows(prof, digests, ["虎"])
    check([r["title"] for r in rows] == ["虎"], "按名取画像")
    check([r["title"] for r in digs] == ["虎 · 2026-10", "虎 · 2026-11"],
          "画像带上月 + 当月动态（实际 · 分隔）")
    check(len(rows) == 1 and len(digs) == 2, "同一人保留最近两个月")

    rows, digs = select_focus_rows(prof, digests, ["虎", "猫", "不存在"])
    check(len(rows) == 2, "最多取两个人")
    check(len(digs) == 3, "两人动态：虎两个月 + 猫一个月")

    rows, digs = select_focus_rows(prof, digests, [""])
    check(rows == [] and digs == [], "空名字不取")

    seen = {}

    def render(items, max_chars=1400):
        seen["items"] = items
        seen["max_chars"] = max_chars
        return "渲染"

    rows, digs = select_focus_rows(prof, digests, ["虎"])
    text = render_profiles(rows, digs, render, max_chars=50)
    check(text == "渲染", "render_profiles 调 render")
    check(seen["max_chars"] == 50, "max_chars 透传")
    check(len(seen["items"]) == 3, "画像 + 两个月动态一起渲染")
    check(render_profiles([], [], render) == "", "空行 -> 空串")

    hits = mentioned_names("虎今天怎么样", prof, {"示例别名": "虎"})
    check(hits == ["虎"], "整串命中")
    hits = mentioned_names("示例别名呢", prof, {"示例别名": "虎"})
    check(hits == ["虎"], "外号命中")
    check(mentioned_names("", prof, {}) == [], "空问题 -> 空")
    check(mentioned_names("虎", {}, {}) == [], "空画像 -> 空")

    # 2026-12-02：送进 prompt 的历史 = 整个未压缩缓冲（水位才与实际发送一致）
    hist = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"},
            {"role": "user", "content": "c"}, {"role": "assistant", "content": "d"}]
    check(history_for_turn(hist, 2, True) == hist, "默认送整个缓冲（条数 = 水位）")
    check(history_for_turn(hist, 2, False) == hist[-2:], "send_full_buffer=false 退回最后 keep 条")
    check(history_for_turn(None, 2, True) == [], "history 为 None -> 空")
    check(history_for_turn(hist, 0, False) == hist, "keep<=0 时不裁")

    if BAD:
        print("[FAIL] %d/%d 项失败" % (len(BAD), len(OK) + len(BAD)))
        for n in BAD:
            print("  -", n)
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
