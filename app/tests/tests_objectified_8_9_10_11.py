# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import copy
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

_TMP = Path(tempfile.mkdtemp(prefix="obj891011-"))
_OLD_DATA_ROOT = os.environ.get("WXBOT_DATA_ROOT")
os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "v2data")
_SAVED_ENV = {k: os.environ.pop(k, None) for k in ("BOT_USE_SELECTED", "BOT_ACCOUNT")}

import app.account_runtime as art                              # noqa: E402
import app.bot as bot                                          # noqa: E402
from app.runtime import BotRuntime, TaskSpec                   # noqa: E402
from prompts import persona_store                              # noqa: E402

RESULTS = {"pass": 0, "fail": 0}


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


class FakeReader:
    def __init__(self):
        self.closed = 0

    async def aclose(self):
        self.closed += 1

    def sessions(self):
        return []


class FakeSender:
    def __init__(self):
        self.closed = 0

    async def aclose(self):
        self.closed += 1


class FakeRuntime:
    def __init__(self, account=None):
        self.account = account
        self.running = False
        self.starts = 0
        self.stops = 0
        self.reader = FakeReader()
        self.sender = FakeSender()
        self._identity = {}

    async def start(self):
        self.starts += 1
        self.running = True
        return self

    async def stop(self):
        self.stops += 1
        self.running = False
        return {"cancelled": [], "errors": []}

    def bind_identity(self, *, self_wxid=None, start_ts=None):
        if self_wxid is not None:
            self._identity["self_wxid"] = self_wxid
        if start_ts is not None:
            self._identity["start_ts"] = start_ts
        return self._identity


def blocking():
    ev = asyncio.Event()

    async def _run():
        await ev.wait()
    return _run


