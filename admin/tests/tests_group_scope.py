# -*- coding: utf-8 -*-

import json
import shutil
import sys
import tempfile
from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
from web_bundle import web_js_text, web_css_text, web_js_files  # noqa: E402

import admin.webapp as _webapp
from accounts import group_authority as GA
from app import config_loader as CL

RESULTS = {"pass": 0, "fail": 0}

G_MAIN = "10003@chatroom"
G_EXP = "10006@chatroom"
G_KV = "777@chatroom"                 # 只出现在 kv / 全局组里的群（没有账号时的旧行为）


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def _write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _posix(path):
    return str(path).replace("\\", "/")


# ------------------------------------------------------------------ 夹具
def _make_env(tmp):
    """假配置根 + accounts.json。全局 config 有 2 群；new 覆盖只有 1 群；brother 有 2 群。"""
    tmp = Path(tmp)
    base = tmp / "legacy"
    base.mkdir(parents=True, exist_ok=True)
    registry = tmp / "data" / "accounts.json"
    tmpp = _posix(tmp)
    _write(base / "config.yaml", """# 测试用公共配置（不碰真项目）
bot:
  name: "公共机器人"
  groups:
    - id: "10006@chatroom"
      label: "实验群"
      sandbox: true
    - id: "10003@chatroom"
      label: "正式群"
      sandbox: false
web:
  host: "127.0.0.1"
  port: 8787
  stickers_dir: "%s/stickers"
  features_file: "%s/features.json"
  ai_settings_file: "%s/ai_settings.json"
accounts:
  registry_path: "%s"
""" % (tmpp, tmpp, tmpp, _posix(registry)))
    _write(base / "config.new.yaml", """bot:
  name: "助手乙"
  expected_wxid: "wxid_new_0001"
  groups:
    - id: "10003@chatroom"
      label: "正式群"
      sandbox: false
""")
    _write(base / "config.brother.yaml", """bot:
  name: "弟"
  expected_wxid: "wxid_brother_0001"
  groups:
    - id: "10006@chatroom"
      label: "实验群"
      sandbox: true
    - id: "10003@chatroom"
      label: "正式群"
      sandbox: false
""")
    # 只在配置里出现、不在 accounts.json 里的账号：证明 config.<alias>.yaml > 全局 config.yaml
    _write(base / "config.cfgonly.yaml", """bot:
  name: "只有配置"
  groups:
    - id: "10003@chatroom"
      label: "正式群"
      sandbox: false
""")
    _write(registry, json.dumps({
        "schema": "accounts.v1",
        "selected": "new",
        "accounts": {
            "new": {
                "id": "new", "subject_id": "wxid_new_0001", "display_name": "助手乙",
                "enabled": True, "groups": [
                    {"id": G_MAIN, "label": "正式群", "sandbox": False},
                ],
                "sources": [], "secrets": [],
            },
            "brother": {
                "id": "brother", "subject_id": "wxid_brother_0001", "display_name": "弟",
                "enabled": True, "groups": [
                    {"id": G_EXP, "label": "实验群", "sandbox": True},
                    {"id": G_MAIN, "label": "正式群", "sandbox": False},
                ],
                "sources": [], "secrets": [],
            },
        },
    }, ensure_ascii=False, indent=2))
    return {"tmp": tmp, "base": base, "registry": registry}


class FakeStore:


    def __init__(self):
        today = date.today().isoformat()
        self.kv = {
            # feat:groups 是**全局一个键**：旧数据里可能还留着别的账号的群
            "feat:groups": json.dumps({
                "mode": "allowlist", "allow": [G_EXP], "deny": [],
                "new_default": True,
            }, ensure_ascii=False),

            "bj:g:" + G_EXP: json.dumps({"v": 1, "player": "甲", "seat": ["S:A"],
                                         "dealer": ["D:2"], "turn": "p", "ts": 1}),
            "bj:hist:" + G_EXP: json.dumps([]),
            "bj:w:" + G_EXP: json.dumps({"week": "2026-W42", "n": {}}),

            "feat:use": json.dumps({
                G_EXP: {today: {"blackjack": 2}},
                G_MAIN: {today: {"tarot": 1}},
            }, ensure_ascii=False),
            "fun:tarot:" + G_EXP + ":甲": today,

            "conv_summary:" + G_EXP: "实验群摘要",
            "conv_summary:" + G_MAIN: "正式群摘要",
        }
        self.kb_rows = [
            {"id": 1, "group_id": G_EXP, "category": "群知识", "title": "实验知识",
             "content": "实验群专属", "enabled": 1, "created_at": 1, "updated_at": 1},
            {"id": 2, "group_id": G_MAIN, "category": "群知识", "title": "正式知识",
             "content": "正式群专属", "enabled": 1, "created_at": 1, "updated_at": 1},
            {"id": 3, "group_id": "", "category": "全局", "title": "全局知识",
             "content": "两个群共享", "enabled": 1, "created_at": 1, "updated_at": 1},
        ]

    # ---- kv ----
    def kv_list(self, prefix=""):
        return [{"key": k, "value": v} for k, v in self.kv.items() if str(k).startswith(prefix)]

    def kv_get(self, key, default=""):
        return self.kv.get(key, default)

    def kv_set(self, key, value):
        self.kv[key] = value

    # ---- 其它只读接口 ----
    def count(self, group_id=None):
        return 0

    def kb_list(self, group_id="", category=None, enabled_only=False):
        if not group_id:
            return [r for r in self.kb_rows if r["group_id"] == ""]
        return [r for r in self.kb_rows if r["group_id"] in (group_id, "")]

    def kb_categories(self, group_ids=None):
        allow = set(group_ids or [""])
        return sorted({r["category"] for r in self.kb_rows if r["group_id"] in allow})


