# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import sys
import tempfile
import time
import types
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

# ---- 隔离：data root / 账号环境变量（必须在 import app.bot 之前）----
_TMP = Path(tempfile.mkdtemp(prefix="hot-e2e-"))
_OLD_DATA_ROOT = os.environ.get("WXBOT_DATA_ROOT")
os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "v2data")
_SAVED_ENV = {k: os.environ.pop(k, None) for k in ("BOT_USE_SELECTED", "BOT_ACCOUNT")}

import app.account_runtime as art                                  # noqa: E402
from access.switch import SwitchRejected, SwitchUnconfirmed        # noqa: E402
from accounts import Account, Registry, Source                     # noqa: E402
import app.bot as bot                                              # noqa: E402
from app import catchup as catchup_mod                             # noqa: E402
from app import digest_thread as digest_mod                        # noqa: E402
from app import limits as limits_mod                               # noqa: E402
from app import readonly as readonly_mod                           # noqa: E402
from admin import webapp as webapp_mod                             # noqa: E402
from admin.routers import _shared as shared_mod                    # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

RESULTS = {"pass": 0, "fail": 0}


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


# ------------------------------------------------------------------ 假对象
class FakeReader:
    def __init__(self, tag=""):
        self.tag = tag
        self.closed = 0
        self.sessions_calls = 0
        self.message_calls = 0

    async def aclose(self):
        self.closed += 1

    def sessions(self):
        self.sessions_calls += 1
        return []

    async def messages(self, gid, limit=100, offset=0):
        self.message_calls += 1
        return {"messages": [], "hasMore": False}


class FakeSender:
    def __init__(self, tag=""):
        self.tag = tag
        self.closed = 0
        self.mode = "manual"
        self.account_id = tag
        self.sent = []

    async def aclose(self):
        self.closed += 1

    async def send_text(self, group_id, text):
        self.sent.append((group_id, text))
        return True

    async def send_image(self, group_id, path):
        self.sent.append((group_id, path))
        return True


class FakeStore:
    def __init__(self):
        self.kv = {}

    def kv_get(self, key):
        return self.kv.get(key, "")

    def kv_set(self, key, value):
        self.kv[key] = value


class FakeState:
    def __init__(self, gid, alias="", sandbox=False):
        self.gid = gid
        self.alias = alias
        self.label = alias or gid
        self.sandbox = sandbox
        self.pending = {}
        self.last_id = 0
        self._cursor_rec = None
        self.last_sent_ts = 0.0

    def set_group_name(self, name):
        self.label = str(name or self.alias or self.gid)


class FakeBrain:
    def __init__(self, account_id, settings_path):
        self.account_id = account_id
        self._settings_path = settings_path
        self.persona_path = None
        self.sandbox_groups = set()
        self.model = "fake-model"
        self.store = None
        self._sticker_book = None


class FakeStickers:
    def __init__(self, folder):
        self.dir = str(folder)
        self.prefer_whale = True


class FakeDigest:
    """worker 替身：记录 start/stop，断言"旧停新起"而不真的起线程。"""

    def __init__(self, account_id):
        self.account_id = account_id
        self.starts = 0
        self.stops = 0
        self._running = False

    @property
    def running(self):
        return self._running

    def start(self):
        self.starts += 1
        self._running = True
        return True

    def stop(self):
        self.stops += 1
        self._running = False
        return True

    def join(self, timeout=None):
        return True

    def describe(self):
        return {"account_id": self.account_id, "running": self.running,
                "starts": self.starts, "stops": self.stops}


class MiniRuntime:
    """失败场景用的最小运行时（只实现 hot_switch 需要的接口）。"""

    def __init__(self, account, *, reader=None, sender=None, attached=False):
        self.account = account
        self.reader = reader
        self.sender = sender
        self.attached = attached
        self.running = False
        self.starts = 0
        self.stops = 0
        self.readers = [reader] if reader is not None else []
        self.senders = [sender] if sender is not None else []

    async def start(self):
        self.starts += 1
        self.running = True
        return self

    async def stop(self):
        self.stops += 1
        self.running = False
        for obj in self.readers + self.senders:
            close = getattr(obj, "aclose", None)
            if callable(close):
                await close()
        return {"cancelled": [], "errors": []}


# ------------------------------------------------------------------ 注册表
def make_account(root, acct_id, subject, *, enabled=True, generation=1):
    src = Path(root) / ("db_" + acct_id)
    src.mkdir(parents=True, exist_ok=True)
    return Account(
        id=acct_id,
        subject_id=subject,
        display_name=acct_id,
        state="locked",
        handle_generation=generation,
        enabled=enabled,
        sources=[Source(id="s-" + acct_id, role="session", location=str(src))],
    )


