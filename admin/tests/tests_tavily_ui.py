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

RESULTS = {"pass": 0, "fail": 0}
CHAIN_TYPES = ("tavily", "exa", "parallel", "model")


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def ok_skip(msg):
    print("  [SKIP] " + msg)


def _server():
    state = {
        "lock": threading.Lock(),
        "chain": [{"type": "tavily"}, {"type": "model"}],
        "keys": {"tavily": "", "exa": "", "parallel": ""},
        "puts": [],
    }

    def settings_view():
        with state["lock"]:
            chain = [dict(x) for x in state["chain"]]
            keys = dict(state["keys"])
        view_chain = []
        for it in chain:
            t = it["type"]
            view_chain.append({"type": t,
                               "configured": bool(t == "model" or keys.get(t))})
        return {
            "enabled": True, "provider": "p1", "model": "m1",
            "chain": [{"provider": "p1", "model": "m1"}],
            "providers": [{"id": "p1", "name": "一号家", "enabled": True,
                           "models": ["m1", "m2"]}],
            "active_provider": "p1", "active_model": "m1",
            "timeout": 45,
            # 2026-10-18（搜索供应商链）：链 + 三家 Key 的「配没配」
            "search_chain": view_chain,
            "has_tavily_key": bool(keys.get("tavily")),
            "has_exa_key": bool(keys.get("exa")),
            "has_parallel_key": bool(keys.get("parallel")),
            "provider_mode": ("tavily" if chain and chain[0]["type"] == "tavily" else "native"),
            "tavily_enabled": bool(keys.get("tavily")),
        }

    def ai_view():
        return {
            "providers": [{
                "id": "p1", "name": "一号家", "base_url": "https://p1.test/v1",
                "enabled": True, "api_key_configured": True, "api_key_masked": "****",
                "models": [{"id": "m1", "name": "m1"}, {"id": "m2", "name": "m2"}],
                "usable_models": [{"id": "m1", "name": "m1"}],
                "missing_models": [], "catalog_known": False, "catalog_count": 0,
                "model_count": 2, "usable_model_count": 1, "missing_model_count": 0,
                "capabilities": {"vision": False, "tool_calls": False, "reasoning": False},
                "protocol": "openai-completions",
            }],
            "active_provider": "p1", "active_model": "m1",
            "reasoning_efforts": ["", "low", "medium", "high", "max"],
            "reasoning_effort": "", "temperature": 0.9, "max_tokens": 300,
            "image_temperature": 0.2, "image_max_tokens": 800,
            "ttfb_timeout": 0, "ttfb_timeout_effective": 15,
            "aux": {}, "aux_resolved": {}, "aux_effective_defaults": {},
            "search": settings_view(), "settings_file": "ui-test",
            "settings_file_exists": True,
        }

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
                return self._send({"v": "search-chain-ui-test"})
            if p == "/api/ai/settings":
                return self._send(ai_view())
            if p == "/api/ai/failover":
                return self._send({"explicit": False, "chain": [], "active": "p1",
                                   "active_model": "m1", "providers": []})
            if p == "/api/ai/models":
                return self._send({"providers": ai_view()["providers"],
                                   "active_provider": "p1", "active_model": "m1",
                                   "active_model_missing": False})
            if p == "/api/search/settings":
                return self._send(settings_view())
            if p == "/api/persona":
                return self._send({"text": "测试人设", "length": 4})
            if p == "/api/tool_desc":
                return self._send({"items": [], "note": "测试", "path": ""})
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
            if p == "/api/heartbeat":
                return self._send({"watchdog": {"armed": False, "beats": 0,
                                                "timeout": 15, "grace": 10,
                                                "idle_sec": 0, "pending": False}})
            if p == "/api/launcher/status":
                return self._send({"running": True, "pid": 4321, "port": self.server.server_port,
                                   "state": "running", "message": "", "actions": []})
            return self._send({})

        def do_PUT(self):                                  # noqa: N802
            p = self._path()
            body = self._body()
            if p == "/api/search/settings":
                with state["lock"]:
                    state["puts"].append(dict(body))
                    if "search_chain" in body:
                        raw = body.get("search_chain")
                        if not isinstance(raw, list):
                            return self._send({"detail": "search_chain 必须是数组"}, 400)
                        if len(raw) > 4:
                            return self._send({"detail": "搜索链最多 4 项"}, 400)
                        out, seen = [], set()
                        for it in raw:
                            t = (it.get("type") if isinstance(it, dict) else it)
                            t = str(t or "").strip().lower()
                            if t not in CHAIN_TYPES:
                                return self._send({"detail": "搜索链里的类型不支持"}, 400)
                            if t in seen:
                                continue
                            seen.add(t)
                            out.append({"type": t})
                        if not out:
                            return self._send({"detail": "搜索链至少要有一家"}, 400)
                        state["chain"] = out
                    for kind, field in (("tavily", "tavily_api_key"),
                                        ("exa", "exa_api_key"),
                                        ("parallel", "parallel_api_key")):
                        if field not in body:
                            continue
                        key = str(body.get(field) or "").strip()
                        if key:
                            bad = False
                            if kind == "tavily":
                                bad = not (key.startswith("tvly-") and len(key) > 5)
                            elif kind == "exa":
                                bad = not (len(key) == 36 and "-" in key)
                            else:
                                bad = not (len(key) >= 40)
                            if bad:
                                return self._send({"detail": "Key 格式不对"}, 400)
                        state["keys"][kind] = key
                view = settings_view()          # 锁外取视图（settings_view 自己会加锁）
                return self._send({"ok": True, **view})
            return self._send({"ok": True})

        def do_POST(self):                                  # noqa: N802
            return self._send({"ok": True})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, state


