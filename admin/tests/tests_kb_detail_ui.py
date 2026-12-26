# -*- coding: utf-8 -*-
"""admin/tests_kb_detail_ui.py —— 知识库「点分类卡片进去」浏览器回归（2026-12-06）。

跑法：PYTHONUTF8=1 python -m admin.tests.tests_kb_detail_ui
依赖：playwright + chromium（缺失则 SKIP，不算失败）；只读 admin/web/ 静态文件。
隔离：本测试起 127.0.0.1:0 的假后端（内存数据），不启动机器人、不连微信、
     不绑定 8789/8799、不写任何 data/。

为什么有这套：2026-12-05 的「设计令牌」重构把 #kbDetailView / #kbGroupView /
#kbGroupCrumb 的初始隐藏从 `style="display:none"` 换成了 `class="u-hidden"`，
但 JS（20-kb.js 的 kbSetView / renderKbGroups / renderKbCrumb）仍然只写内联
display。内联写成 '' 之后 class 的 display:none 继续生效 —— 点任何一张卡片进去，
一级页被隐藏、二级页也显示不出来，整页只剩页脚。

覆盖：
  1. 静态契约：被 JS 用内联 display 开关的元素不许再挂 class="u-hidden"
     （知识库二级页 / 子类卡片 / 面包屑 + 各处「加载更多」+ 设置页折叠区）
  2. 浏览器：点「群里的梗」卡片 -> 二级页可见、标题对、3 条条目渲染、0 pageerror
  3. 浏览器：点「番剧」卡片 -> 子类卡片可见（2 部作品）-> 点一部 -> 条目列表 + 面包屑
"""
from __future__ import annotations

import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

BASE = Path(__file__).resolve().parents[2]
WEB = BASE / "admin" / "web"
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

RESULTS = {"pass": 0, "fail": 0, "skip": 0}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def ok_skip(msg):
    RESULTS["skip"] += 1
    print("  [SKIP] " + msg)


# ------------------------------------------------------------------ 假数据
# 群里的梗：3 条，不带 <前缀>:<值>，进二级页直接是条目列表
# 番剧：3 条，tags 里 番剧:咒术回战 x2 / 番剧:JOJO x1 -> 二级页先出「子类卡片」
KB_ROWS = {
    "群里的梗": [
        {"id": 1, "category": "群里的梗", "title": "梗一", "snippet": "梗一的摘要",
         "tags": "得意,嘲讽", "source": "manual", "enabled": True,
         "group_id": "", "created_at": 100, "updated_at": 200, "content_len": 10},
        {"id": 2, "category": "群里的梗", "title": "梗二", "snippet": "梗二的摘要",
         "tags": "得意", "source": "extracted", "enabled": True,
         "group_id": "", "created_at": 101, "updated_at": 201, "content_len": 10},
        {"id": 3, "category": "群里的梗", "title": "梗三", "snippet": "梗三的摘要",
         "tags": "嘲讽", "source": "manual", "enabled": False,
         "group_id": "", "created_at": 102, "updated_at": 202, "content_len": 10},
    ],
    "番剧": [
        {"id": 11, "category": "番剧", "title": "咒术回战 梗甲", "snippet": "甲",
         "tags": "番剧:咒术回战,梗", "source": "manual", "enabled": True,
         "group_id": "", "created_at": 110, "updated_at": 210, "content_len": 10},
        {"id": 12, "category": "番剧", "title": "咒术回战 梗乙", "snippet": "乙",
         "tags": "番剧:咒术回战,梗", "source": "manual", "enabled": True,
         "group_id": "", "created_at": 111, "updated_at": 211, "content_len": 10},
        {"id": 13, "category": "番剧", "title": "JOJO 梗丙", "snippet": "丙",
         "tags": "番剧:JOJO,梗", "source": "manual", "enabled": True,
         "group_id": "", "created_at": 112, "updated_at": 212, "content_len": 10},
    ],
}


def _blocks():
    blocks = []
    for cat, rows in KB_ROWS.items():
        srcs = {}
        for r in rows:
            srcs[r["source"]] = srcs.get(r["source"], 0) + 1
        blocks.append({
            "category": cat, "count": len(rows),
            "enabled": sum(1 for r in rows if r["enabled"]),
            "updated_at": max(r["updated_at"] for r in rows),
            "preview": [],
            "scopes": [{"group_id": "", "label": "全局", "sandbox": False,
                        "count": len(rows)}],
            "sources": [{"source": k, "count": v} for k, v in srcs.items()],
        })
    blocks.sort(key=lambda b: (-b["count"], b["category"]))
    return {
        "blocks": blocks,
        "total": sum(len(v) for v in KB_ROWS.values()),
        "category_count": len(blocks),
        "scopes": [{"group_id": "", "label": "全局", "sandbox": False,
                    "count": sum(len(v) for v in KB_ROWS.values())}],
        "account_scope": {"scoped": False, "account_id": "", "display_name": "",
                          "groups": [], "ids": []},
        "note": "",
    }


