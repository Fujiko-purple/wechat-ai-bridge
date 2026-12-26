# -*- coding: utf-8 -*-
"""app/runtime.py —— 机器人运行时对象化（可停止的句柄 + 切号软重启标记）。

为什么需要这一层
================
迁移前 bot.py 的生产循环是**模块级 while True**：

    loop_poll() / loop_sse() / loop_index()

它们没有句柄，唯一能"停"的是 bot._on_web_shutdown —— 那个函数会取消全部任务、通知
uvicorn 退出，6 秒后 os._exit()，**不能**拿来做账号切换的 stop（切号后进程还要活着，
网页还要能继续服务；而且它会把正在返回的 HTTP 响应一起杀掉）。

所以本模块提供两类对象：

1. BotRuntime
   持有一个账号的读通道 / 发送器 / 后台 asyncio 任务。start() 建任务并保存 Task 句柄；
   stop() 取消并 await 全部任务、关闭读通道/发送器，**进程不退出**；
   stops() 返回给 access.switch 用的合并 stop 回调。

2. SwitchGuard
   stop 发生在 select **之前**（access.switch 的契约）。stop 回调返回后，switch 还会
   select + 写盘 + 回读对账。本类在 stop 之后起一个**独立的观察任务**，盯
   data/accounts.json 的 selected / handle_generation；一旦变化就回调调用方
   （bot.py 用它写"需要重启"标记）。它不参与 select，也不改注册表。

默认行为不变（硬约束）
====================
bot.py 默认（不设 BOT_ACCOUNT、不设 BOT_USE_SELECTED）仍然用启动期原样的
wf / sender 对象，只是把它们**挂进** BotRuntime 并由它创建 poll/sse/index
三个同名 Task。BotRuntime 的 account=... 构造模式才会用
access.build_reader / access.build_sender 新建通道；bot.py 默认走
"注入已有对象"的 attach 模式，所以默认任务清单/启动顺序/路径逐字节不变。

真正的同进程热切换没做（见 docs/00_契约/runtime对象化说明.md 的取舍）：
bot.py 的 CFG / BOT / STATES / Brain / STICKERS / webapp 都是启动期建的，只换
reader/sender 会造成"半切换"（旧人设 + 新账号），比软重启危险。因此切换成功后
写 data/.restart-requested.json，由启动器/父进程按
BOT_USE_SELECTED=1 重新拉起；进程内**不**自动 os._exit。
"""
from __future__ import annotations

import asyncio
import functools
import inspect
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("bot.runtime")

#: v2 项目根（本文件在 app/ 下）
V2_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY_PATH = V2_ROOT / "data" / "accounts.json"
DEFAULT_RESTART_MARKER = V2_ROOT / "data" / ".restart-requested.json"


# ============================================================
# 任务描述
# ============================================================
@dataclass
class TaskSpec:
    """一个后台任务的说明书：名字 + 无参工厂（工厂返回协程/Future/Task）。"""

    name: str
    factory: Callable[[], Any]

    def __post_init__(self) -> None:
        self.name = str(self.name or "").strip()
        if not self.name:
            raise ValueError("TaskSpec.name 不能为空")
        if not callable(self.factory):
            raise TypeError("TaskSpec.factory 必须可调用（返回协程/Future/Task）")


def _normalize_tasks(tasks) -> list:
    """把多种写法归一成 TaskSpec 列表。

    支持：
      · TaskSpec
      · (name, callable)
      · callable（名字取 __name__，没有就 task-N）
      · 已创建好的 asyncio.Task（名字取 get_name()）
    这样 bot.py 可以写 TaskSpec("poll", loop_poll)，测试也可以直接传 async def。
    """
    out = []
    seen = set()
    for index, item in enumerate(tasks or ()):
        if isinstance(item, TaskSpec):
            spec = item
        elif isinstance(item, tuple) and len(item) == 2:
            spec = TaskSpec(str(item[0]), item[1])
        elif isinstance(item, asyncio.Task):
            spec = TaskSpec(item.get_name() or ("task-%d" % index), lambda t=item: t)
        elif callable(item):
            spec = TaskSpec(getattr(item, "__name__", "") or ("task-%d" % index), item)
        else:
            raise TypeError("不认识的任务描述：%r（要 TaskSpec / (name, callable) / callable / Task）"
                            % (item,))
        if spec.name in seen:
            raise ValueError("任务名重复：%s（stop 时按名字记录，必须唯一）" % spec.name)
        seen.add(spec.name)
        out.append(spec)
    return out


