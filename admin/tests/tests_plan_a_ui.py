# -*- coding: utf-8 -*-
"""admin/tests_plan_a_ui.py —— 方案 A 前端验收（2026-10-30）。

跑法：PYTHONUTF8=1 python -m admin.tests.tests_plan_a_ui
依赖：playwright + chromium（缺失则 SKIP，不算失败）；只读 admin/web/ 静态文件。
隔离：127.0.0.1:0 假后端（内存），不启动机器人、不连微信、不绑定 8789/8799、不写 data/。

覆盖（docs/00_契约/09 §11 + Lead 补充）：
  1. 上下文时间线：R1 / R2 / R2 工具执行 / R3 / R4；空计划、空输出明说；不可点的「发送」卡已移除
  2. 用量页「按用途拆分」：toolplan / memory_judge 显示中文名 + 阶段 + 说明（老 kind 仍显示）
  3. 用量明细筛选：新增调用有中文名，未知 kind 回落原始名（老记录兼容）
  4. 公共工具与能力：独立「模型工具（LLM tools）」区显示 web_search + save_memory，
     且不混进公共/账号 registry 分组
  5. 全程 0 pageerror
"""
from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
WEB = BASE / "admin" / "web"
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

RESULTS = {"pass": 0, "fail": 0, "skip": 0}
TS = int(time.time()) - 60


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


def _retrieval_record(rid):
    """task-24 后端预期形状（task-25 UI fixture）；只给 rid_tools / rid_empty。"""
    if rid not in ("rid_tools", "rid_empty"):
        return None
    empty = rid == "rid_empty"
    trace = {
        "query": "测试问题" if not empty else "空问题",
        "scope": "context", "stage": "prefetch", "invoked_by": "system",
        "recent_n": 2, "hit_n": 0 if empty else 2, "hit_max_chars": 180,
        "vector_enabled": not empty,
        "recent": [
            {"uid": "u1", "ts": TS - 5, "speaker": "甲", "snippet": "最近消息一"},
            {"uid": "u2", "ts": TS - 4, "speaker": "乙", "snippet": "最近消息二"},
        ],
        "gram": [] if empty else [{"uid": "u1", "rank": 1, "score": 0.88,
                                    "sources": ["gram"], "snippet": "最近消息一"}],
        "vector": [] if empty else [{"uid": "u2", "rank": 2, "score": 0.76,
                                      "sources": ["vector"], "snippet": "最近消息二"}],
        "exact": [],
        "selected": [] if empty else [
            {"uid": "u1", "ts": TS - 5, "speaker": "甲", "rank": 1,
             "score": 0.93, "sources": ["gram", "vector"], "snippet": "最近消息一"},
            {"uid": "u2", "ts": TS - 4, "speaker": "乙", "rank": 2,
             "score": 0.81, "sources": ["vector"], "snippet": "最近消息二"},
        ],
        "dropped": [] if empty else [
            {"uid": "u9", "ts": TS - 3, "speaker": "丙", "rank": 3,
             "score": 0.22, "sources": ["gram"], "reason": "budget",
             "snippet": "被预算丢弃的消息"},
        ],
        "injection": {"chars": 120, "sections": {"recent": 100, "hits": 20, "kb": 0}},
        "degraded": False, "error_code": "",
    }
    return {"kind": "context_retrieval", "ts": TS - 1, "elapsed": 0.12,
            "query": trace["query"], "group_id": "g1", "trace": trace,
            "msgs": [], "reply": "", "ok": True}


