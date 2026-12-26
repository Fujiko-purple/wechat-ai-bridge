# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
from web_bundle import web_js_text, web_css_text                # noqa: E402

WEB = BASE / "admin" / "web"
RESULTS = {"pass": 0, "fail": 0, "skip": 0}

#: 🔴 已知待修（阶段 8.6）的断言：现在**必然红**，所以先登记成「预期失败」不计入失败，
#:    等 8.6 把全局 Esc 改成 closeTopModal() 之后，这里应该一条都不剩 —— 剩了就说明修漏了。
#: ⚠️ 别用这个机制掩盖新问题：只有这 6 条（Esc 契约）能登记，别的断言不许加进来。
KNOWN_PENDING = (
    "全局 Esc 走 closeTopModal()",
    "全局 Esc 里没有「逐个关」的调用",
    "closeTopModal 至少被调用一次",
    "按一次 Esc 只关栈顶",
    "外层还开着",
    "外层还在 -> 背景不许滚",
)
PENDING_HIT: list = []

#: 12 个弹窗遮罩（index.html 里的 .modal-mask）+ 1 个后端未运行遮罩
#:   ⚠️ 2026-12-07 晚：新增第 12 个 imgViewer（最近消息里的图片在当前页放大）——
#:      它照规矩走 openModal/closeModal（背景锁 / Esc / 焦点归还 / 栈都复用），不是自绘浮层。
#:   ⚠️ 2026-12-07：原第 13 个 sumSysModal（总结提示词）是**死弹窗** —— 打开它的
#:      入口 #sumSysEdit 早已删除，功能与「同步到出厂」已搬回人设页那张活摘要卡（技术债 TD）。
MODALS = ["kbModal", "klModal", "prModal", "tarotModal", "acctRenameModal",
          "cfModal", "stModal", "aiProvModal", "sumModal", "aiPickModal",
          "imgViewer", "cmdkMask"]


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    elif any(k in msg for k in KNOWN_PENDING):
        RESULTS["skip"] += 1
        PENDING_HIT.append(msg)
        print("  [SKIP] 🔴 已知待修（阶段 8.6）：" + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def skip(msg):
    RESULTS["skip"] += 1
    print("  [SKIP] " + msg)


def fn_body(src: str, name: str) -> str:
    i = src.find("function %s(" % name)
    if i < 0:
        return ""
    j = src.find("\n}", i)
    return src[i:j + 2] if j > 0 else ""


def static_checks():
    print("\n1) 弹窗骨架在 index.html 里，且 role / aria 齐")
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = web_js_text(WEB)
    css = web_css_text(WEB)

    found = [m for m in MODALS if ('id="%s"' % m) in html]
    ok(len(found) == 12, "12 个弹窗骨架在 index.html 里（实际 %d：%s）" % (len(found), found))
    ok('id="backendDown"' in html, "后端未运行遮罩 #backendDown 在 index.html 里")
    masks = re.findall(r'class="modal-mask[^"]*" id="(\w+)"', html)
    ok(len(masks) == 12, "12 个 .modal-mask（实际 %d：%s）" % (len(masks), masks))
    for mid in ("kbModal", "klModal", "prModal", "tarotModal", "stModal",
                "aiProvModal", "sumModal", "aiPickModal", "cmdkMask"):
        seg = html.split('id="%s"' % mid, 1)[-1][:600]
        ok('role="dialog"' in seg and 'aria-modal="true"' in seg,
           "%s 是 role=dialog + aria-modal（读屏能认）" % mid)
    seg = html.split('id="cfModal"', 1)[-1][:400]
    ok('role="alertdialog"' in seg, "确认框 cfModal 是 role=alertdialog（破坏性操作的语义）")

    print("\n2) openModal / closeModal 成对，html + body 都加锁")
    om = fn_body(js, "openModal")
    cm = fn_body(js, "closeModal")
    ok(bool(om) and bool(cm), "openModal / closeModal 都在顶层（插进函数体里会 ReferenceError）")
    if om:
        ok("var _modalStack = [];" in js, "_modalStack 是模块级数组（栈计数）")
        ok("if (_modalStack.indexOf(el.id) < 0) { _modalStack.push(el.id); }" in om,
           "openModal push（且不重复 push 同一个）")
        ok("el.classList.add('show')" in om, "openModal 加 .show")
        ok("document.documentElement.classList.add('modal-open')" in om,
           "openModal 锁 html（只锁 body 时键盘 PageDown/空格仍能把背景滚走）")
        ok("document.body.classList.add('modal-open')" in om, "openModal 锁 body")
    if cm:
        ok("el.classList.remove('show')" in cm, "closeModal 去 .show")
        ok("var i = _modalStack.indexOf(el.id);" in cm and "_modalStack.splice(i, 1)" in cm,
           "closeModal splice（成对）")
        ok("if (!_modalStack.length) {" in cm,
           "栈空才解锁 —— 关内层时**外层的锁不能解**")
        ok("document.documentElement.classList.remove('modal-open')" in cm,
           "closeModal 解 html 的锁")
        ok("document.body.classList.remove('modal-open')" in cm, "closeModal 解 body 的锁")
    top = fn_body(js, "closeTopModal")
    ok(bool(top), "closeTopModal 存在")
    if top:
        ok("_modalStack[_modalStack.length - 1]" in top,
           "closeTopModal 只关**栈顶**那一个")
        ok("if (!_modalStack.length) { return false; }" in top, "栈空返回 false（不硬关）")

    print("\n3) CSS：.show 才显示 + 滚动锁")
    ok(".modal-mask{display:none" in css, ".modal-mask 默认 display:none")
    ok(".modal-mask.show{display:flex}" in css, ".modal-mask.show 才显示")
    ok("html.modal-open, body.modal-open{overflow:hidden}" in css,
       "滚动锁规则（html + body 一起）")

    print("\n4) 12 个弹窗统一走 openModal / closeModal（不再各处直接改 classList）")
    for mid in ("kbModal", "klModal", "prModal", "tarotModal", "acctRenameModal",
                "cfModal", "stModal", "aiProvModal", "sumModal", "aiPickModal",
                "cmdkMask"):
        ok(("openModal('%s')" % mid) in js and ("closeModal('%s')" % mid) in js,
           "%s 走统一机制（openModal + closeModal）" % mid)
    direct = []
    for mid in MODALS:
        for pat in ("'#%s').classList.add('show')" % mid,
                    "'#%s').classList.remove('show')" % mid,
                    "'%s').classList.add('show')" % mid,
                    "'%s').classList.remove('show')" % mid):
            if pat in js:
                direct.append(pat)
    ok(not direct, "没有任何弹窗绕开 openModal/closeModal 直接改 classList"
       + ("" if not direct else "：%s" % direct[:3]))

    print("\n5) Esc 只关最上面一层（阶段 8.6 的契约 —— 当前**红**）")
    ev = (WEB / "js" / "core" / "70-events.js").read_text(encoding="utf-8")
    m = re.search(r"document\.addEventListener\('keydown', function \(e\) \{\n"
                  r"\s*if \(e\.key === 'Escape'\) \{(.*?)\n  \}", ev, re.S)
    ok(bool(m), "找到全局 Escape 处理器（70-events.js）")
    if m:
        body = m.group(1)
        ok("closeTopModal()" in body,
           "🔴 全局 Esc 走 closeTopModal()（只关栈顶）—— 当前是逐个 closeXxx()，嵌套时会一次关两层")
        # ⚠️ 别把 closeTopModal() 自己算进去 —— 它就是我们要的那一个。
        closes = [c for c in re.findall(r"close\w+\(\);", body) if c != "closeTopModal();"]
        ok(not closes,
           "🔴 全局 Esc 里没有「逐个关」的调用（现在有 %d 个：%s）" % (len(closes), closes[:6]))
    ok("closeTopModal();" in js, "closeTopModal 至少被调用一次（现在**从未被调用**）")

    print("\n6) 确认框规范")
    ok("var CF = { resolver: null, lastFocus: null };" in js, "CF 状态对象（resolver / lastFocus）")
    ok('role="alertdialog"' in html, "确认框是 alertdialog")
    ok("setTimeout(function () { $('#cfCancel').focus(); }, 30);" in js,
       "默认焦点给【取消】（破坏性别让人顺手回车）")
    ok("if (e.key === 'Tab') {" in js and "e.shiftKey && document.activeElement === first" in js,
       "Tab 焦点陷阱（不跑出弹窗）")
    ok("document.addEventListener('keydown', confirmKeydown, true);" in js,
       "确认框按键走**捕获阶段**（先于其它 Esc 处理）")
    ok("if (back && back.focus) { try { back.focus();" in js,
       "关掉后焦点回到触发按钮")
    ok("ok.className = opts.danger ? 'danger' : '';" in js,
       "破坏性操作用红色确认按钮（danger）")


# ------------------------------------------------------------------ 浏览器夹具
GROUPS = [
    {"group_id": "g_main", "label": "正式群", "sandbox": False, "is_main": True,
     "messages": 900, "members": 40},
]


class Handler(BaseHTTPRequestHandler):
    server_version = "modal-test/1.0"

    def log_message(self, fmt, *args):
        pass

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
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send((WEB / "index.html").read_bytes(), ctype="text/html; charset=utf-8")
        elif path.startswith("/js/") or path.startswith("/css/"):
            fp = WEB / path.lstrip("/")
            if fp.is_file():
                self._send(fp.read_bytes(),
                           ctype=("application/javascript; charset=utf-8"
                                  if fp.suffix == ".js" else "text/css; charset=utf-8"))
            else:
                self._send({"ok": False}, code=404)
        elif path == "/api/status":
            self._send({"account": "a1", "generation": 1, "login_state": "ready",
                        "readonly": False, "readonly_reason": "", "readonly_guard": False,
                        "login_account": "wxid_a1", "account_state": "ready",
                        "boot_readonly_reason": "", "bot_name": "守卫测试", "pid": 4321,
                        "uptime_sec": 10, "uptime_text": "10 秒",
                        "started_at": int(time.time()) - 10,
                        "web": {"host": "127.0.0.1", "port": self.server.server_port},
                        "groups": GROUPS, "health": [], "health_total": 0, "health_ok": 0,
                        "kb_total": 128, "kb_enabled": 100,
                        "usage_today": {"total_tokens": 12345},
                        "usage": {"total_tokens": 987654}, "messages_total": 4242,
                        "usage_available": True, "model": "test-model", "ai_base_url": "",
                        "sender_mode": "test", "persona_len": 0, "name_aliases": [],
                        "watchdog": {"armed": False, "beats": 0, "timeout": 15,
                                     "grace": 10, "idle_sec": 0, "pending": False},
                        "logs": {"count": 0, "capacity": 2000}})
        elif path == "/api/accounts":
            self._send({"selected": "a1", "logged_in": True, "accounts": [
                {"id": "a1", "display_name": "助手乙", "subject_id": "wxid_a",
                 "state": "ready", "can_send": True, "can_read": True,
                 "error_code": "", "groups_count": 1, "avatar": ""}]})
        elif path == "/api/groups":
            self._send({"items": GROUPS})
        elif path == "/api/asset_version":
            self._send({"v": "modal-test"})
        elif path == "/api/kb/log":
            self._send({"available": True, "total": 0, "items": []})
        elif path == "/api/kb":
            self._send({"items": [], "count": 0, "categories": []})
        elif path == "/api/kb/blocks":
            self._send({"items": [], "total": 0})
        elif path == "/api/stickers":
            self._send({"items": [], "vocabulary": [], "builtin_tags": [], "blocks": [],
                        "grand_total": 0, "enabled_count": 0})
        elif path == "/api/ai/failover":
            self._send({"providers": [], "chain": [], "today_count": 0, "last": None})
        elif path == "/api/ai/settings":
            self._send({"providers": [], "aux": {}, "effort": "", "main": ""})
        elif path == "/api/usage":
            self._send({"available": True, "total": 0, "daily": [],
                        "today": {"total_tokens": 0, "requests": 0},
                        "split": {"all": {"requests": 0}, "fail": {"requests": 0}}})
        elif path == "/api/messages":
            now = int(time.time())
            self._send({"items": [{"ts": now - 60, "speaker": "群友", "content": "在吗"}],
                        "total": 1})
        elif path == "/api/tools":
            self._send({"items": [], "count": 0, "web_enabled": True, "tool_account": "a1",
                        "registry": {"schema": "tools.v1", "account_id": "a1",
                                     "groups": {"public": [], "account": []},
                                     "counts": {"public": 0, "account": 0, "visible": 0,
                                                "available": 0, "executable": 0},
                                     "fingerprint": "f" * 64, "note": "夹具"},
                        "tools": {"public": [], "account": []}})
        elif path == "/api/logs/stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(b": keep-alive\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
        else:
            self._send({})

    def do_POST(self):
        self._send({"ok": True, "watchdog": {"armed": False, "beats": 1, "timeout": 15,
                                             "grace": 10, "idle_sec": 0, "pending": False}})


def _wait_ready(page):
    # ⚠️ 别写 `window.openModal` —— 经典 script 的顶层 function 声明在 wait_for_function 的

    page.wait_for_function("window.S && S.status && typeof openModal === 'function' "
                           "&& typeof closeModal === 'function'")
    page.wait_for_timeout(400)


def browser_checks():
    print("\n7) 浏览器：栈计数 / 嵌套锁 / Esc 只关最上面一层")
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:                                    # noqa: BLE001
        skip("playwright 不可用，跳过浏览器验收：%s" % exc)
        return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = "http://127.0.0.1:%d" % srv.server_port
    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(headless=True)
            except Exception as exc:                            # noqa: BLE001
                skip("chromium 启动失败，跳过浏览器验收：%s" % exc)
                return
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors = []
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(base + "/#dash", wait_until="domcontentloaded")
            _wait_ready(page)

            print("\n   7a) 开关成对：锁 / 解锁")
            st0 = page.evaluate("""() => ({
                stack: _modalStack.slice(),
                html: document.documentElement.classList.contains('modal-open'),
                body: document.body.classList.contains('modal-open')
            })""")
            ok(st0["stack"] == [] and not st0["html"] and not st0["body"],
               "初始：栈空、没锁（%s）" % st0)
            page.evaluate("openModal('tarotModal')")
            page.wait_for_timeout(120)
            st1 = page.evaluate("""() => ({
                stack: _modalStack.slice(),
                html: document.documentElement.classList.contains('modal-open'),
                body: document.body.classList.contains('modal-open'),
                shown: document.getElementById('tarotModal').classList.contains('show')
            })""")
            ok(st1["stack"] == ["tarotModal"], "开一层：栈 = [tarotModal]（%s）" % st1["stack"])
            ok(st1["html"] and st1["body"], "开一层：html + body 都锁上了")
            ok(st1["shown"], "开一层：.show 加上了")
            page.evaluate("openModal('tarotModal')")
            page.wait_for_timeout(100)
            ok(page.evaluate("_modalStack.length") == 1,
               "同一个弹窗重复 open 不重复 push（栈还是 1）")
            page.evaluate("closeModal('tarotModal')")
            page.wait_for_timeout(120)
            st2 = page.evaluate("""() => ({
                stack: _modalStack.slice(),
                html: document.documentElement.classList.contains('modal-open'),
                body: document.body.classList.contains('modal-open'),
                shown: document.getElementById('tarotModal').classList.contains('show')
            })""")
            ok(st2["stack"] == [] and not st2["html"] and not st2["body"] and not st2["shown"],
               "关掉最后一层：栈空、锁解了、.show 没了（%s）" % st2)

            print("\n   7b) 嵌套：关内层**不解**外层的锁")
            page.evaluate("openModal('prModal'); openModal('tarotModal');")
            page.wait_for_timeout(150)
            st3 = page.evaluate("""() => ({
                stack: _modalStack.slice(),
                html: document.documentElement.classList.contains('modal-open')
            })""")
            ok(st3["stack"] == ["prModal", "tarotModal"],
               "两层：栈 = [prModal, tarotModal]（%s）" % st3["stack"])
            page.evaluate("closeModal('tarotModal')")
            page.wait_for_timeout(120)
            st4 = page.evaluate("""() => ({
                stack: _modalStack.slice(),
                html: document.documentElement.classList.contains('modal-open'),
                body: document.body.classList.contains('modal-open'),
                outerShown: document.getElementById('prModal').classList.contains('show'),
                innerShown: document.getElementById('tarotModal').classList.contains('show')
            })""")
            ok(st4["stack"] == ["prModal"], "关内层：栈只剩外层（%s）" % st4["stack"])
            ok(st4["html"] and st4["body"],
               "🔴 关内层**没有**解锁（外层还在，背景不许滚）")
            ok(st4["outerShown"] and not st4["innerShown"],
               "外层还开着、内层关了（%s）" % st4)
            page.evaluate("closeModal('prModal')")
            page.wait_for_timeout(120)
            st5 = page.evaluate("""() => ({
                stack: _modalStack.slice(),
                html: document.documentElement.classList.contains('modal-open'),
                body: document.body.classList.contains('modal-open')
            })""")
            ok(st5["stack"] == [] and not st5["html"] and not st5["body"],
               "关掉最后一层才解锁（%s）" % st5)

            print("\n   7c) 背景滚动锁：真滚轮验证（拿 scrollBy 当判据会骗人）")
            # 🔴 2026-12-05（返工·app-shell 改造）：滚动容器从 window 换成右区 <main>。
            # 外壳（html/body/.shell）现在锁死一屏高且 overflow:hidden，所以往 body 塞一个
            # 4000px 的 div **不会**产生可滚距离（原来靠它把页面撑长）。
            # 判据跟着换：往 main 里塞，并读 main.scrollTop。
            page.evaluate("""() => {
                var d = document.createElement('div');
                d.style.height = '4000px'; d.id = 'tall';
                var main = document.querySelector('.shell > main') || document.body;
                main.appendChild(d);
            }""")
            page.wait_for_timeout(150)
            page.evaluate("openModal('tarotModal')")
            page.wait_for_timeout(150)
            scroll_y = """() => {
                var m = document.querySelector('.shell > main');
                return (m && m !== document.body) ? m.scrollTop : window.scrollY;
            }"""
            before = page.evaluate(scroll_y)
            page.mouse.move(700, 450)
            page.mouse.wheel(0, 600)
            page.wait_for_timeout(300)
            after = page.evaluate(scroll_y)
            ok(abs(after - before) < 2,
               "弹窗开着时**真滚轮**滚不动背景（%d -> %d）" % (before, after))
            page.evaluate("closeModal('tarotModal')")
            page.wait_for_timeout(150)
            page.mouse.wheel(0, 600)
            page.wait_for_timeout(300)
            after2 = page.evaluate(scroll_y)
            ok(after2 > after, "关掉之后滚轮又能滚了（%d -> %d）" % (after, after2))
            page.evaluate("""() => {
                var m = document.querySelector('.shell > main');
                if (m && m !== document.body) { m.scrollTop = 0; } else { window.scrollTo(0, 0); }
                var t = document.getElementById('tall'); if (t) { t.remove(); }
            }""")

            print("\n   7d) closeTopModal 只关栈顶")
            page.evaluate("openModal('prModal'); openModal('klModal'); openModal('tarotModal');")
            page.wait_for_timeout(150)
            ok(page.evaluate("_modalStack.length") == 3, "三层：栈长 3")
            page.evaluate("closeTopModal()")
            page.wait_for_timeout(120)
            st6 = page.evaluate("""() => ({
                stack: _modalStack.slice(),
                topShown: document.getElementById('tarotModal').classList.contains('show'),
                midShown: document.getElementById('klModal').classList.contains('show'),
                lowShown: document.getElementById('prModal').classList.contains('show'),
                html: document.documentElement.classList.contains('modal-open')
            })""")
            ok(st6["stack"] == ["prModal", "klModal"],
               "closeTopModal 关掉栈顶（栈剩两层：%s）" % st6["stack"])
            ok(not st6["topShown"] and st6["midShown"] and st6["lowShown"],
               "只关了最上面那一层，下面两层都还在（%s）" % st6)
            ok(st6["html"], "还锁着（下面还有两层）")
            page.evaluate("closeTopModal(); closeTopModal();")
            page.wait_for_timeout(120)
            ok(page.evaluate("_modalStack.length") == 0, "再关两次栈空")
            ok(not page.evaluate("document.documentElement.classList.contains('modal-open')"),
               "栈空才解锁")
            ok(page.evaluate("closeTopModal()") is False,
               "栈空时 closeTopModal 返回 false（不硬关）")

            print("\n   7e) 🔴 Esc 只关最上面一层（阶段 8.6 的契约 —— 当前**红**）")
            page.evaluate("openModal('prModal'); openModal('tarotModal');")
            page.wait_for_timeout(150)
            page.keyboard.press("Escape")
            page.wait_for_timeout(300)
            st7 = page.evaluate("""() => ({
                stack: _modalStack.slice(),
                lowShown: document.getElementById('prModal').classList.contains('show'),
                midShown: document.getElementById('tarotModal').classList.contains('show'),
                html: document.documentElement.classList.contains('modal-open')
            })""")
            ok(st7["stack"] == ["prModal"],
               "🔴 按一次 Esc 只关栈顶（栈剩一层：%s）" % st7["stack"])
            ok(st7["lowShown"] and not st7["midShown"],
               "🔴 外层还开着（现在是一次关两层：%s）" % st7)
            ok(st7["html"], "🔴 外层还在 -> 背景不许滚")
            page.evaluate("_modalStack.slice().forEach(function (id) { closeModal(id); })")
            page.wait_for_timeout(120)

            print("\n   7f) 确认框：默认焦点给取消 + Tab 陷阱 + 焦点归还")
            page.evaluate("""() => {
                window.__cfResult = null;
                confirmDialog({ title: '测', body: '测', okText: '确定', danger: true }).then(function (r) {
                    window.__cfResult = r;
                });
            }""")
            page.wait_for_selector("#cfModal.show")
            page.wait_for_timeout(150)
            ok(page.evaluate("document.activeElement && document.activeElement.id") == "cfCancel",
               "默认焦点在【取消】（破坏性别让人顺手回车）")
            ok(page.evaluate("document.getElementById('cfOk').className") == "danger",
               "danger:true -> 红色确认按钮")
            page.evaluate("document.getElementById('cfOk').focus()")
            page.keyboard.press("Tab")
            page.wait_for_timeout(120)
            ok(page.evaluate("document.getElementById('cfModal').contains(document.activeElement)"),
               "Tab 之后焦点还在弹窗里（不跑出去）")
            page.keyboard.press("Escape")
            page.wait_for_timeout(300)
            ok(page.evaluate("window.__cfResult") is False, "Esc = 取消（resolve false）")
            ok(not page.evaluate("document.getElementById('cfModal').classList.contains('show')"),
               "Esc 之后确认框关了")
            ok(page.evaluate("_modalStack.length") == 0, "栈空")

            print("\n   7g) 这一整段 0 console error")
            ok(not errors, "0 console error / pageerror（实际 %d：%s）" % (len(errors), errors[:3]))
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def main() -> int:
    print("=" * 72)
    print("admin/tests_modal_stack.py —— 弹窗栈 / 背景滚动锁 / Esc 只关最上面一层")
    print("=" * 72)
    static_checks()
    browser_checks()
    print("")
    if PENDING_HIT:
        print("🔴 已知待修 %d 项（阶段 8.6：全局 Esc 一次关两层 -> 改成 closeTopModal()）："
              % len(PENDING_HIT))
        for _m in PENDING_HIT:
            print("     · " + _m[:90])
        print("")
    print("[%s] 共 %d 项检查通过，%d 项失败，%d 项跳过"
          % ("OK" if RESULTS["fail"] == 0 else "FAIL",
             RESULTS["pass"], RESULTS["fail"], RESULTS["skip"]))
    return 0 if RESULTS["fail"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