# ============================================================
# 运行时
# ============================================================
class BotRuntime:
    """一个账号的生产运行时（读通道 + 发送器 + 后台任务句柄）。

    用法（账号模式，自动建 access 通道）::

        rt = BotRuntime(account, config=CFG, tasks=[("poll", loop_poll)])
        await rt.start()
        ...
        await rt.stop()

    用法（bot.py 默认 attach 模式，复用启动期已经建好的对象）::

        rt = BotRuntime(account=None, reader=wf, sender=sender,
                        tasks=[TaskSpec("poll", loop_poll)])
        await rt.start()

    生命周期：
        created --start()--> running --stop()--> stopped
        · start() 只能成功一次；重复 start（含 stop 之后再 start）抛 RuntimeError。
        · stop() 幂等；重复调用返回同一份报告，不会重复 cancel/close。
        · stop() **不抛异常**（错误收进报告并记日志）—— 它是 access.switch 的 stop 回调，
          一个 stop 抛错会让 switch 走 SwitchAborted；对象化后的 stop 必须可控。
    """

    def __init__(self, account=None, *, config=None, base_dir=".", name="runtime",
                 reader=None, sender=None, tasks=None, stoppers=None,
                 reader_factory=None, sender_factory=None, stop_timeout=10.0,
                 registry=None, logger=None):
        self.config = config if isinstance(config, dict) else {}
        self.account = self._normalize_account(account, registry, self.config)
        self.base_dir = base_dir
        self.name = str(name or "runtime")
        self.reader = reader
        self.sender = sender
        self._reader_factory = reader_factory or _default_reader_factory
        self._sender_factory = sender_factory or _default_sender_factory
        self._task_specs = _normalize_tasks(tasks)
        self._stoppers = list(stoppers or ())
        self.stop_timeout = max(0.0, float(stop_timeout))
        self.log = logger or log

        self._tasks: dict[str, asyncio.Task] = {}
        self._state = "created"          # created | starting | running | stopping | stopped
        self._stop_report = None
        self._start_called = False

    # ---------- 账号 ----------
    @staticmethod
    def _normalize_account(account, registry=None, config=None):
        if account is None:
            return None
        if not isinstance(account, str):
            return account
        acct_id = account.strip()
        if not acct_id:
            return None
        reg = registry
        if reg is None:
            from accounts import Registry
            path = DEFAULT_REGISTRY_PATH
            acct_cfg = (config or {}).get("accounts") if isinstance(config, dict) else None
            if isinstance(acct_cfg, dict) and str(acct_cfg.get("registry_path") or "").strip():
                path = Path(str(acct_cfg["registry_path"]).strip())
            reg = Registry(path)
        found = reg.get(acct_id)
        if found is None:
            raise ValueError("账号不存在：%s（注册表：%s）" % (acct_id, getattr(reg, "path", "?")))
        return found

    # ---------- 状态 ----------
    @property
    def state(self) -> str:
        return self._state

    @property
    def started(self) -> bool:
        return self._state in ("starting", "running")

    @property
    def running(self) -> bool:
        return self._state == "running"

    @property
    def stopped(self) -> bool:
        return self._state == "stopped"

    @property
    def tasks(self) -> list:
        """当前任务列表（按创建顺序）。stop 之后保留已取消的 Task，便于排障。"""
        return list(self._tasks.values())

    def task(self, name: str):
        return self._tasks.get(name)

    def task_names(self) -> list:
        return list(self._tasks.keys())

    def status(self) -> dict:
        return {
            "name": self.name,
            "state": self._state,
            "account_id": getattr(self.account, "id", "") if self.account is not None else "",
            "tasks": [{"name": n, "done": t.done(), "cancelled": t.cancelled()}
                      for n, t in self._tasks.items()],
            "reader": type(self.reader).__name__ if self.reader is not None else "",
            "sender": type(self.sender).__name__ if self.sender is not None else "",
        }

    # ---------- 启动 ----------
    async def start(self):
        """建读通道/发送器 + 创建全部任务；返回 self。"""
        if self._start_called or self._state != "created":
            raise RuntimeError("%s.start() 只能调用一次（当前 state=%s）"
                               % (self.name, self._state))
        self._start_called = True
        self._state = "starting"
        try:
            if self.reader is None:
                if self.account is None:
                    raise RuntimeError(
                        "%s.start() 没有 reader，也没有 account 可用来 build_reader"
                        % self.name)
                self.reader = self._build_reader()
                if inspect.isawaitable(self.reader):
                    self.reader = await self.reader
            if self.sender is None:
                if self.account is None:
                    raise RuntimeError(
                        "%s.start() 没有 sender，也没有 account 可用来 build_sender"
                        % self.name)
                self.sender = self._build_sender()
                if inspect.isawaitable(self.sender):
                    self.sender = await self.sender
            for spec in self._task_specs:
                self._spawn(spec)
            self._state = "running"
            self.log.info("运行时 %s 已启动：account=%s tasks=%s",
                          self.name,
                          getattr(self.account, "id", "") if self.account is not None else "-",
                          self.task_names())
            return self
        except BaseException:
            # 启动到一半失败：已经建好的组件和任务必须收掉，不能留半个生产
            self._state = "starting"          # 让 stop() 正常执行清理
            await self.stop()
            raise

    def _build_reader(self):
        return _call_factory(self._reader_factory, self.account, self.config,
                             base_dir=self.base_dir, name=self.name)

    def _build_sender(self):
        return _call_factory(self._sender_factory, self.account, self.config,
                             base_dir=self.base_dir, name=self.name)

    def _spawn(self, spec: TaskSpec):
        task = self._make_task(spec.factory, spec.name)
        self._tasks[spec.name] = task
        task.add_done_callback(self._make_done_callback(spec.name))
        return task

    def _make_task(self, factory, name: str):
        try:
            result = factory()
        except Exception:
            self.log.exception("任务 %s 的工厂抛异常", name)
            raise
        if isinstance(result, asyncio.Task):
            task = result
        elif inspect.isawaitable(result):
            task = asyncio.ensure_future(result)
        else:
            raise TypeError("任务 %s 的工厂必须返回协程/Future/Task，实际是 %s"
                            % (name, type(result).__name__))
        if task.get_name() != name:
            task.set_name(name)
        return task

    def _make_done_callback(self, name: str):
        def _done(task: asyncio.Task):
            if task.cancelled():
                return
            try:
                exc = task.exception()
            except asyncio.CancelledError:
                return
            except Exception:                     # noqa: BLE001
                return
            if exc is not None:
                self.log.error("运行时 %s 的任务 %s 异常退出：%s: %s",
                               self.name, name, type(exc).__name__, exc)
        return _done

    def add_task(self, name: str, factory):
        """运行中追加一个任务（bot.py 用它按原来的创建顺序追加 index）。"""
        if self._state != "running":
            raise RuntimeError("%s.add_task() 只在 running 时可调用（当前 state=%s）"
                               % (self.name, self._state))
        if name in self._tasks:
            raise ValueError("任务名重复：%s" % name)
        return self._spawn(TaskSpec(name, factory))

    # ---------- 停止 ----------
    async def stop(self):
        """取消并 await 全部任务 -> 关闭 reader/sender；幂等、不抛、**不退出进程**。

        优雅策略：
          1. 先 cancel（和 bot._on_web_shutdown 的做法一致；SSE 在 async for 里等，
             不 cancel 永远等不到）；
          2. asyncio.wait(timeout=stop_timeout) 等它们真正结束；
          3. 超时仍未结束 -> 再 cancel 一次，最多再等 1 秒（兜底，不无限等）；
          4. 无论任务是否收干净，都继续执行 stoppers 和关闭通道；
          5. 错误全部收进报告，不向 access.switch 抛（否则会误报 SwitchAborted）。
        """
        if self._state in ("stopped", "stopping"):
            return self._stop_report or self._empty_stop_report()
        self._state = "stopping"
        errors = []
        timed_out = []

        current = None
        try:
            current = asyncio.current_task()
        except Exception:                                    # noqa: BLE001
            current = None

        victims = [t for t in self._tasks.values() if t is not current and not t.done()]
        for task in victims:
            task.cancel()

        if victims:
            try:
                done, pending = await asyncio.wait(victims, timeout=self.stop_timeout)
            except Exception as exc:                     # noqa: BLE001
                # 例如 stop 被跨事件循环调用：不能让清理阶段直接抛出去
                errors.append("等待任务结束失败：%s: %s" % (type(exc).__name__, exc))
                pending = [t for t in victims if not t.done()]
            if pending:
                timed_out = [t.get_name() for t in pending]
                self.log.warning("运行时 %s 停止超时 %.1fs，仍有任务未退出：%s（再 cancel 一次）",
                                 self.name, self.stop_timeout, timed_out)
                for task in pending:
                    task.cancel()
                try:
                    await asyncio.wait(pending, timeout=1.0)
                except Exception as exc:                     # noqa: BLE001
                    errors.append("等待超时任务时出错：%s: %s" % (type(exc).__name__, exc))
            for task in victims:
                if not task.done():
                    continue
                if task.cancelled():
                    continue
                try:
                    exc = task.exception()
                except asyncio.CancelledError:
                    continue
                except Exception as exc:                     # noqa: BLE001
                    errors.append("%s: 取异常失败 %s: %s"
                                  % (task.get_name(), type(exc).__name__, exc))
                    continue
                if exc is not None:
                    errors.append("%s: %s: %s"
                                  % (task.get_name(), type(exc).__name__, exc))

        # 额外的停止动作（例如群成员动态线程的 threading.Event）
        for index, stopper in enumerate(self._stoppers):
            try:
                result = stopper()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:                         # noqa: BLE001
                errors.append("stopper#%d: %s: %s" % (index, type(exc).__name__, exc))

        # 关读通道 / 发送器（aclose 优先；兼容同步 close；都失败只记日志）
        for label, obj in (("reader", self.reader), ("sender", self.sender)):
            if obj is None:
                continue
            try:
                await _close_component(obj)
            except Exception as exc:                         # noqa: BLE001
                errors.append("关闭 %s: %s: %s" % (label, type(exc).__name__, exc))

        self._state = "stopped"
        report = {
            "name": self.name,
            "state": self._state,
            "cancelled": [t.get_name() for t in victims],
            "timed_out": timed_out,
            "errors": errors,
            "reader": type(self.reader).__name__ if self.reader is not None else "",
            "sender": type(self.sender).__name__ if self.sender is not None else "",
            "stopped_at": time.time(),
        }
        self._stop_report = report
        if errors:
            self.log.warning("运行时 %s 停止时有 %d 个错误（已收进报告，不抛）：%s",
                             self.name, len(errors), errors)
        else:
            self.log.info("运行时 %s 已停止（任务 %s，reader/sender 已关闭）",
                          self.name, report["cancelled"])
        return report

    def _empty_stop_report(self) -> dict:
        return {"name": self.name, "state": self._state, "cancelled": [],
                "timed_out": [], "errors": [], "reader": "", "sender": ""}

    def stops(self) -> list:
        """给 access.switch 的 stop 回调列表（合并成一个，保证顺序/错误收敛）。"""
        return [self.stop]

    # ---------- 上下文管理器（测试方便） ----------
    async def __aenter__(self):
        return await self.start()

    async def __aexit__(self, exc_type, exc, tb):
        await self.stop()
        return False


