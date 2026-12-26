# -*- coding: utf-8 -*-
"""chat/tests_chat_pure.py —— 纯函数直接单测（2026-10-19 第二阶段重构）

为什么单独补：这些函数以前只被 app/bot.py 的巨石链路"顺带"覆盖，
拆分后必须能**独立**证明行为，防未来漂移（尤其分段/节奏/指纹/图片判定）。

覆盖：
1) names：display_name / _is_asker
2) ids：msg_fingerprint 两通道一致 / _msg_id 优先级
3) media：is_image / _plausible_image / is_media_placeholder / _appmsg_text / quoted_context
4) segments：merge_parts_evenly / split_reply_parts / send_delays / with_mention
"""
import sys

sys.path.insert(0, ".")

from chat.names import _is_asker, display_name
from chat.ids import _msg_id, msg_fingerprint
from chat.media import (_appmsg_text, _plausible_image, is_image,
                        is_media_placeholder, quoted_context)
from chat.segments import (merge_parts_evenly, send_delays, split_reply_parts,
                           with_mention)

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


class FakeRng:
    """按顺序返回 uniform 值（send_delays 的确定性测试）。"""

    def __init__(self, values):
        self.values = list(values)

    def uniform(self, a, b):
        return self.values.pop(0)


def main():
    # 1) names
    check(display_name("wxid_a", {"wxid_a": "成员甲"}) == "成员甲", "1 wxid -> 群昵称")
    check(display_name("wxid_b", {}) == "wxid_b", "1 没登记的 wxid 原样返回")
    check(display_name("张三", {}) == "张三", "1 非 wxid 原样返回")
    check(_is_asker("wxid_a", "成员甲", "wxid_a") is True, "1 _is_asker 按 wxid")
    check(_is_asker("wxid_a", "成员甲", "", {"wxid_a": "成员甲"}) is True, "1 _is_asker 按显示名")
    check(_is_asker("", "成员甲", "wxid_a") is False, "1 空 sender 不算提问人")
    check(_is_asker("wxid_x", "别人", "wxid_a") is False, "1 别人发的图不算")

    # 2) ids
    a = msg_fingerprint("g1", 1700000000, "成员甲", "  你好   世界 ")
    b = msg_fingerprint("g1", 1700000000, "成员甲", "你好 世界")
    check(a == b, "2 指纹先归一化空白（两通道算同一个 uid）")
    check(msg_fingerprint("g1", 1700000000, "成员甲", "你好") != a, "2 内容不同 -> 指纹不同")
    check(msg_fingerprint("g2", 1700000000, "成员甲", "你好 世界") != b, "2 群不同 -> 指纹不同")
    check(_msg_id({"serverId": "s1", "localId": "l1"}) == "s1", "2 _msg_id 优先 serverId")
    check(_msg_id({"localId": 7}) == "7", "2 退回 localId 并转字符串")
    check(_msg_id({}) == "", "2 都没有 -> 空串")

    # 3) media
    check(is_image({"localType": 3}) is True, "3 普通图算图")
    check(is_image({"localType": 47}) is True, "3 表情包算图")
    check(is_image({"localType": 1}) is False, "3 文本不算图")
    check(_plausible_image(b"\x89PNG\r\n\x1a\n") is False, "3 8 字节 PNG 头不算真图（task-121）")
    check(_plausible_image(b"\x89PNG\r\n\x1a\n" + b"0" * 80) is True, "3 够长的 PNG 算真图")
    check(_plausible_image(b"\xff\xd8\xff" + b"0" * 80) is True, "3 JPEG 算真图")
    check(_plausible_image(b"RIFF" + b"0" * 4 + b"WEBP" + b"0" * 80) is True, "3 WEBP 算真图")
    check(_plausible_image(b"not-an-image" + b"0" * 80) is False, "3 认不出的格式当没图")
    check(is_media_placeholder("[图片]") is True, "3 [图片] 是媒体占位符")
    check(is_media_placeholder("[动画表情]") is True, "3 [动画表情] 是媒体占位符（task-139）")
    check(is_media_placeholder("[图片]这个好看") is False, "3 带人话的仍算文字")
    check(is_media_placeholder("[哭]") is False, "3 纯文字表情不算媒体")
    check(_appmsg_text("普通文本") == "普通文本", "3 非 XML 原样返回")
    check(_appmsg_text("<msg><appmsg><title>引用的话</title></appmsg></msg>") == "引用的话",
          "3 引用 XML -> 取出 title")
    # 🔴 2026-12-08：`<?xml version="1.0"?>` 是文件头，不是说话人前缀
    #    （线上历史里出现过「成员丙：<?xml version="1.0"?>：哇 是示例图！」）
    check(_appmsg_text(
        '<?xml version="1.0"?>\n<msg><appmsg><title>@小助手 怎么回事</title></appmsg></msg>')
        == "@小助手 怎么回事",
        "3 XML 声明不进正文（引用）")
    check(_appmsg_text('<?xml version="1.0"?><msg><img md5="a" length="1"/></msg>')
          == "[图片]", "3 XML 声明不进正文（图片 -> [图片]）")
    check(_appmsg_text("成员丙：<msg><appmsg><title>hi</title></appmsg></msg>") == "成员丙：hi",
          "3 真实说话人前缀仍然保留")
    # 2026-11-10：机器人自己发的表情被记成「[表情:X] <md5>.webp」，模型照抄后
    # 文件名会被当成正文发出去。历史渲染必须只留标记。
    check(_appmsg_text("[表情:得意] abcdef00200000000000000000000000.webp") == "[表情:得意]",
          "3 历史里的表情文件名被抹掉（只留标记）")
    check(_appmsg_text("说点正经的 [表情:嘲讽] abcdef0123456789.webp 后面还有话")
          == "说点正经的 [表情:嘲讽] 后面还有话",
          "3 行内其它文字不受影响")
    check(quoted_context({"quote": {"content": "[图片]"}}) == "", "3 引用图 -> 不拼文字")
    check(quoted_context({"quote": {"content": "<msg><img/></msg>"}}) == "", "3 引用 XML 图 -> 不拼文字")
    _q = quoted_context({"quote": {"content": "他昨天说的", "sender": "wxid_a"}},
                        {"wxid_a": "成员甲"})
    check("成员甲" in _q and "他昨天说的" in _q, "3 引用文字 -> 带引文和说话人")

    # 4) segments
    check(merge_parts_evenly(["a", "b", "c", "d"], 2) == ["a\n\nb", "c\n\nd"], "4 均匀合并（无巨块）")
    check(merge_parts_evenly(["a", "b"], 0) == ["a", "b"], "4 max_n=0 不限")
    parts, before = split_reply_parts("a\n\n b \n\n\n c")
    check(parts == ["a", "b", "c"] and before == 3, "4 按空行拆段 + 去空白")
    parts, before = split_reply_parts("a\n\nb\n\nc", 2)
    check(len(parts) == 2 and before == 3, "4 超安全阀 -> 均匀合并")
    check(split_reply_parts("", 20) == ([], 0), "4 空回复 -> 不分段")

    # send_delays：rng 顺序 = [t0, t1, pause1]
    d, squeezed = send_delays(["你好", "在的"], delay_min=2.0, delay_max=2.0,
                              cps=10.0, cap=100.0, burst_total_cap=100.0,
                              rng=FakeRng([2.0, 2.0, 1.0]))
    check(abs(d[0] - (2.0 + 0.2)) < 1e-9, "4 第一条 = 想一下 + 打字耗时")
    check(abs(d[1] - (0.2 + 1.0)) < 1e-9, "4 第二条 = 打字 + 停顿")
    check(squeezed is False, "4 预算够 -> 不压缩")
    long_parts = ["x" * 100, "y" * 100, "z" * 100]
    d2, squeezed2 = send_delays(long_parts, delay_min=2.0, delay_max=2.0,
                                cps=10.0, cap=1000.0, burst_total_cap=5.0,
                                rng=FakeRng([2.0, 2.0, 2.0, 2.0, 2.0]))
    check(squeezed2 is True, "4 总预算超了 -> 标记压缩")
    check(abs(d2[0] - 12.0) < 1e-9, "4 压缩时第一条保持原样（防秒回关键）")
    check(all(v >= 0.3 for v in d2[1:]), "4 后面每条至少 0.3 秒")
    check(with_mention("你好", "成员甲", True) == "@成员甲 你好", "4 第一条加 @")
    check(with_mention("@成员甲 你好", "成员甲", True) == "@成员甲 你好", "4 已带 @ 不重复加")
    check(with_mention("你好", "成员甲", False) == "你好", "4 关掉配置就不加 @")

    print("\n".join("  [OK] " + n for n in OK))
    print("\n".join("  [FAIL] " + n for n in BAD))
    print("\n[OK] 共 %d 项检查通过" % len(OK) if not BAD
          else "\n[FAIL] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)))
    return 1 if BAD else 0


if __name__ == "__main__":
    sys.exit(main())
