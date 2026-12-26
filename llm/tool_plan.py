# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from llm.tool_plan_contract import (
    MAX_CALLS,
    PLAN_STATUS_EMPTY,
    PLAN_STATUS_INVALID,
    TENANT_ARG_NAMES,
    ToolDescriptor,
    ToolPlan,
    build_tool_plan_messages,
    build_tool_plan_prompt,
    normalize_catalog,
    parse_tool_plan,
)
from prompts import prompt_files, prompt_log

__all__ = [
    "DEFAULT_MAX_CALLS",
    "DEFAULT_MAX_TOKENS",
    "DEFAULT_PLAN_TOOLS",
    "DEFAULT_RECENT_CHARS",
    "DEFAULT_RECENT_MSGS",
    "DEFAULT_TIMEOUT",
    "ERR_EMPTY_OUTPUT",
    "ERR_NO_CATALOG",
    "ERR_NO_QUESTION",
    "ERR_PLANNER_ERROR",
    "ERR_TIMEOUT",
    "MODE_EXECUTE",
    "MODE_OFF",
    "MODE_SHADOW",
    "MODES",
    "PLAN_KIND",
    "PreflightContext",
    "ToolPlanConfig",
    "ToolPlanDeps",
    "build_plan_messages",
    "live_catalog",
    "stage_tail",
    "tool_schemas",
    "normalize_catalog_safe",
    "plan_tools",
    "resolve_cfg",
]

log = logging.getLogger("bot")

# ---------------------------------------------------------------- 三态开关

#: 默认 off：**完全保持现有行为**（不调用 planner、不写记录、不改 msgs）
MODE_OFF = "off"
#: 只规划、只记录：不执行工具，主回复 msgs/extra/tools 与 off 逐字相同（契约 §11 阶段 A）
MODE_SHADOW = "shadow"
#: 规划 + 执行白名单只读工具，证据以文本块放在主回复 user 之前（契约 §11 阶段 B）
MODE_EXECUTE = "execute"
MODES: tuple[str, ...] = (MODE_OFF, MODE_SHADOW, MODE_EXECUTE)

#: 记录/用量里的轮次名（与 kbplan / reply / summary 同列，治理 trace 认它）
PLAN_KIND = "toolplan"

#: 方案 A（09 §3）R2 的工具目录 = search + web_search（**阶段白名单**；写操作永不在内）
DEFAULT_PLAN_TOOLS: tuple[str, ...] = ("search", "web_search")

# ---------------------------------------------------------------- 预算（全部有界）

#: 单次规划的等待上限（秒）。

#: 细检索+工具目录全量），deepseek-v4.1-flash 光思考就超过 6 秒，请求被我们自己掐断
#: （记录里 0 入 / 0 出、error_detail=6.0s）。现在与 aux.toolplan 的链超时（40s）对齐。
#: ⚠️ 这是**整轮一次**的上限，不是每家分摊；没有重试，超了就是本轮没有工具。
DEFAULT_TIMEOUT = 40.0
MIN_TIMEOUT, MAX_TIMEOUT = 0.5, 120.0
#: 方案 A（09 §3）给了 search + web_search 两个工具 -> 默认允许 2 个（契约上限也是 2）。
#: ⚠️ 以前默认 1：模型按契约同时调两个工具时整份计划被判 too_many_calls、一个都不执行（审计 A4）。
DEFAULT_MAX_CALLS = 2
#: 最近对话**条数**（契约 §8：6~10 条；不是 20+ 条的全量窗口）
DEFAULT_RECENT_MSGS = 8
MIN_RECENT_MSGS, MAX_RECENT_MSGS = 6, 10
#: 每条历史的字符上限（防 planner 的 prompt 比主回复还长）
DEFAULT_RECENT_CHARS = 200
#: planner 输出的正文很短（就一个 JSON），但推理模型会先思考 -> 400 够它想完
#: 输出上限。0 = **不传 max_tokens** —— 由模型自己决定（= 它的最大输出额度）。
#: 2026-11-07（用户定）：原来写死 400，推理型模型思维链就能吃光，输出被截断 -> 计划解析失败。
#: 这是上限不是花费；模型写完就停，多给不会多花钱。
DEFAULT_MAX_TOKENS = 0
DEFAULT_TEMPERATURE = 0.2