# ------------------------------------------------------------------ 1. #8 STATES
def case_states_per_account():
    print("\n1) #8 STATES：按号重建 / 私有 groups.yaml 合并 / 激活重绑")
    cfg_a = {"bot": {"name": "A", "groups": [
        {"id": "g1@chatroom", "label": "实验群", "sandbox": True}]},
        "behavior": {"history_turns": 7}}
    cfg_b = {"bot": {"name": "B", "groups": [
        {"id": "g2@chatroom", "label": "正式群", "sandbox": False}]},
        "behavior": {"history_turns": 3}}
    s1 = bot._load_groups(cfg_a)
    s2 = bot._load_groups(cfg_b)
    check(set(s1) == {"g1@chatroom"} and set(s2) == {"g2@chatroom"},
          "两个号各自建表（gid 集合按 cfg）")
    check(s1["g1@chatroom"].label == "实验群" and s1["g1@chatroom"].sandbox is True,
          "label/sandbox 来自目标 cfg")
    # 🔴 2026-12-08（用户拍板）：历史不设上限（压缩失败/重启都不许丢老消息）；
    #    history_turns 只保留为按号的配置值，不再设 deque 上限。
    check(s1["g1@chatroom"].history.maxlen is None
          and s2["g2@chatroom"].history.maxlen is None,
          "history 不设上限（两个号都是 None）")
    check(s1["g1@chatroom"].history_turns == 7
          and s2["g2@chatroom"].history_turns == 3,
          "history_turns 仍跟目标号 behavior 走（7 / 3）")
    check(s1["g1@chatroom"].pending == [] and s2["g2@chatroom"].pending == [],
          "pending 从空开始（不继承旧号；2026-11-25 起是 FIFO 列表）")
    check(s1["g1@chatroom"] is not s2["g2@chatroom"], "两号是不同 GroupState 对象")
    s1["g1@chatroom"].pending.append({"speaker": "u1", "question": "旧号待回", "at": 1.0})
    s1["g1@chatroom"].last_id = 99
    s1["g1@chatroom"].history.append({"uid": "old"})
    check(s2["g2@chatroom"].pending == [] and s2["g2@chatroom"].last_id == 0
          and len(s2["g2@chatroom"].history) == 0,
          "旧号的 pending/游标/history 不串到新号")
    check(len(s1["g1@chatroom"].history) == 1, "旧号自己的状态仍在（对照组）")

    # 私有 groups.yaml 合并：加群 / 覆盖 label+sandbox / enabled=false 跳过
    class Assets:
        def __init__(self, rows):
            self.rows = rows

        def read_groups(self):
            return self.rows

    merged = bot._load_groups(cfg_a, assets=Assets([
        {"group_id": "g1@chatroom", "alias": "私有实验群", "sandbox": False},
        {"group_id": "g3@chatroom", "label": "私有新群", "sandbox": True},
        {"group_id": "g4@chatroom", "enabled": False},
    ]))
    check(set(merged) == {"g1@chatroom", "g3@chatroom"},
          "groups.yaml 加群、enabled=false 跳过")
    check(merged["g1@chatroom"].alias == "私有实验群"
          and merged["g1@chatroom"].sandbox is False,
          "groups.yaml 覆盖配置里的 label/sandbox")
    check(merged["g3@chatroom"].label == "私有新群"
          and merged["g3@chatroom"].sandbox is True,
          "groups.yaml 新增群的 label/sandbox 生效")

    class BadAssets:
        def read_groups(self):
            raise ValueError("坏 groups.yaml")

    fallback = bot._load_groups(cfg_a, assets=BadAssets())
    check(set(fallback) == {"g1@chatroom"} and fallback["g1@chatroom"].label == "实验群",
          "私有 groups.yaml 坏 -> 只 warning，配置群列表仍可用")

    # AccountRuntime 持有 + reload_states
    rt = art.AccountRuntime(config=cfg_a, reader=FakeReader(), sender=FakeSender(),
                            group_names=bot.GROUP_NAMES, base_dir=None)
    check(rt.states == {}, "AccountRuntime 默认 states 为空（不偷旧号）")
    rt.reload_states(s2, group_labels={"g2@chatroom": "正式群"})
    check(rt.states is s2 and rt.group_labels == {"g2@chatroom": "正式群"},
          "reload_states 换引用 + 同步 group_labels")
    try:
        rt.reload_states([])
        check(False, "reload_states 非 dict 应抛")
    except TypeError:
        check(True, "reload_states 非 dict -> TypeError（fail-closed）")

    # 激活：全局 + 群名 resolver + brain.sandbox_groups
    saved_states = bot.STATES
    saved_labels = dict(getattr(bot.GROUP_NAMES, "_labels", {}))
    saved_brain = bot.brain
    fake_brain = types.SimpleNamespace(sandbox_groups=set())
    fake_rt = types.SimpleNamespace(states=s2, brain=fake_brain)
    try:
        bot._activate_states_step(fake_rt)
        check(bot.STATES is s2 and bot.get_states() is s2,
              "激活：全局 STATES 指向新表，get_states() 跟随")
        check(bot.GROUP_NAMES.resolve("g2@chatroom", fallback="旧") == "正式群",
              "激活：群名 resolver labels 换成新表")
        check(fake_brain.sandbox_groups == set(),
              "激活：brain.sandbox_groups 以新表为准")
        bot._apply_group_name("g2@chatroom", "微信真名")
        check(s2["g2@chatroom"].label == "微信真名",
              "激活后群名回调更新**新表**（不是旧号）")
        check(s1["g1@chatroom"].label == "实验群", "旧表 label 没被改（不串号）")
    finally:
        bot.STATES = saved_states
        bot.brain = saved_brain
        bot.GROUP_NAMES.set_labels(saved_labels)


