# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
from web_bundle import web_js_text, web_css_text, web_js_files, node_check_all  # noqa: E402
os.environ.setdefault("WXBOT_TEST", "1")

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

import prompts.prompt_log as pl                             # noqa: E402
from llm.brain import _kb_inject_payload, _KB_INJECT_TEXT_MAX  # noqa: E402

RESULTS = {"pass": 0, "fail": 0}
WEB = BASE / "admin" / "web"


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


# ============================================================
# 1) payload 结构
# ============================================================
def case_payload():
    print("\n1) _kb_inject_payload：元数据 + 正文（截 3000 字）")
    prof = [{"id": 11, "category": "人物画像", "title": "成员丙", "content": "画像正文" * 1000}]
    dig = [{"id": 12, "category": "群成员动态", "title": "成员丙 · 2026-10", "content": "动态"}]
    p = _kb_inject_payload(prof, dig, kb_chars=4321)
    ok(p["kb_chars"] == 4321, "kb_chars 原样带上")
    a = p["profiles"][0]
    ok(a["id"] == 11 and a["category"] == "人物画像" and a["title"] == "成员丙", "条目元数据齐全")
    ok(a["chars"] == 4000, "chars = 原文长度（不是截断后的）")
    ok(len(a["text"]) == _KB_INJECT_TEXT_MAX, "正文截到 3000 字（记录文件不被撑大）")
    ok(p["digests"][0]["title"] == "成员丙 · 2026-10", "动态条目同样带上")
    empty = _kb_inject_payload([], [], 0)
    ok(empty == {"profiles": [], "digests": [], "kb_chars": 0}, "空输入返回空结构")
    ok(_kb_inject_payload(None, None)["profiles"] == [], "None 输入也不炸")


# ============================================================
# 2) prompt_log：写进记录 + 新轮清空
# ============================================================
def _read_last(path: Path):
    files = sorted(path.glob("*.jsonl"))
    if not files:
        return None
    lines = files[-1].read_text(encoding="utf-8").splitlines()
    return json.loads(lines[-1]) if lines else None


def case_record():
    print("\n2) prompt_log：record 带上 kb_inject；新的一轮自动清空")
    tmp = Path(tempfile.mkdtemp(prefix="wxb-inj-"))
    try:
        pl.configure(enabled=True, directory=str(tmp))
        payload = _kb_inject_payload(
            [{"id": 11, "category": "人物画像", "title": "成员丙", "content": "画像正文"}],
            [{"id": 12, "category": "群成员动态", "title": "成员丙 · 2026-10", "content": "动态"}],
            kb_chars=99)
        with pl.request_scope("t"):
            pl.KB_INJECT.set(payload)
            pl.record(kind="reply", ok=True, model="m-test", request_id="")
        pl.flush(3.0)
        rec = _read_last(tmp)
        ok(rec is not None, "记录写出来了")
        inj = (rec or {}).get("kb_inject") or {}
        ok(inj.get("kb_chars") == 99, "记录带 kb_chars")
        ok((inj.get("profiles") or [{}])[0].get("title") == "成员丙", "记录带画像条目（可点开预览）")
        ok((inj.get("digests") or [{}])[0].get("category") == "群成员动态", "记录带动态条目")
        # 新的一轮（request_scope 进入时会清空）-> 不许串上一轮
        with pl.request_scope("t2"):
            pl.record(kind="reply", ok=True, model="m-test", request_id="")
        pl.flush(3.0)
        rec2 = _read_last(tmp)
        ok("kb_inject" not in (rec2 or {}), "新的一轮不带上一轮的注入明细（防串）")
    finally:
        try:
            pl.stop(1.0)
        except Exception:                                    # noqa: BLE001
            pass
        pl.configure(enabled=False)
        shutil.rmtree(tmp, ignore_errors=True)