def write_registry(path, selected, accounts, *, generation=None):
    data = {"schema": "accounts.v1", "selected": selected, "accounts": {}}
    for acct in accounts:
        gen = int(generation if generation is not None else acct.handle_generation)
        data["accounts"][acct.id] = {
            "id": acct.id,
            "subject_id": acct.subject_id,
            "display_name": acct.display_name,
            "state": acct.state,
            "handle_generation": gen,
            "enabled": bool(acct.enabled),
            "groups": [],
            "sources": [{"id": s.id, "role": s.role, "location": s.location}
                        for s in acct.sources],
            "secrets": [],
        }
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def new_registry_dir(prefix, *, selected="old"):
    root = Path(tempfile.mkdtemp(prefix=prefix))
    regpath = root / "accounts.json"
    old = make_account(root, "old", "wxid_old")
    target = make_account(root, "target", "wxid_target")
    write_registry(regpath, selected, [old, target])
    return root, regpath, old, target


# ------------------------------------------------------------------ 建运行时
def build_cfg(name):

    cfg = copy.deepcopy(bot.CFG)
    cfg["bot"]["name"] = name
    cfg["behavior"]["max_replies_per_minute"] = 2
    cfg["behavior"]["max_replies_per_hour"] = 2
    cfg["behavior"]["max_replies_per_day"] = 2
    cfg["store"]["enabled"] = False
    return cfg


def build_runtime(account, *, registry_path, cfg, store, login_getter, tag,
                  digest_worker=None, limit=None, catchup_session=None):
    """按目标号造一个 AccountRuntime（假 reader/sender + 假脑/表情 + 假状态表）。"""
    gid = "e2e-%s@chatroom" % tag
    states = {gid: FakeState(gid, alias="E2E-%s" % tag)}
    reader = FakeReader(tag)
    sender = FakeSender(tag)
    brain = FakeBrain(account.id, str(_TMP / ("ai_%s.json" % tag)))
    stickers = FakeStickers(_TMP / ("stickers_%s" % tag))
    persona = _TMP / ("persona_%s.md" % tag)
    persona.write_text("我是 %s 的人设" % account.id, encoding="utf-8")
    rt = art.AccountRuntime(
        account, config=cfg, base_dir=str(_TMP / "v2data"), name="account-runtime",
        reader=reader, sender=sender, group_names=bot.GROUP_NAMES,
        group_labels={gid: "E2E-%s" % tag}, tasks=[],
        brain=brain, stickers=stickers, store=store,
        states=states, self_wxid=account.subject_id, start_ts=0,
        persona_path=persona, persona_text=persona.read_text(encoding="utf-8"),
        limits=limit if limit is not None else limits_mod.AccountLimits(),
        digest_worker=digest_worker if digest_worker is not None else FakeDigest(account.id),
        catchup_session=(catchup_session if catchup_session is not None
                         else catchup_mod.session_for(store, cfg, account_id=account.id)),
        stop_timeout=1.0, epoch=1, logger=logging.getLogger("e2e.account_runtime"),
    )
    rt.readonly_gate = readonly_mod.ReadonlyGate(
        registry_path, runtime=rt, login_getter=login_getter)
    return rt


def save_bot_state():
    from prompts import persona_store
    return {
        "cfg": bot.CFG, "wf": bot.wf, "sender": bot.sender, "brain": bot.brain,
        "stickers": bot.STICKERS, "states": bot.STATES, "acct_rt": bot._ACCOUNT_RUNTIME,
        "runtime": bot._RUNTIME, "gate": bot._READONLY_GATE,
        "worker": bot._DIGEST_WORKER, "session": catchup_mod.active_session(),
        "limits": bot._ACTIVE_LIMITS,
        "self_wxid": bot.SELF_WXID, "start_ts": bot.START_TS,
        "app": bot._WEBAPP_APP,
        "gn_reader": bot.GROUP_NAMES.reader,
        "gn_labels": dict(getattr(bot.GROUP_NAMES, "_labels", {})),
        "persona_store": persona_store,
    }


def restore_bot_state(saved):
    bot._bind_config(saved["cfg"])
    bot.wf = saved["wf"]
    bot.sender = saved["sender"]
    bot.brain = saved["brain"]
    bot.STICKERS = saved["stickers"]
    bot.STATES = saved["states"]
    bot._ACCOUNT_RUNTIME = saved["acct_rt"]
    bot._RUNTIME = saved["runtime"]
    bot._READONLY_GATE = saved["gate"]
    bot._DIGEST_WORKER = saved["worker"]
    bot._WEBAPP_APP = saved["app"]
    bot.SELF_WXID = saved["self_wxid"]
    bot.START_TS = saved["start_ts"]
    bot._bind_limits(saved["limits"])
    catchup_mod.set_active_session(saved["session"])
    bot.GROUP_NAMES.set_reader(saved["gn_reader"])
    bot.GROUP_NAMES.set_labels(saved["gn_labels"])
    saved["persona_store"].clear_active()
    try:
        import llm.brain as _brain_mod
        _brain_mod.set_active_account("")
    except Exception:                                        # noqa: BLE001
        pass


