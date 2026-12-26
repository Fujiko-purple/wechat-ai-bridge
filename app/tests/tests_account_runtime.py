# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import sys
import tempfile
import types
from pathlib import Path

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

# 隔离：data root 指到临时目录（AccountAssets 只算路径，不建目录）
_TMP = Path(tempfile.mkdtemp(prefix="acct-rt-"))
_OLD_DATA_ROOT = os.environ.get("WXBOT_DATA_ROOT")
os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "v2data")
# app.bot 在 import 期按 BOT_ACCOUNT / BOT_USE_SELECTED 选号：先清掉（与 tests_readonly_boot 同做法）
_SAVED_ENV = {k: os.environ.pop(k, None) for k in ("BOT_USE_SELECTED", "BOT_ACCOUNT")}

import access                                                  # noqa: E402
import app.account_runtime as art                              # noqa: E402
from access.switch import SwitchAborted, SwitchRejected, SwitchUnconfirmed  # noqa: E402
from accounts import Account, Registry, Source                 # noqa: E402
from app.group_names import GroupNameResolver                  # noqa: E402
from app.runtime import BotRuntime, TaskSpec, install_stops_provider  # noqa: E402
from admin.routers import accounts as _accounts_router         # noqa: E402

# access/__init__.py 把 switch 这个名字重绑成了函数，所以这里从 sys.modules 取模块。
sw = importlib.import_module("access.switch")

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
    def __init__(self, sessions=None):
        self.closed = 0
        self._sessions = sessions or []
        self.sessions_calls = 0

    async def aclose(self):
        self.closed += 1

    def sessions(self):
        self.sessions_calls += 1
        return list(self._sessions)


class FakeSender:
    def __init__(self):
        self.closed = 0

    async def aclose(self):
        self.closed += 1


class SyncCloseOnly:
    def __init__(self):
        self.closed = 0

    def close(self):
        self.closed += 1


def blocking():
    """返回一个一直等 Event 的协程（stop 必须能取消它）。"""
    ev = asyncio.Event()

    async def _run():
        await ev.wait()
    return _run


class FakeRuntime:
    """hot_switch 用的替身运行时：记录 start/stop，可注入失败。"""

    def __init__(self, account=None, *, fail_start=False, fail_stop=False,
                 wrong_account=None):
        self.account = wrong_account if wrong_account is not None else account
        self.running = False
        self.starts = 0
        self.stops = 0
        self.fail_start = fail_start
        self.fail_stop = fail_stop
        self.reader = FakeReader()
        self.sender = FakeSender()
        self.group_labels = {}

    async def start(self):
        self.starts += 1
        if self.fail_start:
            raise RuntimeError("假运行时启动失败")
        self.running = True
        return self

    async def stop(self):
        self.stops += 1
        if self.fail_stop:
            raise RuntimeError("假运行时停止失败")
        self.running = False
        return {"cancelled": [], "errors": []}

    def describe(self):
        return {"account_id": getattr(self.account, "id", "") or "",
                "state": "running" if self.running else "stopped"}


def make_account(root, acct_id, subject, *, enabled=True, state="locked",
                 generation=1):
    src = Path(root) / ("db_" + acct_id)
    src.mkdir(parents=True, exist_ok=True)
    return Account(
        id=acct_id,
        subject_id=subject,
        display_name=acct_id,
        state=state,
        handle_generation=generation,
        enabled=enabled,
        sources=[Source(id="s-" + acct_id, role="session", location=str(src))],
    )


def write_registry(path, selected, accounts):
    data = {"schema": "accounts.v1", "selected": selected, "accounts": {}}
    for acct in accounts:
        data["accounts"][acct.id] = {
            "id": acct.id,
            "subject_id": acct.subject_id,
            "display_name": acct.display_name,
            "state": acct.state,
            "handle_generation": acct.handle_generation,
            "enabled": bool(acct.enabled),
            "groups": [],
            "sources": [{"id": s.id, "role": s.role, "location": s.location}
                        for s in acct.sources],
            "secrets": [],
        }
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def make_switch_app(registry_path):
    """只造一个带 accounts router 的 FastAPI app（不启动真管理台）。"""
    app = FastAPI()
    app.include_router(_accounts_router.router)
    app.state.accounts_registry_path = str(registry_path)
    app.state.router_deps = types.SimpleNamespace(
        cfg={}, log=logging.getLogger("test.account_runtime"), store=None, wd=None, app=app)
    return app


async def _post_switch(app, account="target"):
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://testserver") as client:
        return await client.post("/api/account/switch", json={"account": account})


def _new_registry_dir(prefix):
    root = Path(tempfile.mkdtemp(prefix=prefix))
    regpath = root / "accounts.json"
    old = make_account(root, "old", "wxid_old")
    target = make_account(root, "target", "wxid_target")
    write_registry(regpath, "old", [old, target])
    return root, regpath, old, target

