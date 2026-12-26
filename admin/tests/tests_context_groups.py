# -*- coding: utf-8 -*-
"""admin/tests/tests_context_groups.py —— 上下文页「整页按群切换」的结构守卫（v3）

跑法：PYTHONUTF8=1 python -m admin.tests.tests_context_groups
用户需求（2026-12-06，第二/三次澄清）：
  · 「把这个单独可编辑的卡片去掉 可编辑功能直接放在下面的当前摘要全文部分」；
  · 「我切换哪个群 对应的内容就会全部一起切换 最近一次压缩里面的全部内容 下面的上下文内容」；
  · 「为啥会有全部群和另一个群 仪表盘里面明明是两个群切换 也没有所谓的全部群这种东西」。

钉住：
  ① 群切换是页面级一排胶囊，**没有「全部群」**，永远有一个群被选中（默认主群）；
  ② 群胶囊来自**所有配置的群**（/api/groups 或 S.groups），不是"当天有记录的那个"；
  ③ 上下文页不再有「群摘要卡」：没有 #sumList / 水位输入框；只剩 #sumEventBox；
  ④ 编辑入口只有一个，在「最近一次压缩 → 当前摘要全文」；没有压缩记录时用它兜底显示当前摘要；
  ⑤ 切群时列表 / 摘要 / 最近一次压缩 三块一起换；事件绑定委托一次。
"""
from __future__ import annotations

import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

WEB = BASE / "admin" / "web"
OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


def rd(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def main() -> int:
    html = rd(WEB / "index.html")
    prompts = rd(WEB / "js" / "pages" / "56-prompts.js")
    summary = rd(WEB / "js" / "pages" / "49-summary.js")
    events = rd(WEB / "js" / "core" / "70-events.js")
    ctx = rd(WEB / "js" / "modals" / "10-context.js")
    css = rd(WEB / "css" / "95-page-inline.css")

    # ---------------- ① 页面级群切换（没有「全部群」）
    check('id="prGroupChips"' in html, "① 页面顶部有群切换容器 #prGroupChips")
    check('id="prGroup"' not in html, "① 工具栏里那个「按群筛选」下拉已删除")
    chip_fn = prompts.split("function renderPromptGroupChips")[1].split("function ")[0] if "function renderPromptGroupChips" in prompts else ""
    check('data-prgroup="">' not in chip_fn and "全部群</button>" not in chip_fn,
          "① 胶囊里没有空的「全部群」那一颗（用户明确说不要）")
    check("PR.defaultGroup" in prompts, "① 没选过时默认选主群（不是空）")
    check("list.indexOf(cur) < 0" in prompts, "① 当前群不在列表里时自动落到默认群")

    # ---------------- ② 群来源 = 所有配置的群
    check("function ensurePromptGroups" in prompts and "/api/groups" in prompts,
          "② 群胶囊拉 /api/groups（所有配置的群），不是只看当天有记录的")
    check("S.groups" in prompts, "② 有 S.groups 时直接用（与仪表盘同一份）")

    # ---------------- ③ 上下文页不再有群摘要卡
    check('id="sumList"' not in html, "③ 上下文页没有 #sumList（群摘要列表已删）")
    check('id="sumListWrap"' not in html, "③ 没有摘要包装容器")
    for dead in ("sumTrig", "sumKeep", "sumRecent", "sumHit", "prSumToggle"):
        check('id="%s"' % dead not in html, "③ 上下文页没有 #%s（水位/背景只在人设页）" % dead)
    check('id="sumEventBox"' in html, "③ 「最近一次压缩」那一块还在")
    check('#sumList' not in css, "③ CSS 里没有 #sumList 的死规则")
    check(".sum-pick" not in css, "③ 群行按钮的样式已清（元素没了）")
    check("#sumBgList" in css, "③ 人设页那份摘要列表样式保留")

    # ---------------- ④ 编辑入口只一个 + 没有压缩记录时兜底
    # 上下文页：事件块 + 无压缩记录兜底块；人设页后台摘要卡仍用 summaryCard（第三处，合法）
    check(summary.count("data-sumedit=") == 3, "④ 编辑按钮只在事件块/兜底块/人设摘要卡（实际 %d 处）" % summary.count("data-sumedit="))
    check("function summarySingleHtml(" not in summary, "④ 单群摘要卡渲染函数已删")
    _persona_js = (WEB / "js" / "pages" / "21-persona.js").read_text(encoding="utf-8")
    check("summaryCard(" in _persona_js, "④ summaryCard 只剩人设页在用（21-persona 调它）")
    check("这个群还没有压缩记录" in summary, "④ 没有压缩记录时兜底显示当前摘要")
    check("data-sumedit=" in summary.split("function summaryEventHtml")[1].split("function ")[0],
          "④ 编辑按钮就在「当前摘要全文」里")
    check("hostSel !== '#sumBgEvent'" in summary, "④ 人设页那块保持只读（不出现第二个入口）")

    # ---------------- ⑤ 三块一起换 + 委托一次
    for need in ("loadPrompts(true)", "loadSummary()", "loadSummaryEvent('#sumEventBox')"):
        check(need in prompts, "⑤ 切群时刷新：%s" % need)
    # 2026-12-06 晚：逐日扫描换成服务端一次扫完（切群慢 + 切快了丢信息的根治）
    check("/api/prompts/summary_latest?group=" in summary, "⑤ 最近一次压缩走 1 次请求（summary_latest）")
    check("SUM.eventCache" in summary and "ticket('sumEvent:" in summary,
          "⑤ 事件块有按群缓存 + 请求令牌（旧响应不许盖新群）")
    check("function _summaryScan(" not in summary, "⑤ 旧的逐日扫描已删除（不再 14 次请求）")
    check("host._sbound" in summary and "bindSummaryClicks" in summary, "⑤ 摘要区点击委托一次")
    check("host._gbound" in prompts, "⑤ 群胶囊点击委托一次")
    check("#prGroup').addEventListener" not in ctx, "⑤ 不再给已删掉的下拉绑事件")
    check("#sumWinSave').addEventListener" not in events,
          "⑤ 已删的水位按钮不再绑事件（否则 boot 直接报错）")

    print("")
    print("\n".join("  [OK] " + n for n in OK))
    print("\n".join("  [FAIL] " + n for n in BAD))
    print("")
    print("[%s] 共 %d 项检查通过%s" % ("OK" if not BAD else "FAIL", len(OK),
                                   ("" if not BAD else "，%d 项失败" % len(BAD))))
    return 1 if BAD else 0


if __name__ == "__main__":
    raise SystemExit(main())