def _req_items(rid="rid_tools"):
    """生产形状夹具（A1/B13）：R4 用 kind=memory_judge + memory_judge 字段；
    R2 空输出用 error_code=empty_output（合法）；另含失败/拒收/旧 memory_close/后台记录场景。"""
    empty = rid == "rid_empty"
    tool_plan = {
        "mode": "execute", "status": "empty" if empty else "ok",
        "need_tools": not empty,
        "error_code": "empty_output" if empty else "",
        "error_detail": "", "reason": "测试",
        "calls": [] if empty else [{"name": "web_search", "args_chars": 18}],
        "memory_candidates": 0,
    }
    # 2026-12-06（用户：「不要截断，完整展示」）：事件带**全文**，右栏必须能读到尾巴标记
    _tool_body = ("工具结果正文" * 100) + "【尾巴标记】"
    reply_events = [] if empty else [
        {"name": "web_search", "ms": 12.5, "ok": True, "error": "",
         "args": {"query": "测试查询"}, "args_chars": 18,
         "result_chars": len(_tool_body), "raw_chars": len(_tool_body),
         "text": (_tool_body[:2000] if rid == "rid_oldtool" else _tool_body)}]
    rows = [
        {"kind": "kbplan", "ts": TS, "provider": "p1", "model": "m-plan",
         "elapsed": 1.2, "usage": {"prompt": 100, "completion": 20, "total": 120},
         "msgs": [{"role": "system", "content": "检索规划提示词"},
                  {"role": "user", "content": "最近聊天 + 当前问题"}],
         "reply": '{"need": true, "queries": ["测试"]}',
         "kb_plan": {"need": True, "queries": ["测试"], "raw": '{"need": true}'}},
        {"kind": "toolplan", "ts": TS + 1, "provider": "p1", "model": "m-tool",
         "elapsed": 0.8, "usage": {"prompt": 80, "completion": 10, "total": 90},
         "msgs": [{"role": "system", "content": "工具规划提示词"},
                  {"role": "user", "content": "共享前缀"}],
         "reply": "",
         "tool_plan": tool_plan},
        {"kind": "reply", "ts": TS + 2, "provider": "p1", "model": "m-main",
         "elapsed": 2.5, "usage": {"prompt": 500, "completion": 80, "total": 580},
         "msgs": [{"role": "system", "content": "名称: 小助手\n你是测试机器人"},
                  {"role": "system", "content": "【第二部分 · 和当前问题相关的历史记录（按相关度排序，优先参考）】\n- 测试命中内容"},
                  {"role": "user", "content": "你好"}],
         "reply": "最终回复",
         "full_context": "【第二部分 · 和当前问题相关的历史记录】\n- 完整命中内容（未截断）\n\n【系统注：还有 1 条相关知识因为长度预算没列出来；这是系统省略，不是原文不存在】",
         "tool_events": reply_events},
    ]
    if rid == "rid_oldtool":
        # 🔴 2026-12-06：老记录的事件只存前 2000 字，但主回复请求里的证据块是**完整**的
        rows[2]["msgs"] = rows[2]["msgs"] + [{"role": "system", "content":
            "【本轮前置工具检索结果】（系统在你开口前自动查的）\n\n【工具结果 · web_search】\n"
            + _tool_body}]
    _trace = _retrieval_record(rid)
    if _trace:
        rows.insert(0, _trace)
    if rid == "rid_noplan":
        return [rows[2]]                                  # A3：默认 off / 老记录：只有 reply
    if rid == "rid_bg":
        return [rows[2], {"kind": "probe", "ts": TS + 5, "chars": 10,
                          "ok": True, "reply": "探测"}]    # B6：后台记录不进主链
    if rid == "rid_oldmem":
        rows.append({"kind": "memory_close", "ts": TS + 3, "provider": "p1",
                     "model": "m-mem-old", "elapsed": 0.9,
                     "msgs": [], "reply": "",
                     "memory_close": {"status": "ok", "calls": 1, "written": 1,
                                      "rejected": [], "error": "", "skipped": ""}})
        return rows
    # 生产写 memory_judge
    mem = {"status": "ok", "calls": 1, "written": 1, "rejected": [],
           "error": "", "skipped": ""}
    mem_events = [{"name": "save_memory", "ms": 8.0, "ok": True, "error": "",
                   "args_chars": 20, "result_chars": 12, "title": "测试事实"}]
    if empty:
        mem = {"status": "empty", "calls": 0, "written": 0, "rejected": [],
               "error": "empty_output", "skipped": ""}
        mem_events = []
    elif rid == "rid_memfail":
        mem = {"status": "error", "calls": 0, "written": 0, "rejected": [],
               "error": "timeout", "skipped": ""}
        mem_events = []
    elif rid == "rid_memreject":
        mem = {"status": "ok", "calls": 1, "written": 0,
               "rejected": [{"name": "save_memory", "reason": "scope_denied"}],
               "error": "", "skipped": ""}
        mem_events = [{"name": "save_memory", "ms": 3.0, "ok": False,
                       "error": "scope_denied", "args_chars": 18,
                       "result_chars": 0}]
    rows.append({"kind": "memory_judge", "ts": TS + 3, "provider": "p1",
                 "model": "m-mem", "elapsed": 0.9,
                 "usage": {"prompt": 90, "completion": 0, "total": 90},
                 "msgs": [{"role": "system", "content": "记忆标准"},
                          {"role": "user", "content": "前缀 + 回复"}],
                 "reply": "", "memory_judge": mem, "tool_events": mem_events})
    return rows


def _usage_payload():
    return {
        "available": True, "label": "最近 7 天",
        "total": {"prompt_tokens": 1200, "completion_tokens": 300, "total_tokens": 1500,
                  "requests": 12},
        "all_time": {"prompt_tokens": 12000, "completion_tokens": 3000,
                     "total_tokens": 15000, "requests": 120},
        "today": {"total_tokens": 100, "requests": 2},
        "daily": [{"date": "2026-10-30", "prompt_tokens": 1200,
                   "completion_tokens": 300, "total_tokens": 1500, "requests": 12}],
        "by_kind": [
            {"kind": "reply", "requests": 4, "total_tokens": 800},
            {"kind": "kbplan", "requests": 2, "total_tokens": 200},
            {"kind": "toolplan", "requests": 2, "total_tokens": 150},
            {"kind": "memory_judge", "requests": 2, "total_tokens": 120},
            {"kind": "memory_close", "requests": 1, "total_tokens": 60},
            {"kind": "summary", "requests": 1, "total_tokens": 200},
            {"kind": "digest", "requests": 1, "total_tokens": 30},
        ],
        "split": {"fail": {"requests": 0, "total_tokens": 0}},
    }


