# -*- coding: utf-8 -*-

import json
import re
import subprocess
import sys
import threading
import time
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE = Path(__file__).resolve().parents[2]
from web_bundle import web_js_text, web_css_text, web_js_files, node_check_all  # noqa: E402
WEB = BASE / "admin" / "web"

RESULTS = {"pass": 0, "fail": 0, "skip": 0}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def skip(msg):
    RESULTS["skip"] += 1
    print("  [SKIP] " + msg)


PUBLIC_TABS = ["dash", "logs", "usage", "kb", "kblog", "prompts",
               "messages", "members", "game", "settings"]
ACCOUNT_TABS = ["persona", "models", "stickers"]


# ------------------------------------------------------------------ 静态结构
class NavParser(HTMLParser):
    """只取 #mainNav 里每个按钮属于哪个 data-navgroup（不执行任何页面脚本）。"""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.in_nav = False
        self.group = None
        self.group_depth = -1
        self.groups = []
        self.items = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "nav" and a.get("id") == "mainNav":
            self.in_nav = True
        if self.in_nav and tag == "div" and a.get("data-navgroup"):
            self.group = a["data-navgroup"]
            self.group_depth = self.depth
            self.groups.append(self.group)
        if self.in_nav and tag == "button" and "data-tab" in a:
            self.items.append((self.group, a["data-tab"]))
        if tag not in self.VOID:
            self.depth += 1

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        self.depth -= 1
        if tag == "nav" and self.in_nav:
            self.in_nav = False
        if self.in_nav and tag == "div" and self.group_depth == self.depth:
            self.group = None
            self.group_depth = -1


