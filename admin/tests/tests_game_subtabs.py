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

#: 6 颗子标签的固定顺序（= GAME_CARDS 顺序 + 跨功能的「使用次数」排最后）
SUBTABS = ["blackjack", "tarot", "fortune", "checkin", "dice", "usage"]
#: 5 张功能卡在 DOM 里的容器 id（**写死**，别拼字符串 —— 回归要扫得到它）
CARD_CIDS = ["gameCardBlackjack", "gameCardTarot", "gameCardFortune",
             "gameCardCheckin", "gameCardDice"]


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


def fn_body(src: str, name: str) -> str:
    """取顶层函数的正文（从 `function 名字(` 到下一个顶格 `}`）。找不到返回空串。"""
    i = src.find("function %s(" % name)
    if i < 0:
        return ""
    j = src.find("\n}", i)
    return src[i:j + 2] if j > 0 else ""


def static_checks():
    print("\n1) 子标签只画一张卡")
    js = web_js_text(WEB)
    css = web_css_text(WEB)
    html = (WEB / "index.html").read_text(encoding="utf-8")

    detail = fn_body(js, "gameGroupDetailHtml")
    ok(bool(detail), "gameGroupDetailHtml 存在")
    if detail:
        ok(detail.count("gameCardHtml(") == 1,
           "gameCardHtml 在 gameGroupDetailHtml 里**只调 1 次**（实际 %d 次）"
           % detail.count("gameCardHtml("))
        # 🔴 2026-12-05 收紧：光数「文本出现 1 次」不够 —— 把那一次包进 .map()/forEach 就能

        for verb, label in ((".map(", ".map()"), (".forEach(", ".forEach()"),
                            ("for (", "for 循环"), ("while (", "while 循环"),
                            ("gameSubtabList()", "gameSubtabList()（按子标签列表画卡）"),
                            ("GAME_CARDS", "GAME_CARDS（按卡表画卡）")):
            ok(verb not in detail,
               "gameGroupDetailHtml 里没有 %s —— 一次只画一张卡，不许在循环里画" % label)
        ok(detail.count("gameCardBody(g, id)") == 1,
           "卡片正文按**选中的 id** 画（gameCardBody(g, id) 只出现 1 次）")
        ok("gameGroupHeaderHtml(g) + gameSubtabsHtml(g, id)" in detail,
           "群头 + 一排子标签 -> 然后才是那一张卡")
        ok("var id = gameCardTab(g);" in detail,
           "先写状态（gameCardTab 归一化 GAME.card）再渲染")
        ok("if (id === 'usage')" in detail and "gameGroupUsageHtml(g)" in detail,
           "「使用次数」横跨所有功能 -> 单独一块（不是功能卡、不上识别色）")
        ok("game-xuse" in detail, "「使用次数」用 .game-xuse（虚线框，中性）")
    sub = fn_body(js, "gameSubtabsHtml")
    ok(bool(sub) and "gameSubtabList().map" in sub, "子标签那排从 gameSubtabList() 画")
    ok("data-subtab=" in js, "子标签用 data-subtab")
    ok(len(re.findall(r"data-tab=", html)) == 13,
       "index.html 里 data-tab 仍恰好 13 处（子标签没混进去）")
    ok("data-subtab" not in html, "index.html 里没有 data-subtab（子标签由 JS 生成）")

    print("\n2) 21点那三样只在选中 21点时画（用户报过的真 bug）")
    show = fn_body(js, "gameHeaderShowBj")
    ok(bool(show) and "(GAME.card || '') === 'blackjack'" in show,
       "判定读的是 **GAME.card**（唯一状态源），不去 DOM 问「现在亮的是哪颗子标签」")
    bj = fn_body(js, "gameHeaderBjHtml")
    ok(bool(bj), "gameHeaderBjHtml 存在")
    if bj:
        ok("bjStatusBadge(cur)" in bj, "① 状态徽标搬进 gameHeaderBjHtml")
        ok("战绩周" in bj, "② 战绩周搬进 gameHeaderBjHtml")
        ok("data-game-reset" in bj and "清空当前局" in bj, "③ 清空当前局搬进 gameHeaderBjHtml")
    head = fn_body(js, "gameGroupHeaderHtml")
    ok(bool(head), "gameGroupHeaderHtml 存在")
    if head:
        ok("gameHeaderShowBj() ? gameHeaderBjHtml(g) : ''" in head,
           "群头自己**不再**直接画那三样（防止两处各画一份 = 两个源）")
        ok("esc(g.label || g.group_id)" in head and "主群" in head,
           "群名（h3）照旧画 —— 不是把整个群头都藏了")
        ok("gameGroupHeaderHtml(g)" in head, "签名保持 gameGroupHeaderHtml(g)")
    ok("gameGroupHeaderHtml(g)" in js, "调用点签名没被改")
    ok("data-game-reset" in js, "清空当前局的委托钩子还在（-> resetGame -> 二次确认）")

    print("\n3) 子标签顺序固定 + 识别色沿用 GAME_CARDS")
    m = re.search(r"var GAME_CARDS = \[(.*?)\n\];", js, re.S)
    ok(bool(m), "GAME_CARDS 存在")
    ids = re.findall(r"\{ id: '(\w+)', cid: '(\w+)'", m.group(1) if m else "")
    ok([i for i, _ in ids] == SUBTABS[:5], "5 张卡的顺序 = 21点→塔罗→运势→签到→掷骰子（实际 %s）"
       % [i for i, _ in ids])
    ok([c for _, c in ids] == CARD_CIDS, "5 个容器 id 写死且与回归扫的一致（实际 %s）"
       % [c for _, c in ids])
    lst = fn_body(js, "gameSubtabList")
    ok(bool(lst), "gameSubtabList 存在")
    if lst:
        ok("GAME_CARDS.forEach" in lst and "out.push({ id: 'usage'" in lst,
           "子标签顺序 = GAME_CARDS 顺序 + 「使用次数」排最后")
        ok("fc: ''" in lst, "「使用次数」横跨所有功能 -> **不上任何功能色**（中性）")
        ok("sort(" not in lst, "子标签那排**没有** sort（不许按「今天有没有数据」动态排序）")
    dft = fn_body(js, "gameCardDefault")
    ok(bool(dft), "gameCardDefault 存在")
    if dft:
        ok("g.current && g.current.status === 'playing'" in dft,
           "默认规则①：有进行中的局 -> 21点")
        ok("return hit || 'blackjack';" in dft, "默认规则③：都没有 -> 21点")
    tab = fn_body(js, "gameCardTab")
    ok(bool(tab), "gameCardTab 存在")
    if tab:
        ok("gameSubtabIds().indexOf(GAME.card) < 0" in tab and "GAME.card = gameCardDefault(g)" in tab,
           "默认规则**只在「一次都没选过」时跑**；选过之后切群/刷新都保留用户选的那张")
    ok("gameCardToday(g, id)" in js and "gameCardToday(g, t.id)" in js,
       "子标签的数字与卡片标题栏的数字**同一个来源**（gameCardToday，不两处各算一遍）")

    print("\n4) 塔罗 22 张牌表与后端逐字一致")
    try:
        from games.tarot import cards as tc
    except Exception as exc:                                    # noqa: BLE001
        skip("games.tarot.cards 不可用：%s" % exc)
        tc = None
    tm = re.search(r"var TAROT_TABLE = \[(.*?)\n\];", js, re.S)
    ok(bool(tm), "前端 TAROT_TABLE 存在")
    rows = re.findall(r"\['([^']+)', '([^']+)', \[([^\]]*)\], '([^']*)', \[([^\]]*)\], '([^']*)'\]",
                      tm.group(1) if tm else "")
    ok(len(rows) == 22, "前端镜像表正好 22 条（实际 %d）" % len(rows))
    if tc is not None:
        ok(tc.MAJOR_ARCANA == 22, "后端 MAJOR_ARCANA 也是 22（%s）" % tc.MAJOR_ARCANA)
        bad = []
        for i, (cn, en, up_kw, up_mn, rev_kw, rev_mn) in enumerate(rows):
            c = tc.CARDS[i]
            got_kw = tuple(x.strip().strip("'") for x in up_kw.split(",") if x.strip())
            got_rkw = tuple(x.strip().strip("'") for x in rev_kw.split(",") if x.strip())
            got = (cn, en, got_kw, up_mn, got_rkw, rev_mn)
            want = (c["name"], c["en"], tuple(c["up"]["keywords"]), c["up"]["meaning"],
                    tuple(c["rev"]["keywords"]), c["rev"]["meaning"])
            if got != want:
                bad.append("#%d %s/%s" % (i, cn, en))
        ok(not bad, "22 条与 games/tarot/cards.py **逐字一致**（中文名/英文名/正逆位关键词与牌义）"
           + ("" if not bad else "：不一致 %s" % bad[:5]))
    deck = fn_body(js, "tarotDeckList")
    ok(bool(deck) and "TAROT_TABLE.map" in deck, "牌库列表从 TAROT_TABLE 推出（唯一出口）")
    tile = fn_body(js, "tarotTileHtml")
    ok(bool(tile) and "data-tarot-card=" in tile, "每张牌一个 data-tarot-card 的按钮")
    if tile:
        ok("fmt(c.id)" in tile and "esc(c.name)" in tile and "esc(c.en)" in tile,
           "格子画编号 / 中文名 / 英文名三样")
    # ⚠️ .tarot-grid 的样式在 index.html 的内联 <style> 里（不在 13 个 CSS 文件里），
    #    所以两个来源都要看：JS 用它搭结构，HTML 里有它的 grid 规则。
    ok("tarot-grid" in js and ".tarot-grid" in html,
       "牌库平铺用 .tarot-grid（JS 搭结构 + HTML 内联样式里有 grid 规则）")

    print("\n5) 牌面文件名口径 + 防目录穿越")
    slug = fn_body(js, "tarotSlug")
    ok(bool(slug), "tarotSlug 存在")
    if slug:
        ok("toLowerCase()" in slug and "[^a-z0-9]+" in slug and "^_+|_+$/g" in slug,
           "slug 与 games/tarot/assets.py::slug 同口径（[^a-z0-9]+ 换成 _ 且去首尾 _）")
    if tc is not None:
        try:
            from games.tarot import assets as ta
            same = all(re.sub(r"[^a-z0-9]+", "_", en.lower()).strip("_") == ta.slug(en)
                       for en in ("The Fool", "Wheel of Fortune", "The Hanged Man", "Judgement"))
            ok(same, "前后端 slug 对同一批牌名算出同一个文件名")
        except Exception as exc:                                # noqa: BLE001
            skip("games.tarot.assets 不可用：%s" % exc)
    img = fn_body(js, "tarotImgUrl")
    ok(bool(img) and "tarotSlug(c.en)" in img,
       "文件名**只由牌表推出**（<slug>.jpg / <slug>_reversed.jpg），不接任何别的路径来源")
    face = fn_body(js, "tarotFaceHtml")
    ok(bool(face), "tarotFaceHtml 存在")
    if face:
        ok("if (!TAROT_IMG_OK)" in face and "tarot-ph" in face,
           "路由没就绪就**不引用**图片：先挡一道，返回虚线占位而不是 <img>（控制台 0 error 是硬断言）")
    ok("var TAROT_IMG_OK = true;" in js, "TAROT_IMG_OK=true（后端已有 GET /tarot/<file> 白名单路由）")

    print("\n6) 塔罗弹窗：正位 ｜ 逆位并排 + 牌义")
    panel = fn_body(js, "tarotFacePanelHtml")
    ok(bool(panel), "tarotFacePanelHtml 存在")
    if panel:
        ok("data-face=" in panel and "tarot-face" in panel, "两个 tarot-face 面板，data-face 区分")
        ok("class=\"kw\"" in panel and "class=\"mn\"" in panel,
           "牌义（关键词胶囊 + 一句话）都画")
    ok("openModal('tarotModal')" in js and "tarotModal" in html,
       "弹窗骨架在 index.html + 走 openModal/closeModal 那一套")
    ok("data-tarot-card" in js and "tarotCardOpen" in js, "点一张 -> 弹窗（事件委托）")
    tar = fn_body(js, "gameTarotHtml")
    ok(bool(tar) and "tarotTodayHtml(g) + tarotDeckHtml()" in tar,
       "塔罗卡 = ① 今天抽到的牌（明细） + ② 牌库（22 张）")
    today = fn_body(js, "tarotTodayHtml")
    if today:
        ok("未存档" in today and "无图" in today,
           "牌面没落盘就如实写「未存档」/「无图」（绝不编）")
        ok("tarotFaceHtml(c, c.reversed ? 'rev' : 'up', 'thumb')" in today,
           "后端把牌面落盘后自动出图（走 it.card 那条分支）")
        ok("kv 只存到天" in today, "「什么时候」只给到天，单元格 title 里写明（不假装有精确时间）")

    print("\n7) 选择带在 URL 上，但不新增历史条目")
    sync = fn_body(js, "gameSyncHash")
    ok(bool(sync), "gameSyncHash 存在")
    if sync:
        ok("if (S.tab !== 'game' || !GAME.card) { return; }" in sync,
           "只在「群内玩法」这一页写 URL：别的 tab 的 hash 一个字节都不动")
        ok("history.replaceState" in sync,
           "页面内改选择用 replaceState（**不新增历史条目** —— 否则点 6 次子标签后退要按 6 次）")
    apply = fn_body(js, "gameApplyHash")
    ok(bool(apply), "gameApplyHash 存在")
    if apply:
        # ⚠️ JS 源码里那个斜杠是转义写的（/^#game\/([a-z0-9_]+)/），所以别拿 "#game/" 去匹配。
        ok("#game" in apply and "[a-z0-9_]+" in apply and "exec(" in apply,
           "hash -> 状态（正则只认 #game/<小写字母数字下划线>，不认别的形状）")
        ok("gameHashKnown(id)" in apply and "id === GAME.card" in apply,
           "只认认识的子标签；没改就不算数")
    pick = fn_body(js, "gamePickCard")
    ok(bool(pick) and "GAME.card = id;" in pick and "renderGameGroupDetail();" in pick,
       "点子标签：**先写状态（GAME.card）**再重绘 —— DOM 不是状态源")
    ok("var BOOT_HASH = String(location.hash || '');" in js,
       "首屏 URL 上的完整 hash 必须在 switchTab 第一次执行**之前**抓下来（它会把第二段写掉）")
    tab_src = (WEB / "js" / "core" / "30-tab.js").read_text(encoding="utf-8")
    ok(".replace('#', '').split('/')[0]" in tab_src,
       "hashTab 只取**第一段**当 tab 名（不切开的话 #game/tarot 会被当非法 hash，刷新掉回仪表盘）")


