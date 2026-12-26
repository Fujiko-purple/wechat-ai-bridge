# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from pool.render import (                                    # noqa: E402
    EMPTY_TEXT, KINDS, MAX_TEXT_CHARS, UNKNOWN_TEXT, render_message,
)

RESULTS = {"pass": 0, "fail": 0}
FIXTURE = Path(__file__).resolve().parents[1] / "tests_data" / "message_samples.json"


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def render(sample):
    return render_message(sample["raw"], source_type=sample.get("source_type", 0),
                          kind_hint=sample.get("kind_hint", ""))


def load_samples():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return data["samples"]


def test_fixture_shape(samples):
    print("\n1) fixture：合成样本条数与覆盖类别")
    ok(len(samples) == 30, "共 30 条合成样本（实得 %d）" % len(samples))
    cats = {}
    for sample in samples:
        cats[sample["category"]] = cats.get(sample["category"], 0) + 1
    for name in ("text", "emoji", "image", "voice", "video", "appmsg", "quote", "system"):
        ok(cats.get(name, 0) >= 3,
           "%s 类别 >= 3 条（实得 %d）" % (name, cats.get(name, 0)))
    subt = {s.get("subtype") for s in samples if s["category"] == "appmsg"}
    ok({"file", "link", "card", "record", "note", "pat"} <= subt,
       "appmsg 覆盖文件/链接/卡片/聊天记录/笔记/拍一拍（实得 %s）" % sorted(subt))
    ok(all(s.get("raw") for s in samples), "每条样本都有 raw（没有空样本混进来）")


def test_text_and_raw(samples):
    print("\n2) text 类：原文照旧，content_raw 逐字保留")
    texts = [s for s in samples if s["category"] == "text"]
    for sample in texts:
        out = render(sample)
        ok(out["kind"] == "text", "%s -> kind=text" % sample["id"])
        ok(out["text"] == sample["raw"], "%s -> text == 原文" % sample["id"])
        ok(out["content_raw"] == sample["raw"], "%s -> content_raw == 原文" % sample["id"])


def test_media(samples):
    print("\n3) 媒体：表情/图片/语音/视频/文件/链接/卡片")
    expects = {
        "emoji": ("emoji", "[表情]"),
        "image": ("image", "[图片]"),
        "voice": ("voice", "[语音]"),
        "video": ("video", "[视频]"),
        "file": ("file", "[文件]"),
        "link": ("link", "[链接]"),
    }
    for sample in samples:
        if sample["category"] in expects:
            kind, prefix = expects[sample["category"]]
            out = render(sample)
            ok(out["kind"] == kind, "%s -> kind=%s" % (sample["id"], kind))
            ok(out["text"].startswith(prefix), "%s -> text 以 %s 开头（%r）"
               % (sample["id"], prefix, out["text"][:40]))
            ok(out["content_raw"] == sample["raw"], "%s -> raw 原样保留" % sample["id"])

    for sample in samples:
        if sample["category"] != "appmsg":
            continue
        out = render(sample)
        sub = sample.get("subtype")
        if sub == "file":
            ok(out["kind"] == "file" and out["text"].startswith("[文件] "),
               "%s -> [文件] 文件名" % sample["id"])
            ok("." in out["text"], "%s -> 保留文件扩展名（%r）" % (sample["id"], out["text"]))
        elif sub == "link":
            ok(out["kind"] == "link" and out["text"].startswith("[链接] "),
               "%s -> [链接] 标题" % sample["id"])
            ok(len(out["text"]) > len("[链接] "), "%s -> 链接标题非空" % sample["id"])
        elif sub == "card":
            ok(out["kind"] == "card" and out["text"].startswith("[卡片] "),
               "%s -> [卡片] 标题" % sample["id"])
        elif sub == "record":
            ok(out["kind"] == "card" and out["text"].startswith("[聊天记录] "),
               "%s -> [聊天记录] 标题" % sample["id"])
        elif sub == "note":
            ok(out["kind"] == "card" and out["text"].startswith("[笔记] "),
               "%s -> [笔记] 摘要" % sample["id"])
        elif sub == "pat":
            ok(out["kind"] == "system" and "拍了拍" in out["text"],
               "%s -> 拍一拍（kind=system）" % sample["id"])

    voice = next(s for s in samples if s["category"] == "voice")
    out = render(voice)
    ok(out["text"].endswith("秒"), "语音带时长（%r）" % out["text"])
    video = next(s for s in samples if s["category"] == "video")
    out = render(video)
    ok(out["text"].endswith("秒"), "视频带时长（%r）" % out["text"])