#: 稳定短错误码（日志/记录/测试都认它，不给人看）
ERR_TIMEOUT = "timeout"
ERR_PLANNER_ERROR = "planner_error"
ERR_NO_CATALOG = "no_catalog"
#: 方案 A：第 2/4 次**输出空是合法结果**（不是失败）—— 稳定短码照样记
ERR_EMPTY_OUTPUT = "empty_output"
ERR_NO_QUESTION = "no_question"

#: 历史里各角色给模型看的名字（planner 不是聊天角色，用"对方/小助手"更好读）
_ROLE_LABELS = {"user": "对方", "assistant": "小助手", "system": "系统"}


# ---------------------------------------------------------------- 配置

def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def _clamp_float(value: Any, default: float, low: float, high: float) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    if f != f:                                   # NaN
        return default
    return max(low, min(high, f))


@dataclass(frozen=True)
class ToolPlanConfig:
    """工具规划开关 + 预算（全部夹紧到安全区间，配置写错不会放大成本）。"""

    mode: str = MODE_OFF
    timeout: float = DEFAULT_TIMEOUT
    max_calls: int = DEFAULT_MAX_CALLS
    recent_msgs: int = DEFAULT_RECENT_MSGS
    recent_chars: int = DEFAULT_RECENT_CHARS

    @property
    def enabled(self) -> bool:
        return self.mode in (MODE_SHADOW, MODE_EXECUTE)

    @property
    def executes(self) -> bool:
        return self.mode == MODE_EXECUTE

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "timeout": float(self.timeout),
            "max_calls": int(self.max_calls),
            "recent_msgs": int(self.recent_msgs),
            "recent_chars": int(self.recent_chars),
        }


def with_timeout(config: ToolPlanConfig, timeout: float) -> ToolPlanConfig:
    """复制一份配置、只换 timeout（夹在 MIN/MAX 之间，<=0 = 原样返回）。

    2026-11-08：外层等待上限要跟着「用户配的 aux.toolplan 时长」走，而这个值每轮都可能变
    （网页改完下一轮生效），所以不能只在 Brain 初始化时算一次 —— 调用点每轮现算再复制。
    """
    try:
        t = float(timeout or 0)
    except (TypeError, ValueError):
        return config
    if t <= 0:
        return config
    return replace(config, timeout=_clamp_float(t, config.timeout, MIN_TIMEOUT, MAX_TIMEOUT))


def resolve_cfg(cfg: Mapping[str, Any] | None = None) -> ToolPlanConfig:
    """从 ai 段配置解析三态开关；**默认 off**，坏值也按 off（fail-closed）。

    两种写法都认（不要求改 config.yaml）：
        ai.tool_plan: shadow
        ai.tool_plan: {mode: shadow, timeout: 6, max_calls: 1, recent_msgs: 8}
    其它 ai.tool_plan_* 平铺键作为兜底（dict 形式优先）。
    """
    cfg = cfg if isinstance(cfg, Mapping) else {}
    raw = cfg.get("tool_plan", MODE_OFF)
    extra: Mapping[str, Any] = {}
    if isinstance(raw, Mapping):
        extra = raw
        mode = str(extra.get("mode", MODE_OFF) or MODE_OFF).strip().lower()
    else:
        mode = str(raw if raw is not None else MODE_OFF).strip().lower()
    if mode not in MODES:
        log.warning("🧭 工具规划开关 ai.tool_plan=%r 不认识（只认 %s）-> 按 off",
                    raw, "/".join(MODES))
        mode = MODE_OFF

    def pick(key: str, default: Any) -> Any:
        if key in extra:
            return extra.get(key)
        return cfg.get("tool_plan_" + key, default)

    return ToolPlanConfig(
        mode=mode,
        timeout=_clamp_float(pick("timeout", DEFAULT_TIMEOUT), DEFAULT_TIMEOUT,
                             MIN_TIMEOUT, MAX_TIMEOUT),
        max_calls=_clamp_int(pick("max_calls", DEFAULT_MAX_CALLS), DEFAULT_MAX_CALLS,
                             1, MAX_CALLS),
        recent_msgs=_clamp_int(pick("recent_msgs", DEFAULT_RECENT_MSGS), DEFAULT_RECENT_MSGS,
                               MIN_RECENT_MSGS, MAX_RECENT_MSGS),
        recent_chars=_clamp_int(pick("recent_chars", DEFAULT_RECENT_CHARS),
                                DEFAULT_RECENT_CHARS, 20, 2000),
    )


