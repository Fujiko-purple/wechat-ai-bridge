# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from fastapi.testclient import TestClient

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
from web_bundle import web_js_text, web_css_text, web_js_files, node_check_all  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

import admin.webapp as _webapp                               # noqa: E402
import admin.routers.ai as _ai_router                        # noqa: E402

RESULTS = {"pass": 0, "fail": 0}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


class FakeStore:
    """/api/ai/failover 会读 kv（今天切换次数/上次切换）；测试给空值即可。"""

    def kv_get(self, key, default=""):
        return default


class FakeResp:
    status_code = 200
    text = ""

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _install_fake_httpx(remote):
    """remote: {url: [model_id, ...]}；返回 restore()。"""
    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, headers=None):
            if url not in remote:
                return FakeResp({"data": []})
            return FakeResp({"data": [{"id": x} for x in remote[url]]})

    old = _ai_router.httpx.Client
    _ai_router.httpx.Client = FakeClient

    def restore():
        _ai_router.httpx.Client = old

    return restore


def _make_app(tmp, settings, catalog):
    cfg = {
        "web": {
            "host": "127.0.0.1", "port": 8787,
            "stickers_dir": str(Path(tmp) / "stickers_empty"),
            "ai_settings_file": str(settings),
            "ai_models_catalog_file": str(catalog),
        },
        "bot": {"name": "测试机器人", "groups": []},
        "ai": {},
        "accounts": {"registry_path": str(Path(tmp) / "accounts.json")},
    }
    old_seed = _webapp._seed_persona
    _webapp._seed_persona = lambda *a, **k: None
    try:
        app = _webapp.create_app(FakeStore(), None, cfg)
    finally:
        _webapp._seed_persona = old_seed
    return app, TestClient(app, base_url="http://127.0.0.1")


def _ids(rows):
    return [x.get("id") for x in (rows or [])]


def _settings_payload(p1_models, p2_models, active_provider="p1", active_model="m1"):
    return {
        "providers": [
            {"id": "p1", "name": "一号家", "base_url": "https://p1.test/v1",
             "api_key": "sk-p1-1234", "protocol": "openai-completions",
             "enabled": True, "models": [{"id": x} for x in p1_models]},
            {"id": "p2", "name": "二号家", "base_url": "https://p2.test/v1",
             "api_key": "sk-p2-1234", "protocol": "openai-completions",
             "enabled": True, "models": [{"id": x} for x in p2_models]},
        ],
        "active_provider": active_provider,
        "active_model": active_model,
    }