def _kb_list(category):
    rows = [dict(r) for r in KB_ROWS.get(category, [])]
    src_agg = {}
    for r in rows:
        src_agg[r["source"]] = src_agg.get(r["source"], 0) + 1
    tag_agg = {}
    for r in rows:
        for t in str(r.get("tags") or "").split(","):
            t = t.strip()
            if t:
                tag_agg[t] = tag_agg.get(t, 0) + 1
    return {
        "items": rows, "count": len(rows), "query": "", "category": category,
        "sources": [{"source": k, "count": v} for k, v in src_agg.items()],
        "source": "", "enabled_filter": "", "sort": "",
        "tags": [{"tag": k, "count": v} for k, v in tag_agg.items()],
        "tag": "", "tag_total": len(rows), "bulk_notes": {},
        "group_id": "", "scope": "all",
        "categories": sorted(KB_ROWS.keys()),
        "account_scope": {"scoped": False, "account_id": "", "display_name": "",
                          "groups": [], "ids": []},
        "outside_account": False, "outside_note": "", "members": [],
    }


def _status_payload(port):
    return {
        "account": "a1", "generation": 1, "login_state": "ready", "readonly": False,
        "readonly_reason": "", "readonly_guard": False, "login_account": "wxid_a",
        "account_state": "ready", "boot_readonly_reason": "",
        "bot_name": "测试机器人", "pid": 4321, "uptime_sec": 1, "uptime_text": "1 秒",
        "started_at": int(time.time()) - 1,
        "web": {"host": "127.0.0.1", "port": port},
        "groups": [], "health": [], "health_total": 0, "health_ok": 0,
        "kb_total": sum(len(v) for v in KB_ROWS.values()),
        "kb_enabled": sum(1 for rows in KB_ROWS.values() for r in rows if r["enabled"]),
        "usage_today": {"total_tokens": 0}, "usage_available": False,
        "model": "test-model", "ai_base_url": "", "sender_mode": "test",
        "persona_len": 0, "name_aliases": [],
        "watchdog": {"armed": False, "beats": 0, "timeout": 15, "grace": 10,
                     "idle_sec": 0, "pending": False},
        "logs": {"count": 0, "capacity": 2000},
    }


# ------------------------------------------------------------------ 假后端
def _server():
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _raw(self, path, ctype):
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _path(self):
            return (self.path or "/").split("?")[0]

        def _query(self, name, default=""):
            m = re.search(r"[?&]" + re.escape(name) + r"=([^&]*)", self.path or "")
            return unquote(m.group(1)) if m else default

        def do_GET(self):                                  # noqa: N802
            p = self._path()
            if p == "/":
                return self._raw(WEB / "index.html", "text/html; charset=utf-8")
            if p.startswith("/js/") or p.startswith("/css/"):
                _fp = WEB / p.lstrip("/")
                return self._raw(_fp, ("application/javascript; charset=utf-8"
                                       if _fp.suffix == ".js" else "text/css; charset=utf-8"))
            if p == "/api/status":
                return self._send(_status_payload(self.server.server_port))
            if p == "/api/accounts":
                return self._send({"selected": "a1", "logged_in": True, "accounts": [{
                    "id": "a1", "display_name": "助手乙", "subject_id": "wxid_a",
                    "state": "ready", "can_send": True, "can_read": True,
                    "error_code": "", "groups_count": 0, "avatar": ""}]})
            if p == "/api/groups":
                return self._send({"items": []})
            if p == "/api/asset_version":
                return self._send({"v": "kb-detail-ui-test"})
            if p == "/api/launcher/status":
                return self._send({"running": True, "pid": 4321,
                                   "port": self.server.server_port,
                                   "state": "running", "message": "", "actions": []})
            if p == "/api/forge":
                return self._send({"heartbeat": {}, "stat": {}})
            if p == "/api/kb/blocks":
                return self._send(_blocks())
            if p == "/api/kb":
                return self._send(_kb_list(self._query("category", "")))
            if p.startswith("/api/kb/"):
                try:
                    kid = int(p.rsplit("/", 1)[1])
                except ValueError:
                    return self._send({"detail": "not found"}, 404)
                for rows in KB_ROWS.values():
                    for r in rows:
                        if r["id"] == kid:
                            item = dict(r)
                            item["content"] = "正文" + r["title"]
                            return self._send({"item": item})
                return self._send({"detail": "not found"}, 404)
            return self._send({})

        def do_POST(self):                                 # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            p = self._path()
            if p == "/api/heartbeat":
                return self._send({"watchdog": {"armed": False, "beats": 0,
                                                "timeout": 15, "grace": 10,
                                                "idle_sec": 0, "pending": False}})
            return self._send({"ok": True})

        def do_PUT(self):                                  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            return self._send({"ok": True})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