def _make_app(cfg, store):
    old_seed = _webapp._seed_persona
    _webapp._seed_persona = lambda *a, **k: None      # 别碰真 data/persona.md
    try:
        app = _webapp.create_app(store, None, cfg)
    finally:
        _webapp._seed_persona = old_seed
    return app, TestClient(app, base_url="http://127.0.0.1")


# ------------------------------------------------------------------ 取群 ID 的小工具
def _ids_status(client):
    return [g["group_id"] for g in client.get("/api/status").json()["groups"]]


def _ids_groups(client):
    return [g["group_id"] for g in client.get("/api/groups").json()["items"]]


def _ids_game_stats(client):
    return [g["group_id"] for g in client.get("/api/game/stats").json()["groups"]]


def _ids_game_groups(client):
    return [g["group_id"] for g in client.get("/api/game/groups").json()["groups"]]


def _ids_summary(client):
    return [g["id"] for g in client.get("/api/summary").json()["groups"]]


# ------------------------------------------------------------------ (a)(b)(e) 单测权威层
def case_authority(env):
    print("\n1) 群范围权威：accounts.json > config.<alias>.yaml > config.yaml；无账号回落旧行为")
    kw = dict(base_dir=env["base"], registry_path=env["registry"])
    new_cfg = CL.load_config("new", **kw)
    bro_cfg = CL.load_config("brother", **kw)
    glob_cfg = CL.load_config("", **kw)
    cfg_only = CL.load_config("cfgonly", **kw)

    r = GA.resolve(new_cfg)
    ok(r["scoped"] is True and r["source"] == "accounts" and r["ids"] == [G_MAIN],
       "new：accounts.json 的 groups 优先 -> 只有正式群（source=accounts）")
    r = GA.resolve(bro_cfg)
    ok(set(r["ids"]) == {G_EXP, G_MAIN}, "brother：accounts.json 两个群都在")
    r = GA.resolve(glob_cfg)
    ok(r["scoped"] is False and set(r["ids"]) == {G_EXP, G_MAIN} and r["source"] == "global",
       "无账号上下文：scoped=False，回落全局 2 群（旧行为）")
    r = GA.resolve(cfg_only)
    ok(r["scoped"] is True and r["ids"] == [G_MAIN] and r["source"] == "config",
       "不在 accounts.json、但有 config.cfgonly.yaml -> 用账号覆盖（config > 全局）")

    # accounts.json 比覆盖配置更硬：即使 cfg 里的 bot.groups 多一个群，也以 accounts 为准
    new2 = CL.load_config("new", **kw)
    new2["bot"]["groups"] = [{"id": G_MAIN}, {"id": "999@chatroom"}]
    ok(GA.resolve(new2)["ids"] == [G_MAIN],
       "accounts.json 优先于 config.<alias>.yaml：cfg 多出来的 999 不会进群列表")

    # 旧行为：没有账号时 web.group_ids 仍然并入（迁移前的 _bot_groups 语义）
    legacy = {"bot": {"groups": [{"id": G_MAIN}]}, "web": {"group_ids": [G_EXP]}}
    ok([g["id"] for g in GA.legacy_groups(legacy)] == [G_MAIN, G_EXP],
       "无账号旧行为：bot.groups + web.group_ids 仍合并")
    return new_cfg, bro_cfg, glob_cfg


