# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import re
import sys
import threading
import time
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
from web_bundle import web_js_text, web_css_text, web_js_files   # noqa: E402

WEB = BASE / "admin" / "web"
RESULTS = {"pass": 0, "fail": 0, "skip": 0}

PUBLIC_TABS = ["dash", "logs", "usage", "kb", "kblog", "prompts",
               "messages", "members", "game", "settings"]
ACCOUNT_TABS = ["persona", "models", "stickers"]
TABS = PUBLIC_TABS + ACCOUNT_TABS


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


class NavParser(HTMLParser):
    """取 #mainNav 里每个按钮属于哪个 data-navgroup（不执行任何页面脚本）。"""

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
        self.badges = []
        self.gbadges = []
        self.btns = []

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
            self.btns.append(a)
        if self.in_nav and "data-badge" in a:
            self.badges.append(a["data-badge"])
        if self.in_nav and "data-gbadge" in a:
            self.gbadges.append(a["data-gbadge"])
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
    print("\n1) 左栏结构（index.html）")
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = web_js_text(WEB)
    css = web_css_text(WEB)

    p = NavParser()
    p.feed(html)
    tabs = [t for _, t in p.items]
    ok(tabs == TABS, "13 个 data-tab 的顺序与分组定稿一致（实际 %s）" % tabs)
    ok(len(re.findall(r"data-tab=", html)) == 13,
       "全文件 data-tab= 恰好 13 处（分组容器绝不能叫 data-tab）")
    ok(p.groups == ["public", "account"],
       "分组容器是 data-navgroup=public/account（实际 %s）" % p.groups)
    ok(sorted(p.badges) == sorted(TABS),
       "13 个徽标节点 data-badge = data-tab（实际 %d 个）" % len(p.badges))
    ok(p.gbadges == ["public", "account"], "两区组头徽标 data-gbadge（实际 %s）" % p.gbadges)
    ok(all(b.get("class") == "main-nav-btn" or b.get("class") == "main-nav-btn active"
           for b in p.btns),
       "13 个按钮的 class 仍是 main-nav-btn（只允许多一个 active）")
    ok(sum(1 for b in p.btns if "active" in (b.get("class") or "").split()) == 1,
       "只有仪表盘带 active")
    ok('id="cmdkBtn"' in html and 'id="cmdkMask"' in html,
       "命令面板入口按钮 + 遮罩在 HTML 里")

    print("\n2) 纪律一：绝不重绘 #mainNav")
    bad = re.findall(r"(?:\$\(|\$\$\()[^\n]*mainNav[^\n]*\)\.innerHTML\s*=", js)
    ok(not bad, "没有任何 $('#mainNav').innerHTML = / $$('...mainNav').innerHTML =" % bad[:2])
    ok("mainNav').innerHTML" not in js, "全量 JS 里没有 mainNav 的 innerHTML 重写")
    np = re.search(r"function navPaint\(.*?\n\}", js, re.S)
    ok(bool(np), "navPaint 存在（徽标渲染的唯一出口）")
    if np:
        body = np.group(0)
        ok("textContent" in body and "className" in body,
           "navPaint 只改 textContent / className（逐节点，不整块重绘）")
        ok("innerHTML" not in body, "navPaint 里没有 innerHTML")
        ok("NAV_SEEN[key] === sig" in body, "navPaint 值没变就不碰 DOM（NAV_SEEN 签名）")
    # 🔴 2026-12-06（用户：「侧边栏有个点击收缩某些内容的功能 我觉得没有必要 可以去掉」）：
    #    折叠整套已删除。这里钉**回不去**：三个函数名一个都不许再出现。
    for dead in ("navFoldPaint", "navFoldToggle", "initNavFold", "navFoldLoad", "navFoldSave"):
        ok(dead not in js, "10-nav.js 里没有 %s（折叠已删除）" % dead)
    print("\n3) 纪律二：徽标状态机是纯函数")
    nbs = re.search(r"function navBadgeState\(\) \{.*?\n\}", js, re.S)
    ok(bool(nbs), "navBadgeState 存在")
    if nbs:
        body = nbs.group(0)
        for verb in ("document.", "innerHTML", "textContent", "classList", "querySelector"):
            ok(verb not in body, "navBadgeState 不碰 DOM（没有 %s）" % verb)
        ok("fetch(" not in body and "get(" not in body and "send(" not in body,
           "navBadgeState 不发请求（只读现有状态对象）")
        ok("is-bad" in body and "is-warn" in body and "is-muted" in body,
           "三态 class 都在（is-bad / is-warn / is-muted）")
        ok("(kb === 0) ? 'is-warn' : ''" in body, "知识库 0 条 = 待办 -> 橙")
        ok("DASH_SILENT_SEC" in body, "「静了」阈值走 DASH_SILENT_SEC（不各写一份）")
        ok("typeof GAME === 'undefined'" in body,
           "启动那一次用 typeof 兜住 GAME（否则首屏一条红字）")
    ngb = re.search(r"function navGroupBadges\(.*?\n\}", js, re.S)
    ok(bool(ngb) and "data-navgroup" in ngb.group(0),
       "组头汇总按 data-navgroup 算（折叠了也照样有计数）")

    print("\n4) 纪律三：组头**不可折叠**（纯标题）")
    for dead in ("NAV_FOLD_KEY", "navFoldLoad", "navFoldSave", "navFoldToggle",
                 "initNavFold", "S.navFold"):
        ok(dead not in js, "10-nav.js 里没有 %s" % dead)
    state_js = (WEB / "js" / "core" / "00-state.js").read_text(encoding="utf-8")
    ok("navFold" not in state_js, "00-state.js 里没有 navFold 状态（DOM 与状态都不留折叠）")
    hd_html = html.split('class="nav-ghd"', 1)[1][:260] if 'class="nav-ghd"' in html else ""
    ok('role="button"' not in hd_html, "组头不是 role=button（不是控件）")
    ok('tabindex="0"' not in hd_html, "组头不可聚焦（没有 tabindex）")
    ok('aria-expanded' not in hd_html, "组头没有 aria-expanded（那是折叠面板的东西）")
    ok("nav-gdot" in html, "组头左边是静态小圆点（nav-gdot）")

    print("\n5) 纪律四：折叠样式清零，组头永远像标题")
    ok(".nav-group.is-collapsed" not in css, "CSS 里没有 .is-collapsed 折叠样式")
    ok("nav-gchev" not in css, "CSS 里没有折叠箭头（nav-gchev）")
    ok(".nav-ghd .nav-gdot{" in css, "小圆点有样式（不是裸文本）")
    _ghd = re.search(r"\.nav-ghd\{[^}]*cursor:default[^}]*\}", css)   # 基础规则（不是后面那些定位修正类）
    ok(bool(_ghd) and "cursor:default" in _ghd.group(0), "组头仍是 cursor:default（不像按钮）")
    ok(bool(_ghd) and "animation" not in _ghd.group(0), "组头没有 animation")
    ok(".nav-gbadge" in css and ".nav-gbadge[hidden]{display:none}" in css,
       "组头徽标有样式且 hidden 时不占位")
    ok(".nav-badge[hidden]{display:none}" in css,
       "徽标 hidden 显式写 display:none（项目里踩过 4 次的坑）")

    print("\n5b) 侧栏收起：整条侧栏只留图标（2026-12-07 用户要求）")
    ok('id="navRailToggle"' in html, "收起按钮在 HTML 里")
    ok(re.search(r'<button[^>]*id="navRailToggle"[^>]*aria-pressed="false"', html) is not None,
       "初始 aria-pressed=false（是切换控件）")
    _railbtn = re.search(r'<button[^>]*id="navRailToggle"[^>]*>', html)
    ok(_railbtn is not None and 'data-tab' not in _railbtn.group(0),
       "收起按钮自己不带 data-tab（页签钩子仍恰好 13 处）")
    ok("localStorage.getItem('wxbot.navRail')" in html,
       "首屏内联脚本在绘制前套 nav-compact（不会先展开再收起地闪一下）")
    ok("NAV_RAIL_KEY = 'wxbot.navRail'" in js, "状态键只有一份（wxbot.navRail）")
    for fn_name in ("navRailApply", "navRailToggle", "bindNavRailToggle"):
        ok(("function %s(" % fn_name) in js, "%s 存在" % fn_name)
    ok("classList.add('nav-compact')" in js, "切换只加/去一个 class（不重绘 #mainNav）")
    ok("bindNavRailToggle();" in js, "initNavRail 里绑定（按钮在 HTML 里，绑一次）")
    ok(".nav-rail-toggle{transition:right" in css and "width:26px" in css,
       "收起按钮是 26px 的方形小按钮（2026-12-07 用户：「这个是不是留太多空白了」—— 原来 width:100% 像一条输入框）")
    ok(".nav-group:first-of-type .nav-ghd{margin-top:0}" in css,
       "第一组标题跟右上角的按钮同一行（不再白留 20px）")
    ok("html.nav-compact .main-nav{width:64px" in css, "收起后宽度 64px")
    ok("@media (min-width:900px)" in css and "html.nav-compact" in css,
       "收起样式只在 >=900px 生效（<900px 左栏本来就是顶部横条）")
    ok("html.nav-compact .acct-pill-name" in css, "账号胶囊同步收起（64px 装不下名字，只留圆点）")
    ok("html.nav-compact main{max-width:4000px}" in css,
       "收起后 main 不再卡 1440 上限（否则 2K/4K 上右边空一大片）")
    ok(".nav-group.is-collapsed" not in css, "仍然没有「组头折叠」样式（两件事，别混）")
    ok("transition:width .18s ease" in css,
       "侧栏宽度有过渡（232<->64 是滑过去的 —— 用户：「收起和展开有点僵硬」）")
    ok("transition:opacity .14s ease" in css and "opacity:0" in css,
       "收起态标签是「宽度归零 + 淡出」，不是 display:none 的硬切")
    ok("transition:max-width .18s ease,width .18s ease" in css and "max-width:6px" in css,
       "徽标缩成小圆点也有过渡（不再绝对定位跳位）")
    ok('.main-nav,.main-nav *,.shell>main{transition-duration:.18s !important}' in css,
       "🔴 系统「减少动态效果」的全局 `*{transition-duration:.01ms !important}` 里给侧栏开了例外"
       "（用户的 Windows 关了动画 -> Chrome 报 reduce=true -> 原来整条过渡被静默关掉）")
    _nav_src2 = (WEB / "js" / "layout" / "10-nav.js").read_text(encoding="utf-8")
    ok("setTimeout(" not in _nav_src2 and "nav-fading" not in _nav_src2,
       "切换只加/去一个 class：纯 CSS 连续形变（不靠 setTimeout 翻转，中途不会露出半截文字）")
    print("\n6) 轮询分层（别把它改回「全都 5 秒」）")
    ok("var POLL_STATUS_MS = 5000;" in js, "status 5 秒")
    ok("var POLL_FORGE_MS = 15000;" in js, "forge 15 秒")
    ok("var POLL_HOME_MS = 60000;" in js, "首页其余 60 秒")
    ok("var VIEW_TTL_MS = POLL_HOME_MS;" in js,
       "切 tab 的缓存 TTL 与首页数据源同一个口径")
    nav_src = (WEB / "js" / "layout" / "10-nav.js").read_text(encoding="utf-8")
    ok("setInterval" not in nav_src, "左栏那一整段**没有**新定时器")
    ok("setTimeout(" not in nav_src, "左栏那一整段**没有** setTimeout")
    ok("loadHomeFeatures(force)" in nav_src and "loadHomeKbLog(force)" in nav_src
       and "loadHomeMsgs(force)" in nav_src,
       "navAuxLoad 只调那三条 60 秒节流加载器（自己不发请求）")
    ok("navAuxLoad(false)" in js, "navAuxLoad 在 5 秒轮询体里驱动")
    ok("typeof GAME === 'undefined'" in js, "GAME 启动时用 typeof 兜住")

    print("\n7) Ctrl+K 命令面板")
    cmdk = (WEB / "js" / "layout" / "20-cmdk.js").read_text(encoding="utf-8")
    ok("(e.ctrlKey || e.metaKey)" in cmdk and "e.key === 'k'" in cmdk,
       "热键 Ctrl+K / Cmd+K")
    ok("e.preventDefault();" in cmdk, "preventDefault（不然被浏览器抢去地址栏）")
    ok("if (CMDK.open) { cmdkClose(); } else { cmdkOpen(); }" in cmdk,
       "再按一次能关（开关成对）")
    ok("CMDK.open && e.key === 'Escape'" in cmdk, "Esc 关闭")
    ok("$$('#mainNav .main-nav-btn')" in cmdk,
       "13 个页面**从 #mainNav 现读**（标签只有一个来源：左栏）")
    ok(all((tab + ":") in cmdk for tab in TABS),
       "关键词表覆盖 13 个 tab 一个不少")
    ok("toks.every(" in cmdk, "匹配是**每个词都要命中**（多关键词交集）")
    ok("role=tab" not in cmdk.replace("不用 role=tab 语义", ""),
       "不用 role=tab 语义（这是命令面板，不是页签）")
    ok('role="dialog"' in html and 'aria-modal="true"' in html,
       "面板是 role=dialog + aria-modal（读屏能认）")
    ok("openModal('cmdkMask')" in cmdk, "复用统一弹窗机制（打开时锁背景滚动）")
    ok("addEventListener('click'" in cmdk and "data-cmdk-i" in cmdk,
       "列表点击走事件委托（列表每次重绘）")
    ok("cmdk-empty" in cmdk, "空结果有话说")
    ok(len(re.findall(r"\{ name: '[^']+', kind: '动作'", cmdk)) == 3,
       "3 个动作项（刷新状态 / 主题 / 去知识库搜索）")

    print("\n8) 滚动类全局 UI（回顶部 / 吸顶头）")
    ok('id="toTop"' in html, "回顶部按钮在 HTML 里")
    scroll_src = (WEB / "js" / "layout" / "30-scroll-ui.js").read_text(encoding="utf-8")
    ok("if (on === TOTOP.on) { return; }" in scroll_src,
       "回顶部：值没变不碰 DOM（不闪、不吞点击）")
    # 🔴 2026-12-05（返工·app-shell 改造）：滚动容器从 window 换成右区 <main>。
    # 判据同步换成 scrollHostY()（main 在就用 main，否则退回 window）；
    # 「只在滚过一屏才出现」这条**意图不变**，只是量的对象换了。
    # 2026-12-06（审计 L18）：阈值从 window.innerHeight 换成**滚动容器自己的 clientHeight**
    # —— 可视高只有 main 的 664（整窗 720），拿整窗高当一屏会要滚 1.08~1.27 屏按钮才现身。
    ok("scrollHostY()" in scroll_src and "oneScreen" in scroll_src and "clientHeight" in scroll_src,
       "回顶部：只在滚过一屏才出现（app-shell 后量的是 main 的 scrollTop 与 main 的可视高）")
    ok("prefers-reduced-motion" in scroll_src, "回顶部：尊重系统「减少动态效果」")
    ok("behavior: rm ? 'auto' : 'smooth'" in scroll_src, "回顶部：平滑滚动（可被系统设置关掉）")
    ok("if (on === el._stuck) { return; }" in scroll_src,
       "吸顶头：值没变不碰 DOM")
    ok("!!el.offsetParent" in scroll_src,
       "吸顶头：容器藏着（display:none）时一律不算吸顶")
    ok("stickDocTop(el) - hdr" in scroll_src,
       "吸顶头：判据是几何（自然位置 - 顶栏高），不是 rect.top（会假吸顶）")
    tab_src = (WEB / "js" / "core" / "30-tab.js").read_text(encoding="utf-8")
    ok("if (location.hash !== '#' + name) location.hash = name;" in tab_src,
       "🔴 switchTab 写 hash 那句逐字不动（v1 两个测试把它当契约钉着）")
    ok("if (KB_NAV.pushed && location.hash !== '#' + name) { KB_NAV.pushed = false; }" in tab_src,
       "写 hash 前先让「同 URL 二级页」标记失效（否则返回按钮把人送进别的 tab）")
    ok("stopRestoreScroll();" in tab_src and "resetScrollOnTabSwitch" in tab_src,
       "切 tab 回顶前先掐掉还原纠正器（两个定时器同时写 scrollY = 画面会抖）")
    ok("'wheel', 'touchmove', 'keydown'" in tab_src,
       "回顶纠正器：用户一滚 / 一按键就停手（不跟用户抢滚动条）")
    ok("resetScrollOnTabSwitch();" in tab_src and
       tab_src.index("resetScrollOnTabSwitch();") < tab_src.index("if (S.status) renderBanner"),
       "切 tab 一定回顶（否则新 tab 按旧位置映射、直接停在底部）")