def _detail_payload():
    rows = [
        {"ts": TS, "provider": "p1", "model": "m-main", "kind": "reply",
         "prompt_tokens": 500, "completion_tokens": 80, "total_tokens": 580,
         "ok": True, "group_id": "g1", "request_id": "rid_tools"},
        {"ts": TS + 1, "provider": "p1", "model": "m-tool", "kind": "toolplan",
         "prompt_tokens": 80, "completion_tokens": 10, "total_tokens": 90,
         "ok": True, "group_id": "g1", "request_id": "rid_tools"},
        {"ts": TS + 2, "provider": "p1", "model": "m-mem", "kind": "memory_judge",
         "prompt_tokens": 90, "completion_tokens": 0, "total_tokens": 90,
         "ok": True, "group_id": "g1", "request_id": "rid_tools"},
        {"ts": TS + 3, "provider": "p1", "model": "m-old", "kind": "legacy_kind",
         "prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11,
         "ok": True, "group_id": "g1", "request_id": ""},
    ]
    return {"available": True, "items": rows, "total": len(rows),
            "providers": ["p1"], "models": ["m-main", "m-tool", "m-mem", "m-old"],
            "by_provider": [{"provider": "p1", "total_tokens": 1500}],
            "by_model": [{"model": "m-main", "total_tokens": 580}],
            "windowed": len(rows)}


def _tool_row(name, scope, source, desc, executable=False):
    return {"name": name, "description": desc, "scope": scope, "effect": "read",
            "category": source, "source": source, "version": "1",
            "parameters": {"type": "object", "properties": {}},
            "wired": executable, "visible": True, "available": True,
            "executable": executable, "available_reason": "", "wire_reason": "",
            "requires_account": scope == "account", "uses_backend": not executable,
            "tags": []}


def _tools_payload():
    pub = [_tool_row("search", "public", "retrieval", "按关键词检索知识库"),
           _tool_row("games", "public", "games", "列出群内玩法", executable=True)]
    acc = [_tool_row("persona", "account", "persona", "读取当前账号人设", executable=True)]
    items = [
        {"name": "search", "description": "细检索不足时再查知识库",
         "params": [{"name": "query", "description": "关键词"}],
         "where": "llm/tool_plan.py · SEARCH_FALLBACK", "also_public": True, "round": "R2"},
        {"name": "save_memory", "description": "把值得记的事实写进知识库",
         "params": [{"name": "fact", "description": "事实"}],
         "where": "learn.py · save_memory_tool()", "round": "R4"},
        {"name": "web_search", "description": "联网搜索实时信息",
         "params": [{"name": "query", "description": "关键词"}],
         "where": "tools/web_tools.py", "round": "R2"},
    ]
    return {"items": items, "count": 2, "web_enabled": True, "note": "测试",
            "registry": {"schema": "tools.v1",
                         "groups": {"public": pub, "account": acc},
                         "counts": {"public": 2, "account": 1, "visible": 3,
                                    "available": 3, "executable": 2},
                         "fingerprint": "abcdef1234567890", "account_id": "a1"},
            "tools": {"public": pub, "account": acc}, "tool_account": "a1"}


def _status():
    return {"account": "a1", "generation": 1, "login_state": "ready", "readonly": False,
            "readonly_reason": "", "readonly_guard": False, "login_account": "wxid_a",
            "account_state": "ready", "boot_readonly_reason": "",
            "bot_name": "测试机器人", "pid": 4321, "uptime_sec": 1, "uptime_text": "1 秒",
            "started_at": TS, "web": {"host": "127.0.0.1", "port": 1},
            "groups": [], "health": [], "health_total": 0, "health_ok": 0,
            "kb_total": 0, "kb_enabled": 0, "usage_today": {"total_tokens": 0},
            "usage_available": True, "model": "m-main", "ai_base_url": "",
            "sender_mode": "test", "persona_len": 0, "name_aliases": [],
            "watchdog": {"armed": False, "beats": 0, "timeout": 15, "grace": 10,
                         "idle_sec": 0, "pending": False},
            "logs": {"count": 0, "capacity": 2000}}