# ---------------------------------------------------------------- 输入

@dataclass
class PreflightContext:
    """第 2 轮的输入快照（契约 §8：**不复用主回复的完整 system prompt**）。

    调用方（Brain.reply）只做取值，不做裁剪；裁剪规则（6~10 条 / 每条 200 字）
    在 trimmed_history() 里统一，免得每个调用点各裁一套。
    """

    question: str = ""
    history: list = field(default_factory=list)
    summary: str = ""
    queries: list = field(default_factory=list)
    retrieval_status: str = ""
    group_id: str = ""
    speaker: str = ""
    now: str = ""

    def trimmed_history(self, max_msgs: int = DEFAULT_RECENT_MSGS,
                        max_chars: int = DEFAULT_RECENT_CHARS) -> list[dict]:
        """只要最近 max_msgs 条、每条截到 max_chars 字（system 消息先剔掉）。"""
        rows: list[dict] = []
        for item in (self.history or []):
            if not isinstance(item, Mapping):
                continue
            role = str(item.get("role") or "").strip().lower()
            if role == "system":
                continue
            content = " ".join(str(item.get("content") or "").split())
            if not content:
                continue
            rows.append({"role": _ROLE_LABELS.get(role, role or "对方"),
                         "content": content[:max_chars]})
        return rows[-max(1, int(max_msgs)):]


# ---------------------------------------------------------------- 依赖

@dataclass
class ToolPlanDeps:
    """plan_tools() 的全部外部依赖（默认值 = 生产实现，测试可整体替换）。

    chat 的签名与 Brain._chat 一致：chat(msgs, **kw) -> (resp, prov) 或 resp。
    """

    chat: Callable[..., Awaitable[Any]]
    config: ToolPlanConfig = field(default_factory=ToolPlanConfig)
    catalog: Sequence[Any] = ()
    #: None = 现读 prompts.prompt_files.tool_plan_text()（**调用时**取，不绑死导入时的函数对象）
    system_text: Callable[[], str] | None = None
    #: None = 现取 prompts.prompt_log.record（同上：不绑死，测试/运维替换立即生效）
    record: Callable[..., None] | None = None
    record_usage: Callable[..., None] | None = None
    logger: logging.Logger = log
    temperature: float = DEFAULT_TEMPERATURE
    max_tokens: int = DEFAULT_MAX_TOKENS

    def __post_init__(self) -> None:
        self.catalog = normalize_catalog_safe(self.catalog)


def normalize_catalog_safe(catalog: Iterable[Any] | None) -> tuple[ToolDescriptor, ...]:
    """目录归一；**空目录/坏目录都返回 ()**（调用方据此跳过规划，不当异常）。"""
    if not catalog:
        return ()
    try:
        return normalize_catalog(catalog)
    except ValueError as e:
        log.warning("🧭 工具目录不合法 -> 本轮不规划（fail-closed）：%s", e)
        return ()


# ---------------------------------------------------------------- 接线层：工具目录

#: A7：search 现在走 Brain 直连检索（不经注册表）—— 没绑后端也要能出现在目录里
SEARCH_FALLBACK = ToolDescriptor(
    name="search",
    description="细检索不足时，再查一次知识库（本地检索，不联网）",
    parameters={"type": "object",
                "properties": {"query": {"type": "string", "description": "检索词"}},
                "required": ["query"]},
)