# ------------------------------------------------------------------ 1. 账号模式
async def case_account_mode():
    print("\n1) AccountRuntime 账号模式：按 account 新建 + 人设 + 私有资产 + 任务")
    root = Path(tempfile.mkdtemp(prefix="art-owned-"))
    acct = make_account(root, "acct1", "wxid_a")
    persona = root / "persona.md"
    persona.write_text("我是测试人设\n", encoding="utf-8")
    built = {}
    real_reader, real_sender = access.build_reader, access.build_sender

    def fake_reader(account, config, **kwargs):
        built["reader"] = (account, config, kwargs)
        return FakeReader()

    def fake_sender(account, config, **kwargs):
        built["sender"] = (account, config, kwargs)
        return FakeSender()

    access.build_reader, access.build_sender = fake_reader, fake_sender
    try:
        rt = art.AccountRuntime(acct, config={"bot": {"name": "小助手"}},
                                name="rt-owned", persona_path=persona,
                                group_refresh_sec=0,
                                tasks=[TaskSpec("poll", blocking())])
        check(rt.state == "created", "初始 state=created")
        check(rt.epoch == acct.handle_generation == 1, "epoch = handle_generation = 1")
        await rt.start()
        check(rt.running and rt.state == "running", "start 后 running")
        check(built.get("reader", (None,))[0] is acct, "build_reader 收到同一个 Account")
        check(built.get("sender", (None,))[0] is acct, "build_sender 收到同一个 Account")
        check(built.get("reader", (None, None, None))[2] == {},
              "工厂签名没有 base_dir/name 时不硬塞参数")
        check(rt.task_names() == ["poll"], "任务名 = poll（refresh_sec=0 不建群名任务）")
        check(rt.persona_text.startswith("我是测试人设"), "人设内容已读入")
        check(rt.persona_path == persona, "人设路径 = 传入的按号文件")
        check(rt.assets is not None, "私有资产入口已建（AccountAssets）")
        check(str(rt.assets.dir).endswith(str(Path("v2data") / "accounts" / "acct1")),
              "私有层路径落在临时 data root 下")
        desc = rt.describe()
        check(desc["account_id"] == "acct1" and desc["epoch"] == 1,
              "describe: account_id / epoch")
        check(desc["reader"]["type"] == "FakeReader", "describe: reader 类型")
        check(desc["persona"]["chars"] == len("我是测试人设\n"), "describe: 人设字数")
        check(bool(desc["assets"]) and "acct1" in desc["assets"]["dir"],
              "describe: 私有资产目录")
        check(desc["group_names"]["owned"] is True, "describe: 自建群名解析器 owned=True")
        check(desc["attached"] is False, "describe: attached=False（账号模式）")
        json.dumps(desc, ensure_ascii=False)
        check(True, "describe() 可 JSON 序列化")

        report = await rt.stop()
        check(rt.stopped and not rt.running, "stop 后 stopped")
        check(report["cancelled"] == ["poll"], "报告记录 poll 被取消")
        check(rt.reader.closed == 1 and rt.sender.closed == 1,
              "reader/sender 各 aclose 一次")
        check(report["errors"] == [], "stop 报告无错误")
        again = await rt.stop()
        check(again is report, "stop 幂等（同一份报告，不重复关闭）")
        check(rt.reader.closed == 1, "幂等 stop 没有再次 aclose")
        try:
            await rt.start()
            check(False, "stop 后再 start 应抛 RuntimeError")
        except RuntimeError:
            check(True, "stop 后再 start 抛 RuntimeError")


        regpath = root / "accounts.json"
        write_registry(regpath, "acct1", [acct])
        rt2 = art.AccountRuntime("acct1", config={}, registry=Registry(regpath),
                                 reader=FakeReader(), sender=FakeSender(),
                                 group_refresh_sec=0)
        check(rt2.account_id == "acct1" and rt2.account is not None,
              "字符串账号 id 经 registry 解析成 Account")
        try:
            art.AccountRuntime("nope", config={}, registry=Registry(regpath))
            check(False, "不存在的账号应抛 ValueError")
        except ValueError:
            check(True, "不存在的账号抛 ValueError")
    finally:
        access.build_reader, access.build_sender = real_reader, real_sender


# ------------------------------------------------------------------ 2. 同步 close / 失败清理
async def case_stop_variants():
    print("\n2) 停止语义：同步 close / 工厂失败清理")
    rt = art.AccountRuntime(None, reader=SyncCloseOnly(), sender=SyncCloseOnly(),
                            group_refresh_sec=0)
    await rt.start()
    check(rt.running, "无 account 但有注入通道也能 start")
    await rt.stop()
    check(rt.reader.closed == 1 and rt.sender.closed == 1, "同步 close() 也被调用")

    root = Path(tempfile.mkdtemp(prefix="art-fail-"))
    acct = make_account(root, "acct_fail", "wxid_f")
    reader = FakeReader()
    calls = []

    def bad_sender(account, config, **kwargs):
        calls.append(account)
        raise RuntimeError("sender 工厂失败")

    bad = art.AccountRuntime(acct, reader=reader, sender_factory=bad_sender,
                             group_refresh_sec=0)
    try:
        await bad.start()
        check(False, "sender 工厂失败应抛")
    except RuntimeError:
        check(True, "sender 工厂失败 -> start 抛错")
    check(bad.stopped, "失败后 state=stopped")
    check(reader.closed == 1, "已建好的 reader 被关闭（不漏句柄）")
    check(calls == [acct], "sender 工厂只被调用一次（不重试）")


# ------------------------------------------------------------------ 3. 群名 resolver
async def case_group_names():
    print("\n3) 群名 resolver：owned 模式（labels / 预热 / 后台任务）")
    root = Path(tempfile.mkdtemp(prefix="art-gn-"))
    acct = make_account(root, "acct_gn", "wxid_g")
    reader = FakeReader([{"id": "g1@chatroom", "display_name": "真实群名",
                          "is_group": True}])
    rt = art.AccountRuntime(acct, reader=reader, sender=FakeSender(),
                            group_labels={"g1@chatroom": "配置别名"},
                            group_refresh_sec=0.05, prime_group_names=True)
    await rt.start()
    check(isinstance(rt.group_names, GroupNameResolver), "自建 GroupNameResolver")
    check(rt.group_names.resolve("g1@chatroom") == "真实群名",
          "预热后展示真名（真名优先于 label）")
    check(rt.group_names.resolve("g9@chatroom", fallback="别名9") == "别名9",
          "未知群回退 fallback")
    check("group_names" in rt.task_names(), "periodic -> 建了 group_names 任务")
    check(rt.describe()["group_names"]["periodic"] is True, "describe: periodic=True")
    check(reader.sessions_calls >= 1, "预热真的读了 sessions()")
    await rt.stop()
    check(rt.group_names._closed is True, "stop 置群名解析器 _closed")


