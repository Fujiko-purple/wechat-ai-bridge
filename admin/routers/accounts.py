# -*- coding: utf-8 -*-

import asyncio
import logging
import sys
import threading
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse

from access import SwitchAborted, SwitchRejected, SwitchUnconfirmed, switch
from accounts import (Registry, derive_access, detect_logged_in,
                      resolve_display_name, set_display_name, validate_display_name)
from accounts import alpha_probe
from admin.routers import _shared
from app import account_paths as _account_paths

router = APIRouter()

#: 2026-12-06（运行日志内容优化）：列账号时每号都要预读一次 `config.<id>.yaml` 才能给出
#: reader 预检，而 `app.config_loader` 会顺手往 `bot.config` 写 2 条 WARN
#: （`端口被 BOT_INTERNAL_PORT 覆盖` / `已应用账号覆盖` / `找不到 config.<id>.yaml`）。
#: 病根不是日志写错，是**用错 logger**：那几条是「读取时的说明」，而列账号是只读操作 ——

#: ⭐ 这里只做一件事：预检走一条**静音子 logger**（真失败仍由调用方 except 记 debug），
#:    机器人启动/切号走的那条路径一个字节都没动。
_CFG_PREVIEW_LOG = logging.getLogger("bot.config.preview")
_CFG_PREVIEW_LOG.setLevel(logging.ERROR)

#: 进程级切号 busy 状态（app.state.account_switch_busy）。为什么不用 asyncio.Lock：
#:  · TestClient / 多个事件循环下 Lock 会绑 loop；这里只需要「检查+占位」的原子性；
#:  · 真正的互斥边界是「同一个 app 同一时刻只允许一次 switch」，threading.Lock 足够。
_BUSY_GUARD = threading.Lock()
_BUSY_ATTR = "account_switch_busy"

#: 生产循环的 asyncio 任务名（bot.py main() 里 create_task(..., name=...)）——
#: 检测到它们还活着就说明「生产在跑」，不能在没有 stop 的情况下切号。
_PRODUCTION_TASK_NAMES = ("poll", "sse", "send-queue", "queue")


# ------------------------------------------------------------------ 通用
def _registry_path(app, cfg) -> Path:
    """注册表路径：测试注入 > 配置 > 默认（v2/data/accounts.json）。

    - app.state.accounts_registry_path：测试隔离用（不碰真 data/accounts.json）
    - cfg.accounts.registry_path：部署时想换位置用
    """
    override = getattr(app.state, "accounts_registry_path", None)
    if override:
        return Path(str(override))
    acct_cfg = (cfg or {}).get("accounts") if isinstance(cfg, dict) else None
    if isinstance(acct_cfg, dict) and str(acct_cfg.get("registry_path") or "").strip():
        return Path(str(acct_cfg["registry_path"]).strip())
    return _account_paths.registry_path()


def _load_registry(app, cfg) -> Registry:
    """每次请求重新读盘（**不缓存**：切换后要立刻看到新 selected/新 state）。"""
    return Registry(_registry_path(app, cfg))


def _reader_info(acct, cfg=None) -> dict:
    """目标号实际会用的 reader kind / fallback（只读解析，不建通道）。

    为什么不自己猜：`access.reader.reader_settings` 已经实现了「默认 -> config ->
    每号 access.json -> 显式传参」的唯一顺序；这里复制一份就会「预检看 A 套、
    真正建通道看 B 套」。解析失败按 alpha（生产默认）处理。
    """
    kind, fallback = "alpha", ""
    keys_declared = bool(getattr(acct, "secrets", None) or [])
    try:
        from access.reader import reader_settings
        try:
            from legacy_paths import LEGACY_ROOT as _base_dir
        except Exception:                                    # noqa: BLE001 - 目录布局兜底
            _base_dir = Path(".")
        # 目标号自己的 config.<id>.yaml 才是 reader.kind 的权威；
        # 不能用当前进程的 cfg（默认启动时它只有 config.yaml，会把 local 误判成 alpha）。
        target_cfg = cfg
        # 只对 canonical wxid 读目标覆盖；测试/旧短名（brother/qiu）没有
        # config.<id>.yaml，不能让公共 config.yaml 的 reader.kind 反向污染断言。
        _target_id = str(getattr(acct, "id", "") or "")
        if _target_id.startswith("wxid_"):
            try:
                from app.config_loader import load_config
                target_cfg = load_config(_target_id, base_dir=str(_base_dir),
                                         logger=_CFG_PREVIEW_LOG)   # 静音：见 _CFG_PREVIEW_LOG 注释
            except Exception as e:                           # noqa: BLE001
                log.debug("预检读取目标号配置失败（退回当前配置）：%s", e)
        settings = reader_settings(acct, target_cfg, base_dir=str(_base_dir))
        kind = str(settings.get("kind") or "alpha").strip().lower()
        fallback = str(settings.get("fallback") or "").strip().lower()
        keys_json = str(settings.get("keys_json") or "").strip()
        if keys_json and Path(keys_json).is_file():
            keys_declared = True
    except Exception:                                        # noqa: BLE001 - 预检绝不因解析失败抛
        pass
    return {"kind": kind or "alpha", "fallback": fallback,
            "keys_declared": bool(keys_declared)}