# ============================================================
# 默认工厂：账号模式走 access 层
# ============================================================
def _default_reader_factory(account, config, *, base_dir=".", name="runtime"):
    import access
    return access.build_reader(account, config, base_dir=base_dir)


def _default_sender_factory(account, config, *, base_dir=".", name="runtime"):
    import access

    bot_name = ""
    try:
        from accounts import resolve_display_name
        bot_name = resolve_display_name(account, config)
    except Exception:                                            # noqa: BLE001 - 名字不能挡建通道
        bot_name = ""
    if not bot_name and isinstance(config, dict):
        bot_name = str((config.get("bot") or {}).get("name") or "")
    if not bot_name:
        bot_name = str(getattr(account, "display_name", "") or "")
    return access.build_sender(account, config, bot_name=bot_name)


def _call_factory(factory, account, config, *, base_dir=".", name="runtime"):
    """按工厂签名传参（不靠捕获 TypeError，避免把工厂内部错误误当成签名不匹配）。"""
    kwargs = {}
    try:
        params = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        params = {}
    if "base_dir" in params:
        kwargs["base_dir"] = base_dir
    if "name" in params:
        kwargs["name"] = name
    return factory(account, config, **kwargs)


async def _close_component(obj) -> None:
    """关闭 reader/sender：aclose() 优先，其次 close()；同步/异步都兼容。"""
    for attr in ("aclose", "close"):
        fn = getattr(obj, attr, None)
        if not callable(fn):
            continue
        result = fn()
        if inspect.isawaitable(result):
            await result
        return


