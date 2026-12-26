# -*- coding: utf-8 -*-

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
DEFAULT_TOOL = "【假出厂】工具规划：只判断要不要用工具，只输出 JSON。"
CUSTOM_TOOL = "【自定义】工具规划：只允许 kb，最多 1 个。"
SUMMARY_TEXT = "【当前摘要】群友在聊测试方案。"
SUMMARY_PREV = "【上一轮摘要】更早的旧事。"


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


def _server():
    state = {
        "lock": threading.Lock(),
        # card -> {text, custom, default}
        "cards": {
            "tool_plan_sys": {"text": DEFAULT_TOOL, "custom": False, "default": DEFAULT_TOOL},
        },
        "puts": [],       # (endpoint, body)
        "syncs": [],      # (endpoint, body)
        "gets": [],       # endpoint
    }

    def view(name):
        c = state["cards"][name]
        return {"text": c["text"], "custom": c["custom"], "length": len(c["text"]),
                "source": ("file" if c["custom"] else "baseline"),
                "default": c["default"], "default_length": len(c["default"]),
                "wired": False, "note": "只保存：还没接入线上（测试假后端）"}

    def status_payload(port):
        return {
            "account": "a1", "generation": 1, "login_state": "ready", "readonly": False,
            "readonly_reason": "", "readonly_guard": False, "login_account": "wxid_a",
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

    def ai_view():
        return {
            "providers": [{"id": "p1", "name": "一号家", "base_url": "https://p1.test/v1",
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
            "settings_file": "ui-test", "settings_file_exists": True,
        }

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

        def do_GET(self):                                  # noqa: N802
            p = self._path()
            if p == "/":
                return self._raw(WEB / "index.html", "text/html; charset=utf-8")
            if p.startswith("/js/") or p.startswith("/css/"):
                _fp = WEB / p.lstrip("/")
                return self._raw(_fp, ("application/javascript; charset=utf-8"
                                       if _fp.suffix == ".js" else "text/css; charset=utf-8"))
            if p == "/api/status":
                return self._send(status_payload(self.server.server_port))
            if p == "/api/accounts":
                return self._send({"selected": "a1", "logged_in": True, "accounts": [{
                    "id": "a1", "display_name": "助手乙", "subject_id": "wxid_a",
                    "state": "ready", "can_send": True, "can_read": True,
                    "error_code": "", "groups_count": 0, "avatar": ""}]})
            if p == "/api/groups":
                return self._send({"items": []})
            if p == "/api/asset_version":
                return self._send({"v": "prompt-cards-ui-test"})
            if p == "/api/ai/settings":
                return self._send(ai_view())
            if p == "/api/ai/models":
                return self._send({"providers": ai_view()["providers"],
                                   "active_provider": "p1", "active_model": "m1",
                                   "active_model_missing": False})
            if p == "/api/ai/failover":
                return self._send({"explicit": False, "chain": [], "active": "p1",
                                   "active_model": "m1", "providers": []})
            if p == "/api/persona":
                return self._send({"text": "测试人设", "length": 4})
            if p == "/api/memory_criteria":
                return self._send({"text": "", "length": 0})
            if p == "/api/kbplan_sys":
                return self._send({"text": "", "length": 0, "custom": False})
            if p == "/api/digest_prompt":
                return self._send({"text": "", "length": 0, "custom": False})
            if p == "/api/sticker_tags":
                return self._send({"text": "", "length": 0, "custom": False})
            if p == "/api/tail_reminder":
                return self._send({"text": "", "length": 0, "source": "code"})
            if p == "/api/tool_desc":
                web = {"name": "web_search", "text": "联网搜索：实时信息 / 新闻 / 比赛 / 天气",
                       "editable": True, "source": "baseline", "params": ["query"],
                       "default": "联网搜索", "custom": False, "length": 20}
                return self._send({
                    "items": [web], "editable": ["web_search"], "not_mounted": [],
                    "catalog": [
                        {"name": "search", "text": "检索群聊知识库/记忆：按关键词找相关条目。",
                         "editable": False, "source": "registry",
                         "params": ["query", "group_id", "top_k"],
                         "note": "公共工具 · 协议定义只读"},
                        web,
                    ],
                    "note": "工具目录说明：search 只读；web_search 可改。", "path": "tool_desc.json"})
            if p == "/api/summary":
                return self._send({"items": [{
                    "group": "g1", "group_name": "测试群", "chars": len(SUMMARY_TEXT),
                    "updated_at": int(time.time()) - 60, "has_summary": True,
                    "text": SUMMARY_TEXT}], "groups": ["g1"], "count": 1, "available": True})
            if p == "/api/summary_window":
                return self._send({"trigger": 100, "keep": 28})
            if p == "/api/prompts":
                return self._send({"date": "2026-10-30", "available": True, "total": 1,
                                   "items": [{"line": 7, "kind": "summary", "ts":
                                              int(time.time()) - 60, "chars": 120}]})
            if p == "/api/prompts/summary_latest":
                return self._send({"ok": True, "available": True, "date": "2026-10-30", "item": {
                    "kind": "summary", "ts": int(time.time()) - 60, "group": "g1",
                    "model": "m1", "provider": "p1", "elapsed": 1.23,
                    "usage": {"prompt": 100, "completion": 50, "total": 150},
                    "msgs": [{"role": "system", "content": "摘要提示词"},
                             {"role": "user", "content": "【更早的备忘】\n" + SUMMARY_PREV
                              + "\n\n【需要一起压缩的新对话】\n我：你好\n对方：在的"}],
                    "reply": SUMMARY_TEXT}})
            if p == "/api/prompts/detail":
                return self._send({
                    "kind": "summary", "ts": int(time.time()) - 60,
                    "model": "m1", "provider": "p1", "elapsed": 1.23,
                    "usage": {"prompt": 100, "completion": 50, "total": 150},
                    "msgs": [
                        {"role": "system", "content": "摘要提示词"},
                        {"role": "user", "content": "【更早的备忘】\n" + SUMMARY_PREV
                         + "\n\n【需要一起压缩的新对话】\n我：你好\n对方：在的"}],
                    "reply": SUMMARY_TEXT})
            if p == "/api/tool_plan_sys":
                with state["lock"]:
                    state["gets"].append(p)
                    out = view("tool_plan_sys")
                return self._send(out)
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
            p = self._path()
            body = self._body()
            if p == "/api/tool_plan_sys":
                with state["lock"]:
                    state["puts"].append((p, dict(body)))
                    text = str(body.get("text") or "").strip()
                    c = state["cards"]["tool_plan_sys"]
                    if not text:
                        c["text"] = c["default"]
                        c["custom"] = False
                    else:
                        c["text"] = text
                        c["custom"] = True
                    out = view("tool_plan_sys")
                return self._send({"ok": True, **out})
            return self._send({"ok": True})

        def do_POST(self):                                 # noqa: N802
            p = self._path()
            body = self._body()
            if p == "/api/tool_plan_sys/sync":
                text = str(body.get("text") or "").strip()
                if not text:
                    return self._send({"detail": "同步的内容不能为空"}, 400)
                with state["lock"]:
                    state["syncs"].append((p, dict(body)))
                    state["cards"]["tool_plan_sys"]["default"] = text
                    state["cards"]["tool_plan_sys"]["text"] = text
                    state["cards"]["tool_plan_sys"]["custom"] = False
                    out = view("tool_plan_sys")
                return self._send({"ok": True, **out})
            return self._send({"ok": True})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, state


def _last_put(state, endpoint):
    with state["lock"]:
        for p, body in reversed(state["puts"]):
            if p == endpoint:
                return body
    return {}


def _last_sync(state, endpoint):
    with state["lock"]:
        for p, body in reversed(state["syncs"]):
            if p == endpoint:
                return body
    return {}


def browser_checks():
    print("\n1) 浏览器：两张新卡 加载 / 保存 / 重新载入 / 恢复默认 / 同步到出厂")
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
            page.add_init_script("window.__keep = 'keep';")
            page.goto(base + "/#persona", wait_until="domcontentloaded")
            page.wait_for_selector('button[data-pshow="toolplan"]')

            # ---------- 工具规划：加载 ----------
            page.click('button[data-pshow="toolplan"]')
            page.wait_for_selector("#toolPlanText", state="visible")
            ok(page.eval_on_selector("#toolPlanText", "e => e.value") == DEFAULT_TOOL,
               "工具规划卡：首次装载 = 出厂默认")
            meta = page.inner_text("#toolPlanMeta")
            ok("出厂默认" in meta and "当前 off" in meta, "meta 标「出厂默认 · 当前 off」（实际 %r）" % meta)

            # ---------- 工具规划：保存 ----------
            page.fill("#toolPlanText", CUSTOM_TOOL)
            page.click("#toolPlanSave")
            page.wait_for_function(
                "document.querySelector('#toolPlanText').value === %s" % json.dumps(CUSTOM_TOOL))
            put = _last_put(state, "/api/tool_plan_sys")
            ok(put.get("text") == CUSTOM_TOOL, "保存：PUT 带完整 text")
            page.wait_for_function(
                "document.querySelector('#toolPlanMeta').textContent.indexOf('自定义') >= 0")
            ok("自定义" in page.inner_text("#toolPlanMeta"),
               "保存后 afterWrite 重新加载 -> meta 变「自定义」")

            # ---------- 工具规划：重新载入（整页刷新 = 最硬的重新载入） ----------
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector('button[data-pshow="toolplan"]')
            page.click('button[data-pshow="toolplan"]')
            page.wait_for_selector("#toolPlanText", state="visible")
            # 2026-12-05（阶段 7 按需加载）：换卡时才拉数据 -> 异步的，等值落地再断言。
            page.wait_for_function(
                "document.querySelector('#toolPlanText').value.length > 0", timeout=8000)
            page.wait_for_function(
                "document.querySelector('#toolPlanMeta').textContent.indexOf('自定义') >= 0", timeout=8000)
            ok(page.eval_on_selector("#toolPlanText", "e => e.value") == CUSTOM_TOOL,
               "刷新页面后重新载入 = 服务端保存的那份")
            ok("自定义" in page.inner_text("#toolPlanMeta"), "重新载入后 meta 仍标「自定义」")

            # ---------- 工具规划：恢复默认 ----------
            page.click("#toolPlanReset")
            page.wait_for_function(
                "document.querySelector('#toolPlanText').value === %s" % json.dumps(DEFAULT_TOOL))
            put = _last_put(state, "/api/tool_plan_sys")
            ok(put.get("text") == "", "恢复默认：PUT text 为空（清空保存）")
            ok("出厂默认" in page.inner_text("#toolPlanMeta"),
               "恢复默认后 meta 回「出厂默认」")

            # ---------- 方案 A：左侧分组 / 徽标 / 删除记忆收尾 ----------
            ok(page.eval_on_selector_all('#personaMenu .pm-group', 'els => els.length') == 6,
               "左侧 6 个阶段分组")
            menu_text = page.inner_text('#personaMenu')
            for grp in ("主回复基础", "检索规划", "工具规划", "主回复", "记忆判断", "后台任务"):
                ok(grp in menu_text, "菜单分组：%s" % grp)
            ok(page.eval_on_selector_all('#personaMenu .pm-badge', 'els => els.length') >= 8,
               "每个菜单项都有阶段徽标")
            ok(page.eval_on_selector_all('button[data-pshow="tool"]', 'els => els.length') == 0,
               "工具目录不再单独占菜单项")
            ok(page.eval_on_selector_all('[data-pcard="tool"]', 'els => els.length') == 0,
               "工具目录不再单独占一张卡")
            ok(page.eval_on_selector_all('button[data-pshow="memclose"]', 'els => els.length') == 0,
               "记忆收尾提示词 菜单已删除")
            ok(page.eval_on_selector_all('#memCloseText', 'els => els.length') == 0,
               "记忆收尾提示词 卡片已删除")

            # ---------- 工具规划：一张卡、一个可编辑文本框；高级设置默认折叠 ----------
            page.click('button[data-pshow="toolplan"]')
            page.wait_for_selector("#toolPlanText", state="visible")
            ok(page.eval_on_selector_all('#toolPlanText', 'els => els.length') == 1,
               "工具规划只有一个可编辑文本框")
            ok(page.eval_on_selector_all('#toolDescBox', 'els => els.length') == 0
               and page.eval_on_selector_all('#td-web_search', 'els => els.length') == 0,
               "独立工具目录框已删除（不再有第二个 textarea）")
            ok(page.eval_on_selector_all('#toolPlanAdvanced', 'els => els.length') == 1,
               "搜索供应商/Key/模型链收进高级设置")
            ok(page.eval_on_selector('#toolPlanAdvanced', 'e => e.open') is False,
               "高级设置默认折叠，不占主编辑区")
            page.click('#toolPlanAdvanced > summary')
            page.wait_for_selector("#seaProvChainRows select", state="visible")
            ok(True, "展开高级设置后搜索链设置仍可用")

            # ---------- 后台摘要卡：当前摘要 / 压缩事件 / aux.summary ----------
            page.click('button[data-pshow="summary"]')
            page.wait_for_selector("#sumBgEvent", state="visible")
            page.wait_for_function(
                "document.querySelector('#sumBgEvent').innerText.indexOf('当前摘要') >= 0")
            se = page.inner_text("#sumBgEvent")
            for label in ("当前摘要", "上一轮摘要", "压缩范围", "压缩水位", "模型", "耗时"):
                ok(label in se, "压缩事件显示：%s" % label)
            ok("测试群" in page.inner_text("#sumBgList"), "摘要卡列出当前摘要（测试群）")
            ok(page.eval_on_selector_all('#auxRowsSummary [data-aux="summary"]', 'els => els.length') == 1,
               "摘要卡有 aux.summary 模型选择器（任务卡）")
            ok(page.eval_on_selector_all('#auxRowsSummary input[data-auxkey="summary"]',
                                         'els => els.length') == 3,
               "aux.summary 有 链/主家/指定一家 三种选择")

            # ---------- 同步到出厂：确认框 -> POST -> 之后「恢复默认」回到新基线 ----------
            page.click('button[data-pshow="toolplan"]')
            page.wait_for_selector("#toolPlanText", state="visible")
            new_base = "【新出厂】工具规划：只允许 search，最多 1 个。"
            page.fill("#toolPlanText", new_base)
            page.click("#toolPlanSync")
            page.wait_for_selector("#cfModal.show")
            page.click("#cfOk")
            page.wait_for_function(
                "document.querySelector('#toolPlanMeta').textContent.indexOf('出厂默认') >= 0")
            sync = _last_sync(state, "/api/tool_plan_sys/sync")
            ok(sync.get("text") == new_base, "同步到出厂：POST 带当前编辑器内容")
            page.fill("#toolPlanText", "临时改动（不保存）")
            page.click("#toolPlanReset")
            page.wait_for_function(
                "document.querySelector('#toolPlanText').value === %s" % json.dumps(new_base))
            ok(page.eval_on_selector("#toolPlanText", "e => e.value") == new_base,
               "同步后「恢复默认」回到新出厂基线（不是旧的代码默认）")

            ok(not errors, "全程没有 pageerror：%s" % (errors[:2] or "无"))
            # 除两次显式 reload 外不再自刷（reload 会重置 __keep，这里只要求当前页面还活着）
            ok(page.evaluate("window.__keep") == "keep", "操作过程中页面没有自行 reload")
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
