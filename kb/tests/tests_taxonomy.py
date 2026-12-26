# -*- coding: utf-8 -*-
"""kb/taxonomy 受控词表回归（2026-12-11）。

线上动机：知识库 1,358 条长出 307 个自由标签（185 个只出现一次），混了体裁/作品/作者/
角色/设定/群文化六种语义，还有 forge 把篇名当标签写进来 —— 标签云失去治理作用。
这个测试钉住受控词表的不变式：前缀白名单、值受控、去噪声、去重、排序、forge 不再写篇名。
"""
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from kb import taxonomy                       # noqa: E402
from kb import forge_kb                       # noqa: E402

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)
    print("  [%s] %s" % ("OK" if cond else "FAIL", name))


def case_shape():
    # ① 只输出 <前缀>:<值>；前缀必须是白名单
    for raw in ("小说", "木遥", "云帆纪行", "来源:cs圈", "番剧:咒术回战"):
        out = taxonomy.normalize(raw, category="话题", title="某条")
        ok = bool(out) and all(t.split(":", 1)[0] in taxonomy.PREFIXES and ":" in t
                               for t in taxonomy.split_tags(out))
        check(ok, "规范形态（%r -> %r）" % (raw, out))
    # ② 值里有逗号/空白 -> 拒绝（前端就是按这些字符拆标签的）
    check(taxonomy.make("类型", "小说,诗词") == "", "值里有逗号 -> 拒绝")
    check(taxonomy.make("作品", "云帆 纪行") == "", "值里有空格 -> 拒绝")
    check(taxonomy.make("类型", "字" * 30) == "", "值超长（>24）-> 拒绝")


def case_dimensions():
    check(taxonomy.normalize("小说", category="群友作品", title="x") == "类型:小说",
          "体裁词 -> 类型:")
    check(taxonomy.normalize("木遥", category="云帆纪行", title="木遥") == "",
          "与 title 同名的人物标签 -> 丢（title 已经写了）")
    check(taxonomy.normalize("示例人物55", category="云帆纪行", title="第 3 章") == "角色:示例人物55",
          "人物 -> 角色:")
    check(taxonomy.normalize("作者甲", category="群友作品", title="x") == "作者:成员甲一",
          "「作者甲」是成员甲一的昵称 -> 作者:")
    check(taxonomy.normalize("成员丙", category="群成员动态", title="成员丙 · 2026-09") == "角色:成员丙",
          "群成员动态里的昵称 -> 角色:（被记录的是人，不是作者）")
    check(taxonomy.normalize("成员丙", category="群友作品", title="x") == "角色:成员丙",
          "群友作品里的群友昵称 -> 角色:（他不写作品，不是作者）")
    check(taxonomy.normalize("番剧:咒术回战", category="番剧", title="x") == "作品:咒术回战",
          "番剧:X -> 作品:X")
    check(taxonomy.normalize("番剧梗:会赢的", category="番剧", title="会赢的") == "类型:梗",
          "番剧梗:X（值=条目名）-> 类型:梗")
    check(taxonomy.normalize("来源:cs圈", category="抽象文化", title="x") == "域:cs圈",
          "来源:X -> 域:X")
    check(taxonomy.normalize("类型:角色", category="番剧", title="x") == "类型:人物",
          "类型:角色 -> 类型:人物（值受控）")


def case_noise():

    check(taxonomy.normalize("群成员动态", category="群成员动态", title="x") == "",
          "与分类同名的标签 -> 丢")

    check(taxonomy.normalize("群友作品", category="云帆纪行", title="第 01 章") == "类型:原文",
          "「群友作品」在别的分类里 -> 类型:原文（区分原文与整理稿）")
    # 章节号
    check(taxonomy.normalize("第01章", category="云帆纪行", title="《云帆纪行》第 01 章") == "",
          "章节号标签 -> 丢（title 已经有）")
    # 标题当标签（2026-12-09 那 18 章）
    check(taxonomy.normalize("第一章是这样的", category="群友作品", title="第一章是这样的") == "",
          "与 title 完全同名的标签 -> 丢")
    check(taxonomy.normalize("下半部分", category="群友作品", title="下半部分") == "",
          "续片标题当标签 -> 丢")
    # 正文片段
    out = taxonomy.normalize("我已经0.001秒没有听过", category="抽象文化", title="我已经0.001秒没有……")
    check(out == "", "正文片段 -> 丢")


def case_order_and_dedupe():
    out = taxonomy.normalize("小说,木遥,成员甲一,云帆纪行,来源:cs圈",
                             category="话题", title="某条")
    order = [t.split(":", 1)[0] for t in taxonomy.split_tags(out)]
    check(order == ["作品", "作者", "角色", "类型", "域"],
          "输出按 PREFIXES 排序（得到 %r）" % (order,))
    check(taxonomy.normalize("小说,小说,小说", category="话题", title="x") == "类型:小说",
          "同一个标签重复 -> 只留一个")
    check(taxonomy.normalize("类型:小说,小说", category="话题", title="x") == "类型:小说",
          "受控形态与老形态撞车 -> 只留一个")


def case_explain():
    pairs = [
        ("群成员动态", "群成员动态", "分类名重复"),
        ("第01章", "第 1 章", "章节号"),
        ("我已经0.001秒没有听过", "我已经0.001秒没有……", "未知词"),
    ]
    for tok, title, want in pairs:
        tag, why = taxonomy.explain(tok, category="话题", title=title)
        check(tag == "" and want in why, "explain(%r) 给出原因：%r" % (tok, why))


def case_forge_never_writes_title():
    # 2026-12-09 线上脏数据：18 章小说 -> 18 个一次性标签
    tags = forge_kb.build_tags("第一章是这样的", "小说", author="成员甲一")
    check(tags == "类型:小说,作者:成员甲一", "forge 不再把篇名写进标签（%r）" % (tags,))
    check("第一章是这样的" not in tags, "篇名确实没进标签")
    tags2 = forge_kb.build_tags("随便什么篇名", "诗词")
    check(tags2 == "类型:诗词", "没有作者时只写类型（%r）" % (tags2,))


def case_set_helpers():
    base = "类型:小说,作者:群友"
    check(taxonomy.set_author(base, "成员甲一") == "作者:成员甲一,类型:小说",
          "set_author 换掉旧作者并保持排序")
    check(taxonomy.set_work("类型:小说", "云帆纪行") == "作品:云帆纪行,类型:小说",
          "set_work 补作品维度")


def main():
    print("A) 形态与取值约束")
    case_shape()
    print("B) 六个语义 -> 五个维度")
    case_dimensions()
    print("C) 噪声剔除（分类名/标题/章节号/正文片段）")
    case_noise()
    print("D) 排序与去重")
    case_order_and_dedupe()
    print("E) 丢弃原因可解释")
    case_explain()
    print("F) forge 不再写篇名")
    case_forge_never_writes_title()
    print("G) set_author / set_work")
    case_set_helpers()
    print()
    if BAD:
        print("[FAIL] %d 项失败：%r" % (len(BAD), BAD))
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
