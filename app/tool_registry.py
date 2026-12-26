# -*- coding: utf-8 -*-
"""公共工具层（阶段 6）：scope = public / account 的唯一工具注册表。

依据
====
docs/00_契约/10_群级公共池读权限方案.md §6.4（工具与玩法：为什么「不切换」是正确设计）、
附录 E（Q1 群共享 + 账号隔离 / Q2 共享 + 沙箱例外 / Q3 共享模型池 + 账号微调）。

一句话：**工具是能力，不是资产**。注册表在进程内只有一份，切号时一个字节都不变；
变的是调用时注入的 account_id / group_id。新工具登记一次 -> 所有账号自动可见。

四条不变量（都有测试钉着）
==========================
1. **注册表不持有账号状态**：没有 per-account 副本、没有「当前账号」字段、
   不缓存调用结果。fingerprint() 与 account_id 无关（list_tools("a") 与 list_tools("b")
   的公共部分完全一致）。
2. **public 全号可用**：scope=public 的工具对任何账号（含无账号的进程）都可见可调；
   一次注册，全号生效。
3. **account 仅当前账号**：scope=account 的工具只有在调用方传入合法 account_id 时才可见
   /可调；没有账号 -> ToolAccountRequired（fail-closed，绝不猜 selected）。
4. **工具不得持有跨调用状态**：需要缓存时用 (account_id, group_id) 做键 —— 本模块自己
   只保留一个有界审计队列（不含参数原值），不保留业务结果。

与既有代码的关系
================
· abilities/*.mjs 是旧项目的 Node 工具契约（不 import、不执行）；
· llm/web_tools.py / memory/learn.py 是「发给模型的 LLM 工具定义」，本模块**不替换**它们，
  也不改 brain 的调用链 —— 本阶段只提供「工具注册表 + 统一调用闸门 + 只读发现接口」；
· games/registry.py、retrieval/、kb/、admin/routers/summary.py 仍是各自能力的实现，
  本模块用 ToolSpec 登记它们（executor 通过 backend 注入，未接线时 fail-closed）。

用法::

    from app import tool_registry as tr

    tr.list_tools()                       # 只有 public（无账号上下文）
    tr.list_tools("acct-a")               # public + account（当前账号）
    tr.groups("acct-a")                   # {"public": [...], "account": [...]}
    tr.describe("acct-a")                 # 给 /api/tools 的完整分组 + 可用性
    await tr.call_tool("games", {}, "acct-a")
    await tr.call_tool("search", {"query": "..."})       # 需要先 bind_backend("search", fn)
    tr.register(ToolSpec(name="new_tool", description="...", scope="public", handler=fn))
"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

log = logging.getLogger("tools.registry")

#: 工具作用域：公共（所有账号）/ 账号（仅当前账号）
PUBLIC = "public"
ACCOUNT = "account"
SCOPES: Tuple[str, ...] = (PUBLIC, ACCOUNT)

#: 副作用等级：read 只读 / write 会改库 / external 会出网
EFFECTS: Tuple[str, ...] = ("read", "write", "external")

#: 工具名规则（与旧 abilities/contract.mjs 的 snake_case 契约一致）
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")

_JSON_TYPES = ("string", "integer", "number", "boolean", "array", "object", "null")

#: 默认参数 schema（无参工具）
EMPTY_PARAMS: Dict[str, Any] = {"type": "object", "properties": {}}


# ====================================================================== 异常
class ToolError(RuntimeError):
    """工具层统一异常基类；code 是稳定字符串（前端 / 日志 / 测试都认它）。"""

    code = "tool_error"

    def __init__(self, message: str, *, tool: str = "", code: str = "", detail: Any = None):
        super().__init__(message)
        self.tool = str(tool or "")
        self.code = str(code or self.code)
        self.detail = detail

    def to_dict(self) -> dict:
        out = {"ok": False, "code": self.code, "error": str(self)}
        if self.tool:
            out["tool"] = self.tool
        if self.detail is not None:
            out["detail"] = self.detail
        return out


class ToolNotFound(ToolError):
    code = "not_found"


class ToolScopeError(ToolError):
    code = "scope_denied"


class ToolAccountRequired(ToolScopeError):
    code = "account_required"


class ToolAccountMismatch(ToolScopeError):
    code = "account_mismatch"


class ToolArgumentError(ToolError):
    code = "invalid_args"


class ToolUnavailable(ToolError):
    code = "unavailable"


class ToolHandlerError(ToolError):
    code = "handler_error"


class ToolDuplicate(ToolError):
    code = "duplicate"


# ====================================================================== 定义
@dataclass(frozen=True)
class ToolSpec:
    """一个工具的静态声明（不可变；handler 是函数引用，不参与 fingerprint）。"""

    name: str
    description: str
    scope: str = PUBLIC
    effect: str = "read"
    category: str = ""
    source: str = ""
    version: str = "1"
    parameters: Dict[str, Any] = field(default_factory=lambda: dict(EMPTY_PARAMS))
    handler: Optional[Callable[["ToolCallContext", dict], Any]] = None
    #: True = 执行需要 registry.bind_backend(name, fn) 注入后端；False = handler 自带实现。
    uses_backend: bool = False
    tags: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ToolCallContext:
    """调用上下文：账号/群由编排层唯一注入，工具无权自己选择账号。

    ⚠️ 工具不得把 ctx 存到自己的全局变量里（下一个账号调用就会串号）。
    """

    tool: str
    scope: str
    account_id: str = ""
    group_id: str = ""
    epoch: int = 0
    call_id: str = ""
    backend: Any = None
    extras: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"tool": self.tool, "scope": self.scope, "account_id": self.account_id,
                "group_id": self.group_id, "epoch": int(self.epoch or 0),
                "call_id": self.call_id, "has_backend": self.backend is not None}


# ====================================================================== 校验
def _norm_account(account_id: Any) -> str:
    return str(account_id or "").strip()


def _valid_account_id(value: str) -> bool:

    if not value:
        return False
    try:
        from accounts.paths import is_valid_account_id
        return bool(is_valid_account_id(value))
    except Exception:                                          # noqa: BLE001
        return bool(re.match(r"^[A-Za-z0-9_@.-]{1,128}$", value))


def _type_ok(value: Any, typ: str) -> bool:
    if typ == "string":
        return isinstance(value, str)
    if typ == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if typ == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if typ == "boolean":
        return isinstance(value, bool)
    if typ == "array":
        return isinstance(value, list)
    if typ == "object":
        return isinstance(value, dict)
    if typ == "null":
        return value is None
    return True


def _normalize_parameters(parameters: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    if parameters is None:
        return json.loads(json.dumps(EMPTY_PARAMS))
    if not isinstance(parameters, Mapping):
        raise ToolArgumentError("parameters 必须是 JSON Schema object")
    params = dict(parameters)
    if params.get("type") != "object":
        raise ToolArgumentError("parameters.type 必须是 'object'")
    props = params.get("properties")
    if props is None:
        params["properties"] = {}
        props = params["properties"]
    if not isinstance(props, dict):
        raise ToolArgumentError("parameters.properties 必须是对象")
    for key, schema in props.items():
        if not isinstance(schema, Mapping):
            raise ToolArgumentError("参数 %r 的 schema 必须是对象" % key)
        typ = schema.get("type")
        if typ is not None and typ not in _JSON_TYPES:
            raise ToolArgumentError("参数 %r 的类型 %r 不支持" % (key, typ))
    required = params.get("required", [])
    if not isinstance(required, (list, tuple)):
        raise ToolArgumentError("parameters.required 必须是数组")
    for key in required:
        if not isinstance(key, str) or key not in props:
            raise ToolArgumentError("required 里的 %r 不在 properties 中" % (key,))
    params["required"] = [str(x) for x in required]
    # 深拷贝，防调用方后续改 schema 影响注册表
    return json.loads(json.dumps(params, ensure_ascii=False))


def _validate_args(spec: ToolSpec, args: dict) -> None:
    params = spec.parameters or EMPTY_PARAMS
    props = params.get("properties") or {}
    required = params.get("required") or []
    for key in required:
        if key not in args:
            raise ToolArgumentError("缺少必填参数 %r" % key, tool=spec.name)
    for key, value in args.items():
        schema = props.get(key)
        if not isinstance(schema, Mapping):
            continue                      # 额外参数放行（JSON Schema 默认 additionalProperties=true）
        typ = schema.get("type")
        if typ and not _type_ok(value, str(typ)):
            raise ToolArgumentError(
                "参数 %r 类型不对（期望 %s，收到 %s）"
                % (key, typ, type(value).__name__), tool=spec.name)
        enum = schema.get("enum")
        if isinstance(enum, (list, tuple)) and value not in enum:
            raise ToolArgumentError(
                "参数 %r 只能是 %s（收到 %r）" % (key, ", ".join(map(str, enum)), value),
                tool=spec.name)


def _spec_to_dict(spec: ToolSpec, *, account_id: str = "", wired: bool = False,
                  visible: bool = True) -> dict:
    """可 JSON 化的描述（绝不暴露 handler / backend）。"""
    # available = 权限/作用域层面「当前账号可不可用」（public 恒 true；account 要有账号）；
    # executable = available 且执行后端已接线。两者分开，避免把「还没接线」误报成「不可用」。
    available = bool(visible) and (spec.scope == PUBLIC or bool(account_id))
    reason = ""
    if spec.scope == ACCOUNT and not account_id:
        reason = "no_account"
    wire_reason = "" if wired else "backend_not_bound"
    return {
        "name": spec.name,
        "description": spec.description,
        "scope": spec.scope,
        "effect": spec.effect,
        "category": spec.category,
        "source": spec.source,
        "version": spec.version,
        "parameters": json.loads(json.dumps(spec.parameters, ensure_ascii=False)),
        "wired": bool(wired),
        "visible": bool(visible),
        "available": bool(available),
        "executable": bool(available and wired),
        "available_reason": reason,
        "wire_reason": wire_reason,
        "requires_account": spec.scope == ACCOUNT,
        "uses_backend": bool(spec.uses_backend),
        "tags": list(spec.tags),
    }


def _canonical(spec: ToolSpec) -> dict:
    return {
        "name": spec.name, "description": spec.description, "scope": spec.scope,
        "effect": spec.effect, "category": spec.category, "source": spec.source,
        "version": spec.version, "parameters": spec.parameters,
        "uses_backend": bool(spec.uses_backend), "tags": list(spec.tags),
    }


# ====================================================================== 注册表
class ToolRegistry:
    """进程内唯一注册表（线程安全；调用执行不持锁）。"""

    def __init__(self, *, audit_size: int = 200):
        self._tools: Dict[str, ToolSpec] = {}
        self._backends: Dict[str, Callable[..., Any]] = {}
        self._lock = threading.RLock()
        self._audit: deque = deque(maxlen=max(1, int(audit_size)))
        self._audit_hook: Optional[Callable[[dict], None]] = None

    # ---------- 注册 / 注销 ----------
    def register(self, spec: Any = None, **kwargs: Any) -> ToolSpec:
        """登记一个工具（ToolSpec 或同名字段 dict）。重名 -> ToolDuplicate。"""
        if spec is None:
            spec = kwargs
        if isinstance(spec, Mapping):
            unknown = set(spec) - {
                "name", "description", "scope", "effect", "category", "source",
                "version", "parameters", "handler", "uses_backend", "tags",
            }
            if unknown:
                raise ToolArgumentError("ToolSpec 不认识的字段: %s" % ", ".join(sorted(unknown)))
            spec = ToolSpec(**dict(spec))
        if not isinstance(spec, ToolSpec):
            raise ToolArgumentError("register 只接受 ToolSpec 或 dict")
        name = str(spec.name or "")
        if not NAME_RE.match(name):
            raise ToolArgumentError("工具名必须是 2-32 位 snake_case: %r" % name)
        desc = str(spec.description or "").strip()
        if len(desc) < 4:
            raise ToolArgumentError("工具 %s 的 description 太短（至少 4 个字符）" % name)
        scope = str(spec.scope or "")
        if scope not in SCOPES:
            raise ToolArgumentError("工具 %s 的 scope 只能是 %s" % (name, "/".join(SCOPES)))
        effect = str(spec.effect or "")
        if effect not in EFFECTS:
            raise ToolArgumentError("工具 %s 的 effect 只能是 %s" % (name, "/".join(EFFECTS)))
        if spec.handler is not None and not callable(spec.handler):
            raise ToolArgumentError("工具 %s 的 handler 不可调用" % name)
        if spec.uses_backend and spec.handler is None:
            raise ToolArgumentError("工具 %s 声明 uses_backend=True 时必须给 handler（适配器）" % name)
        params = _normalize_parameters(spec.parameters)
        clean = ToolSpec(
            name=name, description=desc, scope=scope, effect=effect,
            category=str(spec.category or ""), source=str(spec.source or ""),
            version=str(spec.version or "1"), parameters=params, handler=spec.handler,
            uses_backend=bool(spec.uses_backend), tags=tuple(str(t) for t in (spec.tags or ())),
        )
        with self._lock:
            if name in self._tools:
                raise ToolDuplicate("工具重名: %s（新工具请换名；需要热替换请先 unregister）" % name,
                                    tool=name)
            self._tools[name] = clean
        return clean

    def unregister(self, name: str) -> bool:
        with self._lock:
            existed = self._tools.pop(str(name or ""), None) is not None
            self._backends.pop(str(name or ""), None)
            return existed

    def clear(self) -> int:
        """清空注册表（测试用；生产不调用）。"""
        with self._lock:
            n = len(self._tools)
            self._tools.clear()
            self._backends.clear()
            self._audit.clear()
            return n

    def reset(self) -> None:
        """清空并重新登记内置工具（测试用）。"""
        self.clear()
        _register_builtins(self)

    # ---------- 后端注入 ----------
    def bind_backend(self, name: str, backend: Callable[..., Any], *,
                     replace: bool = False) -> Callable[..., Any]:
        """给 uses_backend 工具注入执行后端；backend(args, ctx) -> Any（可 async）。"""
        name = str(name or "")
        if not callable(backend):
            raise ToolArgumentError("backend 必须可调用")
        with self._lock:
            if name not in self._tools:
                raise ToolNotFound("未注册的工具: %s（先 register 再 bind_backend）" % name,
                                   tool=name)
            if name in self._backends and not replace:
                raise ToolDuplicate("工具 %s 已经绑定过后端（replace=True 才覆盖）" % name,
                                    tool=name)
            self._backends[name] = backend
        return backend

    def unbind_backend(self, name: str) -> bool:
        with self._lock:
            return self._backends.pop(str(name or ""), None) is not None

    def has_backend(self, name: str) -> bool:
        with self._lock:
            return str(name or "") in self._backends

    # ---------- 查询 ----------
    def get(self, name: str) -> Optional[ToolSpec]:
        with self._lock:
            return self._tools.get(str(name or ""))

    def names(self) -> List[str]:
        with self._lock:
            return list(self._tools)

    def _wired(self, spec: ToolSpec) -> bool:
        if spec.handler is None:
            return False
        if spec.uses_backend:
            with self._lock:
                return spec.name in self._backends
        return True

    def _descriptors(self, spec: ToolSpec, account_id: str) -> List[dict]:
        return [_spec_to_dict(spec, account_id=account_id, wired=self._wired(spec))]

    def groups(self, account_id: Any = None) -> Dict[str, List[dict]]:
        """按 scope 分组返回**全部**工具（account 组在无账号时 visible=False）。"""
        acct = _norm_account(account_id)
        with self._lock:
            specs = list(self._tools.values())
        pub, acc = [], []
        for spec in specs:
            desc = _spec_to_dict(spec, account_id=acct, wired=self._wired(spec),
                                 visible=(spec.scope == PUBLIC or bool(acct)))
            (pub if spec.scope == PUBLIC else acc).append(desc)
        return {PUBLIC: pub, ACCOUNT: acc}

    def list_tools(self, account_id: Any = None, *, scope: Optional[str] = None) -> List[dict]:
        """按 scope 过滤：无账号 -> 只有 public；有账号 -> public + account。

        scope 显式给 "public" / "account" 时只返回那一组；account 组在无账号时为空
        （**不可见**，不是返回一个可调列表）。
        """
        if scope is not None and scope not in SCOPES:
            raise ToolArgumentError("scope 只能是 %s" % "/".join(SCOPES))
        acct = _norm_account(account_id)
        grouped = self.groups(acct)
        if scope == PUBLIC:
            return grouped[PUBLIC]
        if scope == ACCOUNT:
            return grouped[ACCOUNT] if acct else []
        return grouped[PUBLIC] + (grouped[ACCOUNT] if acct else [])

    def fingerprint(self) -> str:
        """注册表内容指纹（与账号无关）—— 热切前后必须完全一致。"""
        with self._lock:
            specs = [self._tools[k] for k in sorted(self._tools)]
        payload = json.dumps([_canonical(s) for s in specs], ensure_ascii=False,
                             sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def describe(self, account_id: Any = None) -> dict:
        """给 GET /api/tools 的完整分组 + 当前账号可用性。"""
        acct = _norm_account(account_id)
        groups = self.groups(acct)
        counts = {
            "public": len(groups[PUBLIC]),
            "account": len(groups[ACCOUNT]),
            "visible": len(groups[PUBLIC]) + (len(groups[ACCOUNT]) if acct else 0),
            "available": len([d for d in groups[PUBLIC] if d["available"]])
                         + len([d for d in groups[ACCOUNT] if d["available"]]),
            "executable": len([d for d in groups[PUBLIC] if d["executable"]])
                          + len([d for d in groups[ACCOUNT] if d["executable"]]),
        }
        return {
            "schema": "tools.v1",
            "account_id": acct,
            "groups": groups,
            "counts": counts,
            "fingerprint": self.fingerprint(),
            "note": ("公共工具（public）一次注册、所有账号自动可用；账号工具（account）只在"
                     "传入当前 account_id 时可见/可调。切号不会改变注册表本身。"),
        }

    # ---------- 审计 ----------
    def set_audit_hook(self, hook: Optional[Callable[[dict], None]]) -> None:
        with self._lock:
            self._audit_hook = hook

    def recent_calls(self, limit: int = 50) -> List[dict]:
        with self._lock:
            rows = list(self._audit)
        n = max(0, int(limit))
        return [dict(x) for x in rows[-n:]][::-1] if n else []

    def _record(self, *, tool: str, scope: str, account_id: str, group_id: str,
                ok: bool, code: str, started: float, args: Any) -> None:
        try:
            digest = hashlib.sha256(
                json.dumps(args, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"), default=str).encode("utf-8")
            ).hexdigest()[:16]
        except Exception:                                      # noqa: BLE001
            digest = ""
        entry = {
            "ts": int(time.time() * 1000),
            "tool": str(tool or ""),
            "scope": str(scope or ""),
            "account_id": str(account_id or ""),
            "group_id": str(group_id or ""),
            "ok": bool(ok),
            "code": str(code or ""),
            "ms": round((time.monotonic() - started) * 1000.0, 2),
            "args_digest": digest,
            "args_keys": sorted(str(k) for k in args) if isinstance(args, Mapping) else [],
        }
        with self._lock:
            self._audit.append(entry)
            hook = self._audit_hook
        if hook is not None:
            try:
                hook(dict(entry))
            except Exception as exc:                           # noqa: BLE001
                log.warning("工具审计钩子失败（不影响调用）：%s", exc)
        if not ok:
            log.warning("工具调用失败 %s（scope=%s, account=%s, code=%s）",
                        entry["tool"], entry["scope"], entry["account_id"] or "-", entry["code"])

    # ---------- 调用 ----------
    async def _execute(self, spec: ToolSpec, args: dict, account_id: str, *,
                       group_id: str, epoch: int, call_id: str,
                       expected_account: str, extras: Optional[Mapping[str, Any]]) -> Any:
        if spec.scope == ACCOUNT:
            if not account_id:
                raise ToolAccountRequired(
                    "账号工具 %s 需要 account_id（当前没有账号上下文）" % spec.name,
                    tool=spec.name)
        elif account_id and not _valid_account_id(account_id):
            raise ToolArgumentError("account_id 非法: %r" % account_id, tool=spec.name)
        if spec.scope == ACCOUNT and not _valid_account_id(account_id):
            raise ToolArgumentError("account_id 非法: %r" % account_id, tool=spec.name)
        if expected_account:
            exp = _norm_account(expected_account)
            if exp and account_id != exp:
                raise ToolAccountMismatch(
                    "账号上下文不一致：调用方=%r，当前账号=%r" % (account_id, exp),
                    tool=spec.name)
        if not isinstance(args, Mapping):
            raise ToolArgumentError("args 必须是对象（收到 %s）" % type(args).__name__,
                                    tool=spec.name)
        payload = dict(args)
        _validate_args(spec, payload)

        backend = None
        if spec.uses_backend:
            with self._lock:
                backend = self._backends.get(spec.name)
            if backend is None:
                raise ToolUnavailable(
                    "工具 %s 还没有绑定执行后端（bind_backend）；fail-closed 拒绝" % spec.name,
                    tool=spec.name, code="backend_not_bound")
        if spec.handler is None:
            raise ToolUnavailable("工具 %s 没有 handler（fail-closed）" % spec.name,
                                  tool=spec.name, code="no_handler")

        ctx = ToolCallContext(tool=spec.name, scope=spec.scope, account_id=account_id,
                              group_id=str(group_id or ""), epoch=int(epoch or 0),
                              call_id=str(call_id or ""), backend=backend,
                              extras=dict(extras or {}))
        try:
            out = spec.handler(ctx, payload)
            if inspect.isawaitable(out):
                out = await out
            return out
        except ToolError:
            raise
        except Exception as exc:                               # noqa: BLE001
            raise ToolHandlerError(
                "工具 %s 执行失败：%s: %s" % (spec.name, type(exc).__name__, exc),
                tool=spec.name, detail={"type": type(exc).__name__}) from exc

    async def call_tool(self, name: str, args: Optional[Mapping[str, Any]] = None,
                        account_id: Any = None, *, group_id: str = "",
                        expected_account: Any = "", epoch: int = 0,
                        call_id: str = "",
                        extras: Optional[Mapping[str, Any]] = None) -> Any:
        """统一调用入口：校验 scope + 账号上下文 + 参数，再执行。

        抛 ToolError 子类（调用方可用 dispatch() 拿不抛的 dict 版本）。
        """
        tool_name = str(name or "")
        acct = _norm_account(account_id)
        started = time.monotonic()
        spec = self.get(tool_name)
        scope = spec.scope if spec is not None else ""
        payload: Any = {} if args is None else args
        try:
            if spec is None:
                raise ToolNotFound("未注册的工具: %s" % tool_name, tool=tool_name)
            result = await self._execute(
                spec, payload, acct, group_id=group_id, epoch=epoch, call_id=call_id,
                expected_account=_norm_account(expected_account), extras=extras)
        except ToolError as exc:
            self._record(tool=tool_name, scope=scope, account_id=acct, group_id=group_id,
                         ok=False, code=exc.code, started=started, args=payload)
            raise
        except Exception as exc:                               # noqa: BLE001 - 兜底也不静默
            err = ToolHandlerError("工具 %s 执行失败：%s" % (tool_name, exc), tool=tool_name)
            self._record(tool=tool_name, scope=scope, account_id=acct, group_id=group_id,
                         ok=False, code=err.code, started=started, args=payload)
            raise err from exc
        self._record(tool=tool_name, scope=scope, account_id=acct, group_id=group_id,
                     ok=True, code="", started=started, args=payload)
        return result

    async def dispatch(self, name: str, args: Optional[Mapping[str, Any]] = None,
                       account_id: Any = None, **kwargs: Any) -> dict:
        """不抛版本：成功 {ok:true,...}，失败 {ok:false, code, error,...}。"""
        acct = _norm_account(account_id)
        spec = self.get(str(name or ""))
        try:
            result = await self.call_tool(name, args, account_id, **kwargs)
        except ToolError as exc:
            out = exc.to_dict()
            out.update({"tool": str(name or ""), "scope": spec.scope if spec else "",
                        "account_id": acct})
            return out
        except Exception as exc:                               # noqa: BLE001
            return {"ok": False, "tool": str(name or ""), "scope": spec.scope if spec else "",
                    "account_id": acct, "code": "handler_error",
                    "error": "%s: %s" % (type(exc).__name__, exc)}
        return {"ok": True, "tool": str(name or ""), "scope": spec.scope if spec else "",
                "account_id": acct, "result": result}


# ====================================================================== 内置工具
def _backend_call(ctx: ToolCallContext, args: dict) -> Any:
    """uses_backend 工具的通用适配器：调用 bind_backend 注入的 backend(args, ctx)。"""
    if ctx.backend is None:                                    # 正常不会走到（call_tool 先拦）
        raise ToolUnavailable("工具 %s 没有后端" % ctx.tool, tool=ctx.tool,
                              code="backend_not_bound")
    return ctx.backend(args, ctx)


def _games_tool(ctx: ToolCallContext, args: dict) -> dict:
    op = str(args.get("op") or "list")
    if op != "list":
        raise ToolArgumentError("games 目前只支持 op=list（对局状态在群 kv 里，属于后续阶段）",
                                tool=ctx.tool)
    from games import registry as games_registry
    features = games_registry.load(log)
    items = []
    for feat in features:
        text = (inspect.getdoc(feat) or "").strip().splitlines()
        items.append({"name": str(getattr(feat, "name", "") or ""),
                      "summary": (text[0][:120] if text else "")})
    return {"op": "list", "count": len(items), "items": items}


def _persona_tool(ctx: ToolCallContext, args: dict) -> dict:
    op = str(args.get("op") or "get")
    if op not in ("get", "path"):
        raise ToolArgumentError("persona 只支持 op=get|path", tool=ctx.tool)
    from accounts.paths import legacy_root
    from accounts.private import AccountAssets
    assets = AccountAssets(ctx.account_id, base_dir=legacy_root())
    if op == "path":
        return {"account_id": ctx.account_id, "path": str(assets.path("private_persona"))}
    data = assets.read_persona(allow_legacy=bool(args.get("allow_legacy", True)))
    text = str(data.get("text") or "")
    return {"account_id": ctx.account_id, "op": "get", "source": data.get("source"),
            "legacy": bool(data.get("legacy")), "configured": bool(data.get("configured")),
            "path": str(data.get("path") or ""), "text": text, "length": len(text)}


def _stickers_tool(ctx: ToolCallContext, args: dict) -> dict:
    op = str(args.get("op") or "get")
    if op not in ("get", "path"):
        raise ToolArgumentError("stickers 只支持 op=get|path", tool=ctx.tool)
    from accounts.paths import legacy_root
    from accounts.private import AccountAssets
    assets = AccountAssets(ctx.account_id, base_dir=legacy_root())
    path = str(assets.path("private_stickers"))
    if op == "path":
        return {"account_id": ctx.account_id, "dir": path}
    data = assets.read_stickers()
    return {"account_id": ctx.account_id, "op": "get", "dir": path,
            "selection": data, "length": len(json.dumps(data, ensure_ascii=False))}


def _builtin_specs() -> List[ToolSpec]:
    return [
        ToolSpec(
            name="search",
            description="检索群聊知识库/记忆：按关键词找相关条目（公共能力，所有账号共享）。",
            scope=PUBLIC, effect="read", category="检索", source="retrieval",
            parameters={"type": "object", "properties": {
                "query": {"type": "string", "description": "检索关键词/问题"},
                "group_id": {"type": "string", "description": "可选：限定群（空=全局）"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 50,
                          "description": "最多返回几条（默认 8）"},
            }, "required": ["query"]},
            handler=_backend_call, uses_backend=True, tags=("retrieval", "read"),
        ),
        ToolSpec(
            name="summary",
            description="读取群聊滚动摘要（公共能力）：某个群被压缩后的早期对话备忘。",
            scope=PUBLIC, effect="read", category="摘要", source="summary",
            parameters={"type": "object", "properties": {
                "group_id": {"type": "string", "description": "可选：群 id（空=当前群）"},
            }, "required": []},
            handler=_backend_call, uses_backend=True, tags=("summary", "read"),
        ),
        ToolSpec(
            name="games",
            description="列出群内玩法能力（21点/塔罗/掷骰子等，公共能力，所有账号共享）。",
            scope=PUBLIC, effect="read", category="玩法", source="games",
            parameters={"type": "object", "properties": {
                "op": {"type": "string", "enum": ["list"], "description": "目前只支持 list"},
            }, "required": []},
            handler=_games_tool, tags=("games", "read"),
        ),
        ToolSpec(
            name="kb",
            description="知识查询（公共能力）：按问题检索知识库条目，返回标题/分类/摘要。",
            scope=PUBLIC, effect="read", category="知识", source="kb",
            parameters={"type": "object", "properties": {
                "query": {"type": "string", "description": "要查的知识点"},
                "group_id": {"type": "string", "description": "可选：限定群（空=全局）"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 50,
                          "description": "最多返回几条（默认 8）"},
            }, "required": ["query"]},
            handler=_backend_call, uses_backend=True, tags=("kb", "read"),
        ),
        ToolSpec(
            name="persona",
            description="读取当前账号的人设（仅当前账号私有，切号后指向新号）。",
            scope=ACCOUNT, effect="read", category="人设", source="persona",
            parameters={"type": "object", "properties": {
                "op": {"type": "string", "enum": ["get", "path"],
                       "description": "get=读文本；path=只看路径"},
                "allow_legacy": {"type": "boolean",
                                 "description": "是否允许回落到迁移期旧人设（默认 true）"},
            }, "required": []},
            handler=_persona_tool, tags=("persona", "read"),
        ),
        ToolSpec(
            name="stickers",
            description="读取当前账号的表情选择（仅当前账号私有；素材本身是公共资产）。",
            scope=ACCOUNT, effect="read", category="表情", source="stickers",
            parameters={"type": "object", "properties": {
                "op": {"type": "string", "enum": ["get", "path"],
                       "description": "get=读选择清单；path=只看目录"},
            }, "required": []},
            handler=_stickers_tool, tags=("stickers", "read"),
        ),
    ]


def _register_builtins(registry: ToolRegistry) -> None:
    for spec in _builtin_specs():
        registry.register(spec)


# ====================================================================== 默认单例 + 便捷函数
DEFAULT_REGISTRY = ToolRegistry()
_register_builtins(DEFAULT_REGISTRY)


def register(spec: Any = None, **kwargs: Any) -> ToolSpec:
    return DEFAULT_REGISTRY.register(spec, **kwargs)


def unregister(name: str) -> bool:
    return DEFAULT_REGISTRY.unregister(name)


def list_tools(account_id: Any = None, *, scope: Optional[str] = None) -> List[dict]:
    return DEFAULT_REGISTRY.list_tools(account_id, scope=scope)


def groups(account_id: Any = None) -> Dict[str, List[dict]]:
    return DEFAULT_REGISTRY.groups(account_id)


def describe(account_id: Any = None) -> dict:
    return DEFAULT_REGISTRY.describe(account_id)


def fingerprint() -> str:
    return DEFAULT_REGISTRY.fingerprint()


def bind_backend(name: str, backend: Callable[..., Any], *, replace: bool = False):
    return DEFAULT_REGISTRY.bind_backend(name, backend, replace=replace)


def unbind_backend(name: str) -> bool:
    return DEFAULT_REGISTRY.unbind_backend(name)


def has_backend(name: str) -> bool:
    return DEFAULT_REGISTRY.has_backend(name)


async def call_tool(name: str, args: Optional[Mapping[str, Any]] = None,
                    account_id: Any = None, **kwargs: Any) -> Any:
    return await DEFAULT_REGISTRY.call_tool(name, args, account_id, **kwargs)


async def dispatch(name: str, args: Optional[Mapping[str, Any]] = None,
                   account_id: Any = None, **kwargs: Any) -> dict:
    return await DEFAULT_REGISTRY.dispatch(name, args, account_id, **kwargs)


def recent_calls(limit: int = 50) -> List[dict]:
    return DEFAULT_REGISTRY.recent_calls(limit)


def reset() -> None:
    DEFAULT_REGISTRY.reset()


__all__ = [
    "PUBLIC", "ACCOUNT", "SCOPES", "EFFECTS", "NAME_RE", "EMPTY_PARAMS",
    "ToolSpec", "ToolCallContext", "ToolRegistry", "DEFAULT_REGISTRY",
    "ToolError", "ToolNotFound", "ToolScopeError", "ToolAccountRequired",
    "ToolAccountMismatch", "ToolArgumentError", "ToolUnavailable",
    "ToolHandlerError", "ToolDuplicate",
    "register", "unregister", "list_tools", "groups", "describe", "fingerprint",
    "bind_backend", "unbind_backend", "has_backend", "call_tool", "dispatch",
    "recent_calls", "reset",
]