def case_new_account(new_cfg):
    print("\n2) 账号 new（助手乙）：所有群列表只看到 1 群；越界写被拒")
    store = FakeStore()
    app, client = _make_app(new_cfg, store)

    ok(_ids_status(client) == [G_MAIN], "/api/status：只有正式群")
    ok(_ids_groups(client) == [G_MAIN], "/api/groups：只有正式群")
    stats = client.get("/api/game/stats").json()
    ok([g["group_id"] for g in stats["groups"]] == [G_MAIN],
       "/api/game/stats：只有正式群（kv 里的实验群 bj:/feat:use/fun: 全被过滤）")
    gg = client.get("/api/game/groups").json()
    ok([g["group_id"] for g in gg["groups"]] == [G_MAIN] and gg["total"] == 1,
       "/api/game/groups：只有正式群，total=1")
    ok(gg.get("scope") == "account", "feat:groups 视图标注 scope=account")
    ok(gg["allow"] == [] and gg["deny"] == [],
       "feat:groups 视图里别的账号群（实验群）被忽略（allow/deny 都不返回它）")
    ok(G_EXP not in json.dumps(gg, ensure_ascii=False),
       "feat:groups 响应里不再出现实验群 ID（raw 也按当前账号重写）")

    summ = client.get("/api/summary").json()
    ok(_ids_summary(client) == [G_MAIN], "/api/summary：groups 列表只有正式群")
    ok({x["group"] for x in summ["items"]} == {G_MAIN},
       "/api/summary：实验群的历史摘要被隐藏（不报错）")

    kb = client.get("/api/kb").json()
    kb_groups = {r.get("group_id") for r in kb["items"]}
    ok(kb_groups == {G_MAIN, ""}, "/api/kb：只有正式群 + 全局条目（实验群知识不出现）")
    blocks = client.get("/api/kb/blocks").json()
    block_groups = {x["group_id"] for x in blocks.get("scopes") or []}
    ok(G_EXP not in block_groups, "/api/kb/blocks：群范围分布里没有实验群")

    hist = client.get("/api/game/history?group_id=" + G_EXP)
    ok(hist.status_code == 200 and hist.json()["count"] == 0
       and hist.json()["known"] is False, "/api/game/history：实验群历史隐藏为空（不报错）")

    feat = client.get("/api/game/features?group_id=" + G_EXP)
    ok(feat.status_code == 404 and "不在群" in feat.json().get("detail", ""),
       "/api/game/features：当前账号不在的群 -> 明确 404")

    raw_before = store.kv["feat:groups"]
    bad = client.post("/api/game/groups", json={"group_id": G_EXP, "on": True})
    ok(bad.status_code == 400 and "当前账号不在" in bad.json().get("detail", ""),
       "写 feat:groups：当前账号不在的群 -> 400 明确错误")
    ok(store.kv["feat:groups"] == raw_before, "被拒的写没有落库（feat:groups 原样）")
    bad2 = client.post("/api/game/features", json={"group_id": G_EXP, "key": "dice", "on": False})
    ok(bad2.status_code == 400 and "当前账号不在" in bad2.json().get("detail", ""),
       "写 feat:per：当前账号不在的群 -> 400")
    bad3 = client.post("/api/game/reset", json={"group_id": G_EXP})
    ok(bad3.status_code == 400 and "当前账号不在" in bad3.json().get("detail", ""),
       "清空当前局：当前账号不在的群 -> 400")
    bad4 = client.put("/api/summary", json={"group": G_EXP, "text": "改实验群"})
    ok(bad4.status_code == 400 and "当前账号不在" in bad4.json().get("detail", ""),
       "PUT summary：当前账号不在的群 -> 400")

    good = client.post("/api/game/groups", json={"group_id": G_MAIN, "on": True})
    ok(good.status_code == 200 and [g["group_id"] for g in good.json()["groups"]] == [G_MAIN],
       "写 feat:groups：当前账号自己的群 -> 200，返回视图仍只有 1 群")
    return app, client, store


# ------------------------------------------------------------------ (c) 热切
def case_hot_switch(app, client, new_cfg, bro_cfg):
    print("\n3) 热切：群列表跟着账号变（rebind + 缓存失效）")
    ok(_ids_status(client) == [G_MAIN], "切前：new 看到 1 群（已进响应缓存）")
    r = _webapp.rebind_account_state(app, cfg=bro_cfg, account_id="brother", generation=2)
    ok(r.get("ok") is True and "cfg" in r.get("changed", [])
       and r.get("cache_cleared", 0) > 0, "rebind_account_state：换 cfg + 清响应缓存")
    ok(set(_ids_status(client)) == {G_EXP, G_MAIN}, "热切后 /api/status：账号甲 2 群")
    ok(set(_ids_groups(client)) == {G_EXP, G_MAIN}, "热切后 /api/groups：账号甲 2 群")
    ok(set(_ids_game_stats(client)) == {G_EXP, G_MAIN}, "热切后 /api/game/stats：账号甲 2 群")
    ok(set(_ids_game_groups(client)) == {G_EXP, G_MAIN}, "热切后 /api/game/groups：账号甲 2 群")
    r2 = _webapp.rebind_account_state(app, cfg=new_cfg, account_id="new", generation=3)
    ok(r2.get("ok") is True and _ids_status(client) == [G_MAIN],
       "再切回 new：群列表立刻回到 1 群（缓存没有串号）")