def _alpha_snapshot(request, cfg, *, force=False):

    app = getattr(request, "app", None)
    hook = getattr(getattr(app, "state", None), "alpha_accounts_probe", None)
    if hook is not None:
        try:
            snapshot = hook(cfg) if callable(hook) else hook
        except Exception as exc:                             # noqa: BLE001 - 探针失败按不可达
            return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc),
                    "error_code": "alpha_probe_error", "accounts": [],
                    "selected_account_id": "", "selected": None, "by_wxid": {},
                    "count": 0, "fetched_at": time.time(), "cached": False}
        return snapshot if isinstance(snapshot, dict) else None
    if not alpha_probe.configured(cfg):
        return None
    return alpha_probe.probe_alpha(cfg, force=force)


def _busy_view(app) -> dict:
    info = getattr(getattr(app, "state", None), _BUSY_ATTR, None)
    if not isinstance(info, dict):
        return {"busy": False, "account": "", "elapsed_sec": 0.0}
    started = float(info.get("started_at") or 0.0)
    return {
        "busy": True,
        "account": str(info.get("account") or ""),
        "elapsed_sec": round(max(0.0, time.time() - started), 3) if started else 0.0,
        "started_at": started,
    }


def _begin_switch(app, account: str):
    """占住切号 busy 位；返回 (ok, info)。ok=False 时 info 是当前进行中的那次。"""
    with _BUSY_GUARD:
        current = getattr(getattr(app, "state", None), _BUSY_ATTR, None)
        if isinstance(current, dict) and current:
            return False, current
        info = {"token": uuid.uuid4().hex, "account": str(account or ""),
                "started_at": time.time()}
        app.state.account_switch_busy = info
        return True, info


def _end_switch(app, token: str) -> None:
    """释放 busy 位；只清自己那次（避免旧请求 finally 清掉新请求的占位）。"""
    with _BUSY_GUARD:
        current = getattr(getattr(app, "state", None), _BUSY_ATTR, None)
        if isinstance(current, dict) and current.get("token") == token:
            app.state.account_switch_busy = None


def _busy_failure(info: dict) -> JSONResponse:
    started = float((info or {}).get("started_at") or 0.0)
    elapsed = round(max(0.0, time.time() - started), 1) if started else 0.0
    reason = ("已有账号切换正在进行（目标 %s，已 %.1f 秒）；本次未开始、不排队、不重试"
              % ((info or {}).get("account") or "?", elapsed))
    return JSONResponse(status_code=409, content={
        "ok": False, "code": "switch_busy", "reason": reason, "error": reason,
        "busy": True, "busy_for_sec": elapsed,
        "detail": {"reason": "switch_busy",
                   "current": {"account": (info or {}).get("account") or "",
                               "elapsed_sec": elapsed}},
    })


def _access_fields(access: dict) -> dict:
    """成功响应里附带的预检/只读字段（不改变旧字段语义）。"""
    access = access if isinstance(access, dict) else {}
    read_only = bool(access.get("read_only"))
    return {
        "read_only": read_only,
        "readonly_reason": str(access.get("readonly_reason") or ""),
        "readonly_reasons": list(access.get("readonly_reasons") or []),
        "readonly_text": str(access.get("readonly_text") or ""),
        "can_read": bool(access.get("can_read")),
        "can_send": bool(access.get("can_send")),
        "warnings": ([str(access.get("readonly_text") or "目标号只读")]
                     if read_only else []),
        "preflight": {
            "wechat": access.get("wechat") or {},
            "alpha": access.get("alpha") or {},
            "keys": access.get("keys") or {},
            "reader": access.get("reader") or {},
        },
    }


