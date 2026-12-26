# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

# 必须在 import app.bot **之前**清掉开关：否则模块会按真的 data/accounts.json 选号
_SAVED_ENV = {k: os.environ.pop(k, None) for k in ("BOT_USE_SELECTED", "BOT_ACCOUNT")}

import admin.webapp as _webapp                               # noqa: E402
import app.bot as bot                                        # noqa: E402
from access.sender import (                                  # noqa: E402
    ERR_ACCOUNT_NOT_READY, ERR_NOT_LOGGED_IN, ManualSender,
)
from accounts import Account, Source                         # noqa: E402
from app import readonly as ro                                # noqa: E402

RESULTS = {"pass": 0, "fail": 0}


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


class FakeSender:
    """替身发送通道：记录调用次数，任何真发送都走不到。"""

    mode = "fake"
    bot_name = "测试机器人"

    def __init__(self):
        self.calls = []

    async def send_text(self, group_id, text):
        self.calls.append(("text", group_id, text))
        return True

    async def send_image(self, group_id, path):
        self.calls.append(("image", group_id, path))
        return True


async def _noop_detect_active(**kwargs):
    return ""


def _write_registry(path: Path, accounts: dict, selected=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": "accounts.v1", "selected": selected,
                                "accounts": accounts}, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def _acct(subject, source_dir, display="号"):
    return {
        "subject_id": subject, "display_name": display, "state": "locked",
        "handle_generation": 1, "enabled": True, "groups": [], "secrets": [],
        "sources": [{"id": "s-" + display, "role": "session",
                     "location": str(source_dir), "read_mode": "live-ro"}],
    }


class Harness:
    """保存/恢复 bot 的全局钩子，让每个场景独立。"""

    def __init__(self):
        self.saved = {}
        self.login = ""
        self._old_detect_logged_in = ro.detect_logged_in

    def __enter__(self):
        self.saved = {
            "detect_active_account": bot.detect_active_account,
            "_bot_use_selected": bot._bot_use_selected,
            "_switch_registry_path": bot._switch_registry_path,
            "sender": bot.sender,
            "BOT": bot.BOT,
            "_WEBAPP_APP": bot._WEBAPP_APP,
            "_BOOT_ACCOUNT_ID": bot._BOOT_ACCOUNT_ID,
            "_READONLY_GATE": bot._READONLY_GATE,
            "_LAST_ACCT_CHECK": bot._LAST_ACCT_CHECK,
            "_ACTIVE_ACCOUNT": bot._ACTIVE_ACCOUNT,
            "logged_in_account": bot.logged_in_account,
            "weflow_account": bot.weflow_account,
        }
        bot.detect_active_account = _noop_detect_active
        bot._bot_use_selected = lambda: True
        bot._WEBAPP_APP = None
        bot._BOOT_ACCOUNT_ID = ""
        bot._READONLY_GATE = None
        bot._LAST_ACCT_CHECK = 0.0
        bot._ACTIVE_ACCOUNT = ""
        ro.detect_logged_in = lambda: self.login
        return self

    def __exit__(self, *exc):
        for name, value in self.saved.items():
            setattr(bot, name, value)
        ro.detect_logged_in = self._old_detect_logged_in
        return False

    def boot(self, registry_path: Path, login: str, app=None, sender=None):
        self.login = login
        bot._switch_registry_path = lambda: Path(registry_path)
        bot.sender = sender or FakeSender()
        bot._WEBAPP_APP = app
        asyncio.run(bot.check_account())
        return bot.sender


def _make_app(tmp: Path, registry_path: Path):
    """只造管理台 app（store/brain=None），不启动 uvicorn / 机器人。"""
    cfg = {
        "web": {"host": "127.0.0.1", "port": 8787,
                "stickers_dir": str(tmp / "stickers_empty")},
        "bot": {"name": "测试机器人", "groups": []},
        "ai": {},
        "accounts": {"registry_path": str(registry_path)},
    }
    old_seed = _webapp._seed_persona
    _webapp._seed_persona = lambda *a, **k: None
    try:
        return _webapp.create_app(None, None, cfg)
    finally:
        _webapp._seed_persona = old_seed