def live_catalog(*, names: Sequence[str] | None = None,
                 web_tools: Any = None, registry: Any = None,
                 direct: Sequence[str] = (),
                 logger: logging.Logger = log) -> tuple[ToolDescriptor, ...]:

    wanted = tuple(names or DEFAULT_PLAN_TOOLS)
    direct_set = {str(n) for n in (direct or ())}
    out: list[ToolDescriptor] = []
    for name in wanted:
        desc: ToolDescriptor | None = None
        if name in direct_set:
            # A7：直连工具（search）**不依赖注册表是否绑了后端**
            desc = _descriptor_from_registry(registry, name, logger) or SEARCH_FALLBACK
        elif name == "web_search":
            desc = _descriptor_from_web_tools(web_tools, name, logger)
        else:
            desc = _descriptor_from_registry(registry, name, logger)
        if desc is not None:
            out.append(desc)
    if not out:
        return ()
    try:
        return normalize_catalog(out)
    except ValueError as e:                       # 目录被上游写坏 -> 本轮不规划
        logger.warning("🧭 生成工具目录失败 -> 本轮不规划：%s", e)
        return ()


def _descriptor_from_web_tools(web_tools: Any, name: str, logger: logging.Logger):
    if web_tools is None:
        return None
    try:
        for item in (web_tools.build_tools() or []):
            fn = (item or {}).get("function") or {}
            if str(fn.get("name") or "") != name:
                continue
            _desc = str(fn.get("description") or "")
            # 与主回复共用「联网工具说明」覆盖层：规划器看到的也是网页上那份
            try:
                from llm import registry as _registry
                _desc = _registry.desc_for(name, _desc)
            except Exception:                    # noqa: BLE001
                pass
            return ToolDescriptor(
                name=name,
                description=_desc,
                parameters=copy.deepcopy(fn.get("parameters") or {}),
            )
    except Exception as e:                        # noqa: BLE001
        logger.warning("🧭 取 %s 定义失败（本轮不规划它）：%s", name, e)
    return None


def _descriptor_from_registry(registry: Any, name: str, logger: logging.Logger):
    if registry is None:
        return None
    try:
        if not registry.has_backend(name):
            return None
        spec = registry.DEFAULT_REGISTRY.get(name)
        if spec is None:
            return None
        return ToolDescriptor(
            name=name,
            description=str(getattr(spec, "description", "") or ""),
            parameters=copy.deepcopy(getattr(spec, "parameters", None) or {}),
        )
    except Exception as e:                        # noqa: BLE001
        logger.warning("🧭 取公共工具 %s 定义失败（本轮不规划它）：%s", name, e)
        return None


# ---------------------------------------------------------------- 组消息

def _catalog_line(catalog: Sequence[ToolDescriptor]) -> str:
    """本轮真正可执行的工具清单（**数据行**，不是提示词正文）。"""
    names = [str(tool.name) for tool in catalog]
    shown = "、".join(names) if names else "无"
    return ("【本轮可用工具】" + shown +
            "\n只能从这份清单里选；没列出的工具名一律会被拒绝（写操作永远拒绝）。")


def _public_parameters(parameters: Any) -> dict:
    """工具参数表里**剔除租户参数**（group_id/account_id）：群由执行层注入。"""
    data = copy.deepcopy(dict(parameters or {}))
    props = data.get("properties")
    if isinstance(props, Mapping):
        data["properties"] = {str(k): v for k, v in props.items()
                              if str(k) not in TENANT_ARG_NAMES}
    required = data.get("required")
    if isinstance(required, (list, tuple)):
        data["required"] = [k for k in required if str(k) not in TENANT_ARG_NAMES]
    return data


def tool_schemas(catalog: Sequence[ToolDescriptor]) -> list[dict]:
    """工具目录 -> OpenAI tools 数组（方案 A：R2 用**原生 function calling**）。

    与执行器白名单严格同源：目录里没有的工具，请求里也不会出现。
    """
    out: list[dict] = []
    for tool in catalog:
        out.append({
            "type": "function",
            "function": {
                "name": str(tool.name),
                "description": str(tool.description or ""),
                "parameters": _public_parameters(tool.parameters),
            },
        })
    return out


