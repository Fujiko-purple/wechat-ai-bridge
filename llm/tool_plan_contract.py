# -*- coding: utf-8 -*-
"""llm.tool_plan_contract —— 第 2 轮工具规划器的纯契约（不执行任何工具）。

依据 docs/00_契约/09_三段调用方案A.md §4 / §5.2 / §7：
    第 2 轮只判断“要不要工具、要哪些只读工具”，输出固定 JSON；
    工具名白名单 = kb / search / summary / web_search，最多 2 个，禁止写操作；
    memory_candidates 只是候选，第 2 轮不写记忆。

契约硬化（2026-10-29，审计 P1-P6 / P8）：
    · 注入 catalog 同时参与参数校验（P1）；
    · 不接受 group_id / account_id 等租户参数，由执行层注入当前作用域（P2）；
    · 容忍模型输出的 JSON 围栏 / 前后说明文字（P3）；
    · reason / query / memory_candidates 有长度与条数上限（P4-P6）；
    · build_tool_plan_messages 支持 system= 覆盖，生产提示词唯一源可外置（P8）。

边界
====
· 只做四件事：数据结构、工具目录 -> 提示词、固定 JSON -> ToolPlan、契约校验；
· 不调用模型、不发网络、不 import app.tool_registry / llm / memory，不执行工具；
· 本模块没有任何写记忆/写库的函数，memory_candidates 只保留在返回值里；
· 默认不改变生产行为：模块内没有调用点，需由集成方显式接线。

失败语义（fail-closed）
=======================
parse_tool_plan() 对坏输入不抛异常，返回：
    status="invalid"、need_tools=False、calls=[]、error_code=<稳定短码>。
调用方拿不到合法计划时就当“不需要工具”——规划失败不能阻塞主回复，
更不能把不合法的调用偷偷放行。
"""
from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "ALLOWED_TOOLS",
    "CALL_FIELDS",
    "DEFAULT_TOOL_CATALOG",
    "ERR_CALLS_REQUIRED",
    "ERR_INVALID_ARGS",
    "ERR_INVALID_JSON",
    "ERR_INVALID_MEMORY_CANDIDATE",
    "ERR_INVALID_PAYLOAD",
    "ERR_INVALID_SHAPE",
    "ERR_INVALID_TYPE",
    "ERR_MISSING_FIELD",
    "ERR_NEED_TOOLS_FALSE_WITH_CALLS",
    "ERR_SCOPE_DENIED",
    "ERR_TOO_MANY_CALLS",
    "ERR_TOOL_NOT_ALLOWED",
    "ERR_UNKNOWN_FIELD",
    "ERR_WRITE_ACTION_DENIED",
    "MAX_CALLS",
    "MAX_MEMORY_CANDIDATES",
    "MAX_MEMORY_FIELD_CHARS",
    "MAX_QUERY_CHARS",
    "MAX_REASON_CHARS",
    "PLAN_STATUS_EMPTY",
    "PLAN_STATUS_INVALID",
    "PLAN_STATUS_OK",
    "TENANT_ARG_NAMES",
    "TOP_LEVEL_FIELDS",
    "WRITE_TOOL_NAMES",
    "ToolCall",
    "ToolDescriptor",
    "ToolPlan",
    "ToolPlanner",
    "build_tool_plan_messages",
    "build_tool_plan_prompt",
    "normalize_catalog",
    "parse_tool_plan",
    "render_tool_catalog",
]

# ---------------------------------------------------------------- 契约常量

#: 第 2 轮允许的只读工具（白名单；新增必须改 docs/00_契约/08）
ALLOWED_TOOLS: tuple[str, ...] = ("kb", "search", "summary", "web_search")

#: 租户作用域参数：规划器无权选择账号/群，执行层必须用当前 ctx 注入
TENANT_ARG_NAMES: frozenset[str] = frozenset({"group_id", "account_id", "tenant_scope"})

#: 明确禁止的写操作名（save_memory 是第 4 轮 Memory Worker 的职责）
WRITE_TOOL_NAMES: frozenset[str] = frozenset({
    "save_memory",
    "remember",
    "write_memory",
    "delete_memory",
    "send_message",
    "send_reply",
    "update_config",
    "set_config",
    "delete",
    "remove",
})