# ------------------------------------------------------------------ 2. #9 身份
async def case_identity():
    print("\n2) #9 SELF_WXID / START_TS：按号 + 热切跟随 + 探测写回")
    cfg = {"bot": {"name": "A", "groups": [{"id": "g1@chatroom"}]}, "behavior": {}}
    acct = types.SimpleNamespace(id="acct-a", subject_id="wxid_a", handle_generation=1)
    persona = _TMP / "identity-persona.md"
    persona.write_text("人设", encoding="utf-8")
    rt = art.AccountRuntime(acct, config=cfg, reader=FakeReader(), sender=FakeSender(),
                            group_names=bot.GROUP_NAMES, persona_path=persona,
                            brain=object(), stickers=object())
    check(rt.self_wxid == "wxid_a", "self_wxid 缺省取 account.subject_id")
    check(rt.start_ts == 0, "未 start 时 start_ts=0（不假装已经启动）")
    await rt.start()
    try:
        check(rt.self_wxid == "wxid_a" and rt.start_ts > 0,
              "账号模式 start() 落定 start_ts，self_wxid 不变")
        saved_rt = bot._ACCOUNT_RUNTIME
        saved_self, saved_start = bot.SELF_WXID, bot.START_TS
        bot._ACCOUNT_RUNTIME = rt
        try:
            check(bot.get_self_wxid() == "wxid_a", "访问器优先运行时的 self_wxid")
            check(bot.get_start_ts() == rt.start_ts, "访问器优先运行时的 start_ts")
            bot._set_self_wxid("wxid_detected")
            check(bot.SELF_WXID == "wxid_detected" and rt.self_wxid == "wxid_detected",
                  "探测写回同时更新全局 + 运行时（两个读者同一份）")
        finally:
            bot._ACCOUNT_RUNTIME = saved_rt
            bot.SELF_WXID, bot.START_TS = saved_self, saved_start
    finally:
        await rt.stop()

    # 激活：换全局 + 回写运行时
    saved_global = (bot.SELF_WXID, bot.START_TS)
    new_rt = FakeRuntime(types.SimpleNamespace(subject_id="wxid_new"))
    new_rt.self_wxid = ""
    new_rt.start_ts = 0
    try:
        bot._activate_identity_step(new_rt, {"generation": 2})
        check(bot.SELF_WXID == "wxid_new",
              "激活：self_wxid 空 -> 回退 account.subject_id")
        check(bot.START_TS > 0, "激活：start_ts 缺失 -> 当前时刻兜底（绝不留 0）")
        check(new_rt._identity.get("self_wxid") == "wxid_new"
              and new_rt._identity.get("start_ts") == bot.START_TS,
              "激活：bind_identity 回写运行时")
    finally:
        bot.SELF_WXID, bot.START_TS = saved_global

    # attach 沿用进程基线（默认启动的 START_TS 不被改写）
    saved_rt = bot._ACCOUNT_RUNTIME
    saved_global = (bot.SELF_WXID, bot.START_TS)
    bot._ACCOUNT_RUNTIME = None
    bot.SELF_WXID, bot.START_TS = "wxid_boot", 111
    inner = BotRuntime(reader=FakeReader(), sender=FakeSender(),
                       tasks=[TaskSpec("poll", blocking())], name="inner-id")
    await inner.start()
    try:
        attached = await bot._attach_account_runtime(inner, acct)
        check(attached.self_wxid == "wxid_boot" and attached.start_ts == 111,
              "attach 沿用进程基线（SELF_WXID/START_TS 不被改写）")
    finally:
        await attached.stop() if 'attached' in locals() else None
        await inner.stop()
        bot._ACCOUNT_RUNTIME = saved_rt
        bot.SELF_WXID, bot.START_TS = saved_global
        persona_store.clear_active()


