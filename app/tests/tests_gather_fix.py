# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import logging
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

# 隔离：data root 指到临时目录；选号环境变量清掉（与 tests_account_runtime 同做法）
_TMP = Path(tempfile.mkdtemp(prefix="gather-fix-"))
_OLD_DATA_ROOT = os.environ.get("WXBOT_DATA_ROOT")
os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "v2data")
_SAVED_ENV = {k: os.environ.pop(k, None) for k in ("BOT_USE_SELECTED", "BOT_ACCOUNT")}

import app.bot as bot                                        # noqa: E402
from app.runtime import BotRuntime, TaskSpec                 # noqa: E402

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

    def sessions(self):
        return []


class FakeSender:
    def __init__(self):
        self.closed = 0

    async def aclose(self):
        self.closed += 1


def blocking():
    """返回一个「一直等 Event」的协程工厂（stop 必须能取消它）。"""
    ev = asyncio.Event()

    async def _run():
        await ev.wait()
    return _run


class FakeStore:
    def __init__(self, events):
        self.events = events
        self.closed = 0

    def close(self):
        self.events.append("store")
        self.closed += 1


class FakeRuntimeForShutdown:
    def __init__(self, events, fail=False):
        self.events = events
        self.fail = fail
        self.stops = 0

    async def stop(self):
        self.stops += 1
        self.events.append("runtime")
        if self.fail:
            raise RuntimeError("假的 stop 失败")
        return {"cancelled": [], "errors": []}


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


async def _run_wait(tasks, holder):
    """把 _wait_until_stopped 包成任务：异常记进 holder（测试要断言「不抛」）。"""
    try:
        holder["result"] = await bot._wait_until_stopped(tasks)
    except BaseException as exc:                             # noqa: BLE001
        holder["exc"] = exc


async def _settle():
    """让事件循环跑几轮（不用 sleep 也可以，但 sleep 更稳）。"""
    for _ in range(3):
        await asyncio.sleep(0)


# ------------------------------------------------------------------ 1. 对照：旧写法
async def case_old_gather_bug():
    print("\n1) 对照：旧写法 asyncio.gather 会把「子任务被 cancel」变成 main 的 CancelledError")
    t1 = asyncio.create_task(blocking()(), name="poll")
    t2 = asyncio.create_task(blocking()(), name="sse")
    await _settle()
    t1.cancel()                                  # ← 等价于 BotRuntime.stop() 取消 poll
    raised = None
    try:
        await asyncio.gather(t1, t2)
    except asyncio.CancelledError as exc:
        raised = exc
    check(isinstance(raised, asyncio.CancelledError),
          "gather(默认) 在子任务被 cancel 时向等待者抛 CancelledError（bug 复现）")
    check(not t2.done(), "gather 抛异常时 sse 还在跑（= 生产被半停、main 已走）")
    t2.cancel()
    await asyncio.gather(t1, t2, return_exceptions=True)


# ------------------------------------------------------------------ 2. 新写法
async def case_cancel_does_not_kill_main():
    print("\n2) 新写法：cancel 一个任务 -> main 不退出、其它任务继续")
    bot._reset_stop_event()
    t1 = asyncio.create_task(blocking()(), name="poll")
    t2 = asyncio.create_task(blocking()(), name="webapp")
    holder = {}
    waiter = asyncio.create_task(_run_wait([t1, t2], holder), name="main-like")
    await _settle()
    t1.cancel()
    await asyncio.sleep(0.05)
    check(not waiter.done(), "cancel poll 后 main 仍在等（进程不退出）")
    check(not t2.done(), "webapp 任务还活着")
    check("exc" not in holder, "CancelledError 没有传播给 main")
    bot._request_stop("test")
    try:
        await asyncio.wait_for(waiter, timeout=1.0)
    except asyncio.TimeoutError:
        check(False, "停止事件后 main 应当返回")
    check(holder.get("result") == "stop", "停止事件 -> main 正常返回（stop）")
    t2.cancel()
    await asyncio.gather(t1, t2, return_exceptions=True)


