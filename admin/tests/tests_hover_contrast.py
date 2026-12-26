# -*- coding: utf-8 -*-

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


def main() -> int:
    c20 = (WEB / "css" / "20-components.css").read_text(encoding="utf-8")
    c25 = (WEB / "css" / "25-pages-data.css").read_text(encoding="utf-8")
    c95 = (WEB / "css" / "95-page-inline.css").read_text(encoding="utf-8")
    prompts = (WEB / "js" / "pages" / "56-prompts.js").read_text(encoding="utf-8")

    check("button:hover{background:var(--btn-primary-bg-hover)}" in c20,
          "主按钮的实底 hover 规则还在（这是全局基座，别删）")
    check("button.link:hover{background:transparent" in c20,
          "① 文字按钮 button.link 的 hover 显式写 transparent")
    check('.pr-gchip:hover{background:var(--surface-2)' in c95,
          "② 群胶囊 hover 用浅底（不是主按钮蓝）")
    check(".pr-gchip.is-on:hover{background:var(--brand-soft)" in c95,
          "② 选中的胶囊 hover 仍是品牌软底")
    # 2026-12-06 第二轮：知识库群卡不再自写 hover 底色，统一走 20-components 那条组规则
    check(".kb-gcard:hover{background:" not in c25,
          "③ 知识库群卡不自写悬停底色（统一吃 --row-hover）")
    check(".log-row-copy:hover{background:rgba(15,23,42,.92)" in c25,
          "④ 终端行内复制按钮 hover 保持深色底（不是蓝）")
    check('<button type="button" class="pr-gchip' in prompts,
          "群胶囊确实是 <button>（所以必须有上面那条 hover 兜底）")


    # ---------------- 条目悬停：唯一实现（2026-12-06 第二轮）
    c60 = (WEB / "css" / "60-context.css").read_text(encoding="utf-8")
    c65 = (WEB / "css" / "65-context-v2.css").read_text(encoding="utf-8")
    base_css = (WEB / "css" / "00-base.css").read_text(encoding="utf-8")
    theme_css = (WEB / "css" / "05-theme.css").read_text(encoding="utf-8")
    check("--row-hover:" in base_css and "--row-hover:" in theme_css,
          "条目悬停色是令牌 --row-hover（两套主题各一个值）")
    check("--row-hover:rgba(37,99,235,.06)" in base_css,
          "浅色主题的悬停色够可见（6% 品牌蓝，不是原来的 3.5% 黑）")
    check(".kl-row:hover," in c20 and "#kbRows tr.kb-row-click:hover," in c20
          and ".kb-mini:hover," in c20 and ".kb-gcard:hover," in c20
          and ".ctxv2-row:hover," in c20 and ".ctxv2-trace-row:hover," in c20
          and ".ctxv2-kb:hover," in c20 and ".ctxv2-inj:hover," in c20 and ".msg:hover," in c20 and ".ud-ctx:hover{background:var(--row-hover)}" in c20,
          "可点条目悬停只有一条规则（20-components 顶部，选择器成组列出）")
    check(".ctxv2-step:hover," in c20,
          "工具两步卡片（.ctxv2-step）也吃同一份悬停令牌，不自己写背景")
    check(".kl-row:hover{background:var(--panel2)" not in c25,
          "收录日志行不再自己写一种悬停色")
    check(".kb-gcard:hover{background:" not in c25 and ".kb-mini:hover{background:" not in c25,
          "知识库卡片不再只改阴影 / 自写底色")
    check(".ctxv2-row:hover{background:" not in c65 and ".ctxv2-trace-row:hover{background:" not in c65
          and ".ctxv2-kb:hover{background:" not in c65,
          "上下文命中行 / 知识条不再自写悬停色（统一吃令牌）")
    doc = (BASE / "docs" / "设计系统规范.md").read_text(encoding="utf-8")
    check("### 11.25" in doc and "幽灵按钮" in doc,
          "规范 §11.25 记着这条规矩（幽灵按钮必须显式写 hover 背景）")

    print("")
    print("\n".join("  [OK] " + n for n in OK))
    print("\n".join("  [FAIL] " + n for n in BAD))
    print("")
    print("[%s] 共 %d 项检查通过%s" % ("OK" if not BAD else "FAIL", len(OK),
                                   ("" if not BAD else "，%d 项失败" % len(BAD))))
    return 1 if BAD else 0


if __name__ == "__main__":
    raise SystemExit(main())