# ------------------------------------------------------------------ 1. #14 只读闸
async def case_readonly_gate():
    print("\n1) #14 只读闸：绑定 runtime 实时判定 / ReadonlySender 同步发送路径")
    root, regpath, old, target = new_registry_dir("e2e-ro-")
    rt_old = types.SimpleNamespace(account_id="old")
    rt_target = types.SimpleNamespace(account_id="target")
    gate = readonly_mod.ReadonlyGate(regpath, runtime=rt_old,
                                     login_getter=lambda: "wxid_old")
    check(gate.expected_account == "old", "绑定 runtime 后 expected 现读 old")
    st = gate.status()
    check(st["account"] == "old", "判定 account = old")
    gate.bind_runtime(rt_target)
    check(gate.expected_account == "target", "同一个 gate 换 runtime -> expected 跟着 target")
    st2 = gate.status()
    check(st2["account"] == "target" and st2["readonly"] is True,
          "登录号仍是 old -> 对 target 只读（account_mismatch/not_ready）")
    check(st2["readonly_reason"] in ("account_mismatch", "account_missing",
                                     "account_not_ready", "no_matching_account"),
          "拒绝原因来自现算（reason=%s）" % st2["readonly_reason"])

    # 显式 expected（迁移前用法）行为不变
    legacy = readonly_mod.ReadonlyGate(regpath, "old", login_getter=lambda: "wxid_old")
    check(legacy.expected_account == "old" and legacy.runtime is None,
          "不传 runtime：显式 expected / runtime=None（旧调用点不变）")

    # 发送路径：拒绝时不碰 inner；放行时转发给 inner；rebind 后发到新通道
    inner_old = FakeSender("old")
    gate_old = readonly_mod.ReadonlyGate(regpath, runtime=types.SimpleNamespace(account_id="old"),
                                         login_getter=lambda: "wxid_target")
    wrapped = readonly_mod.ReadonlySender(inner_old, gate_old)
    check(await wrapped.send_text("g", "x") is False and inner_old.sent == [],
          "闸拒绝 -> send_text 返回 False 且不调用 inner")
    gate_ok = readonly_mod.ReadonlyGate(regpath, runtime=types.SimpleNamespace(account_id="target"),
                                        login_getter=lambda: "wxid_target")
    inner_new = FakeSender("target")
    wrapped.rebind(inner=inner_new, gate=gate_ok)
    check(wrapped.inner is inner_new and wrapped.gate is gate_ok,
          "rebind：inner/gate 同时换成新号的")
    check(wrapped.mode == "manual" and wrapped.account_id == "target",
          "mode/account_id 动态读 inner（不停在旧通道）")
    ok = await wrapped.send_text("g", "hi")
    check(ok is True and inner_new.sent == [("g", "hi")] and inner_old.sent == [],
          "放行 -> 真发到新通道，旧通道零产出")


# ------------------------------------------------------------------ 2. #15 限频
def case_limits():
    print("\n2) #15 账号级限频：同一套判定语义 / 每个运行时一份 / 热切不继承")
    bh = {"max_replies_per_minute": 2, "max_replies_per_hour": 2,
          "max_replies_per_day": 2, "per_user_cooldown": 3}
    lim = limits_mod.AccountLimits()
    check(lim.rate_ok(bh) is True, "空计数 -> 可发")
    now = time.time()
    lim.mark_sent("alice", now=now)
    lim.mark_sent("bob", now=now)
    check(len(lim.sent_min) == 2 and len(lim.sent_hour) == 2 and len(lim.sent_day) == 2,
          "两次发送 -> 三个窗口各 +2（跨群共享语义）")
    check(lim.rate_ok(bh) is False, "达到上限 -> 拒绝")
    check(lim.cooling_left("alice", 3, now=now + 1) == 2.0, "冷却剩余 = cd - elapsed")
    check(lim.cooling_left("nobody", 3, now=now) == 0.0, "没发过 -> 无冷却")
    lim.reset()
    check(lim.rate_ok(bh) is True and lim.snapshot() == {
        "user_last": 0, "sent_min": 0, "sent_hour": 0, "sent_day": 0},
        "reset 清空全部计数")
    bro = limits_mod.AccountLimits()
    check(bro.sent_min is not lim.sent_min, "每个 AccountLimits 是独立对象（不共享 deque）")
    # 过期窗口会被清掉（与迁移前一致）
    old_ts = time.time() - 120
    lim.sent_min.append(old_ts)
    lim.rate_ok(dict(bh, max_replies_per_minute=100))
    check(len(lim.sent_min) == 0, "超出分钟窗口的旧计数在判定时被丢弃")


# ------------------------------------------------------------------ 3. #16 digest
def case_digest_worker():
    print("\n3) #16 digest 线程：真线程 停 -> 重建（旧退出、新在跑、不串号）")
    seen = []

    def fake_target(cfg, db_path="", log=None, stop=None):
        seen.append((cfg.get("tag"), db_path))
        while not (stop is not None and stop.is_set()):
            stop.wait(0.02)

    cfg_old = {"tag": "old", "member_digest": {"enabled": True}}
    cfg_new = {"tag": "target", "member_digest": {"enabled": True}}
    w_old = digest_mod.DigestWorker(cfg_old, "old.db", account_id="old",
                                    target=fake_target, announce_account=False)
    w_new = digest_mod.DigestWorker(cfg_new, "target.db", account_id="target",
                                    target=fake_target, announce_account=False)
    try:
        check(w_old.start() is True and w_old.running, "旧号 worker 启动")
        check(w_new.start() is True and w_new.running, "新号 worker 可同时存在（切换前）")
        check(w_new.start() is True, "start 幂等（重复调用不重复起线程）")
        w_old.stop()
        check(w_old.join(1.0) is True and not w_old.running,
              "旧号 stop + 有界 join -> 线程退出（不留旧号线程）")
        check(w_new.running and w_new.account_id == "target",
              "新号 worker 继续在跑，身份= target")
        check(sorted(x[0] for x in seen) == ["old", "target"],
              "线程体收到的 cfg 分别是旧号/新号（不串配置）")
        # 重置后可再次启动（复用同一 worker 对象）
        w_old.reset()
        check(w_old.start() is True and w_old.running, "reset 后可重新 start（可重建）")
    finally:
        w_old.stop()
        w_old.join(1.0)
        w_new.stop()
        w_new.join(1.0)
    check(not w_old.running and not w_new.running, "清理后两个 worker 都不在跑")