# ============================================================
# 重启标记（软重启）
# ============================================================
def write_restart_marker(account_id: str = "", generation=None, *,
                         reason="account_switch", marker_path=None,
                         extra=None) -> Optional[Path]:
    """原子写"请重启进程"标记；返回路径，失败返回 None（不抛，切号成功不能被标记写失败带崩）。

    标记是**给启动器/父进程看的**，不是控制流：bot 进程仍然活着（网页可继续看状态），
    但生产已停；下一次启动带 BOT_USE_SELECTED=1 就会按 accounts.json 的 selected 起。
    """
    path = Path(marker_path) if marker_path else DEFAULT_RESTART_MARKER
    payload = {
        "schema": "bot.restart.v1",
        "requested_at": time.time(),
        "pid": os.getpid(),
        "account": str(account_id or ""),
        "generation": generation,
        "reason": str(reason or ""),
        "hint": "重启时设置 BOT_USE_SELECTED=1（或显式 BOT_ACCOUNT=<account>）以加载新号",
    }
    if extra:
        payload.update(extra)
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
        return path
    except Exception as exc:                                 # noqa: BLE001
        log.warning("写重启标记失败（%s）：%s: %s", path, type(exc).__name__, exc)
        try:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        return None


def read_restart_marker(marker_path=None) -> Optional[dict]:
    path = Path(marker_path) if marker_path else DEFAULT_RESTART_MARKER
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def clear_restart_marker(marker_path=None) -> bool:
    path = Path(marker_path) if marker_path else DEFAULT_RESTART_MARKER
    try:
        path.unlink()
        return True
    except OSError:
        return False