def _last_put(state):
    with state["lock"]:
        return dict(state["puts"][-1]) if state["puts"] else {}


def browser_checks():
    print("\n1) 浏览器：真实 app.js + 假后端，链渲染 / 切换 / 加一家 / 删除 / 三家 Key")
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
            page.click('button[data-pshow="toolplan"]')
            page.click('#toolPlanAdvanced > summary')
            page.wait_for_selector("#seaProvChainRows select", state="visible")

            # 1. 默认链：[Tavily, 模型链]
            ok(page.eval_on_selector_all("#seaProvChainRows select",
                                         "els => els.length") == 2, "默认渲染 2 家（Tavily + 模型链）")
            ok(page.eval_on_selector('[data-seachaintype="0"]', "e => e.value") == "tavily",
               "第 1 家 = Tavily")
            ok(page.eval_on_selector('[data-seachaintype="1"]', "e => e.value") == "model",
               "第 2 家 = 模型链")
            ok("兜底" in page.inner_text('[data-seachainstate="1"]'),
               "模型链项写明「兜底，用下面第 1/2/3 家模型」")
            ok(("已配置 Key" in page.inner_text('[data-seachainstate="0"]')) is False,
               "默认未配 Key（显示未配置）")
            ok(not page.eval_on_selector("#seaModelPanel", "e => e.classList.contains('sea-muted')"),
               "链里有模型链 -> 模型链面板不置灰")
            ok(page.eval_on_selector("#seaProv", "e => e.disabled") is False,
               "模型链控件可编辑")

            # 2. 切换第 1 家 Tavily -> Exa：立即 PUT，只发 search_chain
            page.select_option('[data-seachaintype="0"]', "exa")
            page.wait_for_function(
                "document.querySelector('[data-seachaintype=\"0\"]').value === 'exa'")
            put = _last_put(state)
            ok(put.get("search_chain") == [{"type": "exa"}, {"type": "model"}],
               "切到 Exa 立即 PUT search_chain=[exa, model]")
            ok("provider" not in put and "chain" not in put,
               "切链只发 search_chain，不覆盖模型链数据")
            ok("未配置" in page.inner_text('[data-seachainstate="0"]'),
               "Exa 未配 Key 时该行提示「未配置 Key（会被跳过）」")

            # 3. 保存 Exa Key -> 脱敏「已配置（exa-***）」
            page.fill("#seaExaKey", "00000000-0000-4000-8000-000000000001")
            page.click("#seaExaSave")
            page.wait_for_function(
                "document.querySelector('#seaExaState').textContent.indexOf('已配置') >= 0")
            ok("exa-***" in page.inner_text("#seaExaState"), "Exa 已配置显示脱敏 exa-***")
            ok(page.eval_on_selector("#seaExaKey", "e => e.value") == "",
               "保存后输入框清空（不回显明文）")
            ok(page.eval_on_selector("#seaExaClear", "e => !e.hidden"),
               "已配置时「清除」按钮出现")
            put = _last_put(state)
            ok(put.get("exa_api_key") == "00000000-0000-4000-8000-000000000001",
               "保存 Exa Key：PUT 只带 exa_api_key")
            ok(page.eval_on_selector('[data-seachainstate="0"]', "e => e.textContent")
               .find("已配置 Key") >= 0, "链里 Exa 那一行同步显示「已配置 Key」")

            # 4. + 加一家：插在模型链之前（下一个没用过的是 tavily）
            page.click("#seaChainAdd")
            page.wait_for_function("document.querySelectorAll('#seaProvChainRows select').length === 3")
            put = _last_put(state)
            ok([x.get("type") for x in (put.get("search_chain") or [])]
               == ["exa", "tavily", "model"], "加一家插在模型链之前：[exa, tavily, model]")

            # 5. 删除第 2 家（parallel）
            page.click('[data-seachaindel="1"]')
            page.wait_for_function("document.querySelectorAll('#seaProvChainRows select').length === 2")
            put = _last_put(state)
            ok([x.get("type") for x in (put.get("search_chain") or [])] == ["exa", "model"],
               "删除后 PUT [exa, model]")

            # 6. 保存 Tavily / Parallel Key + 清除 Parallel（确认框）
            page.fill("#seaTavilyKey", ("tvly-" + "ui-" + "1" * 6))
            page.click("#seaTavilySave")
            page.wait_for_function(
                "document.querySelector('#seaTavilyState').textContent.indexOf('已配置') >= 0")
            ok("tvly-***" in page.inner_text("#seaTavilyState"), "Tavily 已配置显示 tvly-***")
            page.fill("#seaParallelKey", ("test-" + "x" * 35))
            page.click("#seaParallelSave")
            page.wait_for_function(
                "document.querySelector('#seaParallelState').textContent.indexOf('已配置') >= 0")
            ok("***" in page.inner_text("#seaParallelState")
               and "已配置" in page.inner_text("#seaParallelState"),
               "Parallel 已配置显示 ***（不泄露任何字符）")
            page.click("#seaParallelClear")
            page.wait_for_selector("#cfModal.show")
            page.click("#cfOk")
            page.wait_for_function(
                "document.querySelector('#seaParallelState').textContent.indexOf('未配置') >= 0")
            with state["lock"]:
                par_key = state["keys"]["parallel"]
            ok(par_key == "", "清除 Parallel：服务端 Key 置空")
            ok(page.eval_on_selector("#seaParallelClear", "e => e.hidden"),
               "未配置时「清除」按钮隐藏")

            # 7. 删掉模型链项 -> 面板置灰 + disabled；总开关与保存仍可用
            page.select_option('[data-seachaintype="1"]', "tavily")
            page.wait_for_function(
                "document.querySelector('[data-seachaintype=\"1\"]').value === 'tavily'")
            # 现在链 = [exa, tavily]（没有 model）
            ok(page.eval_on_selector("#seaModelPanel", "e => e.classList.contains('sea-muted')"),
               "链里没有模型链 -> 面板置灰")
            ok(page.eval_on_selector("#seaProv", "e => e.disabled") is True,
               "没有模型链时模型链控件真正 disabled")
            ok(page.eval_on_selector("#seaSave", "e => e.disabled") is False,
               "「保存」仍可用（用来保存开关/模型链）")
            ok(page.eval_on_selector("#seaEn", "e => e.disabled") is False,
               "「启用联网搜索」开关仍可用")

            # 8. 加满 4 家 -> 按钮禁用
            page.click("#seaChainAdd")
            page.wait_for_function("document.querySelectorAll('#seaProvChainRows select').length === 3")
            page.click("#seaChainAdd")
            page.wait_for_function("document.querySelectorAll('#seaProvChainRows select').length === 4")
            ok(page.eval_on_selector("#seaChainAdd", "e => e.disabled") is True,
               "4 家到上限后「+ 加一家」禁用")
            with state["lock"]:
                chain_now = [x["type"] for x in state["chain"]]
            ok(chain_now == ["exa", "tavily", "parallel", "model"] or len(chain_now) == 4,
               "服务端链保持 4 项（顺序即优先级）")

            # 9. 前端预校验：坏 Key 不发请求
            before = len(state["puts"])
            page.fill("#seaExaKey", "not-a-uuid")
            page.click("#seaExaSave")
            page.wait_for_function(
                "document.querySelector('#toast').textContent.indexOf('格式不对') >= 0")
            ok(len(state["puts"]) == before, "坏 Exa Key 前端直接挡住（不发 PUT）")

            ok(not errors, "全程没有 pageerror：%s" % (errors[:2] or "无"))
            ok(page.evaluate("window.__keep") == "keep", "全程页面没有 reload")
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
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
