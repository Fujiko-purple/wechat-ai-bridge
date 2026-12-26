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

#: 首页 11 个骨架容器（改名要连测试一起改 —— 10-dashboard.js 的 renderHome* 按这些 id 填）
SKELETON = ("dhBar", "dashAlerts", "dhToday", "dhActivity", "dhSpeed", "dhCost",
            "dhGroups", "dhPlay", "dhProviders", "dhKb", "dhArchive")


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
    print("\n1) 11 个骨架容器在 HTML 里，且真的有人填")
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = web_js_text(WEB)
    css = web_css_text(WEB)
    dash_src = (WEB / "js" / "pages" / "10-dashboard.js").read_text(encoding="utf-8")

    missing = [i for i in SKELETON if ('id="%s"' % i) not in html]
    ok(not missing, "11 个骨架 id 都在 index.html 里" + ("" if not missing else "：缺 %s" % missing))
    unfilled = [i for i in SKELETON
                if ("#" + i) not in dash_src and ("'" + i + "'") not in dash_src]
    ok(not unfilled, "11 个骨架都真的有渲染代码在填（防「骨架在、没人填」）"
       + ("" if not unfilled else "：%s" % unfilled))
    ok('id="dashAlerts" hidden' in html, "异常条容器默认 hidden（首屏不许先闪一个空条）")
    ok(".dh-alerts[hidden]{display:none}" in css,
       "异常条 hidden 显式写 display:none（项目踩过 4 次的坑）")

    print("\n2) 三层顺序：状态条 -> 异常条 -> 今日带 -> 网格 -> 档案")
    order = [html.index('id="%s"' % i) for i in SKELETON]
    ok(order == sorted(order), "8 块在 HTML 里的顺序就是三层顺序")
    ok("var DASH_SILENT_SEC = 6 * 3600;" in js, "「静了」阈值仍是 6 小时（一个字没动）")
    ok(".dh-tile.is-muted" in css and ".dh-row.is-muted" in css,
       "「静了」是灰字（is-muted），不是红/橙 —— 提示不是故障")
    ok("is-muted" in css and "is-warn" in css and "is-bad" in css,
       "三态 class 都在 CSS 里（is-warn / is-bad / is-muted）")
    ok("border-left:3px solid" in css, "异常态 = 3px 左色条（+ 浅底 + 语义色文字）")
    ok("minmax(0,1fr)" in css, "网格列用 minmax(0,1fr)（默认 auto 会被 min-content 撑破，踩过）")
    ok("--dh-teal" in css and 'html[data-theme="dark"]' in css,
       "深海青 token 只在首页这批新块用，且有亮/深两套")

    print("\n3) 异常条：无异常时整块不渲染")
    rda = fn_body(js, "renderDashAlerts")
    ok(bool(rda), "renderDashAlerts 存在")
    if rda:
        ok("box.hidden = !n;" in rda, "按条数决定显不显示（box.hidden = !n）")
        ok("if (!n) { box.innerHTML = ''; return; }" in rda or "if (!n) { patchHtml(box, ''); return; }" in rda,
           "没有异常时**清空并提前返回**（不占位、不写「今天没事」）")
        ok("esc(it.sev" in rda, "每条带语义色 class")
        ok("data-jump" in rda, "每条可点（带上下文跳详情）")
    ok("renderDashAlerts(dashAnomalies())" in js, "渲染前先算异常（renderDashAlerts(dashAnomalies())）")

    print("\n4) 异常规则：自相矛盾必须**同一个群**比（v1 真误报过）")
    gga = fn_body(js, "gameGroupAlerts")
    ok(bool(gga), "gameGroupAlerts 存在")
    if gga:
        ok("!sw.on && !sw.partial && n > 0" in gga,
           "① 真矛盾判据：这一群这个功能关着，**这一群**今天却用过")
        ok("v.usage.today" in gga, "次数取的是**这一群**的 usage.today（不是全群合计）")
        ok("if (!v || !v.switches || !v.usage) { return; }" in gga,
           "数据没到齐的群**跳过**（不知道就不报 —— 宁可少报也不误报）")
        ok("sev: 'bad'" in gga,
           "真矛盾还是 bad（红）—— 这条没动")
        ok("idle" not in gga and "GAME_IDLE_WEEK" not in js,   # 常量也一起删了，别留死代码
           "✂️ 不再积累 idle 列表（「开着但 N 天没用」那条建议已删，用户要求）")
        ok(gga.count("out.push(") == 1,
           "一个群最多报一条（只剩真矛盾；4 个功能列 4 条那种刷屏也没了）")
        ok("document." not in gga and "fetch(" not in gga and "get(" not in gga,
           "gameGroupAlerts 是纯函数（不碰 DOM、不发请求 -> 回归能直接喂假数据）")
    ok("gameGroupAlerts(s.groups || [], gameFeatPer())" in js,
       "首页异常条走的是它（按群那份数据）")
    ok("gameGroupAlerts(((S.status || {}).groups || []), gameFeatPer())" in js,
       "左栏徽标走的是**同一个**纯函数（两处不会再漂）")
    ok("function loadHomeFeaturesPer" in js and "group_id=" in js,
       "按群那份数据的入口：逐群 /api/game/features?group_id=…")
    ok("function gameFeatPer" in js, "gameFeatPer 存在（读 GAME.featPer）")

    print("\n5) 异常规则：其余四条")
    da = fn_body(js, "dashAnomalies")
    ok(bool(da), "dashAnomalies 存在")
    if da:
        ok("h.ok === false" in da, "连不上 -> 红")
        ok("tot > ok" in da, "健康不足（只是探测不到）-> 橙")
        ok("dashFailToday()" not in da,
           "✂️ 今日失败不再进异常条（「今日四格」里已经有一格，重复 = 同一件事说两遍）")
        ok("失败 ' + fmt(fail.requests)" not in da,
           "异常条里没有第二条失败文案（发红交给那一格）")
        ok("today_count" in da, "主家不稳（今天自动切换过服务商）也在异常条里")
        ok("S.forge" in da, "炼库异常也在异常条里")
        ok("document." not in da, "dashAnomalies 是纯函数（只读现有状态对象）")
    ok("if (!u || !u.today) { return null; }" in js,
       "今日失败：没拉到就返回 null（别把「还不知道」画成「0 次失败」）")

    print("\n6) 轮询分层（别把它改回「全都 5 秒」）")
    ok("var POLL_STATUS_MS = 5000;" in js, "status 5 秒")
    ok("var POLL_FORGE_MS = 15000;" in js, "forge 15 秒")
    ok("var POLL_HOME_MS = 60000;" in js, "首页其余 60 秒")
    ok("now - (HOME_SRC_AT[key] || 0) < POLL_HOME_MS" in js,
       "首页数据源走 POLL_HOME_MS 节流（节流在加载器**内部**，两个调用方共用同一窗口）")
    ok("var HOME_SRC_AT = { msgs: 0, feat: 0, per: 0, kblog: 0, ov: 0 };" in js,
       "五条数据源各有自己的节流键")
    ok("if (!gs.length) { return Promise.resolve(); }" in js,
       "没拿到群列表的那次**不占节流窗口**（否则首页④永远停在「加载中…」）")
    ok("DASH.auxT = haveStatus ? now : 0;" in js,
       "loadHomeAux：没群列表的那次不写 auxT（启动顺序的坑，实测踩过）")
    ok("if (S._forgeT && now - S._forgeT < POLL_FORGE_MS)" in js,
       "炼库心跳用 POLL_FORGE_MS（旧的写死 15000 已换掉）")
    # 2026-12-06（审计 D-04/D-09）：5 秒主轮询从 modals/10-context.js 末尾搬到 core/60-heartbeat.js，
    # 并加了 document.hidden 暂停 + 每拍只打一次 /api/status。这里钉的是「用常量、不写死 5000」。
    hb = (WEB / "js" / "core" / "60-heartbeat.js").read_text(encoding="utf-8")
    ok("setInterval(statusPollTick, POLL_STATUS_MS)" in hb,
       "状态轮询用 POLL_STATUS_MS（没有写死的 5000 尾巴）")
    ok("if (document.hidden) { return; }" in hb,
       "状态轮询在后台标签页里不打请求（审计 D-09）")
    lf = fn_body(js, "loadHomeFeatures")
    ok(bool(lf) and "GAME.featGlobal = d" in lf,
       "玩法全局那份写进 GAME.featGlobal（玩法页也在读它，同一个状态源）")
    lfp = fn_body(js, "loadHomeFeaturesPer")
    if lfp:
        ok("GAME.featPer[gid] = d" in lfp, "按群那份写进 GAME.featPer[gid]")
        ok("单群失败" in lfp, "某一群拉失败 -> 保留上一份（不把整块拖下水）")
    ok("if (DASH.stickers) { return Promise.resolve(); }" in js,
       "表情张数首屏拉一次就够（不进 60 秒轮询）")

    print("\n7) 不造第二状态源 + 绝不重绘 #mainNav")
    ok("usage: null" in js and "msgs: {}" in js and "kbAdd: null" in js,
       "DASH 只放首页专有的（今日用量 / 每群最近消息 / 知识增量 / 表情张数）")
    ok("loadFailover()" in js, "故障转移复用模型页的 S.fo（不另存一份）")
    ok("GAME.featGlobal" in js, "玩法复用 GAME.featGlobal（不另存一份）")
    ok("mainNav').innerHTML" not in js, "全量 JS 里没有 mainNav 的 innerHTML 重写")
    idt = fn_body(js, "initDashTab")
    ok(bool(idt), "initDashTab 存在")
    if idt:
        ok(idt.count("addEventListener('click'") == 1,
           "首页点击走**一次**事件委托（绑在 #page-dash 上，不绑卡片）")
        ok("[data-dash-grp]" in idt and "dashPickGroup" in idt,
           "群胶囊先判（点它只换群、不跳页），且走 data-dash-grp（不是 data-tab）")
        ok("e.preventDefault(); dashPickGroup" in idt,
           "点群胶囊要 preventDefault（否则顺带跳走整个页面）")
        ok("t.tagName === 'BUTTON'" in idt,
           "键盘：真正的 button/a/input 不重复触发（只处理 div[role=button]）")
    ok("var DASH_SEL_KEY = 'wxbot.dash.grp';" in js,
       "群选择记进 localStorage（刷新后还在同一个群上）")

    print("\n8) 群胶囊：主群第一顺位 + 默认选中主群")
    gmf = fn_body(js, "dashGroupsMainFirst")
    ok(bool(gmf), "dashGroupsMainFirst 存在")
    if gmf:
        ok("g.is_main && !main" in gmf, "主群排最前")
        ok("return main ? [main].concat(rest) : rest;" in gmf,
           "**稳定前插**：只把 is_main 那个挪到队首，其余群顺序一个字不动")
    ddg = fn_body(js, "dashDefaultGroup")
    ok(bool(ddg), "dashDefaultGroup 存在")
    if ddg:
        ok("first.is_main && dashGroupLastTs(first.group_id) > 0" in ddg,
           "默认选中 = **有数据的主群**（主群没消息才退回最近有消息的群）")
        ok("dashGroupsByFresh(s)[0]" in ddg, "退回规则：最近有消息的那个群")
    dsel = fn_body(js, "dashSelected")
    ok(bool(dsel), "dashSelected 存在")
    if dsel:
        ok("if (!DASH.selPinned)" in dsel and "DASH.selPinned = true" in dsel,
           "用户选过的才 pin（存下的选择也算用户选的）")
        ok("if (DASH.selPinned) {" in dsel and "return DASH.sel;" in dsel,
           "pin 住且群还在 -> 留着不动（切 tab / 刷新 / 跳回来都不丢）")
        ok("if (list.length) { dashSelRemember(''); }" in dsel,
           "只在「确实拿到了群列表、但选中的群不在里面」时才作废（首屏空列表不算群被删）")
        ok("DASH.sel = dashDefaultGroup(s).group_id;" in dsel,
           "没选过 -> **每一轮都重算默认**（消息一到就归一化到主群）")
    ok("data-dash-grp=" in js, "群胶囊用 data-dash-grp（**不是 data-tab** —— 那是页签钩子）")
    dsh = fn_body(js, "dashSetHtml")
    ok(bool(dsh) and "DASH.html[id] === html" in dsh,
       "dashSetHtml 有「上一版 HTML 一致就不碰 DOM」判据（保住焦点、不闪）")


    print("\n8a) 首页重做（2026-12-07）：三个「质」+ 一份聚合数据")
    dash_css = (WEB / "css" / "40-dashboard.css").read_text(encoding="utf-8")
    comp_css = (WEB / "css" / "20-components.css").read_text(encoding="utf-8")
    ovl = fn_body(js, "loadHomeOverview")
    ok(bool(ovl), "loadHomeOverview 存在（今天这一带的唯一数据源）")
    if ovl:
        ok("homeSrcDue('ov', force)" in ovl,
           "聚合接口和别的首页数据源**共用** 60 秒节流窗口（不放大请求数）")
        ok("'/api/dash/overview?days=7'" in ovl, "地址是 /api/dash/overview?days=7")
        ok("DASH.ov = d" in ovl, "只写 DASH.ov 一份（不造第二状态源）")
    ok("loadHomeOverview(force)" in js, "loadHomeAux 里真的调它（否则块永远空着）")
    rt = fn_body(js, "renderHomeToday")
    ok(rt.count("tiles.push(dashTile(") == 4, "今日带回落到 4 格（量之外每格带一个质）")
    ok("中位 ' + dashMs(L.p50_ms)" in rt, "回复格带中位耗时")
    ok("每条 ' + dashWan(cpr)" in rt and "输入占 ' + inPct" in rt,
       "花费格带「每条回复多少 token + 输入占比」（贵不贵看得见）")
    ok("'群友 ' + fmt(otherN)" in rt and "机器人 ' + fmt(ownN)" in rt,
       "群消息格给收发布局（群友 vs 机器人，不只一个总数）")
    ok("'还没读到（不是 0）'" in rt and "failN == null ? '?'" in rt,
       "失败格：读不到 ≠ 0（主数字写 ?，副行说明还没读到）")
    ok("(failN ? 'bad' : '')" in rt,
       "有失败 -> 红（用户要求；失败率高低只写在副行，不再分橙/红）")
    ok("今日 Token" not in dash_src and "今天玩了几局" not in dash_src,
       "首页去掉了两个旧格（今日 Token / 今天玩了几局）——同一批数字不许两份渲染")
    sp = fn_body(js, "renderHomeSpeed")
    ok(bool(sp) and "p50_ms" in sp and "p90_ms" in sp and "slowest" in sp,
       "「回复耗时」：中位 / p90 / 最慢三条")
    ok("L.buckets" in sp and "dh-blegend" in sp, "分桶条 + 图例（不是只有两个数字）")
    ok("function dashWan(" in js and "if (n >= 1e4) { return (n / 1e4).toFixed(1)" in js,
       "token 一律给 1 位小数（每条回复 11.5 万，不是被 fmtShort 抹成 12 万）")
    ok("function dashMs(" in js and js.count("function dashMs(") == 1,
       "毫秒格式化只有一份实现（交给全局 dur()，不自造第二套）")
    cs = fn_body(js, "renderHomeCost")
    ok(bool(cs) and "ov.by_kind" in cs and "ov.by_model" in cs,
       "「用量构成」：按用途 + 按模型")
    ok("daily" in cs and "cost_per_reply" in cs, "每条回复的 token 趋势（上下文在变胖就能提前看见）")
    ok("¥" not in cs and "元" not in cs,
       "刻意**不做金额估算**（各家单价不一样，算出来是编）")
    ok("DASH_KIND_LABEL" in js and "toolplan: '工具规划'" in js and "kbplan: '检索规划'" in js,
       "用途名与 llm/aux_chain.py::AUX_META 对齐（同一个东西不许两个名字）")
    ac = fn_body(js, "renderHomeActivity")
    ok(bool(ac) and "dashBars(hours)" in ac, "「活跃分布」：近 24 小时分时柱")
    ok("act.groups" in ac and "data-jump-ctx" in ac, "每群一行，点它直接进那个群的最近消息")
    ok(".dh-meter" in dash_css and ".dh-bars" in dash_css and ".dh-spark" in dash_css,
       "图元（占比条 / 分时柱 / 迷你趋势）都在 40-dashboard.css 里")
    ok(".dh-span2" in dash_css, "回帖块横跨两列（.dh-span2）")
    ok("@media (min-width:1900px)" in dash_css and "repeat(3,minmax(0,1fr))" in dash_css,
       "超宽屏（侧栏收起）三列：两列被拉到 1200px+ 会很空")
    ok(".dh-cat1" in dash_css and "--dh-cat5" in dash_css and "c: 'cat' + (i + 1)" in js,
       "「用量构成」用分类色板（五个色相）—— 同一色的深浅做分类 = 五段看着一样（用户报的）")
    ok("--dh-warm" in dash_css and ".dh-c5{background:var(--dh-warm)}" in dash_css,
       "速度分桶是顺序色阶（青 -> 灰 -> 琥珀），慢的那截一眼能认出来")
    ok(".dh-row.dh-tap2:hover," in comp_css and ".dh-row:hover" not in dash_css,
       "可点行并进 --row-hover 那一组（组件里不许自己写悬停底色）")


