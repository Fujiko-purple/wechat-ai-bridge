# -*- coding: utf-8 -*-

import json
import os
import sys
import tempfile
import types
from pathlib import Path

from fastapi.testclient import TestClient

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import accounts.registry as _registry_mod
import admin.webapp as _webapp
from accounts import Registry
from admin.routers import accounts as _accounts_router

RESULTS = {"pass": 0, "fail": 0}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


# ------------------------------------------------------------------ 夹具
def _write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _base_registry(src_a, src_b, src_c):
    """4 个账号：target(登录号) / other(未登录) / off(停用) / nosource(无数据源)。"""
    return {
        "schema": "accounts.v1",
        "selected": "other",
        "accounts": {
            "target": {
                "subject_id": "wxid_a", "display_name": "助手乙", "state": "locked",
                "handle_generation": 1, "enabled": True, "avatar": "/a.png",
                "groups": [{"id": "g1"}, {"id": "g2"}],
                "sources": [{"id": "s-a", "role": "session", "location": src_a}],
                "secrets": [],
            },
            "other": {
                "subject_id": "wxid_b", "display_name": "小助手", "state": "ready",
                "handle_generation": 3, "enabled": True,
                "groups": [{"id": "g1"}],
                "sources": [{"id": "s-b", "role": "session", "location": src_b}],
                "secrets": [],
            },
            "off": {
                "subject_id": "wxid_c", "display_name": "停用号", "state": "disabled",
                "handle_generation": 1, "enabled": False, "last_error_code": "disabled",
                "groups": [],
                "sources": [{"id": "s-c", "role": "session", "location": src_c}],
                "secrets": [],
            },
            "nosource": {
                "subject_id": "wxid_n", "display_name": "没数据源", "state": "discovered",
                "handle_generation": 1, "enabled": True, "groups": [],
                "sources": [], "secrets": [],
            },
        },
    }


def _make_env(tmp):
    tmp = Path(tmp)
    up = tmp / "userprofile"
    login = up / "xwechat_files" / "all_users" / "login" / "wxid_a"
    login.mkdir(parents=True, exist_ok=True)
    (login / "key_info.db").write_bytes(b"fake-key-info")
    for name in ("db_a", "db_b", "db_c"):
        (tmp / name).mkdir(parents=True, exist_ok=True)
    registry = tmp / "data" / "accounts.json"
    _write_json(registry, _base_registry(str(tmp / "db_a"), str(tmp / "db_b"),
                                         str(tmp / "db_c")))
    return {"tmp": tmp, "userprofile": up, "registry": registry}


def _make_app(env):
    """只造管理台 app（store/brain=None + 人设播种打桩），不启动机器人。"""
    cfg = {
        "web": {
            "host": "127.0.0.1", "port": 8787,
            "stickers_dir": str(env["tmp"] / "stickers_empty"),   # 别扫真表情库
        },
        "bot": {"name": "测试机器人", "groups": []},
        "ai": {},
        "accounts": {"registry_path": str(env["registry"])},
    }
    old_seed = _webapp._seed_persona
    _webapp._seed_persona = lambda *a, **k: None      # 别碰真 data/persona.md
    try:
        app = _webapp.create_app(None, None, cfg)
    finally:
        _webapp._seed_persona = old_seed
    app.state.account_switch_stops = None
    return TestClient(app, base_url="http://127.0.0.1")