#: 一次工具计划最多 2 个调用（契约上限，不接受调大）
MAX_CALLS = 2
#: 单个检索 query 的最大字符数（空白归一后截断）
MAX_QUERY_CHARS = 80
#: reason 的最大字符数（截断后进记录，防止 JSONL 膨胀）
MAX_REASON_CHARS = 200
#: memory_candidates 最多保留条数（R4 落地前只作候选）
MAX_MEMORY_CANDIDATES = 3
#: memory candidate 单个字符串字段的最大字符数
MAX_MEMORY_FIELD_CHARS = 200

#: 计划对象的顶层字段（未知字段一律拒绝）
TOP_LEVEL_FIELDS: tuple[str, ...] = ("need_tools", "calls", "memory_candidates", "reason")
#: 单个调用的字段
CALL_FIELDS: tuple[str, ...] = ("name", "args")

#: 计划状态：ok=有调用；empty=合法但不需要工具；invalid=坏计划（fail-closed）
PLAN_STATUS_OK = "ok"
PLAN_STATUS_EMPTY = "empty"
PLAN_STATUS_INVALID = "invalid"

#: 稳定短错误码（日志/监控/测试都认它，不给人看）
ERR_INVALID_PAYLOAD = "invalid_payload"
ERR_INVALID_JSON = "invalid_json"
ERR_INVALID_SHAPE = "invalid_json_shape"
ERR_UNKNOWN_FIELD = "unknown_field"
ERR_MISSING_FIELD = "missing_field"
ERR_INVALID_TYPE = "invalid_type"
ERR_TOOL_NOT_ALLOWED = "tool_not_allowed"
ERR_WRITE_ACTION_DENIED = "write_action_denied"
ERR_TOO_MANY_CALLS = "too_many_calls"
ERR_CALLS_REQUIRED = "calls_required"
ERR_NEED_TOOLS_FALSE_WITH_CALLS = "need_tools_false_with_calls"
ERR_INVALID_ARGS = "invalid_args"
ERR_INVALID_MEMORY_CANDIDATE = "invalid_memory_candidate"
ERR_SCOPE_DENIED = "scope_denied"


# ---------------------------------------------------------------- 数据结构

@dataclass
class ToolCall:
    """一次只读工具调用。

    构造器不做校验（测试/集成方便构造）；真正校验发生在 parse_tool_plan()。
    """

    name: str
    args: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "name": str(self.name),
            "args": copy.deepcopy(dict(self.args or {})),
        }


@dataclass
class ToolPlan:
    """第 2 轮工具规划的完整结果；status 是计划状态，不是模型回复状态。"""

    need_tools: bool = False
    calls: list[ToolCall] = field(default_factory=list)
    memory_candidates: list[dict] = field(default_factory=list)
    reason: str = ""
    status: str = PLAN_STATUS_EMPTY
    error_code: str = ""
    error_detail: str = ""
    #: 输入是否包了 JSON 围栏/前后说明文字（P3；记录层可据此统计模型格式问题）
    fence_stripped: bool = False

    @property
    def valid(self) -> bool:
        """是否是可执行的合法计划（empty 也合法：合法地“不需要工具”）。"""
        return self.status in (PLAN_STATUS_OK, PLAN_STATUS_EMPTY)

    @property
    def has_calls(self) -> bool:
        return bool(self.calls)

    @property
    def tool_names(self) -> list[str]:
        return [str(call.name) for call in self.calls]

    def to_dict(self) -> dict:
        return {
            "need_tools": bool(self.need_tools),
            "calls": [call.to_dict() for call in self.calls],
            "memory_candidates": copy.deepcopy(self.memory_candidates),
            "reason": str(self.reason),
            "status": str(self.status),
            "error_code": str(self.error_code),
            "error_detail": str(self.error_detail),
            "fence_stripped": bool(self.fence_stripped),
        }


@dataclass(frozen=True)
class ToolDescriptor:
    """工具目录的一项；parameters 用 JSON-schema 子集描述参数。"""

    name: str
    description: str
    parameters: dict = field(default_factory=dict)