# ------------------------------------------------------------------ 浏览器夹具
GROUPS = [
    {"group_id": "g_sandbox", "label": "实验群", "sandbox": True, "is_main": False,
     "messages": 10, "members": 3},
    {"group_id": "g_main", "label": "正式群", "sandbox": False, "is_main": True,
     "messages": 900, "members": 40},
    {"group_id": "g_other", "label": "吹水群", "sandbox": False, "is_main": False,
     "messages": 120, "members": 12},
]


def _status(port, **over):
    s = {
        "account": "a1", "generation": 1, "login_state": "ready",
        "readonly": False, "readonly_reason": "", "readonly_guard": False,
        "login_account": "wxid_a1", "account_state": "ready", "boot_readonly_reason": "",
        "bot_name": "守卫测试", "pid": 4321, "uptime_sec": 10, "uptime_text": "10 秒",
        "started_at": int(time.time()) - 10,
        "web": {"host": "127.0.0.1", "port": port},
        "groups": GROUPS, "health": [], "health_total": 0, "health_ok": 0,
        "kb_total": 128, "kb_enabled": 100,
        "usage_today": {"total_tokens": 12345},
        "usage": {"total_tokens": 987654},
        "messages_total": 4242,
        "usage_available": True, "model": "test-model", "ai_base_url": "",
        "sender_mode": "test", "persona_len": 0, "name_aliases": [],
        "watchdog": {"armed": False, "beats": 0, "timeout": 15, "grace": 10,
                     "idle_sec": 0, "pending": False},
        "logs": {"count": 0, "capacity": 2000},
    }
    s.update(over)
    return s


