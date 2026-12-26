# -*- coding: utf-8 -*-

from __future__ import annotations

import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
from web_bundle import web_css_text                            # noqa: E402

CSS = (BASE / "admin" / "web" / "css" / "90-pages-polish.css").read_text(encoding="utf-8")
ALL_CSS = web_css_text(BASE / "admin" / "web")
RESULTS = {"pass": 0, "fail": 0}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def main() -> int:
    print("=" * 72)
    print("admin/tests_persona_layout.py —— 人设页换卡不跳的高度契约")
    print("=" * 72)
    print("\n1) 页头不许被 flex 挤扁")
    ok("#page-persona > .page-head{flex:none}" in CSS,
       "页头 flex:none（换成普通子项 -> 右栏内容一长就把它挤短 12px，分栏跟着跳）")
    ok("#page-persona > .page-head" in CSS and "flex-shrink" not in CSS.split("#page-persona > .page-head")[1][:120],
       "页头没有另写 flex-shrink（只保留 flex:none 一个来源）")

    print("\n2) 分栏高度必须确定（只拿剩余空间，不跟内容长")
    ok("#personaSplit{flex:1 1 auto;min-height:0;height:0;" in CSS,
       "分栏 height:0 + flex-grow：高度 = 剩余空间，与右栏内容多少无关")
    ok("#personaSplit{flex:1 1 auto;min-height:0;height:auto;" not in CSS,
       "没有退回 height:auto（那正是 696 <-> 708 跳动的来源）")

    print("\n3) 滚动发生在右栏内部，不动页面")
    ok("#personaSplit > #personaDetail{height:100%;overflow:auto;" in CSS,
       "右栏 height:100% + overflow:auto（长文在自己里面滚）")
    ok("#personaMenu{height:100%;max-height:none;overflow:auto;" in CSS,
       "左栏同样 height:100%（两栏等高，换卡不动）")

    print("\n4) 规则只落在人设页，不许污染全站")
    ok("#page-persona > .page-head{flex:none}" not in ALL_CSS.replace(CSS, ""),
       "这条只写在 90-pages-polish.css 的人设段里（没有第二份）")

    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
