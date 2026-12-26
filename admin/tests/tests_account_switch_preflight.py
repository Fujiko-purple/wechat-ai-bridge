# -*- coding: utf-8 -*-

import asyncio
import json
import os
import sys
import tempfile
import time
import types
from pathlib import Path

from fastapi.testclient import TestClient

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import importlib
_switch_mod = importlib.import_module("access.switch")
import admin.webapp as _webapp
import app.account_runtime as _art
from access import SwitchRejected, SwitchUnconfirmed
from accounts import Registry

RESULTS = {"pass": 0, "fail": 0}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def _write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _registry_data(src_brother, src_qiu):
    return {
        "schema": "accounts.v1",
        "selected": "brother",
        "accounts": {
            "brother": {
                "subject_id": "wxid_brother", "display_name": "账号甲", "state": "ready",
                "handle_generation": 1, "enabled": True,
                "groups": [{"id": "g1"}],
                "sources": [{"id": "s-b", "role": "session", "location": src_brother}],
                "secrets": [],
            },
            "qiu": {
                "subject_id": "wxid_qiu", "display_name": "助手乙", "state": "ready",
                "handle_generation": 1, "enabled": True,
                "groups": [{"id": "g1"}],
                "sources": [{"id": "s-q", "role": "session", "location": src_qiu}],
                "secrets": [],
            },
        },
    }


def _alpha_row(subject, *, selected=False, handle="inactive", state="ready",
               display=None):
    return {
        "id": "uuid-" + subject, "subject_id": subject + "_e407",
        "subject_key": subject, "display_name": display or subject,
        "state": state, "handle_state": handle, "selected": selected,
        "enabled": True, "usable": True, "ready": state == "ready",
        "last_error_code": "", "handle_error_code": "",
    }


def _alpha_snapshot(selected="brother"):
    brother = _alpha_row("wxid_brother", selected=selected == "brother",
                         handle="open" if selected == "brother" else "inactive",
                         display="账号甲")
    qiu = _alpha_row("wxid_qiu", selected=selected == "qiu",
                     handle="open" if selected == "qiu" else "inactive",
                     display="助手乙")
    rows = [brother, qiu]
    selected_row = next(r for r in rows if r["selected"])
    return {
        "ok": True, "error": "", "error_code": "",
        "accounts": rows, "count": 2,
        "selected_account_id": selected_row["id"], "selected": selected_row,
        "by_wxid": {r["subject_key"]: r for r in rows},
        "fetched_at": time.time(), "cached": False,
    }


def _make_env(tmp):
    tmp = Path(tmp)
    up = tmp / "userprofile"
    login = up / "xwechat_files" / "all_users" / "login" / "wxid_brother"
    login.mkdir(parents=True, exist_ok=True)
    (login / "key_info.db").write_bytes(b"fake")
    (tmp / "db_b").mkdir()
    (tmp / "db_q").mkdir()
    registry = tmp / "data" / "accounts.json"
    _write_json(registry, _registry_data(str(tmp / "db_b"), str(tmp / "db_q")))
    return {"tmp": tmp, "userprofile": up, "registry": registry}


def _make_app(env):
    cfg = {
        "web": {"host": "127.0.0.1", "port": 8787,
                "stickers_dir": str(env["tmp"] / "stickers_empty")},
        "bot": {"name": "测试机器人", "groups": []},
        "ai": {},
        "accounts": {"registry_path": str(env["registry"])},
    }
    old_seed = _webapp._seed_persona
    _webapp._seed_persona = lambda *a, **k: None
    try:
        app = _webapp.create_app(None, None, cfg)
    finally:
        _webapp._seed_persona = old_seed
    app.state.account_switch_stops = []
    return app


def _rows(data):
    return {a["id"]: a for a in data.get("accounts") or []}


