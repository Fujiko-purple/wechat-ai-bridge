# -*- coding: utf-8 -*-

import json
import os
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
from web_bundle import web_js_text, web_css_text, web_js_files  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

_TMP = Path(tempfile.mkdtemp(prefix="kb-scope-")).resolve()
_DATA_ROOT = _TMP / "v2data"
_OLD_DATA_ROOT = os.environ.get("WXBOT_DATA_ROOT")
_OLD_ACCOUNT = os.environ.get("BOT_ACCOUNT")
os.environ["WXBOT_DATA_ROOT"] = str(_DATA_ROOT)
os.environ.pop("BOT_ACCOUNT", None)

import admin.webapp as W                                          # noqa: E402
import expression.stickers as ST                                 # noqa: E402
from accounts import group_authority                             # noqa: E402

RESULTS = {"pass": 0, "fail": 0}
GROUPS = {
    "sandbox": {"id": "10006@chatroom", "label": "实验群", "sandbox": True},
    "main": {"id": "10003@chatroom", "label": "正式群", "sandbox": False},
}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def row(i, gid, enabled=True, category="群里的梗"):
    return {"id": i, "group_id": gid, "category": category,
            "title": "条目%d" % i, "content": "正文%d" % i, "tags": "t1",
            "enabled": bool(enabled), "source": "manual",
            "created_at": 100 + i, "updated_at": 200 + i}


ROWS = [
    row(1, ""), row(2, "", category="全世界"), row(3, "", enabled=False),
    row(10, GROUPS["sandbox"]["id"]), row(11, GROUPS["sandbox"]["id"], enabled=False),
    row(20, GROUPS["main"]["id"]),
]


class FakeStore(object):
    """只实现知识库路由用到的冻结接口；行为与 storage.store.kb_list 同契约。"""

    def __init__(self):
        import copy
        self.rows = copy.deepcopy(ROWS)

    def kb_list(self, group_id="", category=None, enabled_only=False):
        gid = str(group_id or "")
        out = []
        for r in self.rows:
            if gid:
                if r["group_id"] not in (gid, ""):
                    continue
            elif r["group_id"] != "":
                continue
            if category is not None and r["category"] != str(category):
                continue
            if enabled_only and not r["enabled"]:
                continue
            out.append(dict(r))
        out.sort(key=lambda r: (r["category"], r["id"]))
        return out

    def kb_categories(self, group_ids=None):
        out = []
        for g in (list(group_ids) if group_ids else [""]):
            for r in self.kb_list(g):
                c = r.get("category") or ""
                if c and c not in out:
                    out.append(c)
        return out

    def kb_add(self, category, title, content, *, group_id="", tags="",
               source="manual", actor="unknown"):
        import time as _t
        kid = max([r["id"] for r in self.rows] or [0]) + 1
        self.rows.append({"id": kid, "group_id": group_id, "category": category,
                          "title": title, "content": content, "tags": tags,
                          "enabled": True, "source": source,
                          "created_at": _t.time(), "updated_at": _t.time()})
        return kid

    def kb_update(self, kb_id, *, actor="unknown", **fields):
        for r in self.rows:
            if r["id"] == kb_id:
                r.update(fields)
                return True
        return False

    def kb_delete(self, kb_id, *, actor="unknown"):
        for i, r in enumerate(self.rows):
            if r["id"] == kb_id:
                self.rows.pop(i)
                return True
        return False


def make_registry():
    reg = _DATA_ROOT / "accounts.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps({
        "schema": "accounts.v1", "selected": "new",
        "accounts": {
            "new": {"id": "new", "subject_id": "wxid_new", "display_name": "助手乙",
                    "state": "ready", "handle_generation": 1, "enabled": True,
                    "groups": [dict(GROUPS["main"])], "sources": [], "secrets": []},
            "brother": {"id": "brother", "subject_id": "wxid_old",
                        "display_name": "小助手", "state": "locked",
                        "handle_generation": 1, "enabled": True,
                        "groups": [dict(GROUPS["sandbox"]), dict(GROUPS["main"])],
                        "sources": [], "secrets": []},
        }}, ensure_ascii=False, indent=2), encoding="utf-8")
    return reg