def _access_failure(access: dict, *, code: str = "target_not_readable") -> JSONResponse:
    """预检拒绝：目标不可读。**没有 stop / select / 写盘**。"""
    access = access if isinstance(access, dict) else {}
    text = str(access.get("readonly_text") or "目标账号当前不可读")
    reason = "目标账号不可读：%s（本次未切换、未停止生产）" % text
    return JSONResponse(status_code=409, content={
        "ok": False, "code": code, "reason": reason, "error": reason,
        "read_only": bool(access.get("read_only")),
        "readonly_reason": str(access.get("readonly_reason") or ""),
        "readonly_reasons": list(access.get("readonly_reasons") or []),
        "readonly_text": text,
        "can_read": bool(access.get("can_read")),
        "can_send": bool(access.get("can_send")),
        "detail": {"reason": code, "preflight": access.get("readonly_detail") or {}},
    })


def _switch_before(reg, target) -> dict:
    """切号前现场（回滚用）：旧 selected、目标 generation/state/error。"""
    return {
        "selected": reg.selected_id(),
        "generation": int(getattr(target, "handle_generation", 0) or 0),
        "state": str(getattr(target, "state", "") or ""),
        "error": str(getattr(target, "last_error_code", "") or ""),
    }


def _router_rollback(reg, target_id: str, before: dict, reason: str) -> dict:

    try:
        from access.switch import rollback_selection
        result = rollback_selection(
            reg, before.get("selected"), target_id,
            int(before.get("generation") or 0),
            str(before.get("state") or ""), str(before.get("error") or ""), reason)
        return result
    except Exception as exc:                                 # noqa: BLE001 - 回滚失败如实返回
        return {"attempted": True, "ok": False, "saved": False, "reason": reason,
                "selected": before.get("selected"), "target": target_id,
                "target_generation": before.get("generation"), "problems": [],
                "error": "%s: %s" % (type(exc).__name__, exc),
                "production_stopped": True, "restart_required": True}


def _readback_view(request, cfg, account_id: str, generation=None) -> dict:
    """切号后的独立回读（重新读盘，不信任内存）；失败也返回结构化结果。"""
    try:
        reg = _load_registry(request.app, cfg)
        acct = reg.get(account_id)
        selected = reg.selected_id()
        observed_generation = int(getattr(acct, "handle_generation", 0) or 0) if acct else 0
        problems = []
        if selected != account_id:
            problems.append({"check": "selected", "expected": account_id, "observed": selected})
        if acct is None:
            problems.append({"check": "account", "expected": "存在", "observed": None})
        if generation is not None and observed_generation != int(generation):
            problems.append({"check": "generation", "expected": int(generation),
                             "observed": observed_generation})
        return {
            "ok": not problems,
            "selected": selected or "",
            "account": account_id,
            "generation": observed_generation,
            "state": str(getattr(acct, "state", "") or "") if acct else "",
            "subject_id": str(getattr(acct, "subject_id", "") or "") if acct else "",
            "problems": problems,
        }
    except Exception as exc:                                 # noqa: BLE001 - 回读失败如实返回
        return {"ok": False, "selected": "", "account": account_id, "generation": 0,
                "state": "", "subject_id": "",
                "problems": [{"check": "readback", "error": "%s: %s"
                              % (type(exc).__name__, exc)}]}


def _alpha_name_map(reg, alpha, cfg=None) -> dict:
    """Alpha UUID -> 我们注册表里的 display_name（只用于文案，不参与判定）。"""
    if not isinstance(alpha, dict) or not alpha.get("ok"):
        return {}
    out = {}
    for acct in reg.list():
        try:
            row = alpha_probe.match_account(alpha, acct)
        except Exception:                                    # noqa: BLE001
            row = None
        if isinstance(row, dict) and row.get("id"):
            out[str(row["id"])] = resolve_display_name(acct, cfg)
    return out


def _apply_peer_names(access: dict, peer_names, account_name: str = "") -> dict:
    """把 alpha_not_selected 文案里的「Alpha 原始 subject_id」换成我们认识的显示名。"""
    if not isinstance(access, dict) or not peer_names:
        return access
    if access.get("readonly_reason") != "alpha_not_selected":
        return access
    alpha = access.get("alpha") if isinstance(access.get("alpha"), dict) else {}
    selected_id = str(alpha.get("selected_account_id") or "")
    selected_name = peer_names.get(selected_id) if selected_id else ""
    if not selected_name:
        return access
    name = account_name or str((access.get("readonly_detail") or {}).get("account") or "")
    access["readonly_text"] = "Alpha 当前选中的是「%s」，不是本号「%s」" % (selected_name, name)
    detail = access.get("readonly_detail")
    if isinstance(detail, dict):
        detail_alpha = detail.get("alpha")
        if isinstance(detail_alpha, dict):
            detail_alpha["selected_display_name"] = selected_name
    alpha["selected_display_name"] = selected_name
    return access