def _read_settings(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write_settings(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_chain(path, chain):
    data = _read_settings(path)
    data["failover"] = {"chain": chain}
    _write_settings(path, data)


def _write_catalog(path, entries):
    path.write_text(json.dumps({"version": 1, "providers": entries},
                               ensure_ascii=False, indent=2), encoding="utf-8")


def browser_checks():

    print("\n9) 浏览器：真实 app.js 渲染下拉/标红 + 启用弹窗保存后联动")
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:                                # noqa: BLE001
        print("  [SKIP] playwright 不可用，跳过浏览器验收：%s" % exc)
        return

    web = BASE / "admin" / "web"
    state = {
        "lock": threading.Lock(),
        "settings": {
            "providers": [
                {"id": "p1", "name": "一号家", "base_url": "https://p1.test/v1",
                 "api_key": "sk-p1-1234", "enabled": True,
                 "models": [{"id": "m1"}, {"id": "m2"}]},
                {"id": "p2", "name": "二号家", "base_url": "https://p2.test/v1",
                 "api_key": "sk-p2-1234", "enabled": True,
                 "models": [{"id": "m3"}, {"id": "m4"}]},
            ],
            "active_provider": "p1", "active_model": "m2",
            "reasoning_effort": "", "temperature": 0.9, "max_tokens": 300,
            "image_temperature": 0.2, "image_max_tokens": 800,
        },
        "catalog": {
            "p1": {"base_url": "https://p1.test/v1", "ts": 1, "models": ["m1", "m3"]},
            "p2": {"base_url": "https://p2.test/v1", "ts": 1, "models": ["m4"]},
        },
        # 第 1 行主家显示 active（m2 已失效）；第 2 行 p2/m3 已失效；第 3 行 p2/m4 正常
        "chain": [{"provider": "p1", "model": "m1"},
                  {"provider": "p2", "model": "m3"},
                  {"provider": "p2", "model": "m4"}],
    }

    def _base_eq(a, b):
        return (a or "").strip().rstrip("/") == (b or "").strip().rstrip("/")

    def split_models(p):
        rec = state["catalog"].get(p.get("id")) or {}
        ids = set(rec.get("models") or [])
        known = bool(ids) and _base_eq(rec.get("base_url"), p.get("base_url"))
        usable, missing = [], []
        for m in (p.get("models") or []):
            if not known or m.get("id") in ids:
                usable.append(dict(m, available=True))
            else:
                missing.append(dict(m, available=False,
                                    missing_reason="已从厂商模型列表消失"))
        return known, usable, missing

    def derive_settings():
        out = json.loads(json.dumps(state["settings"]))
        for p in out["providers"]:
            known, usable, missing = split_models(p)
            p["usable_models"] = usable
            p["missing_models"] = missing
            p["model_count"] = len(p.get("models") or [])
            p["enabled_model_count"] = len(p.get("models") or [])
            p["usable_model_count"] = len(usable)
            p["missing_model_count"] = len(missing)
            p["catalog_known"] = known
            p["catalog_count"] = len(state["catalog"].get(p["id"], {}).get("models") or [])
            p["catalog_fetched_at"] = 1
            p["catalog_age_sec"] = 1
            p["api_key_configured"] = True
            p["api_key_masked"] = "****1234"
            p["protocol"] = "openai-completions"
            p["capabilities"] = {"vision": False, "tool_calls": False, "reasoning": False}
        out["reasoning_efforts"] = ["", "low", "medium", "high", "max"]
        out["aux"] = {}
        out["aux_resolved"] = {}
        out["aux_effective_defaults"] = {}
        out["search"] = {"enabled": True, "provider": "", "model": "", "chain": [],
                         "options": [], "timeout": 45}
        out["ttfb_timeout"] = 0
        out["ttfb_timeout_effective"] = 15
        out["settings_file"] = "browser-test"
        out["settings_file_exists"] = True
        out["provider"] = out["providers"][0] if out["providers"] else {}
        out["models"] = out["provider"].get("models", [])
        return out

    def derive_failover():
        s = derive_settings()
        provs = [p for p in s["providers"] if p.get("enabled", True)]
        by = {p["id"]: p for p in provs}
        act = by.get(s.get("active_provider")) or (provs[0] if provs else {})

        def state_of(p, mid):
            mid = str(mid or "")
            if not mid:
                return False, ""
            raw = {m.get("id") for m in (p.get("models") or [])}
            if mid not in raw:
                return True, "不在该服务商的已启用列表里"
            if p.get("catalog_known"):
                valid = {m.get("id") for m in (p.get("usable_models") or [])}
                if mid not in valid:
                    return True, "已从厂商模型列表消失"
            return False, ""

        chain = []
        for it in state["chain"]:
            p = by.get(it.get("provider"))
            if not p:
                continue
            bad, why = state_of(p, it.get("model"))
            chain.append({"provider": p["id"], "model": it.get("model"),
                          "name": p.get("name") or p["id"],
                          "model_missing": bool(bad), "missing_reason": why})
        act_bad, act_why = state_of(act, s.get("active_model"))
        return {"explicit": True, "chain": chain, "active": act.get("id", ""),
                "active_model": s.get("active_model") or "",
                "active_model_missing": act_bad,
                "active_model_missing_reason": act_why,
                "today_count": "0", "last": "",
                "providers": [{"id": p["id"], "name": p.get("name") or p["id"],
                               "catalog_known": p.get("catalog_known"),
                               "catalog_count": p.get("catalog_count"),
                               "catalog_fetched_at": 1, "catalog_age_sec": 1,
                               "model_count": p.get("usable_model_count"),
                               "missing_count": p.get("missing_model_count"),
                               "models": [dict(m, available=True)
                                          for m in (p.get("usable_models") or [])],
                               "missing_models": [dict(m, available=False)
                                                  for m in (p.get("missing_models") or [])]}
                              for p in provs]}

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

        def do_GET(self):
            p = self._path()
            if p == "/":
                return self._raw(web / "index.html", "text/html; charset=utf-8")
            if p.startswith("/js/") or p.startswith("/css/"):
                _fp = web / p.lstrip("/")
                return self._raw(_fp, ("application/javascript; charset=utf-8"
                                       if _fp.suffix == ".js" else "text/css; charset=utf-8"))
            if p == "/api/status":
                return self._send(status_payload(self.server.server_port))
            if p == "/api/accounts":
                return self._send({"selected": "a1", "logged_in": True,
                                   "accounts": [{"id": "a1", "display_name": "助手乙",
                                                 "subject_id": "wxid_a", "state": "ready",
                                                 "can_send": True, "can_read": True,
                                                 "error_code": "", "groups_count": 0,
                                                 "avatar": ""}]})
            if p == "/api/groups":
                return self._send({"items": []})
            if p == "/api/asset_version":
                return self._send({"v": "model-dropdown-test"})
            if p == "/api/ai/settings":
                with state["lock"]:
                    return self._send(derive_settings())
            if p == "/api/ai/failover":
                with state["lock"]:
                    return self._send(derive_failover())
            if p == "/api/ai/models":
                with state["lock"]:
                    s = derive_settings()
                    return self._send({"ok": True, "providers": s["providers"],
                                       "active_provider": s.get("active_provider"),
                                       "active_model": s.get("active_model"),
                                       "active_model_missing": derive_failover().get("active_model_missing")})
            if p == "/api/heartbeat":
                return self._send({"watchdog": {"armed": False, "beats": 0, "timeout": 15,
                                                "grace": 10, "idle_sec": 0, "pending": False}})
            return self._send({})

        def do_POST(self):
            p = self._path()
            body = self._body()
            if p.endswith("/fetch-models"):
                pid = p.split("/")[-2]
                with state["lock"]:
                    rec = state["catalog"].get(pid) or {}
                    prov = next((x for x in state["settings"]["providers"]
                                 if x["id"] == pid), {})
                    have = {m.get("id") for m in (prov.get("models") or [])}
                    mids = list(rec.get("models") or [])
                    models = [{"id": m, "name": m, "added": m in have} for m in mids]
                    return self._send({"ok": True, "provider_id": pid,
                                       "url": (prov.get("base_url") or "") + "/models",
                                       "count": len(models),
                                       "added_count": sum(1 for m in models if m["added"]),
                                       "cached": False, "age_sec": 0, "ttl_sec": 600,
                                       "catalog_saved": True, "models": models})
            return self._send({"ok": True})

        def do_PUT(self):
            p = self._path()
            body = self._body()
            with state["lock"]:
                if p == "/api/ai/settings":
                    if body.get("active_provider"):
                        state["settings"]["active_provider"] = body["active_provider"]
                    if body.get("active_model"):
                        state["settings"]["active_model"] = body["active_model"]
                    return self._send(derive_settings())
                if p.startswith("/api/ai/providers/"):
                    pid = p.rsplit("/", 1)[-1]
                    prov = next((x for x in state["settings"]["providers"]
                                 if x["id"] == pid), None)
                    if prov is not None and isinstance(body.get("models"), list):
                        prov["models"] = [{"id": m.get("id"),
                                           "name": m.get("name") or m.get("id")}
                                          for m in body["models"] if m.get("id")]
                    return self._send({"ok": True, "settings": derive_settings()})
                if p == "/api/ai/failover":
                    state["chain"] = [x for x in (body.get("chain") or [])
                                      if isinstance(x, dict)]
                    return self._send({"ok": True, "view": derive_failover()})
            return self._send({"ok": True})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % srv.server_port
    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(headless=True)
            except Exception as exc:                        # noqa: BLE001
                print("  [SKIP] chromium 启动失败，跳过浏览器验收：%s" % exc)
                return
            page = browser.new_page()
            page.add_init_script("window.__keep = 'keep';")
            page.goto(base + "/#models", wait_until="domcontentloaded")
            page.wait_for_selector("#foBody .fo-row[data-forow2]")
            page.wait_for_function(
                "document.querySelectorAll('#foBody .fo-row[data-forow2]').length >= 3")

            rows = page.eval_on_selector_all("#foBody .fo-row[data-forow2]", """
              els => els.map(function (e) {
                var s = e.querySelector('select[data-fosel]');
                return {
                  cls: e.className,
                  missing: e.getAttribute('data-missing'),
                  badge: e.querySelector('[data-fobad]') ? e.querySelector('[data-fobad]').textContent : '',
                  opts: s ? Array.from(s.options).map(function (o) {
                    return { v: o.value, t: o.textContent, sel: o.selected }; }) : []
                };
              })
            """)
            ok(len(rows) == 3, "浏览器渲染 3 行（主家 + 2 个备用）")
            ok(rows[0]["missing"] == "1" and "is-missing" in rows[0]["cls"],
               "(c) 主家行引用失效 m2 -> 整行标红")
            ok("模型已不存在" in rows[0]["badge"], "(c) 主家行显示「模型已不存在」徽标")
            v0 = [o["v"] for o in rows[0]["opts"]]
            ok("m1" in v0, "(a) 主家下拉含可用 m1")
            ok("m2" not in [o["v"] for o in rows[0]["opts"] if "模型已不存在" not in o["t"]],
               "(b) m2 只以「已失效」占位项出现，不在正常下拉选项里")
            ok(any(o["sel"] and "模型已不存在" in o["t"] for o in rows[0]["opts"]),
               "(c) 失效值被 selected（浏览器不会偷偷选第一个）")

            ok(rows[1]["missing"] == "1" and "模型已不存在" in rows[1]["badge"],
               "(c) 备用行 p2/m3 失效 -> 标红")
            v1 = [o["v"] for o in rows[1]["opts"]]
            ok("m4" in v1 and "m3" not in [o["v"] for o in rows[1]["opts"]
                                           if "模型已不存在" not in o["t"]],
               "(b) 备用行正常选项只有 m4，m3 只作失效占位")
            ok(rows[2]["missing"] is None and not rows[2]["badge"],
               "正常行（p2/m4）不标红")
            ok([o["v"] for o in rows[2]["opts"]] == ["m4"],
               "(a) 正常行下拉只含已启用且可用的 m4")

            # 改选失效行 -> 标红立刻消失（不用保存也能看见反馈）
            page.select_option("#foBody .fo-row[data-forow2='1'] select[data-fosel]", "m4")
            page.wait_for_function(
                "!document.querySelectorAll('#foBody .fo-row[data-forow2]')[1].classList.contains('is-missing')")
            ok(True, "(c) 失效行改选可用模型后，标红立即消失")

            # 启用弹窗：提示已下架 + 保存后下拉立即出现新模型，且页面不刷新
            page.click("#aiFetch")
            page.wait_for_selector("#aiPickModal.show")
            page.wait_for_function(
                "document.querySelector('#aiPickHint').textContent.indexOf('已不在厂商清单') >= 0")
            ok(True, "启用弹窗提示「N 个已不在厂商清单」（会被移除）")
            page.check("[data-pick='m3']")
            page.click("#aiPickAdd")
            page.wait_for_function(
                "Array.from(document.querySelectorAll('#foBody select[data-fomain] option'))"
                ".some(function (o) { return o.value === 'm3'; })")
            ok(True, "(d) 保存启用列表后主表格下拉立即出现 m3（无需刷新页面）")
            ok(page.evaluate("window.__keep") == "keep", "联动过程中页面没有 reload")
            main_missing = page.eval_on_selector(
                "#foBody .fo-row[data-forow2='0']", "e => e.classList.contains('is-missing')")
            ok(main_missing is False, "失效主模型被切到可用模型后，主家行取消标红")
            card_text = page.inner_text("#aiProviderList")
            ok("1 个已下架" in card_text or "已下架" in card_text,
               "服务商卡片显示已下架模型数量")

            # 重新拉取 -> 远端目录变化 -> 下拉立即同步（不用保存勾选）
            with state["lock"]:
                state["catalog"]["p1"]["models"] = ["m1"]
            page.click("#aiFetch")
            page.wait_for_selector("#aiPickModal.show")
            page.wait_for_function(
                "Array.from(document.querySelectorAll('#foBody select[data-fomain] option'))"
                ".every(function (o) { return o.value !== 'm3'; })")
            ok(True, "(d) 重新拉取后主表格下拉立即去掉厂商已删的 m3（无需保存/刷新）")
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def main():
    old_root = os.environ.get("WXBOT_DATA_ROOT")
    tmp = tempfile.mkdtemp(prefix="wxb-model-dropdown-")
    os.environ["WXBOT_DATA_ROOT"] = str(Path(tmp) / "data")
    settings = Path(tmp) / "ai_settings.json"
    catalog = Path(tmp) / "ai_models_catalog.json"
    restore = None
    try:
        app, client = _make_app(tmp, settings, catalog)

        # ============ 1. 没拉过远端目录：不误判失效 ============
        print("\n1) 没拉过厂商目录时：已启用模型全部可显示（宁可多显示，不误删）")
        r = client.put("/api/ai/settings", json=_settings_payload(
            ["m1", "m2"], ["m3", "m4"], active_model="m1"))
        ok(r.status_code == 200, "PUT /api/ai/settings 200")
        d = client.get("/api/ai/settings").json()
        p1 = [x for x in d["providers"] if x["id"] == "p1"][0]
        ok(_ids(p1["usable_models"]) == ["m1", "m2"], "catalog 未知时 usable_models = 原始启用列表")
        ok(p1["missing_models"] == [], "catalog 未知时 missing_models 为空（不误判）")
        ok(p1["catalog_known"] is False, "catalog_known=false")
        d = client.get("/api/ai/models").json()
        p1 = [x for x in d["providers"] if x["id"] == "p1"][0]
        ok(_ids(p1["models"]) == ["m1", "m2"], "/api/ai/models 同口径（全显示）")
        ok(d["active_model_missing"] is False, "当前模型未误判失效")

        # 🔴 2026-12-06（用户）：**本地不再写死输出上限** —— 0 = 自动（跟随厂商；
        #    厂商没声明就不发该参数）。这里锁住"0 不被夹成 1"和"能填到 32000 以上"。
        ok(client.put("/api/ai/settings", json={"max_tokens": 0}).status_code == 200,
           "PUT max_tokens=0（自动）200")
        ok(client.get("/api/ai/settings").json()["max_tokens"] == 0,
           "max_tokens=0 落盘仍是 0（不会被夹成 1 个 token）")
        ok(client.put("/api/ai/settings", json={"max_tokens": 200000}).status_code == 200,
           "PUT max_tokens=200000 200")
        ok(client.get("/api/ai/settings").json()["max_tokens"] == 200000,
           "本地能填到 32000 以上（不再替厂商拍上限）")
        client.put("/api/ai/settings", json={"image_max_tokens": 999999})
        ok(client.get("/api/ai/settings").json()["image_max_tokens"] == 32000,
           "看图预算仍卡 32000（那是看图专用小预算，不是思考上限）")
        client.put("/api/ai/settings", json={"max_tokens": 0})   # 还原成自动，别影响后面用例

        # ============ 2. 重新拉取 -> 落盘远端目录 ============
        print("\n2) 从厂商拉取：成功结果落盘为唯一判定依据")
        remote = {
            "https://p1.test/v1/models": ["m1", "m3"],
            "https://p2.test/v1/models": ["m4"],
        }
        restore = _install_fake_httpx(remote)
        r = client.post("/api/ai/providers/p1/fetch-models", json={"force": True})
        ok(r.status_code == 200 and r.json().get("ok") is True, "p1 拉取成功")
        ok(r.json().get("catalog_saved") is True, "fetch 响应 catalog_saved=true")
        r = client.post("/api/ai/providers/p2/fetch-models", json={"force": True})
        ok(r.status_code == 200 and r.json().get("ok") is True, "p2 拉取成功")
        ok(catalog.is_file(), "ai_models_catalog.json 已落盘")
        cat = json.loads(catalog.read_text(encoding="utf-8"))
        ok(_ids([{"id": x} for x in cat["providers"]["p1"]["models"]]) == ["m1", "m3"],
           "落盘的是厂商真实返回（p1: m1,m3）")
        ok(cat["providers"]["p2"]["models"] == ["m4"], "落盘的是厂商真实返回（p2: m4）")
        ok("api_key" not in json.dumps(cat), "目录文件不存 api_key")

        # ============ 3. (a)+(b) 下拉只含启用且仍存在的模型 ============
        print("\n3) (a)(b) 下拉 = 已启用 ∩ 厂商仍返回；已下架进 missing_models")
        d = client.get("/api/ai/models").json()
        p1 = [x for x in d["providers"] if x["id"] == "p1"][0]
        p2 = [x for x in d["providers"] if x["id"] == "p2"][0]
        ok(_ids(p1["models"]) == ["m1"], "p1 下拉只剩 m1（m2 已被厂商删掉）")
        ok(_ids(p1["missing_models"]) == ["m2"], "p1 missing_models = [m2]")
        ok(_ids(p2["models"]) == ["m4"], "p2 下拉只剩 m4（m3 已被厂商删掉）")
        ok(_ids(p2["missing_models"]) == ["m3"], "p2 missing_models = [m3]")
        ok(p1["catalog_known"] is True and p1["catalog_count"] == 2,
           "p1 catalog_known=true / catalog_count=2")
        fo = client.get("/api/ai/failover").json()
        fp1 = [x for x in fo["providers"] if x["id"] == "p1"][0]
        fp2 = [x for x in fo["providers"] if x["id"] == "p2"][0]
        ok(_ids(fp1["models"]) == ["m1"], "(a) /failover 下拉 p1 只含启用且可用的 m1")
        ok(_ids(fp2["models"]) == ["m4"], "(a) /failover 下拉 p2 只含启用且可用的 m4")
        ok("m2" not in _ids(fp1["models"]), "(b) 已下架的 m2 不出现在下拉")
        ok("m3" not in _ids(fp2["models"]), "(b) 已下架的 m3 不出现在下拉")
        ok(_ids(fp1["missing_models"]) == ["m2"], "(b) m2 在 missing_models 里（前端可标红）")
        ok(fo["active_model_missing"] is False, "当前模型 m1 仍可用 -> 不标红")
        ss = client.get("/api/search/settings").json()
        sp1 = [x for x in ss["providers"] if x["id"] == "p1"][0]
        ok("m1" in sp1["models"] and "m2" not in sp1["models"],
           "(a) 联网搜索的模型下拉同口径：只含可用 m1，不含已下架 m2")
        ok(not any(c.get("model_missing") for c in fo["chain"]), "默认链没有失效行")

        # 显式链必须原样返回：用户删掉的已启用服务商不能被默认规则补回来。
        _write_chain(settings, [{"provider": "p1", "model": "m1"}])
        fo = client.get("/api/ai/failover").json()
        ok(len(fo["chain"]) == 1,
           "显式链只返回用户保存的行，不自动补回其它已启用服务商")

        # ============ 4. (c) 行引用失效模型 -> 标红字段 ============
        print("\n4) (c) 链里引用失效模型：model_missing=true，不静默回落")
        _write_chain(settings, [
            {"provider": "p1", "model": "m1"},
            {"provider": "p2", "model": "m3"},
        ])
        fo = client.get("/api/ai/failover").json()
        ok(len(fo["chain"]) == 2, "链读到 2 行（失效行没被吞掉）")
        bad = fo["chain"][1]
        ok(bad["provider"] == "p2" and bad["model"] == "m3", "失效行原样保留：p2/m3")
        ok(bad.get("model_missing") is True, "失效行 model_missing=true（前端据此标红）")
        ok("厂商" in (bad.get("missing_reason") or ""), "原因写明「已从厂商模型列表消失」")
        ok(fo["chain"][0].get("model_missing") is False, "正常行不被误标")

        r = client.put("/api/ai/failover", json={"chain": [
            {"provider": "p1", "model": "m1"},
            {"provider": "p2", "model": "m3"},
        ]})
        ok(r.status_code == 400, "保存含失效模型的链 -> 400（不许静默存进去导致 404）")
        ok("m3" in r.text and "改选或移除" in r.text, "400 文案指明 m3 且提示改选/移除")
        r = client.put("/api/ai/failover", json={"chain": [
            {"provider": "p1", "model": "m1"},
            {"provider": "p2", "model": "m4"},
        ]})
        ok(r.status_code == 200, "改成可用模型后保存 200")
        fo = client.get("/api/ai/failover").json()
        ok(not any(c.get("model_missing") for c in fo["chain"]), "修好后不再标红")

        # ============ 5. 当前模型失效 ============
        print("\n5) 当前模型失效：active_model_missing=true（主家行同样标红）")
        _write_chain(settings, [])          # 清掉显式链，回到 active 打头的默认链
        r = client.put("/api/ai/settings", json={"active_model": "m2"})
        ok(r.status_code == 200, "允许保存（先让用户看见问题，再引导改选）")
        d = client.get("/api/ai/models").json()
        ok(d["active_model"] == "m2" and d["active_model_missing"] is True,
           "/api/ai/models active_model_missing=true")
        ok("厂商" in d["active_model_missing_reason"], "当前模型失效原因写明厂商清单")
        fo = client.get("/api/ai/failover").json()
        ok(fo["active_model"] == "m2" and fo["active_model_missing"] is True,
           "/api/ai/failover active_model_missing=true")
        ok(fo["chain"] and fo["chain"][0].get("model_missing") is True,
           "默认链首行（主家）model_missing=true")

        # ============ 6. (d) 保存启用列表 -> 下一次 GET 立即联动 ============
        print("\n6) (d) 保存启用列表后，下拉数据立即联动（无需重启/刷新页面）")
        r = client.put("/api/ai/providers/p1", json={"models": [{"id": "m1"}]})
        ok(r.status_code == 200, "PUT 服务商启用列表 200")
        fo = client.get("/api/ai/failover").json()
        fp1 = [x for x in fo["providers"] if x["id"] == "p1"][0]
        ok(_ids(fp1["models"]) == ["m1"], "保存后 /failover 立刻只含 m1")
        d = client.get("/api/ai/models").json()
        p1 = [x for x in d["providers"] if x["id"] == "p1"][0]
        ok(_ids(p1["models"]) == ["m1"], "保存后 /api/ai/models 立刻只含 m1")
        r = client.put("/api/ai/providers/p1", json={"models": [{"id": "m1"}, {"id": "m3"}]})
        fo = client.get("/api/ai/failover").json()
        fp1 = [x for x in fo["providers"] if x["id"] == "p1"][0]
        ok(_ids(fp1["models"]) == ["m1", "m3"], "重新勾选 m3 后下拉立刻出现 m3")

        # ============ 7. 端点改了：不拿旧目录误杀 ============
        print("\n7) 服务商换了 base_url：旧目录不用于新端点（避免误判全失效）")
        data = _read_settings(settings)
        for p in data["providers"]:
            if p["id"] == "p1":
                p["base_url"] = "https://another.test/v1"
        _write_settings(settings, data)
        d = client.get("/api/ai/models").json()
        p1 = [x for x in d["providers"] if x["id"] == "p1"][0]
        ok(p1["catalog_known"] is False, "端点变了 -> catalog_known=false")
        ok(set(_ids(p1["models"])) == {"m1", "m3"}, "旧目录不参与过滤（模型仍显示）")

        # ============ 8. 前端静态契约 ============
        print("\n8) 前端静态契约：失效提示 / 唯一数据源字段 / 语法")
        js = web_js_text(BASE / "admin" / "web")
        css = web_css_text(BASE / "admin" / "web")
        ok("模型已不存在" in js, "app.js 有「模型已不存在」提示")
        ok("active_model_missing" in js, "app.js 使用后端 active_model_missing")
        ok("missing_models" in js or "model_missing" in js, "app.js 使用后端缺失模型字段")
        ok("usable_models" in js, "辅助任务下拉用后端 usable_models（不自己拼缓存）")
        ok("is-missing" in js and ".fo-row.is-missing" in css, "失效行有标红样式钩子")
        ok("data-fobad" in js, "失效徽标有可断言钩子")
        ok("pickerOutside" in js and "已不在厂商清单" in js,
           "启用弹窗会识别并移除已下架旧模型")
        ok("loadFailover" in js and "DATA_SOURCES" in js,
           "模型 tab 的写后刷新走 loadFailover（保存启用列表后下拉联动）")
        _st, _bad = node_check_all(BASE / "admin" / "web")
        if _st is None:
            ok(True, "node 不可用，跳过 --check（静态契约已检查）")
        else:
            ok(_st, "node --check 全部 %d 个 js 通过" % len(web_js_files(BASE / "admin" / "web")))

        browser_checks()

    finally:
        if restore:
            restore()
        if old_root is None:
            os.environ.pop("WXBOT_DATA_ROOT", None)
        else:
            os.environ["WXBOT_DATA_ROOT"] = old_root

    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败"
              % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