# ------------------------------------------------------------------ 3. 真 BotRuntime
async def case_real_runtime_stop():
    print("\n3) 真 BotRuntime：await rt.stop()（热切停旧生产）不再带走 main")
    bot._reset_stop_event()
    reader, sender = FakeReader(), FakeSender()
    rt = BotRuntime(reader=reader, sender=sender,
                    tasks=[TaskSpec("poll", blocking()), TaskSpec("sse", blocking())],
                    name="gather-fix-rt")
    await rt.start()
    web = asyncio.create_task(blocking()(), name="webapp")
    tasks = list(rt.tasks) + [web]
    holder = {}
    waiter = asyncio.create_task(_run_wait(tasks, holder), name="main-like")
    await _settle()
    await rt.stop()                              # ← hot_switch 的第一步就是它
    await asyncio.sleep(0.05)
    check(rt.stopped, "运行时已停（poll/sse 被 cancel）")
    check(not waiter.done(), "停生产后 main 仍在等（修复前这里已经退出）")
    check(not web.done(), "管理页面任务没被连带取消")
    bot._request_stop("test")
    try:
        await asyncio.wait_for(waiter, timeout=1.0)
    except asyncio.TimeoutError:
        check(False, "停止事件后 main 应当返回")
    check(holder.get("result") == "stop", "停止事件 -> main 返回 stop")
    check(reader.closed == 1 and sender.closed == 1, "通道各关一次（不重复）")
    web.cancel()
    await asyncio.gather(web, return_exceptions=True)


# ------------------------------------------------------------------ 4. 全部自然结束
async def case_all_done():
    print("\n4) 全部任务自然结束 -> main 可正常返回（all_done）")
    bot._reset_stop_event()

    async def quick():
        await asyncio.sleep(0.01)

    t1 = asyncio.create_task(quick(), name="a")
    t2 = asyncio.create_task(quick(), name="b")
    holder = {}
    waiter = asyncio.create_task(_run_wait([t1, t2], holder), name="main-like")
    await asyncio.wait_for(waiter, timeout=2.0)
    check(holder.get("result") == "all_done", "全部结束 -> all_done（与迁移前 gather 返回一致）")
    check(not bot._STOP_EVENT.is_set(), "没有置停止事件（不是被停止的）")


# ------------------------------------------------------------------ 5. Ctrl+C / 停止事件
async def case_ctrl_c_and_stop_event():
    print("\n5) Ctrl+C（取消 main）-> finally 收尾照跑；停止事件 -> 正常退出")
    # 5a：停止事件
    bot._reset_stop_event()
    holder = {}
    waiter = asyncio.create_task(_run_wait([asyncio.create_task(blocking()())], holder))
    await _settle()
    bot._request_stop("ctrl-c-sim")
    await asyncio.wait_for(waiter, timeout=1.0)
    check(holder.get("result") == "stop", "停止事件 -> stop")
    check(bot._STOP_REASON == "ctrl-c-sim", "停止原因被记录（排障用）")

    # 5b：取消「main」本身（等价 Ctrl+C / 管理页面停止）-> finally 里的收尾仍执行
    bot._reset_stop_event()                  # ⚠️ 5a 把事件置过了，这里必须清掉（否则 main 立刻返回）
    events = []
    async def _main_like():
        task = asyncio.create_task(blocking()())
        try:
            return await bot._wait_until_stopped([task])
        finally:
            await bot._shutdown_after_main(FakeRuntimeForShutdown(events), FakeStore(events))
            task.cancel()
    task = asyncio.create_task(_main_like())
    await _settle()
    task.cancel()
    cancelled = False
    try:
        await task
    except asyncio.CancelledError:
        cancelled = True
    check(cancelled, "取消 main -> CancelledError 按原样传播（__main__ 的优雅关闭分支不变）")
    check(events == ["runtime", "store"], "finally 收尾照跑，且顺序 = 先停运行时后关 store")


