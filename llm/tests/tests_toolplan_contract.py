# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import llm.tool_plan_contract as toolplan  # noqa: E402
from llm.tool_plan_contract import (  # noqa: E402
    ALLOWED_TOOLS,
    MAX_CALLS,
    ToolDescriptor,
    ToolPlanner,
    build_tool_plan_messages,
    build_tool_plan_prompt,
    parse_tool_plan,
    render_tool_catalog,
)

COUNT = 0


def ok(label: str) -> None:
    global COUNT
    COUNT += 1
    print("[OK] " + label)


def payload(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def expect_invalid(raw, code: str, detail: str = ""):
    plan = parse_tool_plan(raw)
    assert plan.status == toolplan.PLAN_STATUS_INVALID, (plan.status, plan.error_code)
    assert plan.error_code == code, (plan.error_code, plan.error_detail)
    assert plan.need_tools is False
    assert plan.calls == []
    assert plan.memory_candidates == []
    assert plan.valid is False
    if detail:
        assert detail in plan.error_detail, plan.error_detail
    return plan


def main() -> None:
    # 1) 合法计划：2 个只读调用 + memory candidate
    raw = {
        "need_tools": True,
        "calls": [
            {"name": "kb", "args": {"query": "竹音书院 示例人物7", "top_k": 5}},
            {"name": "web_search", "args": {"query": "KPL 2026 春季赛 结果"}},
        ],
        "memory_candidates": [{"text": "示例人物7是竹音书院的女学子", "kind": "fact"}],
        "reason": "涉及旧剧情实体和实时赛果",
    }
    plan = parse_tool_plan(payload(raw))
    assert plan.status == toolplan.PLAN_STATUS_OK
    assert plan.valid is True
    assert plan.need_tools is True
    assert plan.has_calls is True
    assert plan.tool_names == ["kb", "web_search"]
    assert plan.calls[0].args["query"] == "竹音书院 示例人物7"
    assert plan.calls[0].args["top_k"] == 5
    assert plan.memory_candidates == [{"text": "示例人物7是竹音书院的女学子", "kind": "fact"}]
    assert plan.reason == "涉及旧剧情实体和实时赛果"
    dumped = plan.to_dict()
    assert dumped["status"] == "ok"
    assert dumped["calls"][0]["name"] == "kb"
    assert dumped["memory_candidates"][0]["text"].startswith("示例人物7")
    ok("合法计划：2 个只读调用 + memory candidate 解析正确")

    # 2) 解析结果与输入对象解耦（不共享可变 dict）
    mutable = {"need_tools": True, "calls": [{"name": "kb", "args": {"query": "原文"}}]}
    parsed = parse_tool_plan(mutable)
    mutable["calls"][0]["args"]["query"] = "被改掉"
    assert parsed.calls[0].args["query"] == "原文"
    dumped["calls"][0]["args"]["query"] = "又被改掉"
    assert plan.calls[0].args["query"] == "竹音书院 示例人物7"
    ok("ToolPlan 与调用方/序列化副本互不共享可变对象")

    # 3) 提示词：固定规则 + 工具目录 + JSON 契约
    prompt = build_tool_plan_prompt()
    assert "工具规划器，不是聊天角色" in prompt
    assert "need_tools=false" in prompt
    assert "不允许写操作" in prompt and "save_memory" in prompt
    assert "memory_candidates 只记录候选" in prompt
    assert f"最多 {MAX_CALLS} 个只读工具" in prompt
    for name in ALLOWED_TOOLS:
        assert name in prompt, name
    assert '"need_tools": true' in prompt
    assert "字段约束" in prompt
    rendered = render_tool_catalog()
    assert rendered.count("- ") == len(ALLOWED_TOOLS)
    assert "query:string" in rendered and "必填" in rendered
    ok("提示词包含工具目录、白名单、最多 2 个、禁止写操作与固定 JSON")

    # 4) 提示词目录可注入（不写死默认目录）
    custom = (
        ToolDescriptor(
            name="kb",
            description="自定义知识入口",
            parameters={"type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"]},
        ),
    )
    custom_prompt = build_tool_plan_prompt(custom)
    assert "自定义知识入口" in custom_prompt
    assert "web_search" not in custom_prompt
    assert "summary" not in custom_prompt
    try:
        build_tool_plan_prompt([{"name": "save_memory", "description": "写记忆"}])
    except ValueError:
        pass
    else:
        raise AssertionError("工具目录不应允许写操作")
    ok("提示词目录可注入；目录含写操作时拒绝接线")

    # 5) messages：当前问题 + 最近对话 + 摘要 + R1 queries + 状态 + 时间
    msgs = build_tool_plan_messages(
        "示例人物7是谁",
        history=[{"role": "用户", "content": "聊聊小说"}, ("助手", "好呀")],
        summary="摘要A",
        queries=["竹音书院 示例人物7"],
        retrieval_status="ok",
        now="2026-10-29 01:00",
    )
    assert len(msgs) == 2
    assert msgs[0]["role"] == "system" and "工具规划器" in msgs[0]["content"]
    user_text = msgs[1]["content"]
    assert msgs[1]["role"] == "user"
    for needle in ("【当前问题】示例人物7是谁", "【摘要】摘要A", "【最近对话】",
                   "用户：聊聊小说", "助手：好呀",
                   "【第 1 轮检索 queries】", "竹音书院 示例人物7",
                   "【检索执行状态】ok", "【时间】2026-10-29 01:00"):
        assert needle in user_text, needle
    ok("messages 只带前置上下文字段，不复用主回复人设")

    # 6) need_tools=false + memory_candidates：合法空计划，只保留候选
    memory_only = {
        "need_tools": False,
        "calls": [],
        "memory_candidates": [{"text": "示例人物7是女学子"}, {"kind": "fact", "content": "她住在竹音书院"}],
        "reason": "只有记忆候选",
    }
    memory_plan = parse_tool_plan(payload(memory_only))
    assert memory_plan.status == toolplan.PLAN_STATUS_EMPTY
    assert memory_plan.valid is True
    assert memory_plan.need_tools is False
    assert memory_plan.calls == []
    assert len(memory_plan.memory_candidates) == 2
    assert memory_plan.to_dict()["memory_candidates"][0]["text"] == "示例人物7是女学子"
    assert not hasattr(toolplan, "save_memory")
    assert not hasattr(toolplan, "write_memory")
    assert not hasattr(toolplan, "apply_memory")
    assert not hasattr(memory_plan, "executed")
    ok("need_tools=false：合法空计划，memory_candidates 只保留不执行")

    # 7) 省略 calls / memory_candidates 也合法
    omitted = parse_tool_plan(payload({"need_tools": False}))
    assert omitted.status == toolplan.PLAN_STATUS_EMPTY and omitted.calls == []
    ok("need_tools=false 时可省略 calls / memory_candidates")

    # 8) 非法工具名
    expect_invalid(
        payload({"need_tools": True, "calls": [{"name": "delete_all", "args": {}}]}),
        toolplan.ERR_TOOL_NOT_ALLOWED,
        "delete_all",
    )
    ok("非法工具名：tool_not_allowed，fail-closed 无调用")

    # 9) save_memory 写操作：明确拒绝（大小写也不能绕过）
    for bad_name in ("save_memory", "SAVE_MEMORY"):
        expect_invalid(
            payload({"need_tools": True,
                     "calls": [{"name": bad_name, "args": {"text": "记住这件事"}}]}),
            toolplan.ERR_WRITE_ACTION_DENIED,
        )
    ok("save_memory 写操作：write_action_denied（含大小写变体）")

    # 10) 非法参数：args 不是对象
    expect_invalid(
        payload({"need_tools": True, "calls": [{"name": "kb", "args": "query=示例人物7"}]}),
        toolplan.ERR_INVALID_ARGS,
        "not_object",
    )
    expect_invalid(
        payload({"need_tools": True, "calls": [{"name": "kb", "args": ["示例人物7"]}]}),
        toolplan.ERR_INVALID_ARGS,
        "not_object",
    )
    ok("非法参数：args 必须是 JSON 对象")

    # 11) 非法参数：未知字段 / 缺必填 / 类型错误 / 越界 / 空串
    expect_invalid(
        payload({"need_tools": True,
                 "calls": [{"name": "kb", "args": {"query": "示例人物7", "bad_arg": 1}}]}),
        toolplan.ERR_INVALID_ARGS, "unknown_arg",
    )
    expect_invalid(
        payload({"need_tools": True, "calls": [{"name": "kb", "args": {"top_k": 5}}]}),
        toolplan.ERR_INVALID_ARGS, "missing_arg",
    )
    expect_invalid(
        payload({"need_tools": True,
                 "calls": [{"name": "kb", "args": {"query": "示例人物7", "top_k": "5"}}]}),
        toolplan.ERR_INVALID_ARGS, "expected_integer",
    )
    expect_invalid(
        payload({"need_tools": True,
                 "calls": [{"name": "kb", "args": {"query": "示例人物7", "top_k": 0}}]}),
        toolplan.ERR_INVALID_ARGS, "below_minimum",
    )
    expect_invalid(
        payload({"need_tools": True,
                 "calls": [{"name": "kb", "args": {"query": "   "}}]}),
        toolplan.ERR_INVALID_ARGS, "too_short",
    )
    ok("非法参数：未知 arg / 缺必填 / 类型 / 范围 / 空字符串全部拒绝")

    # 12) 合法 summary（无参数）与 web_search
    two = parse_tool_plan(payload({
        "need_tools": True,
        "calls": [{"name": "summary", "args": {}},
                  {"name": "web_search", "args": {"query": "今天北京天气"}}],
    }))
    assert two.status == toolplan.PLAN_STATUS_OK
    assert two.tool_names == ["summary", "web_search"]
    ok("summary 空参数与 web_search 合法计划通过")

    # 13) 超过上限：3 个调用 / 显式 max_calls=1
    too_many = {
        "need_tools": True,
        "calls": [{"name": "kb", "args": {"query": "a"}},
                  {"name": "search", "args": {"query": "b"}},
                  {"name": "summary", "args": {}}],
    }
    expect_invalid(payload(too_many), toolplan.ERR_TOO_MANY_CALLS)
    strict_one = parse_tool_plan(
        payload({"need_tools": True,
                 "calls": [{"name": "kb", "args": {"query": "a"}},
                           {"name": "summary", "args": {}}]}),
        max_calls=1,
    )
    assert strict_one.status == toolplan.PLAN_STATUS_INVALID
    assert strict_one.error_code == toolplan.ERR_TOO_MANY_CALLS
    ok("调用数量：默认最多 2 个，max_calls=1 时第 2 个被拒绝")

    # 14) 坏 JSON / 顶层形状 / 非文本载荷
    expect_invalid("{not json", toolplan.ERR_INVALID_JSON)
    expect_invalid("", toolplan.ERR_INVALID_JSON)
    expect_invalid("[]", toolplan.ERR_INVALID_SHAPE)
    expect_invalid(None, toolplan.ERR_INVALID_PAYLOAD)
    expect_invalid(123, toolplan.ERR_INVALID_PAYLOAD)
    ok("坏 JSON / 顶层非对象 / 非法载荷：稳定错误码，不抛异常")

    # 15) 未知字段（顶层与 call 内）
    expect_invalid(payload({"need_tools": False, "foo": 1}), toolplan.ERR_UNKNOWN_FIELD, "foo")
    expect_invalid(payload({"need_tools": True,
                            "calls": [{"name": "kb", "args": {"query": "x"}, "extra": 1}]}),
                   toolplan.ERR_UNKNOWN_FIELD, "extra")
    ok("未知字段：顶层和 call 内都拒绝")

    # 16) 缺失字段
    expect_invalid(payload({"calls": []}), toolplan.ERR_MISSING_FIELD, "need_tools")
    expect_invalid(payload({"need_tools": True, "calls": [{"name": "kb"}]}),
                   toolplan.ERR_MISSING_FIELD, "args")
    expect_invalid(payload({"need_tools": True, "calls": [{"args": {"query": "x"}}]}),
                   toolplan.ERR_MISSING_FIELD, "name")
    ok("缺失字段：need_tools / call.name / call.args 都使计划无效")

    # 17) need_tools 与 calls 冲突
    expect_invalid(payload({"need_tools": False,
                            "calls": [{"name": "kb", "args": {"query": "x"}}]}),
                   toolplan.ERR_NEED_TOOLS_FALSE_WITH_CALLS)
    expect_invalid(payload({"need_tools": True, "calls": []}), toolplan.ERR_CALLS_REQUIRED)
    expect_invalid(payload({"need_tools": True}), toolplan.ERR_CALLS_REQUIRED)
    ok("need_tools=false 不能带 calls；need_tools=true 必须给 calls")

    # 18) 非法类型
    expect_invalid(payload({"need_tools": 1}), toolplan.ERR_INVALID_TYPE, "need_tools")
    expect_invalid(payload({"need_tools": False, "calls": "none"}),
                   toolplan.ERR_INVALID_TYPE, "calls")
    expect_invalid(payload({"need_tools": False, "reason": 5}),
                   toolplan.ERR_INVALID_TYPE, "reason")
    ok("非法类型：need_tools / calls / reason 类型错误被拒绝")

    # 19) 非法 memory candidate
    expect_invalid(payload({"need_tools": False, "memory_candidates": "x"}),
                   toolplan.ERR_INVALID_TYPE, "memory_candidates")
    expect_invalid(payload({"need_tools": False, "memory_candidates": ["示例人物7"]}),
                   toolplan.ERR_INVALID_MEMORY_CANDIDATE)
    expect_invalid(payload({"need_tools": False, "memory_candidates": [{"score": 1}]}),
                   toolplan.ERR_INVALID_MEMORY_CANDIDATE, "no_text")
    ok("memory_candidates：必须是带文本字段的对象数组")

    # 20) ToolPlanner 便利外壳：prompt / messages / parse，且不执行工具
    planner = ToolPlanner()
    assert "工具规划器" in planner.prompt()
    assert planner.max_calls == 2
    empty = planner.parse(payload({"need_tools": False,
                                   "memory_candidates": [{"text": "示例人物7是女学子"}]}))
    assert empty.status == toolplan.PLAN_STATUS_EMPTY
    assert len(empty.memory_candidates) == 1
    planned = planner.parse(payload({
        "need_tools": True,
        "calls": [{"name": "web_search", "args": {"query": "KPL 2026 春季赛 结果"}}],
    }))
    assert planned.status == toolplan.PLAN_STATUS_OK
    assert planned.tool_names == ["web_search"]
    assert "【当前问题】今天比赛谁赢了" in planner.messages("今天比赛谁赢了")[1]["content"]
    try:
        ToolPlanner(max_calls=3)
    except ValueError:
        pass
    else:
        raise AssertionError("契约上限 2 不能被调大")
    subset = ToolPlanner(allowed_tools=("kb",))
    assert "web_search" not in subset.prompt()
    blocked = subset.parse(payload({
        "need_tools": True,
        "calls": [{"name": "web_search", "args": {"query": "x"}}],
    }))
    assert blocked.error_code == toolplan.ERR_TOOL_NOT_ALLOWED
    ok("ToolPlanner：prompt/messages/parse 可用，allowed_tools 可灰度收窄，且没有执行/写记忆入口")

    # 21) P1：注入 catalog 参与参数校验
    custom_catalog = [ToolDescriptor(
        name="kb",
        description="注入目录",
        parameters={
            "type": "object",
            "properties": {"topic": {"type": "string", "min_length": 1}},
            "required": ["topic"],
        },
    )]
    p1_good_raw = {"need_tools": True, "calls": [{"name": "kb", "args": {"topic": "示例人物7"}}]}
    p1_bad_raw = {"need_tools": True, "calls": [{"name": "kb", "args": {"query": "示例人物7"}}]}
    p1_good = parse_tool_plan(payload(p1_good_raw), catalog=custom_catalog)
    assert p1_good.status == toolplan.PLAN_STATUS_OK
    p1_bad = parse_tool_plan(payload(p1_bad_raw), catalog=custom_catalog)
    assert p1_bad.error_code == toolplan.ERR_INVALID_ARGS
    assert "unknown_arg" in p1_bad.error_detail
    injected_planner = ToolPlanner(catalog=custom_catalog)
    assert injected_planner.parse(payload(p1_good_raw)).status == toolplan.PLAN_STATUS_OK
    assert injected_planner.parse(payload(p1_bad_raw)).error_code == toolplan.ERR_INVALID_ARGS
    assert parse_tool_plan(payload(p1_bad_raw)).status == toolplan.PLAN_STATUS_OK
    ok("P1：注入 catalog 的参数 schema 参与校验（ToolPlanner 与 parse 一致）")

    # 22) P2：拒绝跨群/跨账号租户参数
    for tool_name, tenant_args in (
        ("kb", {"query": "示例人物7", "group_id": "OTHER@chatroom"}),
        ("summary", {"group_id": "OTHER@chatroom"}),
        ("web_search", {"query": "KPL", "account_id": "acct-b"}),
    ):
        tenant_plan = parse_tool_plan(payload({
            "need_tools": True,
            "calls": [{"name": tool_name, "args": tenant_args}],
        }))
        assert tenant_plan.error_code == toolplan.ERR_SCOPE_DENIED
        assert "tenant_scope_forbidden" in tenant_plan.error_detail
    assert "group_id" not in render_tool_catalog()
    leaky_catalog = [ToolDescriptor(
        name="kb",
        description="来自 registry 的目录",
        parameters={
            "type": "object",
            "properties": {"query": {"type": "string"}, "group_id": {"type": "string"}},
            "required": ["query"],
        },
    )]
    assert "group_id" not in render_tool_catalog(leaky_catalog)
    assert "不要传 group_id" in build_tool_plan_prompt()
    ok("P2：group_id/account_id 一律 scope_denied，目录与提示词不再展示租户参数")

    # 23) P3：容忍 JSON 围栏与前后说明文字
    fence = chr(96) * 3
    fenced = fence + "json\n" + payload({"need_tools": False}) + "\n" + fence
    fenced_plan = parse_tool_plan(fenced)
    assert fenced_plan.status == toolplan.PLAN_STATUS_EMPTY
    assert fenced_plan.fence_stripped is True
    assert fenced_plan.to_dict()["fence_stripped"] is True
    prefixed = "先说明一句：\n" + payload({
        "need_tools": True,
        "calls": [{"name": "kb", "args": {"query": "示例人物7"}}],
    }) + "\n以上。"
    prefixed_plan = parse_tool_plan(prefixed)
    assert prefixed_plan.status == toolplan.PLAN_STATUS_OK
    assert prefixed_plan.fence_stripped is True
    assert parse_tool_plan(payload({"need_tools": False})).fence_stripped is False
    ok("P3：JSON 围栏/前后说明可解析，fence_stripped 如实记录")

    # 24) P4：reason 截到 200 字并归一空白
    long_reason = "第一行\n" + "长" * 5000
    reason_plan = parse_tool_plan(payload({"need_tools": False, "reason": long_reason}))
    assert reason_plan.status == toolplan.PLAN_STATUS_EMPTY
    assert len(reason_plan.reason) == toolplan.MAX_REASON_CHARS
    assert "\n" not in reason_plan.reason
    ok("P4：reason 归一空白并截到 MAX_REASON_CHARS")

    # 25) P5：memory_candidates 最多 3 条、字段最多 200 字
    many_candidates = [
        {"text": "示例人物7" * 10000, "kind": "fact", "score": idx}
        for idx in range(50)
    ]
    candidate_plan = parse_tool_plan(payload({
        "need_tools": False,
        "memory_candidates": many_candidates,
    }))
    assert len(candidate_plan.memory_candidates) == toolplan.MAX_MEMORY_CANDIDATES
    assert all(
        len(candidate["text"]) <= toolplan.MAX_MEMORY_FIELD_CHARS
        for candidate in candidate_plan.memory_candidates
    )
    assert candidate_plan.memory_candidates[0]["kind"] == "fact"
    assert candidate_plan.calls == []
    ok("P5：memory_candidates 有界（3 条/字段 200 字），仍不执行写入")

    # 26) P6：query 空白归一/截到 80 字，同名同参去重
    long_query = "  示例人物7   在 竹音书院，她 是 女学子 " + "长" * 200
    query_plan = parse_tool_plan(payload({
        "need_tools": True,
        "calls": [{"name": "kb", "args": {"query": long_query}}],
    }))
    normalized = query_plan.calls[0].args["query"]
    assert len(normalized) <= toolplan.MAX_QUERY_CHARS
    assert "  " not in normalized and "，" not in normalized
    assert normalized == normalized.strip()
    expect_invalid(payload({
        "need_tools": True,
        "calls": [{"name": "kb", "args": {"query": "  ，  "}}],
    }), toolplan.ERR_INVALID_ARGS, "too_short")
    dedup_plan = parse_tool_plan(payload({
        "need_tools": True,
        "calls": [
            {"name": "kb", "args": {"query": "示例人物7  女学子"}},
            {"name": "kb", "args": {"query": "示例人物7 女学子"}},
        ],
    }))
    assert len(dedup_plan.calls) == 1
    assert dedup_plan.calls[0].args["query"] == "示例人物7 女学子"
    ok("P6：query 归一/截断到 80 字，清洗后的重复调用只留一条")

    # 27) P8：system= 覆盖（生产提示词唯一源可外置）
    override_msgs = build_tool_plan_messages("示例人物7是谁", system="自定义工具规划提示词 v9")
    assert override_msgs[0]["content"] == "自定义工具规划提示词 v9"
    assert "工具规划器" not in override_msgs[0]["content"]
    override_planner = ToolPlanner()
    assert override_planner.messages("示例人物7是谁", system="另一份 system")[0]["content"] == "另一份 system"
    assert "工具规划器" in override_planner.messages("示例人物7是谁")[0]["content"]
    ok("P8：build_tool_plan_messages / ToolPlanner.messages 支持 system= 覆盖")

    # 28) 提示词与契约上限同步
    sync_prompt = build_tool_plan_prompt()
    assert "≤%d 字" % toolplan.MAX_QUERY_CHARS in sync_prompt
    assert "最多 %d 条" % toolplan.MAX_MEMORY_CANDIDATES in sync_prompt
    assert "group_id" in sync_prompt
    ok("提示词同步 query/候选/租户上限口径")

    print("[OK] 共 %d 项检查通过" % COUNT)


if __name__ == "__main__":
    main()