def main():
    old_profile = os.environ.get("USERPROFILE")
    old_bot_mod = sys.modules.get("app.bot")
    tmp = tempfile.mkdtemp(prefix="wxb-acct-preflight-")
    try:
        env = _make_env(tmp)
        os.environ["USERPROFILE"] = str(env["userprofile"])
        sys.modules.pop("app.bot", None)
        app = _make_app(env)
        client = TestClient(app, base_url="http://127.0.0.1")
        registry = env["registry"]


        print("\n1) GET /api/accounts：Alpha 选中账号甲，助手乙的只读原因是 alpha_not_selected")
        app.state.alpha_accounts_probe = lambda cfg: _alpha_snapshot("brother")
        data = client.get("/api/accounts").json()
        rows = _rows(data)
        b, q = rows["brother"], rows["qiu"]
        ok(b["state"] == "ready" and b["can_read"] and b["can_send"]
           and b["read_only"] is False, "账号甲 ready / 可读可发 / 非只读")
        ok(q["state"] == "locked" and q["can_read"] is False and q["can_send"] is False,
           "助手乙 locked / 不可读 / 不可发")
        ok(q["readonly_reason"] == "alpha_not_selected",
           "助手乙 readonly_reason=alpha_not_selected（不是 not_logged_in）")
        ok("Alpha 当前选中的是" in q["readonly_text"],
           "readonly_text 说明 Alpha 选中的是别的号")
        ok(data["alpha"]["configured"] is True and data["alpha"]["ok"] is True
           and data["alpha"]["selected_display_name"] == "账号甲",
           "顶层 alpha 快照：configured/ok/selected_display_name")
        ok(data["switch"]["busy"] is False, "顶层 switch.busy=false")

        # ============ 2. 目标不可读 -> 409，不 stop ============
        print("\n2) POST switch 助手乙（Alpha 未选中）-> 409 target_not_readable，不 stop")
        calls = []
        app.state.account_switch_stops = [lambda: calls.append("stop")]
        res = client.post("/api/account/switch", json={"account": "qiu"})
        body = res.json()
        ok(res.status_code == 409 and body.get("code") == "target_not_readable",
           "HTTP 409 + code=target_not_readable")
        ok(body.get("readonly_reason") == "alpha_not_selected"
           and body.get("can_read") is False, "响应带 readonly_reason / can_read=false")
        ok(calls == [], "预检拒绝时 stop 一次都没调")
        ok(_read_json(registry)["selected"] == "brother", "selected 没动")

        # ============ 3. 可读可发 -> 200 + readback ============
        print("\n3) POST switch 账号甲 -> 200 + readback + busy 释放")
        calls = []
        app.state.account_switch_stops = [lambda: calls.append("stop")]
        res = client.post("/api/account/switch", json={"account": "brother"})
        body = res.json()
        ok(res.status_code == 200 and body.get("ok") is True, "HTTP 200 ok=true")
        ok(body.get("hot_switched") is False and body.get("need_restart") is True,
           "软重启语义：hot_switched=false / need_restart=true")
        ok(body.get("read_only") is False and body.get("can_read") is True
           and body.get("can_send") is True, "响应带预检字段：非只读/可读可发")
        ok(body.get("readback", {}).get("ok") is True
           and body["readback"]["selected"] == "brother",
           "readback.ok=true + selected=brother")
        ok(calls == ["stop"], "stop 执行一次")
        ok(_read_json(registry)["selected"] == "brother", "selected 落盘 brother")
        ok(app.state.account_switch_busy is None, "busy 已释放")

        # ============ 4. 可读不可发 -> 允许切（只读） ============
        print("\n4) Alpha 选中助手乙、微信登录账号甲：允许切助手乙（只读）")
        _write_json(registry, _registry_data(str(env["tmp"] / "db_b"),
                                             str(env["tmp"] / "db_q")))
        app.state.alpha_accounts_probe = lambda cfg: _alpha_snapshot("qiu")
        data = client.get("/api/accounts").json()
        q = _rows(data)["qiu"]
        ok(q["can_read"] is True and q["can_send"] is False
           and q["readonly_reason"] == "wechat_logged_in_as_other",
           "助手乙可读不可发 / wechat_logged_in_as_other")
        calls = []
        app.state.account_switch_stops = [lambda: calls.append("stop")]
        res = client.post("/api/account/switch", json={"account": "qiu"})
        body = res.json()
        ok(res.status_code == 200 and body.get("ok") is True, "只读目标仍允许切换")
        ok(body.get("read_only") is True
           and body.get("readonly_reason") == "wechat_logged_in_as_other",
           "成功响应如实带 read_only / readonly_reason")
        ok(bool(body.get("warnings")), "成功响应带 warnings（提示只读）")
        ok(_read_json(registry)["selected"] == "qiu", "selected 落盘 qiu")

        # ============ 5. busy -> 409 ============
        print("\n5) 后端 busy -> 409 switch_busy（不 stop、不 select）")
        _write_json(registry, _registry_data(str(env["tmp"] / "db_b"),
                                             str(env["tmp"] / "db_q")))
        app.state.account_switch_busy = {"token": "manual", "account": "qiu",
                                         "started_at": time.time()}
        calls = []
        app.state.account_switch_stops = [lambda: calls.append("stop")]
        try:
            res = client.post("/api/account/switch", json={"account": "brother"})
        finally:
            app.state.account_switch_busy = None
        body = res.json()
        ok(res.status_code == 409 and body.get("code") == "switch_busy",
           "HTTP 409 + code=switch_busy")
        ok(body.get("busy") is True and body.get("busy_for_sec") is not None,
           "响应带 busy/busy_for_sec")
        ok(calls == [] and _read_json(registry)["selected"] == "brother",
           "busy 时 stop 没调、selected 没动")

        # ============ 6. 回读失败 -> 回滚 ============
        print("\n6) 回读失败 -> 500 switch_unconfirmed + 注册表回滚")
        _write_json(registry, _registry_data(str(env["tmp"] / "db_b"),
                                             str(env["tmp"] / "db_q")))
        app.state.alpha_accounts_probe = lambda cfg: _alpha_snapshot("qiu")
        calls = []
        app.state.account_switch_stops = [lambda: calls.append("stop")]
        real_read_persisted = _switch_mod._read_persisted
        state = {"n": 0}

        def flaky(reg):
            state["n"] += 1
            if state["n"] == 1:
                raise OSError("readback boom (test)")
            return real_read_persisted(reg)

        _switch_mod._read_persisted = flaky
        try:
            res = client.post("/api/account/switch", json={"account": "qiu"})
        finally:
            _switch_mod._read_persisted = real_read_persisted
        body = res.json()
        ok(res.status_code == 500 and body.get("code") == "switch_unconfirmed",
           "HTTP 500 + switch_unconfirmed")
        ok(body.get("detail", {}).get("reason") == "readback_failed",
           "detail.reason=readback_failed")
        rb = body.get("rollback") or body.get("detail", {}).get("rollback") or {}
        ok(rb.get("ok") is True and rb.get("selected") == "brother",
           "rollback.ok=true + 回滚到 brother")
        disk = _read_json(registry)
        ok(disk["selected"] == "brother"
           and disk["accounts"]["qiu"]["handle_generation"] == 1,
           "磁盘 selected/generation 已复原")
        ok(calls == ["stop"], "stop 只调一次（不重试切换）")
        ok(app.state.account_switch_busy is None, "失败后 busy 也释放")

        # ============ 7. hot_switch rollback + 防重入 ============
        print("\n7) hot_switch rollback=True：build 失败回滚 + 防重入")
        asyncio.run(_case_hot_rollback(env))

    finally:
        if old_profile is None:
            os.environ.pop("USERPROFILE", None)
        else:
            os.environ["USERPROFILE"] = old_profile
        if old_bot_mod is None:
            sys.modules.pop("app.bot", None)
        else:
            sys.modules["app.bot"] = old_bot_mod

    print("")
    print("[%s] 共 %d 项检查通过，%d 项失败"
          % ("OK" if RESULTS["fail"] == 0 else "FAIL",
             RESULTS["pass"], RESULTS["fail"]))
    return 0 if RESULTS["fail"] == 0 else 1