# ------------------------------------------------------------------ 3. #10 persona
def case_persona_paths():
    print("\n3) #10 persona_store：按号路径 / 默认等价 / 写不回落公共")
    saved = (persona_store.DATA_DIR, persona_store.LEGACY_ROOT, persona_store.TEMPLATE)
    legacy = _TMP / "legacy-persona"
    data = legacy / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "persona.md").write_text("公共人设", encoding="utf-8")
    (data / "persona.acct.md").write_text("按号人设", encoding="utf-8")
    template = _TMP / "template-persona.md"
    template.write_text("模板人设", encoding="utf-8")
    persona_store.DATA_DIR = data
    persona_store.LEGACY_ROOT = legacy
    persona_store.TEMPLATE = template
    persona_store.clear_active()
    try:
        # 不设账号：与迁移前 data/persona.md 逐字节等价
        check(persona_store.persona_path() == data / "persona.md",
              "无账号 -> data/persona.md（旧路径逐字节等价）")
        check(persona_store.active_path() == data / "persona.md",
              "active_path 无账号 == data/persona.md")
        check(persona_store.read_live() == "公共人设",
              "无账号 read_live 读公共人设（内容逐字节）")

        # 路径统一（任务 A）：写路径**永远**是账号目录 <data root>/accounts/<id>/persona.md；
        # 旧按号 / 旧公共只在「账号目录还没有」时被**只读**回落。
        # ⚠️ .resolve()：tempfile 在 Windows 上可能给 8.3 短名（ADMINI~1），
        #    而 accounts.paths.data_root() 内部会 resolve 成长名 —— 不规整就是「同一目录两种写法」。
        acct_dir = (Path(os.environ["WXBOT_DATA_ROOT"]) / "accounts").resolve()
        check(persona_store.persona_path("acct") == data / "persona.acct.md",
              "账号目录还没有 -> 读回落旧按号文件（迁移期只读）")
        check(persona_store.persona_path("acct", for_write=True)
              == acct_dir / "acct" / "persona.md",
              "写路径 = 账号目录（不再写旧按号文件）")
        check(persona_store.persona_path("missing") == data / "persona.md",
              "按号文件不存在 -> 读回落公共（legacy=True 语义）")
        check(persona_store.persona_path("missing", for_write=True)
              == acct_dir / "missing" / "persona.md",
              "写路径不回落公共（避免覆盖公共人设）")

        persona_store.set_active("acct")
        check(persona_store.active_account_id() == "acct"
              and persona_store.read_live() == "按号人设",
              "set_active(acct) -> 读写按号人设")
        persona_store.write_live("按号人设 v2")
        check((acct_dir / "acct" / "persona.md").read_text(encoding="utf-8").rstrip("\n")
              == "按号人设 v2"
              and (data / "persona.acct.md").read_text(encoding="utf-8") == "按号人设"
              and (data / "persona.md").read_text(encoding="utf-8") == "公共人设",
              "write_live 写账号目录；旧按号 / 公共文件都没动（迁移是复制不是移动）")

        persona_store.set_active("missing")
        check(persona_store.read_live() == "公共人设",
              "set_active(missing) -> 读回落公共")
        persona_store.write_live("新号人设")
        check((acct_dir / "missing" / "persona.md").read_text(encoding="utf-8").rstrip("\n")
              == "新号人设"
              and (data / "persona.md").read_text(encoding="utf-8") == "公共人设",
              "写新号 -> 建账号目录文件，不覆盖公共")
        check(persona_store.persona_path("missing") == acct_dir / "missing" / "persona.md",
              "账号目录文件建好后 resolve 选它（读写同一个文件）")

        custom = _TMP / "private-persona" / "persona.md"
        persona_store.set_active("acct", path=custom)
        check(persona_store.active_path() == custom
              and persona_store.persona_path("acct") != custom,
              "set_active(path=...) 优先 explicit path（runtime 私有层）")
        check(persona_store.LIVE == persona_store.active_path(),
              "LIVE 兼容别名返回**当前**路径（不再是 import 期常量）")


        persona_store.set_active("boot")
        text = persona_store.bootstrap()
        check(text.strip() == "公共人设" and (acct_dir / "boot" / "persona.md").is_file(),
              "bootstrap 先把旧公共人设迁入账号目录（不是拿模板盖掉）")
        check((data / "persona.md").read_text(encoding="utf-8") == "公共人设",
              "bootstrap 不覆盖公共人设")
        # bootstrap ③：哪里都没有 -> 才用模板
        empty_legacy = _TMP / "empty-legacy"
        (empty_legacy / "data").mkdir(parents=True, exist_ok=True)
        saved_dirs = (persona_store.DATA_DIR, persona_store.LEGACY_ROOT)
        persona_store.DATA_DIR, persona_store.LEGACY_ROOT = empty_legacy / "data", empty_legacy
        try:
            persona_store.set_active("boot2")
            text2 = persona_store.bootstrap()
            check(text2.strip() == "模板人设"
                  and (acct_dir / "boot2" / "persona.md").is_file(),
                  "bootstrap 没有旧人设时才用模板")
        finally:
            persona_store.DATA_DIR, persona_store.LEGACY_ROOT = saved_dirs
    finally:
        persona_store.DATA_DIR, persona_store.LEGACY_ROOT, persona_store.TEMPLATE = saved
        persona_store.clear_active()