def _ai_view():
    return {"providers": [{"id": "p1", "name": "一号家", "base_url": "https://p1.test/v1",
                           "enabled": True, "api_key_configured": True,
                           "api_key_masked": "****",
                           "models": [{"id": "m1", "name": "m1"}],
                           "usable_models": [{"id": "m1", "name": "m1"}],
                           "missing_models": [], "catalog_known": False, "catalog_count": 0,
                           "model_count": 1, "usable_model_count": 1,
                           "missing_model_count": 0,
                           "capabilities": {"vision": False, "tool_calls": False,
                                            "reasoning": False},
                           "protocol": "openai-completions"}],
            "active_provider": "p1", "active_model": "m1",
            "reasoning_efforts": ["", "low", "medium", "high", "max"],
            "reasoning_effort": "", "temperature": 0.9, "max_tokens": 300,
            "image_temperature": 0.2, "image_max_tokens": 800,
            "ttfb_timeout": 0, "ttfb_timeout_effective": 15,
            "aux": {}, "aux_resolved": {}, "aux_effective_defaults": {},
            "search": {"enabled": False, "chain": [], "providers": []},
            "settings_file": "ui-test", "settings_file_exists": True}


def _server():
    state = {"lock": threading.Lock(), "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _raw(self, path, ctype):
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            try:
                return json.loads(raw.decode("utf-8") or "{}")
            except ValueError:
                return {}

        def _path(self):
            return (self.path or "/").split("?")[0]

        def _query(self, key):
            from urllib.parse import parse_qs, urlparse
            return (parse_qs(urlparse(self.path).query).get(key) or [""])[0]

        def do_GET(self):                                  # noqa: N802
            p = self._path()
            if p == "/":
                return self._raw(WEB / "index.html", "text/html; charset=utf-8")
            if p.startswith("/js/") or p.startswith("/css/"):
                _fp = WEB / p.lstrip("/")
                return self._raw(_fp, ("application/javascript; charset=utf-8"
                                       if _fp.suffix == ".js" else "text/css; charset=utf-8"))
            if p == "/api/status":
                return self._send(_status())
            if p == "/api/accounts":
                return self._send({"selected": "a1", "logged_in": True, "accounts": [{
                    "id": "a1", "display_name": "助手乙", "subject_id": "wxid_a",
                    "state": "ready", "can_send": True, "can_read": True,
                    "error_code": "", "groups_count": 1, "avatar": ""}]})
            if p == "/api/groups":
                return self._send({"items": [{"group_id": "g1", "label": "测试群",
                                              "sandbox": False, "is_main": True}]})
            if p == "/api/asset_version":
                return self._send({"v": "plan-a-ui-test"})
            if p == "/api/ai/settings":
                return self._send(_ai_view())
            if p == "/api/ai/models":
                return self._send({"providers": _ai_view()["providers"],
                                   "active_provider": "p1", "active_model": "m1",
                                   "active_model_missing": False})
            if p == "/api/ai/failover":
                return self._send({"explicit": False, "chain": [], "active": "p1",
                                   "active_model": "m1", "providers": []})
            if p == "/api/usage":
                return self._send(_usage_payload())
            if p == "/api/usage/detail":
                return self._send(_detail_payload())
            if p == "/api/tools":
                return self._send(_tools_payload())
            if p == "/api/summary":
                return self._send({"items": [{
                    "group": "g1", "group_name": "测试群", "chars": 15,
                    "updated_at": TS - 86400, "has_summary": True,
                    "text": "【当前摘要】群友在聊测试方案。"}],
                    "groups": ["g1"], "count": 1, "available": True})
            if p == "/api/summary_window":
                return self._send({"trigger": 100, "keep": 28})
            if p == "/api/prompts/summary_latest":
                # 2026-12-06：切群只看 1 次请求（服务端一次扫完）—— 这里回整条 summary 记录
                return self._send({"ok": True, "available": True, "date": "2026-10-29", "item": {
                    "kind": "summary", "ts": TS, "group": "g1", "provider": "p1", "model": "m1",
                    "elapsed": 1.23, "chars_before": 13, "chars_after": 15,
                    "range_msgs": 2, "range_chars": 10,
                    "msgs": [{"role": "system", "content": "摘要提示词"},
                             {"role": "user", "content": "【更早的备忘】\n【上一轮摘要】更早的旧事。\n\n"
                              "【需要一起压缩的新对话】\n我：你好\n对方：在的"}],
                    "reply": "【当前摘要】群友在聊测试方案。"}})
            if p == "/api/prompts/detail":
                return self._send({
                    "kind": "summary", "ts": TS, "provider": "p1", "model": "m1",
                    "elapsed": 1.23, "chars_before": 13, "chars_after": 15,
                    "range_msgs": 2, "range_chars": 10,
                    "msgs": [
                        {"role": "system", "content": "摘要提示词"},
                        {"role": "user", "content": "【更早的备忘】\n【上一轮摘要】更早的旧事。\n\n"
                         "【需要一起压缩的新对话】\n我：你好\n对方：在的"}],
                    "reply": "【当前摘要】群友在聊测试方案。"})
            if p == "/api/prompts/request":
                rid = self._query("request_id")
                items = _req_items(rid)
                return self._send({"items": items, "count": len(items),
                                   "request_id": rid, "available": True,
                                   "message": None, "dates": ["2026-10-30"],
                                   "kinds": sorted({str(x.get("kind") or "") for x in items})})
            if p == "/api/prompts/dates":
                return self._send({"items": [{"date": "2026-10-30", "bytes": 1000},
                                             {"date": "2026-10-29", "bytes": 900}],
                                   "latest": "2026-10-30", "today": "2026-10-30",
                                   "dir": "", "available": True})
            if p == "/api/prompts":
                # B7：最新一天（10-30）只有 reply、没有 summary；summary 在 10-29 —— 必须能往前找
                day = self._query("date") or "2026-10-30"
                if day == "2026-10-30":
                    return self._send({"items": [], "count": 0, "total": 0,
                                       "date": day, "available": True,
                                       "groups": [], "kinds": [], "by_kind": {}})
                return self._send({"items": [{"line": 7, "kind": "summary", "ts": TS,
                                              "chars": 120}], "count": 1, "total": 1,
                                   "date": day, "available": True,
                                   "groups": [], "kinds": ["summary"], "by_kind": {}})
            if p == "/api/kbplan_sys":
                return self._send({"text": "", "length": 0, "custom": False})
            if p == "/api/tool_desc":
                return self._send({"items": [], "catalog": [], "note": "", "path": ""})
            if p == "/api/persona":
                return self._send({"text": "", "length": 0})
            if p == "/api/memory_criteria":
                return self._send({"text": "", "length": 0})
            if p == "/api/heartbeat":
                return self._send({"watchdog": {"armed": False, "beats": 0,
                                                "timeout": 15, "grace": 10,
                                                "idle_sec": 0, "pending": False}})
            if p == "/api/launcher/status":
                return self._send({"running": True, "pid": 4321,
                                   "port": self.server.server_port,
                                   "state": "running", "message": "", "actions": []})
            return self._send({})

        def do_PUT(self):                                  # noqa: N802
            return self._send({"ok": True})

        def do_POST(self):                                 # noqa: N802
            return self._send({"ok": True})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, state


def _open_ctx(page, rid):
    page.evaluate("(rid) => window.openRequestContext(rid)", rid)
    page.wait_for_selector("#prModal.show")
    page.wait_for_function(
        "document.querySelectorAll('#prModalBody .ctxv2-node').length >= 1")


def browser_checks():
    print("\n1) 浏览器：时间线 / 用量页 / 模型工具区")
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:                                # noqa: BLE001
        ok_skip("playwright 不可用：%s" % exc)
        return

    srv, state = _server()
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
            page.goto(base + "/#prompts", wait_until="domcontentloaded")
            page.wait_for_selector("#prList")

            # ---------- B7：摘要后台事件要能找到「最近日期」的压缩（不只看最新一天） ----------
            page.wait_for_function(
                "document.querySelector('#sumEventBox').innerText.indexOf('当前摘要（压缩后）') >= 0")
            se = page.inner_text("#sumEventBox")
            ok("2026-10-29" in se, "摘要后台事件显示最近有压缩的日期（10-29）")
            ok("当前摘要（压缩后）" in se and "上一轮摘要（压缩前）" in se,
               "摘要事件区分当前 / 上一轮")
            ok("压缩范围" in se and "压缩水位" in se and "耗时" in se,
               "摘要事件显示范围 / 水位 / 耗时")
            ok("15 字" in se and "13 字" in se, "摘要事件显示当前/上一轮字数")
            ok("p1 / m1" in se, "摘要事件显示服务商/模型")
            # 2026-12-02：水位同时显示条数与轮数（1 轮 = 问 + 答 = 2 条）
            ok("100 条（50 轮）" in se and "28 条（14 轮）" in se,
               "摘要事件显示实际压缩水位（条 + 轮）")

            # ---------- 时间线：有工具 ----------
            _open_ctx(page, "rid_tools")
            page.wait_for_selector('#prModalBody .ctxv2-chain .ctxv2-node[data-stage="retrieval"]')
            ok('原始检索' in page.inner_text('#prModalBody .ctxv2-chain'),
               "原始检索作为独立节点进入主链")
            page.click('#prModalBody .ctxv2-chain .ctxv2-node[data-stage="retrieval"]')
            body = page.inner_text("#prModalBody")
            for label in ("检索规划", "工具规划与执行", "主回复", "记忆判断"):
                ok(label in body, "时间线含 %s" % label)
            ok("次工具执行" in body, "摘要仍标明工具执行（不假装没执行）")
            ok(not any(x in body for x in ("R1", "R2", "R3", "R4")),
               "时间线不出现 R1~R4 内部代号")
            ok(page.eval_on_selector_all("#prModalBody .ctxv2-dot", "els => els.length") >= 1,
               "卡片头有阶段圆点（不重复文字）")
            chain_titles = page.eval_on_selector_all(
                "#prModalBody .ctxv2-chain .ctxv2-node .ct",
                "els => els.map(e => e.textContent)")
            for label in ("检索规划", "工具规划与执行", "主回复", "记忆判断"):
                ok(label in chain_titles, "主链节点含 %s" % label)
            ok(len(chain_titles) == 5 and "原始检索" in chain_titles,
               "主链含原始检索 + 4 个模型节点（工具规划与执行合并成一张卡）")
            # 🔴 2026-12-06（用户：「左边这块看不懂，要一眼知道在干什么」）：
            #    原来是「计划 1 / 执行 1 / 成功 1 + 模式 execute + 工具耗时」三块重复信息，
            #    现在合成一句人话（用了几次 / 成功几次 / 一共多久）。
            ok("1 次工具 · 全部成功" in body,
               "卡片头直接给结论（1 次工具 · 全部成功），不再是「计划/执行/成功」三个数字")
            ok("工具耗时" not in body, "不再重复第三条「工具耗时」（已并进条目里）")
            # task-25：原始检索 trace 独立卡片、不增加模型调用
            ok("原始检索" in body, "上下文显示独立「原始检索」卡片")
            ok("系统预取 · 不是 AI tool call" in body, "原始检索标明 system 预取，不是 AI tool call")
            ok("query：测试问题" in body, "原始检索显示 query")
            ok("选中并注入 · 2 条" in body, "原始检索显示 selected 数量")
            ok("u1" in body and "甲" in body and "最近消息一" in body,
               "原始检索命中显示 uid/speaker/snippet")
            page.click('#prModalBody [data-retrieval-row="selected:0"]')
            _ret_detail = page.inner_text('#prModalBody .ctxv2-insp-b')
            ok("uid：u1" in _ret_detail and "最近消息一" in _ret_detail,
               "原始检索条目点击后在右侧显示详情")
            ok("在上下文中查看" in _ret_detail, "原始检索详情提供上下文中查看入口")
            page.click('#prModalBody [data-context-jump]')
            page.wait_for_selector('#prModalBody .ctxv2-context-hit')
            _jump = page.inner_text('#prModalBody .ctxv2-insp-b')
            ok('【第二部分' in _jump and '测试命中内容' in _jump,
               "在上下文中查看跳到主回复的命中注入段")
            ok('小助手人设' in page.content(), "system 条目显示人设类型，而不是截断正文")
            ok('细检索' in page.content(), "system 条目显示细检索类型")
            page.click('#prModalBody .ctxv2-card .ctxv2-tabs [data-tab="full"]')
            _full = page.inner_text('#prModalBody .ctxv2-card-b')
            ok('完整命中内容（未截断）' in _full and '未截断副本' in _full,
               "完整检索原文页显示未截断副本")
            ok(page.locator('#prModalBody .ctxv2-sysnote').count() > 0
               and '系统省略' in _full,
               "预算省略提示渲染成系统注，不混进正文")
            ok('完整检索原文' in page.content(), "页签明确是检索原文，不是整个请求")
            ok("score 0.93" in body and "gram / vector" in body,
               "原始检索命中显示 score/sources/rank 信息")
            ok("丢弃 / 无关 · 1 条" in body and "预算丢弃" in body,
               "原始检索显示 dropped 及预算原因")
            ok("注入段" in body and "群聊背景" in body and "相关历史命中" in body
               and "合计 120 字" in body, "原始检索显示注入段名/字符数/合计")
            ok("vector 开" in body and "gram 开" in body and "exact 关" in body,
               "原始检索显示 vector/gram/exact 开关")
            ok("5 次模型调用" not in body, "原始检索不计入模型调用次数")
            # 2026-10-31：规划/执行条目必须能点开右侧详情（不能只是静态列表）
            page.click('#prModalBody .ctxv2-chain .ctxv2-node[data-stage="toolplan"]')
            page.click('#prModalBody .ctxv2-card .ctxv2-tabs [data-tab="plan"]')
            # 🔴 2026-12-06（用户：「只有调用结果阶段，没有展示调用阶段」+「不要截断」）：
            #    一个工具 = 一块两步卡片：① 模型发出（工具 + 参数）② 工具返回（成败/耗时/字数），
            #    全文在右侧「记录」里**不截断**地铺开。
            page.wait_for_selector('#prModalBody .ctxv2-card-b .ctxv2-step[data-execrow]')
            _steps = page.eval_on_selector_all(
                '#prModalBody .ctxv2-card-b .ctxv2-step',
                "els => els.map(e => e.textContent)")
            ok(len(_steps) == 1 and '联网搜索' in _steps[0] and '成功' in _steps[0],
               "工具 = 一块两步卡片（联网搜索 · 成功）")
            ok('① 模型发出' in _steps[0] and '测试查询' in _steps[0],
               "卡片里有「调用阶段」：模型发出的工具与参数")
            ok('② 工具返回' in _steps[0] and '点开看' in _steps[0],
               "卡片里有「结果阶段」：返回字数 + 全文入口（右栏）")
            page.click('#prModalBody .ctxv2-step[data-execrow="0"]')
            _exec_insp = page.inner_text('#prModalBody .ctxv2-insp-b')
            ok('工具执行' in _exec_insp and 'search' in _exec_insp and '13ms' in _exec_insp,
               "点开右侧有完整记录（工具名 / 耗时 / 参数）")
            ok('【尾巴标记】' in _exec_insp,
               "右侧显示**完整正文**（606 字全在，尾巴标记可见 —— 不再截断）")
            ok("📤 发送" not in page.inner_html("#prModalBody")
               or "ctxv2-node disabled" not in page.inner_html("#prModalBody"),
               "不可点击的「发送」卡已移除")
            ok("发送成功后才会做记忆判断" in body, "发送 → 记忆判断 改为纯信息说明")
            page.evaluate("closePromptModal()")
            page.wait_for_selector("#prModal", state="hidden")

            # 🔴 2026-12-06（用户：「为什么又搞这种截断 有多少内容就完整展示出来」）：
            #    **老记录**（事件当年只存前 2000 字）也必须显示全文 —— 从同一轮主回复的
            #    证据块【工具结果 · web_search】把正文补回来；补回后不再挂「只存了前 N 字」。
            _open_ctx(page, "rid_oldtool")
            page.click('#prModalBody .ctxv2-chain .ctxv2-node[data-stage="toolplan"]')
            page.click('#prModalBody .ctxv2-card .ctxv2-tabs [data-tab="plan"]')
            page.wait_for_selector('#prModalBody .ctxv2-step[data-execrow="0"]')
            page.click('#prModalBody .ctxv2-step[data-execrow="0"]')
            _old_insp = page.inner_text('#prModalBody .ctxv2-insp-b')
            ok('【尾巴标记】' in _old_insp,
               "老记录也能显示**完整正文**（证据块回填，尾巴标记可见）")
            ok('老记录' not in _old_insp, "回填成功后不再挂「老记录只存了前 N 字」")
            page.evaluate("closePromptModal()")
            page.wait_for_selector("#prModal", state="hidden")

            # ---------- 时间线：空计划 + 空输出（生产 error_code=empty_output 也算合法） ----------
            _open_ctx(page, "rid_empty")
            page.click('#prModalBody .ctxv2-chain .ctxv2-node[data-stage="retrieval"]')
            body = page.inner_text("#prModalBody")
            ok("未调用工具" in body, "R2 空计划显示未调用工具")
            ok("未写记忆" in body, "R4 空输出显示未写记忆")
            ok("规划失败" not in body, "R2 empty_output 不再标「规划失败」")
            ok("无工具可执行" not in body, "空计划不再重复提示无工具可执行")
            ok("0 命中（合法）" in body, "原始检索 0 命中显示合法结果")
            ok("vector 关" in body, "原始检索 vector 关闭如实显示")
            page.evaluate("closePromptModal()")
            page.wait_for_selector("#prModal", state="hidden")

            # ---------- A1：R4 失败不能伪装成合法空输出 ----------
            _open_ctx(page, "rid_memfail")
            body = page.inner_text("#prModalBody")
            ok("失败 · timeout" in body or ("失败" in body and "timeout" in body),
               "R4 失败显示「失败 · timeout」")
            ok("空输出 · 不写记忆" not in body, "R4 失败不被显示成合法空输出")
            page.click('#prModalBody .ctxv2-node:has-text("记忆判断")')
            page.click('#prModalBody [data-tab="mem"]')
            detail = page.inner_text("#prModalBody")
            ok("timeout" in detail and "失败" in detail,
               "R4 详情保留失败原因")
            page.evaluate("closePromptModal()")
            page.wait_for_selector("#prModal", state="hidden")

            # ---------- A1：R4 拒收不能伪装成合法空输出 ----------
            _open_ctx(page, "rid_memreject")
            body = page.inner_text("#prModalBody")
            ok("拒收 1" in body, "R4 拒收显示「拒收 1」")
            ok("空输出 · 不写记忆" not in body, "R4 拒收不被显示成合法空输出")
            page.click('#prModalBody .ctxv2-node:has-text("记忆判断")')
            page.click('#prModalBody [data-tab="mem"]')
            detail = page.inner_text("#prModalBody")
            ok("scope_denied" in detail, "R4 详情列出拒收原因 scope_denied")
            page.evaluate("closePromptModal()")
            page.wait_for_selector("#prModal", state="hidden")

            # ---------- A3：方案 A 未开启 / 老记录不显示误导性「未记录」 ----------
            _open_ctx(page, "rid_noplan")
            body = page.inner_text("#prModalBody")
            ok(page.locator('#prModalBody .ctxv2-chain .ctxv2-node[data-stage="retrieval"]').count() == 0,
               "没有检索 trace 的旧记录不伪造原始检索卡片")
            ok("R2/R4 未记录" not in body and "工具规划未记录" not in body,
               "默认 off 的轮次不再显示「R2/R4 未记录」")
            ok("发送失败" not in body and "方案 A 之前" not in body,
               "不再误标「发送失败 / 方案 A 之前」")
            ok("主回复" in body, "仍然显示主回复")
            page.evaluate("closePromptModal()")
            page.wait_for_selector("#prModal", state="hidden")

            # ---------- B1：旧 memory_close 标「记忆收尾（旧）」 ----------
            _open_ctx(page, "rid_oldmem")
            body = page.inner_text("#prModalBody")
            ok("记忆收尾（旧）" in body, "旧 memory_close 标「记忆收尾（旧）」")
            ok("第 4 次" not in body and "记忆收尾（旧）" in body,
               "旧记录不再冒充新的记忆判断")
            page.evaluate("closePromptModal()")
            page.wait_for_selector("#prModal", state="hidden")

            # ---------- B6：后台记录不进主链 ----------
            _open_ctx(page, "rid_bg")
            body = page.inner_text("#prModalBody")
            ok("后台事件" in body, "后台记录单独一行展示")
            ok("能力探测" in body, "后台记录标签可见（probe）")
            chain_titles = page.eval_on_selector_all(
                "#prModalBody .ctxv2-chain .ctxv2-node .ct",
                "els => els.map(e => e.textContent)")
            ok(not any("探测" in t for t in chain_titles),
               "后台记录没有混进主链节点")
            ok(len(chain_titles) == 1, "主链只有 R3 一个节点（bg 不计入）")
            page.evaluate("closePromptModal()")
            page.wait_for_selector("#prModal", state="hidden")

            # ---------- 用量页：按用途拆分 ----------
            page.click('button[data-tab="usage"]')
            # 🔴 2026-12-05（阶段 7）：按用途拆分折进了 <details>（默认收起）-> innerText 读不到，
            #    但 textContent 一直在。断言的是「数据真的画进去了」，不是「首屏看得见」。
            page.wait_for_function(
                "document.querySelector('#kindRows').textContent.indexOf('工具规划') >= 0")
            kr = page.eval_on_selector("#kindRows", "el => el.textContent")
            ok("工具规划" in kr and "toolplan" in kr, "按用途拆分显示 toolplan 业务名 + 协议名")
            ok("记忆判断" in kr and "memory_judge" in kr,
               "按用途拆分显示 memory_judge 业务名 + 协议名")
            ok("主回复" in kr and "检索规划" in kr,
               "旧调用仍有业务名（reply / kbplan）")
            ok("第 1 次" not in kr and "第 2 次" not in kr and "第 4 次" not in kr,
               "按用途拆分不再出现「第 N 次」")
            ok("摘要压缩（后台）" in kr, "summary 标后台事件")
            ok("记忆收尾（旧）" in kr, "旧 memory_close 标「记忆收尾（旧）」（不冒充新的记忆判断）")
            ok(not any(x in kr for x in ("R1", "R2", "R3", "R4"))
               and "第 1 次" not in kr and "第 2 次" not in kr and "第 4 次" not in kr,
               "按用途拆分不出现内部阶段代号")

            # ---------- 用量明细：筛选项 + 未知 kind ----------
            page.wait_for_function(
                "document.querySelector('#udKind').options.length > 1")
            opts = page.eval_on_selector_all("#udKind option", "els => els.map(e => e.textContent)")
            joined = " | ".join(opts)
            ok("工具规划" in joined and "toolplan" in joined,
               "明细筛选含 toolplan（业务名 + 协议名）")
            ok("记忆判断" in joined and "memory_judge" in joined,
               "明细筛选含 memory_judge")
            ok(any("legacy_kind" in x for x in opts), "未知 kind 回落原始名（老记录兼容）")

            # ---------- 公共工具与能力：模型工具区 ----------
            page.click('button[data-tab="settings"]')
            page.wait_for_function(
                "document.querySelector('#toolRegList').innerText.indexOf('模型工具') >= 0")
            tr = page.inner_text("#toolRegList")
            ok("模型工具（LLM tools）" in tr, "有独立「模型工具（LLM tools）」区")
            ok(page.eval_on_selector_all('#toolRegList [data-tool-kind="llm"]',
                                         'els => els.length') == 3,
               "模型工具区恰好 3 个（search / web_search / save_memory）")
            llm_names = page.eval_on_selector_all(
                '#toolRegList .toolreg-grid-llm [data-tool-name]',
                "els => els.map(e => e.getAttribute('data-tool-name'))")
            ok("search" in llm_names and "web_search" in llm_names and "save_memory" in llm_names,
               "模型工具区展示 search + web_search + save_memory")
            pub_names = page.eval_on_selector_all(
                '#toolRegList .toolreg-grid:not(.toolreg-grid-llm) [data-tool-name]',
                "els => els.map(e => e.getAttribute('data-tool-name'))")
            ok("persona" in pub_names, "账号 registry 分组保留 persona")
            ok("search" not in pub_names and "save_memory" not in pub_names and "web_search" not in pub_names,
               "模型工具没有重复混进注册表分组")

            ok(not errors, "全程没有 pageerror：%s" % (errors[:2] or "无"))
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def main():
    browser_checks()
    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败"
              % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过%s"
          % (RESULTS["pass"], ("（%d 项跳过）" % RESULTS["skip"]) if RESULTS["skip"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