# ------------------------------------------------------------------ 4. #20 catchup
def case_catchup_session():
    print("\n4) #20 catchup 游标：无账号旧键 / 按号命名空间 / 热切换会话")
    store = FakeStore()
    check(catchup_mod.cursor_key("g1") == "weflow:cursor:g1",
          "无账号 -> 迁移前键（weflow:cursor:<gid>）")
    check(catchup_mod.cursor_key("g1", "acctA") == "weflow:cursor:acctA:g1",
          "有账号 -> 账号命名空间键")
    check(catchup_mod.gap_key("g1", "acctA") == "weflow:cursor_gap:acctA:g1",
          "缺口键同规则")
    old_sess = catchup_mod.session_for(store, {"catchup": {}}, account_id="old")
    target_sess = catchup_mod.session_for(store, {"catchup": {}}, account_id="target")
    default_sess = catchup_mod.set_active_session(None)
    check(default_sess.account_id == "", "set_active_session(None) -> 无账号默认会话")
    st_old = FakeState("g1")
    old_sess.note(st_old, 11, {"ts": 111, "uid": "u-old"})
    check("weflow:cursor:old:g1" in store.kv, "旧号游标写进 old 命名空间")
    check(target_sess.read_cursor("g1") is None, "新号会话读不到旧号游标（隔离）")
    target_sess.note(FakeState("g1"), 22, {"ts": 222, "uid": "u-target"})
    check("weflow:cursor:target:g1" in store.kv, "新号游标写进 target 命名空间")
    check(target_sess.read_cursor("g1")["lid"] == 22 and old_sess.read_cursor("g1")["lid"] == 11,
          "两号各自读回自己的游标")
    catchup_mod.set_active_session(target_sess)
    note_st = FakeState("g2")
    catchup_mod.note(note_st, 33, {"ts": 333})
    check("weflow:cursor:target:g2" in store.kv, "模块级 note() 走当前会话的命名空间")
    check("weflow:cursor:g2" not in store.kv, "不会退回无账号旧键")
    catchup_mod.set_active_session(None)
    default_st = FakeState("g3")
    catchup_mod._DEFAULT_SESSION.store = store
    catchup_mod.note(default_st, 44, {"ts": 444})
    check("weflow:cursor:g3" in store.kv, "无账号默认会话仍写迁移前旧键")
    catchup_mod._DEFAULT_SESSION.store = None
    # 冻结集合按会话隔离
    old_sess.frozen.add("g1")
    check("g1" not in target_sess.frozen and "g1" not in default_sess.frozen,
          "冻结集合按账号会话隔离")


