# -*- coding: utf-8 -*-
"""三段调用 · 第 2 轮之后：**只读**工具执行器（llm/tool_exec.py，2026-10-29）。

依据 docs/00_契约/09_三段调用方案A.md §6，
把 ToolPlan 里的只读调用真正跑一次，产出 ToolEvidence 交给主回复。

白名单（方案 A，当前运行）
==========================
    search       直连本地知识库检索（不再触发 kb_plan）
    web_search   联网搜索；只读、可失败
    kb/summary   不在执行器白名单（不重复走主回复已有的知识/摘要路径）
    save_memory  写操作，属于第 4 次记忆判断（`memory/worker.py`）-> **永远拒绝**
白名单是可注入的（测试/未来阶段），但**写操作名无论在不在白名单里都拒绝**。

纪律（每一条都有测试守着）
==========================
1. **不抛异常**：工具失败、后端炸了、返回乱七八糟 —— 都变成 ok=False 的 ToolEvidence；
   主回复照常出字（契约 §5.2："工具失败不能阻塞主回复"）。
2. **绑定当前群**：执行前把当前 group_id 告诉 web_tools；模型给不了别的群
   （args 里出现 group_id/account_id 一律 scope_denied —— 跨群就是数据泄漏）。
3. **set_context 与 execute 之间不 await**：web_tools 的群上下文是**模块级全局**，
   中间只要让出一次事件循环，两个群并发时就会串群（审计 P1-7）。这一行是硬约束，
   改代码别在中间插 await / sleep / to_thread。长期正解是给 web_tools.execute 显式传 group
   （冻结签名，属独立任务）。
4. **有界**：最多 max_calls（默认 1，契约上限 2）次调用；每条正文截到 max_chars（默认 4000）。
5. **留痕**：每次执行写一条 tool_events（name/ms/ok/error/args/args_chars/result_chars/text），
   text 有界（≤2000 字），供上下文面板回看实际 query/结果；形状兼容 llm/tool_loop.py。
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from llm.tool_plan_contract import TENANT_ARG_NAMES, WRITE_TOOL_NAMES

__all__ = [
    "DEFAULT_MAX_CALLS",
    "DEFAULT_MAX_CHARS",
    "ERR_ARGS_INVALID",
    "ERR_BIND_FAILED",
    "ERR_SCOPE_DENIED",
    "ERR_TOOL_UNAVAILABLE",
    "ERR_TOOL_FAILED",
    "ERR_WRITE_ACTION_DENIED",
    "ERR_NOT_WHITELISTED",
    "EXEC_WHITELIST",
    "EVIDENCE_HEADER",
    "ToolEvidence",
    "ToolExecDeps",
    "render_evidence_block",
    "run_readonly",
]

log = logging.getLogger("bot")

#: 方案 A（09 §3/§6）R2 的**阶段白名单**：search + web_search。
#: ⚠️ 这是"只读阶段"的白名单；第 4 次（记忆判断）另有自己的白名单（只有 save_memory），
#:    两轮不共享权限 —— 共享的只是上下文前缀（契约 §6）。
EXEC_WHITELIST: tuple[str, ...] = ("search", "web_search")

#: 走公共工具注册表的只读工具（search；**有 direct_search 时优先走直连**，见 A7）
REGISTRY_TOOL_NAMES: tuple[str, ...] = ("search",)

#: 一次最多执行几个（与 llm.tool_plan_contract.MAX_CALLS 一致；A4：R2 给了两个工具 -> 默认 2）
DEFAULT_MAX_CALLS = 2
MAX_CALLS = 2
#: 单条证据正文上限（与 tool_loop 的 4000 同口径）
DEFAULT_MAX_CHARS = 4000

#: 证据块标题（主回复看到的第一行；写清"这是系统查的，不是用户说的"）
EVIDENCE_HEADER = (
    "【本轮前置工具检索结果】（系统在你开口前自动查的，不是用户说的；"
    "引用要照实，没写到的事别编）"
)

#: 稳定短错误码
ERR_WRITE_ACTION_DENIED = "write_action_denied"
ERR_NOT_WHITELISTED = "tool_not_whitelisted"
ERR_SCOPE_DENIED = "scope_denied"
ERR_TOOL_UNAVAILABLE = "tool_unavailable"
ERR_ARGS_INVALID = "args_invalid"
ERR_BIND_FAILED = "context_bind_failed"
ERR_TOOL_FAILED = "tool_failed"


# ---------------------------------------------------------------- 数据结构

@dataclass
class ToolEvidence:
    """一次只读工具执行的结果（只读、可截断、可进记录）。"""

    name: str = ""
    ok: bool = False
    ms: float = 0.0
    text: str = ""
    #: 🔴 2026-12-06（用户：「不要截断，有多少内容就完整展示」）：工具**原始返回全文**。
    #:    `text` 是给模型看的那份（按 max_chars 截），`raw_text` 是给面板记录看的那份 ——
    #:    两件事不能混：进 prompt 要预算，回看要完整。
    raw_text: str = ""
    error: str = ""
    #: direct = Brain.load_knowledge 直连（A7，不触发 kb_plan）；registry = 公共工具注册表；
    #: web = llm.web_tools
    source: str = "web"
    args_chars: int = 0
    #: 截断后的正文长度（**不是**原始长度），与 tool_loop 的 result_chars 同口径
    result_chars: int = 0
    #: 工具**原始返回**的字符数（面板显示用；老记录没有这个字段，回落 result_chars）
    raw_chars: int = 0
    #: 结构化失败码（ok=False 时尽量给：scope_denied / write_action_denied ...）
    code: str = ""
    #: 实际调用参数（用于上下文回看；失败时可为空）
    args: Mapping[str, Any] | None = None
    #: web_search 实际完成的搜索服务商（tavily/exa/parallel/model）
    provider: str = ""
    #: model 搜索链实际使用的模型名；Tavily/Exa/Parallel 为空
    search_model: str = ""
    #: 搜索策略（模型链可能带 native / fallback 等）
    strategy: str = ""

    @property
    def has_text(self) -> bool:
        return bool(self.ok and str(self.text or "").strip())

    def to_text(self, limit: int = DEFAULT_MAX_CHARS) -> str:
        """证据块的单条正文（超限截断，带省略号标记）。"""
        text = str(self.text or "").strip()
        cap = max(1, int(limit))
        if len(text) > cap:
            return text[:cap] + "…（已截断）"
        return text

    def to_event(self) -> dict:
        """prompt_log.tool_events 的一条（形状与 llm/tool_loop.py 完全一致）。"""
        event = {
            "name": str(self.name or ""),
            "ms": float(self.ms or 0.0),
            "ok": bool(self.ok),
            "error": str(self.error or self.code or "")[:200],
            "args": dict(self.args or {}),
            "args_chars": int(self.args_chars or 0),
            "result_chars": int(self.result_chars or 0),
            #: 工具原始返回字数（面板显示「返回 N 字」用；老记录没有这个字段）
            "raw_chars": int(self.raw_chars or 0),
            # 🔴 2026-12-06（用户：「不要搞截断，有多少内容就完整展示出来」）：
            #    记录里存**全文**（raw_text，没有就退回 text），**不设上限**；
            #    进 prompt 的那份才是有界的（text / max_chars，见 to_text）。
            "text": str(self.raw_text or self.text or ""),
        }
        if self.code:
            event["code"] = str(self.code)[:80]
        if self.provider:
            event["provider"] = str(self.provider)[:80]
        if self.search_model:
            event["search_model"] = str(self.search_model)[:120]
        if self.strategy:
            event["strategy"] = str(self.strategy)[:40]
        return event


@dataclass
class ToolExecDeps:
    """run_readonly() 的全部外部依赖（默认 = 生产；测试整体替换）。"""

    #: llm.web_tools 模块（提供 set_context(group_id) 与 async execute(name, args)）
    web_tools: Any = None
    #: app.tool_registry 模块（search 的兜底通道；群由执行层显式注入）
    registry: Any = None
    #: A7：search 的**直连**检索（Brain.load_knowledge + to_thread）——
    #: 不再走 build_retriever -> legacy adapter -> kb_plan（那会多一次模型调用）。
    #: 签名：async (query) -> 检索正文（str 或 {"ok","text"}）；失败自己吞掉。
    direct_search: Any = None
    whitelist: Sequence[str] = EXEC_WHITELIST
    max_calls: int = DEFAULT_MAX_CALLS
    max_chars: int = DEFAULT_MAX_CHARS
    #: 记录本轮工具事件的口子（默认 prompt_log.set_tool_events；None = 不记）
    record_events: Callable[[list], None] | None = None
    logger: logging.Logger = log
    clock: Callable[[], float] = time.perf_counter

    def __post_init__(self) -> None:
        self.whitelist = tuple(str(x) for x in (self.whitelist or ()))
        try:
            self.max_calls = int(self.max_calls)
        except (TypeError, ValueError):
            self.max_calls = DEFAULT_MAX_CALLS
        self.max_calls = max(1, min(MAX_CALLS, self.max_calls))
        try:
            self.max_chars = int(self.max_chars)
        except (TypeError, ValueError):
            self.max_chars = DEFAULT_MAX_CHARS
        self.max_chars = max(200, self.max_chars)
        if self.record_events is None:
            try:
                from prompts import prompt_log
                self.record_events = prompt_log.set_tool_events
            except Exception:                       # noqa: BLE001
                self.record_events = None


# ---------------------------------------------------------------- 内部

def _as_mapping(args: Any) -> dict:
    if isinstance(args, Mapping):
        return dict(args)
    return {}


def _tenant_leak(args: Mapping[str, Any]) -> str:
    for key in args:
        if str(key) in TENANT_ARG_NAMES:
            return str(key)
    return ""


def _bind_group(deps: ToolExecDeps, group_id: str) -> None:
    """把当前群告诉 web_tools（**同步**；失败由调用方按 fail-closed 处理）。"""
    web_tools = deps.web_tools
    if web_tools is None:
        return
    set_context = getattr(web_tools, "set_context", None)
    if set_context is None:
        return
    set_context(group_id or "")


def _fail_evidence(name: str, code: str, error: str, *, args_chars: int = 0,
                   ms: float = 0.0, source: str = "web") -> ToolEvidence:
    return ToolEvidence(name=str(name or ""), ok=False, ms=float(ms or 0.0), text="",
                        error=str(error or ""), source=source, args_chars=int(args_chars),
                        result_chars=0, code=str(code or ""))


async def _execute_direct_search(name: str, args: Mapping[str, Any], *,
                                 deps: ToolExecDeps, args_chars: int,
                                 t0: float) -> ToolEvidence:
    """A7：search 走**直连检索**（Brain.load_knowledge + to_thread）。

    为什么不走注册表：注册表的 search -> build_retriever -> legacy adapter -> kb_plan，
    那一层会**再规划一次**（多一次模型调用，把"四次调用"变成五次）。
    直连只做一次本地检索：没有模型、没有网络，快且可预测。
    """
    fn = deps.direct_search
    query = str(args.get("query") or "").strip()
    if not query:
        return _fail_evidence(name, ERR_ARGS_INVALID, "缺少 query", args_chars=args_chars,
                              source="direct")
    try:
        out = await fn(query)
    except Exception as e:                            # noqa: BLE001 - 工具失败不阻塞回复
        deps.logger.warning("🧰 直连检索失败（不影响回复）：%s", e)
        return _fail_evidence(name, ERR_TOOL_FAILED, "%s: %s" % (type(e).__name__, e),
                              args_chars=args_chars, source="direct",
                              ms=(deps.clock() - t0) * 1000.0)
    ms = (deps.clock() - t0) * 1000.0
    if isinstance(out, Mapping):
        ok = bool(out.get("ok", True))
        text = str(out.get("text") or "")
        code = str(out.get("code") or "")
        err = str(out.get("error") or "") if not ok else ""
    else:
        ok, text, code, err = True, str(out or ""), "", ""
    # 🔴 2026-12-06：raw_text 存**全文**（面板回看），text 仍是进 prompt 的有界版
    raw_text = text
    text = text[:deps.max_chars]
    if not ok:
        return _fail_evidence(name, code or ERR_TOOL_FAILED, err or "检索失败",
                              args_chars=args_chars, source="direct", ms=ms)
    return ToolEvidence(name=name, ok=True, ms=round(ms, 1), text=text, error="",
                        raw_text=raw_text, source="direct", args_chars=args_chars,
                        result_chars=len(text), raw_chars=len(raw_text),
                        args=dict(args))


async def _execute_registry(name: str, args: Mapping[str, Any], *, group_id: str,
                           account_id: str, deps: ToolExecDeps,
                           args_chars: int, t0: float) -> ToolEvidence:
    """走公共工具注册表（search）：**群/账号由执行层显式注入**（模型无权指定）。

    dispatch() 是"不抛版本"：成功 {"ok":true,"result":{...}}，失败带 code/error。
    """
    registry = deps.registry
    dispatch = getattr(registry, "dispatch", None) if registry is not None else None
    if not callable(dispatch):
        return _fail_evidence(name, ERR_TOOL_UNAVAILABLE, "工具后端未接线：%s" % name,
                              args_chars=args_chars, source="registry")
    try:
        out = await dispatch(name, dict(args), account_id or "", group_id=str(group_id or ""))
    except Exception as e:                            # noqa: BLE001 - 工具失败不阻塞回复
        deps.logger.warning("🧰 工具 %s 执行失败（不影响回复）：%s", name, e)
        return _fail_evidence(name, ERR_TOOL_FAILED, "%s: %s" % (type(e).__name__, e),
                              args_chars=args_chars, source="registry",
                              ms=(deps.clock() - t0) * 1000.0)
    ms = (deps.clock() - t0) * 1000.0
    if not isinstance(out, Mapping):
        out = {"ok": True, "result": out}
    if not out.get("ok", True):
        err = str(out.get("error") or out.get("message") or out.get("code") or "")
        return _fail_evidence(name, str(out.get("code") or ERR_TOOL_FAILED),
                              err or "工具返回失败", args_chars=args_chars,
                              source="registry", ms=ms)
    result = out.get("result") if isinstance(out.get("result"), Mapping) else out
    text = str(result.get("text") or "")
    if not text:
        items = result.get("items") or []
        text = "\n".join(str(i.get("text") or "") for i in list(items)[:8]
                          if isinstance(i, Mapping) and str(i.get("text") or "").strip())
    raw_text = text                        # 全文（面板回看用）
    text = text[:deps.max_chars]
    return ToolEvidence(name=name, ok=True, ms=round(ms, 1), text=text, error="",
                        raw_text=raw_text, source="registry", args_chars=args_chars,
                        result_chars=len(text), raw_chars=len(raw_text),
                        args=dict(args))


async def _execute_one(call: Any, *, group_id: str, account_id: str = "",
                       deps: ToolExecDeps) -> ToolEvidence:
    """执行一个**已在白名单**的只读调用；任何失败都翻译成 ok=False（不抛）。"""
    name = str(getattr(call, "name", "") or "").strip()
    args = _as_mapping(getattr(call, "args", None))
    args_chars = len(str(args))
    t0 = deps.clock()

    if not name:
        return _fail_evidence(name, ERR_ARGS_INVALID, "工具名为空", args_chars=args_chars)
    if name.lower() in WRITE_TOOL_NAMES:
        # 防御纵深：解析层已经拒绝写操作，这里再拦一次（调用方可能手工构造 ToolCall）
        deps.logger.warning("🧰 拒绝写操作工具：%s（第 2 轮只读）", name)
        return _fail_evidence(name, ERR_WRITE_ACTION_DENIED,
                              "第 2 轮不允许写操作：%s" % name, args_chars=args_chars)
    if name not in deps.whitelist:
        deps.logger.info("🧰 工具 %s 不在只读阶段白名单 -> 不执行", name)
        return _fail_evidence(name, ERR_NOT_WHITELISTED,
                              "工具不在只读白名单：%s" % name, args_chars=args_chars)
    leak = _tenant_leak(args)
    if leak:
        # 跨群：模型无权选择群/账号（审计 P2 / P0-4）
        deps.logger.warning("🧰 拒绝跨群参数 %s（当前群 %s）", leak, group_id or "-")
        return _fail_evidence(name, ERR_SCOPE_DENIED,
                              "参数里不允许出现 %s（当前群由执行层注入）" % leak,
                              args_chars=args_chars)
    if name in REGISTRY_TOOL_NAMES:
        # A7：优先**直连**（Brain.load_knowledge，不触发 kb_plan / 不花模型调用）；
        #     没注入时才回落到注册表（兼容其它调用方/测试）。
        if callable(deps.direct_search):
            return await _execute_direct_search(name, args, deps=deps,
                                                args_chars=args_chars, t0=t0)
        return await _execute_registry(name, args, group_id=group_id, account_id=account_id,
                                       deps=deps, args_chars=args_chars, t0=t0)
    web_tools = deps.web_tools
    execute = getattr(web_tools, "execute", None) if web_tools is not None else None
    if not callable(execute):
        return _fail_evidence(name, ERR_TOOL_UNAVAILABLE, "工具后端未接线：%s" % name,
                              args_chars=args_chars)
    # ⚠️ 绑群失败**不许硬着头皮执行**：宁可这轮没证据，也不能在"不知道当前群"的情况下查
    try:
        _bind_group(deps, group_id)
    except Exception as e:                            # noqa: BLE001
        deps.logger.warning("🧰 工具 %s 绑定群上下文失败（不执行）：%s", name, e)
        return _fail_evidence(name, ERR_BIND_FAILED, "绑定群上下文失败：%s" % e,
                              args_chars=args_chars, ms=(deps.clock() - t0) * 1000.0)
    # ⚠️ 上一行的 set_context 到下面这行的 await execute 之间**不许出现任何 await**
    #    （web_tools 的 _active_group 是模块级全局；中间让出事件循环 -> 并发两个群会串群）。
    try:
        result = await execute(name, args)
    except Exception as e:                            # noqa: BLE001 - 工具失败不阻塞回复
        deps.logger.warning("🧰 工具 %s 执行失败（不影响回复）：%s", name, e)
        return _fail_evidence(name, ERR_TOOL_FAILED, "%s: %s" % (type(e).__name__, e),
                              args_chars=args_chars, ms=(deps.clock() - t0) * 1000.0)
    ms = (deps.clock() - t0) * 1000.0
    payload = result if isinstance(result, Mapping) else {"ok": bool(result), "text": str(result or "")}
    ok = bool(payload.get("ok", True))
    text = str(payload.get("text") or "")
    error = str(payload.get("error") or payload.get("code") or "")
    code = str(payload.get("code") or "")
    # 正文截断（ToolEvidence 只留能进 prompt 的那部分；原始长度不进记录，避免虚报）
    # 🔴 2026-12-06（用户：「不要截断」）：进 prompt 的仍按 max_chars 截，**原文另存 raw_text**。
    raw_text = text
    text = text[:deps.max_chars]
    ev = ToolEvidence(name=name, ok=ok, ms=round(ms, 1), text=text, error=error[:200],
                      raw_text=raw_text, source="web", args_chars=args_chars,
                      result_chars=len(text), raw_chars=len(raw_text),
                      code=code[:80], args=dict(args))
    _data = payload.get("data") if isinstance(payload, Mapping) else None
    if isinstance(_data, Mapping):
        _via = str(_data.get("provider") or _data.get("via") or "").strip()
        _sm = str(_data.get("model") or "").strip()
        _stg = str(_data.get("strategy") or "").strip()
        if _via:
            ev.provider = _via[:80]
        if _sm:
            ev.search_model = _sm[:120]
        if _stg:
            ev.strategy = _stg[:40]
    if not ok:
        deps.logger.info("🧰 工具 %s -> ok=False（%s）", name, (error or code or "")[:80])
    return ev


def _publish(deps: ToolExecDeps, evidences: list[ToolEvidence]) -> None:
    """把本轮工具事件写给 prompt_log（失败只 warning）。"""
    if deps.record_events is None:
        return
    try:
        deps.record_events([ev.to_event() for ev in evidences])
    except Exception as e:                            # noqa: BLE001
        deps.logger.warning("🧰 工具事件记录失败（不影响回复）：%s", e)


# ---------------------------------------------------------------- 入口

async def run_readonly(calls: Iterable[Any], *, group_id: str = "",
                       account_id: str = "", deps: ToolExecDeps | None = None) -> list[ToolEvidence]:
    """执行 ToolPlan.calls 里的只读调用；**永不抛**，失败也是 ToolEvidence。

    · 只执行白名单内的工具（默认 search + web_search）；越权/写操作/跨群一律拒绝并留痕；
    · 最多 deps.max_calls 个（默认 2，契约上限 2），多的直接丢弃（不记事件 —— 它们没执行）；
    · account_id 目前只做透传（web_tools 的记账按群分桶），后续接多账号时用得上。
    """
    deps = deps or ToolExecDeps()
    rows = [c for c in (calls or [])]
    if not rows:
        return []
    out: list[ToolEvidence] = []
    for call in rows[:deps.max_calls]:
        try:
            ev = await _execute_one(call, group_id=str(group_id or ""),
                                    account_id=str(account_id or ""), deps=deps)
        except Exception as e:                        # noqa: BLE001 - 最后一道保险丝
            deps.logger.warning("🧰 工具执行器异常（当作失败）：%s", e)
            ev = _fail_evidence(str(getattr(call, "name", "") or ""), ERR_TOOL_FAILED,
                                "%s: %s" % (type(e).__name__, e))
        out.append(ev)
        _publish(deps, out)
    return out


def render_evidence_block(evidences: Sequence[ToolEvidence] | None, *,
                          limit: int = DEFAULT_MAX_CHARS,
                          header: str = EVIDENCE_HEADER) -> str:
    """把成功的证据拼成主回复用的一段文本；**没有可用证据 -> ""**。

    失败的工具**不注入**（不让模型去读错误文本、也不让它编"查过了"）；
    失败只留在 tool_events / 记录里给运维看。
    """
    parts: list[str] = []
    for ev in (evidences or []):
        if not isinstance(ev, ToolEvidence) or not ev.has_text:
            continue
        parts.append("【工具结果 · %s】\n%s" % (ev.name, ev.to_text(limit)))
    if not parts:
        return ""
    return str(header or "") + "\n\n" + "\n\n".join(parts)