# ------------------------------------------------------------------ 1) 静态契约
def static_checks():
    print("\n1) 静态契约：内联 display 开关的元素不许挂 class=\"u-hidden\"")
    html = (WEB / "index.html").read_text(encoding="utf-8")
    # JS 用 style.display 开关这些节点；class="u-hidden" 的 display:none 会一直压过
    # 内联的 ''（= 清掉内联），于是它们永远显示不出来。
    must_be_inline = [
        "kbDetailView", "kbGroupView", "kbGroupCrumb",
        "klMore", "prMore", "udMore", "stMore",
        "aiDisabledToggle", "aiDisabledSection",
    ]
    for eid in must_be_inline:
        m = re.search(r"<[^>]*\bid=\"" + re.escape(eid) + r"\"[^>]*>", html)
        if not m:
            ok(False, "#%s 在 index.html 里存在" % eid)
            continue
        tag = m.group(0)
        ok("u-hidden" not in tag, "#%s 不带 class=\"u-hidden\"（否则永远显示不出来）" % eid)
        ok("display:none" in tag,
           "#%s 初始隐藏走内联 display（和 JS 同一个开关）" % eid)
    # 反向契约：静态永远隐藏的东西仍可用 utility class（别把工具类整个废掉）
    ok('id="stFile"' in html and 'class="u-hidden"' in
       re.search(r"<[^>]*id=\"stFile\"[^>]*>", html).group(0),
       "stFile（只用于 .click()，从不显示）仍用 class=\"u-hidden\"")


# ------------------------------------------------------------------ 2/3) 浏览器
def browser_checks():
    print("\n2) 浏览器：点分类卡片 -> 二级页可见 + 条目渲染")
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:                                # noqa: BLE001
        ok_skip("playwright 不可用：%s" % exc)
        return

    srv = _server()
    base = "http://127.0.0.1:%d" % srv.server_port
    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(headless=True)
            except Exception as exc:                        # noqa: BLE001
                ok_skip("chromium 启动失败：%s" % exc)
                return
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(base + "/#kb", wait_until="domcontentloaded")
            page.wait_for_selector('#kbBlocks [data-cat="群里的梗"]', state="visible")
            ok(page.eval_on_selector("#kbDetailView", "e => getComputedStyle(e).display") == "none",
               "初始：#kbDetailView 是隐藏的")

            page.click('#kbBlocks [data-cat="群里的梗"]')
            page.wait_for_function(
                "() => { var e = document.querySelector('#kbDetailView');"
                " return e && getComputedStyle(e).display !== 'none'; }")
            ok(page.is_visible("#kbDetailView"), "点「群里的梗」：#kbDetailView 真的显示出来了")
            ok(page.inner_text("#kbCatTitle").strip() == "群里的梗",
               "二级页标题 = 群里的梗（实际 %r）" % page.inner_text("#kbCatTitle").strip())
            page.wait_for_selector("#kbRows tr[data-edit-row]", state="visible")
            n = page.eval_on_selector_all("#kbRows tr[data-edit-row]", "els => els.length")
            ok(n == 3, "条目列表渲染 3 行（实际 %d）" % n)
            first = page.eval_on_selector("#kbRows tr[data-edit-row] .kb-content",
                                          "e => e.textContent")
            ok("梗" in (first or ""), "第一行有正文摘要（实际 %r）" % (first or ""))

            print("\n3) 浏览器：番剧分类 -> 子类卡片 -> 点一部作品 -> 条目 + 面包屑")
            page.goto(base + "/#kb", wait_until="domcontentloaded")
            page.wait_for_selector('#kbBlocks [data-cat="番剧"]', state="visible")
            page.click('#kbBlocks [data-cat="番剧"]')
            page.wait_for_selector("#kbGroupView", state="visible")
            ok(page.is_visible("#kbGroupView"), "番剧：#kbGroupView（子类卡片）显示出来了")
            cards = page.eval_on_selector_all("#kbGroupCards [data-kbg]", "els => els.length")
            ok(cards == 2, "子类卡片 2 张（实际 %d）" % cards)
            ok("跳过" not in page.inner_text("#kbGroupHint") and
               "作品" in page.inner_text("#kbGroupTitle"),
               "卡片标题按「作品」分组（实际 %r）" % page.inner_text("#kbGroupTitle"))
            page.click('#kbGroupCards [data-kbg="咒术回战"]')
            page.wait_for_selector("#kbGroupCrumb", state="visible")
            ok(page.is_visible("#kbGroupCrumb"), "点作品后：#kbGroupCrumb（面包屑）显示出来了")
            n2 = page.eval_on_selector_all("#kbRows tr[data-edit-row]", "els => els.length")
            ok(n2 == 2, "咒术回战组 = 2 条（实际 %d）" % n2)

            ok(not errors, "全程 0 pageerror%s" % ("" if not errors else "：" + " | ".join(errors)))
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def main():
    static_checks()
    browser_checks()
    print("\n—— 知识库二级页浏览器回归：%d 通过 / %d 失败 / %d 跳过"
          % (RESULTS["pass"], RESULTS["fail"], RESULTS["skip"]))
    return 0 if RESULTS["fail"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