def _features(on=True, today=0, week=None):
    switches = [
        {"key": "blackjack", "label": "21点", "on": on, "partial": False},
        {"key": "tarot", "label": "塔罗", "on": True, "partial": False},
        {"key": "checkin", "label": "签到", "on": True, "partial": False},
        {"key": "dice", "label": "掷骰子", "on": True, "partial": False},
    ]
    return {"switches": switches, "master": True, "group_on": True,
            "usage": {"today": {"blackjack": today, "tarot": 0, "checkin": 0, "dice": 0},
                       # ⚠️ week 默认**每个功能都有量**：week=0 且开关开着 = 「开着但 7 天没用」建议，
                       #    那会让夹具的「无异常」前提不成立（这一版就是被它坑出 6 条假失败）。
                       "week": week if week is not None else
                       {"blackjack": 3, "tarot": 2, "checkin": 2, "dice": 2}}}


def _overview():
    """首页聚合接口的夹具（形状照 .scratch/dash-overview-contract.md，数字是编的）。"""
    now = int(time.time())
    buckets = [
        {"key": "lt20", "label": "<20 秒", "n": 17, "pct": 20.7},
        {"key": "20_40", "label": "20–40 秒", "n": 14, "pct": 17.1},
        {"key": "40_60", "label": "40–60 秒", "n": 30, "pct": 36.6},
        {"key": "60_90", "label": "60–90 秒", "n": 16, "pct": 19.5},
        {"key": "gt90", "label": ">90 秒", "n": 5, "pct": 6.1},
    ]
    slowest = [{"ts": now - 300 - i * 60, "ms": ms, "model": "gemini-4-hydrogen",
                "request_id": "r1%d" % i, "speaker": "群友", "group_id": "g_main"}
               for i, ms in enumerate([195241, 129736, 90636])]
    groups = [
        {"group_id": "g_main", "label": "正式群", "messages": 200, "own": 90,
         "last_ts": now - 60, "last_text": "在吗", "last_speaker": "群友", "last_own": False},
        {"group_id": "g_sandbox", "label": "实验群", "messages": 53, "own": 12,
         "last_ts": now - 8 * 3600, "last_text": "测试", "last_speaker": "我", "last_own": True},
        {"group_id": "g_other", "label": "吹水群", "messages": 0, "own": 0,
         "last_ts": 0, "last_text": "", "last_speaker": "", "last_own": False},
    ]
    return {
        "available": True, "now_ts": now, "days": 7,
        "today": {"since_ts": now - 3600, "requests": 10, "prompt_tokens": 9000,
                  "completion_tokens": 1000, "total_tokens": 10000, "ok_requests": 9,
                  "fail_requests": 1, "fail_total_tokens": 300, "unknown_requests": 0,
                  "reply_calls": 8, "toolplan_calls": 8, "kbplan_calls": 8,
                  "summary_calls": 0, "digest_calls": 0,
                  "reply_prompt_tokens": 7000, "reply_completion_tokens": 800,
                  "cost_per_reply": 1250},
        "prev": {"requests": 8, "total_tokens": 8000, "reply_calls": 6,
                 "fail_requests": 0, "cost_per_reply": 1500},
        "latency": {"n": 82, "avg_ms": 50078, "p50_ms": 50109, "p90_ms": 90136,
                    "max_ms": 195241, "buckets": buckets, "slowest": slowest},
        "hourly": [{"hour": h, "hh": "%02d:00" % h, "calls": (h % 5) * 3,
                    "replies": h % 4, "tokens": (h % 7) * 1000} for h in range(24)],
        "daily": [{"date": "2026-12-0%d" % (i + 1), "requests": 100 + i,
                   "total_tokens": 1000000 * (i + 1), "reply_calls": 10 + i,
                   "cost_per_reply": 50000 + i * 8000} for i in range(7)],
        "by_kind": [{"kind": "reply", "requests": 8, "total_tokens": 5000, "pct": 50.0},
                    {"kind": "toolplan", "requests": 8, "total_tokens": 3000, "pct": 30.0},
                    {"kind": "kbplan", "requests": 8, "total_tokens": 1100, "pct": 11.0},
                    {"kind": "digest", "requests": 1, "total_tokens": 600, "pct": 6.0},
                    {"kind": "summary", "requests": 1, "total_tokens": 300, "pct": 3.0}],
        "by_model": [{"model": "gemini-4-hydrogen", "requests": 8,
                      "total_tokens": 5226, "fail_requests": 0, "pct": 52.0},
                     {"model": "cn:deepseek-v4.1-flash", "requests": 16,
                      "total_tokens": 4164, "fail_requests": 1, "pct": 48.0}],
        "activity": {"since_ts": now - 3600, "last_msg_ts": now - 60,
                     "last_own_ts": now - 60, "messages": 253, "own": 102, "other": 151,
                     "groups": groups},
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "dash-test/1.0"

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
            self._send(_status(self.server.server_port))
        elif path == "/api/accounts":
            self._send({"selected": "a1", "logged_in": True, "accounts": [
                {"id": "a1", "display_name": "助手乙", "subject_id": "wxid_a",
                 "state": "ready", "can_send": True, "can_read": True,
                 "error_code": "", "groups_count": 3, "avatar": ""}]})
        elif path == "/api/groups":
            self._send({"items": GROUPS})
        elif path == "/api/asset_version":
            self._send({"v": "dash-test"})
        elif path == "/api/dash/overview":
            self._send(_overview())
        elif path == "/api/usage":
            self._send({"available": True, "total": 0, "daily": [],
                        "today": {"total_tokens": 12345, "requests": 10},
                        "split": {"all": {"requests": 10}, "fail": {"requests": 0}}})
        elif path == "/api/messages":
            now = int(time.time())
            self._send({"items": [{"ts": now - 60, "speaker": "群友", "content": "在吗"}],
                        "total": 1})
        elif path == "/api/game/features":
            if "group_id=" in q:

                if "g_main" in q:
                    self._send(_features(on=True, today=4))
                else:
                    self._send(_features(on=False, today=0))
            else:
                # 全局兜底：21点**关着** —— v1 的误报就来自拿它比「全群合计 4 次」
                self._send(_features(on=False, today=4))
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
        else:
            self._send({})

    def do_POST(self):
        self._send({"ok": True, "watchdog": {"armed": False, "beats": 1, "timeout": 15,
                                             "grace": 10, "idle_sec": 0, "pending": False}})


def _wait_home(page):
    page.wait_for_function("window.S && S.status && S.status.groups.length === 3")
    page.wait_for_function("window.DASH && DASH.msgs && Object.keys(DASH.msgs).length === 3",
                           timeout=8000)
    page.wait_for_timeout(600)


def browser_checks():
    print("\n9) 浏览器：8 块都有内容 / 异常条 / 群胶囊 / 自相矛盾不误报")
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
            _wait_home(page)

            # dashAlerts 是「无异常必须为空」的那一块（下面单独钉），不算进「要有内容」这七块。
            must_have = [i for i in SKELETON if i != "dashAlerts"]
            empty = page.evaluate("""(ids) => ids.filter(function (id) {
                var el = document.getElementById(id);
                if (!el) { return true; }
                var t = (el.textContent || '').trim();
                return !t || t.indexOf('加载中') >= 0;
            })""", must_have)
            ok(not empty, "7 块都**真的有内容**（骨架在、没人填 = 白屏）：%s" % empty)
            al0 = page.evaluate("""() => {
                var b = document.getElementById('dashAlerts');
                return { hidden: b.hidden, disp: getComputedStyle(b).display, text: b.textContent.trim() };
            }""")
            ok(al0["hidden"] and al0["disp"] == "none",
               "无异常：异常条 hidden=true 且 display:none（整块不渲染、不占位）：%s" % al0)
            ok(al0["text"] == "", "无异常：异常条里一个字都没有（没有「今天没事」那种空条）")
            ok(page.evaluate("dashAnomalies().length") == 0, "无异常：dashAnomalies() 是空的")
            # 🔴 2026-12-05（阶段 7）：档案行折进了 <details>（默认收起）-> inner_text 读不到，
            #    但 DOM 里的 textContent 一直在（用户点开「更多」就看得到）。
            #    断言的是「档案行真的被填了」，不是「首屏看得见」。
            arch_text = page.eval_on_selector("#dhArchive", "el => el.textContent")
            text = page.inner_text("#page-dash")
            ok("关着，今天却用过" not in text,
               "🔴 反例：正式群 21点**开着**且今天用过 4 次 -> 页面没有「关着」的误报")
            ok("静了" not in text, "最近消息是 1 分钟前 -> 没有「静了」")
            ok("正式群" in text, "主群的名字在首页")
            # 表情张数是 boot.js 里**延迟 1.5 秒**的那一次请求（别跟首屏抢），所以要等它落地。
            page.wait_for_function("window.DASH && DASH.stickers && DASH.stickers.total === 66",
                                   timeout=6000)
            page.wait_for_timeout(200)
            text = page.inner_text("#page-dash")
            # 表情张数落地之后档案行才被重画 -> 这里要重新读一次（上面那次是等它之前读的）。
            arch_text = page.eval_on_selector("#dhArchive", "el => el.textContent")
            ok("66" in arch_text, "表情张数进了档案行（首屏那一次请求，延迟 1.5 秒）")
            ok("987,654" in arch_text, "档案行的 Token 读的是 status.usage.total_tokens")
            ok("4,242" in arch_text, "档案行的消息数读的是 status.messages_total")
            ok(page.eval_on_selector("#dhArchive", "el => el.closest('details') !== null"),
               "档案行在「更多」折叠区里（不占首屏高度）")

            print("\n   9a) 群胶囊：主群第一顺位 + 默认选中主群")
            pills = page.eval_on_selector_all("#dhGroups [data-dash-grp]",
                                              "els => els.map(e => e.getAttribute('data-dash-grp'))")
            ok(pills[0] == "g_main", "主群排最前（实际顺序 %s）" % pills)
            ok(pills == ["g_main", "g_sandbox", "g_other"],
               "其余群顺序一个字不动（稳定前插）：%s" % pills)
            sel = page.eval_on_selector("#dhGroups [data-dash-grp].is-on",
                                        "el => el.getAttribute('data-dash-grp')")
            ok(sel == "g_main", "默认选中 = 主群（实际 %s）" % sel)
            ok(page.evaluate("DASH.sel") == "g_main", "DASH.sel = 主群（状态源）")
            ok(page.evaluate("DASH.selPinned") is False, "没选过 -> selPinned=false")
            page.click('#dhGroups [data-dash-grp="g_other"]')
            page.wait_for_timeout(200)
            ok(page.evaluate("DASH.sel") == "g_other", "点胶囊 -> DASH.sel 写回状态")
            ok(page.evaluate("DASH.selPinned") is True, "点胶囊 -> selPinned=true")
            ok(page.evaluate("location.hash") == "#dash", "点胶囊**不跳页**（还在仪表盘）")
            ok(page.eval_on_selector("#dhGroups [data-dash-grp].is-on",
                                     "el => el.getAttribute('data-dash-grp')") == "g_other",
               "选中的那颗高亮跟着走")
            ok(page.evaluate("localStorage.getItem('wxbot.dash.grp')") == "g_other",
               "选择记进 localStorage")
            page.reload(wait_until="domcontentloaded")
            _wait_home(page)
            ok(page.evaluate("DASH.sel") == "g_other",
               "刷新后还在同一个群上（用户选的不会被默认规则抢走）")
            page.evaluate("localStorage.removeItem('wxbot.dash.grp')")
            page.reload(wait_until="domcontentloaded")
            _wait_home(page)
            ok(page.evaluate("DASH.sel") == "g_main", "清掉存的选择 -> 回到默认（主群）")

            print("\n   9b) 有异常：立刻显出来")
            page.evaluate("""() => {
                S.status.health = [{name: 'AI 厂商', target: 'x', ok: false, ms: null}];
                S.status.health_total = 2; S.status.health_ok = 1;
                renderHome();
            }""")
            page.wait_for_timeout(150)
            al = page.evaluate("""() => {
                var b = document.getElementById('dashAlerts');
                return { hidden: b.hidden, disp: getComputedStyle(b).display,
                         bad: b.querySelectorAll('.dh-alert.is-bad').length, text: b.textContent };
            }""")
            ok(not al["hidden"] and al["disp"] != "none", "有异常：异常条显出来")
            ok(al["bad"] >= 1 and "连不上" in al["text"],
               "连不上 -> 红条（is-bad）：%s" % al["text"][:60])
            page.evaluate("""() => {
                S.status.health = []; S.status.health_total = 2; S.status.health_ok = 1;
                renderHome();
            }""")
            page.wait_for_timeout(150)
            al2 = page.evaluate("""() => {
                var b = document.getElementById('dashAlerts');
                return { warn: b.querySelectorAll('.dh-alert.is-warn').length,
                         bad: b.querySelectorAll('.dh-alert.is-bad').length, text: b.textContent };
            }""")
            ok(al2["warn"] >= 1 and al2["bad"] == 0,
               "只是探测不到 -> 琥珀（is-warn），不是红：%s" % al2["text"][:60])
            ok("不一定是故障" in al2["text"], "措辞写明「不一定是故障」（别让人以为机器人坏了）")
            # 9c 要验「异常条能收起来」，先把 9b 造出来的健康告警清掉。
            page.evaluate("""() => {
                S.status.health = []; S.status.health_total = 0; S.status.health_ok = 0;
                renderHome();
            }""")
            page.wait_for_timeout(120)

            print("\n   9c) 自相矛盾：按同一个群比（v1 的误报场景）")
            page.evaluate("GAME.featPer = %s; renderHome();"
                          % json.dumps({"g_main": _features(on=True, today=4)}))
            page.wait_for_timeout(150)
            ok("关着，今天却用过" not in page.inner_text("#dashAlerts"),
               "正式群开关**开着** + 今天用过 -> 不报（v1 就是在这种场景误报的）")
            page.evaluate("GAME.featPer = %s; renderHome();"
                          % json.dumps({"g_main": _features(on=False, today=4)}))
            page.wait_for_timeout(150)
            t2 = page.inner_text("#dashAlerts")
            ok("关着，今天却用过" in t2 and "4 次" in t2,
               "🔴 同一个群关着却用过 -> 报红，且次数是**这一群**的：%s" % t2[:80])
            ok(page.eval_on_selector_all("#dashAlerts .dh-alert.is-bad", "els => els.length") >= 1,
               "矛盾那条是红（is-bad）")
            ok("正式群" in t2, "文案里带群名（用户知道是哪个群出的问题）")
            page.evaluate("GAME.featPer = { g_main: { switches: null } }; renderHome();")
            page.wait_for_timeout(150)
            ok("关着，今天却用过" not in page.inner_text("#dashAlerts"),
               "数据没到齐的群**跳过**（宁可少报也不误报）")
            page.evaluate("GAME.featPer = %s; renderHome();"
                          % json.dumps({"g_main": _features(
                              on=True, today=0,
                              week={"blackjack": 0, "tarot": 0, "checkin": 0, "dice": 0})}))
            page.wait_for_timeout(150)
            al3 = page.evaluate("""() => {
                var b = document.getElementById('dashAlerts');
                return { warn: b.querySelectorAll('.dh-alert.is-warn').length,
                         bad: b.querySelectorAll('.dh-alert.is-bad').length, text: b.textContent };
            }""")
            ok(al3["warn"] == 0 and al3["bad"] == 0,
               "✂️ 开着但 7 天没用 -> 一条都不报了（用户要求删掉这条建议）：%s" % al3["text"][:80])
            ok("最近 7 天一次没用" not in page.inner_text("#page-dash"),
               "整页都不再有「最近 7 天一次没用」（玩法次数仍在「玩法」块）")
            page.evaluate("GAME.featPer = {}; renderHome();")
            page.wait_for_timeout(150)
            ok(page.evaluate("document.getElementById('dashAlerts').hidden") is True,
               "清掉矛盾数据 -> 异常条又整块收起来")

            print("\n   9d) 「静了」是灰不是红")
            page.evaluate("""() => {
                DASH.msgs = { g_main: [{ts: Date.now() / 1000 - 7 * 3600, speaker: 'x', content: 'y'}] };
                renderHome();
            }""")
            page.wait_for_timeout(150)
            ok(page.eval_on_selector_all("#dhGroups .dh-row.is-muted", "els => els.length") >= 1,
               "超过 6 小时没动静 -> is-muted（灰）")
            ok(page.eval_on_selector_all(
                "#dhGroups .dh-row.is-bad, #dhGroups .dh-row.is-warn", "els => els.length") == 0,
               "「静了」**不**上红/橙（那会让人以为机器人坏了）")
            ok("静了" in page.inner_text("#dhGroups"), "文案写「静了」")
            ok(page.evaluate("DASH_SILENT_SEC") == 6 * 3600, "阈值是 6 小时（一个字没动）")
            page.evaluate("""() => {
                DASH.msgs = { g_main: [{ts: Date.now() / 1000 - 60, speaker: 'x', content: 'y'}] };
                renderHome();
            }""")
            page.wait_for_timeout(150)
            ok(page.eval_on_selector_all("#dhGroups .dh-row.is-muted", "els => els.length") == 0,
               "有新消息 -> 「静了」消失")

            print("\n   9e) 轮询不放大请求数（60 秒节流）")
            hits = {"n": 0}

            def count(_req):
                hits["n"] += 1

            page.route("**/api/messages*", count)
            page.route("**/api/game/features*", count)
            page.evaluate("""() => {
                for (var i = 0; i < 6; i++) {
                    loadHomeMsgs(false); loadHomeFeatures(false);
                    loadHomeFeaturesPer(false); loadHomeKbLog(false);
                }
            }""")
            page.wait_for_timeout(400)
            ok(hits["n"] == 0,
               "6 轮 loadHome* 全部命中 60 秒节流 -> 0 次额外请求（实际 %d）" % hits["n"])
            page.evaluate("""() => {
                loadHomeMsgs(true); loadHomeFeatures(true);
                loadHomeFeaturesPer(true); loadHomeKbLog(true);
            }""")
            page.wait_for_timeout(500)
            ok(hits["n"] > 0, "force=true 绕过节流（点刷新 / 写操作后必须看到新数字）")
            page.unroute("**/api/messages*")
            page.unroute("**/api/game/features*")

            print("\n   9g) 首页重做：KPI / 速度 / 花费 / 活跃（读的是 /api/dash/overview）")
            ok(page.evaluate("!!(DASH.ov && DASH.ov.today && DASH.ov.activity)"),
               "DASH.ov 落地（唯一数据源）")
            tiles = page.eval_on_selector_all("#dhToday .dh-tile",
                                              "els => els.map(e => e.textContent)")
            ok(len(tiles) == 4, "今日带 4 格（实际 %d）" % len(tiles))
            ok(any("今日回复" in t and "次生成" in t for t in tiles),
               "回复格：条数 + 后台生成次数：%s" % (tiles[0][:40] if tiles else ""))
            ok(any("今日花费" in t and "每条" in t and "输入占" in t for t in tiles),
               "花费格：总量 + 每条成本 + 输入占比")
            ok(any("今日群消息" in t and "群友" in t and "机器人" in t for t in tiles),
               "群消息格：收发布局")
            ok(any("今日失败" in t and "失败率" in t for t in tiles), "失败格：失败率")
            spd = page.inner_text("#dhSpeed")
            ok("50 秒" in spd and "1 分 30 秒" in spd,
               "速度块：中位 50 秒 / p90 1 分 30 秒（毫秒 -> 人话）：%s" % spd[:60])
            ok(page.eval_on_selector_all("#dhSpeed .dh-meter > i", "els => els.length") == 5,
               "分桶条 5 段")
            ok(page.eval_on_selector_all("#dhSpeed .dh-bk", "els => els.length") == 5,
               "分桶图例 5 项（带百分比）")
            ok(page.eval_on_selector_all("#dhSpeed .dh-row", "els => els.length") == 3,
               "最慢 3 条")
            ok("3 分 15 秒" in spd, "最慢那条显示 3 分 15 秒（195241 ms，不是 195 秒那种裸数字）")
            cst = page.inner_text("#dhCost")
            ok("主回复" in cst and "工具规划" in cst and "检索规划" in cst,
               "用途用中文名（和 AUX_META 对齐）：%s" % cst[:40])
            ok("谁在答" in cst and "gemini-4-hydrogen" in cst, "按模型：谁在答")
            ok(page.eval_on_selector_all("#dhCost .dh-spark > i", "els => els.length") == 7,
               "每条回复 token 的 7 天趋势")
            act = page.inner_text("#dhActivity")
            ok(page.eval_on_selector_all("#dhActivity .dh-bars > i", "els => els.length") == 24,
               "近 24 小时分时柱 24 根")
            ok(page.eval_on_selector_all("#dhActivity .dh-row", "els => els.length") == 3,
               "每群一行（3 个群）")
            ok("机器人 90" in act and "正式群" in act, "每群给消息数 + 机器人条数：%s" % act[:60])
            # 读不到 ≠ 0：把聚合数据清掉重绘，数字必须变「—」，不是 0
            page.evaluate("DASH.ov = null; renderHome();")
            page.wait_for_timeout(150)
            t2 = page.eval_on_selector_all("#dhToday .dh-tile", "els => els.map(e => e.textContent)")
            ok(any("今日花费" in t and t.strip().endswith("—") or "今日花费—" in t.replace("\n", "")
                   for t in t2) or any("—" in t for t in t2),
               "读不到 -> 显示「—」（不是 0）：%s" % [t[:24] for t in t2])
            ok("读不到" in page.inner_text("#dhSpeed") or "还没有成功的回复" in page.inner_text("#dhSpeed"),
               "速度块读不到时说实话（不画 0 秒）")
            page.evaluate("DASH.ov = %s; renderHome();" % json.dumps(_overview()))
            page.wait_for_timeout(150)
            ok(page.eval_on_selector_all("#dhToday .dh-tile", "els => els.length") == 4,
               "数据回来后恢复 4 格")
            hits2 = {"n": 0}

            def count2(_req):
                hits2["n"] += 1

            page.route("**/api/dash/overview*", count2)
            page.evaluate("""() => {
                for (var i = 0; i < 5; i++) { loadHomeOverview(false); }
            }""")
            page.wait_for_timeout(300)
            ok(hits2["n"] == 0, "5 次 loadHomeOverview(false) 命中 60 秒节流 -> 0 次请求（实际 %d）"
               % hits2["n"])
            page.evaluate("loadHomeOverview(true)")
            page.wait_for_timeout(400)
            ok(hits2["n"] >= 1, "force=true 绕过节流（点刷新能拿到新数字）")
            page.unroute("**/api/dash/overview*")
            print("\n   9f) 这一整段 0 console error")
            ok(not errors, "0 console error / pageerror（实际 %d：%s）" % (len(errors), errors[:3]))
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def main() -> int:
    print("=" * 72)
    print("admin/tests_dash_home.py —— 仪表盘异常口径 / 骨架 / 轮询纪律守卫")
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