# ------------------------------------------------------------------ 4. #11 webapp
def case_webapp_rebind():
    print("\n4) #11 webapp.state：cfg/brain/router_deps/账号 id + 缓存失效")
    import admin.webapp as webapp
    from admin.routers import _shared

    old_cfg = {"bot": {"name": "旧", "groups": [{"id": "old-g"}]}}
    new_cfg = {"bot": {"name": "新", "groups": [{"id": "new-g", "sandbox": False}]}}
    app = types.SimpleNamespace(state=types.SimpleNamespace(
        cfg=old_cfg, brain="old-brain", store=object(),
        router_deps=types.SimpleNamespace(cfg=old_cfg, _bot_group_id=lambda: "old-g")))
    other = types.SimpleNamespace(state=types.SimpleNamespace())
    webapp._RESP_CACHE.clear()
    webapp._RESP_CACHE[_shared.ck(app, "status")] = (time.time(), {"old": 1})
    webapp._RESP_CACHE[_shared.ck(app, "groups")] = (time.time(), {"old": 1})
    webapp._RESP_CACHE[_shared.ck(other, "status")] = (time.time(), {"keep": 1})
    webapp._RESP_CACHE["status"] = (time.time(), {"bare": 1})
    out = webapp.rebind_account_state(
        app, cfg=new_cfg, brain="new-brain", account_id="acct-new", generation=5)
    check(out["ok"] and "cfg" in out["changed"] and "brain" in out["changed"],
          "rebind 返回 changed 摘要")
    check(app.state.cfg is new_cfg and app.state.brain == "new-brain",
          "app.state.cfg/brain 换成新号")
    check(app.state.router_deps.cfg is new_cfg,
          "router_deps.cfg 同步（路由按 _dep.cfg 取配置）")
    check(app.state.router_deps._bot_group_id() == "new-g",
          "router_deps._bot_group_id 闭包也换（默认群不按旧号算）")
    check(app.state.account_id == "acct-new" and app.state.account_generation == 5,
          "账号 id / generation 重绑")
    check(_shared.ck(app, "status") not in webapp._RESP_CACHE
          and _shared.ck(app, "groups") not in webapp._RESP_CACHE,
          "本 app 的 status/groups 缓存已失效")
    check("status" not in webapp._RESP_CACHE and "groups" not in webapp._RESP_CACHE,
          "兼容旧裸键也清掉")
    check(_shared.ck(other, "status") in webapp._RESP_CACHE,
          "别的 app 的缓存不受影响（测试隔离）")

    # 激活步骤接线（没有 app = no-op；有 app = 调 rebind）
    saved_app = bot._WEBAPP_APP
    try:
        bot._WEBAPP_APP = None
        bot._activate_webapp_step(types.SimpleNamespace(cfg=new_cfg, brain="b",
                                                        account_id="acct"), {})
        check(True, "没有 webapp -> 激活步骤 no-op（不抛）")
        bot._WEBAPP_APP = app
        app.state.cfg = old_cfg
        webapp._RESP_CACHE[_shared.ck(app, "status")] = (time.time(), {"old": 1})
        bot._activate_webapp_step(types.SimpleNamespace(
            cfg=new_cfg, brain="new-brain", account_id="acct-new"), {"generation": 6})
        check(app.state.cfg is new_cfg and app.state.brain == "new-brain"
              and app.state.account_id == "acct-new",
              "激活步骤：webapp 重绑到新号")
        check(_shared.ck(app, "status") not in webapp._RESP_CACHE,
              "激活步骤：status 缓存失效")

        # 默认启动路径：bot._WEBAPP_APP 为空，但 start_webapp 真正跑着的 app 在 webapp._ACTIVE_APP
        bot._WEBAPP_APP = None
        webapp._ACTIVE_APP = app
        app.state.cfg = old_cfg
        bot._activate_webapp_step(types.SimpleNamespace(
            cfg=new_cfg, brain="new-brain", account_id="acct-active"), {"generation": 7})
        check(app.state.cfg is new_cfg and app.state.account_id == "acct-active",
              "默认启动路径：从 webapp.current_app() 找到 app 并重绑")
    finally:
        bot._WEBAPP_APP = saved_app
        webapp._ACTIVE_APP = None
        webapp._RESP_CACHE.clear()