# ------------------------------------------------------------------ 浏览器夹具
GROUPS = [
    {"group_id": "g_main", "label": "正式群", "sandbox": False, "is_main": True,
     "messages": 900, "members": 40},
    {"group_id": "g_sandbox", "label": "实验群", "sandbox": True, "is_main": False,
     "messages": 10, "members": 3},
]


def _group_payload(gid, label, is_main, playing=False):
    return {
        "group_id": gid, "label": label, "is_main": is_main, "has_data": True,
        "current": ({"status": "playing", "hands": []} if playing else None),
        "week": {"week": "2026-W49", "is_current": True},
        "hist_count": 5, "hist_limit": 20,
        "today": {"games": 3},
        "checkin": {"checked_today": 2},
        "usage": {"today": {"blackjack": 3, "tarot": 1, "checkin": 2, "dice": 1}},
        "tarot": {"date": "2026-12-05", "has_card": True, "items": [
            {"kind": "tarot", "speaker": "群友甲", "date": "2026-12-05",
             "card": {"name": "力量", "en": "Strength", "reversed": False}}]},
        "records": [],
    }


def _features(on=True):
    return {"switches": [
        {"key": "blackjack", "label": "21点", "on": on, "partial": False, "off_keys": []},
        {"key": "tarot", "label": "塔罗", "on": True, "partial": False, "off_keys": []},
        {"key": "checkin", "label": "签到", "on": True, "partial": False, "off_keys": []},
        {"key": "dice", "label": "掷骰子", "on": True, "partial": False, "off_keys": []},
    ], "master": True, "group_on": True,
        "usage": {"today": {"blackjack": 3, "tarot": 1, "checkin": 2, "dice": 1},
                   "week": {"blackjack": 9, "tarot": 4, "checkin": 6, "dice": 3}}}