def test_quote(samples):
    print("\n4) 引用：回复正文 + 被引用内容（文本 / 应用消息 / 图片）")
    quotes = [s for s in samples if s["category"] == "quote"]
    quoted_kinds = set()
    for sample in quotes:
        out = render(sample)
        ok(out["kind"] == "quote", "%s -> kind=quote" % sample["id"])
        ok(out["text"].startswith("[引用] "), "%s -> [引用] 开头" % sample["id"])
        ok("↳" in out["text"], "%s -> 带被引用内容" % sample["id"])
        quote = out.get("quote") or {}
        ok(bool(quote.get("text")), "%s -> quote.text 非空" % sample["id"])
        quoted_kinds.add(quote.get("kind"))
    ok({"text", "quote", "image"} <= quoted_kinds,
       "被引用内容覆盖文本/引用/图片（实得 %s）" % sorted(quoted_kinds))

    # 微信转发/引用老消息时会有空的 <refermsg></refermsg>：不能显示 [空消息]
    empty_refer = render_message(
        '<msg><appmsg><title>转发的一句话</title><type>57</type>'
        '<refermsg><type>1</type><displayname>甲</displayname>'
        '<content></content></refermsg></appmsg></msg>')
    ok(empty_refer["kind"] == "quote", "空 refermsg -> 仍是 quote")
    ok(empty_refer["text"] == "[引用] 转发的一句话",
       "空 refermsg -> 不补 [空消息]（实得 %r）" % empty_refer["text"])
    ok("↳" not in empty_refer["text"], "空 refermsg -> 不出现空的被引用行")


def test_system(samples):
    print("\n5) 系统：撤回 / 入群模板 / 纯文本系统提示")
    systems = [s for s in samples if s["category"] == "system"]
    joined = ""
    for sample in systems:
        out = render(sample)
        ok(out["kind"] == "system", "%s -> kind=system" % sample["id"])
        ok(bool(out["text"]), "%s -> text 非空" % sample["id"])
        ok(not out["text"].lstrip().startswith("<"), "%s -> 不显示 XML" % sample["id"])
        joined += out["text"]
    ok("撤回" in joined, "撤回消息 -> 可读文案")
    ok("加入" in joined, "入群模板/纯文本 -> 可读文案")


def test_never_shows_xml(samples):
    print("\n6) 所有合成样本：text 里不出现微信 XML 标签；raw 一律保留")
    leaked = []
    for sample in samples:
        out = render(sample)
        text = out["text"]
        for token in ("<msg", "</msg", "<appmsg", "</appmsg", "<sysmsg",
                      "<?xml", "<emoji", "<img ", "<refermsg"):
            if token in text:
                leaked.append((sample["id"], token, text[:60]))
        ok(out["content_raw"] == sample["raw"], "%s -> raw 逐字保留" % sample["id"])
        ok(out["kind"] in KINDS, "%s -> kind 在允许集合内" % sample["id"])
    ok(not leaked, "没有任何样本把 XML 标签漏进 text（%s）" % (leaked[:3],))


