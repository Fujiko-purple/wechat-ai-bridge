# -*- coding: utf-8 -*-

from __future__ import annotations

import re
import sys
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
WEB = BASE / "admin" / "web"
HTML = WEB / "index.html"

#: 人设页里必须有的编辑器（各卡的 load/save 按这些 id 绑定，改一个就静默失效）。
#: ⚠️ 2026-10-31（task-19）：工具目录并进 #toolPlanText，原 toolDescBox 已下线 —— 别再找它。
EDITORS = ("personaText", "memCritText", "kbpSysText", "toolPlanText", "tailText")
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr"}

RESULTS = {"pass": 0, "fail": 0}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


class Pages(HTMLParser):
    """真解析：记每个 .page 的起止行、id 出现位置、标签栈是否配平。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list = []          # [(tag, line, cls, id)]
        self.pages: list = []          # [{id, start, end, depth}]
        self.ids: list = []            # [(id, line)]
        self.tabs: list = []           # [(tab, line)]
        self.badges: list = []         # [(badge, line)]
        self.groups: list = []         # [(group, line)]
        self.main_depth = None         # <main> 那一层的深度（v3 的 .page 都直接挂在它下面）
        self.nested = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        line = self.getpos()[0]
        if a.get("id"):
            self.ids.append((a["id"], line))
        if "data-tab" in a:
            self.tabs.append((a["data-tab"], line))
        if "data-badge" in a:
            self.badges.append((a["data-badge"], line))
        if "data-navgroup" in a:
            self.groups.append((a["data-navgroup"], line))
        if tag == "main" and self.main_depth is None:
            self.main_depth = len(self.stack)
        if tag == "div" and "page" in cls.split():
            chain = [s for s in self.stack if s[2] and "page" in s[2].split()]
            if chain:
                self.nested.append((a.get("id"), chain[-1][3], line))
            self.pages.append({"id": a.get("id"), "start": line, "end": None,
                               "depth": len(self.stack), "chain": [s[0] for s in self.stack]})
        if tag not in VOID:
            self.stack.append((tag, line, cls, a.get("id")))

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        line = self.getpos()[0]
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                entry = self.stack[i]
                del self.stack[i:]
                if entry[2] and "page" in entry[2].split():
                    for p in self.pages:
                        if p["end"] is None and p["start"] == entry[1]:
                            p["end"] = line
                            break
                return


def main() -> int:
    print("=" * 72)
    print("admin/tests_web_structure.py —— index.html 结构守卫（html.parser 真解析）")
    print("=" * 72)
    src = HTML.read_text(encoding="utf-8")
    p = Pages()
    p.feed(src)
    p.close()

    print("\n1) .page 拓扑")
    ok(len(p.pages) == 13, "① .page 恰好 13 个（实际 %d）" % len(p.pages))
    ok(not p.nested, "① .page 之间不嵌套" + ("" if not p.nested else "：%s" % p.nested[:3]))
    main_kids = [x["id"] for x in p.pages if p.main_depth is not None
                 and x["depth"] == p.main_depth + 1]
    ok(len(main_kids) == len(p.pages),
       "① 每个 .page 都直接挂在 <main> 下（%d/%d）" % (len(main_kids), len(p.pages)))

    print("\n2) 标签配平与内容越界")
    ok(not p.stack, "③ 全局标签配平（解析完栈为空）" +
       ("" if not p.stack else "：%s" % [s[0] + ":" + str(s[1]) for s in p.stack[-3:]]))
    bad = []
    for a, b in zip(p.pages, p.pages[1:]):
        if a["end"] is None or b["end"] is None:
            continue
        # 页与页之间**只许有注释 / 空行**（v3 每个 .page 前面都有一段说明性注释）。

        between = []
        for raw in src.splitlines()[a["end"]:b["start"] - 1]:
            ln = raw.strip()
            if not ln or ln.startswith("<!--") or ln.startswith("-->") or ln.endswith("-->") \
                    or ln.startswith("<!-- ") or ln.startswith("*"):
                continue
            between.append(ln)
        if between:
            bad.append("%s(结束 %d) 与 %s(开始 %d) 之间有内容：%s"
                        % (a["id"], a["end"], b["id"], b["start"], between[0].strip()[:60]))
    ok(not bad, "② 内容不越界（闭合紧挨下一个 .page）" + ("" if not bad else "：%s" % bad[:3]))

    print("\n3) id 唯一性")
    dup = [k for k, v in Counter(i for i, _ in p.ids).items() if v > 1]
    ok(not dup, "⑤ id 唯一" + ("" if not dup else "：重复 %s" % dup[:8]))

    print("\n4) 人设页编辑器归属")
    persona = next((x for x in p.pages if x["id"] == "page-persona"), None)
    if persona and persona["end"] is not None:
        lines = src.splitlines()
        miss = []
        for eid in EDITORS:
            where = next((i + 1 for i, ln in enumerate(lines) if ('id="%s"' % eid) in ln), 0)
            if not where:
                miss.append(eid + "（HTML 里没有）")
                continue
            if not (persona["start"] < where < persona["end"]):
                miss.append("%s（行 %d 不在 page-persona %d~%d 内）"
                            % (eid, where, persona["start"], persona["end"]))
        ok(not miss, "④ 5 个编辑器都在 #page-persona 里" + ("" if not miss else "：%s" % miss))
    else:
        ok(False, "④ 人设页区间没解析出来")

    print("\n5) 页签 / 徽标 / 分区钩子")
    tabs = [t for t, _ in p.tabs]
    ok(len(tabs) == 13, "⑥ data-tab 恰好 13 个（实际 %d）" % len(tabs))
    ok(len(re.findall(r"data-tab=", src)) == 13,
       "⑥ 全文件 data-tab= 恰好 13 处（分组容器不许叫 data-tab）")
    badges = [b for b, _ in p.badges]
    ok(sorted(badges) == sorted(tabs),
       "⑥ 13 个 data-badge 与 data-tab 一一对应（实际 %d 个）" % len(badges))
    groups = [g for g, _ in p.groups]
    ok(groups == ["public", "account"],
       "⑥ data-navgroup 只有 public / account（实际 %s）" % groups)
    ok('data-subtab' not in src, "⑥ 没有 data-subtab（那是群内玩法子标签的钩子，v3 在 JS 里生成）")

    print("\n6) 裸 Markdown 星号（** 不会渲染）")
    # 判据 = **渲染出来的文本**里不许有 **（HTML 不渲染它，用户会看到两个星号）。
    # 注释里的 ** 不渲染、也不进 DOM —— 不算违规（v3 现有 4 处全在注释里，是合法的）。
    # ⚠️ 别学 v1 那条 `"**" not in html`：它连注释一起扫，注释里写一句强调就红。
    visible = re.sub(r"<!--.*?-->", "", src, flags=re.S)
    hits = [ln.strip()[:70] for ln in visible.splitlines() if "**" in ln]
    ok(not hits, "⑥ 渲染文本里没有裸露的 Markdown 星号" + ("" if not hits else "：%s" % hits[:3]))

    print("")
    print("[%s] 共 %d 项检查通过，%d 项失败"
          % ("OK" if RESULTS["fail"] == 0 else "FAIL", RESULTS["pass"], RESULTS["fail"]))
    return 0 if RESULTS["fail"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