# ------------------------------------------------------------------ 5. 依赖表 / 激活
def case_table_and_activation():
    print("\n5) 依赖表 / 派发表：8/9/10/11/12/13 = objectified，#14/#15/#16/#20/#22 也已清零")
    steps = bot._hot_switch_activation_steps()
    check(set(steps) == {"cfg", "brain", "stickers", "states", "identity", "persona",
                         "reader", "sender", "group_names", "webapp",
                         "readonly", "limits", "digest", "catchup", "channels"},
          "派发表 15 步（cfg/brain/stickers/states/identity/persona/... + 第 5 步 4 步）")
    check(list(steps) == ["cfg", "brain", "stickers", "states", "identity", "persona",
                          "reader", "sender", "group_names", "webapp",
                          "readonly", "limits", "digest", "catchup", "channels"],
          "执行顺序固定（配置->脑->表情->群状态->身份->人设->通道->群名->webapp->闸/限频/线程/游标）")
    check(bot._HOT_SWITCH_ACTIVATED == frozenset(steps),
          "白名单 == 派发表键（唯一声明处）")
    deps = {d["id"]: d for d in bot._HOT_SWITCH_DEPENDENCIES}
    for dep_id, activation in ((8, "states"), (9, "identity"),
                               (10, "persona"), (11, "webapp"),
                               (12, "webapp"), (13, "brain")):
        check(deps[dep_id]["status"] == "objectified"
              and deps[dep_id]["activation"] == activation,
              "依赖表 #%d = objectified / activation=%s" % (dep_id, activation))
    blockers = sorted(b["id"] for b in bot._hot_switch_blockers())
    check(blockers == [], "blocker 清零（第 5 步已清 #14/#15/#16/#20/#22）")
    check(all(d["activation"] in bot._HOT_SWITCH_ACTIVATED
              for d in bot._HOT_SWITCH_DEPENDENCIES if d["status"] == "objectified"),
          "每个 objectified 项的 activation 都在派发表里")
    report = bot._hot_switch_report()
    check(report["status"] == "ready" and report["restart_reasons"] == [],
          "report ready（热切真正可用），restart_reasons 空")

    # 激活前校验：缺 states / 缺 persona 身份 -> 改任何状态前抛
    saved = (bot.wf, bot.sender, bot.brain, bot.STICKERS,
             bot._ACCOUNT_RUNTIME, bot.STATES, bot.SELF_WXID, bot.START_TS)
    try:
        base = dict(reader=FakeReader(), sender=FakeSender(), cfg=bot.CFG,
                    brain=types.SimpleNamespace(sandbox_groups=set()), stickers=object())
        try:
            bot._activate_hot_switch_runtime(types.SimpleNamespace(**base), {})
            check(False, "缺 states 应抛")
        except RuntimeError:
            check(True, "缺 states -> RuntimeError（激活前校验）")
        try:
            bot._activate_hot_switch_runtime(types.SimpleNamespace(
                states={"g": types.SimpleNamespace(alias="g", sandbox=False)},
                account_id="", persona_path=None, **base), {})
            check(False, "缺 persona 身份应抛")
        except RuntimeError:
            check(True, "缺 persona 身份/路径 -> RuntimeError（激活前校验）")


        states = {"g@chatroom": types.SimpleNamespace(alias="新群", sandbox=True)}
        new_rt = types.SimpleNamespace(
            cfg=copy.deepcopy(bot.CFG), reader=FakeReader(), sender=FakeSender(),
            brain=types.SimpleNamespace(sandbox_groups=set(),
                                        _settings_path=_TMP / "act-ai.json"),
            stickers=object(),
            states=states, self_wxid="wxid_act", start_ts=222,
            account_id="acct-act", persona_path=_TMP / "act-persona.md",
            account=types.SimpleNamespace(subject_id="wxid_subject"),
            group_labels={"g@chatroom": "新群"}, bot_runtime=None)
        bot._activate_hot_switch_runtime(new_rt, {"generation": 9})
        check(bot.STATES is states and bot.get_states() is states,
              "完整激活：全局/访问器都指向新 states")
        check(bot.get_self_wxid() == "wxid_act" and bot.get_start_ts() == 222,
              "完整激活：SELF_WXID/START_TS 跟随")
        check(persona_store.active_path() == _TMP / "act-persona.md",
              "完整激活：persona_store 指向 runtime 人设路径")
        check(bot._ACCOUNT_RUNTIME is new_rt and bot.wf is new_rt.reader
              and bot.sender is new_rt.sender,
              "完整激活：运行时/通道换到新对象")
    finally:
        (bot.wf, bot.sender, bot.brain, bot.STICKERS,
         bot._ACCOUNT_RUNTIME, bot.STATES, bot.SELF_WXID, bot.START_TS) = saved
        persona_store.clear_active()
        try:
            import llm.brain as _brain_mod
            _brain_mod.set_active_account("")
        except Exception:                                  # noqa: BLE001
            pass