GIF_1PX = (b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff"
           b"!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01"
           b"\x00\x00\x02\x02D\x01\x00;")


class Handler(BaseHTTPRequestHandler):
    server_version = "game-test/1.0"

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
        parsed = urlparse(self.path)
        path, q = parsed.path, parsed.query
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
                 "error_code": "", "groups_count": 2, "avatar": ""}]})
        elif path == "/api/groups":
            self._send({"items": GROUPS})
        elif path == "/api/asset_version":
            self._send({"v": "game-test"})
        elif path == "/api/game/features":
            self._send(_features())
        elif path == "/api/game/stats":
            gid = ""
            for part in q.split("&"):
                if part.startswith("group_id="):
                    gid = part.split("=", 1)[1]
            main = gid in ("g_main", "")
            self._send({"groups": [_group_payload(gid or "g_main",
                                               "正式群" if main else "实验群", main, main)]})
        elif path == "/api/game/history":
            self._send({"items": []})
        elif path == "/api/usage":
            self._send({"available": True, "total": 0, "daily": [],
                        "today": {"total_tokens": 12345, "requests": 10},
                        "split": {"all": {"requests": 10}, "fail": {"requests": 0}}})
        elif path == "/api/messages":
            now = int(time.time())
            self._send({"items": [{"ts": now - 60, "speaker": "群友", "content": "在吗"}],
                        "total": 1})
        elif path == "/api/kb/log":
            self._send({"available": True, "total": 7, "items": []})
        elif path == "/api/stickers":
            self._send({"items": [], "vocabulary": [], "builtin_tags": [], "blocks": [],
                        "grand_total": 66, "enabled_count": 40})
        elif path == "/api/ai/failover":
            self._send({"providers": [], "chain": [], "today_count": 0, "last": None})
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
        elif path.startswith("/tarot/"):
            self._send(GIF_1PX, ctype="image/gif")
        else:
            self._send({})

    def do_POST(self):
        self._send({"ok": True, "watchdog": {"armed": False, "beats": 1, "timeout": 15,
                                             "grace": 10, "idle_sec": 0, "pending": False}})


