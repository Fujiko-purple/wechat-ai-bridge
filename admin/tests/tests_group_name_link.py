# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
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

_TMP = Path(tempfile.mkdtemp(prefix="grp-name-link-")).resolve()
os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "v2data")
_SAVED_ENV = {k: os.environ.pop(k, None) for k in ("BOT_USE_SELECTED", "BOT_ACCOUNT")}

import admin.webapp as _webapp                             # noqa: E402
import prompts.persona_store as _persona_store              # noqa: E402
from accounts.group_authority import LoadedConfig, mark_config  # noqa: E402
from app import group_names as GN                           # noqa: E402

RESULTS = {"pass": 0, "fail": 0}

G_MAIN = "10003@chatroom"
G_EXP = "10006@chatroom"
G_KV = "777@chatroom"
ALIAS_MAIN = "正式群"
ALIAS_EXP = "实验群"
REAL_MAIN = "摸鱼大本营"
REAL_EXP = "深度学习交流"
NEW_MAIN = "摸鱼大本营 2.0"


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
    return path


class FakeReader:


    def __init__(self, sessions):
        self._sessions = sessions

    def sessions(self):
        return self._sessions

    def set_sessions(self, sessions):
        self._sessions = sessions


class FakeStore:
    def __init__(self):
        self.kv = {}

    def kv_list(self, prefix=""):
        return [{"key": k, "value": v} for k, v in self.kv.items() if str(k).startswith(prefix)]

    def kv_get(self, key, default=""):
        return self.kv.get(key, default)

    def kv_set(self, key, value):
        self.kv[key] = value

    def count(self, group_id=None):
        return 0

    def kb_list(self, group_id="", category=None, enabled_only=False):
        return []

    def kb_categories(self, group_ids=None):
        return []


def _sessions(real_main=REAL_MAIN, real_exp=REAL_EXP):
    out = [{"id": G_MAIN, "display_name": real_main, "is_group": True}]
    if real_exp is not None:
        out.append({"id": G_EXP, "display_name": real_exp, "is_group": True})
    return out


def _make_app(tmp: Path):
    """假配置 + 假注册表 + 假 store；群名 reader 注入进程级 resolver。"""
    legacy = tmp / "legacy"
    registry = tmp / "data" / "accounts.json"
    _write(legacy / "config.yaml", """bot:
  name: "公共机器人"
  group_name_refresh_sec: 300
  groups:
    - id: "%s"
      label: "%s"
      sandbox: false
    - id: "%s"
      label: "%s"
      sandbox: true
web:
  host: "127.0.0.1"
  port: 8787
  stickers_dir: "%s/stickers"
  features_file: "%s/features.json"
  ai_settings_file: "%s/ai_settings.json"
accounts:
  registry_path: "%s"
""" % (G_MAIN, ALIAS_MAIN, G_EXP, ALIAS_EXP,
       str(tmp).replace("\\", "/"), str(tmp).replace("\\", "/"),
       str(tmp).replace("\\", "/"), str(registry).replace("\\", "/")))
    _write(registry, json.dumps({
        "schema": "accounts.v1", "selected": "new",
        "accounts": {"new": {
            "id": "new", "subject_id": "wxid_new", "display_name": "助手乙",
            "enabled": True,
            "groups": [{"id": G_MAIN, "label": ALIAS_MAIN, "sandbox": False},
                       {"id": G_EXP, "label": ALIAS_EXP, "sandbox": True}],
            "sources": [], "secrets": [],
        }},
    }, ensure_ascii=False, indent=2))

    cfg = LoadedConfig({
        "web": {"host": "127.0.0.1", "port": 8787,
                "stickers_dir": str(tmp / "stickers"),
                "features_file": str(tmp / "features.json"),
                "ai_settings_file": str(tmp / "ai_settings.json")},
        "bot": {"name": "公共机器人", "group_name_refresh_sec": 300,
                "groups": [{"id": G_MAIN, "label": ALIAS_MAIN, "sandbox": False},
                           {"id": G_EXP, "label": ALIAS_EXP, "sandbox": True}]},
        "ai": {},
        "accounts": {"registry_path": str(registry)},
    })
    cfg = mark_config(cfg, account_id="new", base_dir=str(legacy),
                      registry_path=str(registry))

    # 群名：配置别名先塞进 resolver，再注入 reader 并 refresh 一次
    GN.get_resolver().set_labels({G_MAIN: ALIAS_MAIN, G_EXP: ALIAS_EXP})
    reader = FakeReader(_sessions())
    GN.get_resolver().set_reader(reader)
    asyncio.run(GN.get_resolver().refresh(reason="test"))

    old_seed = _webapp._seed_persona
    _webapp._seed_persona = lambda *a, **k: None
    try:
        app = _webapp.create_app(FakeStore(), None, cfg)
    finally:
        _webapp._seed_persona = old_seed
    app.state.account_id = "new"
    app.state.account_switch_stops = []
    return app, TestClient(app, base_url="http://127.0.0.1"), reader