def case_brother(bro_cfg):
    print("\n4) 账号 brother（弟）：所有页面都看到 2 群")
    app, client = _make_app(bro_cfg, FakeStore())
    ok(set(_ids_status(client)) == {G_EXP, G_MAIN}, "/api/status：2 群")
    ok(set(_ids_groups(client)) == {G_EXP, G_MAIN}, "/api/groups：2 群")
    ok(set(_ids_game_stats(client)) == {G_EXP, G_MAIN}, "/api/game/stats：2 群")
    ok(set(_ids_game_groups(client)) == {G_EXP, G_MAIN}, "/api/game/groups：2 群")
    ok(set(_ids_summary(client)) == {G_EXP, G_MAIN}, "/api/summary：2 群")
    kb = client.get("/api/kb").json()
    ok({r.get("group_id") for r in kb["items"]} == {G_EXP, G_MAIN, ""},
       "/api/kb：2 群 + 全局都在")

    ok(_ids_status(client) == [G_EXP, G_MAIN], "/api/status：顺序跟随 accounts.json（实验群在前）")


# ------------------------------------------------------------------ (e) 无账号 + 旧写行为
def case_no_account(glob_cfg):
    print("\n5) 无账号（默认启动/老调用）：回落全局旧行为")
    store = FakeStore()
    store.kv["bj:g:" + G_KV] = json.dumps({"v": 1, "player": "乙", "seat": [], "turn": "p"})
    app, client = _make_app(glob_cfg, store)
    ok(set(_ids_status(client)) == {G_EXP, G_MAIN}, "/api/status：全局 2 群（web.group_ids 也照旧并入）")
    ok(set(_ids_groups(client)) == {G_EXP, G_MAIN}, "/api/groups：全局 2 群")
    ok(G_KV in _ids_game_stats(client),
       "/api/game/stats：无账号时 kv 里出现过的群照旧兜进来（旧行为不变）")
    gg = client.get("/api/game/groups").json()
    ok(gg.get("scope") == "global" and G_EXP in json.dumps(gg, ensure_ascii=False),
       "/api/game/groups：无账号时 scope=global，别的群的配置照旧可读（旧行为）")
    res = client.post("/api/game/groups", json={"group_id": G_KV, "on": True})
    ok(res.status_code == 200, "写 feat:groups：无账号时 kv 里出现过的群仍可写（旧行为不变）")


# ------------------------------------------------------------------ 前端兜底（隐藏而非报错）
def case_frontend():
    print("\n6) 前端：群列表全部来自接口；选中的群被移除时隐藏/回落，不报错")
    js = web_js_text(BASE / "admin" / "web")
    ok(G_MAIN not in js, "app.js 没有写死群 ID（群列表只来自接口）")
    ok("if (!hit) { GAME.sel = list[0].group_id; hit = list[0]; }" in js,
       "群内玩法：选中的群不在列表里 -> 回落到第一个群（隐藏而非报错）")
    ok("return g.group_id === DASH.sel; })) { return DASH.sel; }" in js
       and "if (list.length) { dashSelRemember(''); }" in js,
       "首页：本地存的选中群被移除 -> 作废并回落默认群（不报错）")


# ------------------------------------------------------------------ main
def main():
    tmp = Path(tempfile.mkdtemp(prefix="wxb-group-scope-"))
    try:
        env = _make_env(tmp)
        new_cfg, bro_cfg, glob_cfg = case_authority(env)
        app, client, _store = case_new_account(new_cfg)
        case_hot_switch(app, client, new_cfg, bro_cfg)   # 复用同一个 app（缓存/重绑被测到）
        case_brother(bro_cfg)
        case_no_account(glob_cfg)
        case_frontend()
    finally:
        if str(tmp).startswith(str(Path(tempfile.gettempdir()).resolve())):
            shutil.rmtree(tmp, ignore_errors=True)
    total = RESULTS["pass"] + RESULTS["fail"]
    print("\n%s 共 %d 项（通过 %d / 失败 %d）"
          % ("[OK]" if not RESULTS["fail"] else "[FAIL]", total, RESULTS["pass"], RESULTS["fail"]))
    return 0 if not RESULTS["fail"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