#: R2 的阶段任务（契约 09 §3 尾段；放在共享前缀之后，稳定的上下文在前）
PLAN_TASK = (
    "工具规划任务：\n"
    "  只判断要不要工具、要哪个工具（最多 2 个）；不回答用户、不写记忆。\n"
    "  需要时**直接调用工具**（search / web_search）；不需要就**不要输出任何内容**"
    "（空输出合法，算“这轮不用工具”）。\n"
    "  如果这一轮没法直接调用工具，也可以只输出 JSON 空计划："
    "{\"need_tools\": false, \"calls\": []}。"
)


def stage_tail(catalog: Sequence[ToolDescriptor], *, task: str = "") -> str:
    """R2 尾段：工具目录（每行一个）+ 阶段任务。"""
    lines = ["工具目录："]
    for tool in catalog:
        first = str(tool.description or "").strip().split("。")[0][:80]
        lines.append("  %-11s —— %s" % (str(tool.name), first))
    lines += ["", str(task or PLAN_TASK)]
    return "\n".join(lines)


def _empty_plan(detail: str = "") -> ToolPlan:
    """空输出 = **合法结果**（契约 09 §8）：不是失败，但要有稳定短码。"""
    return ToolPlan(need_tools=False, calls=[], memory_candidates=[], reason="",
                    status=PLAN_STATUS_EMPTY, error_code=ERR_EMPTY_OUTPUT,
                    error_detail=str(detail or "")[:200])


def _message_tool_calls(resp: Any, *, limit: int | None = None
                       ) -> tuple[list[dict] | None, str, bool]:
    """原生 tool_calls -> ([{"name","args"}], 错误码, 是否被截断)。

    A4：超过上限时**按序保留前 N 个**（不是整份作废）；截断会写进记录。
    """
    try:
        msg = resp.choices[0].message
    except Exception:                                    # noqa: BLE001
        return [], "", False
    calls = getattr(msg, "tool_calls", None)
    if not calls:
        return [], "", False
    cap = MAX_CALLS if limit is None else max(0, int(limit))
    raw_calls = list(calls)
    truncated = len(raw_calls) > cap
    out: list[dict] = []
    for tc in raw_calls[:cap]:
        fn = getattr(tc, "function", None)
        name = str(getattr(fn, "name", "") or "").strip()
        raw = getattr(fn, "arguments", "")
        try:
            args = json.loads(raw) if isinstance(raw, (str, bytes)) else dict(raw or {})
        except Exception:                                # noqa: BLE001
            return None, "invalid_args", truncated
        if not isinstance(args, Mapping):
            return None, "invalid_args", truncated
        out.append({"name": name, "args": dict(args)})
    return out, "", truncated


def _plan_from_tool_calls(calls: Sequence[dict], *, config: ToolPlanConfig,
                          catalog: Sequence[ToolDescriptor]) -> ToolPlan:
    """原生调用 -> 复用 parse_tool_plan 的**全部校验**（白名单/参数/数量/租户参数）。"""
    payload = {"need_tools": True, "calls": list(calls),
               "memory_candidates": [], "reason": ""}
    return parse_tool_plan(json.dumps(payload, ensure_ascii=False),
                           max_calls=config.max_calls,
                           allowed_tools=[tool.name for tool in catalog],
                           catalog=catalog)


def _json_object(raw: Any) -> dict | None:
    """宽松地把模型正文解析成 JSON 对象（容忍围栏/前后说明）；失败 -> None。"""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
    except Exception:                                    # noqa: BLE001
        start = text.find("{")
        if start < 0:
            return None
        try:
            obj, _end = json.JSONDecoder().raw_decode(text[start:])
        except Exception:                                # noqa: BLE001
            return None
    return dict(obj) if isinstance(obj, Mapping) else None


def _plan_from_json(raw: Any, *, config: ToolPlanConfig,
                    catalog: Sequence[ToolDescriptor]) -> tuple[ToolPlan, bool]:
    """JSON 兜底形态 -> ToolPlan；超过上限**按序截断**后再校验（A4）。"""
    obj = _json_object(raw)
    truncated = False
    payload = raw
    if isinstance(obj, dict):
        calls = obj.get("calls")
        if isinstance(calls, list) and len(calls) > config.max_calls:
            truncated = True
            obj = dict(obj)
            obj["calls"] = list(calls)[:config.max_calls]
            payload = json.dumps(obj, ensure_ascii=False)
    plan = parse_tool_plan(
        payload,
        max_calls=config.max_calls,
        allowed_tools=[tool.name for tool in catalog],
        catalog=catalog,
    )
    return plan, truncated


