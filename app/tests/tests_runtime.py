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

import access
from accounts import Account, Registry, Source
from app.runtime import (
    BotRuntime, SwitchGuard, TaskSpec, clear_restart_marker,
    install_stops_provider, read_restart_marker, write_restart_marker,
)
from admin.routers import accounts as _accounts_router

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
    def __init__(self):
        self.closed = 0

    async def aclose(self):
        self.closed += 1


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


def make_account(root, acct_id, subject):
    src = Path(root) / ("db_" + acct_id)
    src.mkdir(parents=True, exist_ok=True)
    return Account(
        id=acct_id,
        subject_id=subject,
        display_name=acct_id,
        state="locked",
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
            "enabled": True,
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
        cfg={}, log=logging.getLogger("test.runtime"), store=None, wd=None, app=app)
    return app


# ------------------------------------------------------------------ 1. start / stop
async def case_start_stop():
    print("\n1) BotRuntime.start / stop：任务句柄 + 通道关闭")
    reader, sender = FakeReader(), FakeSender()
    ev = asyncio.Event()

    async def poll():
        await ev.wait()

    async def sse():
        await ev.wait()

    rt = BotRuntime(reader=reader, sender=sender,
                    tasks=[TaskSpec("poll", poll), TaskSpec("sse", sse)],
                    name="t1", stop_timeout=2.0)
    check(rt.state == "created" and not rt.running, "初始 state=created")
    await rt.start()
    check(rt.running and rt.state == "running", "start 后 running")
    check(rt.task_names() == ["poll", "sse"], "任务名/顺序 = poll, sse")
    check(rt.task("poll") is not None and not rt.task("poll").done(), "poll 任务在跑")
    check(rt.task("sse") is not None and not rt.task("sse").done(), "sse 任务在跑")

    report = await rt.stop()
    check(rt.state == "stopped" and not rt.running, "stop 后 stopped")
    check(report["cancelled"] == ["poll", "sse"], "报告记录两个被取消的任务")
    check(all(t.done() for t in rt.tasks), "两个任务都已结束")
    check(all(t.cancelled() for t in rt.tasks), "两个任务都是 cancelled（不是异常退出）")
    check(reader.closed == 1 and sender.closed == 1, "reader/sender 各 aclose 一次")
    check(report["errors"] == [], "stop 报告无错误")
    check(report["timed_out"] == [], "没有超时")


# ------------------------------------------------------------------ 2. 幂等 / 防护
async def case_idempotent_guards():
    print("\n2) 幂等 stop + 重复 start 防护")
    reader, sender = FakeReader(), FakeSender()
    rt = BotRuntime(reader=reader, sender=sender, tasks=[("w", blocking())])
    await rt.start()
    first = await rt.stop()
    second = await rt.stop()
    check(second is first, "第二次 stop 返回同一份报告（没有重复执行清理）")
    check(reader.closed == 1 and sender.closed == 1, "通道只 close 一次")
    try:
        await rt.start()
        check(False, "stop 后再 start 应抛 RuntimeError")
    except RuntimeError as exc:
        check("只能调用一次" in str(exc), "stop 后再 start 抛 RuntimeError（防止双份生产）")

    rt2 = BotRuntime(reader=FakeReader(), sender=FakeSender(), tasks=[])
    await rt2.start()
    try:
        await rt2.start()
        check(False, "重复 start 应抛 RuntimeError")
    except RuntimeError:
        check(True, "重复 start 抛 RuntimeError")
    await rt2.stop()

    rt3 = BotRuntime(reader=FakeReader(), sender=FakeSender(), tasks=[])
    rep = await rt3.stop()
    check(rep["errors"] == [] and rt3.state == "stopped", "未 start 直接 stop：安全 no-op")


