
from __future__ import annotations

import inspect
import json
import logging
from pathlib import Path
from typing import Iterable, Optional

from accounts import detect_logged_in, derive_state

log = logging.getLogger("access.switch")


class SwitchError(RuntimeError):
    """切换失败基类。code 是稳定契约，context 是排障用的快照。"""

    def __init__(self, code: str, message: str = "", **context):
        self.code = str(code or "switch_error")
        self.context = dict(context)
        for key, value in context.items():
            setattr(self, key, value)
        super().__init__(message or self.code)


class SwitchRejected(SwitchError):
    """校验阶段拒绝（目标不存在/停用）。生产还没被动过。"""


class SwitchAborted(SwitchError):
    """停止阶段失败。生产已部分停止，禁止继续 select。"""


class SwitchUnconfirmed(SwitchError):
    """切换后无法确认（写盘/回读/对账失败）。不自动重试，调用方必须停机处理。"""


async def _call_stop(stop):
    """兼容同步/异步 stop 回调。"""
    result = stop()
    if inspect.isawaitable(result):
        result = await result
    return result


def _as_int(value, default=0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _read_persisted(registry) -> dict:
    """独立回读磁盘上的 accounts.json。

    为什么不只信 registry.load()：accounts.Registry.load() 读坏文件时会**静默保留
    内存里的旧数据**（为了不让进程起不来）。切号恰恰不能接受这种「看起来成功」——
    所以这里再直读一次文件。磁盘坏了 / 不是 dict -> 直接判未确认。
    """
    path = getattr(registry, "path", None)
    if path is None:
        raise ValueError("registry 没有 path，无法回读磁盘")
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("accounts.json 顶层不是对象")
    return data


def rollback_selection(registry, previous_id, target_id: str,
                        target_generation: int, target_state: str,
                        target_error: str, reason: str, *, save: bool = True) -> dict:
    """回滚「已经 select 过」的注册表：恢复旧 selected + 目标旧 generation，再 save/回读。

    只做注册表回滚，**不重启旧生产**（生产已经被 stop，重启是调用方/人工的事）。
    返回结构化结果（不抛）：调用方把它塞进异常 context，接口如实展示。
    """
    result = {
        "attempted": True, "ok": False, "saved": False, "reason": reason,
        "selected": previous_id, "target": target_id,
        "target_generation": target_generation, "problems": [], "error": "",
        "production_stopped": True, "restart_required": True,
    }
    try:
        registry.restore(previous_id, generations={target_id: target_generation})
        if target_state:
            registry.set_state(target_id, target_state, target_error)
        if save:
            registry.save()
            result["saved"] = True
            registry.load()
        # save=False 时磁盘应该仍是旧 selected（上一次 save 已失败/未发生）；
        # 仍然直读一次，确认「内存回滚了、磁盘没被写脏」。
        persisted = _read_persisted(registry)
        problems = []
        if persisted.get("selected") != previous_id:
            problems.append({"check": "rollback_selected", "expected": previous_id,
                             "observed": persisted.get("selected")})
        raw = (persisted.get("accounts") or {}).get(target_id) or {}
        if isinstance(raw, dict):
            try:
                observed_generation = int(raw.get("handle_generation") or 0)
            except (TypeError, ValueError):
                observed_generation = 0
            if observed_generation != int(target_generation):
                problems.append({"check": "rollback_generation",
                                 "expected": int(target_generation),
                                 "observed": raw.get("handle_generation")})
        else:
            problems.append({"check": "rollback_account", "expected": target_id,
                             "observed": None})
        if registry.selected_id() != previous_id:
            problems.append({"check": "rollback_memory_selected",
                             "expected": previous_id,
                             "observed": registry.selected_id()})
        result["problems"] = problems
        result["ok"] = not problems
        result["selected"] = registry.selected_id()
    except Exception as exc:                                 # noqa: BLE001 - 回滚失败如实返回
        result["error"] = "%s: %s" % (type(exc).__name__, exc)
    return result


async def switch(registry, target_id: str, stops: Optional[Iterable] = None, *,
                 logged_in: Optional[str] = None, rollback: bool = False) -> dict:

    if registry is None:
        raise TypeError("switch 需要 accounts.Registry")
    if not target_id:
        raise SwitchRejected("target_missing", "target_id 为空")

    # ---------- ① 校验目标 ----------
    target = registry.get(target_id)
    if target is None:
        raise SwitchRejected("account_not_found", "目标账号不存在", target_id=target_id)
    if not target.enabled or target.state == "disabled":
        # 两个判据都要：enabled=False 是「人为停用」的常规路径；
        # state=disabled 但 enabled 仍为 True 属于数据不一致，也一律拒绝。
        raise SwitchRejected("account_disabled", "目标账号已停用（enabled=False 或 state=disabled）",
                             target_id=target_id, state=target.state)

    # 登录号只取一次快照：切换过程中用户去登录别的号，属于「状态漂移」，
    # 由下一次刷新处理；本次对账必须基于同一个快照，否则结果不可复现。
    login = detect_logged_in() if logged_in is None else str(logged_in or "")
    state, error_code = derive_state(target, login)
    if state == "disabled":
        raise SwitchRejected("account_disabled", "目标账号 state=disabled",
                             target_id=target_id, state=state, error_code=error_code)
    # 先归真目标 state（Alpha：切换前先校验 state，而不是盲信磁盘上的旧值）
    # 回滚需要「切换前」的现场：旧 selected、目标旧 generation/state/error。
    previous_id = registry.selected_id()
    target_generation = int(getattr(target, "handle_generation", 0) or 0)
    target_state = str(getattr(target, "state", "") or "")
    target_error = str(getattr(target, "last_error_code", "") or "")
    registry.set_state(target_id, state, error_code)
    expected_state = state
    log.info("准备切换账号：%s -> %s（state=%s, 当前登录=%s）",
             previous_id or "-", target_id, state, login or "-")

    # ---------- ② 先停生产 ----------
    stop_list = [stops] if callable(stops) else list(stops or ())
    failures = []
    for index, stop in enumerate(stop_list):
        try:
            await _call_stop(stop)
            log.info("已停止生产组件 %d/%d", index + 1, len(stop_list))
        except Exception as exc:  # noqa: BLE001
            # 不立刻 return：继续停其余组件，避免「SSE 停了、发送队列还在」
            failures.append({"index": index,
                             "error": "%s: %s" % (type(exc).__name__, exc)})
            log.error("停止回调 #%d 失败：%s", index, exc)
    if failures:
        # 没有 select：磁盘未变；只把内存里被 set_state 改过的 target state 恢复。
        rb = None
        if rollback:
            rb = {"attempted": True, "ok": True, "saved": False,
                  "reason": "stop_failed_no_selection", "selected": previous_id,
                  "target": target_id, "target_generation": target_generation,
                  "production_stopped": True, "restart_required": True,
                  "problems": [], "error": ""}
            try:
                registry.restore(previous_id, generations={target_id: target_generation})
                if target_state:
                    registry.set_state(target_id, target_state, target_error)
            except Exception as exc:                         # noqa: BLE001
                rb.update(ok=False, error="%s: %s" % (type(exc).__name__, exc))
        raise SwitchAborted(
            "stop_failed",
            "有 %d 个停止回调失败；为避免串号，未执行 select" % len(failures),
            target_id=target_id, failures=failures, previous=previous_id,
            rollback=rb, production_stopped=True, restart_required=True,
        )

    # ---------- ③ select（句柄代数 +1） ----------
    try:
        generation = registry.select(target_id)
    except Exception as exc:  # noqa: BLE001
        # select 可能已部分生效（内存），磁盘状态未知 -> 按未确认处理
        rb = rollback_selection(registry, previous_id, target_id, target_generation,
                                 target_state, target_error, "select_failed",
                                 save=False) if rollback else None
        raise SwitchUnconfirmed(
            "switch_unconfirmed",
            "select 失败：%s: %s（不自动重试%s）"
            % (type(exc).__name__, exc,
               "；已尝试回滚注册表" if rb else ""),
            reason="select_failed", target_id=target_id, previous=previous_id,
            rollback=rb, production_stopped=True, restart_required=True,
        ) from exc
    try:
        registry.save()
    except Exception as exc:  # noqa: BLE001
        rb = rollback_selection(registry, previous_id, target_id, target_generation,
                                 target_state, target_error, "save_failed",
                                 save=False) if rollback else None
        raise SwitchUnconfirmed(
            "switch_unconfirmed",
            "切换写盘失败：%s: %s（不自动重试%s）"
            % (type(exc).__name__, exc,
               "；已尝试回滚注册表" if rb else ""),
            reason="save_failed", target_id=target_id, previous=previous_id,
            generation=generation, rollback=rb,
            production_stopped=True, restart_required=True,
        ) from exc

    # ---------- ④ 回读对账 ----------
    try:
        registry.load()
    except Exception as exc:  # noqa: BLE001
        rb = rollback_selection(registry, previous_id, target_id, target_generation,
                                 target_state, target_error, "reload_failed") if rollback else None
        raise SwitchUnconfirmed(
            "switch_unconfirmed",
            "切换后重新读取注册表失败（不自动重试%s）"
            % ("；已尝试回滚注册表" if rb else ""),
            reason="reload_failed", target_id=target_id,
            previous=previous_id, generation=generation, rollback=rb,
            production_stopped=True, restart_required=True,
        ) from exc

    # 独立直读磁盘（不依赖 registry.load 的静默容错）
    try:
        persisted = _read_persisted(registry)
    except Exception as exc:  # noqa: BLE001
        rb = rollback_selection(registry, previous_id, target_id, target_generation,
                                 target_state, target_error, "readback_failed") if rollback else None
        raise SwitchUnconfirmed(
            "switch_unconfirmed",
            "切换后回读磁盘失败（不自动重试%s）"
            % ("；已尝试回滚注册表" if rb else ""),
            reason="readback_failed", target_id=target_id,
            previous=previous_id, generation=generation, rollback=rb,
            production_stopped=True, restart_required=True,
        ) from exc

    selected = registry.selected_id()
    fresh = registry.get(target_id)
    problems = []
    persisted_accounts = persisted.get("accounts") or {}
    if not isinstance(persisted_accounts, dict):
        persisted_accounts = {}
    persisted_raw = persisted_accounts.get(target_id) or {}
    if not isinstance(persisted_raw, dict):
        persisted_raw = {}
    if persisted.get("selected") != target_id:
        problems.append({"check": "persisted_selected", "expected": target_id,
                         "observed": persisted.get("selected")})
    if _as_int(persisted_raw.get("handle_generation")) != generation:
        problems.append({"check": "persisted_generation", "expected": generation,
                         "observed": persisted_raw.get("handle_generation")})
    if persisted_raw.get("state") != expected_state:
        problems.append({"check": "persisted_state", "expected": expected_state,
                         "observed": persisted_raw.get("state")})
    if persisted_raw.get("subject_id") != target.subject_id:
        problems.append({"check": "persisted_subject_id", "expected": target.subject_id,
                         "observed": persisted_raw.get("subject_id")})
    if selected != target_id:
        problems.append({"check": "selected", "expected": target_id, "observed": selected})
    if fresh is None:
        problems.append({"check": "account", "expected": "存在", "observed": None})
    else:
        if fresh.handle_generation != generation:
            problems.append({"check": "generation", "expected": generation,
                             "observed": fresh.handle_generation})
        if fresh.state != expected_state:
            problems.append({"check": "state", "expected": expected_state,
                             "observed": fresh.state})
        if fresh.subject_id != target.subject_id:
            problems.append({"check": "subject_id", "expected": target.subject_id,
                             "observed": fresh.subject_id})
        # 与「现实」对账：用同一登录快照重新推导，磁盘上的 state 必须仍然成立。
        # 不一致说明切换期间环境/文件被改动，必须人工确认，不能继续跑。
        derived, derived_error = derive_state(fresh, login)
        if derived != fresh.state:
            problems.append({"check": "state_drift", "expected": fresh.state,
                             "observed": derived, "error_code": derived_error})
    if problems:
        rb = rollback_selection(registry, previous_id, target_id, target_generation,
                                 target_state, target_error, "readback_mismatch") if rollback else None
        raise SwitchUnconfirmed(
            "switch_unconfirmed",
            "切换后回读对账失败（不自动重试%s）"
            % ("；已尝试回滚注册表" if rb else "，禁止按旧号继续"),
            reason="readback_mismatch", target_id=target_id,
            previous=previous_id, generation=generation,
            expected_state=expected_state, observed_selected=selected,
            problems=problems, rollback=rb,
            production_stopped=True, restart_required=True,
        )

    log.info("账号切换完成：%s -> %s（generation=%s, state=%s）",
             previous_id or "-", target_id, generation, fresh.state)
    return {
        "account": fresh,
        "generation": generation,
        "state": fresh.state,
        "previous": previous_id,
    }


__all__ = [
    "switch", "rollback_selection", "SwitchError", "SwitchRejected", "SwitchAborted",
    "SwitchUnconfirmed",
]
