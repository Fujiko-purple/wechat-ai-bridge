# -*- coding: utf-8 -*-
"""kb/forge_kb 准入闸门回归（2026-12-09）。

线上教训：3 章小说因为正文里「川拍了拍天授的肩」这种句子，被「卡片/转发」词表
整章挡掉（静默不炼）。这个测试钉住：正文里的卡片词不许挡，短系统提示/行首模板/
无歧义标记仍然挡。
"""
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from kb import forge_kb

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)
    print("  [%s] %s" % ("OK" if cond else "FAIL", name))


CFG = {"enabled": True, "min_chars": 250, "max_chars": 8000}
GID = "10003@chatroom"


def _novel(extra_line=""):
    """造一段"像人排版贴出来的小说"（多行 + 全角缩进 + 长段落）。"""
    body = (extra_line + "\n" if extra_line else "") + "\n".join(
        "\u3000\u3000第%d段，这是一段足够长的小说正文，为了让判据看到像作品排版的样子，"
        "再随手补几个字进去凑够长行的长度。" % i for i in range(1, 9))
    return "@小助手 " + body


def case_eligible():
    msg = {"content": _novel(), "is_own": False, "speaker": "月", "sessionId": GID}
    ok, why = forge_kb.eligible(msg, CFG)
    check(ok, "正文章节可炼（%r）" % (why,))


def case_card_words_in_prose():

    for word, line in (("拍了拍", "\u3000\u3000川拍了拍天授的肩，天授转过了头。"),
                       ("分享", "\u3000\u3000他把这个发现分享给了屋里所有人。"),
                       ("转发", "\u3000\u3000她把那条消息转发给隔壁的老掌柜。")):
        msg = {"content": _novel(line), "is_own": False, "speaker": "月", "sessionId": GID}
        ok, why = forge_kb.eligible(msg, CFG)
        check(ok, "正文里的「%s」不挡（%r）" % (word, why))


def case_real_cards_still_blocked():
    # min_chars=1：这里要验的是**闸门本身**，不是长度闸门
    cfg = dict(CFG, min_chars=1)
    cases = [
        ("短系统提示", '"成员丙" 拍了拍我的肩膀'),
        ("行首模板（长文）", "转发：" + "。".join(["这是一段很长的转发说明"] * 30)),
        ("行首拍了拍（长文）", "拍了拍我的肩膀\n" + "正文" * 200),
        ("链接标记（长文）", "[链接] " + "说明文字" * 60),
        ("XML", "<msg><appmsg><title>x</title></appmsg></msg>"),
    ]
    for name, content in cases:
        msg = {"content": content, "is_own": False, "speaker": "月", "sessionId": GID}
        ok, why = forge_kb.eligible(msg, cfg)
        check(not ok and "卡片" in why, "%s 仍然挡掉（%r）" % (name, why))


def case_group_gate():
    cfg = dict(CFG, group_ids=[GID])
    good = {"content": _novel(), "is_own": False, "speaker": "月", "sessionId": GID}
    bad = {"content": _novel(), "is_own": False, "speaker": "月",
           "sessionId": "10006@chatroom"}
    check(forge_kb.eligible(good, cfg)[0] is True, "允许群里的作品可炼")
    ok, why = forge_kb.eligible(bad, cfg)
    check(ok is False and "群" in why, "白名单外的群不炼（%r）" % (why,))
    check(forge_kb.eligible(bad, CFG)[0] is True, "group_ids 为空 = 原来全群行为")


def case_limits():
    cfg = dict(CFG, min_chars=800)
    short = {"content": "@小助手 " + "字" * 300, "is_own": False, "sessionId": GID}
    check(forge_kb.eligible(short, cfg)[0] is False, "短于 min_chars 不炼")
    own = {"content": _novel(), "is_own": True, "sessionId": GID}
    check(forge_kb.eligible(own, CFG)[0] is False, "机器人自己的消息不炼")


def main():
    print("A) 作品可炼")
    case_eligible()
    print("B) 正文里的卡片词不再误挡（2026-12-09 线上误判）")
    case_card_words_in_prose()
    print("C) 真卡片/系统提示仍然挡")
    case_real_cards_still_blocked()
    print("D) 按群炼库 + 门槛")
    case_group_gate()
    case_limits()
    print()
    if BAD:
        print("[FAIL] %d 项失败：%r" % (len(BAD), BAD))
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