def _system_from_files() -> str:
    """生产唯一提示词源：网页可编辑那份（读失败/空 -> ""，由调用方回落内建兜底）。"""
    try:
        return str(prompt_files.tool_plan_text() or "")
    except Exception as e:                           # noqa: BLE001
        log.warning("🧭 读工具规划提示词失败（用内建兜底）：%s", e)
        return ""


def build_plan_messages(ctx: PreflightContext, *, config: ToolPlanConfig,
                        catalog: Sequence[ToolDescriptor],
                        system: str | None = None,
                        shared_prefix: str = "") -> list[dict]:

    system_text = str(system) if system is not None else _system_from_files()
    if not system_text.strip():
        # 兜底：prompt_files 有出厂基线，正常走不到；真走到也不能发空 system。
        system_text = build_tool_plan_prompt(catalog, max_calls=config.max_calls)
    _q_final = str(ctx.question or "").strip() or "（空）"
    _anchor = ("\n\n【最后确认】当前问题：" + _q_final
               + "\n只围绕这句当前问题决定是否需要工具、query 要查什么；"
                 "最近聊天、摘要和检索结果不能改变当前问题。")
    if str(shared_prefix or "").strip():
        # 方案 A（09 §2/§3）：**共享前缀原样在前**，阶段尾段（工具目录+任务）在后。
        # B5：与 R4 用**同一份原样前缀**（谁都不 strip）——逐字节一致由构造保证，
        #     不依赖"前缀没有首尾空白"这种隐含假设。
        return [
            {"role": "system", "content": system_text},
            {"role": "user", "content": str(shared_prefix) + "\n\n" + stage_tail(catalog) + _anchor},
        ]
    msgs = build_tool_plan_messages(
        ctx.question,
        history=ctx.trimmed_history(config.recent_msgs, config.recent_chars),
        summary=ctx.summary,
        queries=ctx.queries,
        retrieval_status=ctx.retrieval_status,
        catalog=catalog,
        now=ctx.now,
        max_calls=config.max_calls,
        system=system_text,
    )
    if msgs:
        msgs[-1]["content"] = str(msgs[-1].get("content") or "") + "\n\n" + _catalog_line(catalog) + _anchor
    return msgs


# ---------------------------------------------------------------- 记账

def _usage_dict(resp: Any) -> dict | None:
    """resp.usage -> {"prompt","completion","total"}（与 kbplan 记录同形）。"""
    usage = getattr(resp, "usage", None) if resp is not None else None
    if usage is None:
        return None
    try:
        return {
            "prompt": int(getattr(usage, "prompt_tokens", 0) or 0),
            "completion": int(getattr(usage, "completion_tokens", 0) or 0),
            "total": int(getattr(usage, "total_tokens", 0) or 0),
        }
    except (TypeError, ValueError):
        return None


def _split_resp(result: Any) -> tuple[Any, dict]:
    """deps.chat 允许返回 (resp, prov)（与 Brain._chat 一致）或裸 resp。"""
    if isinstance(result, (tuple, list)) and len(result) == 2:
        resp, prov = result
        return resp, (dict(prov) if isinstance(prov, Mapping) else {})
    return result, {}


def _resp_text(resp: Any) -> str:
    try:
        return str(resp.choices[0].message.content or "")
    except Exception:                              # noqa: BLE001
        return ""


def _invalid(code: str, detail: str = "") -> ToolPlan:
    return ToolPlan(need_tools=False, calls=[], memory_candidates=[], reason="",
                    status=PLAN_STATUS_INVALID, error_code=str(code),
                    error_detail=str(detail or "")[:200])