def _wait_game(page):
    page.wait_for_function("window.S && S.status && S.status.groups.length === 2")
    page.wait_for_function("document.querySelectorAll('#gameGroupDetail [data-subtab]').length === 6",
                           timeout=8000)
    page.wait_for_timeout(300)


def browser_checks():
    print("\n8) 浏览器：只画一张卡 / 21点三样只在 21点 / 顺序固定 / 塔罗弹窗")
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
            page.goto(base + "/#game", wait_until="domcontentloaded")
            _wait_game(page)

            print("\n   8a) 一次只画一张卡")
            n_sub = page.eval_on_selector_all("#gameGroupDetail [data-subtab]", "els => els.length")
            ok(n_sub == 6, "6 颗子标签（5 张功能卡 + 跨功能的「使用次数」）：实际 %d" % n_sub)
            ids = page.eval_on_selector_all("#gameGroupDetail [data-subtab]",
                                            "els => els.map(e => e.getAttribute('data-subtab'))")
            ok(ids == SUBTABS, "子标签顺序固定 = 21点→塔罗→运势→签到→掷骰子→使用次数（实际 %s）" % ids)
            ok(page.eval_on_selector_all("#gameGroupDetail [data-tab]", "els => els.length") == 0,
               "子标签没有一个用 data-tab（那是顶部一级页签的钩子）")
            cards = page.eval_on_selector_all("#gameGroupDetail .fcard", "els => els.length")
            ok(cards == 1, "🔴 只画**一张**功能卡（实际 %d 张）" % cards)
            ok(page.eval_on_selector_all("#gameGroupDetail .game-xuse", "els => els.length") == 0,
               "选中功能卡时没有「使用次数」那一块")
            ok(page.evaluate("GAME.card") == "blackjack",
               "有进行中的局 -> 默认选中 21点（实际 %s）" % page.evaluate("GAME.card"))
            ok(page.evaluate("location.hash") == "#game/blackjack",
               "选中的子标签带在 URL 上（实际 %s）" % page.evaluate("location.hash"))

            print("\n   8b) 21点那三样只在 21点时画（用户报过的真 bug）")
            head = page.inner_text("#gameGroupDetail .g-dhead")
            ok("战绩周" in head and "清空当前局" in head,
               "选中 21点：群头有「战绩周 … 共 N 局」+【清空当前局】：%s" % head[:80])
            ok("正式群" in head, "群名照旧（含主群徽标）")
            page.click('#gameGroupDetail [data-subtab="tarot"]')
            page.wait_for_timeout(250)
            head2 = page.inner_text("#gameGroupDetail .g-dhead")
            ok("战绩周" not in head2 and "清空当前局" not in head2,
               "🔴 切到塔罗：那三样**全都不在**了（%s）" % head2[:60])
            ok("正式群" in head2, "群头本身还在（只藏 21点那三样，不是把整块藏了）")
            ok(page.eval_on_selector_all("#gameGroupDetail [data-game-reset]", "els => els.length") == 0,
               "塔罗卡里没有【清空当前局】按钮")
            bad = []
            for other in ("fortune", "checkin", "dice", "usage"):
                page.click('#gameGroupDetail [data-subtab="%s"]' % other)
                page.wait_for_timeout(200)
                h = page.inner_text("#gameGroupDetail .g-dhead")
                if "战绩周" in h or "清空当前局" in h:
                    bad.append("%s -> %s" % (other, h[:50]))
            ok(not bad, "切到 运势 / 签到 / 掷骰子 / 使用次数：同样不显示那三样"
               + ("" if not bad else "：%s" % bad))
            page.click('#gameGroupDetail [data-subtab="blackjack"]')
            page.wait_for_timeout(250)
            head3 = page.inner_text("#gameGroupDetail .g-dhead")
            ok("战绩周" in head3 and "清空当前局" in head3,
               "切回 21点：那三样**又回来了**（隐藏 / 显示双向都验）")
            ok(page.eval_on_selector_all("#gameGroupDetail .fcard", "els => els.length") == 1,
               "来回切之后仍然只画一张卡")

            print("\n   8c) 「使用次数」是汇总：21点的数字照旧保留")
            page.click('#gameGroupDetail [data-subtab="usage"]')
            page.wait_for_timeout(250)
            xuse = page.inner_text("#gameGroupDetail .game-xuse")
            ok(page.eval_on_selector_all("#gameGroupDetail .fcard", "els => els.length") == 0,
               "选中「使用次数」-> 没有功能卡（它横跨所有功能，不是功能卡）")
            ok("21点" in xuse and "3" in xuse,
               "「使用次数」那一块里 21点的数字**仍然保留**：%s" % xuse[:80])
            ok(page.eval_on_selector_all("#gameGroupDetail .game-subtab.neutral",
                                         "els => els.length") == 1,
               "「使用次数」那颗子标签是 neutral（不上任何功能色）")

            print("\n   8d) 塔罗：22 格牌库 + 正位｜逆位并排")
            page.click('#gameGroupDetail [data-subtab="tarot"]')
            page.wait_for_timeout(300)
            tiles = page.eval_on_selector_all("#gameGroupDetail [data-tarot-card]", "els => els.length")
            ok(tiles == 22, "塔罗那张卡里有牌库 22 格（实际 %d）" % tiles)
            stray = []
            for other in ("blackjack", "fortune", "checkin", "dice", "usage"):
                page.click('#gameGroupDetail [data-subtab="%s"]' % other)
                page.wait_for_timeout(180)
                n = page.eval_on_selector_all("#gameGroupDetail [data-tarot-card]", "els => els.length")
                if n != 0:
                    stray.append("%s=%d" % (other, n))
            ok(not stray, "别的 5 颗子标签里牌库格子都是 0" + ("" if not stray else "：%s" % stray))
            page.click('#gameGroupDetail [data-subtab="tarot"]')
            page.wait_for_timeout(250)
            first = page.inner_text("#gameGroupDetail [data-tarot-card='0']")
            ok("愚者" in first and "The Fool" in first, "第一格是 0 · 愚者 · The Fool（%s）" % first[:40])
            page.click("#gameGroupDetail [data-tarot-card='0']")
            page.wait_for_selector("#tarotModal.show")
            page.wait_for_timeout(250)
            faces = page.eval_on_selector_all("#tarotModal .tarot-face",
                                              "els => els.map(e => e.getAttribute('data-face'))")
            ok(faces == ["up", "rev"], "弹窗里**正位 ｜ 逆位并排**（data-face=%s）" % faces)
            geo = page.evaluate("""() => {
                var fs = Array.from(document.querySelectorAll('#tarotModal .tarot-face'));
                return fs.map(function (f) { var r = f.getBoundingClientRect();
                    return { top: Math.round(r.top), left: Math.round(r.left), w: Math.round(r.width) }; });
            }""")
            ok(len(geo) == 2 and geo[0]["w"] > 0 and geo[1]["w"] > 0,
               "两栏都有宽度（不是塌成 0）：%s" % geo)
            ok(len(geo) == 2 and geo[0]["left"] < geo[1]["left"] and geo[0]["top"] == geo[1]["top"],
               "左右并排（同一行、左边是正位）：%s" % geo)
            mtext = page.inner_text("#tarotModal")
            ok("愚者" in mtext and "The Fool" in mtext, "弹窗里有牌号牌名")
            ok("正位" in mtext and "逆位" in mtext, "两栏都标了正位 / 逆位")
            ok("开始" in mtext and "冒险" in mtext, "正位关键词胶囊画了")
            ok("全新的开始" in mtext, "正位牌义画了")
            ok("鲁莽" in mtext, "逆位关键词画了")
            ok(page.eval_on_selector_all("#tarotModal .kw span", "els => els.length") >= 4,
               "关键词是胶囊（.kw span）")
            ok(page.evaluate("document.body.classList.contains('modal-open')"),
               "弹窗打开时锁背景滚动")
            page.keyboard.press("Escape")
            page.wait_for_timeout(250)
            ok(page.evaluate("!document.getElementById('tarotModal').classList.contains('show')"),
               "Esc 关闭（走 closeTopModal / closeModal）")
            ok(not page.evaluate("document.body.classList.contains('modal-open')"),
               "关闭后滚动锁还原")

            print("\n   8e) 选择带在 URL 上，但不新增历史条目")
            before = page.evaluate("history.length")
            for tid in ("blackjack", "tarot", "fortune", "checkin", "dice", "usage"):
                page.click('#gameGroupDetail [data-subtab="%s"]' % tid)
                page.wait_for_timeout(150)
            after = page.evaluate("history.length")
            ok(after == before,
               "点 6 次子标签 **不新增历史条目**（%d -> %d）—— 否则后退要按 6 次" % (before, after))
            ok(page.evaluate("location.hash") == "#game/usage",
               "URL 跟着选中的子标签（实际 %s）" % page.evaluate("location.hash"))
            page.goto(base + "/#game/tarot", wait_until="domcontentloaded")
            _wait_game(page)
            ok(page.evaluate("GAME.card") == "tarot",
               "刷新在 #game/tarot -> 还在塔罗那张卡（实际 %s）" % page.evaluate("GAME.card"))
            ok(page.eval_on_selector_all("#gameGroupDetail .fcard", "els => els.length") == 1,
               "刷新后仍然只画一张卡")
            ok("战绩周" not in page.inner_text("#gameGroupDetail .g-dhead"),
               "刷新在塔罗卡上：群头没有 21点那三样")
            page.click('#mainNav .main-nav-btn[data-tab="dash"]')
            page.wait_for_function("location.hash === '#dash'")
            page.click('#mainNav .main-nav-btn[data-tab="game"]')
            page.wait_for_timeout(400)
            # 切走时 #game/tarot 被 switchTab 那句 `location.hash = name` 写成 #game；
            # 切回来时 gameSyncHash 又把**用户选中的子标签**写回 URL（保留选择是设计意图）。
            # 要钉的是：① 别的 tab 的 hash 没被写坏；② 子标签那段的格式始终是 #game/<已知 id>。
            back = page.evaluate("location.hash")
            ok(back == "#game" or back == "#game/tarot",
               "切走再切回来：URL 是 #game 或 #game/<选中的子标签>（别的 tab 的 hash 没被写坏）：%s"
               % back)
            ok(page.evaluate("S.tab") == "game" and page.evaluate("GAME.card") == "tarot",
               "切回来还在群内玩法页、还在用户选的那张卡上")

            print("\n   8f) 这一整段 0 console error")
            ok(not errors, "0 console error / pageerror（实际 %d：%s）" % (len(errors), errors[:3]))
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def main() -> int:
    print("=" * 72)
    print("admin/tests_game_subtabs.py —— 群内玩法子标签 / 21点专属三样 / 塔罗牌面守卫")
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