def _query_parameters(max_top_k: int) -> dict:
    # 注意：这里**不提供 group_id**。租户作用域由执行层用当前 ctx 注入，
    # 模型（以及被注入的 catalog）无权选择别的群/账号（P2）。
    return {
        "type": "object",
        "properties": {
            "query": {"type": "string", "min_length": 1, "description": "检索关键词/问题"},
            "top_k": {
                "type": "integer", "minimum": 1, "maximum": int(max_top_k),
                "description": "最多返回几条",
            },
        },
        "required": ["query"],
    }


def _summary_parameters() -> dict:
    # summary 不需要参数；group_id 由执行层注入（P2）
    return {"type": "object", "properties": {}, "required": []}


#: 默认工具目录（与 app/tool_registry 的只读能力同名同参数；本模块不 import 它）
DEFAULT_TOOL_CATALOG: tuple[ToolDescriptor, ...] = (
    ToolDescriptor(
        name="kb",
        description="知识查询：按问题检索知识库条目（人物、设定、赛事资料等）。",
        parameters=_query_parameters(50),
    ),
    ToolDescriptor(
        name="search",
        description="检索群聊记忆：按关键词找相关聊天记录/条目。",
        parameters=_query_parameters(50),
    ),
    ToolDescriptor(
        name="summary",
        description="读取群聊滚动摘要（某个群被压缩后的早期对话备忘）。",
        parameters=_summary_parameters(),
    ),
    ToolDescriptor(
        name="web_search",
        description="联网搜索：查模型知识里没有的、时效性强的信息（新闻、比分、天气等）。",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "min_length": 1, "description": "搜索关键词"},
            },
            "required": ["query"],
        },
    ),
)


# ---------------------------------------------------------------- 工具目录 / 提示词

def _sanitize_parameters(parameters: Mapping[str, Any] | None) -> dict:
    """从注入目录里剔除租户参数（P2）：提示词/目录都不该展示 group_id/account_id。

    接线层从 app.tool_registry 生成目录时，registry 的 schema 仍带 group_id；
    这里统一剔除，保证"目录展示"与"解析拒绝"口径一致。
    """
    data = copy.deepcopy(dict(parameters or {}))
    properties = data.get("properties")
    if isinstance(properties, Mapping):
        data["properties"] = {
            key: value for key, value in properties.items()
            if key not in TENANT_ARG_NAMES
        }
    required = data.get("required")
    if isinstance(required, (list, tuple)):
        data["required"] = [key for key in required if key not in TENANT_ARG_NAMES]
    return data


def normalize_catalog(catalog: Iterable[ToolDescriptor | Mapping] | None = None) -> tuple[ToolDescriptor, ...]:
    """校验并冻结工具目录；None = 默认目录。

    目录只能包含 ALLOWED_TOOLS 里的只读工具；出现写操作/未授权/重名 -> ValueError
    （这是集成方接线错误，属于编程错误，不是模型输出错误）。
    """
    if catalog is None:
        return DEFAULT_TOOL_CATALOG
    out: list[ToolDescriptor] = []
    seen: set[str] = set()
    for idx, item in enumerate(catalog):
        if isinstance(item, ToolDescriptor):
            desc = ToolDescriptor(
                name=item.name,
                description=str(item.description or ""),
                parameters=_sanitize_parameters(item.parameters),
            )
        elif isinstance(item, Mapping):
            name = str(item.get("name") or "").strip()
            desc = ToolDescriptor(
                name=name,
                description=str(item.get("description") or ""),
                parameters=_sanitize_parameters(item.get("parameters")),
            )
        else:
            raise ValueError(f"工具目录第 {idx} 项必须是 ToolDescriptor 或 dict")
        if not desc.name:
            raise ValueError(f"工具目录第 {idx} 项缺少 name")
        if desc.name.lower() in WRITE_TOOL_NAMES:
            raise ValueError(f"工具目录不能包含写操作：{desc.name}")
        if desc.name not in ALLOWED_TOOLS:
            raise ValueError(f"工具目录包含未授权工具：{desc.name}")
        if desc.name in seen:
            raise ValueError(f"工具目录重名：{desc.name}")
        seen.add(desc.name)
        out.append(desc)
    if not out:
        raise ValueError("工具目录为空")
    return tuple(out)