# ------------------------------------------------------------------ 4. attach 模式
async def case_attach_mode():
    print("\n4) attach 模式：复用启动期对象，不建任务、不重复关通道")
    root = Path(tempfile.mkdtemp(prefix="art-att-"))
    acct = make_account(root, "acct_att", "wxid_at")
    reader, sender = FakeReader(), FakeSender()
    inner = BotRuntime(reader=reader, sender=sender,
                       tasks=[TaskSpec("poll", blocking())], name="inner")
    await inner.start()
    resolver = GroupNameResolver()
    persona = root / "p.md"
    persona.write_text("attach 人设", encoding="utf-8")
    rt = art.AccountRuntime(acct, reader=reader, sender=sender, group_names=resolver,
                            group_labels={"g": "别名"}, persona_path=persona,
                            bot_runtime=inner)
    check(rt.attached is True, "attach 模式 attached=True")
    await rt.start()
    check(rt.running, "attach start -> running")
    check(rt.task_names() == ["poll"], "attach 不建任务（复用 inner 的 poll）")
    check(rt.reader is reader and rt.sender is sender, "attach 复用注入通道")
    check(rt.persona_text == "attach 人设", "attach 读人设内容")
    report = await rt.stop()
    check(inner.stopped, "attach stop 委托给 inner BotRuntime")
    check(reader.closed == 1 and sender.closed == 1,
          "通道只关一次（attach 不重复 aclose）")
    check(report["attached"] is True and report["errors"] == [],
          "报告 attached=True / 无错误")

    inner2 = BotRuntime(reader=FakeReader(), sender=FakeSender(), tasks=[])
    rt2 = art.AccountRuntime(acct, reader=FakeReader(), sender=FakeSender(),
                             bot_runtime=inner2)
    try:
        await rt2.start()
        check(False, "attach 未启动的 inner 应抛 RuntimeError")
    except RuntimeError:
        check(True, "attach 未启动的 inner 抛 RuntimeError")
    check(inner2.reader.closed == 0 and inner2.sender.closed == 0,
          "失败时没有关掉别人的通道")
    check(rt2.stopped, "失败后 state=stopped（已清理）")

    # attach 启动失败（注入运行时缺通道）：也不能替别人停生产
    class BadInner:
        started = True
        reader = None
        sender = None

        def __init__(self):
            self.stopped = False

        async def stop(self):
            self.stopped = True
            return {}

    bad_inner = BadInner()
    rt_bad = art.AccountRuntime(acct, bot_runtime=bad_inner)
    try:
        await rt_bad.start()
        check(False, "attach 缺 reader/sender 应抛 RuntimeError")
    except RuntimeError:
        check(True, "attach 缺 reader/sender -> RuntimeError")
    check(bad_inner.stopped is False,
          "attach 启动失败**不会**停掉注入的生产运行时")
    check(rt_bad.stopped, "attach 启动失败后 state=stopped（未动别人）")

    # 从未 start 的 attach 对象：stop 是安全的 no-op，不能替别人停生产
    inner3 = BotRuntime(reader=FakeReader(), sender=FakeSender(), tasks=[])
    await inner3.start()
    rt3 = art.AccountRuntime(acct, reader=inner3.reader, sender=inner3.sender,
                             bot_runtime=inner3)
    report3 = await rt3.stop()
    check(inner3.running and not inner3.stopped,
          "未 start 的 attach 对象 stop 不会停掉别人的生产")
    check(report3["errors"] == [] and rt3.stopped,
          "未 start 的 attach stop 返回空报告")
    await inner3.stop()


# ------------------------------------------------------------------ 5. describe 最小
async def case_describe_minimal():
    print("\n5) describe()：无账号也安全、可序列化")
    rt = art.AccountRuntime(None)
    desc = rt.describe()
    check(desc["account_id"] == "" and desc["assets"] is None,
          "无账号 -> account_id 空 / assets None")
    check(desc["state"] == "created" and desc["running"] is False,
          "describe: state=created / running=False")
    json.dumps(desc, ensure_ascii=False)
    check(True, "无账号 describe 可 JSON 序列化")

# ------------------------------------------------------------------ 6. hot_switch 成功
async def case_hot_switch_success():
    print("\n6) hot_switch 成功：停旧 -> select -> 建新 -> start -> 回读 -> 激活")
    root, regpath, old, target = _new_registry_dir("art-hot-ok-")
    registry = Registry(regpath)
    old_rt = FakeRuntime(old)
    old_rt.running = True
    new_rt = FakeRuntime(target)
    built, activated = [], []

    def factory(account, generation=None):
        built.append((account, generation))
        return new_rt

    def on_activated(runtime, result):
        activated.append((runtime, result))

    from app import runtime as _runtime_mod
    marker = Path(tempfile.mkdtemp(prefix="art-marker-")) / "restart.json"
    saved_marker = _runtime_mod.DEFAULT_RESTART_MARKER
    _runtime_mod.DEFAULT_RESTART_MARKER = marker
    try:
        result = await art.hot_switch(registry, "target", old_runtimes=[old_rt],
                                      runtime_factory=factory,
                                      logged_in="wxid_target",
                                      on_activated=on_activated)
    finally:
        _runtime_mod.DEFAULT_RESTART_MARKER = saved_marker

    check(result["status"] == "switched" and result["hot_switched"] is True,
          "status=switched / hot_switched=True")
    check(result["account"] == "target" and result["generation"] == 2,
          "account=target / generation=2")
    check(result["previous"] == "old", "previous=old")
    check(result["state"] == "ready", "state=ready（登录快照现算）")
    check(result["elapsed_sec"] >= 0, "elapsed_sec 有值")
    check(old_rt.stops == 1 and old_rt.running is False, "旧运行时停了一次")
    check(new_rt.starts == 1 and new_rt.running is True, "新运行时启动了一次")
    check(built and built[0][0].id == "target", "工厂收到目标 Account")
    check(built[0][1] == 2, "工厂收到 generation=2（签名有 generation 才传）")
    check(len(activated) == 1 and activated[0][0] is new_rt, "激活回调收到新运行时")
    check(result["runtime"] is new_rt
          and result["runtime_describe"].get("account_id") == "target",
          "返回 runtime + describe 摘要")
    disk = read_json(regpath)
    check(disk["selected"] == "target"
          and disk["accounts"]["target"]["handle_generation"] == 2,
          "磁盘 selected/generation 已落盘")
    check(not marker.exists(), "热切不写重启标记（软重启标记文件不存在）")

    # 工厂没有 generation 参数时只传 account（不硬塞关键字）
    root2, regpath2, old2, target2 = _new_registry_dir("art-hot-nogen-")
    rt2 = FakeRuntime(old2)
    rt2.running = True
    seen = []

    def factory2(account):
        seen.append(account)
        return FakeRuntime(target2)

    await art.hot_switch(Registry(regpath2), "target", old_runtimes=[rt2],
                         runtime_factory=factory2, logged_in="wxid_target")
    check(len(seen) == 1 and seen[0].id == "target",
          "工厂只有一个参数时只传 account（签名自适应）")