# ------------------------------------------------------------------ 异常输入
def test_edges():
    print("\n7) 异常输入：不抛、不吞 raw、解析失败 -> [未知消息]")
    cases = [
        (None, 0, "", "other", EMPTY_TEXT),
        ("", 0, "", "other", EMPTY_TEXT),
        ("<msg><foo", 0, "", "other", UNKNOWN_TEXT),
        ("<msg><emoji", 47, "", "emoji", "[表情]"),
        ('<msg><emoji type="3" cdnurl="http://x?a=1&b=2"/></msg>', 47, "", "emoji", "[表情]"),
        ("\x00<msg><img/></msg>", 3, "", "image", "[图片]"),
        ("wxid_abc:\n<msg><img/></msg>", 3, "", "image", "[图片]"),
        ("<b>这不是 XML 消息</b>", 0, "", "text", "<b>这不是 XML 消息</b>"),
        ("<msg><location label=\"家\" poiname=\"某某小区\"/></msg>", 48, "", "other", "[位置] 某某小区"),
        ("<msg><voicemsg voicelength=\"4797\"/></msg>", 34, "", "voice", None),
        ("<msg><videomsg playlength=\"20\"/></msg>", 43, "", "video", None),
        ("<msg><appmsg><title>小程序名</title><type>33</type></appmsg></msg>", 0, "",
         "card", "[小程序] 小程序名"),
        ("<msg><appmsg><title>t</title><type>2001</type></appmsg></msg>", 0, "",
         "card", "[红包] t"),
        ("<sysmsg type=\"revokemsg\"><revokemsg><content>\"A\" 撤回了一条消息"
         "</content></revokemsg></sysmsg>", 10000, "", "system", "\"A\" 撤回了一条消息"),
        # 正文空但 source_type 能认出 appmsg 子类型：给正确占位，而不是 [空消息]
        ("", (57 << 32) + 49, "", "quote", "[引用]"),
        ("", (6 << 32) + 49, "", "file", "[文件]"),
        ("", (62 << 32) + 49, "", "system", "[系统消息]"),
    ]
    for raw, source_type, hint, want_kind, want_text in cases:
        out = render_message(raw, source_type=source_type, kind_hint=hint)
        label = repr(raw)[:42]
        ok(out["kind"] == want_kind, label + " -> kind=%s" % want_kind)
        if want_text is not None:
            ok(out["text"] == want_text, label + " -> text=%r（实得 %r）"
               % (want_text, out["text"][:60]))
        ok(out["content_raw"] == ("" if raw is None else raw),
           label + " -> raw 原样保留")

    # bytes / 坏编码 / 任意对象：不崩，raw 仍是可读文本
    for raw in (b"<msg><img/></msg>", b"\xff\xfe\x00bad", 12345, {"x": 1}):
        try:
            out = render_message(raw)
            ok(isinstance(out.get("text"), str) and bool(out["text"]),
               "异常对象 %r -> 有可读 text" % (type(raw).__name__,))
        except Exception as exc:                 # noqa: BLE001
            ok(False, "异常对象 %r 抛了 %s" % (type(raw).__name__, exc))

    # 超长文本：text 截断、raw 不截断
    huge = "长" * (MAX_TEXT_CHARS + 100)
    out = render_message(huge)
    ok(len(out["text"]) <= MAX_TEXT_CHARS, "超长文本 text 被截断（%d）" % len(out["text"]))
    ok(out["text"].endswith("…"), "截断有省略号")
    ok(out["content_raw"] == huge, "超长文本 raw 不截断")


def test_nested_quote():
    print("\n8) 多层引用：层数有上限，不递归爆炸")
    xml = "<msg><img/></msg>"
    for i in range(7):
        xml = ("<msg><appmsg><title>L%d</title><type>57</type><refermsg>"
               "<type>%d</type><displayname>N</displayname><content>%s</content>"
               "</refermsg></appmsg></msg>"
               % (i, 3 if i == 0 else 49,
                  xml.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")))
    out = render_message(xml)
    ok(out["kind"] == "quote", "7 层引用 -> kind=quote")
    ok(out["text"].count("↳") == 1, "只展开一层被引用内容（不无限套娃）")
    ok("[引用]" in out["text"], "引用文案有 [引用] 标记")
    ok(out["content_raw"] == xml, "多层引用 raw 原样保留")


# ------------------------------------------------------------------ 主入口
def run():
    print("=" * 72)
    print("pool.tests_render —— 微信消息 XML 归一化（离线）")
    print("=" * 72)
    try:
        samples = load_samples()
    except Exception as exc:                     # noqa: BLE001
        print("[FAIL] 读取 fixture 失败：%s" % exc)
        return 1
    test_fixture_shape(samples)
    test_text_and_raw(samples)
    test_media(samples)
    test_quote(samples)
    test_system(samples)
    test_never_shows_xml(samples)
    test_edges()
    test_nested_quote()
    print("")
    if RESULTS["fail"]:
        print("[FAIL] 共 %d 项（通过 %d / 失败 %d）"
              % (RESULTS["pass"] + RESULTS["fail"],
                 RESULTS["pass"], RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    print("[OK] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
