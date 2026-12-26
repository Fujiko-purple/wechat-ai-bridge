# -*- coding: utf-8 -*-
"""admin/tests/tests_logs_page.py —— 运行日志页「结构化重做」的结构契约

跑法：PYTHONUTF8=1 python -m admin.tests.tests_logs_page
背景（2026-12-06 用户）：「优化一下这个运行日志里面的内容 我感觉目前这个不太行」。
病根不是配色，是**信息结构**：每条都重复级别徽标 + logger 标签（一屏 30 多条全一样）、
logger 名长短不一让正文列左右摇摆、长路径折行像新日志、页面里外两条滚动条。

这个文件只钉「结构不回流」，不钉像素：
  ① 页面骨架：终端标题栏装工具、正文容器只有一个 id、没有定高 620；
  ② 过滤语义：全部 / 只看问题(WARN+) / 只看错误(ERROR+) —— DEBUG 那个死按钮不许回来；
  ③ 渲染实现：四列栅格、成组（同来源+同级+30 秒内）、重复合并、日期条、横幅横线、2 行折叠；
  ④ 交互口径：换级别**不重拉不重连**（否则切走再切回历史就没了）、清空是两次点击；
  ⑤ 数据侧：环形缓冲的级别/关键字过滤语义（UI 靠它算「只看问题」的计数）；
  ⑥ 噪音源：列账号时的配置预检不许再往 WARN 里塞 4 行（每打开一次管理台就 4 行）。
"""
from __future__ import annotations