# ------------------------------------------------------------------ 3. 账号模式
async def case_account_build():
    print("\n3) 账号模式：access.build_reader / build_sender")
    tmp = Path(tempfile.mkdtemp(prefix="rt-build-"))
    acct = make_account(tmp, "acct", "wxid_acct")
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
        rt = BotRuntime(acct, config={"bot": {"name": "A"}}, tasks=[], name="acct-rt")
        await rt.start()
        check(built.get("reader", (None,))[0] is acct, "build_reader 收到同一个 Account")
        check(built.get("sender", (None,))[0] is acct, "build_sender 收到同一个 Account")
        # 🔴 任务 B（账户改名联动）：bot_name = display_name > config.bot.name > id。
        # make_account 的 display_name 就是 "acct"，所以这里**不能**再期望 config 的 "A"。
        check(built["sender"][2].get("bot_name") == "acct",
              "build_sender 的 bot_name = 账号 display_name（display_name 压过 config）")
        check(isinstance(rt.reader, FakeReader) and isinstance(rt.sender, FakeSender),
              "运行时使用工厂返回的 reader/sender")
        await rt.stop()
        check(rt.reader.closed == 1 and rt.sender.closed == 1, "账号模式的通道也关闭")

        # display_name 为空 -> 回落 config.bot.name（迁移前的行为）
        acct2 = make_account(tmp, "acct2", "wxid_acct2")
        acct2.display_name = ""
        rt2 = BotRuntime(acct2, config={"bot": {"name": "A"}}, tasks=[], name="acct-rt2")
        await rt2.start()
        check(built["sender"][2].get("bot_name") == "A",
              "display_name 为空 -> bot_name 回落 config.bot.name")
        await rt2.stop()
    finally:
        access.build_reader, access.build_sender = real_reader, real_sender

    # attach 模式：给了 reader/sender 就**不**调用 access 工厂（bot.py 默认路径）
    def boom(*a, **k):
        raise AssertionError("attach 模式不应调用 build_*")

    access.build_reader = access.build_sender = boom
    try:
        rt = BotRuntime(reader=FakeReader(), sender=FakeSender(), tasks=[])
        await rt.start()
        await rt.stop()
        check(True, "attach 模式不调用 access.build_*（默认行为不变的关键）")
    finally:
        access.build_reader, access.build_sender = real_reader, real_sender

    # 同步 close 也兼容
    rt = BotRuntime(reader=SyncCloseOnly(), sender=SyncCloseOnly(), tasks=[])
    await rt.start()
    await rt.stop()
    check(rt.reader.closed == 1 and rt.sender.closed == 1, "同步 close() 也被调用")


# ------------------------------------------------------------------ 4. 超时兜底
async def case_stop_timeout():
    print("\n4) stop 超时兜底：拖延退出也不挂死")
    started = asyncio.Event()

    async def slow():
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            # 故意延迟 0.15s 才退出：stop_timeout=0.02 会先超时，再兜底等 1s
            await asyncio.sleep(0.15)

    rt = BotRuntime(reader=FakeReader(), sender=FakeSender(), tasks=[("slow", slow)],
                    stop_timeout=0.02)
    await rt.start()
    await started.wait()
    t0 = asyncio.get_running_loop().time()
    report = await rt.stop()
    elapsed = asyncio.get_running_loop().time() - t0
    check(rt.task("slow").done(), "拖延的任务最终结束")
    check(elapsed < 2.0, "stop 在兜底窗口内返回（不无限等）")
    check(report["timed_out"] == [] or "slow" in report["timed_out"],
          "报告如实记录超时（或任务已在兜底窗口结束）")


# ------------------------------------------------------------------ 5. webapp 挂接
async def case_install_stops():
    print("\n5) install_stops_provider：把 stops 挂到 app.state")
    made = []

    class FakeApp:
        def __init__(self):
            self.state = types.SimpleNamespace()

    fake_module = types.SimpleNamespace()

    def create_app(*args, **kwargs):
        made.append((args, kwargs))
        return FakeApp()

    fake_module.create_app = create_app
    provider1 = lambda: ["stop-1"]
    provider2 = lambda: ["stop-2"]
    wrapped = install_stops_provider(fake_module, provider1)
    app1 = fake_module.create_app("a", 1)
    check(app1.state.account_switch_stops is provider1, "第一个 app 挂上 provider1")
    check(made and made[0] == (("a", 1), {}), "原 create_app 的参数原样透传")

    wrapped2 = install_stops_provider(fake_module, provider2)
    check(wrapped2 is wrapped, "重复 install 不套娃（返回同一个包装）")
    app2 = fake_module.create_app()
    check(app2.state.account_switch_stops is provider2, "重复 install 只更新 provider")
    check(len(made) == 2, "每个 app 只调用一次原 create_app")