def _account_view(acct, logged_in: str, cfg=None, alpha=None, peer_names=None) -> dict:

    reader = _reader_info(acct, cfg)
    access = derive_access(acct, logged_in, alpha=alpha,
                           reader_kind=reader["kind"],
                           reader_fallback=reader["fallback"],
                           keys_declared=reader.get("keys_declared"))
    access = _apply_peer_names(access, peer_names, resolve_display_name(acct, cfg))
    return {
        "id": acct.id,
        "display_name": resolve_display_name(acct, cfg),
        "subject_id": acct.subject_id or "",
        "state": access["state"],
        "can_send": access["can_send"],
        "can_read": access["can_read"],
        "error_code": access["error_code"] or "",
        "groups_count": len(acct.groups or []),
        "avatar": acct.avatar or "",
        # ---- 新增：精确只读原因 + 证据（旧前端可忽略；新前端直接用 readonly_text）----
        "read_only": access["read_only"],
        "readonly_reason": access["readonly_reason"],
        "readonly_reasons": access["readonly_reasons"],
        "readonly_text": access["readonly_text"],
        "readonly_detail": access["readonly_detail"],
        "wechat": access["wechat"],
        "alpha": access["alpha"],
        "keys": access["keys"],
        "reader": access["reader"],
    }


def _fail(status_code: int, code: str, reason: str, detail=None) -> JSONResponse:
    """统一失败体。

    error 与 reason 同值：前端 api() 只认 detail/error 两个字段做提示文案
    （detail 是对象时它会 stringify，所以前端切换器另有 acctErrText() 兜底解析）。
    """
    payload = {"ok": False, "code": code, "reason": reason, "error": reason}
    if detail is not None:
        payload["detail"] = detail
    return JSONResponse(status_code=status_code, content=payload)


def _exception_payload(exc, fallback_code: str, public_code: str = "") -> dict:
    """SwitchError -> 失败体（带 context；**不重试**，调用方只调一次）。

    public_code 用来把内部异常码（如 stop_failed）归一到接口契约码（switch_aborted），
    原始码仍留在 detail.reason 里 —— 前端只认 code，排障的人看 detail。
    """
    ctx = dict(getattr(exc, "context", {}) or {})
    reason = str(exc) or (getattr(exc, "code", "") or fallback_code)
    detail = dict(ctx)
    detail.setdefault("reason", getattr(exc, "code", "") or fallback_code)
    detail.setdefault("message", reason)
    payload = {"ok": False,
               "code": public_code or getattr(exc, "code", "") or fallback_code,
               "reason": reason,
               "error": reason,
               "detail": detail}
    # 失败回滚 / 生产状态必须出现在顶层：前端 acctErrText 只看 reason，
    # 但排障/后续 UI 需要一眼看到「是否回滚、生产是否已停」。
    for key in ("rollback", "production_stopped", "restart_required", "readback"):
        if key in ctx:
            payload[key] = ctx[key]
    return payload


# ------------------------------------------------------------------ 热切（阶段 4）
def _hot_switch_hook(app):
    """取热切 provider（bot.py 通过 account_runtime.install_hot_switch_provider 挂上）。

    约定：provider(registry, target_id) -> awaitable dict，二选一：
      · {"status": "switched", account, generation, state, previous, hot_switch?, …}
        —— 真热切完成（生产已在新运行时上恢复）；
      · {"status": "unavailable", reason, blockers, restart_reasons}
        —— **明确拒绝且无副作用**（依赖没全部对象化），调用方自动降级软重启。
    provider 抛 SwitchRejected/Aborted/Unconfirmed 时**不降级**（热切已开始/已改动磁盘）。
    """
    hook = getattr(app.state, "account_hot_switch", None)
    return hook if callable(hook) else None