# ------------------------------------------------------------------ 5. #22 缓存
def case_response_cache():
    print("\n5) #22 webapp 响应缓存：键含 app+账号+generation；切号失效且不可能串号")
    app1 = types.SimpleNamespace(state=types.SimpleNamespace(
        account_id="old", account_generation=1))
    app2 = types.SimpleNamespace(state=types.SimpleNamespace(
        account_id="old", account_generation=1))
    k1 = shared_mod.ck(app1, "status")
    k2 = shared_mod.ck(app2, "status")
    check(k1 != k2, "不同 app -> 不同键")
    check(k1 == shared_mod.ck(app1, "status"), "同 app 同账号同代数 -> 同键（缓存可命中）")
    app1.state.account_id = "target"
    k1b = shared_mod.ck(app1, "status")
    check(k1b != k1 and "target" in k1b, "换账号 -> 键变（旧号缓存不可能命中）")
    app1.state.account_generation = 2
    k1c = shared_mod.ck(app1, "status")
    check(k1c != k1b and "gen=2" in k1c, "generation 变 -> 键再变")
    # invalidate 按 app 前缀清全部代数 + 旧格式
    webapp_mod._RESP_CACHE.clear()
    webapp_mod._resp_cache_put(k1, {"who": "old"})
    webapp_mod._resp_cache_put(k1b, {"who": "target"})
    webapp_mod._resp_cache_put(shared_mod.ck(app2, "status"), {"who": "app2"})
    webapp_mod._resp_cache_put("app%d:status" % id(app1), {"who": "legacy"})
    hit, _ = webapp_mod._resp_cache_get(k1, 999)
    check(hit, "预置的旧键可命中（先证明缓存确实在工作）")
    removed = webapp_mod.invalidate_response_cache(app1)
    check(removed >= 3, "invalidate 清掉该 app 的全部代数 + 旧格式（%d 个）" % removed)
    for key in (k1, k1b, "app%d:status" % id(app1)):
        check(webapp_mod._resp_cache_get(key, 999)[0] is False,
              "清后不再命中：%s" % key[-24:])
    hit2, _ = webapp_mod._resp_cache_get(shared_mod.ck(app2, "status"), 999)
    check(hit2, "别的 app 的缓存不受影响（按 app 前缀隔离）")
    webapp_mod._RESP_CACHE.clear()


    calls = {"n": 0}
    real_tcp = webapp_mod._tcp_ok

    def fake_tcp(host, port, timeout=None):
        calls["n"] += 1
        return True, 1

    cfg_a = {"weflow": {"base_url": "http://127.0.0.1:1"},
             "sender": {"hook_base_url": "http://127.0.0.1:2"}}
    cfg_b = {"weflow": {"base_url": "http://127.0.0.1:3"},
             "sender": {"hook_base_url": "http://127.0.0.1:4"}}
    webapp_mod._HEALTH_CACHE.update({"ts": 0.0, "data": [], "key": None})
    try:
        webapp_mod._tcp_ok = fake_tcp
        webapp_mod._health(cfg_a)
        first = calls["n"]
        webapp_mod._health(cfg_a)
        check(first > 0 and calls["n"] == first, "同目标 -> 健康缓存命中（行为与迁移前一致）")
        webapp_mod._health(cfg_b)
        check(calls["n"] > first, "目标变了（切号后 cfg 不同）-> 重新探测，不摊旧号结果")
    finally:
        webapp_mod._tcp_ok = real_tcp
        webapp_mod._HEALTH_CACHE.update({"ts": 0.0, "data": [], "key": None})