# ------------------------------------------------------------------ 6. 任务异常
async def case_task_error_logged():
    print("\n6) 任务异常：只记 ERROR、不传播；取消不算错误")
    bot._reset_stop_event()

    async def boom():
        await asyncio.sleep(0.01)
        raise ValueError("故意的失败")

    async def quiet():
        await asyncio.sleep(0.01)

    cap = Capture()
    old_level = bot.log.level
    bot.log.addHandler(cap)
    bot.log.setLevel(logging.DEBUG)
    try:
        bad = asyncio.create_task(boom(), name="bad-task")
        good = asyncio.create_task(quiet(), name="good-task")
        stay = asyncio.create_task(blocking()(), name="stay-task")
        holder = {}
        waiter = asyncio.create_task(_run_wait([bad, good, stay], holder), name="main-like")
        await asyncio.sleep(0.08)
        check(not waiter.done(), "有任务异常时 main 不退出（还在等停止/其余任务）")
        errors = [r for r in cap.records
                  if r.levelno >= logging.ERROR and "后台任务异常退出" in r.getMessage()]
        check(len(errors) == 1, "异常任务记了 1 条 ERROR（带任务名 bad-task）")
        check(bool(errors) and "bad-task" in errors[0].getMessage(),
              "ERROR 里带任务名（可定位）")
        check(not any("CancelledError" in r.getMessage() for r in cap.records),
              "CancelledError 不会被当成错误")
        bot._request_stop("test")
        await asyncio.wait_for(waiter, timeout=1.0)
        check(holder.get("result") == "stop", "之后仍可被停止事件正常收尾")
        stay.cancel()
        await asyncio.gather(bad, good, stay, return_exceptions=True)
    finally:
        bot.log.removeHandler(cap)
        bot.log.setLevel(old_level)


# ------------------------------------------------------------------ 7. 收尾顺序
async def case_shutdown_order():
    print("\n7) 收尾顺序：先 runtime.stop() 再 store.close()（runtime 抛错也要关 store）")
    events = []
    runtime = FakeRuntimeForShutdown(events)
    store = FakeStore(events)
    await bot._shutdown_after_main(runtime, store)
    check(events == ["runtime", "store"], "顺序 = runtime -> store")
    check(runtime.stops == 1 and store.closed == 1, "各执行一次")

    events2 = []
    runtime2 = FakeRuntimeForShutdown(events2, fail=True)
    store2 = FakeStore(events2)
    await bot._shutdown_after_main(runtime2, store2)      # 不抛
    check(events2 == ["runtime", "store"], "runtime.stop 抛错时仍会关 store（不跳过）")
    check(store2.closed == 1, "store 确实被关")

    events3 = []
    await bot._shutdown_after_main(None, None)            # 空收尾不炸
    check(events3 == [], "runtime/store 都是 None 时安全")


# ------------------------------------------------------------------ 8. webapp 停止回调
def case_web_shutdown_sets_event():
    print("\n8) webapp 停止回调（无事件循环路径）会置停止事件")
    import llm.brain as brain_mod
    bot._reset_stop_event()
    saved = getattr(brain_mod, "is_test_process", None)
    brain_mod.is_test_process = lambda: True             # 测试进程不许 6 秒强退
    try:
        bot._on_web_shutdown()                           # 同步上下文：拿不到 loop
    finally:
        if saved is None:
            delattr(brain_mod, "is_test_process")
        else:
            brain_mod.is_test_process = saved
    check(bot._STOP_EVENT.is_set(), "回调置了 _STOP_EVENT（main 会据此收尾）")
    check(bot._STOP_REASON == "webapp-shutdown", "停止原因 = webapp-shutdown")
    bot._reset_stop_event()
    check(not bot._STOP_EVENT.is_set() and bot._STOP_REASON == "",
          "_reset_stop_event 清干净（同进程重复跑 main 不会带旧状态）")


# ------------------------------------------------------------------ main
async def main_async():
    logging.basicConfig(level=logging.CRITICAL)
    check(isinstance(bot._STOP_EVENT, asyncio.Event), "模块级 _STOP_EVENT 是 asyncio.Event")
    for name in ("_request_stop", "_reset_stop_event", "_wait_until_stopped",
                 "_shutdown_after_main", "_report_task_error"):
        check(callable(getattr(bot, name, None)), "存在 %s()" % name)
    await case_old_gather_bug()
    await case_cancel_does_not_kill_main()
    await case_real_runtime_stop()
    await case_all_done()
    await case_ctrl_c_and_stop_event()
    await case_task_error_logged()
    await case_shutdown_order()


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
        case_web_shutdown_sets_event()          # 必须在事件循环之外（无 loop 路径）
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