def _hot_switch_body(result: dict, access=None, readback=None) -> dict:
    """热切成功响应体（新增字段；need_restart 保留为 false 以兼容前端旧判据）。"""
    payload = dict(result or {})
    body = {
        "ok": True,
        "account": payload.get("account"),
        "generation": payload.get("generation"),
        "state": payload.get("state"),
        "previous": payload.get("previous"),
        "need_restart": False,
        "hot_switched": True,
        "restart_required": False,
        "restart_reasons": [],
        "hot_switch": {
            "status": "switched",
            "elapsed_sec": payload.get("elapsed_sec"),
            "runtime": payload.get("runtime") or payload.get("runtime_describe") or {},
        },
    }
    if readback is not None:
        body["readback"] = readback
    body.update(_access_fields(access or {}))
    return body


def _degraded_hot_payload(hot_outcome) -> dict:
    """软重启成功时附带的热切说明（让前端/排障一眼看出「为什么还要重启」）。"""
    if not isinstance(hot_outcome, dict):
        return {"status": "unavailable",
                "reason": "未注册热切 provider（app.state.account_hot_switch）"}
    return {
        "status": "unavailable",
        "reason": str(hot_outcome.get("reason") or ""),
        "blockers": list(hot_outcome.get("blockers") or []),
    }


def _hot_failure(status_code: int, payload: dict, exc, *,
                 hot_switched: bool, need_restart: bool) -> JSONResponse:
    """热切失败响应：既有失败体 + 热切标志（**不降级软重启**，见模块文档）。"""
    body = dict(payload or {})
    code = str(getattr(exc, "code", "") or "switch_error")
    body.update({
        "hot_switched": False,
        "need_restart": bool(need_restart),
        "restart_required": bool(need_restart),
        "hot_switch": {"status": "failed", "reason": code, "message": str(exc)},
    })
    if need_restart:
        body.setdefault("production_stopped", True)
        body["restart_reasons"] = [
            "热切已开始但失败（%s）：生产保持停止；已尝试回滚注册表（见 rollback），"
            "但不自动重启旧生产；请人工检查后重启" % code]
    return JSONResponse(status_code=status_code, content=body)


def _degraded_restart_reasons(hot_outcome) -> list:
    if not isinstance(hot_outcome, dict):
        return ["未注册热切 provider：只能落盘 selected，重启后按新号启动"]
    reasons = [str(x) for x in (hot_outcome.get("restart_reasons") or []) if str(x)]
    if not reasons:
        reasons = [str(hot_outcome.get("reason") or "热切不可用")]
    return reasons


# ------------------------------------------------------------------ stop 回调
def _running_production() -> list:
    """探测「生产在跑」（只读，不改变任何状态）。

    判据（任一成立就算在跑）：
      ① app.bot 已在本进程加载 —— 就是机器人进程（生产循环一定会起）；
      ② 事件循环里有名为 poll / sse / send-queue / queue 的任务。
    """
    marks = []
    if "app.bot" in sys.modules:
        marks.append("app.bot")
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        for task in asyncio.all_tasks(loop):
            if task.done():
                continue
            name = str(task.get_name() or "")
            if name in _PRODUCTION_TASK_NAMES:
                marks.append(name)
    return sorted(set(marks))


def _switch_stops(app):
    """返回 (stops, 不可用原因)。

    · app.state.account_switch_stops 非 None -> 用它（测试注入 / 以后 bot.py 对象化后注册）；
      可以是列表，也可以是「返回列表」的函数（每次现取，避免拿到已失效的旧回调）。
    · 否则探测生产：在跑 -> (None, 原因) -> 路由返回 501；没跑 -> ([], "")。
    """
    explicit = getattr(app.state, "account_switch_stops", None)
    if explicit is not None:
        items = explicit() if callable(explicit) else explicit
        return [fn for fn in (items or []) if callable(fn)], ""
    marks = _running_production()
    if marks:
        return None, (
            "当前进程里生产组件还在跑（%s），但 SSE / 轮询 / 发送队列尚未对象化，"
            "没有可安全执行的 stop 回调；为避免「旧号还在生产、注册表已切到新号」的串号，"
            "本次不执行切换（不是失败重试，是根本没开始）。"
            % "、".join(marks)
        )
    return [], ""


def _no_stops_payload(reason: str) -> dict:
    return {
        "ok": False,
        "code": "switch_not_available",
        "reason": reason,
        "error": reason,
        "detail": {
            "reason": "stops_not_available",
            "hint": "可用做法：① 先停机器人进程，再用启动脚本按目标账号启动（BOT_ACCOUNT=<账号id>）；"
                    "② 或在 bot.py 把 SSE / 轮询 / 发送队列对象化后，把 stop 回调注册到 "
                    "app.state.account_switch_stops，这里会自动走「先停后切」。",
        },
    }