# ============================================================
# 切号观察器
# ============================================================
def _read_registry_state(registry_path) -> tuple:
    """直读 accounts.json，返回 (selected, {id: generation})。

    不信任 Registry.load 的静默容错（切号恰恰不能接受"看起来成功"），
    所以这里和 access.switch._read_persisted 一样独立读文件。
    """
    path = Path(registry_path) if registry_path else DEFAULT_REGISTRY_PATH
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("accounts.json 顶层不是对象")
    accounts = data.get("accounts") or {}
    if not isinstance(accounts, dict):
        accounts = {}
    gens = {}
    for acct_id, raw in accounts.items():
        if isinstance(raw, dict):
            try:
                gens[str(acct_id)] = int(raw.get("handle_generation") or 0)
            except (TypeError, ValueError):
                gens[str(acct_id)] = 0
    return str(data.get("selected") or ""), gens


class SwitchGuard:


    def __init__(self, registry_path=None, *, previous_id=None,
                 timeout=30.0, interval=0.2,
                 on_switched=None, on_timeout=None, logger=None):
        self.registry_path = Path(registry_path) if registry_path else DEFAULT_REGISTRY_PATH
        self.previous_id = previous_id
        self.timeout = max(0.0, float(timeout))
        self.interval = max(0.05, float(interval))
        self.on_switched = on_switched
        self.on_timeout = on_timeout
        self.log = logger or log
        self._baseline = None
        self._baseline_selected = None
        self._task = None
        self.result = None
        self._armed_at = 0.0

    def _capture_baseline(self):
        try:
            self._baseline_selected, self._baseline = _read_registry_state(self.registry_path)
            if self.previous_id is None:
                self.previous_id = self._baseline_selected
        except Exception as exc:                             # noqa: BLE001
            self.log.warning("切号观察器读基线失败（%s）：%s: %s",
                             self.registry_path, type(exc).__name__, exc)
            self._baseline_selected = self.previous_id
            self._baseline = {}

    def wrap(self, runtime):
        """返回一个 async stop 回调：先 await runtime.stop()，再启动观察任务。"""
        async def _stop_for_switch():
            self._capture_baseline()
            report = await runtime.stop()
            self.arm()
            return report
        _stop_for_switch.__name__ = "stop_for_switch"
        return _stop_for_switch

    def arm(self):
        if self._task is not None and not self._task.done():
            return self._task
        if self._baseline is None:
            self._capture_baseline()
        self._armed_at = time.time()
        self._task = asyncio.create_task(self._watch(), name="switch-watch")
        return self._task

    async def wait(self, timeout=None):
        if self._task is None:
            return None
        if timeout is None:
            return await self._task
        return await asyncio.wait_for(self._task, timeout=timeout)

    def cancel(self):
        if self._task is not None and not self._task.done():
            self._task.cancel()

    async def _watch(self):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        last_error = ""
        while True:
            try:
                selected, gens = _read_registry_state(self.registry_path)
                changed = False
                if selected != self._baseline_selected:
                    changed = True
                if self._baseline is not None:
                    for acct_id, generation in gens.items():
                        if self._baseline.get(acct_id) not in (None, generation):
                            changed = True
                            break
                if changed:
                    result = {
                        "status": "switched",
                        "previous": self._baseline_selected,
                        "selected": selected,
                        "generation_changed": gens != (self._baseline or {}),
                        "elapsed": time.time() - self._armed_at,
                    }
                    self.result = result
                    self.log.warning("切号观察器：检测到 select（%s -> %s），开始收尾",
                                     self._baseline_selected or "-", selected or "-")
                    await _call_callback(self.on_switched, result, self.log, "on_switched")
                    return result
            except Exception as exc:                         # noqa: BLE001
                message = "%s: %s" % (type(exc).__name__, exc)
                if message != last_error:
                    last_error = message
                    self.log.warning("切号观察器读注册表失败（继续观察）：%s", message)
            if loop.time() >= deadline:
                break
            await asyncio.sleep(self.interval)

        result = {
            "status": "timeout",
            "previous": self._baseline_selected,
            "selected": None,
            "elapsed": time.time() - self._armed_at,
            "timeout": self.timeout,
        }
        self.result = result
        self.log.critical("⛔ 切号观察器：%.0fs 内没看到 select 变化（%s）。"
                          "按 access.switch 契约，生产保持停止，不恢复旧号；请人工检查。",
                          self.timeout, self.registry_path)
        await _call_callback(self.on_timeout, result, self.log, "on_timeout")
        return result