# ------------------------------------------------------------------ 6. 默认等价
def case_default_equivalence():
    print("\n6) 默认等价：访问器初始值 / persona 默认路径")
    check(bot._ACCOUNT_RUNTIME is None, "测试进程没有账号运行时（默认路径）")
    check(bot.get_states() is bot.STATES,
          "没有运行时 -> get_states() 返回模块全局（行为不变）")
    check(bot.get_self_wxid() == bot.SELF_WXID,
          "没有运行时 -> get_self_wxid() 返回模块全局")
    check(bot.get_start_ts() == bot.START_TS,
          "没有运行时 -> get_start_ts() 返回模块全局")
    check(persona_store.persona_path() == persona_store.DATA_DIR / "persona.md"
          if not (os.environ.get("BOT_ACCOUNT") or "").strip()
          else persona_store.persona_path() == persona_store.persona_path(
              os.environ.get("BOT_ACCOUNT")),
          "persona 默认路径 == 迁移前表达式（无账号 data/persona.md）")
    # import 期图：cfg 群列表与 STATES 的 gid/label/sandbox 一致
    from_cfg = bot._load_groups(bot.CFG)
    same = (set(from_cfg) == set(bot.STATES)
            and all(from_cfg[g].label == bot.STATES[g].label
                    and from_cfg[g].sandbox == bot.STATES[g].sandbox
                    for g in from_cfg))
    check(same, "_load_groups(CFG) 与 import 期 STATES 的 gid/label/sandbox 一致")


# ------------------------------------------------------------------ main
async def main_async():
    logging.basicConfig(level=logging.CRITICAL)
    case_default_equivalence()
    case_states_per_account()
    await case_identity()
    case_persona_paths()
    case_webapp_rebind()
    case_table_and_activation()
    case_default_equivalence()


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