# ------------------------------------------------------------------ 路由
@router.get("/api/accounts")
def api_accounts(request: Request, _dep=Depends(_shared.deps)):
    """账号列表 + 当前登录号 + Alpha 只读快照；state 每次现算（**不缓存**）。

    `alpha` 是只读探针（GET /api/v1/accounts）的精简结果：
      · 没配置 weflow.base_url/token（测试/独立台）-> configured=false，回退旧判据；
      · 探针失败 -> ok=false + error，账号侧按 alpha_unreachable 表达（不假装可读）。
    """
    reg = _load_registry(request.app, _dep.cfg)
    logged_in = detect_logged_in()
    alpha = _alpha_snapshot(request, _dep.cfg)
    peer_names = _alpha_name_map(reg, alpha, _dep.cfg)
    return {
        "selected": reg.selected_id(),
        "logged_in": logged_in or "",
        "accounts": [_account_view(a, logged_in, _dep.cfg, alpha=alpha,
                                   peer_names=peer_names) for a in reg.list()],
        "alpha": alpha_probe.summary(alpha),
        "switch": _busy_view(request.app),
    }


def _apply_live_bot_name(request, name: str) -> list:
    """改名后让**进程内**的发送通道/运行时也看到新名字（best-effort，失败不影响响应）。

    为什么要有这一步：hook 发送的 payload 带 bot_name（hook 端按它路由/审计），
    手动通道的「[待发送] X -> 群」也用它。只顾页面不管发送通道 = 又一个「改了一半」。
    启动横幅/首次建 sender 是启动期快照，这里只覆盖**已经存在的对象**。
    """
    changed = []
    targets = []
    rt = getattr(getattr(request, "app", None), "state", None)
    rt = getattr(rt, "runtime", None) if rt is not None else None
    if rt is not None:
        targets.append(("runtime.sender", getattr(rt, "sender", None)))
    bot_mod = sys.modules.get("app.bot")
    if bot_mod is not None:
        targets.append(("bot.sender", getattr(bot_mod, "sender", None)))
        targets.append(("bot.runtime", getattr(getattr(bot_mod, "_RUNTIME", None),
                                              "sender", None)))
    for label, obj in targets:
        if obj is None or not hasattr(obj, "bot_name"):
            continue
        try:
            obj.bot_name = name
            changed.append(label)
        except Exception:                                        # noqa: BLE001 - 只影响显示
            pass
    return changed


@router.post("/api/account/rename")
def api_account_rename(request: Request,
                       payload: dict = Body(default={}),
                       _dep=Depends(_shared.deps)):
    """改账号显示名（任务 B）：唯一事实源 = accounts.json 的 display_name。

    请求体：{"account": "<id>", "display_name": "<新名字>"}
    成功：{ok, account, display_name, previous, changed, bot_name, live_updated, registry}
    失败：400 bad_request / 400 invalid_display_name / 404 account_not_found（**不写盘**）

    改完后：① 清本 app 的响应缓存（status 有 5 秒缓存，否则页面会再挂 5 秒旧名）；
    ② 进程内已存在的 sender.bot_name 跟着改（hook payload / 手动打印）。
    config.bot.name **不动** —— 它是初始值/回退，不是权威。
    """
    payload = payload or {}
    account = str(payload.get("account") or "").strip()
    raw_name = payload.get("display_name", payload.get("name"))
    if not account:
        return _fail(400, "bad_request", "缺少 account 字段（body 形如 {'account': '<id>', 'display_name': '<新名字>'}）")
    try:
        validate_display_name(raw_name)
    except ValueError as exc:
        return _fail(400, "invalid_display_name", str(exc))
    try:
        result = set_display_name(account, raw_name,
                                  registry_path=_registry_path(request.app, _dep.cfg))
    except KeyError as exc:
        return _fail(404, "account_not_found", str(exc))
    except ValueError as exc:
        return _fail(400, "invalid_display_name", str(exc))

    # ① 缓存：/api/status 的 5 秒缓存必须当场作废，否则「改完还是旧名」
    cleared = 0
    try:
        from admin import webapp as _webapp
        cleared = _webapp.invalidate_response_cache(request.app)
    except Exception as exc:                                     # noqa: BLE001 - 清缓存失败不阻断
        _dep.log.warning("改名后清响应缓存失败（忽略）：%s: %s", type(exc).__name__, exc)

    # ② 进程内发送通道
    name = result["display_name"]
    live = _apply_live_bot_name(request, name)

    _dep.log.warning("账号显示名已改：%s  %s -> %s（清缓存 %d 项，同步 %s）",
                     account, result["previous"] or "-", name, cleared,
                     "、".join(live) or "无")
    return {
        "ok": True,
        "account": account,
        "display_name": name,
        "previous": result["previous"],
        "changed": result["changed"],
        "registry": result["registry"],
        "bot_name": resolve_display_name(account, _dep.cfg),
        "cache_cleared": cleared,
        "live_updated": live,
    }