def make_client(store, registry, account_id=None):
    cfg = {
        "web": {"host": "127.0.0.1", "port": 8787,
                "stickers_dir": str(_TMP / "stickers-empty")},
        "bot": {"name": "测试机器人",
                "groups": [dict(GROUPS["sandbox"]), dict(GROUPS["main"])]},
        "ai": {},
        "accounts": {"registry_path": str(registry)},
    }
    if account_id:
        cfg = group_authority.mark_config(
            cfg, account_id=account_id, registry_path=str(registry))
    old_seed, old_migrate = W._seed_persona, ST.migrate_group_images
    W._seed_persona = lambda *a, **k: None
    ST.migrate_group_images = lambda *a, **k: 0
    try:
        app = W.create_app(store, None, cfg)
    finally:
        W._seed_persona, ST.migrate_group_images = old_seed, old_migrate
    return TestClient(app, base_url="http://127.0.0.1")


def scope_map(payload):
    return {s.get("group_id"): s for s in (payload.get("scopes") or [])}


def case_new_account(store, registry):
    print("\n1) 助手乙（只加入正式群）：列表/分层不含实验群")
    client = make_client(store, registry, "new")
    d = client.get("/api/kb/blocks?preview=0").json()
    sc = d.get("account_scope") or {}
    ok(sc.get("account_id") == "new" and sc.get("scoped") is True,
       "account_scope: new / scoped=True")
    ok(sc.get("display_name") == "助手乙", "account_scope.display_name=助手乙")
    ok(sc.get("ids") == [GROUPS["main"]["id"]], "account_scope 只有正式群")
    ok(d.get("total") == 4, "知识总条目 = 4（全局 3 + 正式群 1；实验群 2 条不计）")
    enabled = sum(int(b.get("enabled") or 0) for b in d.get("blocks") or [])
    ok(enabled == 3, "启用 = 3（全局 2 + 正式群 1）")
    sm = scope_map(d)
    ok(set(sm) == {"", GROUPS["main"]["id"]}, "分层只有 全局 + 正式群（实验群整层消失）")
    ok(GROUPS["sandbox"]["id"] not in sm, "实验群 不在 scopes 里")
    ok(sm.get("", {}).get("count") == 3 and sm.get(GROUPS["main"]["id"], {}).get("count") == 1,
       "各层计数正确（全局 3 / 正式群 1）")

    lst = client.get("/api/kb").json()
    ok(lst.get("count") == 4, "GET /api/kb 只返回 4 条")
    ok(all(i.get("group_id") != GROUPS["sandbox"]["id"] for i in lst.get("items") or []),
       "列表里没有实验群条目")
    ok((lst.get("account_scope") or {}).get("account_id") == "new",
       "列表响应带 account_scope")

    out = client.get("/api/kb?group_id=" + GROUPS["sandbox"]["id"]).json()
    ok(out.get("count") == 0 and out.get("outside_account") is True,
       "显式查实验群 -> 0 条 + outside_account=True")
    ok("不在当前账号的群列表" in (out.get("outside_note") or ""),
       "outside_note 说明为什么空")
    ok(out.get("items") == [], "范围外条目不返回（不泄露标题/正文）")

    ok(client.get("/api/kb/10").status_code == 404, "实验群条目详情 -> 404")
    ok(client.get("/api/kb/20").status_code == 200, "正式群条目详情 -> 200")
    ok(client.get("/api/kb/1").status_code == 200, "全局条目详情 -> 200")


def case_brother(store, registry):
    print("\n2) 账号甲（两个群都在）：实验群沙箱层正常出现")
    client = make_client(store, registry, "brother")
    d = client.get("/api/kb/blocks?preview=0").json()
    sc = d.get("account_scope") or {}
    ok(sc.get("display_name") == "小助手" and len(sc.get("ids") or []) == 2,
       "account_scope：小助手 + 两个群")
    ok(d.get("total") == 6, "总条目 = 6（含实验群 2）")
    sm = scope_map(d)
    sb = sm.get(GROUPS["sandbox"]["id"]) or {}
    ok(sb.get("sandbox") is True, "实验群层 sandbox=true")
    ok(sb.get("count") == 2, "实验群层 2 条")
    ok(sm.get(GROUPS["main"]["id"], {}).get("count") == 1, "正式群层 1 条")


