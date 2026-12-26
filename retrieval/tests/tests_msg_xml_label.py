# -*- coding: utf-8 -*-

from __future__ import annotations

import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

from retrieval.legacy.retrieve import (                      # noqa: E402
    _one_line, _xml_msg_label, build_context,
)

RESULTS = {"pass": 0, "fail": 0}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


EMOJI = ('<msg><emoji fromusername="wxid_demo007" tousername="10003@chatroom" '
         'type="3" idbuffer="media:0_0" md5="abcdef00100000000000000000000000" len="22334" '
         'productid="" androidmd5="abcdef00100000000000000000000000" androidlen="22334" '
         's60v3md5="abcdef00100000000000000000000000" s60v3len="22334"></emoji></msg>')
FILE_MSG = ('<?xml version="1.0"?><msg><appmsg><title>示例作品8（成员甲一）.docx</title>'
            '<type>6</type><appattach><totallen>110207</totallen></appattach></appmsg></msg>')
POKE = ('<msg><appmsg appid="" sdkver="0"><title>"成员丙" 拍了拍 "小助手"</title><des></des>'
        '<type>62</type></appmsg></msg>')
LINK = ('<?xml version="1.0"?><msg><appmsg><title>【示例对局】甲队vs乙队</title>'
        '<des>UP主：示例频道 播放：14.8万</des><type>4</type></appmsg></msg>')
SYSMSG = '<msg><sysmsg type="revokemsg"><revokemsg><content>撤回</content></revokemsg></sysmsg></msg>'


# ============================================================
# 1) 标签本身
# ============================================================
def case_labels():
    print("\n1) 微信 XML -> 短标签（不残留 md5 / 原始标签）")
    ok(_xml_msg_label(EMOJI) == "[表情]", "emoji XML -> [表情]")
    ok(_one_line(EMOJI) == "[表情]", "_one_line(emoji) -> [表情]")
    ok("md5" not in _one_line(EMOJI) and "fromusername" not in _one_line(EMOJI),
       "结果里没有 md5/属性垃圾")
    f = _one_line(FILE_MSG)
    ok(f.startswith("[文件]") and "示例作品8" in f, "文件 appmsg -> [文件] 标题")
    p = _one_line(POKE)
    ok(p.startswith("[拍一拍]") and "成员丙" in p, "type=62 -> [拍一拍] 人话")
    l = _one_line(LINK)
    ok(l.startswith("[链接]") and "示例对局" in l, "type=4 -> [链接] 标题")
    ok(_one_line(SYSMSG) == "[系统消息]", "sysmsg -> [系统消息]")
    ok(_one_line('<msg><img aeskey="x" cdnthumburl="y"/></msg>') == "[图片]", "img -> [图片]")
    ok(_one_line('<msg><voicemsg voicelength="3000"/></msg>') == "[语音]", "voicemsg -> [语音]")
    unk = _one_line('<msg><foo><bar>神秘内容</bar></foo></msg>')
    ok(unk.startswith("[消息]") and "神秘内容" in unk and "<" not in unk,
       "不认识的 XML -> [消息] + 剥标签后的正文")
    ok(len(_one_line(EMOJI)) < 20, "标签足够短（emoji 从 300+ 字压到 <20 字）")


# ============================================================
# 2) 普通文字不受影响
# ============================================================
def case_plain():
    print("\n2) 普通文字逐字不变（别误伤）")
    for t in ["@小助手 饱饱我吃的好饱", "a < b 是数学符号", "今天天气真好（不是 XML）",
              "【图片】这张图好看", "  两边有空格  和\n换行  "]:
        out = _one_line(t)
        expect = " ".join(t.split())
        ok(out == expect, "原样：%s" % expect[:20])
    ok(long := _one_line("长" * 5000), "超过新单条上限的长文本仍然走截断")
    ok("系统为省空间省略" in long, "超长文本截断处有省略标记（行为不变）")


# ============================================================
# 3) 真链路：build_context 的 ① / ② 层都不再有原始 XML
# ============================================================
class _Store:
    """最小 store：recent/search 都只回这条 XML + 一条普通消息。"""

    def __init__(self, xml_msg, plain_msg):
        self._msgs = [xml_msg, plain_msg]

    def recent(self, group_id, n):
        return list(self._msgs)[:n]

    def search(self, group_id, query, limit=10, exclude_uids=None):
        avoid = exclude_uids if exclude_uids is not None else set()
        return [m for m in self._msgs if m.get("uid") not in avoid][:limit]


def case_build_context():
    print("\n3) build_context 真链路：① 层 / ② 层都被清洗")
    xml_msg = {"uid": "u1", "speaker": "成员甲一", "ts": 1792334000, "content": EMOJI}
    plain = {"uid": "u2", "speaker": "成员丙", "ts": 1792334001, "content": "暂时用不了了"}
    store = _Store(xml_msg, plain)
    out = build_context(store, "g1", "这是啥", recent_n=2, hit_n=0, kb="", bot_names=["小助手"])
    ok("[表情]" in out, "① 层出现 [表情]")
    ok("md5=" not in out and "<emoji" not in out, "① 层不再有 emoji XML")
    ok("暂时用不了了" in out, "① 层普通文字仍完整")
    out2 = build_context(store, "g1", "表情", recent_n=0, hit_n=2, kb="", bot_names=["小助手"])
    ok("[表情]" in out2 and "md5=" not in out2, "② 层同样清洗（命中 XML 也是标签）")


def main():
    case_labels()
    case_plain()
    case_build_context()
    print("\n[%s] 共 %d 项检查通过，%d 项失败" % (
        "OK" if not RESULTS["fail"] else "FAIL", RESULTS["pass"], RESULTS["fail"]))
    return 1 if RESULTS["fail"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