def _format_arg_schema(parameters: Mapping[str, Any]) -> str:
    props = parameters.get("properties") or {}
    required = set(parameters.get("required") or ())
    if not props:
        return "无参数"
    bits: list[str] = []
    for key, spec in props.items():
        spec = spec or {}
        typ = str(spec.get("type") or "any")
        extra = ""
        if "enum" in spec:
            extra = "=" + "/".join(str(x) for x in spec.get("enum") or ())
        elif typ in ("integer", "number") and ("minimum" in spec or "maximum" in spec):
            extra = "[%s~%s]" % (spec.get("minimum", ""), spec.get("maximum", ""))
        flag = "必填" if key in required else "可选"
        bits.append(f"{key}:{typ}{extra}({flag})")
    return "，".join(bits)


def render_tool_catalog(catalog: Iterable[ToolDescriptor | Mapping] | None = None) -> str:
    """把工具目录渲染成提示词里的几行纯文本。"""
    tools = normalize_catalog(catalog)
    return "\n".join(
        f"- {tool.name}：{tool.description}（参数：{_format_arg_schema(tool.parameters)}）"
        for tool in tools
    )


def build_tool_plan_prompt(
    catalog: Iterable[ToolDescriptor | Mapping] | None = None,
    *,
    max_calls: int = MAX_CALLS,
) -> str:
    """生成第 2 轮工具规划器 system prompt（纯字符串，不发请求）。

    catalog 可注入；默认 DEFAULT_TOOL_CATALOG。提示词只包含规划所需的
    工具目录 + 固定 JSON 契约，不包含完整人设/写作要求。

    生产接线建议把 prompt_files.tool_plan_text() 作为 system 传进来，
    本函数的内建文案只作兜底（P8）。
    """
    tools = normalize_catalog(catalog)
    limit = _normalize_limit(max_calls)
    lines = [
        "你是小助手的工具规划器，不是聊天角色。",
        "你只判断当前问题是否需要工具，以及需要哪些工具。",
        "不要回答用户，不要写故事，不要解释。",
        "",
        "规则：",
        "- 普通闲聊、情绪、写作、继续编故事：need_tools=false",
        "- 只有需要查知识库、群聊记忆、摘要、实时信息时才调用",
        f"- 最多 {limit} 个只读工具",
        "- 不允许写操作：save_memory、发送、删除、改配置都不行",
        "- memory_candidates 只记录候选，不执行写入；第 2 轮不写记忆",
        "- 不确定时 need_tools=false",
        "- 只输出 JSON",
        "",
        "可用工具（只读）：",
        render_tool_catalog(tools),
        "",
        "输出格式（只输出一个 JSON 对象，不要 markdown 围栏、不要多余的字）：",
        '{"need_tools": true, "calls": [{"name": "kb", "args": {"query": "...", "top_k": 5}}], '
        '"memory_candidates": [], "reason": "..."}',
        "",
        "字段约束：",
        "- need_tools：bool，必填",
        f"- calls：数组；need_tools=true 时必填，1~{limit} 个；每项只允许 name / args 两个字段",
        "- name：string，必须来自上面的工具目录",
        "- args：JSON 对象，必须符合该工具的参数表",
        f"- query：string，≤{MAX_QUERY_CHARS} 字；多余空白会被归一",
        "- 不要传 group_id / account_id：当前群/账号由执行层注入",
        f"- memory_candidates：数组，可省略；最多 {MAX_MEMORY_CANDIDATES} 条，每条字段 ≤{MAX_MEMORY_FIELD_CHARS} 字，只保留不写库",
        f"- reason：string，可省略；≤{MAX_REASON_CHARS} 字",
        "- need_tools=false 时 calls 必须为空数组或省略",
        "- 出现未列出的字段会被拒绝；参数不合法会被拒绝",
    ]
    return "\n".join(lines)


def _render_history(history: Iterable | None) -> list[str]:
    if not history:
        return []
    lines: list[str] = []
    for item in history:
        role = ""
        content = ""
        if isinstance(item, Mapping):
            role = str(item.get("role") or item.get("speaker") or item.get("name") or "")
            content = str(item.get("content") or item.get("text") or "")
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            role = str(item[0])
            content = str(item[1])
        else:
            content = str(item)
        line = (f"{role}：{content}" if role else content).strip()
        if line:
            lines.append(line)
    return lines