def _record(deps: ToolPlanDeps, *, ctx: PreflightContext, plan: ToolPlan,
            msgs: list[dict], raw: str, resp: Any, prov: Mapping[str, Any],
            ms: int, error: str, truncated: bool = False) -> None:
    """写一条 kind=toolplan 的记录 + 一次用量（失败只 warning，不影响回复）。

    ⚠️ Brain._prompt_log_record 已对 kind=toolplan 跳过原始调用记录；本行是
       唯一一条结构化记录（msgs/原始回复/usage + tool_plan 结论），避免同一 request_id
       在上下文列表出现两行。用量表也只在这里记一次。
    """
    calls = [{"name": str(call.name),
              "args": dict(call.args or {}),
              "args_chars": len(json.dumps(call.args, ensure_ascii=False))}
             for call in (plan.calls or [])]
    record = deps.record or prompt_log.record
    try:
        record(
            kind=PLAN_KIND, group=str(ctx.group_id or ""), speaker=str(ctx.speaker or ""),
            provider=str(prov.get("name") or prov.get("provider") or ""),
            model=str(prov.get("model") or ""),
            msgs=list(msgs or []),
            chars=sum(len(str(m.get("content") or "")) for m in (msgs or [])),
            reply=str(raw or "")[:800],
            # 空输出是**合法结果**（方案 A §8），不能记成失败
            ok=bool(plan.valid and plan.error_code in ("", ERR_EMPTY_OUTPUT)),
            error=str(error or "")[:200],
            usage=_usage_dict(resp),
            elapsed=round(float(ms) / 1000.0, 2),
            # 运维字段单独一层：ToolPlan 的 to_dict() 是**契约**，不往里加记录字段
            tool_plan={
                "mode": deps.config.mode,
                "status": plan.status,
                "error_code": plan.error_code,
                "error_detail": str(plan.error_detail or "")[:200],
                "need_tools": bool(plan.need_tools),
                "calls": calls,
                "memory_candidates": len(plan.memory_candidates or []),
                "reason": str(plan.reason or ""),
                "fence_stripped": bool(plan.fence_stripped),
                "truncated": bool(truncated),      # A4：超限按序截断（记录里留痕）
            },
        )
    except Exception as e:                          # noqa: BLE001
        deps.logger.warning("🧭 toolplan 记录失败（不影响回复）：%s", e)
    # 非超时失败时 Brain._chat 已经记过一条 usage；这里只在拿到响应时记，避免双计。
    if deps.record_usage is None or resp is None:
        return
    try:
        deps.record_usage(resp, PLAN_KIND, group_id=str(ctx.group_id or ""),
                          speaker=str(ctx.speaker or ""),
                          model=str(prov.get("model") or ""),
                          provider=str(prov.get("name") or prov.get("provider") or ""),
                          ok=not error, error=str(error or ""))
    except Exception as e:                          # noqa: BLE001
        deps.logger.warning("🧭 toolplan 用量记账失败（不影响回复）：%s", e)


# ---------------------------------------------------------------- 入口

