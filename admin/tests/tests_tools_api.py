# -*- coding: utf-8 -*-

from __future__ import annotations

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

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

import admin.webapp as _webapp                               # noqa: E402
from app import tool_registry as tr                          # noqa: E402

RESULTS = {"pass": 0, "fail": 0}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def _make_app(tmp):
    cfg = {
        "web": {
            "host": "127.0.0.1", "port": 8787,
            "stickers_dir": str(Path(tmp) / "stickers_empty"),
        },
        "bot": {"name": "测试机器人", "groups": []},
        "ai": {},
        "accounts": {"registry_path": str(Path(tmp) / "accounts.json")},
    }
    old_seed = _webapp._seed_persona
    _webapp._seed_persona = lambda *a, **k: None
    try:
        app = _webapp.create_app(None, None, cfg)
    finally:
        _webapp._seed_persona = old_seed
    return app, TestClient(app, base_url="http://127.0.0.1")


def _tool_names(rows):
    return [x.get("name") for x in rows or []]


def main():
    old_root = os.environ.get("WXBOT_DATA_ROOT")
    tmp = tempfile.mkdtemp(prefix="wxb-tools-api-")
    os.environ["WXBOT_DATA_ROOT"] = str(Path(tmp) / "data")
    try:
        app, client = _make_app(tmp)

        # ============ 1. 原有契约 ============
        print("\n1) 原有 /api/tools 契约不变（上下文弹窗仍能用）")
        res = client.get("/api/tools")
        ok(res.status_code == 200, "HTTP 200")
        d = res.json()
        for key in ("items", "count", "web_enabled", "note"):
            ok(key in d, "保留原字段 %s" % key)
        ok(isinstance(d["items"], list) and d["count"] == len(d["items"]),
           "items 是列表且 count = len(items)")
        ok(d["web_enabled"] is True, "web_enabled 仍是 bool true")
        ok("说明取" in d["note"], "note 原口径未变")
        views = d["items"]
        ok(all(set(["name", "description", "params", "where"]) <= set(v) for v in views),
           "每个 item 仍有 name/description/params/where")
        names = [v.get("name") for v in views]
        ok("save_memory" in names, "items 里仍有 save_memory")
        ok("web_search" in names, "items 里仍有 web_search")

        # ============ 2. 新增注册表视图 ============
        print("\n2) 新增 registry / tools / tool_account")
        ok(isinstance(d.get("registry"), dict), "registry 是对象")
        reg = d["registry"]
        ok(reg.get("schema") == "tools.v1", "registry.schema=tools.v1")
        ok("groups" in reg and "counts" in reg and "fingerprint" in reg,
           "registry 有 groups/counts/fingerprint")
        pub = _tool_names(reg["groups"]["public"])
        acc = _tool_names(reg["groups"]["account"])
        ok(pub == ["search", "summary", "games", "kb"],
           "public 组 = search/summary/games/kb（实际 %s）" % pub)
        ok(acc == ["persona", "stickers"],
           "account 组 = persona/stickers（实际 %s）" % acc)
        ok(d.get("tools") == reg["groups"], "tools 是 groups 的别名（兼容两种读法）")
        ok(d.get("tool_account") == "", "无账号时 tool_account 为空串")
        counts = reg["counts"]
        ok(counts["public"] == 4 and counts["account"] == 2, "counts 4/2")
        ok(counts["visible"] == 4, "无账号 visible=4（只有公共组）")
        ok(counts["available"] == 4, "无账号 available=4（公共工具全号可用）")
        ok(counts["executable"] == 1, "无账号 executable=1（只有 games 自带实现）")
        acc_rows = {x["name"]: x for x in reg["groups"]["account"]}
        ok(acc_rows["persona"]["available"] is False
           and acc_rows["persona"]["available_reason"] == "no_account",
           "无账号 persona 不可用，原因 no_account")
        pub_rows = {x["name"]: x for x in reg["groups"]["public"]}
        ok(pub_rows["search"]["available"] is True and pub_rows["search"]["executable"] is False,
           "search 对账号可用（available），但后端未接线（executable=false）")
        ok(pub_rows["search"]["wire_reason"] == "backend_not_bound",
           "search 明确标注 backend_not_bound（不假装已接线）")
        ok(pub_rows["games"]["executable"] is True, "games 自带实现 -> executable")

        # ============ 3. 当前账号 ============
        print("\n3) 当前账号：app.state.account_id / runtime 兜底")
        app.state.account_id = "acct-a"
        d2 = client.get("/api/tools").json()
        ok(d2["tool_account"] == "acct-a", "tool_account=acct-a")
        ok(d2["registry"]["counts"]["visible"] == 6, "有账号 visible=6")
        ok(d2["registry"]["counts"]["available"] == 6, "有账号 available=6")
        ok(d2["registry"]["counts"]["executable"] == 3,
           "有账号 executable=3（games + persona + stickers）")
        acc2 = {x["name"]: x for x in d2["registry"]["groups"]["account"]}
        ok(acc2["persona"]["available"] is True and acc2["persona"]["visible"] is True,
           "有账号 persona 可用/可见")
        ok(acc2["persona"]["available_reason"] == "", "有账号时无不可用原因")
        app.state.account_id = ""
        app.state.runtime = types.SimpleNamespace(account_id="acct-b")
        d3 = client.get("/api/tools").json()
        ok(d3["tool_account"] == "acct-b", "account_id 为空时用 runtime.account_id 兜底")
        app.state.runtime = None

        # ============ 4. 登记一次 -> 自动出现 ============
        print("\n4) 新工具登记一次 -> 下一次 GET 自动出现（不写死）")

        def demo(ctx, args):
            return {"ok": True}

        tr.register({"name": "demo_tool", "description": "演示用公共工具",
                     "scope": "public", "effect": "read", "handler": demo,
                     "parameters": {"type": "object", "properties": {}}})
        before_items = d["count"]
        d4 = client.get("/api/tools").json()
        ok("demo_tool" in _tool_names(d4["registry"]["groups"]["public"]),
           "新 public 工具出现在 public 组")
        ok(d4["registry"]["counts"]["public"] == 5, "public 计数 4->5")
        ok(d4["count"] == before_items, "新工具不污染原有 items/count")
        app.state.account_id = "acct-a"
        d5 = client.get("/api/tools").json()
        ok(d5["registry"]["counts"]["visible"] == 7, "有账号 visible=7（新工具自动全号可见）")
        tr.unregister("demo_tool")
        d6 = client.get("/api/tools").json()
        ok("demo_tool" not in _tool_names(d6["registry"]["groups"]["public"]),
           "注销后下一次 GET 消失")
        app.state.account_id = ""

        # ============ 5. JSON / 不泄露 ============
        print("\n5) 响应可序列化、不泄露 handler/backend")
        raw = json.dumps(d6, ensure_ascii=False)
        ok(isinstance(raw, str) and len(raw) > 100, "整个响应 JSON 可序列化")
        all_rows = (d6["registry"]["groups"]["public"] + d6["registry"]["groups"]["account"])
        ok(all("handler" not in x and "backend" not in x for x in all_rows),
           "描述里没有 handler/backend 字段")
        ok(all(isinstance(x.get("parameters"), dict) for x in all_rows),
           "每个工具都带 parameters schema")
        fp1 = d6["registry"]["fingerprint"]
        d7 = client.get("/api/tools").json()
        ok(fp1 == d7["registry"]["fingerprint"], "重复请求 fingerprint 稳定")
        app.state.account_id = "acct-a"
        d8 = client.get("/api/tools").json()
        ok(d8["registry"]["fingerprint"] == fp1, "换账号不改变 fingerprint")
        app.state.account_id = ""

        # ============ 6. 注册表炸了也不拖垮原字段 ============
        print("\n6) 注册表异常：200 + 原字段保留 + registry_error")
        real = tr.describe

        def boom(account_id=None):
            raise RuntimeError("模拟注册表爆炸")

        tr.describe = boom
        try:
            d9 = client.get("/api/tools").json()
        finally:
            tr.describe = real
        ok("registry_error" in d9 and "模拟注册表爆炸" in d9["registry_error"],
           "registry_error 带原因")
        ok(d9["count"] == len(d9["items"]) and d9["web_enabled"] is True,
           "原 items/count/web_enabled 仍是好的")
        ok(d9["registry"]["groups"] == {"public": [], "account": []},
           "注册表降级为空分组（不伪造工具）")
        ok(client.get("/api/tools").status_code == 200, "恢复后仍 200")

    finally:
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