def build_tool_plan_messages(
    question: str,
    *,
    history: Iterable | None = None,
    summary: str = "",
    queries: Iterable | None = None,
    retrieval_status: str = "",
    catalog: Iterable[ToolDescriptor | Mapping] | None = None,
    now: str = "",
    max_calls: int = MAX_CALLS,
    system: str | None = None,
) -> list[dict]:
    """组装一次工具规划的 messages；只做字符串拼接，不发模型。

    输入口径按 08 §8：当前问题 + 最近 6~10 轮 + 摘要 + 第 1 轮 queries +
    检索状态 + 工具目录 + 时间；不复用主回复的完整 system prompt。

    system=None 时用内建兜底提示词；传入 prompt_files.tool_plan_text()
    即覆盖为生产唯一源（P8）。自定义 system 需自带工具目录/输出契约，
    需要目录文本时可复用 render_tool_catalog()。user 消息仍由本函数拼装，
    避免上下文口径漂移。
    """
    system_text = str(system) if system is not None else build_tool_plan_prompt(catalog, max_calls=max_calls)
    parts = [f"【当前问题】{str(question or '')}"]
    if str(summary or "").strip():
        parts.append(f"【摘要】{summary}")
    hist_lines = _render_history(history)
    if hist_lines:
        parts.append("【最近对话】\n" + "\n".join(hist_lines))
    if queries:
        parts.append("【第 1 轮检索 queries】" + json.dumps([str(q) for q in queries], ensure_ascii=False))
    if str(retrieval_status or "").strip():
        parts.append("【检索执行状态】" + str(retrieval_status))
    if str(now or "").strip():
        parts.append(f"【时间】{now}")
    return [
        {"role": "system", "content": system_text},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


# ---------------------------------------------------------------- 解析 / 校验

class _PlanError(Exception):
    """内部校验异常；parse_tool_plan 会把它翻成 fail-closed 的 ToolPlan。"""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}:{detail}")
        self.code = str(code)
        self.detail = str(detail or "")