# ============================================================
# 3) 前端契约
# ============================================================
def case_frontend():
    print("\n3) 前端：② 最上面「照旧注入」分组（v2 上下文弹窗的「检索注入」页）")
    js = web_js_text(WEB)
    css = web_css_text(WEB)
    # 🔴 2026-12-06（单一实现 · 方案 A · ctx-single）：上下文弹窗已收敛到 js/modals/context/10-v2.js
    #    （.ctxv2-*）。旧渲染器（10-context.js 的 promptInjectHtml / prHitHtml / .pr-inj 那一套）
    #    整块删除 —— 下面几条断言改成**同一用户契约的 v2 等价物**，不是把断言删掉：
    #      旧 function promptInjectHtml -> 新 function injectHtml(m)
    #      旧 prHitHtml(r)             -> 新 function hitRow(it, rank)（同样是条目行）
    #      旧 .pr-inj / .pr-inj-tag     -> 新 .ctxv2-inj / .ctxv2-grp（分组标题 + 分组旁注）
    ok("function injectHtml(m)" in js, "有 v2 的 injectHtml()（= 旧 promptInjectHtml 的等价物）")
    ok("kb_inject" in js, "前端读 record.kb_inject")
    ok("照旧注入 · 不依赖检索" in js, "分组标注「照旧注入 · 不依赖检索」")
    ok("人物画像 · 这一轮注入了谁" in js and "群成员动态 · 这些人最近在干嘛" in js,
       "两个分组标题都在")
    ok("function hitRow(it, rank)" in js and 'data-kb="' in js and "去知识库改" in js,
       "条目行仍是 hitRow()：点条目看内容 / data-kb 去知识库改（= 旧 prHitHtml(r) 的等价物）")
    ok("见「① 完整的上下文」对应分节" not in js, "旧的「见①」文案已移除")
    ok(".ctxv2-inj{" in css and ".ctxv2-inj .tt" in css and ".ctxv2-grp span" in css,
       "样式表有注入行 + 分组旁注样式（= 旧 .pr-inj / .pr-inj-tag）")
    _st, _bad = node_check_all(WEB)
    if _st is None:
        print("  [SKIP] 没装 node，跳过语法校验")
    else:
        ok(_st, "node --check 全部 %d 个 js 通过" % len(web_js_files(WEB)))


# ============================================================
# 4) 「完整请求」入口（2026-10-19 用户第二问；2026-12-06 换成 v2 等价断言）
# ============================================================
def case_raw_request():
    print("\n4) 完整请求（按发送顺序）：v2 的「完整请求上下文」入口 + 右栏 原文/JSON")
    js = web_js_text(WEB)
    css = web_css_text(WEB)
    # 🔴 2026-12-06（单一实现 · 方案 A · ctx-single）：旧版把「完整请求」做成卡片里一行行展开的
    #    .pr-raw 表格 + data-prdrop 折叠按钮；v2 把它做成**卡片头那颗入口 + 右侧详情面板**
    #    （data-full -> fullMessages，tab = 美化 / 原文 / JSON / 请求 JSON）。
    #    用户契约不变：仍能按 messages 数组顺序看完整请求、仍有「原文」页、仍能关掉回到卡片。
    ok("function fullMessages(m, kind, tab)" in js,
       "有 v2 的 fullMessages()（messages 原样按顺序渲染，= 旧 prRawRequestHtml 的等价物）")
    ok("完整请求上下文" in js, "卡片头有「完整请求上下文」入口（原「完整请求（按发送顺序）」）")
    ok("msgs = (m.plan ? m.plan.msgs : [])" in js,
       "规划器那一页的完整请求也走同一入口（kind=plan）")
    ok("'raw','原文'" in js, "右栏有「原文」页（带分隔的 messages = 旧「带分隔的完整原文」）")
    ok('data-full="' in js, "入口按调用号打开（data-full，取代旧 data-prdrop 折叠按钮）")
    ok("'req','请求 JSON'" in js, "右栏还有「请求 JSON」页（老记录没有 request 时明说）")
    ok("state.tab = tabEl.getAttribute('data-tab'); state.insp=null;" in js,
       "切回卡片 tab 会清掉右栏详情（= 旧「收起完整请求列表」的可收起语义）")
    ok(("旧记录含原始 XML" not in js and "不改写历史" not in js
        and "这条记录里还有" not in js),
       "不做「旧记录 XML」标注（用户 2026-10-19 明确要求去掉：本身不需要）")
    ok("function msgText(m)" in js,
       "每行用 v2 的 msgText() 取正文（兼容 vision 的数组 content，= 旧 promptMsgText 的等价物）")
    ok(".ctxv2-pre{" in css and ".ctxv2-fullmsg" in css,
       "样式表有完整请求正文 + 行样式（= 旧 .pr-raw-row / .pr-raw-role）")
    _st2, _bad2 = node_check_all(WEB)
    if _st2 is not None:
        ok(_st2, "node --check 全部 js 通过（完整请求这轮）")


def main():
    case_payload()
    case_record()
    case_frontend()
    case_raw_request()
    print("\n[%s] 共 %d 项检查通过，%d 项失败" % (
        "OK" if not RESULTS["fail"] else "FAIL", RESULTS["pass"], RESULTS["fail"]))
    return 1 if RESULTS["fail"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