# ------------------------------------------------------------------ 7. 拒绝
async def case_hot_switch_reject():
    print("\n7) 目标 disabled / 不存在：拒绝且旧生产一根手指都不动")
    root, regpath, old, target = _new_registry_dir("art-hot-rej-")
    data = read_json(regpath)
    data["accounts"]["target"]["enabled"] = False
    Path(regpath).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    registry = Registry(regpath)
    old_rt = FakeRuntime(old)
    old_rt.running = True
    built = []

    def factory(account, generation=None):
        built.append(account)
        return FakeRuntime(account)

    try:
        await art.hot_switch(registry, "target", old_runtimes=[old_rt],
                             runtime_factory=factory, logged_in="wxid_target")
        check(False, "disabled 目标应抛 SwitchRejected")
    except SwitchRejected as exc:
        check(True, "disabled 目标 -> SwitchRejected")
        check(exc.code == "account_disabled", "code=account_disabled")
    check(old_rt.stops == 0 and old_rt.running is True, "旧生产一根手指都没动")
    check(read_json(regpath)["selected"] == "old", "磁盘 selected 未变")
    check(built == [], "没有建新运行时")

    try:
        await art.hot_switch(registry, "nope", old_runtimes=[old_rt],
                             runtime_factory=factory, logged_in="wxid_target")
        check(False, "不存在的目标应抛 SwitchRejected")
    except SwitchRejected as exc:
        check(exc.code == "account_not_found", "不存在 -> account_not_found")
    check(old_rt.stops == 0, "不存在时也没停生产")


# ------------------------------------------------------------------ 8. stop 失败 / 没有 stop
async def case_hot_switch_stop_rules():
    print("\n8) stop 失败仍停其余 / 没有 stop 拒绝 select")
    root, regpath, old, target = _new_registry_dir("art-hot-stop-")
    rt1 = FakeRuntime(old)
    rt1.running = True
    rt2 = FakeRuntime(old, fail_stop=True)
    rt2.running = True
    try:
        await art.hot_switch(Registry(regpath), "target", old_runtimes=[rt1, rt2],
                             runtime_factory=lambda a, generation=None: FakeRuntime(a),
                             logged_in="wxid_target")
        check(False, "有 stop 失败应抛 SwitchAborted")
    except SwitchAborted as exc:
        check(exc.code == "stop_failed", "code=stop_failed")
        check(len(exc.context.get("failures") or []) == 1, "记录 1 个失败回调")
    check(rt1.stops == 1 and rt2.stops == 1, "一失败仍停其余（每个各一次）")
    check(read_json(regpath)["selected"] == "old", "没有 select（selected 未变）")

    root2, regpath2, old2, target2 = _new_registry_dir("art-hot-nostop-")
    registry2 = Registry(regpath2)
    built = []

    def factory(account, generation=None):
        built.append(account)
        return FakeRuntime(account)

    try:
        await art.hot_switch(registry2, "target", old_runtimes=[],
                             runtime_factory=factory, logged_in="wxid_target")
        check(False, "没有 stop 应拒绝")
    except SwitchRejected as exc:
        check(exc.code == "no_stops", "没有 stop -> SwitchRejected(no_stops)")
    check(read_json(regpath2)["selected"] == "old" and built == [],
          "拒绝时没有 select、也没建新运行时")

    result = await art.hot_switch(registry2, "target", runtime_factory=factory,
                                  allow_empty_stops=True, logged_in="wxid_target")
    check(result["status"] == "switched" and result["generation"] == 2,
          "显式 allow_empty_stops=True 才允许切（生产已知停止）")

    try:
        await art.hot_switch(Registry(regpath2), "target", old_runtimes=[])
        check(False, "没有 runtime_factory 应抛 TypeError")
    except TypeError:
        check(True, "没有 runtime_factory -> TypeError（在停生产之前）")


# ------------------------------------------------------------------ 9. build / start 失败
async def case_hot_switch_build_start_failure():
    print("\n9) 新运行时 build/start 失败：SwitchUnconfirmed + 新对象已停")
    root, regpath, old, target = _new_registry_dir("art-hot-build-")
    old_rt = FakeRuntime(old)
    old_rt.running = True

    def bad_factory(account, generation=None):
        raise RuntimeError("建对象失败")

    try:
        await art.hot_switch(Registry(regpath), "target", old_runtimes=[old_rt],
                             runtime_factory=bad_factory, logged_in="wxid_target")
        check(False, "build 失败应抛 SwitchUnconfirmed")
    except SwitchUnconfirmed as exc:
        check(exc.code == "switch_unconfirmed", "build 失败 -> SwitchUnconfirmed")
        check(exc.context.get("reason") == "build_failed", "reason=build_failed")
    check(old_rt.stops == 1 and old_rt.running is False, "旧生产已停（失败矩阵如实）")
    check(read_json(regpath)["selected"] == "target",
          "注册表已切到新号（不自动回滚、不静默按旧号继续）")

    root2, regpath2, old2, target2 = _new_registry_dir("art-hot-startfail-")
    old_rt2 = FakeRuntime(old2)
    old_rt2.running = True
    new_rt2 = FakeRuntime(target2, fail_start=True)
    try:
        await art.hot_switch(Registry(regpath2), "target", old_runtimes=[old_rt2],
                             runtime_factory=lambda a, generation=None: new_rt2,
                             logged_in="wxid_target")
        check(False, "start 失败应抛 SwitchUnconfirmed")
    except SwitchUnconfirmed as exc:
        check(exc.context.get("reason") == "start_failed",
              "start 失败 -> reason=start_failed")
    check(new_rt2.stops == 1 and new_rt2.running is False,
          "新运行时被停掉（生产保持停止）")