def static_checks():
    print("\n1) 静态结构：13 个 data-tab / 两区归属 / 页面标签")
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = web_js_text(WEB)
    css = web_css_text(WEB)

    p = NavParser()
    p.feed(html)
    tabs = [t for _, t in p.items]
    ok(len(tabs) == 13, "index.html 的 #mainNav 里恰好 13 个 data-tab（实际 %d）" % len(tabs))
    ok(len(set(tabs)) == 13, "13 个 data-tab 无重复")
    ok(len(re.findall(r"data-tab=", html)) == 13,
       "全文件 data-tab= 恰好 13 处（没有第 14 个页签钩子）")
    by_group = {}
    for g, t in p.items:
        by_group.setdefault(g, []).append(t)
    ok(p.groups == ["public", "account"], "左栏只有两个分区 data-navgroup=public/account（实际 %s）" % p.groups)
    ok(by_group.get("public") == PUBLIC_TABS,
       "公共区 = 10 个能力页（顺序按设计 §8.2）")
    ok(by_group.get("account") == ACCOUNT_TABS,
       "账号区 = persona / models / stickers 3 个私有页")

    ok('data-gbadge="public"' in html and 'data-gbadge="account"' in html,
       "两区组头都保留自己的活徽标节点")
    ok("当前账号：" in html and 'id="navAcctName"' in html,
       "账号区标题含「当前账号：」+ #navAcctName 占位")
    ok("所有账号共享" in html, "公共区标题含「所有账号共享」")
    ok('id="acctNotice"' in html and 'aria-live="polite"' in html,
       "存在顶部结果条 #acctNotice（role=status / aria-live）")

    ok(html.count('class="page-scope pub"') == 10, "10 个公共页标注「所有账号共享」")
    ok(html.count('class="page-scope acct"') == 3, "3 个账号页标注「仅当前账号」")
    ok(html.count("data-acct-name") == 3, "3 个账号页各有 data-acct-name（随切号更新）")
    ok(html.count("仅当前账号：") == 3, "账号页标签文案为「仅当前账号：…」")

    m = re.search(r"var TAB_SCOPE = \{(.*?)\};", js, re.S)
    ok(bool(m), "app.js 有唯一的 TAB_SCOPE 归属表")
    scope = dict(re.findall(r"(\w+):\s*'(public|account)'", m.group(1) if m else ""))
    expect = {t: "public" for t in PUBLIC_TABS}
    expect.update({t: "account" for t in ACCOUNT_TABS})
    ok(scope == expect, "TAB_SCOPE 与 index.html 的 10+3 归属完全一致")

    # 2026-12-06（用户要求去掉左栏分组折叠）：原来这里钉 NAV_GROUPS 折叠键；
    # 折叠删掉后改成钉「两区仍按 data-navgroup 区分、且不再有折叠实现」。
    ok("function initNavFold" not in js and "NAV_FOLD_KEY" not in js,
       "左栏分组折叠已删除（initNavFold / NAV_FOLD_KEY 都不在）")
    ok("data-navgroup=\"public\"" in html and "data-navgroup=\"account\"" in html,
       "两区仍是 data-navgroup=public / account")
    ok("function acctApplyHotSwitch" in js and "function acctReloadCurrentTab" in js,
       "存在热切局部刷新（acctApplyHotSwitch / acctReloadCurrentTab）")
    hot_branch = ("if (r && r.hot_switched === true) {\n"
                  "        /* 阶段 5：真热切已生效 -> 不 location.reload，局部刷新账号相关数据 */\n"
                  "        acctApplyHotSwitch(r, target);\n"
                  "        return;\n"
                  "      }")
    ok(hot_branch in js, "hot_switched:true 分支只调 acctApplyHotSwitch + return（不 reload）")
    fn = re.search(r"function acctApplyHotSwitch\(.*?\n\}", js, re.S)
    ok(bool(fn) and "location.reload" not in fn.group(0),
       "acctApplyHotSwitch 函数体内没有 location.reload")

    ok(".page-scope.acct" in css and ".acct-notice" in css,
       "分区标签 / 顶部结果条的样式已落地")

    # 阶段 6：设置页的公共工具注册表（列表不写死，读 /api/tools）
    ok('id="toolRegList"' in html and 'id="toolRegRefresh"' in html,
       "设置页有工具注册表容器 #toolRegList + 刷新按钮")
    ok('id="toolRegList" data-loaded="0"' in html, "注册表容器初始 data-loaded=0")
    ok("function loadToolRegistry" in js and "function renderToolRegistry" in js,
       "app.js 有 loadToolRegistry / renderToolRegistry")
    ok("get('/api/tools')" in js, "注册表从 GET /api/tools 读取")
    reg_fn = re.search(r"function renderToolRegistry\(.*?\n\}", js, re.S)
    ok(bool(reg_fn) and not re.search(r"'(search|summary|games|kb|persona|stickers)'",
                                      reg_fn.group(0) if reg_fn else ""),
       "renderToolRegistry 里没有写死任何工具名")
    ok(".toolreg-grid" in css and ".toolreg-card" in css,
       "工具注册表卡片样式已落地")

    print("\n2) JS 语法校验（node --check，逐文件）")
    _st, _bad = node_check_all(WEB)
    if _st is None:
        skip("node 不在 PATH，跳过 JS 语法校验")
    else:
        ok(_st, "node --check 全部 %d 个 js 通过" % len(web_js_files(WEB)))
        for _name, _err in _bad[:3]:
            print("  ✗ %s：%s" % (_name, _err))


# ------------------------------------------------------------------ 浏览器夹具
class State(object):
    def __init__(self):
        self.lock = threading.Lock()
        self.selected = "a1"
        self.switch_error = False
        self.switch_calls = 0
        self.requests = []

    def reset_requests(self):
        with self.lock:
            self.requests = []

    def snapshot(self):
        with self.lock:
            return list(self.requests)

    def set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)


STATE = State()
ACCOUNTS = [
    {"id": "a1", "display_name": "助手乙", "subject_id": "wxid_a", "state": "ready",
     "can_send": True, "can_read": True, "error_code": "", "groups_count": 2, "avatar": ""},
    {"id": "a2", "display_name": "小助手", "subject_id": "wxid_b", "state": "ready",
     "can_send": True, "can_read": True, "error_code": "", "groups_count": 1,
     "avatar": ""},
]