# ------------------------------------------------------------------ 6. 端到端成功
async def case_full_switch():
    print("\n6) 端到端热切换：停旧 -> select -> 建新 -> start -> 二次对账 -> 激活")
    root, regpath, old, target = new_registry_dir("e2e-full-")
    store = FakeStore()
    old_cfg = build_cfg("old-bot")
    new_cfg = build_cfg("target-bot")
    old_limit = limits_mod.AccountLimits()
    old_limit.mark_sent("someone")
    old_limit.mark_sent("someone")
    old_digest = FakeDigest("old")
    old_rt = build_runtime(old, registry_path=regpath, cfg=old_cfg, store=store,
                           login_getter=lambda: "wxid_old", tag="old",
                           digest_worker=old_digest, limit=old_limit)
    new_rt = build_runtime(target, registry_path=regpath, cfg=new_cfg, store=store,
                           login_getter=lambda: "wxid_target", tag="target")
    await old_rt.start()
    check(old_rt.running and old_digest.running, "旧运行时已启动（含 digest worker）")
    saved = save_bot_state()
    from prompts import persona_store
    probe = None
    try:

        bot._bind_config(old_cfg)
        bot.wf = old_rt.reader
        bot.sender = readonly_mod.ReadonlySender(old_rt.sender, old_rt.readonly_gate)
        bot._READONLY_GATE = old_rt.readonly_gate
        bot.brain = old_rt.brain
        bot.STICKERS = old_rt.stickers
        bot.STATES = old_rt.states
        bot._ACCOUNT_RUNTIME = old_rt
        bot._RUNTIME = old_rt.bot_runtime
        bot._DIGEST_WORKER = old_digest
        bot._bind_limits(old_limit)
        bot.STATES[next(iter(old_rt.states))].last_id = 5
        gate_old = bot._READONLY_GATE
        check(bot.rate_ok() is False, "切换前：旧号计数已满 -> 限频拒绝")
        check(catchup_mod.active_session().account_id == "", "切换前：补拉会话是无账号默认会话")
        old_sess = catchup_mod.session_for(store, old_cfg, account_id="old")
        old_sess.bind()
        catchup_mod.note(FakeState("e2e-old@chatroom"), 11, {"ts": 1})
        check("weflow:cursor:old:e2e-old@chatroom" in store.kv, "旧号游标已落盘（命名空间 old）")
        catchup_mod.set_active_session(None)

        # webapp 假 app + 旧缓存条目（证明切号后必须失效）
        fake_app = types.SimpleNamespace(
            state=types.SimpleNamespace(cfg=old_cfg, runtime=old_rt, account_id="",
                                        router_deps=None, host="127.0.0.1", port=8787))
        bot._WEBAPP_APP = fake_app
        webapp_mod._RESP_CACHE.clear()
        key_status_old = shared_mod.ck(fake_app, "status")
        key_groups_old = shared_mod.ck(fake_app, "groups")
        webapp_mod._resp_cache_put(key_status_old, {"group_label": "旧号的群"})
        webapp_mod._resp_cache_put(key_groups_old, [{"id": "old-g"}])

        built = {"count": 0}

        def factory(account, generation=None):
            built["count"] += 1
            rt = build_runtime(account, registry_path=regpath, cfg=new_cfg, store=store,
                               login_getter=lambda: "wxid_target", tag="target")
            probe_holder.append(rt)
            return rt

        probe_holder = []
        activated = []
        real_activate = bot._activate_hot_switch_runtime

        def activate(runtime, result=None):
            activated.append(runtime)
            return real_activate(runtime, result)

        result = await art.hot_switch(
            Registry(regpath), "target",
            old_runtimes=[old_rt], runtime_factory=factory, on_activated=activate,
            logger=logging.getLogger("e2e.hot_switch"))
        probe = probe_holder[0]

        # ---- 结果与旧生产 ----
        check(result["status"] == "switched" and result["hot_switched"] is True,
              "hot_switch 返回 switched / hot_switched=True")
        check(result["account"] == "target" and result["generation"] == 2,
              "目标账号 target / generation 1->2")
        check(result["runtime"] is probe, "返回的新运行时就是工厂建的那个")
        check(activated == [probe], "激活回调收到新运行时")
        check(built["count"] == 1, "工厂只被调用一次（不重试）")
        check(old_rt.stopped and not old_rt.running, "旧运行时已停")
        check(old_rt.reader.closed == 1 and old_rt.sender.closed == 1,
              "旧 reader/sender 各关一次")
        check(old_digest.stops >= 1 and not old_digest.running, "旧号 digest worker 已停")
        check(probe.running, "新运行时 running")

        # ---- 新运行时的全套对象 ----
        check(probe.reader is not old_rt.reader and probe.sender is not old_rt.sender,
              "新 reader/sender 不是旧号那对")
        check(probe.cfg is new_cfg and probe.cfg["bot"]["name"] == "target-bot",
              "新运行时 cfg 是目标号配置")
        check(probe.brain.account_id == "target" and probe.brain is bot.brain,
              "新运行时 brain 属于 target 且已激活")
        check(probe.stickers.dir.endswith("stickers_target") and bot.STICKERS is probe.stickers,
              "新运行时表情库属于 target 且已激活")
        check(probe.states is bot.STATES and
              next(iter(probe.states)).startswith("e2e-target@"),
              "新运行时群状态表属于 target 且已激活")
        check(probe.readonly_gate is bot._READONLY_GATE,
              "新运行时只读闸就是进程闸（#14）")
        check(probe.readonly_gate.expected_account == "target",
              "只读闸 expected 现读 target（不再钉死启动号）")
        check(probe.limits is bot._ACTIVE_LIMITS, "进程限频状态就是新运行时那份（#15）")
        check(probe.limits.sent_min is bot.SENT_MIN and len(bot.SENT_MIN) == 0,
              "新号限频计数为空（不继承旧号两条）")
        check(bot.rate_ok() is True, "切换后：新号空计数 -> 可以发（旧号塞满不影响）")
        check(probe.catchup is catchup_mod.active_session(),
              "当前补拉会话就是新运行时的会话（#20）")
        check(probe.catchup.account_id == "target", "补拉会话账号 = target")
        check(probe.digest is bot._DIGEST_WORKER, "进程 digest worker 指向新号（#16）")
        check(probe.digest.account_id == "target" and probe.digest.running,
              "新号 digest worker 已启动")
        check("catchup" in probe.bot_runtime.task_names(),
              "新运行时挂了 catchup 任务（切号后补课）")

        # ---- 通道/身份/人设/webapp ----
        check(bot.wf is probe.reader, "bot.wf = 新 reader")
        check(isinstance(bot.sender, readonly_mod.ReadonlySender) and
              bot.sender.inner is probe.sender and bot.sender.gate is probe.readonly_gate,
              "发送包装层同步：inner=新 sender / gate=新闸（#14 发送路径）")
        check(bot.sender.account_id == "target", "包装层 account_id 现读新通道")
        check(bot.CFG is new_cfg and bot.BOT["name"] == "target-bot",
              "进程配置已换成目标号")
        check(bot.get_self_wxid() == "wxid_target", "SELF_WXID 换成 target")
        check(bot._ACCOUNT_RUNTIME is probe and bot._RUNTIME is probe.bot_runtime,
              "全局运行时句柄指向新运行时")
        check(persona_store.active_path() == probe.persona_path,
              "人设读写指向新运行时的文件")
        import llm.brain as _brain_mod
        check(_brain_mod.active_account_id() == "target", "模块级模型设置读取绑到 target（#13）")
        check(fake_app.state.account_id == "target" and
              getattr(fake_app.state, "account_generation", None) == 2,
              "webapp.state 写入 target / generation=2（#11/#22）")
        check(fake_app.state.runtime is probe and fake_app.state.cfg is new_cfg,
              "webapp.state.runtime/cfg 已重绑")

        # ---- #22 缓存 ----
        check(webapp_mod._resp_cache_get(key_status_old, 999)[0] is False,
              "切号后旧 status 缓存不命中（已失效）")
        check(webapp_mod._resp_cache_get(key_groups_old, 999)[0] is False,
              "切号后旧 groups 缓存不命中")
        key_status_new = shared_mod.ck(fake_app, "status")
        check(key_status_new != key_status_old and "target" in key_status_new,
              "新缓存键带 target 维度（旧号数据不可能被返回）")

        # ---- #20 游标隔离 ----
        new_state = FakeState("e2e-target@chatroom")
        catchup_mod.note(new_state, 22, {"ts": 2})
        check("weflow:cursor:target:e2e-target@chatroom" in store.kv,
              "切号后 note() 写新号命名空间")
        check(probe.catchup.read_cursor("e2e-old@chatroom") is None,
              "新号会话读不到旧号群的游标（不串号）")
        check(probe.catchup.read_cursor("e2e-target@chatroom")["lid"] == 22,
              "新号会话读回自己的游标")

        # ---- describe 可观测 ----
        desc = result["runtime_describe"]
        check(desc["account_id"] == "target" and desc["readonly"]["expected"] == "target",
              "describe：账号/只读闸 expected 都是 target")
        check(desc["limits"]["counts"]["sent_min"] == 0, "describe：新号限频计数 0")
        check(desc["catchup"]["account_id"] == "target", "describe：补拉会话 target")
        check(desc["digest"]["account_id"] == "target", "describe：digest worker target")
        elapsed = float(result.get("elapsed_sec") or 0)
        check(elapsed < 5.0, "切换耗时 < 5s（实测 %.2fs）" % elapsed)

        await probe.stop()
        check(not probe.running and not probe.digest.running,
              "收尾：新运行时与它的 digest worker 都停了")
    finally:
        webapp_mod._RESP_CACHE.clear()
        if probe is not None and not probe.stopped:
            try:
                await probe.stop()
            except Exception:                              # noqa: BLE001
                pass
        if not old_rt.stopped:
            try:
                await old_rt.stop()
            except Exception:                              # noqa: BLE001
                pass
        restore_bot_state(saved)