def _labels(items, key="group_id"):
    return {x.get(key): x.get("label") for x in (items or [])}


def main():
    old_persona = _persona_store.read_live
    _persona_store.read_live = lambda: ""
    try:
        tmp = _TMP
        app, client, reader = _make_app(tmp)


        print("\n1) 真实群名优先：所有接口都显示微信里的名字")
        st = client.get("/api/status?fresh=1").json()
        ok(st.get("group_label") == REAL_MAIN,
           "/api/status.group_label = 真实群名（不是配置别名「%s」）" % ALIAS_MAIN)
        status_labels = _labels(st.get("groups"))
        ok(status_labels.get(G_MAIN) == REAL_MAIN and status_labels.get(G_EXP) == REAL_EXP,
           "/api/status.groups 两个群都是真实群名")
        ok(ALIAS_MAIN not in (status_labels.get(G_MAIN),), "配置别名没有盖住真实群名")

        grp = client.get("/api/groups?fresh=1").json()
        ok(_labels(grp.get("items")).get(G_MAIN) == REAL_MAIN,
           "/api/groups 的 label = 真实群名")
        ok(grp["items"][0].get("name") == REAL_MAIN,
           "/api/groups 的兼容字段 name 也同步（旧前端不落后）")

        game = client.get("/api/game/groups").json()
        ok(_labels(game.get("groups")).get(G_MAIN) == REAL_MAIN,
           "/api/game/groups 的 label = 真实群名")

        kb = client.get("/api/kb").json()
        kb_scope = {g["id"]: g["label"] for g in (kb.get("account_scope") or {}).get("groups") or []}
        ok(kb_scope.get(G_MAIN) == REAL_MAIN and kb_scope.get(G_EXP) == REAL_EXP,
           "/api/kb 的 account_scope 群名 = 真实群名（以前用配置别名）")

        # ============ 2. 别名 / 群 ID 兜底 ============
        print("\n2) 拿不到真实群名时才用配置别名，再没有就用群 ID")
        GN.get_resolver().note_name(G_KV, "")          # 空值忽略
        st2 = client.get("/api/status?fresh=1").json()
        ok(_labels(st2.get("groups")).get(G_MAIN) == REAL_MAIN,
           "只有别名配置时仍优先真实群名")

        reader.set_sessions(_sessions(real_exp=None))
        asyncio.run(GN.get_resolver().refresh(reason="test-missing"))
        st3 = client.get("/api/status?fresh=1").json()
        ok(_labels(st3.get("groups")).get(G_EXP) == REAL_EXP,
           "sessions 偶发缺这个群 -> 保留上一次真实群名（不倒退成别名）")

        ok(GN.resolve("888@chatroom", fallback="新群别名") == "新群别名",
           "没有真实群名 -> 用调用方给的配置别名")
        ok(GN.resolve("888@chatroom", fallback="") == "888@chatroom",
           "连别名都没有 -> 回落群 ID（绝不显示空白）")

        # ============ 3. 群改名 -> 接口立刻新名 ============
        print("\n3) sessions 返回新群名 -> 接口立刻新名（不用等缓存过期）")
        ver_before = client.get("/api/status").json().get("group_names_version")
        reader.set_sessions(_sessions(real_main=NEW_MAIN))
        asyncio.run(GN.get_resolver().refresh(reason="test-rename"))
        st5 = client.get("/api/status").json()          # 注意：**没有 ?fresh=1**
        ok(_labels(st5.get("groups")).get(G_MAIN) == NEW_MAIN,
           "/api/status（无 fresh）group_label 立刻是新名（label 实时重算，不冻在 5 秒缓存里）")
        ok(st5.get("group_label") == NEW_MAIN, "/api/status.group_label 也是新名")
        grp2 = client.get("/api/groups?fresh=1").json()
        ok(_labels(grp2.get("items")).get(G_MAIN) == NEW_MAIN,
           "/api/groups?fresh=1 也是新名")
        off = client.get("/api/groups").json()          # 10 秒缓存里那份是旧的，但版本号能提醒前端
        ok(off.get("group_names_version") != ver_before,
           "/api/groups 带上 group_names_version（缓存命中也能看出群名变过）")

        # ============ 4. 版本号 ============
        print("\n4) group_names_version：群名/别名变化都 +1，status 与 groups 同源")
        v1 = client.get("/api/status").json()["group_names_version"]
        reader.set_sessions(_sessions(real_main=NEW_MAIN + " 三"))
        asyncio.run(GN.get_resolver().refresh(reason="test-rename2"))
        v2 = client.get("/api/status").json()["group_names_version"]
        ok(v2 > v1, "群改名 -> 版本号 +1（前端据此重拉群列表）")
        ok(client.get("/api/groups?fresh=1").json().get("group_names_version") == v2,
           "/api/groups 与 /api/status 的版本号同源")
        GN.get_resolver().set_label(G_MAIN, "别名改过了")
        v3 = client.get("/api/status").json()["group_names_version"]
        ok(v3 > v2, "配置别名变化也 +1（拿不到真实名时显示的是别名）")
        GN.get_resolver().set_label(G_MAIN, ALIAS_MAIN)

        # ============ 5. 收到带群名的消息 ============
        print("\n5) 收到带群名的消息（note_message）也触发更新")
        v4 = GN.get_resolver().version
        got = GN.note_message({"sessionId": G_EXP, "room_name": "临时改名群"})
        ok(got == "临时改名群", "note_message 收下了消息里的群名")
        ok(GN.get_resolver().version > v4, "note_message 让版本号 +1（前端会重拉）")
        st6 = client.get("/api/status").json()
        ok(_labels(st6.get("groups")).get(G_EXP) == "临时改名群",
           "/api/status 立刻显示消息里带来的新群名")

        # ============ 6. 前端静态断言 ============
        print("\n6) 前端静态断言：版本变了就重拉群列表")
        js = web_js_text(BASE / "admin" / "web")
        ok("group_names_version" in js and "S.gnVer" in js,
           "app.js 读 /api/status.group_names_version 并记住版本")
        ok("loadGroups(true)" in js and "S.gnBusy" in js,
           "版本变化 -> loadGroups(true)（绕过后端 10 秒缓存）+ 防重入")
        ok("groupLabel(g)" in js,
           "前端群名展示统一走 groupLabel(g)（标签由后端解析好）")
    finally:
        _persona_store.read_live = old_persona
        for key, value in _SAVED_ENV.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    print("")
    print("[%s] 共 %d 项检查通过，%d 项失败"
          % ("OK" if RESULTS["fail"] == 0 else "FAIL", RESULTS["pass"], RESULTS["fail"]))
    return 0 if RESULTS["fail"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