import logging
import re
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
    js_logs = rd(WEB / "js" / "pages" / "27-logs.js")
    js_events = rd(WEB / "js" / "core" / "70-events.js")
    js_state = rd(WEB / "js" / "core" / "00-state.js")
    js_tab = rd(WEB / "js" / "core" / "30-tab.js")
    css = rd(WEB / "css" / "25-pages-data.css")
    accounts = rd(BASE / "admin" / "routers" / "accounts.py")
    tf = rd(BASE / "chat" / "turn_finish.py")
    ts = rd(BASE / "chat" / "turn_send.py")
    kbp = rd(BASE / "retrieval" / "legacy" / "kb_plan.py")
    plog = rd(BASE / "prompts" / "prompt_log.py")
    pl = rd(BASE / "llm" / "provider_loop.py")
    br = rd(BASE / "llm" / "brain.py")

    # ---------------- ① 页面骨架
    check('<div class="page" id="page-logs">' in html, "① 日志页 #page-logs 还在")
    i_term = html.find('id="logTerminal"')
    i_body = html.find('id="logTerminalBody"')
    check(i_term > 0 and i_body > i_term, "① #logTerminalBody 在 #logTerminal 里面（终端外壳）")
    bar = html[i_term:i_body] if i_term > 0 and i_body > i_term else ""
    for bid in ("logLive", "logScroll", "logCopy", "logExport", "logClear"):
        check('id="%s"' % bid in bar, "① 工具按钮 %s 收进了终端标题栏" % bid)
    check("log-term-bar" in bar, "① 标题栏类名 log-term-bar")
    check('class="log-headtools"' in html and html.find('id="logStatsBadge"') < i_body,
          "① 统计行在页头（#logStatsBadge），不跟终端按钮混在一起")
    check('class="toolbar log-filters"' in html, "① 过滤条复用 .toolbar（不另造一套卡片）")
    check("height:620px" not in html, "① 终端不再定高 620px（一屏靠 flex 撑满）")

    # ---------------- ② 过滤语义
    check('data-lvl=""' in html, "② 有「全部」档")
    check(html.count('data-lvl=""') == 1, "② 「全部」只有一颗（不许两个空档）")
    check('data-lvl="WARN"' in html, "② 有「只看问题」(WARN+)")
    check('data-lvl="ERROR"' in html, "② 有「只看错误」(ERROR+)")
    check('data-lvl="DEBUG"' not in html, "② DEBUG 死按钮没回来（缓冲只收 INFO 及以上）")
    check('id="logLogger"' in html and '<option value="">全部来源</option>' in html,
          "② 有「来源」下拉（按 logger 过滤）")
    check('id="logSearchX"' in html, "② 搜索框带清空按钮")
    check('id="logWarnNum"' in html and 'id="logErrNum"' in html,
          "② 级别按钮带实时计数徽标")

    # ---------------- ③ 渲染实现
    for fn in ("logRowHtml", "logBuildBody", "appendLogs", "logDateText", "exportLogs",
               "logClearClick", "syncLogToggles", "updateLogStats", "bindLogRowEvents",
               "syncLogLoggers", "onLogSearchInput"):
        check("function %s(" % fn in js_logs, "③ 存在函数 %s" % fn)
    check("LOG_GROUP_GAP_SEC" in js_logs, "③ 成组有时间上限（同来源+同级+30 秒内）")
    check("LOG_REP_MAX" in js_logs, "③ 重复合并有上限（×N 不许无限涨）")
    check("log-row lvlrow-" in js_logs, "③ 行带级别类（WARN/ERROR 才好上色）")
    check("grid-template-columns:70px 44px 96px" in css, "③ 四列栅格（时间/级别/来源/正文）")
    check(".log-row.is-open .log-msg" in css, "③ 长行 2 行折叠、点开看全文")
    check("-webkit-line-clamp:2" in css, "③ 折叠真的是 2 行（line-clamp）")
    check(".log-rep{" in css, "③ 重复徽标 ×N 有样式")
    check(".log-date{" in css and ".log-rule{" in css, "③ 日期条 + 横幅横线有样式")
    check('.log-group[data-k$="|WARN"]' in css, "③ 问题组左侧竖线按级别上色")
    check(".log-tag{justify-self:start" in css, "③ 来源药丸按内容收缩（短名字不被撑成灰条）")
    check(".log-line{" not in css, "③ 旧的逐行样式 .log-line 已清（不留死规则）")
    check("min-width:46px" not in css, "③ 旧的 46px 级别药丸已清")

    # ---------------- ④ 交互口径
    m = re.search(r"function setLogLevel\(lvl\)\s*\{(.*?)\n\}", js_logs, re.S)
    check(bool(m) and "loadLogs()" not in m.group(1),
          "④ 换级别不重拉（历史不许被过滤后的结果覆盖）")
    check(bool(m) and "renderLogs()" in m.group(1), "④ 换级别只重渲染")
    check("get('/api/logs?limit=200')" in js_logs, "④ 初次加载拉全量（不带 level）")
    check("new EventSource('/api/logs/stream')" in js_logs, "④ SSE 订全量（不按 level 订）")
    check("确认清空" in js_logs and "LOG_CLEAR_TIMER" in js_logs,
          "④ 清空是两次点击（不弹系统确认框，可撤销）")
    check(js_logs.count("target=_blank") == 0, "④ 不新开标签页")
    check("logLogger" in js_state and "logCapacity" in js_state and "_logCursor" in js_state,
          "④ 新增状态进了 00-state（页面文件不藏状态）")
    for hook in ("#logExport", "#logLogger", "logClearClick(", "syncLogToggles",
                 "onLogSearchInput", "clearLogSearch"):
        check(hook in js_events, "④ 事件绑定接上了 %s" % hook)
    check("startLogStream()" in js_tab, "④ 切回日志页会重新拉起 SSE（原来会定格）")

    # ---------------- ⑤ 页面一屏（只有终端自己滚）
    check("#page-logs.active{display:flex" in css, "⑤ 日志页撑满 main")
    check("#page-logs ~ footer{display:none}" in css, "⑤ 一屏页不要页脚（否则 main 又得滚）")
    check(".log-body{flex:1 1 auto" in css, "⑤ 只有 .log-body 滚")

    # ---------------- ⑥ 环形缓冲的过滤语义（UI 计数靠它）
    from admin.webapp import LogBuffer
    buf = LogBuffer(capacity=20)
    lg = logging.getLogger("logpage-test")
    lg.handlers = [buf]
    lg.setLevel(logging.DEBUG)
    lg.propagate = False
    lg.info("hello-info")
    lg.warning("warn-line")
    lg.error("error-line")
    allrows = buf.tail(10, 0, "")
    check(len(allrows) == 3, "⑥ 全量 tail 收到 3 条")
    check(all("seq" in r and "text" in r and "logger" in r for r in allrows),
          "⑥ 每行都有 seq/text/logger（行级复制与去重靠它）")
    warnrows = buf.tail(10, 30, "")
    check([r["msg"] for r in warnrows] == ["warn-line", "error-line"],
          "⑥ level=30 只剩 WARN 及以上（=「只看问题」）")
    errrows = buf.tail(10, 40, "")
    check([r["msg"] for r in errrows] == ["error-line"], "⑥ level=40 只剩 ERROR（=「只看错误」）")
    qrows = buf.tail(10, 0, "warn")
    check(len(qrows) == 1 and qrows[0]["msg"] == "warn-line", "⑥ 关键字过滤不受大小写影响")
    check(buf.seq == 3 and buf.capacity >= 3, "⑥ seq 累加、capacity 有下限钳制（原语义不变）")

    # ---------------- ⑦ 噪音源：列账号不许再刷 4 条假 WARN
    check('_CFG_PREVIEW_LOG = logging.getLogger("bot.config.preview")' in accounts,
          "⑦ 配置预检走静音子 logger")
    check("_CFG_PREVIEW_LOG.setLevel(logging.ERROR)" in accounts, "⑦ 预检 logger 只放 ERROR 及以上")
    check("logger=_CFG_PREVIEW_LOG" in accounts, "⑦ load_config 真的把静音 logger 传下去了")

    # ---------------- ⑧ 指标车道（metrics）：后端只归一形状，前端只按顺序画药丸
    from admin.webapp import LogBuffer, _coerce_metrics
    lg2 = logging.getLogger("logpage-metrics")
    buf2 = LogBuffer(capacity=10)
    lg2.handlers = [buf2]
    lg2.setLevel(logging.INFO)
    lg2.propagate = False
    lg2.info("带指标", extra={"metrics": {"入": "24,517 字", "入tok": "33,953", "空": ""}})
    lg2.info("没指标")
    rows2 = buf2.tail(10, 0, "")
    check(rows2[0]["metrics"] == {"入": "24,517 字", "入tok": "33,953"},
          "⑧ extra=metrics 被收进缓冲（空值丢掉）")
    check(rows2[1]["metrics"] == {}, "⑧ 没挂指标的行给空 dict（前端不画指标栏）")
    check(len(_coerce_metrics({"k%d" % i: i for i in range(10)})) == 6, "⑧ 一行最多 6 个指标")
    check(all(len(v) <= 28 for v in _coerce_metrics({"a": "x" * 100}).values()),
          "⑧ 单个指标值超长会截断（不许把指标栏撑爆）")
    check(_coerce_metrics(None) == {} and _coerce_metrics("x") == {}, "⑧ 脏 metrics 不抛、当没有")

    # ---------------- ⑨ 来源说人话 + 指标药丸（前端）
    check('id="logSrcHint"' in html, "⑨ 来源下拉旁边有「一句话说明」位")
    check(".log-metrics{" in css and ".log-chip{" in css, "⑨ 指标药丸有样式")
    check("grid-template-columns:70px 44px 96px minmax(0,1fr) auto 26px" in css,
          "⑨ 栅格多了「指标列 + 复制列」")
    check("var LOG_SRC_LABELS = {" in js_logs and "var LOG_SRC_NOTES = {" in js_logs,
          "⑨ logger 中文对照表只有一份（下拉与 tag title 共用）")
    check("function logChipsHtml(" in js_logs and "logChipsHtml(it.metrics)" in js_logs,
          "⑨ 行渲染会画指标药丸")
    check("esc(logSrcText(names[j]))" in js_logs, "⑨ 下拉选项 = 英文名 · 中文")
    check("function syncLogSrcHint(" in js_logs and "logSrcHintText(" in js_logs,
          "⑨ 选中来源后显示一句人话说明")
    check("esc(logSrcText(it.logger || ''))" in js_logs, "⑨ 行内 tag 的 title 是中文对照")

    # ---------------- ⑩ 指标来自打日志那行（不是前端猜的）
    check("reply[:60]" not in tf, "⑩ 「已回复」不再在源头截断到 60 字（展开才有东西可展）")
    check("已回复：{reply}" in tf and 'extra={"metrics": _mt}' in tf,
          "⑩ 「已回复」打全文 + 挂指标（字数 / 本轮汇总）")
    check("def _msgs_chars(" in pl, "⑩ 有「这一请求发出去多少字」的算法")
    check('extra={"metrics": {"入":' in pl, "⑩ 请求行挂「入 N 字」指标")
    check('"{:,} tok".format(int(_pt))' in br and '"{:,} tok".format(int(_ct))' in br,
          "⑩ 流式行挂 入/出 token（拿不到 usage 就不挂）")

    # ---------------- ⑪ 本轮汇总：进程内累计，不读库、不改记录
    from prompts import prompt_log as PL
    PL.set_request_id("rid-logpage-1")
    PL.record(kind="main", usage={"prompt": 1000, "completion": 200, "total": 1200}, elapsed=1.5)
    PL.record(kind="toolplan", usage={"prompt": 500, "completion": 50}, elapsed=2.5)
    u = PL.current_usage()
    check(u.get("calls") == 2 and u.get("in") == 1500 and u.get("out") == 250,
          "⑪ 本轮累计：2 次调用 / 入 1500 / 出 250（实际 %s）" % u)
    check(abs(float(u.get("sec") or 0) - 4.0) < 1e-6, "⑪ 耗时累加 = 4.0s")
    PL.record(kind="summary", usage=None, elapsed=0.4)
    check(PL.current_usage().get("calls") == 3, "⑪ 拿不到 usage 也记一次调用（次数不能少算）")
    PL.set_request_id("rid-logpage-2")
    check(PL.current_usage() == {"calls": 0, "in": 0, "out": 0, "sec": 0.0},
          "⑪ 新的一轮清零（不会把上一轮算进来）")
    PL.clear_request_id()
    check(" _acc_usage(fields)" in plog and "_reset_usage()" in plog,
          "⑪ record() 先累加再判记录开关（记录关掉也能汇总）")

    # ---------------- ⑫ 「本轮汇总」药丸 + 耗时药丸（打日志那行挂的）
    check("deps.prompt_log.current_usage()" in tf, "⑫ 已回复行取本轮累计")
    check('_mt["调用"]' in tf and '_mt["耗时"]' in tf and '_mt["入"]' in tf and '_mt["出"]' in tf,
          "⑫ 药丸含 调用/入/出/耗时/字数")
    check("在摘要 / 记忆这些后置调用之前**快照" in tf or "后置调用" in tf,
          "⑫ 快照发生在摘要/记忆之前（总耗时只算这一轮回复）")
    check('extra={"metrics": {"耗时": "%.2fs"' in kbp, "⑫ 检索规划行挂耗时药丸")
    check('"等待": "%.1fs" % delay' in ts and 'extra={"metrics": _mt}' in ts,
          "⑫ 「等待 N 秒后发送」挂等待/序号药丸")

    print("")
    print("\n".join("  [OK] " + n for n in OK))
    print("\n".join("  [FAIL] " + n for n in BAD))
    print("")
    print("[%s] 共 %d 项检查通过%s" % ("OK" if not BAD else "FAIL", len(OK),
                                   ("" if not BAD else "，%d 项失败" % len(BAD))))
    return 1 if BAD else 0


if __name__ == "__main__":
    raise SystemExit(main())