# ------------------------------------------------------------------ 7. 失败场景
async def case_failures():
    print("\n7) 失败场景：build 失败 / 旧对象复用 / 回读不一致（抛且不降级）")
    logging.getLogger("e2e.hot_switch").setLevel(logging.CRITICAL)

    # 7.1 build 失败
    root, regpath, old, target = new_registry_dir("e2e-bad-build-")
    store = FakeStore()
    cfg = build_cfg("cfg")
    old_rt = build_runtime(old, registry_path=regpath, cfg=cfg, store=store,
                           login_getter=lambda: "wxid_old", tag="old")
    await old_rt.start()
    activated = []

    async def bad_factory(account, generation=None):
        raise RuntimeError("工厂炸了")

    try:
        await art.hot_switch(Registry(regpath), "target", old_runtimes=[old_rt],
                             runtime_factory=bad_factory,
                             on_activated=lambda *a, **k: activated.append(a),
                             logger=logging.getLogger("e2e.hot_switch"))
        check(False, "build 失败应抛 SwitchUnconfirmed")
    except SwitchUnconfirmed as exc:
        check(getattr(exc, "reason", "") == "build_failed", "build_failed")
        check("不自动重试" in str(exc), "异常文本写明不自动重试")
    check(activated == [], "build 失败不调用激活回调")
    check(old_rt.stopped and old_rt.reader.closed == 1,
          "build 失败时旧生产已停、通道已关（失败矩阵如实）")
    check(read_json(regpath)["selected"] == "target",
          "build 失败时注册表已切（不自动回滚，如实记录）")
    await old_rt.stop()

    # 7.2 旧对象复用（工厂返回带旧 reader 的运行时）
    root, regpath, old, target = new_registry_dir("e2e-reuse-")
    old_rt = build_runtime(old, registry_path=regpath, cfg=build_cfg("old"),
                           store=FakeStore(), login_getter=lambda: "wxid_old", tag="old")
    await old_rt.start()
    reused = MiniRuntime(target, reader=old_rt.reader, sender=FakeSender("target"))
    try:
        await art.hot_switch(Registry(regpath), "target", old_runtimes=[old_rt],
                             runtime_factory=lambda account, generation=None: reused,
                             logger=logging.getLogger("e2e.hot_switch"))
        check(False, "复用旧 reader 应被拒")
    except SwitchUnconfirmed as exc:
        check(getattr(exc, "reason", "") == "reused_runtime", "复用旧对象 -> reused_runtime")
        problems = [p.get("check") for p in (exc.context.get("problems") or [])]
        check("reused_reader" in problems, "problems 指出 reused_reader")
    check(reused.stops == 1 and not reused.running,
          "被拒的新对象已 stop（不留下半生产）")
    await old_rt.stop()

    # 7.3 回读不一致（工厂建完后注册表被改走）
    root, regpath, old, target = new_registry_dir("e2e-readback-")
    store = FakeStore()
    cfg = build_cfg("cfg")
    old_rt = build_runtime(old, registry_path=regpath, cfg=cfg, store=store,
                           login_getter=lambda: "wxid_old", tag="old")
    await old_rt.start()
    made = []

    def drift_factory(account, generation=None):
        rt = build_runtime(account, registry_path=regpath, cfg=cfg, store=store,
                           login_getter=lambda: "wxid_target", tag="target")
        made.append(rt)
        write_registry(regpath, "old", [old, target])       # 模拟落盘漂移
        return rt

    try:
        await art.hot_switch(Registry(regpath), "target", old_runtimes=[old_rt],
                             runtime_factory=drift_factory,
                             logger=logging.getLogger("e2e.hot_switch"))
        check(False, "回读不一致应抛 SwitchUnconfirmed")
    except SwitchUnconfirmed as exc:
        check(getattr(exc, "reason", "") == "post_activate_mismatch",
              "回读漂移 -> post_activate_mismatch")
        check(any(p.get("check") == "persisted_selected"
                  for p in (exc.context.get("problems") or [])),
              "problems 指出 persisted_selected")
    check(made and made[0].stopped, "回读失败的新运行时已停（生产保持停止）")
    await old_rt.stop()

    # 7.4 bot provider：失败不降级（抛而不是返回 unavailable）
    root, regpath, old, target = new_registry_dir("e2e-provider-")
    provider_old = MiniRuntime(old)
    provider_old.running = True
    saved_rt = bot._ACCOUNT_RUNTIME
    saved_factory = bot._build_account_runtime_after_switch
    bot._clear_hot_switch_latch()

    async def boom_factory(account, generation=None):
        raise RuntimeError("provider 工厂炸了")

    try:
        bot._ACCOUNT_RUNTIME = provider_old
        bot._build_account_runtime_after_switch = boom_factory
        try:
            out = await bot._account_hot_switch(Registry(regpath), "target")
            check(False, "provider 失败应抛（实测返回 %r）" % (out,))
        except SwitchUnconfirmed as exc:
            check(getattr(exc, "reason", "") == "build_failed",
                  "provider 失败 -> SwitchUnconfirmed(build_failed)，不返回 unavailable")
        check(provider_old.stops == 1, "provider 失败时旧生产已停（不重试）")
    finally:
        bot._ACCOUNT_RUNTIME = saved_rt
        bot._build_account_runtime_after_switch = saved_factory
        bot._clear_hot_switch_latch()

    # 7.5 激活前校验：串号的 catchup 会话 / 只读闸 -> 改任何状态之前抛
    root, regpath, old, target = new_registry_dir("e2e-precheck-")
    store = FakeStore()
    cfg = build_cfg("cfg")
    bad_sess = catchup_mod.session_for(store, cfg, account_id="old")
    bad = build_runtime(target, registry_path=regpath, cfg=cfg, store=store,
                        login_getter=lambda: "wxid_target", tag="target",
                        catchup_session=bad_sess)
    saved = save_bot_state()
    try:
        before = (bot.CFG, bot.wf, bot.sender, bot.STATES)
        try:
            bot._activate_hot_switch_runtime(bad, {"generation": 2})
            check(False, "补拉会话串号应被拒")
        except RuntimeError as exc:
            check("#20" in str(exc) or "补拉会话" in str(exc),
                  "串号补拉会话 -> RuntimeError（#20 激活前校验）")
        check((bot.CFG, bot.wf, bot.sender, bot.STATES) == before,
              "校验失败时一个状态都没改（不半切换）")
    finally:
        restore_bot_state(saved)
        try:
            await bad.stop()
        except Exception:                                  # noqa: BLE001
            pass

    # 7.6 依赖表 / 报告：全部清零 -> ready（关键验收点）
    deps = {d["id"]: d for d in bot._HOT_SWITCH_DEPENDENCIES}
    check(len(deps) == 22, "依赖表 22 项")
    check(sorted(d["id"] for d in bot._HOT_SWITCH_DEPENDENCIES
                 if d["status"] == "objectified") ==
          [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 20, 21, 22],
          "objectified = 全部账号态项（14/15/16/20/22 已并入）")
    check(bot._hot_switch_blockers() == [], "blocker 清零")
    report = bot._hot_switch_report()
    check(report["status"] == "ready" and report["blockers"] == []
          and report["restart_reasons"] == [],
          "_hot_switch_report() = ready（热切可用）")
    check(report.get("available") is True, "报告显式 available=True（热切真正可用）")
    check({"readonly", "limits", "digest", "catchup"} <= set(
              bot._hot_switch_activation_steps()),
          "派发表含 #14/#15/#16/#20 的激活步骤")
    for dep_id, activation in ((14, "readonly"), (15, "limits"), (16, "digest"),
                               (20, "catchup"), (22, "webapp")):
        check(deps[dep_id]["status"] == "objectified"
              and deps[dep_id]["activation"] == activation,
              "依赖表 #%d = objectified / activation=%s" % (dep_id, activation))


# ------------------------------------------------------------------ main
async def main_async():
    logging.basicConfig(level=logging.CRITICAL)
    await case_readonly_gate()
    case_limits()
    case_digest_worker()
    case_catchup_session()
    case_response_cache()
    await case_full_switch()
    await case_failures()


def _restore_env():
    for key, value in _SAVED_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    if _OLD_DATA_ROOT is None:
        os.environ.pop("WXBOT_DATA_ROOT", None)
    else:
        os.environ["WXBOT_DATA_ROOT"] = _OLD_DATA_ROOT


def main():
    logging.basicConfig(level=logging.CRITICAL)
    try:
        asyncio.run(main_async())
    finally:
        _restore_env()
    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败"
              % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