@router.post("/api/account/switch")
async def api_account_switch(request: Request,
                             payload: dict = Body(default={}),
                             _dep=Depends(_shared.deps)):
    """切换账号：busy -> 预检 -> 热切/软重启（**只调一次，失败不重试**）。

    与旧版相比新增（旧字段/旧路径不变）：
      ⓪ 进程级 busy：同一 app 同时只允许一次切换，并发请求 409 switch_busy；
      ① 切换前只读预检：目标 can_read=False -> 409 target_not_readable，
         **不 stop、不 select、不写盘**（避免切过去后 AlphaReader 读 selected 号串号）；
      ② 目标可读但不可发 -> 允许切（只读模式），成功响应带 read_only/readonly_reason；
      ③ 失败回滚：软重启/热切在 select 后失败时回滚 selected + generation，
         并再做一次直读磁盘对账（回滚结果在 detail.rollback）。
    """
    account = str((payload or {}).get("account") or "").strip()
    if not account:
        return _fail(400, "bad_request", "缺少 account 字段（body 形如 {'account': '<账号id>'}）")

    reg = _load_registry(request.app, _dep.cfg)
    target = reg.get(account)
    if target is None:
        # 与 access.switch 的 account_not_found 同码（这里提前判，是为了在取 stop 之前就 400）
        return _fail(400, "account_not_found", "目标账号不存在：%s" % account)
    if not target.enabled or target.state == "disabled":
        return _fail(400, "account_disabled", "目标账号已停用：%s" % account,
                     {"target_id": account, "enabled": bool(target.enabled),
                      "state": target.state})

    # ---------- ⓪ busy：先占位再探测（探测可能 1.5s，不能让并发请求都去停生产） ----------
    acquired, busy_info = _begin_switch(request.app, account)
    if not acquired:
        _dep.log.warning("账号切换被 busy 拒绝：目标 %s（进行中 %s）",
                         account, (busy_info or {}).get("account") or "?")
        return _busy_failure(busy_info)

    try:
        # ---------- ① 预检：目标能不能读（Alpha selected/句柄/密钥 + 微信 + 数据源） ----------
        alpha = _alpha_snapshot(request, _dep.cfg, force=True)
        reader = _reader_info(target, _dep.cfg)
        access = derive_access(target, detect_logged_in(), alpha=alpha,
                               reader_kind=reader["kind"],
                               reader_fallback=reader["fallback"],
                               keys_declared=reader.get("keys_declared"))
        access = _apply_peer_names(access, _alpha_name_map(reg, alpha, _dep.cfg),
                                   resolve_display_name(target, _dep.cfg))
        if not access["can_read"]:
            _dep.log.warning("账号切换预检拒绝：目标 %s 不可读（reason=%s，reader=%s）",
                             account, access["readonly_reason"] or "-", reader["kind"])
            return _access_failure(access)

        # ---------- ② 热切优先（阶段 4）：provider 由 bot.py 挂在 app.state ----------
        hot = _hot_switch_hook(request.app)
        hot_outcome = None
        before_switch = _switch_before(reg, target)
        if hot is not None:
            try:
                hot_outcome = await hot(reg, account)
            except SwitchRejected as exc:
                _dep.log.warning("账号热切被拒绝（生产未动）：%s", exc)
                return _hot_failure(400, _exception_payload(exc, "switch_rejected"), exc,
                                    hot_switched=False, need_restart=False)
            except SwitchUnconfirmed as exc:
                _dep.log.error("账号热切无法确认（不重试、不降级）：%s", exc)
                payload = _exception_payload(exc, "switch_unconfirmed")
                if "rollback" not in payload:
                    # provider 没传 rollback=True（当前 bot.py 未改）：API 层兜底回滚。
                    payload["rollback"] = _router_rollback(reg, account, before_switch,
                                                           "hot_switch_failed")
                return _hot_failure(500, payload, exc,
                                    hot_switched=False, need_restart=True)
            except SwitchAborted as exc:
                _dep.log.error("账号热切中止（stop 失败，未 select）：%s", exc)
                return _hot_failure(500,
                                    _exception_payload(exc, "switch_aborted", "switch_aborted"),
                                    exc, hot_switched=False, need_restart=True)
            except Exception as exc:                             # noqa: BLE001
                # 热切已经开始执行（provider 内部可能已停生产），**绝不降级**再跑一次软重启：
                # 那会把 stop 再跑一遍、再 select 一次，等于掩盖状态漂移。
                _dep.log.error("账号热切编排异常（不降级、不重试）：%s: %s",
                               type(exc).__name__, exc)
                reason = ("热切编排异常：%s: %s（未自动降级；请人工检查生产状态）"
                          % (type(exc).__name__, exc))
                payload = {
                    "ok": False, "code": "hot_switch_failed",
                    "reason": reason, "error": reason,
                    "detail": {"reason": "hot_switch_error",
                               "type": type(exc).__name__},
                    "hot_switched": False, "need_restart": True,
                    "restart_required": True, "production_stopped": True,
                    "restart_reasons": [reason],
                }
                # 编排异常可能发生在 select 之后（provider 内部），best-effort 回滚注册表；
                # 只在内存 selected 已偏离切换前现场时做，避免无谓写盘。
                if reg.selected_id() != before_switch.get("selected"):
                    payload["rollback"] = _router_rollback(
                        reg, account, before_switch, "hot_switch_error")
                return JSONResponse(status_code=500, content=payload)
            if isinstance(hot_outcome, dict) and hot_outcome.get("status") == "switched":
                _dep.log.warning("账号已热切换：%s -> %s（generation=%s, state=%s）；无需重启进程",
                                 hot_outcome.get("previous") or "-", account,
                                 hot_outcome.get("generation"), hot_outcome.get("state"))
                readback = _readback_view(request, _dep.cfg, account,
                                          hot_outcome.get("generation"))
                return _hot_switch_body(hot_outcome, access, readback)
            # 明确 unavailable（无副作用）-> 自动降级软重启；其它未知 status 也按降级处理（绝不假成功）

        # ---------- ③ 软重启（原路径；只多传 rollback=True） ----------
        stops, why = _switch_stops(request.app)
        if stops is None:
            _dep.log.warning("账号切换被拒绝（没有可用 stop）：%s", why)
            return JSONResponse(status_code=501, content=_no_stops_payload(why))

        try:
            result = await switch(reg, account, stops, rollback=True)
        except SwitchRejected as exc:
            # 目标不合法（存在性/停用已在上面判过，这里兜 switch 内部按登录快照重推的拒绝）
            _dep.log.warning("账号切换被拒绝：%s", exc)
            return JSONResponse(status_code=400,
                                content=_exception_payload(exc, "switch_rejected"))
        except SwitchUnconfirmed as exc:
            # 写盘/回读/对账无法确认：**不重试**（重试会掩盖状态漂移），人必须去查
            _dep.log.error("账号切换无法确认（不重试）：%s", exc)
            return JSONResponse(status_code=500,
                                content=_exception_payload(exc, "switch_unconfirmed"))
        except SwitchAborted as exc:
            # 停止阶段失败：生产已部分停止，**不 select**（switch 保证）
            _dep.log.error("账号切换中止（stop 失败，未 select）：%s", exc)
            return JSONResponse(status_code=500,
                                content=_exception_payload(exc, "switch_aborted",
                                                           "switch_aborted"))

        _dep.log.warning("账号已切换：%s -> %s（generation=%s, state=%s）；需重启进程才真正生效",
                         result.get("previous") or "-", account,
                         result.get("generation"), result.get("state"))
        hot_meta = _degraded_hot_payload(hot_outcome)
        if hot is not None:
            _dep.log.warning("热切未生效（自动降级软重启）：%s", hot_meta.get("reason") or "未就绪")
        body = {
            "ok": True,
            "account": account,
            "generation": result.get("generation"),
            "state": result.get("state"),
            "previous": result.get("previous"),

            "need_restart": True,
            # 阶段 4 新增：如实告诉前端「这次没热切成功、以及为什么」
            "hot_switched": False,
            "restart_required": True,
            "restart_reasons": _degraded_restart_reasons(hot_outcome),
            "hot_switch": hot_meta,
            "readback": _readback_view(request, _dep.cfg, account,
                                       result.get("generation")),
        }
        body.update(_access_fields(access))
        return body
    finally:
        _end_switch(request.app, busy_info.get("token") or "")
