# -*- coding: utf-8 -*-
"""群成员动态：2026-11-14 改版回归（按日追加 / 不设上限 / 事件流格式）。

改版要点（用户定）：
  ① 提示词不再写死 250~450 字，改成「不设上限 + MM-DD 事件流」
  ② 上一版**不再截断**（原来 [:3000]）
  ③ 输出不设 max_tokens（传 0 = 不传该字段，用模型自己的上限）
  ④ 只处理“今天说过话的人”，没说话的成员不写库
本套只验提示词/参数/prompt 拼装，不联网、不写库。
"""
from __future__ import annotations

import asyncio
import inspect
import re
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

import memory.member_digest as md                           # noqa: E402

RESULTS = {"pass": 0, "fail": 0}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def case_prompt_files():
    print("\n1) 提示词：不设字数上限 + 事件流格式")
    files = [BASE / "prompts" / "defaults" / "digest_prompt.md"]
    data_file = Path(md.DIGEST_DATA_FILE)
    # ⚠️ 没设 WXBOT_SELF_CONTAINED 时 DATA_DIR 会解析到 v1 老库目录，
    #    那份 digest_prompt.md 是旧版（没有新格式），不能拿来断言。只认本仓的。
    if data_file.is_file() and str(data_file).startswith(str(BASE)):
        files.append(data_file)
    for f in files:
        txt = f.read_text(encoding="utf-8")
        ok("250~450" not in txt, "%s 不再写死 250~450" % f.name)
        ok("不设字数上限" in txt, "%s 明确「不设字数上限」" % f.name)
        ok("MM-DD：" in txt or "MM-DD：" in txt, "%s 要求 MM-DD：每日一行" % f.name)
        ok("一天只有一条" in txt, "%s 明确「一天只有一条」" % f.name)
        ok("更正" in txt and "合并" in txt, "%s 允许更正/合并并留痕" % f.name)
    ok(bool(md._DIGEST_PROMPT_FALLBACK.strip()), "内置兜底提示词非空")


def case_defaults():
    print("\n2) 默认参数：min_messages=1 / max_tokens=0（不设上限） / sample=400")
    a = md._opts()
    ok(a.sample == 400, "_opts().sample = 400")
    ok(a.min_messages == 1, "_opts().min_messages = 1（说一句也算，交给模型判断）")
    ok(a.max_tokens == 0, "_opts().max_tokens = 0（不传 max_tokens）")
    sig = inspect.signature(md.generate)
    ok(sig.parameters["sample"].default == 400, "generate(sample=400)")
    src = inspect.getsource(md.build_digest)
    ok("[:3000]" not in src, "上一版不再截 3000 字")
    ok("不许改" in src or "不许删" in src, "上一版按“默认不许改”喂入")


async def case_prompt_build():
    print("\n3) 实际 prompt：抽样 400 / 单条 600 / 上一版完整")
    captured = {}

    async def fake_llm_json(ai, model, system, user, max_tokens=0, tries=2, chain_chat=None,
                            meta=None):
        captured["system"] = system
        captured["user"] = user
        return {"summary": "假摘要", "facts": [{"claim": "x", "quote": "y"}]}

    old_llm, old_prompt = md.llm_json, md.digest_prompt
    md.llm_json = fake_llm_json
    md.digest_prompt = lambda: "SYS"
    try:
        msgs = [{"ts": 1790000000 + i, "content": "消息%03d" % i} for i in range(600)]
        msgs[0]["content"] = "甲" * 900
        prev = "乙" * 3500
        args = md._opts(sample=400)
        await md.build_digest(None, "m", "某人", "画像", msgs, "知识库", args, {},
                              chain_chat=None, window_label="本月 2026-10", prev=prev,
                              day_text="[10:00] 某人：今天聊了点什么")
        user = captured.get("user") or ""
        n_lines = len(re.findall(r"^\[", user, flags=re.M))
        ok(n_lines >= 400, "抽样 400 条（600 条发言 -> 只喂 400 行）")
        ok("甲" * 600 in user, "单条 600 字内完整保留")
        ok("甲" * 601 not in user, "第 601 字起被截掉")
        ok("乙" * 3500 in user, "上一版 3500 字完整进 prompt（不再截断）")
        ok("今天群里的完整聊天" in user, "带上当天整段群聊（对话上下文）")
    finally:
        md.llm_json, md.digest_prompt = old_llm, old_prompt


def main():
    case_prompt_files()
    case_defaults()
    asyncio.run(case_prompt_build())
    print("\n[%s] 共 %d 项检查通过，%d 项失败" % (
        "OK" if not RESULTS["fail"] else "FAIL", RESULTS["pass"], RESULTS["fail"]))
    return 1 if RESULTS["fail"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