# ------------------------------------------------------------------ 10. 二次对账 / 激活回调
async def case_hot_switch_postchecks():
    print("\n10) 二次回读 / 运行时账号不符 / 激活回调失败：全部 fail-closed")
    root, regpath, old, target = _new_registry_dir("art-hot-wrong-")
    registry = Registry(regpath)
    old_rt = FakeRuntime(old)
    old_rt.running = True
    wrong = FakeRuntime(old)                 # 账号是 old，不是 target
    try:
        await art.hot_switch(registry, "target", old_runtimes=[old_rt],
                             runtime_factory=lambda a, generation=None: wrong,
                             logged_in="wxid_target")
        check(False, "运行时账号不符应抛 SwitchUnconfirmed")
    except SwitchUnconfirmed as exc:
        check(exc.context.get("reason") == "post_activate_mismatch",
              "账号不符 -> post_activate_mismatch")
        checks = [p.get("check") for p in (exc.context.get("problems") or [])]
        check("runtime_account" in checks, "problems 记录 runtime_account")
    check(wrong.stops == 1, "账号不符的新运行时被停")

    root2, regpath2, old2, target2 = _new_registry_dir("art-hot-drift-")
    registry2 = Registry(regpath2)
    old_rt2 = FakeRuntime(old2)
    old_rt2.running = True
    good = FakeRuntime(target2)

    def drift_factory(account, generation=None):
        data = read_json(regpath2)
        data["selected"] = "old"
        Path(regpath2).write_text(json.dumps(data, ensure_ascii=False),
                                  encoding="utf-8")
        return good

    try:
        await art.hot_switch(registry2, "target", old_runtimes=[old_rt2],
                             runtime_factory=drift_factory, logged_in="wxid_target")
        check(False, "磁盘漂移应抛 SwitchUnconfirmed")
    except SwitchUnconfirmed as exc:
        check(exc.context.get("reason") == "post_activate_mismatch",
              "磁盘漂移 -> post_activate_mismatch")
        checks = [p.get("check") for p in (exc.context.get("problems") or [])]
        check("persisted_selected" in checks, "problems 记录 persisted_selected")
    check(good.stops == 1, "漂移时新运行时被停")

    root3, regpath3, old3, target3 = _new_registry_dir("art-hot-act-")
    old_rt3 = FakeRuntime(old3)
    old_rt3.running = True
    new_rt3 = FakeRuntime(target3)

    def bad_activate(runtime, result):
        raise RuntimeError("激活失败")

    try:
        await art.hot_switch(Registry(regpath3), "target", old_runtimes=[old_rt3],
                             runtime_factory=lambda a, generation=None: new_rt3,
                             logged_in="wxid_target",
                             on_activated=bad_activate)
        check(False, "激活回调失败应抛 SwitchUnconfirmed")
    except SwitchUnconfirmed as exc:
        check(exc.context.get("reason") == "activate_callback_failed",
              "激活回调失败 -> activate_callback_failed")
    check(new_rt3.stops == 1, "激活失败 -> 新运行时被停")

