# -*- coding: utf-8 -*-
"""群成员画像「只写不变的事实」（2026-11-30 用户定）回归。

守四件事：
  ① 出厂模板 prompts/defaults/knowledge/群成员.md 不许再出现会变的字段；
  ② 注入 prompt 的画像段文案不再要求模型「按性格 / 说话习惯」演；
  ③ 新格式仍能被 name_alias_map 解析出旧名 —— 认人靠它，删了就瞎；
  ④ 新格式仍能被 member_wxids 拿到 wxid —— 群成员动态按人归并发言靠它。
"""
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from llm.context import (PROFILE_HEADER, public_profile_rows,   # noqa: E402
                         strip_wxid_lines)
from memory.member_digest import member_wxids, name_alias_map   # noqa: E402

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


#: 会变的东西 —— 一律不许出现在画像里（作息 / 话题 / 风格 / 口头禅 / 统计快照）
VOLATILE = ("活跃时段", "常聊话题", "说话风格", "口头禅", "特征：", "发言：")


SAMPLES = {
    "成员甲一": "- 昵称：成员甲一\n- 外号：作者甲\n"
                 "- 经历：起点（阅文集团）签约作者\n- 作品：《示例作品7》《云帆纪行》",
    "成员丙": "- 昵称：成员丙\n- 外号：无",
    "组员乙": "- 昵称：组员乙\n- 外号：猫、🐱\n- 曾用名：乙",
    "组员戊": "- 昵称：组员戊\n- 外号：无\n- 曾用名：Cpsybi7（2026 年用的微信昵称）\n"
           "- 经历：2025-09 已在部队服役",
}

#: 老库/手工条目里可能还带着 wxid 行（2026-12-01 起新画像不写）
LEGACY = {"组员戊": "- 昵称：组员戊\n- wxid：wxid_demo009\n- 外号：无"}


MSGS = [
    {"speaker": "成员甲一", "sender": "wxid_demo007"},
    {"speaker": "成员甲一", "sender": "wxid_demo007"},
    {"speaker": "成员甲一", "sender": "成员甲一"},
    {"speaker": "成员丙", "sender": "wxid_demo010"},
    {"speaker": "组员乙", "sender": "wxid_demo008"},
    {"speaker": "乙", "sender": "wxid_demo008"},
    {"speaker": "组员戊", "sender": "wxid_demo009"},
]


def main():
    tpl_path = os.path.join(BASE, "prompts", "defaults", "knowledge", "群成员.md")
    with open(tpl_path, encoding="utf-8") as f:
        tpl = f.read()
    # 注释行（# 开头）本来就是拿来解释「哪些不许写」的，只看正文
    body = "\n".join(l for l in tpl.splitlines() if not l.strip().startswith("#"))
    check(not [w for w in VOLATILE if w in body], "出厂模板正文不含会变字段")
    check("- 外号：" in tpl, "出厂模板保留 外号 行（认人依赖）")
    check(tpl.count("## ") >= 1, "出厂模板还有成员小节")

    check(PROFILE_HEADER.startswith("【人物画像"), "画像段前缀不变（弹窗按前缀分节）")
    check("性格" not in PROFILE_HEADER, "画像段不再要求按性格演")
    check("群成员动态" in PROFILE_HEADER, "画像段把近况指给动态段")

    check(not [w for w in VOLATILE if any(w in c for c in SAMPLES.values())],
          "样本画像不含会变字段")
    check(all(c.startswith("- 昵称：") for c in SAMPLES.values()), "样本第一行是 昵称")
    check(all("- 外号：" in c for c in SAMPLES.values()), "样本都有 外号 行")
    check(not any("wxid" in c for c in SAMPLES.values()), "画像里不再写 wxid（2026-12-01 起）")

    amap = name_alias_map(SAMPLES)
    check(amap.get("作者甲") == "成员甲一", "外号 作者甲 -> 成员甲一")
    check(amap.get("乙") == "组员乙", "曾用名 乙 -> 组员乙")
    check(amap.get("Cpsybi7") == "组员戊", "曾用名 Cpsybi7 -> 组员戊")
    check("无" not in amap, "「外号：无」不产生别名")

    check(member_wxids(SAMPLES) == {}, "画像里没有 wxid -> 不瞎猜（要 msgs 才反查）")
    wx = member_wxids(SAMPLES, MSGS)
    check(wx.get("成员甲一") == "wxid_demo007", "从 messages 反查出 wxid")
    check(len(wx) == len(SAMPLES), "每个成员都能反查出发言用的 wxid")
    check(wx.get("组员乙") == "wxid_demo008", "改名「乙」的发言仍归到组员乙")

    check(member_wxids(LEGACY).get("组员戊") == "wxid_demo009",
          "老条目里写着 wxid 行时仍优先用它")
    pub = strip_wxid_lines(LEGACY["组员戊"])
    check("wxid" not in pub, "万一有条目写了 wxid，注入前也剥掉")
    rows = public_profile_rows([{"title": "组员戊", "content": LEGACY["组员戊"]}])
    check("wxid" not in rows[0]["content"], "public_profile_rows 也剥 wxid")
    check("昵称：组员戊" in rows[0]["content"], "其余行原样保留")
    check("wxid：" in LEGACY["组员戊"], "原 dict 不被改写")

    if BAD:
        print("[FAIL] %d/%d 项失败" % (len(BAD), len(OK) + len(BAD)))
        for n in BAD:
            print("  -", n)
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