# ------------------------------------------------------------------ 浏览器夹具
def _status(port, groups=None):
    return {
        "account": "a1", "generation": 1, "login_state": "ready",
        "readonly": False, "readonly_reason": "", "readonly_guard": False,
        "login_account": "wxid_a1", "account_state": "ready", "boot_readonly_reason": "",
        "bot_name": "守卫测试", "pid": 4321, "uptime_sec": 10, "uptime_text": "10 秒",
        "started_at": int(time.time()) - 10,
        "web": {"host": "127.0.0.1", "port": port},
        "groups": groups or [], "health": [], "health_total": 0, "health_ok": 0,
        "kb_total": 128, "kb_enabled": 100,
        "usage_today": {"total_tokens": 12345},
        "usage_available": True, "model": "test-model", "ai_base_url": "",
        "sender_mode": "test", "persona_len": 0, "name_aliases": [],
        "watchdog": {"armed": False, "beats": 0, "timeout": 15, "grace": 10,
                     "idle_sec": 0, "pending": False},
        "logs": {"count": 0, "capacity": 2000},
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "nav-test/1.0"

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
            self._send(_status(self.server.server_port))
        elif path == "/api/accounts":
            self._send({"selected": "a1", "logged_in": True, "accounts": [
                {"id": "a1", "display_name": "助手乙", "subject_id": "wxid_a",
                 "state": "ready", "can_send": True, "can_read": True,
                 "error_code": "", "groups_count": 0, "avatar": ""}]})
        elif path == "/api/groups":
            self._send({"items": []})
        elif path == "/api/asset_version":
            self._send({"v": "nav-test"})
        elif path == "/api/usage":
            self._send({"available": True, "total": 0, "daily": []})
        elif path == "/api/tools":
            self._send({"items": [], "count": 0, "web_enabled": True, "tool_account": "a1",
                        "registry": {"schema": "tools.v1", "account_id": "a1",
                                     "groups": {"public": [], "account": []},
                                     "counts": {"public": 0, "account": 0, "visible": 0,
                                                "available": 0, "executable": 0},
                                     "fingerprint": "f" * 64, "note": "夹具"},
                        "tools": {"public": [], "account": []}})
        elif path == "/api/logs/stream":
            # 日志页挂的是真 EventSource：夹具必须回 text/event-stream，
            # 否则浏览器会报「MIME 不是 text/event-stream」的 console error（那是夹具的锅，不算页面问题）。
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


def browser_checks():
    print("\n9) 浏览器：13 项各点一遍 / 折叠 / Ctrl+K / 徽标")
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
            page.wait_for_function("window.S && S.status")
            page.wait_for_timeout(400)

            n = page.eval_on_selector_all("#mainNav .main-nav-btn", "els => els.length")
            ok(n == 13, "浏览器里 #mainNav 仍是 13 个 .main-nav-btn（实际 %d）" % n)
            zones = page.evaluate("""
              Array.from(document.querySelectorAll('#mainNav [data-navgroup]')).map(function (g) {
                return { zone: g.getAttribute('data-navgroup'),
                         tabs: Array.from(g.querySelectorAll('[data-tab]')).map(function (b) {
                           return b.getAttribute('data-tab'); }) };
              })
            """)
            ok([z["zone"] for z in zones] == ["public", "account"], "左栏渲染为两区")
            ok(zones[0]["tabs"] == PUBLIC_TABS, "公共区 DOM 顺序一致")
            ok(zones[1]["tabs"] == ACCOUNT_TABS, "账号区 DOM 顺序一致")

            print("\n   9a) 13 个 tab 各点一遍：hash / S.tab / 可见页 / 高亮 四项都跟着走")
            bad = []
            for tab in TABS:
                page.click('#mainNav .main-nav-btn[data-tab="%s"]' % tab)
                page.wait_for_function("location.hash === '#%s'" % tab)
                page.wait_for_timeout(60)
                v = page.evaluate("""(t) => ({
                    hash: location.hash, tab: S.tab,
                    visible: document.getElementById('page-' + t).classList.contains('active'),
                    active: document.querySelector('#mainNav .main-nav-btn[data-tab="' + t + '"]')
                              .classList.contains('active')
                })""", tab)
                if not (v["hash"] == "#" + tab and v["tab"] == tab
                        and v["visible"] and v["active"]):
                    bad.append("%s -> %s" % (tab, v))
            ok(not bad, "13 个 tab 四项都跟着走" + ("" if not bad else "：%s" % bad[:3]))

            print("\n   9b) 点徽标 = 点那一项（徽标在按钮里，事件委托照样命中）")
            page.click('#mainNav .main-nav-btn[data-tab="dash"]')
            page.wait_for_function("location.hash === '#dash'")
            page.evaluate("""() => {
                var b = document.querySelector('#mainNav .main-nav-btn[data-tab="kb"]');
                var badge = b.querySelector('[data-badge]');
                badge.hidden = false; badge.textContent = '99';
                badge.dispatchEvent(new MouseEvent('click', { bubbles: true }));
            }""")
            page.wait_for_function("location.hash === '#kb'")
            ok(page.evaluate("S.tab") == "kb", "点徽标真的切到了那一页")

            print("\n   9c) 组头是纯标题：点它什么都不发生")
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function("window.S && S.status")
            page.wait_for_timeout(300)
            hd = page.query_selector('#mainNav .nav-group[data-navgroup="public"] .nav-ghd')
            ok(hd is not None, "公共区组头在")
            ok(page.evaluate("!!document.querySelector('#mainNav .nav-group[data-navgroup=\"public\"] .nav-gdot')"),
               "组头左边是静态小圆点")
            ok(page.evaluate("document.querySelector('#mainNav .nav-ghd').getAttribute('role')") != "button",
               "组头没有 role=button")
            ok(page.evaluate("document.querySelector('#mainNav .nav-ghd').hasAttribute('tabindex')") is False,
               "组头不可聚焦")
            page.click('#mainNav .nav-group[data-navgroup="public"] .nav-ghd')
            page.wait_for_timeout(150)
            st = page.evaluate('''() => {
                var g = document.querySelector('#mainNav .nav-group[data-navgroup="public"]');
                var btns = Array.from(g.querySelectorAll('.main-nav-btn'));
                return {
                    collapsed: g.classList.contains('is-collapsed'),
                    hiddenBtns: btns.filter(function (b) {
                        return getComputedStyle(b).display === 'none'; }).length,
                    allBtns: document.querySelectorAll('#mainNav .main-nav-btn').length,
                    ls: localStorage.getItem('wxbot.navFold')
                };
            }''')
            ok(not st["collapsed"] and st["hiddenBtns"] == 0,
               "点组头：没有折叠、10 个按钮都还在（实际 %s）" % st)
            ok(st["allBtns"] == 13, "13 个按钮一个都没少")
            ok(st["ls"] is None, "点组头不会写 localStorage（折叠偏好已删除）")

            print("\n   9c2) 侧栏收起：只留图标（整条侧栏，不是组头）")
            ok(page.evaluate("!!document.getElementById('navRailToggle')"), "收起按钮在页面上")
            ok(page.evaluate("document.getElementById('navRailToggle').hasAttribute('data-tab')") is False,
               "收起按钮不是页签（没有 data-tab）")
            w0 = page.evaluate("document.getElementById('mainNav').getBoundingClientRect().width")
            page.click("#navRailToggle")
            page.wait_for_timeout(430)      # 淡出 90ms + 宽度 180ms + 余量
            st2 = page.evaluate("""() => {
                var nav = document.getElementById('mainNav');
                var lab = document.querySelector('#mainNav .main-nav-btn .nav-label');
                var first = document.querySelector('#mainNav .main-nav-btn');
                var pill = document.getElementById('acctPillName');
                return {
                    compact: document.documentElement.classList.contains('nav-compact'),
                    w: Math.round(nav.getBoundingClientRect().width),
                    labelOpacity: getComputedStyle(lab).opacity,
                    labelW: lab.getBoundingClientRect().width,
                    btns: document.querySelectorAll('#mainNav .main-nav-btn').length,
                    pressed: document.getElementById('navRailToggle').getAttribute('aria-pressed'),
                    ls: localStorage.getItem('wxbot.navRail'),
                    pillOpacity: getComputedStyle(pill).opacity,
                    pillW: pill.getBoundingClientRect().width,
                    title: first.getAttribute('title')
                };
            }""")
            ok(st2["compact"] and st2["w"] <= 70, "收起后左栏 64px（实际 %d）" % st2["w"])
            ok(st2["labelOpacity"] == "0" and st2["labelW"] <= 1,
               "收起后标签淡出并宽度归零（宽 %d / opacity %s）" % (st2["labelW"], st2["labelOpacity"]))
            ok(st2["btns"] == 13, "13 个按钮一个都没少")
            ok(st2["pressed"] == "true" and st2["ls"] == "1",
               "按钮 aria-pressed=true + localStorage 记住（wxbot.navRail=1）")
            ok(st2["pillOpacity"] == "0" and st2["pillW"] <= 1,
               "账号胶囊也收成圆点（名字淡出 + 宽度归零）")
            ok(bool(st2["title"]), "收起后靠原生 title 报名字（悬停可见）")
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function("window.S && S.status")
            page.wait_for_timeout(320)
            ok(page.evaluate("document.documentElement.classList.contains('nav-compact')"),
               "刷新后仍是收起的（<head> 脚本在绘制前就套上 class）")
            page.click("#navRailToggle")
            page.wait_for_timeout(430)
            st3 = page.evaluate("""() => ({
                compact: document.documentElement.classList.contains('nav-compact'),
                w: Math.round(document.getElementById('mainNav').getBoundingClientRect().width),
                ls: localStorage.getItem('wxbot.navRail')
            })""")
            ok(not st3["compact"] and st3["w"] > 200,
               "再点一次展开（宽度回到 232 左右：%d）" % st3["w"])
            ok(st3["ls"] == "0", "展开也记住（下次刷新仍是展开）")
            ok(abs(st3["w"] - w0) <= 6, "展开后宽度与收起前一致（%d vs %d）" % (st3["w"], w0))
            print("\n   9c3) 宽屏下收起：内容吃满剩下的宽度（不在右边留一大片空）")
            page.set_viewport_size({"width": 1920, "height": 900})
            page.wait_for_timeout(400)
            wide_exp = page.evaluate("Math.round(document.querySelector('.shell > main').getBoundingClientRect().width)")
            page.click("#navRailToggle")
            page.wait_for_timeout(430)
            wide_col = page.evaluate("Math.round(document.querySelector('.shell > main').getBoundingClientRect().width)")
            ok(abs(wide_exp - 1440) <= 2, "展开态内容宽度仍是 1440（实际 %d）" % wide_exp)
            ok(wide_col > wide_exp + 200, "收起后内容吃满剩下的宽度（%d -> %d）" % (wide_exp, wide_col))
            page.click("#navRailToggle")
            page.wait_for_timeout(300)
            page.set_viewport_size({"width": 1440, "height": 900})
            page.wait_for_timeout(300)
            print("\n   9d) Ctrl+K 命令面板")
            page.keyboard.press("Control+k")
            page.wait_for_selector("#cmdkMask.show")
            n_items = page.eval_on_selector_all("#cmdkList [data-cmdk-i]", "els => els.length")
            ok(n_items == 16, "面板打开：13 页面 + 3 动作 = 16 项（实际 %d）" % n_items)
            ok(page.evaluate("document.body.classList.contains('modal-open')"),
               "打开时锁背景滚动")
            page.fill("#cmdkInput", "知识库")
            page.wait_for_timeout(120)
            names = page.eval_on_selector_all("#cmdkList .cmdk-item span:first-child",
                                             "els => els.map(e => e.textContent)")
            ok("知识库" in names, "输入「知识库」即筛：%s" % names)
            ok(names[0] == "知识库", "第一条是「知识库」（实际 %s）" % names[0])
            page.keyboard.press("Enter")
            page.wait_for_function("S.tab === 'kb'")
            ok(page.evaluate("S.tab") == "kb", "回车真的跳页")
            ok(not page.evaluate("CMDK.open"), "面板关掉了")
            ok(not page.evaluate("document.body.classList.contains('modal-open')"),
               "滚动锁还原")
            page.keyboard.press("Control+k")
            page.wait_for_selector("#cmdkMask.show")
            page.keyboard.press("Escape")
            page.wait_for_timeout(120)
            ok(not page.evaluate("CMDK.open"), "Esc 关闭")
            page.keyboard.press("Control+k")
            page.wait_for_selector("#cmdkMask.show")
            page.keyboard.press("Control+k")
            page.wait_for_timeout(120)
            ok(not page.evaluate("CMDK.open"), "再按一次 Ctrl+K 也能关（开关成对）")

            print("\n   9e) 徽标三态：只有异常才上色")
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function("window.S && S.status")
            page.wait_for_timeout(400)
            clean = page.evaluate("""() => {
                var out = [];
                document.querySelectorAll('#mainNav [data-badge]').forEach(function (el) {
                    if (el.className !== 'nav-badge' && el.className !== 'nav-badge is-muted') {
                        out.push(el.getAttribute('data-badge') + '=' + el.className);
                    }
                });
                return out;
            }""")
            ok(not clean, "一切正常 -> 没有徽标带异常色（实际 %s）" % clean[:4])
            kb_txt = page.eval_on_selector('#mainNav [data-badge="kb"]', "el => el.textContent")
            ok(kb_txt == "128", "知识库徽标读的是 status.kb_total（实际 %s）" % kb_txt)
            page.evaluate("""() => {
                S.status.health = [{name: 'x', ok: false}];
                S.status.health_total = 2; S.status.health_ok = 1;
                renderNavBadges();
            }""")
            dash_cls = page.eval_on_selector('#mainNav [data-badge="dash"]', "el => el.className")
            ok("is-bad" in dash_cls, "有服务连不上 -> 那一项 is-bad（实际 %s）" % dash_cls)
            g_cls = page.eval_on_selector('#mainNav [data-gbadge="public"]', "el => el.className")
            ok("is-bad" in g_cls, "组头也变红计数（实际 %s）" % g_cls)
            page.evaluate("""() => {
                S.status.health = []; S.status.health_total = 2; S.status.health_ok = 1;
                renderNavBadges();
            }""")
            dash_cls2 = page.eval_on_selector('#mainNav [data-badge="dash"]', "el => el.className")
            ok("is-warn" in dash_cls2 and "is-bad" not in dash_cls2,
               "只是探测不到 -> is-warn 橙（不是红）：%s" % dash_cls2)
            page.evaluate("""() => {
                S.status.health = []; S.status.health_total = 0; S.status.health_ok = 0;
                S.status.kb_total = 0; renderNavBadges();
            }""")
            kb_cls = page.eval_on_selector('#mainNav [data-badge="kb"]', "el => el.className")
            ok("is-warn" in kb_cls, "知识库 0 条 = 待办 -> 橙（实际 %s）" % kb_cls)

            print("\n   9f) 这一整段 0 console error")
            ok(not errors, "0 console error / pageerror（实际 %d：%s）" % (len(errors), errors[:3]))
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def main() -> int:
    print("=" * 72)
    print("admin/tests_nav_rail.py —— 左栏导航 / 徽标 / 分组折叠 / Ctrl+K 守卫")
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