# ------------------------------------------------------------------ 11. admin 路由
async def case_admin_hot_path():
    print("\n11) admin 路由：switched / unavailable 降级 / 失败不降级")
    # a) 热切成功：不走 stops、need_restart=false
    root, regpath, old, target = _new_registry_dir("art-api-hot-")
    app = make_switch_app(regpath)
    stops_calls = []
    app.state.account_switch_stops = [lambda: stops_calls.append("stop")]

    async def hot_ok(registry, target_id):
        return {"status": "switched", "account": target_id, "generation": 2,
                "state": "ready", "previous": "old", "hot_switched": True,
                "elapsed_sec": 0.01, "runtime": {"account_id": target_id}}

    app.state.account_hot_switch = hot_ok
    res = await _post_switch(app)
    body = res.json()
    check(res.status_code == 200, "热切成功 -> 200")
    check(body.get("hot_switched") is True and body.get("need_restart") is False,
          "hot_switched=true / need_restart=false")
    check(body.get("restart_required") is False and body.get("restart_reasons") == [],
          "restart_required=false / 无 restart_reasons")
    check(body.get("account") == "target" and body.get("generation") == 2
          and body.get("previous") == "old", "account/generation/previous 正确")
    check(body.get("hot_switch", {}).get("status") == "switched",
          "hot_switch.status=switched")
    check(stops_calls == [], "热切路径不走 stops（不写重启标记）")
    check(read_json(regpath)["selected"] == "old",
          "假 provider 不碰注册表（路由不替它切）")

    # b) unavailable -> 自动降级软重启（旧路径），并如实写清原因
    root, regpath, old, target = _new_registry_dir("art-api-degrade-")
    app = make_switch_app(regpath)
    calls = []
    app.state.account_switch_stops = [lambda: calls.append("stop")]

    async def hot_unavailable(registry, target_id):
        return {"status": "unavailable", "reason": "15 项依赖仍是启动期单例",
                "blockers": [{"id": 1, "item": "CFG", "reason": "startup"}],
                "restart_reasons": ["#1 CFG：启动期单例"]}

    app.state.account_hot_switch = hot_unavailable
    real_login = sw.detect_logged_in
    sw.detect_logged_in = lambda: "wxid_target"
    try:
        res = await _post_switch(app)
    finally:
        sw.detect_logged_in = real_login
    body = res.json()
    check(res.status_code == 200, "unavailable -> 降级软重启 200")
    check(body.get("need_restart") is True and body.get("hot_switched") is False,
          "need_restart=true / hot_switched=false")
    check(body.get("restart_required") is True, "restart_required=true")
    check(body.get("restart_reasons") == ["#1 CFG：启动期单例"],
          "restart_reasons 原样透传（如实原因）")
    check(body.get("hot_switch", {}).get("status") == "unavailable",
          "hot_switch.status=unavailable")
    check(calls == ["stop"], "降级路径执行了 stop（先停后切）")
    disk = read_json(regpath)
    check(disk["selected"] == "target"
          and disk["accounts"]["target"]["handle_generation"] == 2,
          "降级后注册表已切（generation+1）")

    # c) 热切失败：不降级（stops 一次都不调）
    cases = [
        (SwitchUnconfirmed("switch_unconfirmed", "回读失败",
                           reason="post_activate_mismatch"), 500, "switch_unconfirmed"),
        (SwitchAborted("stop_failed", "停失败"), 500, "switch_aborted"),
        (SwitchRejected("account_disabled", "停用"), 400, "account_disabled"),
    ]
    for exc, status_code, code in cases:
        root, regpath, old, target = _new_registry_dir("art-api-fail-")
        app = make_switch_app(regpath)
        calls = []
        app.state.account_switch_stops = [lambda: calls.append("stop")]

        async def hot_fail(registry, target_id, _exc=exc):
            raise _exc

        app.state.account_hot_switch = hot_fail
        res = await _post_switch(app)
        body = res.json()
        check(res.status_code == status_code, "热切失败 %s -> %s" % (code, status_code))
        check(body.get("code") == code, "热切失败码 = %s" % code)
        check(body.get("hot_switched") is False, "%s: hot_switched=false" % code)
        check(calls == [], "%s: 不降级（stops 一次没调）" % code)

    # d) 未知异常：500 hot_switch_failed，也不降级
    root, regpath, old, target = _new_registry_dir("art-api-boom-")
    app = make_switch_app(regpath)
    calls = []
    app.state.account_switch_stops = [lambda: calls.append("stop")]

    async def hot_boom(registry, target_id):
        raise RuntimeError("编排炸了")

    app.state.account_hot_switch = hot_boom
    res = await _post_switch(app)
    body = res.json()
    check(res.status_code == 500 and body.get("code") == "hot_switch_failed",
          "未知异常 -> 500 hot_switch_failed")
    check(calls == [], "未知异常也不降级")
    check(body.get("need_restart") is True,
          "未知异常 need_restart=true（生产状态需人工确认）")

    # e) 没有 provider -> 旧软重启契约不变（need_restart=true）
    root, regpath, old, target = _new_registry_dir("art-api-none-")
    app = make_switch_app(regpath)
    app.state.account_switch_stops = [lambda: None]
    app.state.account_hot_switch = None
    real_login = sw.detect_logged_in
    sw.detect_logged_in = lambda: "wxid_target"
    try:
        res = await _post_switch(app)
    finally:
        sw.detect_logged_in = real_login
    body = res.json()
    check(body.get("need_restart") is True and body.get("hot_switched") is False,
          "无 provider -> 旧软重启契约（need_restart=true）")
    check(body.get("hot_switch", {}).get("status") == "unavailable",
          "无 provider 也如实标注 unavailable")


# ------------------------------------------------------------------ 12. provider 挂接
async def case_install_provider():
    print("\n12) install_hot_switch_provider：挂 app.state + 与 stops provider 共存")
    made = []

    class FakeApp:
        def __init__(self):
            self.state = types.SimpleNamespace()

    fake_module = types.SimpleNamespace()

    def create_app(*args, **kwargs):
        made.append((args, kwargs))
        return FakeApp()

    fake_module.create_app = create_app
    provider = lambda *a, **k: {"status": "unavailable"}
    wrapped = art.install_hot_switch_provider(fake_module, provider)
    app1 = fake_module.create_app("x", 1)
    check(app1.state.account_hot_switch is provider,
          "app.state.account_hot_switch 挂上了")
    check(made and made[0] == (("x", 1), {}), "原 create_app 参数原样透传")
    provider2 = lambda *a, **k: {"status": "ready"}
    wrapped2 = art.install_hot_switch_provider(fake_module, provider2)
    check(wrapped2 is wrapped, "重复 install 不套娃（返回同一个包装）")
    app2 = fake_module.create_app()
    check(app2.state.account_hot_switch is provider2,
          "重复 install 只更新 provider")

    fake_module2 = types.SimpleNamespace()
    fake_module2.create_app = lambda *a, **k: FakeApp()
    install_stops_provider(fake_module2, lambda: ["s"])
    art.install_hot_switch_provider(fake_module2, provider)
    app3 = fake_module2.create_app()
    check(app3.state.account_switch_stops is not None
          and app3.state.account_hot_switch is provider,
          "stops + hot 两个 provider 同时生效（互不覆盖）")
    try:
        art.install_hot_switch_provider(types.SimpleNamespace(), provider)
        check(False, "没有 create_app 应抛 TypeError")
    except TypeError:
        check(True, "没有 create_app 抛 TypeError")

