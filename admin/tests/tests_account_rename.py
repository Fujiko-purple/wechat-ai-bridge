# -*- coding: utf-8 -*-

from __future__ import annotations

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

_TMP = Path(tempfile.mkdtemp(prefix="acct-rename-")).resolve()
os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "v2data")
os.environ["BOT_ACCOUNT"] = "new"
_SAVED_ENV = {k: os.environ.pop(k, None) for k in ("BOT_USE_SELECTED",)}

import admin.webapp as _webapp                             # noqa: E402
import prompts.persona_store as _persona_store              # noqa: E402
import accounts.identity as _identity                       # noqa: E402
from accounts.group_authority import LoadedConfig, mark_config  # noqa: E402

RESULTS = {"pass": 0, "fail": 0}

G_MAIN = "10003@chatroom"
CFG_BOT_NAME = "旧配置名"
NEW_NAME = "新昵称"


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
    return path


def _read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


class FakeStore:
    """只实现 /api/status + /api/kb 用到的只读接口。"""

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


def _registry():
    return {
        "schema": "accounts.v1",
        "selected": "new",
        "accounts": {
            "new": {
                "id": "new", "subject_id": "wxid_new", "display_name": "助手乙",
                "enabled": True, "groups": [{"id": G_MAIN, "label": "正式群",
                                             "sandbox": False}],
                "sources": [], "secrets": [],
            },
            "blank": {
                "id": "blank", "subject_id": "wxid_blank", "display_name": "",
                "enabled": True, "groups": [],
                "sources": [], "secrets": [],
            },
        },
    }


def _make_app(tmp: Path):
    reg = _write_json(tmp / "data" / "accounts.json", _registry())
    stickers = tmp / "stickers"
    stickers.mkdir(parents=True, exist_ok=True)
    cfg = LoadedConfig({
        "web": {"host": "127.0.0.1", "port": 8787,
                "stickers_dir": str(stickers),
                "features_file": str(tmp / "features.json"),
                "ai_settings_file": str(tmp / "ai_settings.json")},
        "bot": {"name": CFG_BOT_NAME, "groups": [{"id": G_MAIN, "label": "正式群",
                                                  "sandbox": False}]},
        "ai": {},
        "accounts": {"registry_path": str(reg)},
    }, account_id="new", base_dir=str(tmp / "legacy"), registry_path=str(reg))
    cfg = mark_config(cfg, account_id="new", base_dir=str(tmp / "legacy"),
                      registry_path=str(reg))
    old_seed = _webapp._seed_persona
    _webapp._seed_persona = lambda *a, **k: None      # 别碰真 data/persona.md
    try:
        app = _webapp.create_app(FakeStore(), None, cfg)
    finally:
        _webapp._seed_persona = old_seed
    app.state.account_id = "new"                      # 等价于 check_account 识别出的进程账号
    app.state.account_switch_stops = []
    return app, TestClient(app, base_url="http://127.0.0.1"), reg


def _accounts(client):
    return {a["id"]: a for a in client.get("/api/accounts").json()["accounts"]}


def case_frontend_static():
    """静态钉住前端的三条联动（行为测试之外，防止有人把显示点改回写死）。"""
    print("\n8) 前端静态断言：改名入口 / 表情库块名 / 账号名都读解析结果")
    html = (BASE / "admin" / "web" / "index.html").read_text(encoding="utf-8")
    js = web_js_text(BASE / "admin" / "web")
    ok('id="acctRenameBtn"' in html and 'id="acctRenameModal"' in html
       and 'id="acctRenameInput"' in html, "index.html 有改名按钮 / 弹窗 / 输入框")
    ok("function acctRenameOpen" in js and "function acctRenameSubmit" in js,
       "app.js 有改名动作（打开 + 提交）")
    ok("'/api/account/rename'" in js and "display_name: name" in js,
       "前端提交走 POST /api/account/rename（写 accounts.json）")
    ok("$('#acctRenameBtn').addEventListener" in js, "改名按钮真的绑了事件")
    ok("ST_BLOCK_LABEL.whale = (s.bot_name" in js,
       "表情库块名 = /api/status.bot_name + 「自设」（不写死）")
    ok("stWhaleLabel() + '发过 '" in js,
       "表情卡片的「X 发过 N 次」用 stWhaleLabel()（不写死名字）")
    ok("[data-acct-name]" in js and "el.textContent = name" in js,
       "人设页标题 / 左栏账号名都读 /api/accounts 的 display_name")
    ok("s.bot_trigger_name" in js and "S.triggerName" in js,
       "「怎么触发」的示例文案用触发名（config），不被显示名带偏")