# ------------------------------------------------------------------ 6. 重启标记
async def case_marker():
    print("\n6) 重启标记：原子写 / 读回 / 清理")
    tmp = Path(tempfile.mkdtemp(prefix="rt-marker-"))
    marker = tmp / "sub" / ".restart-requested.json"
    path = write_restart_marker("new", 7, reason="test", marker_path=marker,
                                extra={"observed": {"status": "switched"}})
    check(path == marker and marker.is_file(), "标记文件已写")
    data = read_restart_marker(marker)
    check(data and data.get("account") == "new" and data.get("generation") == 7,
          "读回 account/generation")
    check(data.get("schema") == "bot.restart.v1" and data.get("reason") == "test",
          "schema/reason 正确")
    check(data.get("observed", {}).get("status") == "switched", "extra 字段保留")
    check(not marker.with_name(marker.name + ".tmp").exists(), "临时文件已替换（无残留）")
    check(clear_restart_marker(marker) and not marker.exists(), "可清理")
    check(read_restart_marker(marker) is None, "清理后读回 None")


# ------------------------------------------------------------------ 7. SwitchGuard
async def case_guard():
    print("\n7) SwitchGuard：stop 后观察 select / 超时如实返回")
    tmp = Path(tempfile.mkdtemp(prefix="rt-guard-"))
    regpath = tmp / "accounts.json"
    old = make_account(tmp, "old", "wxid_old")
    target = make_account(tmp, "target", "wxid_target")
    write_registry(regpath, "old", [old, target])

    reader, sender = FakeReader(), FakeSender()
    rt = BotRuntime(reader=reader, sender=sender, tasks=[("poll", blocking())])
    await rt.start()
    seen = []
    guard = SwitchGuard(regpath, timeout=3.0, interval=0.02,
                        on_switched=lambda result: seen.append(result))
    stop = guard.wrap(rt)
    report = await stop()
    check(rt.stopped and reader.closed == 1, "guard 的 stop 先停运行时")
    check(guard._task is not None and not guard._task.done(), "观察任务已挂起")
    reg = Registry(regpath)
    reg.select("target")
    reg.save()
    result = await guard.wait(2.0)
    check(result and result.get("status") == "switched", "检测到 select -> switched")
    check(result.get("selected") == "target" and result.get("previous") == "old",
          "记录 previous/selected")
    check(result.get("generation_changed") is True, "记录 generation 变化")
    check(len(seen) == 1 and seen[0]["selected"] == "target", "on_switched 回调执行")

    # 超时：不改注册表
    tmp2 = Path(tempfile.mkdtemp(prefix="rt-guard-timeout-"))
    regpath2 = tmp2 / "accounts.json"
    write_registry(regpath2, "old", [make_account(tmp2, "old", "wxid_old")])
    rt2 = BotRuntime(reader=FakeReader(), sender=FakeSender(), tasks=[])
    await rt2.start()
    timeouts = []
    quiet = logging.getLogger("test.runtime.guard")
    quiet.propagate = False
    quiet.addHandler(logging.NullHandler())
    guard2 = SwitchGuard(regpath2, timeout=0.2, interval=0.02,
                         on_timeout=lambda result: timeouts.append(result),
                         logger=quiet)
    await guard2.wrap(rt2)()
    result2 = await guard2.wait(2.0)
    check(result2 and result2.get("status") == "timeout", "没变化 -> timeout")
    check(len(timeouts) == 1, "on_timeout 回调执行")