def case_no_account(store, registry):
    print("\n3) 无账号：旧行为不变（全部群）")
    client = make_client(store, registry, None)
    d = client.get("/api/kb/blocks?preview=0").json()
    ok((d.get("account_scope") or {}).get("scoped") is False, "scoped=False")
    ok(d.get("total") == 6, "总条目 = 6（与迁移前一致）")
    sm = scope_map(d)
    ok(GROUPS["sandbox"]["id"] in sm and GROUPS["main"]["id"] in sm,
       "两个群层都在（默认行为不变）")


def case_write_guards(store, registry):
    print("\n4) 范围外条目：详情/更新/删除/批量/新增都被挡")
    client = make_client(store, registry, "new")
    before = [dict(r) for r in store.rows]
    res = client.put("/api/kb/10", json={"title": "偷改实验群"})
    ok(res.status_code == 404, "PUT 实验群条目 -> 404")
    ok([r for r in store.rows if r["id"] == 10][0]["title"] == "条目10",
       "store 里的实验群条目没被改")
    res = client.delete("/api/kb/10")
    ok(res.status_code == 404, "DELETE 实验群条目 -> 404")
    ok(any(r["id"] == 10 for r in store.rows), "实验群条目没被删")
    res = client.post("/api/kb/bulk", json={"action": "disable", "ids": [10, 20]})
    b = res.json()
    ok(b.get("changed") == 1 and any(f.get("id") == 10 for f in b.get("failed") or []),
       "批量：范围外进 failed / 范围内正常改")
    ok([r for r in store.rows if r["id"] == 20][0]["enabled"] is False,
       "正式群条目确实被停用")
    ok([r for r in store.rows if r["id"] == 10][0]["enabled"] is True,
       "实验群条目没被碰")
    res = client.post("/api/kb", json={"category": "群里的梗", "title": "x",
                                       "content": "y",
                                       "group_id": GROUPS["sandbox"]["id"]})
    ok(res.status_code == 400, "新增到未加入的群 -> 400")
    ok(len(store.rows) == len(before), "没有新增任何条目")


def case_frontend():
    print("\n5) 前端：分层提示由数据现算（不写死实验群）")
    html = (BASE / "admin" / "web" / "index.html").read_text(encoding="utf-8")
    js = web_js_text(BASE / "admin" / "web")
    ok("id=\"kbLayerHint\"" in html, "index.html 有 #kbLayerHint 容器")
    ok("实验群 · 沙箱" not in html, "index.html 不再写死「实验群 · 沙箱」分层")
    ok("function renderKbLayerHint" in js, "app.js 有 renderKbLayerHint")
    m = js.find("function renderKbLayerHint")
    body = js[m:m + 2200]
    ok("d.scopes" in body and "account_scope" in body,
       "提示读 d.scopes / account_scope（按账号实际数据渲染）")
    ok("实验群" not in body, "renderKbLayerHint 里没有写死「实验群」")
    ok("scopes || []" in js and "sandbox" in js, "沙箱层按 sandbox 字段渲染")


def main():
    registry = make_registry()
    store = FakeStore()
    try:
        case_new_account(store, registry)
        case_brother(store, registry)
        case_no_account(store, registry)
        case_write_guards(store, registry)
        case_frontend()
    finally:
        if _OLD_DATA_ROOT is None:
            os.environ.pop("WXBOT_DATA_ROOT", None)
        else:
            os.environ["WXBOT_DATA_ROOT"] = _OLD_DATA_ROOT
        if _OLD_ACCOUNT is None:
            os.environ.pop("BOT_ACCOUNT", None)
        else:
            os.environ["BOT_ACCOUNT"] = _OLD_ACCOUNT

    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