def _normalize_limit(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_CALLS:
        raise ValueError(f"max_calls 必须是 1~{MAX_CALLS} 的整数")
    return int(value)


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
        return isinstance(value, Mapping)
    if typ == "null":
        return value is None
    return True


def _is_json_value(value: Any) -> bool:
    """递归确认值只由 JSON 原生类型组成（可安全 deepcopy/落日志）。"""
    if value is None or isinstance(value, (str, bool, int, float)):
        return True
    if isinstance(value, list):
        return all(_is_json_value(item) for item in value)
    if isinstance(value, Mapping):
        return all(isinstance(key, str) and _is_json_value(item) for key, item in value.items())
    return False


def _truncate_json_strings(value: Any, limit: int) -> Any:
    """递归截断 JSON 值里的字符串（memory candidate 字段上限，P5）。"""
    if isinstance(value, str):
        return value[:limit]
    if isinstance(value, list):
        return [_truncate_json_strings(item, limit) for item in value]
    if isinstance(value, Mapping):
        return {key: _truncate_json_strings(item, limit) for key, item in value.items()}
    return copy.deepcopy(value)


def _check_value(tool: str, key: str, value: Any, schema: Mapping[str, Any]) -> None:
    typ = str(schema.get("type") or "")
    if typ and not _type_ok(value, typ):
        raise _PlanError(ERR_INVALID_ARGS, f"{tool}.{key}:expected_{typ}")
    if typ == "string":
        min_length = schema.get("min_length")
        if min_length is not None and len(str(value).strip()) < int(min_length):
            raise _PlanError(ERR_INVALID_ARGS, f"{tool}.{key}:too_short")
    if typ in ("integer", "number"):
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if minimum is not None and value < minimum:
            raise _PlanError(ERR_INVALID_ARGS, f"{tool}.{key}:below_minimum")
        if maximum is not None and value > maximum:
            raise _PlanError(ERR_INVALID_ARGS, f"{tool}.{key}:above_maximum")
    enum = schema.get("enum")
    if enum is not None and value not in enum:
        raise _PlanError(ERR_INVALID_ARGS, f"{tool}.{key}:not_in_enum")


def _validate_args(name: str, args: Mapping[str, Any], descriptor: ToolDescriptor | None) -> None:
    if not _is_json_value(args):
        raise _PlanError(ERR_INVALID_ARGS, f"{name}.args:not_json")
    # P2：租户作用域由执行层注入，规划器不接受模型选择 group/account
    for key in args:
        if key in TENANT_ARG_NAMES:
            raise _PlanError(ERR_SCOPE_DENIED, f"{name}.{key}:tenant_scope_forbidden")
    if descriptor is None:
        # 允许注入的测试/未来工具没有目录 schema：只要求 args 是 JSON 对象
        return
    properties = descriptor.parameters.get("properties") or {}
    required = tuple(descriptor.parameters.get("required") or ())
    for key in args:
        if key not in properties:
            raise _PlanError(ERR_INVALID_ARGS, f"{name}.{key}:unknown_arg")
    for key in required:
        if key not in args:
            raise _PlanError(ERR_INVALID_ARGS, f"{name}.{key}:missing_arg")
    for key, value in args.items():
        _check_value(name, key, value, properties.get(key) or {})


def _catalog_by_name(catalog: Iterable[ToolDescriptor | Mapping] | None = None) -> dict[str, ToolDescriptor]:
    """注入的 catalog 也参与参数校验（P1）；None = 默认目录。"""
    return {tool.name: tool for tool in normalize_catalog(catalog)}


def _normalize_query(value: Any) -> str:
    """query 清洗（P6）：空白归一、标点转空格、截到 MAX_QUERY_CHARS。"""
    text = re.sub(r"[，,、；;]+", " ", str(value or ""))
    return " ".join(text.split())[:MAX_QUERY_CHARS]


def _normalize_args(name: str, args: Mapping[str, Any]) -> dict:
    out = copy.deepcopy(dict(args))
    if isinstance(out.get("query"), str):
        out["query"] = _normalize_query(out["query"])
    return out


def _dedupe_calls(calls: list[ToolCall]) -> list[ToolCall]:
    """同名同参（清洗后）只保留第一条，避免浪费最多 2 个名额。"""
    seen: set[tuple[str, str]] = set()
    out: list[ToolCall] = []
    for call in calls:
        key = (call.name, json.dumps(call.args, sort_keys=True, ensure_ascii=False))
        if key in seen:
            continue
        seen.add(key)
        out.append(call)
    return out


def _validate_call(raw: Any, idx: int, allowed: tuple[str, ...],
                   by_name: Mapping[str, ToolDescriptor]) -> ToolCall:
    where = f"calls[{idx}]"
    if not isinstance(raw, Mapping):
        raise _PlanError(ERR_INVALID_TYPE, where)
    unknown = [str(key) for key in raw if key not in CALL_FIELDS]
    if unknown:
        raise _PlanError(ERR_UNKNOWN_FIELD, f"{where}.{unknown[0]}")
    if "name" not in raw:
        raise _PlanError(ERR_MISSING_FIELD, f"{where}.name")
    name = raw.get("name")
    if not isinstance(name, str):
        raise _PlanError(ERR_INVALID_TYPE, f"{where}.name")
    name = name.strip()
    if not name:
        raise _PlanError(ERR_MISSING_FIELD, f"{where}.name")
    if name.lower() in WRITE_TOOL_NAMES:
        raise _PlanError(ERR_WRITE_ACTION_DENIED, name)
    if name not in allowed:
        raise _PlanError(ERR_TOOL_NOT_ALLOWED, name)
    if "args" not in raw:
        raise _PlanError(ERR_MISSING_FIELD, f"{where}.args")
    args = raw.get("args")
    if not isinstance(args, Mapping):
        raise _PlanError(ERR_INVALID_ARGS, f"{where}.args:not_object")
    args = dict(args)
    _validate_args(name, args, by_name.get(name))
    normalized = _normalize_args(name, args)
    if "query" in normalized and not str(normalized["query"]).strip():
        # 标点/空白清洗后为空 -> 不是检索式（P6）
        raise _PlanError(ERR_INVALID_ARGS, f"{name}.query:too_short")
    return ToolCall(name=name, args=normalized)


def _validate_memory_candidates(raw: Any) -> list[dict]:
    """候选只保留前 MAX_MEMORY_CANDIDATES 条，字符串字段截到 200 字（P5）。

    R4 落地前这里只负责“有界候选”；本模块仍然没有任何写记忆函数。
    """
    if not isinstance(raw, list):
        raise _PlanError(ERR_INVALID_TYPE, "memory_candidates")
    out: list[dict] = []
    for idx, item in enumerate(raw[:MAX_MEMORY_CANDIDATES]):
        where = f"memory_candidates[{idx}]"
        if not isinstance(item, Mapping):
            raise _PlanError(ERR_INVALID_MEMORY_CANDIDATE, where)
        candidate = dict(item)
        if not _is_json_value(candidate):
            raise _PlanError(ERR_INVALID_MEMORY_CANDIDATE, f"{where}:not_json")
        if not any(isinstance(value, str) and value.strip() for value in candidate.values()):
            raise _PlanError(ERR_INVALID_MEMORY_CANDIDATE, f"{where}:no_text")
        out.append(_truncate_json_strings(candidate, MAX_MEMORY_FIELD_CHARS))
    return out


def _coerce_payload(payload: Any) -> tuple[dict, bool]:
    """-> (对象, 是否剥过围栏/前后说明文字)。

    先按严格 JSON 解析；失败才退回 kb_plan 同款容错：
    找第一个 { 后 raw_decode，因此 JSON 围栏和前后解释文字都能解析（P3）。
    """
    if isinstance(payload, Mapping):
        return dict(payload), False
    if isinstance(payload, (bytes, bytearray)):
        try:
            payload = bytes(payload).decode("utf-8")
        except UnicodeDecodeError:
            raise _PlanError(ERR_INVALID_PAYLOAD, "bytes_not_utf8") from None
    if not isinstance(payload, str):
        raise _PlanError(ERR_INVALID_PAYLOAD, type(payload).__name__)
    text = payload.strip()
    if not text:
        raise _PlanError(ERR_INVALID_JSON, "empty")
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        if start < 0:
            raise _PlanError(ERR_INVALID_JSON, "no_object") from None
        try:
            obj, end = json.JSONDecoder().raw_decode(text[start:])
        except ValueError:
            raise _PlanError(ERR_INVALID_JSON, f"offset {start}") from None
        if not isinstance(obj, Mapping):
            raise _PlanError(ERR_INVALID_SHAPE, type(obj).__name__)
        consumed = start + end
        fence_stripped = bool(text[:start].strip() or text[consumed:].strip())
        return dict(obj), fence_stripped
    if not isinstance(obj, Mapping):
        raise _PlanError(ERR_INVALID_SHAPE, type(obj).__name__)
    return dict(obj), False


def _validate_plan(
    obj: Mapping[str, Any],
    *,
    limit: int,
    allowed: tuple[str, ...],
    by_name: Mapping[str, ToolDescriptor],
    fence_stripped: bool = False,
) -> ToolPlan:
    unknown = [str(key) for key in obj if key not in TOP_LEVEL_FIELDS]
    if unknown:
        raise _PlanError(ERR_UNKNOWN_FIELD, unknown[0])
    if "need_tools" not in obj:
        raise _PlanError(ERR_MISSING_FIELD, "need_tools")
    need_tools = obj.get("need_tools")
    if not isinstance(need_tools, bool):
        raise _PlanError(ERR_INVALID_TYPE, "need_tools")
    calls_raw = obj.get("calls", [])
    if not isinstance(calls_raw, list):
        raise _PlanError(ERR_INVALID_TYPE, "calls")
    if not need_tools and calls_raw:
        raise _PlanError(ERR_NEED_TOOLS_FALSE_WITH_CALLS, "calls")
    if need_tools and not calls_raw:
        raise _PlanError(ERR_CALLS_REQUIRED, "calls")
    if len(calls_raw) > limit:
        raise _PlanError(ERR_TOO_MANY_CALLS, f"{len(calls_raw)}>{limit}")
    calls = [
        _validate_call(raw, idx, allowed, by_name)
        for idx, raw in enumerate(calls_raw)
    ]
    calls = _dedupe_calls(calls)
    candidates = _validate_memory_candidates(obj.get("memory_candidates", []))
    reason = obj.get("reason", "")
    if not isinstance(reason, str):
        raise _PlanError(ERR_INVALID_TYPE, "reason")
    reason = " ".join(reason.split())[:MAX_REASON_CHARS]
    return ToolPlan(
        need_tools=need_tools,
        calls=calls,
        memory_candidates=candidates,
        reason=reason,
        status=PLAN_STATUS_OK if calls else PLAN_STATUS_EMPTY,
        fence_stripped=bool(fence_stripped),
    )


def parse_tool_plan(
    payload: Any,
    *,
    max_calls: int = MAX_CALLS,
    allowed_tools: Iterable[str] = ALLOWED_TOOLS,
    catalog: Iterable[ToolDescriptor | Mapping] | None = None,
) -> ToolPlan:
    """把模型返回的固定 JSON（str/bytes/dict）解析成 ToolPlan。

    - 永不把坏 JSON/坏字段抛给调用方；失败返回 status="invalid" 的 fail-closed 计划。
    - max_calls 只能 1~2（契约默认 2），传大值属于编程错误 -> ValueError。
    - allowed_tools 是白名单覆盖口（测试/未来灰度用）；写操作名始终拒绝。
    - catalog 注入后同时作为参数 schema 来源（P1）；None = DEFAULT_TOOL_CATALOG。
    """
    limit = _normalize_limit(max_calls)
    by_name = _catalog_by_name(catalog)
    allowed = tuple(str(name) for name in allowed_tools)
    if not allowed:
        raise ValueError("allowed_tools 不能为空")
    if catalog is not None:
        # 显式目录即"当前可用工具集"：未出现在目录里的工具不放行
        allowed = tuple(name for name in allowed if name in by_name)
    try:
        obj, fence_stripped = _coerce_payload(payload)
        return _validate_plan(
            obj,
            limit=limit,
            allowed=allowed,
            by_name=by_name,
            fence_stripped=fence_stripped,
        )
    except _PlanError as exc:
        return ToolPlan(
            need_tools=False,
            calls=[],
            memory_candidates=[],
            reason="",
            status=PLAN_STATUS_INVALID,
            error_code=exc.code,
            error_detail=exc.detail,
        )


# ---------------------------------------------------------------- 便利外壳

class ToolPlanner:
    """无模型、无网络的规划器契约外壳。

    集成方负责：planner.messages(...) -> 调模型 -> planner.parse(返回文本)。
    本类不保存对话、不发请求、不执行工具、不写记忆。
    """

    def __init__(
        self,
        *,
        catalog: Iterable[ToolDescriptor | Mapping] | None = None,
        max_calls: int = MAX_CALLS,
        allowed_tools: Iterable[str] = ALLOWED_TOOLS,
    ):
        catalog = normalize_catalog(catalog)
        self.max_calls = _normalize_limit(max_calls)
        allowed = tuple(str(name) for name in allowed_tools)
        if not allowed:
            raise ValueError("allowed_tools 不能为空")
        # allowed_tools 是灰度开关：提示词只展示启用中的工具，解析同样只放行它们
        enabled = tuple(tool for tool in catalog if tool.name in allowed)
        if not enabled:
            raise ValueError("allowed_tools 与工具目录没有交集")
        self.catalog = enabled
        # 解析白名单与提示词目录严格同源：提示词没展示的工具，解析也不放行
        self.allowed_tools = tuple(tool.name for tool in enabled)

    def prompt(self) -> str:
        return build_tool_plan_prompt(self.catalog, max_calls=self.max_calls)

    def messages(
        self,
        question: str,
        *,
        history: Iterable | None = None,
        summary: str = "",
        queries: Iterable | None = None,
        retrieval_status: str = "",
        now: str = "",
        system: str | None = None,
    ) -> list[dict]:
        return build_tool_plan_messages(
            question,
            history=history,
            summary=summary,
            queries=queries,
            retrieval_status=retrieval_status,
            catalog=self.catalog,
            now=now,
            max_calls=self.max_calls,
            system=system,
        )

    def parse(self, payload: Any) -> ToolPlan:
        return parse_tool_plan(
            payload,
            max_calls=self.max_calls,
            allowed_tools=self.allowed_tools,
            catalog=self.catalog,
        )