# ------------------------------------------------------------------ 13. bot 接线
async def case_bot_wiring():
    print("\n13) bot.py 接线：22 项依赖表 / 真工厂 / 未就绪无副作用 / attach 零副作用 / 激活重绑")
    import app.bot as bot

    deps = bot._HOT_SWITCH_DEPENDENCIES
    ids = [d["id"] for d in deps]
    check(len(deps) == 22 and ids == list(range(1, 23)),
          "依赖表 22 项、id 1..22 连续")
    check({d["status"] for d in deps} <= {"objectified", "startup", "partial", "not_switched"},
          "status 取值合法")
    objectified = sorted(d["id"] for d in deps if d["status"] == "objectified")
    # 阶段 4b 第 5 步：+#14 闸 / #15 限频 / #16 digest / #20 catchup / #22 缓存键
    check(objectified == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 20, 21, 22],
          "已对象化 = 全部账号态项（其余 3 项 not_switched）")
    blockers = bot._hot_switch_blockers()
    check(blockers == [], "阶段 4b 第 5 步后 blocker 清零")
    check(1 not in [b["id"] for b in blockers], "配置层（#1）不阻塞热切")
    check({2, 3, 4, 8, 9, 10, 11, 12, 13, 14, 15, 16, 20, 22}.isdisjoint(
              [b["id"] for b in blockers]),
          "全部账号态项不再阻塞热切")
    report = bot._hot_switch_report()
    check(report["status"] == "ready" and report.get("available") is True,
          "就绪报告 ready/available（热切真正可用）")
    check(report["restart_reasons"] == [], "restart_reasons 空")
    check(report["blockers"] == [], "blockers 空")

    # 未就绪 -> provider 无副作用
    root, regpath, old, target = _new_registry_dir("art-bot-")
    before = Path(regpath).read_bytes()
    outcome = await bot._account_hot_switch(Registry(regpath), "target")
    check(outcome["status"] == "unavailable",
          "未就绪时 _account_hot_switch 返回 unavailable")
    check(Path(regpath).read_bytes() == before,
          "未就绪时注册表一个字节没变（无副作用）")
    check(bot._ACCOUNT_RUNTIME is None, "测试进程里没有账号运行时（未走 main）")

    # 阶段 4b 第 2 步：真工厂（按号 cfg + 新建通道 + brain/stickers + 群别名 + 任务清单）
    fake_base = Path(tempfile.mkdtemp(prefix="art-factory-"))
    (fake_base / "config.yaml").write_text(
        "bot:\n  name: 工厂号\n  groups:\n    - id: g1@chatroom\n      label: 工厂群\n"
        "behavior: {}\nai:\n  base_url: http://127.0.0.1:1/v1\n  api_key: x\n  model: m\n"
        "weflow:\n  base_url: http://127.0.0.1:1\n  token: t\n  use_sse: false\n"
        "sender:\n  mode: manual\nretrieve:\n  use_vector: false\n",
        encoding="utf-8")
    saved_base = bot.BASE_DIR
    saved_registry_path = bot._switch_registry_path
    bot.BASE_DIR = fake_base
    bot._switch_registry_path = lambda: Path(regpath)
    built_rt = None
    try:
        built_rt = await bot._build_account_runtime_after_switch(target, 2)
        check(isinstance(built_rt, art.AccountRuntime), "工厂返回 AccountRuntime")
        check(built_rt.attached is False, "R1：工厂建出来的 attached=False（不是 attach 运行时）")
        check(built_rt.account_id == "target", "工厂建出来的是目标账号")
        check(built_rt.cfg["bot"]["name"] == "工厂号", "按号 cfg 生效（公共配置）")
        check(built_rt.group_labels == {"g1@chatroom": "工厂群"}, "群别名来自目标号 groups")
        check(built_rt.brain is not None and built_rt.stickers is not None,
              "工厂已建 brain / stickers（激活前就能校验）")
        check(str(built_rt.brain.persona_path).endswith("persona.md"),
              "brain 人设路径按号解析")
        specs = [getattr(s, "name", "") for s in built_rt._task_specs]
        check("poll" in specs and "sse" not in specs and "index" not in specs,
              "任务清单：poll 必在；use_sse=false / store=None 时不加 sse、index")
        check(built_rt.reader is not None and built_rt.sender is not None,
              "工厂已新建 reader/sender（start 之前就有，R1 可提前对账）")
        check(built_rt.reader is not bot.wf and built_rt.sender is not bot.sender,
              "新通道不是进程启动期那对（不复用旧生产）")
        # 阶段 4b 第 5 步：真工厂必须把 #14/#15/#20 的对象也建出来（#16 没有 store 时为 None）
        check(built_rt.limits is not None and built_rt.limits.snapshot() == {
            "user_last": 0, "sent_min": 0, "sent_hour": 0, "sent_day": 0},
            "真工厂：#15 新号限频对象存在且计数为空")
        check(built_rt.catchup is not None and built_rt.catchup.account_id == "target"
              and built_rt.catchup.namespace == "target",
              "真工厂：#20 补拉会话按目标号命名")
        check(str(built_rt.catchup.cursor_key("g1")) == "weflow:cursor:target:g1",
              "真工厂：#20 游标键带账号命名空间")
        check(built_rt.readonly_gate is not None
              and built_rt.readonly_gate.expected_account == "target",
              "真工厂：#14 只读闸绑定目标号")
        check(built_rt.digest is None,
              "真工厂：#16 没有 store -> digest worker=None（不假装有线程）")
    finally:
        bot.BASE_DIR = saved_base
        bot._switch_registry_path = saved_registry_path
        if built_rt is not None:
            await built_rt.stop()

    # attach：零副作用（不建任务、不打 INFO、不重复关通道）
    reader, sender = FakeReader(), FakeSender()
    inner = BotRuntime(reader=reader, sender=sender,
                       tasks=[TaskSpec("poll", blocking())], name="inner")
    await inner.start()
    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    cap = Capture(level=logging.INFO)
    loggers = [bot.log, logging.getLogger("bot.account_runtime")]
    old_levels = [lg.level for lg in loggers]
    for lg in loggers:
        lg.setLevel(logging.INFO)
        lg.addHandler(cap)
    try:
        rt = await bot._attach_account_runtime(inner)
    finally:
        for lg, level in zip(loggers, old_levels):
            lg.removeHandler(cap)
            lg.setLevel(level)
    check(isinstance(rt, art.AccountRuntime) and rt.attached,
          "attach 返回 AccountRuntime(attached)")
    check(rt.running, "attach 后 running")
    check(rt.task_names() == ["poll"], "attach 不新增任务")
    check(records == [], "attach 期没有 INFO+ 日志（默认启动日志不变）")
    check(rt.describe()["account_id"] == "",
          "未设 BOT_ACCOUNT -> account 为空（默认路径）")
    await rt.stop()
    check(inner.stopped and reader.closed == 1 and sender.closed == 1,
          "attach stop 走 inner、通道只关一次")

    # 激活：重绑模块级引用（群名保留共享单例）
    saved = (bot.wf, bot.sender, bot._RUNTIME, bot._ACCOUNT_RUNTIME)
    saved_brain, saved_stickers = bot.brain, bot.STICKERS
    saved_states, saved_self, saved_start = bot.STATES, bot.SELF_WXID, bot.START_TS
    from prompts import persona_store
    old_reader = bot.GROUP_NAMES.reader
    old_labels = dict(getattr(bot.GROUP_NAMES, "_labels", {}))
    new_reader, new_sender = FakeReader(), FakeSender()
    new_rt = FakeRuntime(target)
    new_rt.reader, new_rt.sender = new_reader, new_sender
    new_rt.group_labels = {"x999@chatroom": "新号别名"}
    new_rt.account_id = "target"
    # 阶段 4b 第 1 步：cfg 也是「已对象化」的一项 —— 激活必须能拿到新账号的配置
    # （这里给同一份 CFG，等价于「切到读同一份配置的号」，_bind_config 是幂等的）
    new_rt.cfg = bot.CFG

    new_rt.brain = types.SimpleNamespace(name="new-brain", _settings_path="fake-ai.json")
    new_rt.stickers = types.SimpleNamespace(dir="new-stickers")
    # 阶段 4b 第 3 步：#8/#9/#10 也必须由运行时提供（缺一不可）
    new_rt.states = {"x999@chatroom": types.SimpleNamespace(
        alias="新号别名", sandbox=False, pending={}, last_id=0)}
    new_rt.self_wxid = "wxid_new"
    new_rt.start_ts = 123456
    new_rt.persona_path = target / "persona.md" if hasattr(target, "joinpath") else None
    try:
        bot._activate_hot_switch_runtime(new_rt, {"generation": 2})
        check(bot.wf is new_reader and bot.sender is new_sender,
              "激活：wf/sender 已换")
        check(bot.brain is new_rt.brain and bot.STICKERS is new_rt.stickers,
              "激活：brain(#4)/表情库(#3) 已换")
        check(bot.GROUP_NAMES.reader is new_reader,
              "激活：群名解析器换 reader（保留单例）")
        check(bot.GROUP_NAMES.resolve("x999@chatroom", fallback="旧") == "新号别名",
              "激活：labels 换成新号")
        check(bot._ACCOUNT_RUNTIME is new_rt, "激活：_ACCOUNT_RUNTIME 指向新对象")
    finally:
        bot.wf, bot.sender, bot._RUNTIME, bot._ACCOUNT_RUNTIME = saved
        bot.brain, bot.STICKERS = saved_brain, saved_stickers
        bot.STATES, bot.SELF_WXID, bot.START_TS = saved_states, saved_self, saved_start
        persona_store.clear_active()
        try:
            import llm.brain as _brain_mod
            _brain_mod.set_active_account("")
        except Exception:                                  # noqa: BLE001
            pass
        bot.GROUP_NAMES.set_reader(old_reader)
        bot.GROUP_NAMES.set_labels(old_labels)
    try:
        bot._activate_hot_switch_runtime(types.SimpleNamespace(reader=None, sender=None))
        check(False, "激活缺少 reader/sender 应抛")
    except RuntimeError:
        check(True, "激活缺少 reader/sender -> RuntimeError（拒绝半切换）")
    try:
        bot._activate_hot_switch_runtime(
            types.SimpleNamespace(reader=FakeReader(), sender=FakeSender(), cfg={}))
        check(False, "激活缺少 cfg 应抛（#1 已声明对象化）")
    except RuntimeError:
        check(True, "激活缺少 cfg -> RuntimeError（拒绝半切换）")

    # 就绪路径接线（假 blockers + 假工厂，走真 hot_switch）：证明 ready 时会真热切
    root2, regpath2, old2, target2 = _new_registry_dir("art-bot-ready-")
    old_rt = FakeRuntime(old2)
    old_rt.running = True
    new_rt2 = FakeRuntime(target2)
    activated = []
    saved_blockers = bot._hot_switch_blockers
    saved_factory = bot._build_account_runtime_after_switch
    saved_activate = bot._activate_hot_switch_runtime
    saved_acct_rt = bot._ACCOUNT_RUNTIME
    bot._hot_switch_blockers = lambda: []
    bot._build_account_runtime_after_switch = lambda account, generation=None: new_rt2
    bot._activate_hot_switch_runtime = lambda runtime, result=None: activated.append(runtime)
    bot._ACCOUNT_RUNTIME = old_rt
    try:
        out = await bot._account_hot_switch(Registry(regpath2), "target")
    finally:
        bot._hot_switch_blockers = saved_blockers
        bot._build_account_runtime_after_switch = saved_factory
        bot._activate_hot_switch_runtime = saved_activate
        bot._ACCOUNT_RUNTIME = saved_acct_rt
    check(out["status"] == "switched" and out["hot_switched"] is True,
          "就绪时 _account_hot_switch 走 hot_switch -> switched")
    check(old_rt.stops == 1 and new_rt2.starts == 1, "旧停新起各一次")
    check(activated == [new_rt2], "激活回调由 bot 接线传入")
    check(read_json(regpath2)["selected"] == "target",
          "热切后磁盘 selected=target")


# ------------------------------------------------------------------ main
async def main_async():
    logging.basicConfig(level=logging.CRITICAL)
    await case_account_mode()
    await case_stop_variants()
    await case_group_names()
    await case_attach_mode()
    await case_describe_minimal()
    await case_hot_switch_success()
    await case_hot_switch_reject()
    await case_hot_switch_stop_rules()
    await case_hot_switch_build_start_failure()
    await case_hot_switch_postchecks()
    await case_admin_hot_path()
    await case_install_provider()
    await case_bot_wiring()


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