def _status(port):
    with STATE.lock:
        sel = STATE.selected
    return {
        "account": sel, "generation": 1, "login_state": "ready", "readonly": False,
        "readonly_reason": "", "readonly_guard": False, "login_account": "wxid_" + sel,
        "account_state": "ready", "boot_readonly_reason": "",
        "bot_name": "测试机器人", "pid": 4321, "uptime_sec": 1, "uptime_text": "1 秒",
        "started_at": int(time.time()) - 1,
        "web": {"host": "127.0.0.1", "port": port},
        "groups": [], "health": [], "health_total": 0, "health_ok": 0,
        "kb_total": 0, "kb_enabled": 0, "usage_today": {"total_tokens": 0},
        "usage_available": False, "model": "test-model", "ai_base_url": "",
        "sender_mode": "test", "persona_len": 0, "name_aliases": [],
        "watchdog": {"armed": False, "beats": 0, "timeout": 15, "grace": 10,
                     "idle_sec": 0, "pending": False},
        "logs": {"count": 0, "capacity": 2000},
    }


def _tool_registry_payload(sel):
    """GET /api/tools 的假数据：4 public + 2 account（字段与后端 describe() 同构）。"""
    def row(name, scope, source, desc, wired=True, executable=True,
            available=True, reason=""):
        return {
            "name": name, "description": desc, "scope": scope, "effect": "read",
            "category": source, "source": source, "version": "1",
            "parameters": {"type": "object", "properties": {}},
            "wired": wired, "visible": available, "available": available,
            "executable": executable, "available_reason": reason,
            "wire_reason": "" if wired else "backend_not_bound",
            "requires_account": scope == "account", "uses_backend": not wired,
            "tags": [],
        }

    public = [
        row("search", "public", "retrieval", "按关键词检索知识库", wired=False,
            executable=False),
        row("summary", "public", "summary", "读取群聊滚动摘要", wired=False,
            executable=False),
        row("games", "public", "games", "列出群内玩法"),
        row("kb", "public", "kb", "知识查询", wired=False, executable=False),
    ]
    account = [
        row("persona", "account", "persona", "读取当前账号人设"),
        row("stickers", "account", "stickers", "读取当前账号表情选择"),
    ]
    groups = {"public": public, "account": account}
    counts = {"public": 4, "account": 2, "visible": 6, "available": 6, "executable": 3}
    return {
        "items": [], "count": 0, "web_enabled": True,
        "note": "说明取**当前**定义；历史记录只存了工具名",
        "tool_account": sel,
        "registry": {"schema": "tools.v1", "account_id": sel, "groups": groups,
                     "counts": counts, "fingerprint": "f" * 64,
                     "note": "测试夹具：公共工具全号可用；账号工具仅当前账号。"},
        "tools": groups,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "zone-test/1.0"

    def log_message(self, fmt, *args):  # 不往测试输出里灌访问日志
        pass

    def _path(self):
        return urlparse(self.path).path

    def _record(self, method):
        with STATE.lock:
            STATE.requests.append((method, self._path()))

    def _send(self, obj, code=200, ctype="application/json; charset=utf-8"):
        body = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        self._record("GET")
        path = self._path()
        if path in ("/", "/index.html"):
            self._send((WEB / "index.html").read_bytes(), ctype="text/html; charset=utf-8")
        elif path.startswith("/js/") or path.startswith("/css/"):
            # 2026-10-19 结构重构：前端是 /js/**、/css/** 模块树（按 index.html 顺序引用）
            _fp = WEB / path.lstrip("/")
            if _fp.is_file():
                self._send(_fp.read_bytes(),
                           ctype=("application/javascript; charset=utf-8"
                                  if _fp.suffix == ".js" else "text/css; charset=utf-8"))
            else:
                self._send({"ok": False, "error": "not_found"}, code=404)
        elif path == "/api/accounts":
            with STATE.lock:
                sel = STATE.selected
            self._send({"selected": sel, "logged_in": True,
                        "accounts": [dict(a) for a in ACCOUNTS]})
        elif path == "/api/status":
            self._send(_status(self.server.server_port))
        elif path == "/api/asset_version":
            self._send({"v": "zone-test"})
        elif path == "/api/groups":
            self._send({"items": []})
        elif path == "/api/persona":
            with STATE.lock:
                sel = STATE.selected
            text = "人设正文-" + sel
            self._send({"text": text, "length": len(text)})
        elif path == "/api/stickers":
            self._send({"items": [], "vocabulary": [], "builtin_tags": [], "blocks": [],
                        "grand_total": 0, "enabled_count": 0})
        elif path == "/api/ai/settings":
            self._send({"providers": [], "aux": {}, "effort": "", "main": ""})
        elif path == "/api/ai/failover":
            self._send({"providers": [], "chain": [], "today_count": 0, "last": None})
        elif path == "/api/memory_criteria":
            self._send({"text": "", "length": 0})
        elif path == "/api/tool_desc":
            self._send({"text": "", "length": 0})
        elif path == "/api/tools":
            with STATE.lock:
                sel = STATE.selected
            self._send(_tool_registry_payload(sel))
        else:
            self._send({})

    def do_POST(self):
        self._record("POST")
        path = self._path()
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            body = {}
        if path == "/api/account/switch":
            target = str(body.get("account") or "")
            with STATE.lock:
                STATE.switch_calls += 1
                err = STATE.switch_error
                prev = STATE.selected
                if not err:
                    STATE.selected = target
            if err:
                self._send({"detail": {"reason": "hot_switch_failed",
                                       "message": "模拟热切失败：旧运行时未停"}}, 400)
            else:
                self._send({"ok": True, "account": target, "generation": 2,
                            "state": "ready", "previous": prev,
                            "need_restart": False, "hot_switched": True,
                            "restart_required": False, "restart_reasons": [],
                            "hot_switch": {"status": "switched", "runtime": {}}})
        elif path == "/api/heartbeat":
            self._send({"watchdog": {"armed": False, "beats": 1, "timeout": 15,
                                     "grace": 10, "idle_sec": 0, "pending": False}})
        else:
            self._send({"ok": True})


def _start_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def _switch_via_pill(page, target_id):
    """2026-12-05（阶段 3.6）：切换方式从「下拉选值」换成「点胶囊 -> 点浮层里那一行」。
    保护意图一个字没变（切号不 reload / 公共区不重绘 / 失败不刷新），只换操作方式。"""
    page.click("#acctPill")
    page.wait_for_selector("#acctPop.show")
    page.click('#acctPop [data-acct="%s"]' % target_id)

# ------------------------------------------------------------------ 浏览器断言
def browser_checks():
    print("\n3) 浏览器：首屏分区 / 账号名 / 页面标签")
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        skip("playwright 不可用，跳过浏览器验收：%s" % exc)
        return

    srv = _start_server()
    base = "http://127.0.0.1:%d" % srv.server_port
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(headless=True)
            except Exception as exc:  # noqa: BLE001
                skip("chromium 启动失败，跳过浏览器验收：%s" % exc)
                return
            page = browser.new_page()
            init_js = """
              window.__zoneKeep = 'keep';
              window.__zoneReq = [];
              (function () {
                var f = window.fetch;
                window.fetch = function (input, init) {
                  try {
                    var u = (typeof input === 'string') ? input : String(input && input.url || '');
                    window.__zoneReq.push({ path: u.split('?')[0], t: Date.now() });
                  } catch (e) {}
                  return f.apply(this, arguments);
                };
              })();
            """
            page.add_init_script(init_js)
            page.goto(base + "/#settings", wait_until="domcontentloaded")
            page.wait_for_function(
                "document.querySelector('#acctPill') && " +
                 "document.querySelector('#acctPill').getAttribute('data-current') === 'a1'")
            page.wait_for_function("document.querySelector('#navAcctName').textContent === '助手乙'")

            ok(page.eval_on_selector_all("#mainNav [data-tab]", "els => els.length") == 13,
               "浏览器 DOM 里 data-tab 仍是 13")
            ok(page.eval_on_selector_all("[data-tab]", "els => els.length") == 13,
               "全文档没有第 14 个 data-tab")
            groups = page.evaluate("""
              Array.from(document.querySelectorAll('#mainNav [data-navgroup]')).map(function (g) {
                return { zone: g.getAttribute('data-navgroup'),
                         tabs: Array.from(g.querySelectorAll('[data-tab]')).map(function (b) {
                           return b.getAttribute('data-tab'); }) };
              })
            """)
            ok([g["zone"] for g in groups] == ["public", "account"],
               "左栏渲染为公共 / 账号两区")
            ok(groups[0]["tabs"] == PUBLIC_TABS, "公共区 DOM 顺序与设计一致")
            ok(groups[1]["tabs"] == ACCOUNT_TABS, "账号区 DOM 顺序与设计一致")
            ok(page.inner_text("#navAcctName") == "助手乙", "账号区标题显示「当前账号：助手乙」")
            ok("当前账号：助手乙" in page.inner_text("#mainNav"),
               "左侧标题整行含当前账号名")
            ok(page.eval_on_selector_all(".page-scope.pub", "els => els.length") == 10,
               "10 个公共页有归属标签")
            ok(page.eval_on_selector_all(".page-scope.acct", "els => els.length") == 3,
               "3 个账号页有归属标签")
            ok(page.inner_text("#page-settings .page-scope") == "所有账号共享",
               "当前公共页（设置）标注「所有账号共享」")
            ok(page.inner_text("#page-persona .page-scope") == "仅当前账号：助手乙",
               "账号页（人设）标注「仅当前账号：助手乙」")

            # 阶段 6：设置页的公共工具注册表（等异步 GET /api/tools 画完再拍 DOM 快照）
            page.wait_for_function(
                "document.querySelector('#toolRegList') && "
                "document.querySelector('#toolRegList').getAttribute('data-loaded') === '1'")
            ok(page.eval_on_selector_all("#toolRegList [data-tool-name]",
                                        "els => els.length") == 6,
               "工具注册表渲染 6 个工具（4 公共 + 2 账号）")
            ok(page.eval_on_selector_all("#toolRegList [data-tool-scope='public']",
                                        "els => els.length") == 4,
               "公共工具卡片 4 个")
            ok(page.eval_on_selector_all("#toolRegList [data-tool-scope='account']",
                                        "els => els.length") == 2,
               "账号工具卡片 2 个")
            meta_text = page.inner_text("#toolRegMeta")
            ok("公共 4" in meta_text and "账号 2" in meta_text,
               "注册表摘要显示公共 4 / 账号 2（实际：%s）" % meta_text[:80])
            ok("search" in page.inner_text("#toolRegList"),
               "列表内容来自接口（含 search）")

            print("\n4) 浏览器：不按账号过滤的公共页（设置）切号 -> 不 reload、零数据请求")
            # 🔴 2026-12-05（阶段 1.5）这条断言的**保护意图**从「所有公共页零请求」
            #    收窄成「**不按账号过滤**的公共页零请求」——
            #    原来它把「切号后公共页不重拉」当成铁律，但后端 /api/status、/api/groups、
            #    /api/kb、/api/game/*、/api/summary、/api/prompts、/api/messages 都按账号过滤，
            #    不重拉的话页面上还是**旧账号的群和数字**（用户以为没切成功）。
            #    设置页 / 用量统计 / 运行日志不按账号过滤 -> 这里仍然必须零请求（保护意图不变）。
            # 首页 ⑧ 的「表情张数」是**延迟 1.5 秒的一次性请求**（loadHomeStickers）。
            # 等它落地再清请求计数，否则它会跨到切号窗口里，把「零请求」误判成多请求。
            try:
                page.wait_for_function("window.DASH && window.DASH.stickers", timeout=5000)
            except Exception:                                # noqa: BLE001 - 读不到就少一个数
                page.wait_for_timeout(1800)
            before_settings = page.inner_html("#page-settings")
            page.evaluate("window.__zoneReq.length = 0")
            _switch_via_pill(page, "a2")
            page.wait_for_selector("#cfModal.show")
            page.click("#cfOk")
            page.wait_for_function(
                "document.querySelector('#acctNotice').textContent.indexOf('已切换到') >= 0")
            page.wait_for_function("document.querySelector('#navAcctName').textContent === '小助手'")
            reqs = page.evaluate("window.__zoneReq.map(function (r) { return r.path; })")
            allowed = {"/api/account/switch", "/api/accounts", "/api/status",
                       "/api/heartbeat", "/api/asset_version"}
            extra = [u for u in reqs if u.startswith("/api/") and u not in allowed]
            ok(not extra, "设置页（不按账号过滤）切号后零数据请求（实际多出：%s）" % extra)
            ok("/api/tools" not in reqs,
               "切号后没有重新请求 /api/tools（设置页不按账号过滤 -> 不重拉）")
            ok("/api/accounts" in reqs and "/api/status" in reqs,
               "热切后重新拉了 /api/accounts + /api/status")
            ok(page.evaluate("window.__zoneKeep") == "keep", "页面没有 reload（内存标记还在）")
            ok(page.eval_on_selector("#acctPill", "el => el.getAttribute('data-current')") == "a2",
               "账号胶囊已切到新号（data-current）")
            ok(page.inner_text("#navAcctName") == "小助手", "账号区标题已跟随新账号")
            ok(page.inner_text("#page-persona .page-scope") == "仅当前账号：小助手",
               "账号页标签已跟随新账号")
            ok(page.inner_text("#page-settings .page-scope") == "所有账号共享",
               "公共页标签不随账号变化")
            ok(page.inner_text("#acctNotice").find("已切换到「小助手」") >= 0,
               "顶部提示「已切换到小助手」")
            ok(page.get_attribute("#acctNotice", "class").find("ok") >= 0,
               "顶部提示是成功样式")
            ok(page.inner_html("#page-settings") == before_settings,
               "公共区（设置页）DOM 未被切号重绘")

            print("\n5) 浏览器：账号 tab（人设）切号 -> 重新拉数据、标题更新")
            page.click('#mainNav .main-nav-btn[data-tab="persona"]')
            page.wait_for_function("location.hash === '#persona'")
            page.wait_for_function(
                "document.querySelector('#page-persona').classList.contains('active')")
            page.wait_for_timeout(300)
            page.evaluate("window.__zoneReq.length = 0")
            _switch_via_pill(page, "a1")
            page.wait_for_selector("#cfModal.show")
            page.click("#cfOk")
            page.wait_for_function(
                "document.querySelector('#acctNotice').textContent.indexOf('已切换到「助手乙」') >= 0")
            page.wait_for_timeout(400)
            reqs2 = page.evaluate("window.__zoneReq.map(function (r) { return r.path; })")
            ok("/api/persona" in reqs2, "账号区 tab 切号后重新请求 /api/persona")
            ok(page.evaluate("window.__zoneKeep") == "keep",
               "账号区切号同样不 reload")
            ok(page.inner_text("#navAcctName") == "助手乙", "账号区标题回到「助手乙」")
            ok(page.inner_text("#page-persona .page-scope") == "仅当前账号：助手乙",
               "账号页标签回到「仅当前账号：助手乙」")
            ok(page.inner_text("#acctNotice").find("本页已按新账号重新加载") >= 0,
               "提示写明本页已按新账号重新加载")

            print("\n6) 浏览器：切号失败 -> 展示原因、不刷新、账号名不变")
            STATE.set(switch_error=True)
            page.evaluate("window.__zoneReq.length = 0")
            _switch_via_pill(page, "a2")
            page.wait_for_selector("#cfModal.show")
            page.click("#cfOk")
            page.wait_for_function(
                "document.querySelector('#acctNotice').textContent.indexOf('切换失败') >= 0")
            page.wait_for_timeout(250)
            ok(page.evaluate("window.__zoneKeep") == "keep", "失败时页面没有 reload")
            body = page.inner_text("#acctNotice")
            ok("hot_switch_failed" in body or "模拟热切失败" in body,
               "失败原因展示到顶部提示（实际：%s）" % body[:80])
            ok(page.inner_text("#navAcctName") == "助手乙", "失败后仍显示原账号「助手乙」")
            ok(page.eval_on_selector("#acctPill", "el => !el.disabled"),
               "失败后账号胶囊恢复可操作")
            ok(page.eval_on_selector("#acctPill", "el => el.getAttribute('data-current')") == "a1",
               "失败后胶囊回到真实选中项")
            ok(STATE.selected == "a1", "失败没有改动服务端 selected")
            ok(STATE.switch_calls >= 3, "切换接口被调用过（不自动重试）")
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def main():
    print("=" * 72)
    print("阶段 5 前端分区回归：data-tab=13 / 公共+账号两区 / 热切不刷新")
    print("=" * 72)
    static_checks()
    browser_checks()
    print("")
    print("[%s] 共 %d 项检查通过，%d 项失败，%d 项跳过"
          % ("OK" if RESULTS["fail"] == 0 else "FAIL",
             RESULTS["pass"], RESULTS["fail"], RESULTS["skip"]))
    return 0 if RESULTS["fail"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