class _OldRuntime:
    def __init__(self):
        self.running = True
        self.stops = 0

    async def stop(self):
        self.stops += 1
        self.running = False


async def _case_hot_rollback(env):
    root = Path(tempfile.mkdtemp(prefix="wxb-hot-rollback-"))
    (root / "db_old").mkdir()
    (root / "db_target").mkdir()
    regpath = root / "accounts.json"
    _write_json(regpath, {
        "schema": "accounts.v1", "selected": "old",
        "accounts": {
            "old": {"subject_id": "wxid_old", "display_name": "旧号", "state": "ready",
                    "handle_generation": 1, "enabled": True,
                    "sources": [{"id": "s", "role": "session",
                                 "location": str(root / "db_old")}], "secrets": []},
            "target": {"subject_id": "wxid_target", "display_name": "目标",
                       "state": "ready", "handle_generation": 1, "enabled": True,
                       "sources": [{"id": "s", "role": "session",
                                    "location": str(root / "db_target")}], "secrets": []},
        },
    })
    old = _OldRuntime()

    def bad_factory(account, generation=None):
        raise RuntimeError("工厂炸了（测试）")

    try:
        await _art.hot_switch(Registry(regpath), "target", old_runtimes=[old],
                              runtime_factory=bad_factory, logged_in="wxid_target",
                              rollback=True)
        ok(False, "build 失败应抛 SwitchUnconfirmed")
    except SwitchUnconfirmed as exc:
        ok(getattr(exc, "reason", "") == "build_failed", "reason=build_failed")
        rb = (exc.context or {}).get("rollback") or {}
        ok(rb.get("ok") is True and rb.get("selected") == "old",
           "异常 context.rollback.ok=true + selected=old")
    disk = _read_json(regpath)
    ok(disk["selected"] == "old" and disk["accounts"]["target"]["handle_generation"] == 1,
       "磁盘 selected/generation 已回滚")
    ok(old.stops == 1 and old.running is False, "旧生产已停（回滚不重启生产）")

    # 防重入：让第一次 hot_switch 卡在 stop，第二次同 registry 立即 switch_busy
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowRuntime(_OldRuntime):
        async def stop(self):
            self.stops += 1
            started.set()
            await release.wait()
            self.running = False

    slow = SlowRuntime()
    task = asyncio.create_task(_art.hot_switch(
        Registry(regpath), "target", old_runtimes=[slow],
        runtime_factory=bad_factory, logged_in="wxid_target", rollback=True))
    await asyncio.wait_for(started.wait(), timeout=5)
    try:
        await _art.hot_switch(Registry(regpath), "target", old_runtimes=[],
                              runtime_factory=bad_factory, logged_in="wxid_target",
                              allow_empty_stops=True)
        ok(False, "并发 hot_switch 应被拒绝")
    except SwitchRejected as exc:
        ok(getattr(exc, "code", "") == "switch_busy", "并发 -> SwitchRejected(switch_busy)")
    finally:
        release.set()
        try:
            await asyncio.wait_for(task, timeout=10)
        except SwitchUnconfirmed:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