async def _call_callback(fn, result, logger, label):
    if fn is None:
        return
    try:
        value = fn(result)
        if inspect.isawaitable(value):
            await value
    except Exception as exc:                                 # noqa: BLE001
        logger.warning("切号观察器回调 %s 抛错（已吞掉，不影响切换）：%s: %s",
                       label, type(exc).__name__, exc)


# ============================================================
# webapp 挂接：把 stops 注册到 app.state.account_switch_stops
# ============================================================
def install_stops_provider(webapp_module, provider):
    """包一层 admin.webapp.create_app，给每个新 app 挂 account_switch_stops。

    为什么用包装而不是改 webapp.py：本步只动 app/runtime.py + app/bot.py，
    不扩大 admin 的改动面；start_webapp() 内部调的是模块级 create_app，包装后
    自然生效。重复调用只更新 provider，不会套娃。
    """
    if not callable(provider):
        raise TypeError("stops provider 必须可调用（返回 stop 回调列表）")
    original = getattr(webapp_module, "create_app", None)
    if not callable(original):
        raise TypeError("webapp 模块没有 create_app()")

    if getattr(original, "_runtime_stops_installed", False):
        original._runtime_stops_provider = provider
        return original

    @functools.wraps(original)
    def create_app_with_stops(*args, **kwargs):
        app = original(*args, **kwargs)
        try:
            app.state.account_switch_stops = create_app_with_stops._runtime_stops_provider
        except Exception as exc:                             # noqa: BLE001
            log.warning("给 webapp 挂 account_switch_stops 失败（切号会继续 501）：%s", exc)
        return app

    create_app_with_stops._runtime_stops_installed = True
    create_app_with_stops._runtime_stops_provider = provider
    create_app_with_stops.__wrapped__ = original
    webapp_module.create_app = create_app_with_stops
    log.info("已给 webapp.create_app 挂上切号 stop provider")
    return create_app_with_stops


__all__ = [
    "BotRuntime", "TaskSpec", "SwitchGuard",
    "write_restart_marker", "read_restart_marker", "clear_restart_marker",
    "install_stops_provider",
    "DEFAULT_REGISTRY_PATH", "DEFAULT_RESTART_MARKER",
]