# ------------------------------------------------------------------ 用例
def main():
    old_profile = os.environ.get("USERPROFILE")
    old_bot_mod = sys.modules.get("app.bot")
    tmp = tempfile.mkdtemp(prefix="wxb-acct-api-")
    try:
        env = _make_env(tmp)
        os.environ["USERPROFILE"] = str(env["userprofile"])
        sys.modules.pop("app.bot", None)          # 确保「不是机器人进程」
        client = _make_app(env)
        registry = env["registry"]

        # ============ 1. GET /api/accounts ============
        print("\n1) GET /api/accounts：现算 state / 能力位")
        raw_before = registry.read_bytes()
        res = client.get("/api/accounts")
        ok(res.status_code == 200, "HTTP 200")
        data = res.json()
        ok(data.get("logged_in") == "wxid_a", "logged_in = 当前登录号 wxid_a")
        ok(data.get("selected") == "other", "selected = 注册表里的 other")
        rows = {a["id"]: a for a in data.get("accounts") or []}
        ok(set(rows) == {"target", "other", "off", "nosource"}, "4 个账号都在列表里")
        t = rows["target"]
        ok(t["state"] == "ready" and t["can_send"] is True and t["can_read"] is True
           and t["error_code"] == "", "登录号 target -> ready / 可收发 / 可读")
        ok(t["display_name"] == "助手乙" and t["subject_id"] == "wxid_a"
           and t["groups_count"] == 2 and t["avatar"] == "/a.png",
           "display_name / subject_id / groups_count / avatar 都对")
        o = rows["other"]
        ok(o["state"] == "locked" and o["can_send"] is False and o["can_read"] is True
           and o["error_code"] == "not_logged_in", "未登录 other -> locked / 只读（可读历史）")
        f = rows["off"]
        ok(f["state"] == "disabled" and f["can_send"] is False and f["can_read"] is False
           and f["error_code"] == "disabled", "停用 off -> disabled / 不能读也不能发")
        n = rows["nosource"]
        ok(n["state"] == "degraded" and n["can_read"] is False
           and n["error_code"] == "source_missing", "无数据源 -> degraded / source_missing")
        ok(registry.read_bytes() == raw_before, "GET 不写盘（accounts.json 字节不变）")

        # ============ 2. GET 不缓存 ============
        print("\n2) GET 不缓存：改磁盘立刻反映")
        d = _read_json(registry)
        d["accounts"]["target"]["display_name"] = "助手乙（改名了）"
        _write_json(registry, d)
        res2 = client.get("/api/accounts").json()
        row2 = {a["id"]: a for a in res2["accounts"]}["target"]
        ok(row2["display_name"] == "助手乙（改名了）", "第二次 GET 读到新 display_name（没有缓存）")
        _write_json(registry, _base_registry(str(env["tmp"] / "db_a"),
                                             str(env["tmp"] / "db_b"),
                                             str(env["tmp"] / "db_c")))

        # ============ 3. 不合法目标 ============
        print("\n3) POST /api/account/switch：不存在 / 停用 / 缺 body")
        calls = []

        def _rec(name):
            calls.append(name)

        client.app.state.account_switch_stops = [lambda: _rec("stop")]

        res = client.post("/api/account/switch", json={"account": "nope"})
        ok(res.status_code == 400, "不存在的账号 -> 400")
        ok(res.json().get("code") == "account_not_found"
           and res.json().get("reason"), "code=account_not_found + reason")
        ok(_read_json(registry)["selected"] == "other", "失败时 selected 不动")

        res = client.post("/api/account/switch", json={"account": "off"})
        ok(res.status_code == 400 and res.json().get("code") == "account_disabled",
           "停用账号 -> 400 account_disabled")
        ok(calls == [], "停用/不存在都在取 stop 之前返回（stop 一次都没调）")

        res = client.post("/api/account/switch", json={})
        ok(res.status_code == 400 and res.json().get("code") == "bad_request",
           "缺 account 字段 -> 400 bad_request")
        ok(calls == [], "缺 body 也不调 stop")

        # ============ 4. 成功路径 ============
        print("\n4) 成功路径：generation +1 / need_restart / stop 先执行")
        calls = []
        client.app.state.account_switch_stops = [
            lambda: _rec("stop1"),
            lambda: _rec("stop2"),
        ]
        res = client.post("/api/account/switch", json={"account": "target"})
        body = res.json()
        ok(res.status_code == 200, "HTTP 200")
        ok(body.get("ok") is True and body.get("account") == "target", "ok=true + account=target")
        ok(body.get("generation") == 2, "generation 1 -> 2（句柄代数 +1）")
        ok(body.get("state") == "ready", "state=ready（按登录快照现算）")
        ok(body.get("need_restart") is True, "need_restart=true（软重启语义）")
        ok(calls == ["stop1", "stop2"], "两个 stop 都执行了（顺序执行）")
        disk = _read_json(registry)
        ok(disk["selected"] == "target", "selected 已落盘 = target")
        ok(disk["accounts"]["target"]["handle_generation"] == 2, "落盘的 generation = 2")

        # ============ 5. stop 失败：不 select、不重试 ============
        print("\n5) stop 失败 -> 500 switch_aborted：不 select / 不重试")
        _write_json(registry, _base_registry(str(env["tmp"] / "db_a"),
                                             str(env["tmp"] / "db_b"),
                                             str(env["tmp"] / "db_c")))
        calls = []

        def _boom():
            calls.append("boom")
            raise RuntimeError("stop boom")

        client.app.state.account_switch_stops = [lambda: _rec("ok-stop"), _boom]
        res = client.post("/api/account/switch", json={"account": "target"})
        body = res.json()
        ok(res.status_code == 500, "HTTP 500")
        ok(body.get("code") == "switch_aborted", "code=switch_aborted（接口契约码）")
        ok(body.get("detail", {}).get("reason") == "stop_failed",
           "detail.reason=stop_failed（内部码保留）")
        ok(len(body.get("detail", {}).get("failures") or []) == 1,
           "detail.failures 记录了 1 个失败回调")
        ok(calls == ["ok-stop", "boom"], "**每个 stop 只调一次**（失败后继续停其余，不重试）")
        disk = _read_json(registry)
        ok(disk["selected"] == "other" and disk["accounts"]["target"]["handle_generation"] == 1,
           "没有 select（selected/generation 都没动）")

        # ============ 6. 回读对账失败：不重试 ============
        print("\n6) save 抛错 -> 500 switch_unconfirmed：save 只调一次")
        _write_json(registry, _base_registry(str(env["tmp"] / "db_a"),
                                             str(env["tmp"] / "db_b"),
                                             str(env["tmp"] / "db_c")))
        client.app.state.account_switch_stops = [lambda: _rec("stop")]
        save_calls = []
        real_save = _registry_mod.Registry.save

        def _bad_save(self):
            save_calls.append(1)
            raise OSError("disk full (test)")

        _registry_mod.Registry.save = _bad_save
        try:
            res = client.post("/api/account/switch", json={"account": "target"})
        finally:
            _registry_mod.Registry.save = real_save
        body = res.json()
        ok(res.status_code == 500, "HTTP 500")
        ok(body.get("code") == "switch_unconfirmed", "code=switch_unconfirmed")
        ok(body.get("detail", {}).get("reason") == "save_failed", "detail.reason=save_failed")
        ok(len(save_calls) == 1, "**save 只调一次**（失败不重试）")
        ok(_read_json(registry)["selected"] == "other", "磁盘上的 selected 没变（没写进去）")

        # ============ 7. 没有 stop（生产在跑）-> 501 ============
        print("\n7) 没有可用 stop -> 501 switch_not_available（不开始切换）")
        client.app.state.account_switch_stops = None
        fake = types.ModuleType("app.bot")
        sys.modules["app.bot"] = fake
        try:
            res = client.post("/api/account/switch", json={"account": "target"})
        finally:
            if old_bot_mod is None:
                sys.modules.pop("app.bot", None)
            else:
                sys.modules["app.bot"] = old_bot_mod
        body = res.json()
        ok(res.status_code == 501, "HTTP 501")
        ok(body.get("code") == "switch_not_available", "code=switch_not_available")
        ok("尚未对象化" in str(body.get("reason") or ""), "reason 说明了原因（stop 未对象化）")
        ok(body.get("detail", {}).get("reason") == "stops_not_available", "detail.reason=stops_not_available")
        ok(_read_json(registry)["selected"] == "other", "501 时 selected 没动（切换没开始）")

        # ============ 8. 注册表不存在 -> 空列表 ============
        print("\n8) 注册表不存在 -> 空列表（不炸）")
        client.app.state.accounts_registry_path = str(Path(tmp) / "nope" / "accounts.json")
        try:
            res = client.get("/api/accounts")
        finally:
            client.app.state.accounts_registry_path = None
        ok(res.status_code == 200 and res.json().get("accounts") == [],
           "没有 accounts.json -> 200 + accounts=[]")
        ok(res.json().get("selected") is None, "selected=null")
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
          % ("OK" if RESULTS["fail"] == 0 else "FAIL", RESULTS["pass"], RESULTS["fail"]))
    return 0 if RESULTS["fail"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
