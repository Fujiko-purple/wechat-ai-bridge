# -*- coding: utf-8 -*-

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from chat.protocol_clean import clean_model_reply  # noqa: E402

OK, BAD = [], []


def ok(cond, msg):
    (OK if cond else BAD).append(msg)
    print(("  [OK] " if cond else "  [FAIL] ") + msg)


def main():
    print("1) call:...:emit_answer{content:...}")
    s = "call:default_api:emit_answer{content:第一段}\n\ncall:default_api:emit_answer{content:第二段}"
    out = clean_model_reply(s)
    ok(out == "第一段\n\n第二段", "多段 call 协议只保留正文")
    ok("emit_answer" not in out and "call:" not in out, "不残留协议头")

    print("2) 正常聊天不误伤")
    for s in ("普通聊天 call: 不是协议", "function_call 是什么？"):
        ok(clean_model_reply(s) == s, "原样返回：" + s[:18])

    print("3) 无协议原样保留空白")
    s = "  普通回复\n\n第二段  "
    ok(clean_model_reply(s) == s, "无协议时不动正文")

    print("4) 重复尾段只保留一份")
    p = ["第一段：这是一段足够长的正常回复内容，用来模拟模型生成的段落。",
         "第二段：这是第二段足够长的正常回复内容，用来模拟模型生成的段落。",
         "第三段：这是第三段足够长的正常回复内容，用来模拟模型生成的段落。"]
    s = "\n\n".join(p + p)
    out = clean_model_reply(s)
    ok(out == "\n\n".join(p), "整段重复尾部被去重")
    ok(out.count("第一段：") == 1, "重复段没有残留")

    print("5) 模型把英文思维链/自问自答吐进正文")
    s = ("这一段是模型生成的草稿\n\n"
         "**Analyzing the Context**\n\n"
         "I'm currently analyzing the context of the message. My focus is on understanding the user.\n\n"
         "**Interpreting the Intent**\n\n"
         "I'm now interpreting the user's intent based on the context.\n\n"
         "**Crafting the Dialogue**\n\n"
         "这是正式答复，明天见")
    out = clean_model_reply(s)
    ok("Analyzing" not in out and "Interpreting" not in out and "I'm currently" not in out,
       "英文思维链不发送")
    ok("这是正式答复" in out and "这一段是模型" not in out,
       "只保留思维链之后的最终回复")

    print("6) 重复块带 [表情:...] 前缀也要去重")
    p = ["第一段：这是一段足够长的正常回复内容，用来模拟模型生成的段落。",
         "第二段：这是第二段足够长的正常回复内容，用来模拟模型生成的段落。"]
    s = "\n\n".join(p + ["[表情:害羞] " + p[0]] + p[1:] + ["[表情:害羞]"])
    out = clean_model_reply(s)
    ok(out.count("第一段：") == 1, "带表情前缀的重复块被去重")
    ok("[表情:害羞]" in out, "表情标记保留一份")

    print("7) 搜索接地的 [cite: n] 标记要清掉")
    s = "好的地方全是绝活 [cite: 2] 画面挑不出毛病 [cite: 3, 4]"
    ok(clean_model_reply(s) == "好的地方全是绝活画面挑不出毛病", "句尾 cite 标记被清掉")
    ok(clean_model_reply("正常一句话，没有标记") == "正常一句话，没有标记", "无标记不动正文")
    ok("cite" not in clean_model_reply("混合 [Citation: 1] 和 [cite：7，8] 两种写法"),
       "大小写/全角冒号两种写法都清掉")

    print()
    if BAD:
        print("[FAIL] %d/%d 失败" % (len(BAD), len(BAD) + len(OK)))
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