def _status(app):
    from fastapi.testclient import TestClient
    client = TestClient(app, base_url="http://127.0.0.1")
    res = client.get("/api/status")
    return res.status_code, (res.json() if res.status_code == 200 else res.text)


def main():
    tmp = Path(tempfile.mkdtemp(prefix="wxb-readonly-"))
    db_a = tmp / "db_a"
    db_b = tmp / "db_b"
    db_a.mkdir()
    db_b.mkdir()
    acc_a = _acct("wxid_a", db_a, "A")
    acc_b = _acct("wxid_b", db_b, "B")

    print("\n1) 登录号匹配某账号 -> ready 正常启动")
    reg = tmp / "match.json"
    _write_registry(reg, {"a": acc_a, "b": acc_b}, selected="b")
    app1 = SimpleNamespace(state=SimpleNamespace())
    with Harness() as h:
        sender = h.boot(reg, "wxid_a", app=app1)
        check(bot._BOOT_ACCOUNT_ID == "a", "进程账号 = 匹配到的 a（不强制 selected=b）")
        check(bot._READONLY_GATE.status()["readonly"] is False, "发送闸判定 ready")
        check(isinstance(sender, ro.ReadonlySender), "sender 被只读闸包装（开关打开时恒包）")
        check(asyncio.run(sender.send_text("g1", "hi")) is True, "ready 时允许发送")
        check(sender.inner.calls and sender.inner.calls[0][0] == "text",
              "内层通道真的被调用 1 次")
        check(getattr(app1.state, "readonly", None) is False, "app.state.readonly=False")
        check(getattr(app1.state, "account_id", "") == "a", "app.state.account_id=a")

    print("\n2) 登录号匹配不到 -> 只读启动，不退出")
    reg = tmp / "nomatch.json"
    _write_registry(reg, {"a": acc_a, "b": acc_b}, selected="b")
    app2 = SimpleNamespace(state=SimpleNamespace())
    with Harness() as h:
        exited = None
        try:
            sender = h.boot(reg, "wxid_not_in_registry", app=app2)
        except SystemExit as exc:                            # 不该发生
            sender, exited = FakeSender(), exc.code
        check(exited is None, "check_account 没有 sys.exit（进程继续起）")
        st = bot._READONLY_GATE.status()
        check(st["readonly"] is True, "发送闸判定只读")
        check(st["readonly_reason"] == ro.REASON_NO_MATCHING_ACCOUNT,
              "reason=no_matching_account")
        check(st["login_state"] == "locked", "login_state=locked")
        check(bot._BOOT_ACCOUNT_ID == "b", "只读时进程账号 = selected b")
        check(asyncio.run(sender.send_text("g1", "hi")) is False, "只读时 send_text 返回 False")
        check(asyncio.run(sender.send_image("g1", "x.png")) is False, "只读时 send_image 返回 False")
        check(sender.inner.calls == [], "内层通道 0 次调用（消息没发出去）")
        check(getattr(app2.state, "readonly", None) is True, "app.state.readonly=True")
        check(getattr(app2.state, "readonly_reason", "") == "no_matching_account",
              "app.state.readonly_reason 显式记录原因")

    print("\n3) 未登录 -> 只读")
    reg = tmp / "nologin.json"
    _write_registry(reg, {"a": acc_a}, selected="a")
    app3 = SimpleNamespace(state=SimpleNamespace())
    with Harness() as h:
        sender = h.boot(reg, "", app=app3)
        st = bot._READONLY_GATE.status()
        check(st["readonly"] is True, "只读")
        check(st["readonly_reason"] == ro.REASON_NOT_LOGGED_IN, "reason=not_logged_in")
        check(st["login_state"] == "not_logged_in", "login_state=not_logged_in")
        check(st["account"] == "a", "进程账号 = selected a")
        check(asyncio.run(sender.send_text("g1", "hi")) is False, "发送被拒")
        check(sender.inner.calls == [], "内层通道 0 次调用")

    print("\n4) accounts 空 -> 只读（且不因后来补账号而放行）")
    reg = tmp / "empty.json"
    _write_registry(reg, {}, selected=None)
    app4 = SimpleNamespace(state=SimpleNamespace())
    with Harness() as h:
        sender = h.boot(reg, "", app=app4)
        st = bot._READONLY_GATE.status()
        check(st["readonly"] is True, "只读")
        check(st["readonly_reason"] == ro.REASON_NO_ACCOUNTS, "reason=no_accounts")
        check(st["account"] == "", "没有可绑定账号（account 为空）")
        # 启动后凭空补一个账号 + 登录号 -> strict_expected 仍然拒绝
        _write_registry(reg, {"late": _acct("wxid_late", db_a, "Late")}, selected="late")
        h.login = "wxid_late"
        check(bot._READONLY_GATE.status()["readonly"] is True,
              "后来补账号 + 登录 -> 仍然只读（进程没绑定过账号）")
        check(asyncio.run(sender.send_text("g1", "hi")) is False, "发送仍被拒")
        check(sender.inner.calls == [], "内层通道 0 次调用")

    print("\n5) account_still_ok：只读时暂停回复")
    reg5 = tmp / "still.json"
    _write_registry(reg5, {"a": acc_a, "b": acc_b}, selected="a")
    with Harness() as h:
        h.login = ""
        bot._switch_registry_path = lambda: reg5
        bot._BOOT_ACCOUNT_ID = "a"
        bot._READONLY_GATE = ro.ReadonlyGate(reg5, "a")
        bot._LAST_ACCT_CHECK = 0.0
        check(asyncio.run(bot.account_still_ok()) is False, "只读 -> False（调模型前停）")
        h.login = "wxid_a"
        bot._LAST_ACCT_CHECK = 0.0
        check(asyncio.run(bot.account_still_ok()) is True,
              "登录号回到进程账号 -> True（自动恢复）")

    print("\n6) access.sender 硬闸：locked / 登录号不匹配一律拒绝")
    with Harness():
        locked = Account(id="a", subject_id="wxid_a", state="locked",
                         sources=[Source(id="s", role="session", location=str(db_a))])
        res = asyncio.run(ManualSender(locked, logged_in=lambda: "wxid_a")
                          .send_text("g1", "hi"))
        check(res.ok is False and res.error_code == ERR_ACCOUNT_NOT_READY,
              "locked -> account_not_ready（不发送）")
        ready = Account(id="a", subject_id="wxid_a", state="ready",
                        sources=[Source(id="s", role="session", location=str(db_a))])
        res2 = asyncio.run(ManualSender(ready, logged_in=lambda: "wxid_b")
                           .send_text("g1", "hi"))
        check(res2.ok is False and res2.error_code == ERR_NOT_LOGGED_IN,
              "ready 但登录号不一致 -> not_logged_in（拒绝串号）")
        res3 = asyncio.run(ManualSender(ready, logged_in=lambda: "wxid_a")
                           .send_text("g1", "hi"))
        check(res3.ok is True, "ready + 登录号一致 -> 放行（硬闸不是一刀切）")

    print("\n7) 不设 BOT_USE_SELECTED：旧守卫逐字保持（不匹配 exit 2 / 匹配放行）")
    with Harness() as h:
        bot._bot_use_selected = lambda: False
        bot.BOT = {"expected_wxid": "wxid_a"}
        bot.logged_in_account = lambda: "wxid_other"
        bot.weflow_account = lambda: ""
        bot._ACTIVE_ACCOUNT = ""
        try:
            h.boot(reg, "", sender=FakeSender())
            code = None
        except SystemExit as exc:
            code = exc.code
        check(code == 2, "旧守卫：登录号不匹配 -> SystemExit(2)")
        bot._ACTIVE_ACCOUNT = ""
        bot.logged_in_account = lambda: "wxid_a"
        try:
            h.boot(reg, "", sender=FakeSender())
            code2 = None
        except SystemExit as exc:
            code2 = exc.code
        check(code2 is None, "旧守卫：登录号匹配 -> 正常返回（绝不进只读分支）")
        check(not isinstance(bot.sender, ro.ReadonlySender),
              "不设开关时 sender 不被只读闸包装（默认行为不变）")

    print("\n8) /api/status：新增 login_state / readonly / readonly_reason / account")
    reg = tmp / "status.json"
    _write_registry(reg, {"a": acc_a, "b": acc_b}, selected="a")
    app_s = _make_app(tmp, reg)
    with Harness() as h:
        h.boot(reg, "", app=app_s)                       # 未登录 -> 只读
        code, data = _status(app_s)
        check(code == 200, "GET /api/status -> 200")
        check(data.get("login_state") == "not_logged_in", "login_state=not_logged_in")
        check(data.get("readonly") is True, "readonly=True")
        check(data.get("readonly_reason") == "not_logged_in", "readonly_reason=not_logged_in")
        check(data.get("account") == "a", "account=进程账号 a")
        check(data.get("readonly_guard") is True, "readonly_guard=True（前端才认这些字段）")
        check(data.get("boot_readonly_reason") == "not_logged_in",
              "boot_readonly_reason 暴露 app.state 的记录")
        # 缓存命中路径也要现算（第二次请求）
        code2, data2 = _status(app_s)
        check(code2 == 200 and data2.get("readonly") is True, "缓存命中仍返回只读字段")

    app_r = _make_app(tmp, reg)
    with Harness() as h:
        h.boot(reg, "wxid_b", app=app_r)                 # 登录 b（selected=a）-> ready
        code, data = _status(app_r)
        check(code == 200, "ready 场景 GET /api/status -> 200")
        check(data.get("login_state") == "ready", "login_state=ready")
        check(data.get("readonly") is False, "readonly=False")
        check(data.get("readonly_reason") == "", "readonly_reason 为空")
        check(data.get("account") == "b", "account=登录匹配到的 b")
        check(data.get("readonly_guard") is True, "ready 场景 readonly_guard=True")

    print("\n9) 默认模式（不设开关）：/api/status 不谎报只读")
    empty_reg = tmp / "default_empty.json"
    _write_registry(empty_reg, {}, selected=None)
    app_d = _make_app(tmp, empty_reg)
    with Harness():
        code, data = _status(app_d)
        check(code == 200, "默认模式 GET /api/status -> 200")
        check(data.get("readonly") is False, "默认模式 readonly=False（没有只读闸）")
        check(data.get("readonly_guard") is False, "默认模式 readonly_guard=False（前端走旧渲染）")
        check(data.get("readonly_reason") == "", "默认模式 readonly_reason 为空")
        check(data.get("login_state") == "not_logged_in",
              "login_state 仍照实反映 accounts（没登录）")

    print("\n10) 空账号 + 开关打开：/api/status 仍报只读 no_accounts")
    app_e = _make_app(tmp, empty_reg)
    with Harness() as h:
        h.boot(empty_reg, "", app=app_e)
        code, data = _status(app_e)
        check(code == 200, "空账号只读 GET /api/status -> 200")
        check(data.get("readonly") is True, "readonly=True")
        check(data.get("readonly_reason") == "no_accounts", "readonly_reason=no_accounts")
        check(data.get("readonly_guard") is True, "空账号只读 readonly_guard=True")
        check(data.get("account") == "", "account 为空")

    # 收尾：恢复环境变量，避免同进程其它套件被带偏
    for key, value in _SAVED_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value

    total = RESULTS["pass"] + RESULTS["fail"]
    print("\n" + "=" * 60)
    print("[%s] 共 %d 项检查：%d 通过，%d 失败"
          % ("OK" if not RESULTS["fail"] else "FAIL", total,
             RESULTS["pass"], RESULTS["fail"]))
    return 0 if not RESULTS["fail"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
