# -*- coding: utf-8 -*-
"""第 4 次调用：发送成功后的**记忆判断**（memory/worker.py，2026-10-30 方案 A）。

依据 docs/00_契约/09_三段调用方案A.md §5 / §8：
    第 3 次回复发送成功
      -> 第 4 次模型调用（异步，不阻塞发送）
           输入：**共享上下文前缀** + 本轮工具结果 + 第 3 次最终回复 + 记忆标准
           请求：tools = [save_memory]（只有这一个）
           输出：save_memory 调用 / 空（**空输出合法**）

与旧实现的区别（本次替换）
==========================
· 旧：独立的「记忆收尾提示词」（memory_close）+ 让模型输出 memory_candidates JSON，再翻译成写入。
· 新：**记忆标准是唯一判定规则源**（memory.learn.memory_criteria）；
      模型直接调用 save_memory（唯一工具），代码只做白名单/参数/写库，不再有第二套规则；
      旧 memory_close_sys 只保留兼容读取，本链路**不再消费**它。
· 工具调用结果**不回环**（契约 §5：一次工具调用结束）。

三条硬约束（都有测试守着）
==========================
· **幂等**：同一 request_id（缺省 uid）只跑一次 —— 发送重试、二次 send、热切换都不会双写；
· **与主回复 save_memory 互斥**：本轮主回复已经写过记忆就跳过（mark_main_reply_wrote）；
· **失败只 warning**：超时 / 坏 JSON / 写库失败都不影响已发出去的回复，也不重试；
· 发送失败（sent_ok=False）根本不会走到这里（挂点在 chat/turn_finish.py）。

共享前缀
========
第 2/4 次必须逐字节一致：Brain 每轮算一次 -> remember_prefix(request_id, text)；
R4 用 pop_prefix(request_id) 取**同一份**（见 llm/preflight.py）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from memory import learn as learn_module
from llm.tool_plan_contract import TENANT_ARG_NAMES

__all__ = [
    "DEFAULT_MAX_CALLS",
    "DEFAULT_MAX_TOKENS",
    "DEFAULT_TIMEOUT",
    "MEMORY_KIND",
    "MEMORY_TOOLS",
    "MemoryCloseDeps",
    "MemoryWorker",
    "build_messages",
    "enabled",
    "main_reply_wrote",
    "mark_main_reply_wrote",
    "peek_prefix",
    "pop_evidence",
    "pop_prefix",
    "remember_evidence",
    "remember_prefix",
    "reset_state",
    "run_memory_close",
    "submit_memory_close",
    "wait_pending",
]

log = logging.getLogger("bot")

#: 记录/用量里的轮次名（契约 09 §9 的 memory_worker = 第 4 次·记忆判断）。
#: ⚠️ 2026-10-30 Lead 定：新链路用 memory_judge；旧的 memory_close 只作历史兼容显示。
MEMORY_KIND = "memory_judge"

#: 第 4 次**阶段白名单**：只有 save_memory（契约 §6）
MEMORY_TOOLS: tuple[str, ...] = ("save_memory",)

#: B2（审计）：第 4 次**只写一条记忆** —— 默认 1 个工具调用（一次工具调用结束，契约 §5）
DEFAULT_MAX_CALLS = 1
# 2026-10-31：R4 偶尔在 300 token 处截断 save_memory 的 JSON 参数，
# 表现为 invalid_args；给工具调用留足 JSON 空间。
DEFAULT_MAX_TOKENS = 800
DEFAULT_TIMEOUT = 8.0
DEFAULT_TEMPERATURE = 0.2
MAX_SEEN = 512
MAX_TOOL_TEXT_CHARS = 2000

#: 阶段指令（**规则正文只有 memory_criteria**，这里只写"你是谁、输出什么"）
MEMORY_SYS = (
    "你是小助手的记忆判断器，不是聊天角色。\n"
    "主回复已经发送成功；你只判断这一轮有没有值得长期记住的信息。\n"
    "有就调用 save_memory；没有就什么都不输出（空输出是合法的）。\n"
    "不要回答用户、不要解释、不要改写回复、不要发消息、不要改配置。\n"
    "判定规则**只有下面这一份记忆标准**（不要自创标准）："
)


# ---------------------------------------------------------------- 配置

def enabled(cfg: Mapping[str, Any] | None = None, *, learn_enabled: bool = True) -> bool:
    """记忆判断总开关：ai.memory_worker = auto（默认）/ on / off。

    auto：**只有主回复不挂工具（main_reply_tools=none）时才需要** ——
    否则主回复自己就会调 save_memory，再跑一遍就是双写（契约 §5 要求互斥）；
    默认 auto 也意味着：不改配置的现网行为一个字节都不变。
    """
    cfg = cfg if isinstance(cfg, Mapping) else {}
    raw = str(cfg.get("memory_worker", "auto") or "auto").strip().lower()
    if raw in ("on", "1", "true", "yes", "always"):
        return True
    if raw in ("off", "0", "false", "no", "never", "disabled"):
        return False
    mode = str(cfg.get("main_reply_tools", "auto") or "auto").strip().lower()
    return bool(learn_enabled) and mode == "none"


# ---------------------------------------------------------------- 幂等 / 互斥 / 共享前缀 / 证据

_SEEN: "OrderedDict[str, float]" = OrderedDict()      # 已经跑过的 request_id
_INFLIGHT: set = set()                               # 正在跑（防并发重复提交）
_TASKS: set = set()                                  # 后台任务强引用
_WROTE: "OrderedDict[str, float]" = OrderedDict()    # 主回复已写记忆的 request_id
_PREFIX: "OrderedDict[str, str]" = OrderedDict()     # request_id -> 共享上下文前缀（R2/R4 同一份）
_EVIDENCE: "OrderedDict[str, str]" = OrderedDict()   # request_id -> 本轮工具结果文本


def _bounded_put(table: "OrderedDict[str, Any]", key: str, value: Any, cap: int = MAX_SEEN) -> None:
    if not key:
        return
    table[key] = value
    table.move_to_end(key)
    while len(table) > cap:
        table.popitem(last=False)


def mark_main_reply_wrote(request_id: str) -> None:
    """主回复已经写过记忆（native save_memory / [记住] 文本协议）-> 第 4 次跳过。"""
    _bounded_put(_WROTE, str(request_id or "").strip(), time.time(), cap=256)


def main_reply_wrote(request_id: str) -> bool:
    return str(request_id or "").strip() in _WROTE


def remember_prefix(request_id: str, text: str) -> None:
    """存下本轮共享上下文前缀（第 2/4 次必须逐字节一致）。"""
    body = str(text or "")
    if body.strip():
        _bounded_put(_PREFIX, str(request_id or "").strip(), body, cap=128)


def peek_prefix(request_id: str) -> str:
    return str(_PREFIX.get(str(request_id or "").strip(), "") or "")


def pop_prefix(request_id: str) -> str:
    return str(_PREFIX.pop(str(request_id or "").strip(), "") or "")


def remember_evidence(request_id: str, text: str) -> None:
    """存下本轮工具结果（R2 执行完的证据文本），作为第 4 次的输入之一。"""
    body = str(text or "")
    if body.strip():
        _bounded_put(_EVIDENCE, str(request_id or "").strip(),
                     body[:MAX_TOOL_TEXT_CHARS], cap=128)


def pop_evidence(request_id: str) -> str:
    return str(_EVIDENCE.pop(str(request_id or "").strip(), "") or "")


def reset_state() -> None:
    """清空进程内状态（测试 / 热重启用；不影响已写进库的记忆）。"""
    _SEEN.clear()
    _INFLIGHT.clear()
    _WROTE.clear()
    _PREFIX.clear()
    _EVIDENCE.clear()
    for task in list(_TASKS):
        if not task.done():
            task.cancel()
    _TASKS.clear()


async def wait_pending(timeout: float = 5.0) -> None:
    """等当前挂着的收尾任务跑完（测试 / 优雅退出用；不阻塞调用方业务）。"""
    tasks = [t for t in list(_TASKS) if not t.done()]
    if tasks:
        await asyncio.wait(tasks, timeout=max(0.1, float(timeout)))


# ---------------------------------------------------------------- 组消息

def _norm(text: Any) -> str:
    return " ".join(str(text or "").split())


def _criteria() -> str:
    """记忆标准（**唯一规则源**）。读失败也不能让第 4 次挂掉。"""
    try:
        return str(learn_module.memory_criteria() or "").strip()
    except Exception as e:                               # noqa: BLE001
        log.warning("读记忆标准失败（用内置兜底）：%s", e)
        return str(getattr(learn_module, "_BUILTIN_CRITERIA", "") or "").strip()


def build_messages(prefix: str, reply: str, tool_text: str = "") -> list[dict]:
    """组第 4 次的 messages：共享前缀在前，阶段材料（工具结果/回复/任务）在尾段。"""
    system = MEMORY_SYS + "\n\n" + (_criteria() or "（记忆标准为空：宁可不记）")
    # B5：前缀**原样**拼（不 strip）；与 R2 用同一份字符串，逐字节一致
    parts = [str(prefix or "")]
    if _norm(tool_text):
        parts += ["【本轮工具结果】", str(tool_text)[:MAX_TOOL_TEXT_CHARS]]
    parts += ["【我的最终回复】", _norm(reply)]
    parts += ["【任务】", "只输出 save_memory 调用或空输出；不写解释、不改回复。"]
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n\n".join([p for p in parts if p])},
    ]


def _tool_calls(resp: Any) -> list:
    try:
        return list(getattr(resp.choices[0].message, "tool_calls", None) or [])
    except Exception:                                    # noqa: BLE001
        return []


def _call_args(tc: Any) -> tuple[dict | None, str]:
    """tool_call.arguments（JSON 字符串）-> dict；坏 JSON/带租户参数 -> (None, 错误码)。"""
    fn = getattr(tc, "function", None)
    raw = getattr(fn, "arguments", "")
    try:
        args = json.loads(raw) if isinstance(raw, (str, bytes)) else dict(raw or {})
    except Exception:                                    # noqa: BLE001
        return None, "invalid_args"
    if not isinstance(args, Mapping):
        return None, "invalid_args"
    for key in args:
        if str(key) in TENANT_ARG_NAMES:
            return None, "scope_denied"
    return dict(args), ""


# ---------------------------------------------------------------- 依赖 / 执行

@dataclass
class MemoryCloseDeps:
    """run_memory_close() 的外部依赖（生产由 bot 注入；测试整体替换）。"""

    chat: Callable[..., Awaitable[Any]]
    store: Any
    prompt_log: Any
    memory_target: Callable[[str], str]
    model: str = ""
    learn: Any = learn_module
    max_calls: int = DEFAULT_MAX_CALLS
    max_tokens: int = DEFAULT_MAX_TOKENS
    timeout: float = DEFAULT_TIMEOUT
    temperature: float = DEFAULT_TEMPERATURE
    logger: logging.Logger = log
    main_reply_wrote_fn: Callable[[str], bool] = field(default=main_reply_wrote)
    record_usage: Callable[..., None] | None = None

    def __post_init__(self) -> None:
        self.max_calls = max(1, min(2, int(self.max_calls or DEFAULT_MAX_CALLS)))
        self.timeout = max(0.5, float(self.timeout or DEFAULT_TIMEOUT))


def _split_resp(result: Any) -> tuple[Any, dict]:
    if isinstance(result, (tuple, list)) and len(result) == 2:
        resp, prov = result
        return resp, (dict(prov) if isinstance(prov, Mapping) else {})
    return result, {}


def _resp_text(resp: Any) -> str:
    try:
        return str(resp.choices[0].message.content or "")
    except Exception:                                    # noqa: BLE001
        return ""


def _usage_dict(resp: Any) -> dict | None:
    usage = getattr(resp, "usage", None) if resp is not None else None
    if usage is None:
        return None
    try:
        return {"prompt": int(getattr(usage, "prompt_tokens", 0) or 0),
                "completion": int(getattr(usage, "completion_tokens", 0) or 0),
                "total": int(getattr(usage, "total_tokens", 0) or 0)}
    except (TypeError, ValueError):
        return None


def _record_outcome(deps: MemoryCloseDeps, *, group_id: str, speaker: str, rid: str,
                    msgs: list[dict], raw: str, resp: Any, prov: Mapping[str, Any],
                    ms: int, summary: dict, events: list[dict]) -> None:
    """写一条 kind=memory_judge 的**结构化结果**记录（含判定结论与工具事件）。

    ⚠️ 这是这一轮**唯一**的记录：Brain._prompt_log_record 对 kind ∈
       {toolplan, memory_judge} 会跳过原始调用行（见 llm/brain.py 的说明），
       所以结论、原始回复、工具事件、用量都必须由这里一次性写全。
    契约 09 §9.8 要求时间线能显示"R4 记忆判断"。
    """
    try:
        deps.prompt_log.record(
            kind=MEMORY_KIND, group=str(group_id or ""), speaker=str(speaker or ""),
            provider=str(prov.get("name") or prov.get("provider") or ""),
            model=str(prov.get("model") or deps.model or ""),
            msgs=list(msgs or []),
            chars=sum(len(str(m.get("content") or "")) for m in (msgs or [])),
            reply=str(raw or "")[:800],
            ok=summary.get("status") in ("ok", "empty"),
            error=("" if summary.get("status") in ("ok", "empty")
                   else str(summary.get("error") or "")[:200]),
            usage=_usage_dict(resp),
            elapsed=round(float(ms) / 1000.0, 2), request_id=str(rid or ""),
            tool_events=list(events or []),
            memory_judge={k: summary.get(k) for k in
                          ("status", "calls", "written", "rejected", "error", "skipped")},
        )
    except Exception as e:                               # noqa: BLE001
        deps.logger.warning("记忆判断记录失败（不影响回复）：%s", e)


def _record_skip(deps: MemoryCloseDeps, *, group_id: str, speaker: str, rid: str,
                 skipped: str) -> None:
    """B3：这轮**没做判断**（空轮 / 主回复已写过记忆）的轻记录。

    不写 msgs、不计用量（省体积）；时间线上能看出"跳过了、为什么"，
    而不是"这一轮没有 R4"（那会被误读成链路断了）。
    """
    try:
        deps.prompt_log.record(
            kind=MEMORY_KIND, group=str(group_id or ""), speaker=str(speaker or ""),
            provider="", model=str(deps.model or ""), msgs=[], chars=0,
            reply="", ok=True, error="", usage=None, elapsed=0.0,
            request_id=str(rid or ""), tool_events=[],
            memory_judge={"status": "skipped", "calls": 0, "written": 0,
                          "rejected": [], "error": "", "skipped": str(skipped)},
        )
    except Exception as e:                               # noqa: BLE001
        deps.logger.debug("记忆判断跳过记录失败（忽略）：%s", e)


def _provider_loop():
    """A8：延迟拿 provider_loop（拿不到就当没有这个信号，绝不抛）。"""
    try:
        from llm import provider_loop as _pl
        return _pl
    except Exception:                                    # noqa: BLE001
        return None


def _record_usage(deps: MemoryCloseDeps, resp: Any, *, prov: Mapping[str, Any],
                  group_id: str, speaker: str, ok: bool, error: str) -> None:
    """本次模型调用的 token 用量（**成功路径只有这里记**；失败由 _chat 自己记）。"""
    if deps.record_usage is None or resp is None:
        return
    try:
        deps.record_usage(resp, MEMORY_KIND, group_id=str(group_id or ""),
                          speaker=str(speaker or ""),
                          model=str(prov.get("model") or ""),
                          provider=str(prov.get("name") or prov.get("provider") or ""),
                          ok=bool(ok), error=str(error or ""))
    except Exception as e:                               # noqa: BLE001
        deps.logger.warning("记忆判断用量记账失败（不影响回复）：%s", e)


async def run_memory_close(*, question: str, reply: str, group_id: str = "",
                           speaker: str = "", uid: str = "", request_id: str = "",
                           evidence: str = "", prefix: str = "",
                           deps: MemoryCloseDeps) -> dict:
    """跑一次第 4 次记忆判断；**永不抛**。

    返回 {"status", "calls", "written", "rejected", "error", "skipped"}；
    status=empty 表示"模型判断这轮不用记"（**合法**，不是失败）。
    记录/用量 kind = memory_judge（第 4 次·记忆判断；旧 memory_close 不再新写）。
    """
    t0 = time.perf_counter()
    rid = str(request_id or uid or "").strip()
    msgs: list[dict] = []
    raw = ""
    resp: Any = None
    prov: dict = {}
    events: list[dict] = []
    summary: dict = {"status": "skipped", "calls": 0, "written": 0,
                     "rejected": [], "error": "", "skipped": ""}
    if not _norm(question) or not _norm(reply):
        summary["skipped"] = "empty_turn"
        _record_skip(deps, group_id=group_id, speaker=speaker, rid=rid, skipped="empty_turn")
        return summary
    if rid and deps.main_reply_wrote_fn(rid):
        deps.logger.info("🧠 记忆判断跳过：主回复本轮已写过记忆（request_id=%s）", rid)
        summary["skipped"] = "main_reply_wrote"
        _record_skip(deps, group_id=group_id, speaker=speaker, rid=rid,
                     skipped="main_reply_wrote")
        return summary
    # B5：与 R2 用**同一份原样前缀**（谁都不 strip）；空 = 真没有前缀（下面告警）
    shared = str(prefix or "") or peek_prefix(rid)
    if not shared.strip():
        # A6：能走到这里说明 R4 开着，但 Brain 没给前缀（配置边界漏了）——
        #     不静默：告警 + 记录里带 skipped 原因，仍然做判断（退化成只有工具结果+回复）
        deps.logger.warning("🧠 记忆判断没有共享前缀（request_id=%s）——"
                            "检查 ai.memory_worker / main_reply_tools 组合", rid)
    _pl = _provider_loop()                               # A8：tools 被剥掉的信号
    if _pl is not None:
        try:
            _pl.reset_tools_stripped()
        except Exception:                                # noqa: BLE001
            _pl = None
    try:
        msgs = build_messages(shared, reply, evidence)
        tools = [deps.learn.save_memory_tool()]          # 阶段白名单：只有 save_memory
        call = deps.chat(
            msgs, temperature=deps.temperature, max_tokens=deps.max_tokens,
            kind=MEMORY_KIND, group_id=str(group_id or ""), speaker=str(speaker or ""),
            tools=tools, tool_choice="auto",
        )
        resp, prov = _split_resp(await asyncio.wait_for(call, timeout=deps.timeout))
        raw = _resp_text(resp)
    except (asyncio.TimeoutError, TimeoutError):
        summary.update({"status": "error", "error": "timeout"})
        deps.logger.warning("🧠 记忆判断超时（%.1fs）-> 本轮不写记忆，回复不受影响", deps.timeout)
    except Exception as exc:                             # noqa: BLE001 - 绝不拖垮回复
        summary.update({"status": "error", "error": "chat_error"})
        deps.logger.warning("🧠 记忆判断失败（本轮不写记忆）：%s", exc)
    else:
        calls = _tool_calls(resp)
        summary["calls"] = len(calls)
        if not calls and _pl is not None and _pl.tools_were_stripped():
            # A8：模型/端点不支持 function calling -> 这次 tools 被剥了，
            #     空输出**不是**"判了不用记"，而是"根本没能力写"。不能静默。
            summary.update({"status": "error", "error": "tools_stripped"})
            deps.logger.warning(
                "🧠 记忆判断拿不到工具调用，且本次调用被剥掉了 tools（%s）——"
                "该模型/端点不支持 function calling，本轮写不了记忆；"
                "请在网页把 aux.memory 换到支持 tools 的模型",
                (_pl.tools_stripped_reason() or "unknown"))
        elif not calls:
            # 空输出 = 合法结果（契约 §8）；不是失败，也没有工具调用
            summary.update({"status": "empty", "error": "empty_output"})
            deps.logger.info("🧠 记忆判断：空输出（合法）-> 本轮不写记忆（%.2fs）",
                             time.perf_counter() - t0)
        else:
            summary["status"] = "ok"
            for tc in calls[:deps.max_calls]:
                fn = getattr(tc, "function", None)
                name = str(getattr(fn, "name", "") or "").strip()
                t_tool = time.perf_counter()
                if name not in MEMORY_TOOLS:
                    deps.logger.info("🧠 第 4 次拒绝非白名单工具：%s", name)
                    summary["rejected"].append({"name": name, "reason": "tool_not_whitelisted"})
                    continue
                args, bad = _call_args(tc)
                if bad:
                    _raw_args = getattr(getattr(tc, "function", None), "arguments", "")
                    deps.logger.info("🧠 save_memory 参数不合法（%s，args=%r）-> 不写",
                                     bad, str(_raw_args)[:300])
                    summary["rejected"].append({"name": name, "reason": bad})
                    continue
                try:
                    result = await deps.learn.execute(
                        deps.store, deps.memory_target(str(group_id or "")), speaker,
                        json.dumps(args, ensure_ascii=False),
                        request_id=rid, model=str(deps.model or ""),
                        source_text=str(question or ""))
                except Exception as e:                   # noqa: BLE001
                    deps.logger.warning("🧠 记忆写入失败（不影响回复）：%s", e)
                    summary["rejected"].append({"name": name, "reason": "write_error"})
                    continue
                action = str((result or {}).get("action") or "")
                title = str((result or {}).get("title") or "")
                ok_call = action in ("added", "updated", "duplicate")
                if action in ("added", "updated"):
                    summary["written"] += 1
                elif not ok_call:
                    summary["rejected"].append({"name": name, "reason": action or "not_written"})
                ms_tool = round((time.perf_counter() - t_tool) * 1000.0, 1)
                events.append({
                    "name": name, "ms": ms_tool, "ok": bool(ok_call),
                    "error": "" if ok_call else str(action or "")[:200],
                    "args_chars": len(json.dumps(args, ensure_ascii=False)),
                    "result_chars": len(str((result or {}).get("message") or "")),
                    "title": title[:40],
                })
                deps.logger.info("🧠 第 4 次 save_memory [%s] %s", action or "?", title[:24])

    ms = int((time.perf_counter() - t0) * 1000)
    _record_outcome(deps, group_id=group_id, speaker=speaker, rid=rid, msgs=msgs, raw=raw,
                    resp=resp, prov=prov, ms=ms, summary=summary, events=events)
    _record_usage(deps, resp, prov=prov, group_id=group_id, speaker=speaker,
                  ok=summary["status"] in ("ok", "empty"),
                  error="" if summary["status"] in ("ok", "empty")
                  else (summary.get("error") or ""))
    deps.logger.info("🧠 记忆判断 %s：工具调用 %d / 写入 %d / 拒收 %d（%dms%s）",
                     summary["status"], summary["calls"], summary["written"],
                     len(summary["rejected"]), ms,
                     ("，" + summary["error"]) if summary.get("error") else "")
    return summary


# ---------------------------------------------------------------- 调度（幂等 + 非阻塞）

def submit_memory_close(*, question: str, reply: str, group_id: str = "", speaker: str = "",
                        uid: str = "", request_id: str = "", evidence: str = "",
                        deps: MemoryCloseDeps) -> Any:
    """把这一轮交给后台做第 4 次判断；**立刻返回**（不阻塞发送链路）。

    同一 request_id（缺省 uid）只跑一次：已经在跑 / 已经跑过 -> 直接跳过。
    没有事件循环 -> 不跑，返回 None。
    """
    key = str(request_id or uid or "").strip()
    if not key:
        deps.logger.debug("🧠 记忆判断跳过：没有 request_id/uid（无法幂等）")
        return None
    if key in _SEEN or key in _INFLIGHT:
        deps.logger.debug("🧠 记忆判断跳过：%s 已经跑过/正在跑（幂等）", key)
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        deps.logger.debug("🧠 记忆判断跳过：没有事件循环")
        return None
    _INFLIGHT.add(key)
    # 共享前缀/工具结果**先取出**（任务里再取可能已被同 request 的其它路径 pop）
    prefix = pop_prefix(key)
    evidence = evidence or pop_evidence(key)

    async def _runner() -> None:
        try:
            await run_memory_close(question=question, reply=reply, group_id=group_id,
                                   speaker=speaker, uid=uid, request_id=request_id,
                                   evidence=evidence, prefix=prefix, deps=deps)
        except Exception as e:                           # noqa: BLE001 - 最后一道保险丝
            deps.logger.warning("🧠 记忆判断任务异常（不影响回复）：%s", e)
        finally:
            _INFLIGHT.discard(key)
            _bounded_put(_SEEN, key, time.time())

    task = loop.create_task(_runner())
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return task


# ---------------------------------------------------------------- bot 侧薄壳

class MemoryWorker:
    """面向 bot 的入口：每次 submit **现取** brain/store/cfg（热切换后仍然正确）。

    ⚠️ submit 只建后台任务、立刻返回；任何异常都只 warning —— 记忆永远不能影响发送。
    """

    def __init__(self, *, get_brain: Callable[[], Any], get_store: Callable[[], Any],
                 get_cfg: Callable[[], Mapping[str, Any]], prompt_log: Any,
                 logger: logging.Logger = log):
        self._get_brain = get_brain
        self._get_store = get_store
        self._get_cfg = get_cfg
        self._prompt_log = prompt_log
        self.logger = logger

    def submit(self, *, group_id: str = "", speaker: str = "", question: str = "",
               reply: str = "", uid: str = "", request_id: str = "",
               account_id: str = "") -> Any:
        try:
            brain = self._get_brain()
            if brain is None:
                return None
            cfg = self._get_cfg() or {}
            if not enabled(cfg, learn_enabled=bool(getattr(brain, "learn_enabled", True))):
                return None
            rid = str(request_id or "").strip()
            aux_chat = getattr(brain, "_aux_chat", None)
            # 优先读 _aux_choice("memory") 的解析结果；旧 fake/未实现时才退回模型名。
            # （历史坑：Brain.__init__ 曾把字符串 _aux_model 遮蔽同名方法，现已改名
            #   _aux_model_name；这里仍不直接调方法，避免依赖过窄。）
            aux_model = ""
            try:
                choice = getattr(brain, "_aux_choice", None)
                if callable(choice):
                    aux_model = str((choice("memory") or {}).get("model") or "")
            except Exception:                                # noqa: BLE001
                aux_model = ""
            if not aux_model:
                aux_model = str(getattr(brain, "model", "") or "")
            deps = MemoryCloseDeps(
                chat=(lambda msgs, **kw: aux_chat("memory", msgs, **kw))
                if aux_chat else brain._chat,
                store=self._get_store(),
                prompt_log=self._prompt_log,
                memory_target=brain._memory_target,
                model=aux_model,
                record_usage=getattr(brain, "_record_usage", None),
                logger=self.logger,
            )
            return submit_memory_close(
                question=question, reply=reply, group_id=group_id, speaker=speaker,
                uid=uid, request_id=rid, deps=deps)
        except Exception as e:                           # noqa: BLE001
            self.logger.warning("🧠 记忆判断提交失败（不影响回复）：%s", e)
            return None