# ------------------------------------------------------------------ 8. switch 集成（runtime.stops）
async def case_switch_with_runtime_stops():
    print("\n8) switch 集成：注入 runtime.stops() -> 200（不再 501）")
    tmp = Path(tempfile.mkdtemp(prefix="rt-switch-"))
    regpath = tmp / "accounts.json"
    old = make_account(tmp, "old", "wxid_old")
    target = make_account(tmp, "target", "wxid_target")
    write_registry(regpath, "old", [old, target])
    app = make_switch_app(regpath)

    reader, sender = FakeReader(), FakeSender()
    rt = BotRuntime(reader=reader, sender=sender,
                    tasks=[("poll", blocking()), ("sse", blocking())])
    await rt.start()
    app.state.account_switch_stops = rt.stops

    real_login = sw.detect_logged_in
    sw.detect_logged_in = lambda: "wxid_target"
    try:
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://testserver") as client:
            res = await client.post("/api/account/switch", json={"account": "target"})
    finally:
        sw.detect_logged_in = real_login

    body = res.json()
    check(res.status_code == 200, "HTTP 200（不是 501）")
    check(body.get("ok") is True and body.get("code") is None, "ok=true 且没有错误码")
    check(body.get("account") == "target" and body.get("previous") == "old",
          "account/previous 正确")
    check(body.get("generation") == 2, "generation 1 -> 2")
    check(body.get("state") == "ready", "state=ready（登录快照现算）")
    check(body.get("need_restart") is True, "need_restart=true（软重启契约）")
    check(rt.stopped and all(t.done() for t in rt.tasks), "stop 真的执行了：任务全结束")
    check(reader.closed == 1 and sender.closed == 1, "reader/sender 已关闭")
    disk = read_json(regpath)
    check(disk.get("selected") == "target", "selected 已落盘")
    check(disk["accounts"]["target"]["handle_generation"] == 2, "落盘 generation=2")


# ------------------------------------------------------------------ 9. switch + guard + marker
async def case_switch_with_guard():
    print("\n9) switch + 观察器：select 后写重启标记")
    tmp = Path(tempfile.mkdtemp(prefix="rt-switch-guard-"))
    regpath = tmp / "accounts.json"
    marker = tmp / "restart.json"
    old = make_account(tmp, "old", "wxid_old")
    target = make_account(tmp, "target", "wxid_target")
    write_registry(regpath, "old", [old, target])
    app = make_switch_app(regpath)

    reader, sender = FakeReader(), FakeSender()
    rt = BotRuntime(reader=reader, sender=sender, tasks=[("poll", blocking())])
    await rt.start()

    def on_switched(result):
        write_restart_marker(result.get("selected"), 2, reason="test-switch",
                             marker_path=marker, extra={"observed": result})

    guard = SwitchGuard(regpath, timeout=3.0, interval=0.02, on_switched=on_switched)
    app.state.account_switch_stops = [guard.wrap(rt)]

    real_login = sw.detect_logged_in
    sw.detect_logged_in = lambda: "wxid_target"
    try:
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://testserver") as client:
            res = await client.post("/api/account/switch", json={"account": "target"})
    finally:
        sw.detect_logged_in = real_login

    check(res.status_code == 200, "HTTP 200")
    result = await guard.wait(2.0)
    check(result and result.get("status") == "switched", "观察器确认 switched")
    data = read_restart_marker(marker)
    check(data and data.get("account") == "target", "restart marker 指向 target")
    check(data.get("reason") == "test-switch", "restart marker reason 保留")
    check(rt.stopped, "运行时已停止（生产不会带旧号继续跑）")


# ------------------------------------------------------------------ 10. 任务描述校验
async def case_task_spec_validation():
    print("\n10) TaskSpec / 任务名校验")
    try:
        TaskSpec("", lambda: None)
        check(False, "空任务名应抛 ValueError")
    except ValueError:
        check(True, "空任务名抛 ValueError")
    try:
        BotRuntime(reader=FakeReader(), sender=FakeSender(),
                   tasks=[("x", blocking()), ("x", blocking())])
        check(False, "重复任务名应抛 ValueError")
    except ValueError:
        check(True, "重复任务名抛 ValueError")
    async def t1():
        await asyncio.sleep(0)

    async def t2():
        await asyncio.sleep(0)

    rt = BotRuntime(reader=FakeReader(), sender=FakeSender(), tasks=[t1, t2])
    await rt.start()
    check(rt.task_names() == ["t1", "t2"], "callable 直接传时用函数名当任务名")
    await rt.stop()


async def main_async():
    logging.basicConfig(level=logging.CRITICAL)   # 测试输出干净；错误由断言检查
    await case_start_stop()
    await case_idempotent_guards()
    await case_account_build()
    await case_stop_timeout()
    await case_install_stops()
    await case_marker()
    await case_guard()
    await case_switch_with_runtime_stops()
    await case_switch_with_guard()
    await case_task_spec_validation()


def main():
    logging.basicConfig(level=logging.CRITICAL)
    asyncio.run(main_async())
    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