async def plan_tools(ctx: PreflightContext, *, deps: ToolPlanDeps,
                     shared_prefix: str = "",
                     tools: Sequence[dict] | None = None) -> ToolPlan:
    """跑一次工具规划；**永不抛**。

    方案 A（09 §3）：
      · shared_prefix 非空 -> user 段 = 共享前缀 + 阶段尾段（工具目录/任务）；
      · tools 非空        -> 请求带原生 tools / tool_choice=auto，优先消费 tool_calls；
      · 原生调用为空且正文为空 -> **空输出合法**（status=empty, error_code=empty_output）。
    旧路径（都没传）= 2026-10-29 的 JSON 规划，行为不变。

    返回的 ToolPlan.valid=False（status=invalid）表示"这轮没有工具"：
    调用方既不能据此报错，也不能据此改主回复的 tools（契约 §5.2）。
    """
    if not isinstance(ctx, PreflightContext):
        raise TypeError("plan_tools 需要 PreflightContext，收到 %r" % (type(ctx).__name__,))
    config = deps.config or ToolPlanConfig()
    catalog = tuple(deps.catalog or ())
    t0 = time.perf_counter()
    msgs: list[dict] = []
    raw = ""
    resp: Any = None
    prov: dict = {}
    error = ""
    truncated = False
    try:
        if not catalog:
            return _invalid(ERR_NO_CATALOG, "empty")
        if not " ".join(str(ctx.question or "").split()):
            return _invalid(ERR_NO_QUESTION, "empty")
        system_text = deps.system_text() if deps.system_text is not None else None
        msgs = build_plan_messages(ctx, config=config, catalog=catalog, system=system_text,
                                   shared_prefix=shared_prefix)
        kwargs: dict = {
            "temperature": deps.temperature,
            "kind": PLAN_KIND,
            "group_id": str(ctx.group_id or ""),
            "speaker": str(ctx.speaker or ""),
        }
        _mt = int(deps.max_tokens or 0)
        if _mt > 0:                      # 0 = 不传：让模型用自己最大的输出额度
            kwargs["max_tokens"] = _mt
        if tools:
            # 权限由**请求 tools + 执行器白名单**共同保证（契约 §6），不靠提示词自觉
            kwargs["tools"] = list(tools)
            kwargs["tool_choice"] = "auto"
        resp, prov = _split_resp(await asyncio.wait_for(deps.chat(msgs, **kwargs),
                                                        timeout=config.timeout))
        raw = _resp_text(resp)
        native_calls, bad_args, truncated = _message_tool_calls(
            resp, limit=config.max_calls)          # A4：超限按序保留前 N 个
        if bad_args:
            plan = _invalid("invalid_args", "tool_calls")
            error = "invalid_args"
        elif native_calls:
            plan = _plan_from_tool_calls(native_calls, config=config, catalog=catalog)
            if plan.status == PLAN_STATUS_INVALID:
                error = plan.error_code
        elif raw.strip():
            plan, truncated = _plan_from_json(raw, config=config, catalog=catalog)
        else:
            # 方案 A：输出空 = 合法（这轮不要工具）
            plan = _empty_plan()
            deps.logger.info("🧭 工具规划：空输出（合法）-> 当轮无工具")
        if truncated:
            deps.logger.info("🧭 工具规划：工具调用超过上限 %d -> 按序保留前 %d 个",
                             MAX_CALLS, config.max_calls)
        if plan.status == PLAN_STATUS_EMPTY and not plan.error_code:
            # A5：JSON 空计划（{"need_tools": false, "calls": []}）也给稳定短码
            plan.error_code = ERR_EMPTY_OUTPUT
        if plan.error_code == ERR_EMPTY_OUTPUT:
            pass
        elif plan.status == PLAN_STATUS_INVALID:
            error = plan.error_code
            deps.logger.info("🧭 工具规划无效（当轮无工具）：%s %s",
                             plan.error_code, plan.error_detail)
        else:
            deps.logger.info("🧭 工具规划 status=%s need_tools=%s calls=%s（%.2fs）",
                             plan.status, plan.need_tools, plan.tool_names,
                             (time.perf_counter() - t0))
    except (asyncio.TimeoutError, TimeoutError):
        error = ERR_TIMEOUT
        plan = _invalid(ERR_TIMEOUT, "%.1fs" % float(config.timeout))
        deps.logger.warning("🧭 工具规划超时（%.1fs）-> 当轮无工具，回复照常",
                            float(config.timeout))
    except Exception as exc:                        # noqa: BLE001 - 规划失败绝不能阻塞回复
        error = ERR_PLANNER_ERROR
        plan = _invalid(ERR_PLANNER_ERROR, "%s: %s" % (type(exc).__name__, exc))
        deps.logger.warning("🧭 工具规划失败（当轮无工具）：%s", exc)
    ms = int((time.perf_counter() - t0) * 1000)
    # 空输出是**合法**的：不要把 empty_output 当成 error（否则用量会被记成失败）
    top_error = error or ("" if plan.error_code == ERR_EMPTY_OUTPUT else plan.error_code)
    _record(deps, ctx=ctx, plan=plan, msgs=msgs, raw=raw, resp=resp, prov=prov,
            ms=ms, error=top_error, truncated=truncated)
    return plan