def main():
    old_persona = _persona_store.read_live
    _persona_store.read_live = lambda: ""             # /api/status 的 persona_len 不读真文件
    try:
        tmp = _TMP
        app, client, reg = _make_app(tmp)

        # ============ 1. 改名前的基线 ============
        print("\n1) 改名前：display_name = 原昵称（config 旧名不出现）")
        rows = _accounts(client)
        ok(rows["new"]["display_name"] == "助手乙",
           "/api/accounts：display_name=原昵称（accounts.json 权威）")
        ok(rows["blank"]["display_name"] == CFG_BOT_NAME,
           "/api/accounts：display_name 为空 -> 回落 config.bot.name")
        st = client.get("/api/status").json()
        ok(st["bot_name"] == "助手乙", "/api/status.bot_name = 原昵称（不是 config 的旧配置名）")
        ok(st["bot_name"] != CFG_BOT_NAME, "旧的 config.bot.name 没有覆盖它")

        # ============ 2. 改名 ============
        print("\n2) POST /api/account/rename -> 全链路联动")
        raw_before = reg.read_bytes()
        res = client.post("/api/account/rename",
                          json={"account": "new", "display_name": "  " + NEW_NAME + "  "})
        ok(res.status_code == 200, "改名 HTTP 200")
        body = res.json()
        ok(body.get("ok") is True and body.get("display_name") == NEW_NAME,
           "响应 display_name = 新名（首尾空白已 strip）")
        ok(body.get("previous") == "助手乙" and body.get("changed") is True,
           "响应带 previous/changed")
        ok(body.get("bot_name") == NEW_NAME, "响应 bot_name 已是新名")
        ok(body.get("cache_cleared", 0) > 0, "响应说明清掉了响应缓存（status 5 秒缓存）")
        ok(reg.read_bytes() != raw_before, "accounts.json 真的写盘了")

        # ============ 3. 所有显示点 ============
        print("\n3) 所有显示点都变新名")
        rows = _accounts(client)
        ok(rows["new"]["display_name"] == NEW_NAME,
           "① /api/accounts -> 新名（账号下拉 / 左栏 / 人设页标题 data-acct-name 的来源）")
        st2 = client.get("/api/status").json()       # 注意：没有 ?fresh=1
        ok(st2["bot_name"] == NEW_NAME,
           "② /api/status.bot_name -> 新名（**没有 ?fresh=1**，缓存被当场作废）")
        ok(st2["bot_name"] != CFG_BOT_NAME, "config 的旧名没把它顶回去")

        stk = client.get("/api/stickers").json()
        scope = stk.get("scope") or {}
        ok(scope.get("display_name") == NEW_NAME,
           "③ 表情库块名来源 scope.display_name -> 新名（前端 ST_BLOCK_LABEL = 这个名字+「自设」）")
        ok(scope.get("account_id") == "new", "表情库归属仍是 new（改名不动账号 id）")

        kb = client.get("/api/kb").json()
        kb_scope = kb.get("account_scope") or {}
        ok(kb_scope.get("display_name") == NEW_NAME,
           "④ /api/kb 的 account_scope.display_name -> 新名")
        ok(kb_scope.get("account_id") == "new", "知识库范围仍是 new")

        # 人设页标题的来源与账号下拉同一份数据（前端 acctCurrentName -> display_name）
        ok(rows["new"]["display_name"] == st2["bot_name"] == scope.get("display_name"),
           "⑤ /api/accounts、/api/status、表情库归属**三处同名**（不再各显示各的）")

        # ============ 4. 幂等 / 没变不写盘 ============
        print("\n4) 名字没变：ok 但 changed=false（不重复写盘）")
        raw_now = reg.read_bytes()
        res2 = client.post("/api/account/rename",
                           json={"account": "new", "display_name": NEW_NAME})
        ok(res2.status_code == 200 and res2.json().get("changed") is False,
           "同名 -> 200 + changed=false")
        ok(reg.read_bytes() == raw_now, "同名不重复写盘（注册表字节不变）")

        # ============ 5. 失败契约 ============
        print("\n5) 失败契约：4xx 且注册表一个字节都不变")
        before_bad = reg.read_bytes()
        cases = [
            ({"account": "new", "display_name": ""}, 400, "invalid_display_name", "空名"),
            ({"account": "new", "display_name": "  "}, 400, "invalid_display_name", "全空白"),
            ({"account": "new", "display_name": "x" * 65}, 400, "invalid_display_name", "超长"),
            ({"account": "new", "display_name": "坏\n名字"}, 400, "invalid_display_name", "换行"),
            ({"account": "nope", "display_name": "X"}, 404, "account_not_found", "账号不存在"),
            ({"display_name": "X"}, 400, "bad_request", "缺 account"),
        ]
        for payload, code, key, label in cases:
            r = client.post("/api/account/rename", json=payload)
            ok(r.status_code == code and r.json().get("code") == key,
               "%s -> %d %s" % (label, code, key))
        ok(reg.read_bytes() == before_bad, "所有失败都没写盘（字节不变）")
        ok(_accounts(client)["new"]["display_name"] == NEW_NAME, "失败后显示名还是新名")

        # ============ 6. 默认等价：没有账号上下文 ============
        print("\n6) 默认等价：没有账号上下文 -> bot_name 仍是 config.bot.name")
        app.state.account_id = ""
        old_env = os.environ.pop("BOT_ACCOUNT", None)
        try:
            _webapp.invalidate_response_cache(app)
            st3 = client.get("/api/status").json()
            ok(st3["bot_name"] == CFG_BOT_NAME,
               "没有账号 -> /api/status.bot_name = config.bot.name（默认行为不变）")
        finally:
            if old_env is not None:
                os.environ["BOT_ACCOUNT"] = old_env

        # ============ 7. 进程内 sender 跟随（best-effort） ============
        print("\n7) 进程内已存在的 sender.bot_name 跟着改（hook/手动通道）")
        class _FakeSender:
            bot_name = "助手乙"
        fake = _FakeSender()
        app.state.runtime = type("R", (), {"sender": fake})()
        os.environ["BOT_ACCOUNT"] = "new"
        try:
            res4 = client.post("/api/account/rename",
                               json={"account": "new", "display_name": "小助手2"})
            ok(res4.status_code == 200 and res4.json().get("display_name") == "小助手2",
               "再改一次名成功")
            ok(fake.bot_name == "小助手2",
               "runtime.sender.bot_name 同步成新名（发送通道不再用旧名）")
            ok("runtime.sender" in (res4.json().get("live_updated") or []),
               "响应里写明同步了哪些活对象")
        finally:
            app.state.runtime = None
            os.environ["BOT_ACCOUNT"] = "new"
        case_frontend_static()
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
