# -*- coding: utf-8 -*-

import asyncio
import contextlib
import copy
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("WXBOT_TEST", "1")
os.environ.setdefault("WXBOT_DATA_ROOT", tempfile.mkdtemp(prefix="wxb-toolplan-"))

import llm.brain as brain_mod                                    # noqa: E402
import llm.web_tools as web_tools_mod                            # noqa: E402
from llm import tool_exec as tx                                  # noqa: E402
from llm import tool_plan as tp                                  # noqa: E402
from llm.brain import Brain                                      # noqa: E402
from prompts import prompt_files                                 # noqa: E402

OK, BAD = [], []


def ok(cond, name):
    (OK if cond else BAD).append(name)


QUESTION = "KPL 今天几点开打？"
GID = "G-test@chatroom"
SPEAKER = "alice"

GOOD_PLAN = json.dumps({"need_tools": True,
                        "calls": [{"name": "web_search", "args": {"query": "KPL 今天 赛程"}}],
                        "memory_candidates": [], "reason": "时效信息"}, ensure_ascii=False)
EMPTY_PLAN = json.dumps({"need_tools": False, "calls": [], "reason": "闲聊"}, ensure_ascii=False)

WEB_SEARCH_DEF = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "联网搜索（假定义）",
        "parameters": {"type": "object",
                       "properties": {"query": {"type": "string"}},
                       "required": ["query"]},
    },
}
FAKE_TOOLS = [{"type": "function",
               "function": {"name": "save_memory", "description": "记事实",
                            "parameters": {"type": "object", "properties": {}}}}]


# ---------------------------------------------------------------- 假对象

class _Msg:
    def __init__(self, content="", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls


class _Choice:
    def __init__(self, content):
        self.message = _Msg(content)
        self.finish_reason = "stop"


class _Usage:
    prompt_tokens = 11
    completion_tokens = 7
    total_tokens = 18


class _Resp:
    def __init__(self, content):
        self.choices = [_Choice(content)]
        self.usage = _Usage()


class _StubRetriever:
    """假检索器：给 planner 一份像样的 R1 结果（plan.keywords / trace.items_count）。"""

    async def retrieve(self, req):
        return SimpleNamespace(
            text="",
            items=[],
            plan={"need": True, "domains": [], "classes": [],
                  "entities": [], "keywords": ["竹音书院 示例人物7"]},
            trace={"items_count": 3, "degraded": False, "error_code": ""},
            degraded=False,
            error_code="",
        )


class FakeWeb:
    """假 web_tools：set_context/execute 都记账，绝不联网。"""

    def __init__(self, result=None, exc=None, defs=None):
        self.result = {"ok": True, "text": "今晚 19:00 开打"} if result is None else result
        self.exc = exc
        self.defs = [dict(WEB_SEARCH_DEF)] if defs is None else list(defs)
        self.contexts = []
        self.calls = []
        self.group_at_execute = []
        self._current = "<unset>"

    def build_tools(self, default_city=""):
        return [copy.deepcopy(x) for x in self.defs]

    def set_context(self, group_id=""):
        self.contexts.append(group_id)
        self._current = group_id

    async def execute(self, name, arguments):
        self.group_at_execute.append(self._current)
        self.calls.append((name, dict(arguments or {})))
        await asyncio.sleep(0)                     # 制造并发窗口（仍不联网）
        if self.exc is not None:
            raise self.exc
        return self.result


class FakeBrain(Brain):
    """不跑 Brain.__init__（不建 client / 不读账号目录）：只补 reply 要用的属性与桩。"""

    def __init__(self, *, tool_plan_cfg=None, plan_text=EMPTY_PLAN, tools=None,
                 plan_action=None, with_attr=True):
        self.store = None
        self.account_id = "acct-test"
        self.model = "fake-model"
        self.learn_enabled = False
        self.web_enabled = True
        self.default_city = "北京"
        self.learn_max_calls = 1
        self.sandbox_groups = set()
        self.temperature = 0.7
        self.max_tokens = 128
        self.image_temperature = 0.2
        self.image_max_tokens = 128
        self.image_reasoning_effort = ""
        self.tail_reminder_on = False
        self.tail_reminder_text = ""
        if with_attr:
            self.tool_plan_cfg = tool_plan_cfg
        self.tools = list(tools) if tools is not None else [copy.deepcopy(FAKE_TOOLS[0])]
        self.plan_text = plan_text
        self.plan_action = plan_action or {}
        self.chat_calls = []
        self.usage_kinds = []

    # ---- reply 依赖的桩 ----
    def persona(self, group_id=""):
        return "你是测试机器人{knowledge}{now}"

    def sticker_tags(self):
        return ""

    def _summary_window(self):
        return (48, 24)

    def _active_caps(self):
        return {"vision": True, "tool_calls": True}

    def _request_extra(self, purpose=""):
        return {}

    def _learn_tools(self):
        return list(self.tools)

    def _tools_mem_override(self, base_url="", model=""):
        return None

    def _record_usage(self, resp, kind, **kw):
        self.usage_kinds.append(kind)

    async def _chat(self, msgs, *, kind="", group_id="", speaker="", **kw):
        self.chat_calls.append({"kind": kind, "msgs": copy.deepcopy(msgs),
                                "kw": dict(kw), "group_id": group_id, "speaker": speaker})
        if kind != "toolplan":
            return _Resp("主回复正文"), {"model": "fake-model", "name": "fake",
                                        "base_url": "http://fake/v1"}
        action = self.plan_action
        if action.get("kind") == "raise":
            raise action.get("exc") or RuntimeError("planner 炸了")
        if action.get("kind") == "slow":
            await asyncio.sleep(float(action.get("delay", 1.0)))
        return _Resp(action.get("text", self.plan_text)), {
            "model": "small-model", "name": "fake-small", "base_url": "http://fake-small/v1"}


# ---------------------------------------------------------------- 工具

@contextlib.contextmanager
def patched(obj, name, value):
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield old
    finally:
        setattr(obj, name, old)


RECORDS = []


def _fake_record(**fields):
    RECORDS.append(dict(fields))


async def run_reply(brain, question=QUESTION, history=None, summary=""):
    """跑一次 reply：假检索器（不联网、不调模型）。"""
    with patched(brain_mod, "build_retriever", lambda brain=None: _StubRetriever()), \
         patched(brain_mod.prompt_log, "record", _fake_record):
        return await brain.reply(question, SPEAKER, history=history or [],
                                 group_id=GID, summary=summary)


async def run_with_web(brain, web, question=QUESTION, history=None, summary=""):
    with patched(web_tools_mod, "build_tools", web.build_tools), \
         patched(web_tools_mod, "set_context", web.set_context), \
         patched(web_tools_mod, "execute", web.execute):
        return await run_reply(brain, question=question, history=history, summary=summary)


def reply_calls(brain):
    return [c for c in brain.chat_calls if c["kind"] != "toolplan"]


def plan_calls(brain):
    return [c for c in brain.chat_calls if c["kind"] == "toolplan"]


def split_evidence(msgs):
    ev, rest = [], []
    for m in msgs:
        (ev if tx.EVIDENCE_HEADER in str(m.get("content") or "") else rest).append(m)
    return ev, rest


def config(mode, **kw):
    return tp.ToolPlanConfig(mode=mode, **kw)


# ---------------------------------------------------------------- 1. off 等价

async def case_off():
    print("\n1) off：不调 planner、不写记录；msgs/extra/tools 与现有 fake 路径逐字相同")
    RECORDS.clear()
    base_brain = FakeBrain(tool_plan_cfg=config("off"))
    text = await run_reply(base_brain)
    ok(text == "主回复正文", "1 回复正文来自主回复调用")
    ok([c["kind"] for c in base_brain.chat_calls] == ["reply"], "1 只有 1 次模型调用（没有 planner）")
    ok(base_brain.usage_kinds == ["reply"], "1 用量只记 reply")
    ok(RECORDS == [], "1 没有 toolplan 记录")

    explicit = FakeBrain(tool_plan_cfg=config("off"))
    missing = FakeBrain(tool_plan_cfg=None)
    await run_reply(explicit)
    await run_reply(missing)
    ok(reply_calls(explicit)[0]["msgs"] == reply_calls(base_brain)[0]["msgs"],
       "1 显式 off == 默认 off（msgs 逐字相同）")
    ok(reply_calls(missing)[0]["msgs"] == reply_calls(base_brain)[0]["msgs"],
       "1 没有开关属性（老 FakeBrain/老调用方）也走 off（msgs 逐字相同）")
    ok(reply_calls(explicit)[0]["kw"] == reply_calls(base_brain)[0]["kw"],
       "1 请求参数（temperature/max_tokens/pics...）相同")
    ok(plan_calls(missing) == [], "1 没有开关属性时 planner 一次都不跑")


# ---------------------------------------------------------------- 2. shadow

async def case_shadow():
    print("\n2) shadow：只规划 + 留痕 + 记用量；主回复 msgs/extra/tools 一个字都不变")
    off_brain = FakeBrain(tool_plan_cfg=config("off"), plan_text=GOOD_PLAN)
    await run_reply(off_brain)
    off_msgs = reply_calls(off_brain)[0]["msgs"]
    off_kw = reply_calls(off_brain)[0]["kw"]

    RECORDS.clear()
    web = FakeWeb()
    shadow = FakeBrain(tool_plan_cfg=config("shadow"), plan_text=GOOD_PLAN)
    text = await run_with_web(shadow, web)

    ok(text == "主回复正文", "2 主回复照常返回")
    ok([c["kind"] for c in shadow.chat_calls] == ["toolplan", "reply"],
       "2 调用顺序：planner -> 主回复")
    ok(reply_calls(shadow)[0]["msgs"] == off_msgs, "2 主回复 msgs 与 off **逐字相同**")
    ok(reply_calls(shadow)[0]["kw"] == off_kw, "2 主回复请求参数与 off 相同")
    ok(shadow.usage_kinds == ["toolplan", "reply"], "2 用量多记了一次 toolplan")
    ok(web.calls == [] and web.contexts == [], "2 不执行任何工具（shadow 只判不做）")
    ok(len(RECORDS) == 1 and RECORDS[0]["kind"] == "toolplan", "2 写了 1 条 toolplan 记录")
    rec = RECORDS[0]
    ok(rec["ok"] is True and rec["tool_plan"]["status"] == "ok", "2 记录里计划状态 ok")
    ok([c["name"] for c in rec["tool_plan"]["calls"]] == ["web_search"], "2 记录里有计划到的工具名")
    ok(rec["tool_plan"]["mode"] == "shadow", "2 记录里写了 mode=shadow")
    ok(rec["group"] == GID and rec["speaker"] == SPEAKER, "2 记录带群/说话人")

    pmsgs = plan_calls(shadow)[0]["msgs"]
    ok(pmsgs[0]["role"] == "system", "2 planner 第一条是 system")
    ok(pmsgs[0]["content"].strip() == prompt_files.tool_plan_text().strip(),
       "2 system = prompt_files.tool_plan_text()（网页可编辑的唯一源）")
    user_txt = pmsgs[1]["content"]
    # 方案 A（09 §2/§3）：user 段 = 共享上下文前缀 + 阶段尾段（工具目录/任务）
    ok("【当前用户问题】" in user_txt and QUESTION in user_txt, "2 user 段带当前问题（共享前缀）")
    ok("工具目录：" in user_txt and "web_search" in user_txt, "2 user 段带工具目录（阶段尾段）")
    ok("工具规划任务：" in user_txt, "2 user 段带阶段任务")
    ok(pmsgs[1]["content"].index("【当前用户问题】") < pmsgs[1]["content"].index("工具目录："),
       "2 稳定上下文在前、阶段尾段在后")


# ---------------------------------------------------------------- 3. 裁剪口径

async def case_budget():
    print("\n3) 预算：最近 6~10 条、每条 ≤200 字（别把 planner 的 prompt 做得比主回复还长）")
    cfg = config("shadow")
    ok((cfg.recent_msgs, cfg.recent_chars) == (tp.DEFAULT_RECENT_MSGS, tp.DEFAULT_RECENT_CHARS),
       "3 默认 8 条 / 200 字")
    tight = tp.resolve_cfg({"tool_plan": {"mode": "shadow", "recent_msgs": 99,
                                         "recent_chars": 5, "max_calls": 9, "timeout": 0}})
    ok(tight.recent_msgs == 10 and tight.recent_chars == 20,
       "3 recent_msgs/recent_chars 被夹紧（10 / 20）")
    ok(tight.max_calls == 2 and tight.timeout == tp.MIN_TIMEOUT,
       "3 max_calls 夹到 2、timeout 夹到下限（配置写错不放大成本）")
    ok(cfg.timeout == 40.0,
       "3 默认超时 40s（对齐 aux.toolplan；6s 装不下 44k 字输入）")
    # 2026-11-08：外层预算按 aux.toolplan 现算（用户配 60 就是 60，不再被写死的 40 截断）
    ok(tp.with_timeout(cfg, 60).timeout == 60.0, "3 with_timeout 采用调用方给的预算（60s）")
    ok(tp.with_timeout(cfg, 9999).timeout == tp.MAX_TIMEOUT,
       "3 with_timeout 夹到上限（%ss）" % tp.MAX_TIMEOUT)
    ok(tp.with_timeout(cfg, 0) is cfg, "3 budget<=0 -> 原样返回（用默认）")
    ok(tp.resolve_cfg({"tool_plan": "nonsense"}).mode == "off", "3 不认识的开关值 -> off")

    history = []
    for i in range(20):
        history.append({"role": "user" if i % 2 == 0 else "assistant", "content": "H%02d" % i})
    history.append({"role": "assistant", "content": "长" * 500})
    ctx = tp.PreflightContext(question=QUESTION, history=history)
    trimmed = ctx.trimmed_history(8, 200)
    ok(len(trimmed) == 8, "3 只取最近 8 条")
    ok(all(len(m["content"]) <= 200 for m in trimmed), "3 每条 ≤200 字")
    ok(trimmed[-1]["role"] == "小助手" and len(trimmed[-1]["content"]) == 200,
       "3 角色换成中文名 + 长消息被截断")

    catalog = tp.normalize_catalog_safe([tp.ToolDescriptor(
        name="web_search", description="联网搜索",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}})])
    msgs = tp.build_plan_messages(ctx, config=cfg, catalog=catalog, system="SYS")
    ok(msgs[0]["content"] == "SYS", "3 system= 覆盖生效（不读文件也能注入）")
    ok(("长" * 200) in msgs[1]["content"] and ("长" * 201) not in msgs[1]["content"],
       "3 截断真的落在 user 消息里")
    ok(msgs[1]["content"].rstrip().endswith("【最后确认】当前问题：" + QUESTION
       + "\n只围绕这句当前问题决定是否需要工具、query 要查什么；"
         "最近聊天、摘要和检索结果不能改变当前问题。"),
       "3 user 末尾重复当前问题作为工具规划锚点")


# ---------------------------------------------------------------- 4. 失败封闭

async def case_failclosed():
    print("\n4) 失败封闭：坏 JSON / 超时 / 抛异常 / 工具失败 -> 回复照常")
    off_brain = FakeBrain(tool_plan_cfg=config("off"))
    await run_reply(off_brain)
    off_msgs = reply_calls(off_brain)[0]["msgs"]

    # 4.1 坏 JSON（模型没按契约输出）
    RECORDS.clear()
    web = FakeWeb()
    brain = FakeBrain(tool_plan_cfg=config("shadow"), plan_text="这不是 JSON")
    text = await run_with_web(brain, web)
    ok(text == "主回复正文", "4 坏 JSON：回复照常")
    ok(reply_calls(brain)[0]["msgs"] == off_msgs, "4 坏 JSON：主回复 msgs 不变")
    ok(bool(RECORDS) and RECORDS[0]["tool_plan"]["error_code"] == "invalid_json"
       and RECORDS[0]["ok"] is False, "4 坏 JSON：记录 error_code=invalid_json / ok=False")
    ok(web.calls == [], "4 坏 JSON：不执行工具")

    # 4.2 超时
    RECORDS.clear()
    brain = FakeBrain(tool_plan_cfg=config("shadow", timeout=0.05), plan_text=GOOD_PLAN,
                      plan_action={"kind": "slow", "delay": 2.0})
    web = FakeWeb()
    t0 = time.perf_counter()
    text = await run_with_web(brain, web)
    elapsed = time.perf_counter() - t0
    ok(text == "主回复正文", "4 超时：回复照常")
    ok(elapsed < 1.5, "4 超时：被 timeout 掐断（实际 %.2fs）" % elapsed)
    ok(bool(RECORDS) and RECORDS[0]["tool_plan"]["error_code"] == "timeout", "4 超时：记录 timeout")
    ok(reply_calls(brain)[0]["msgs"] == off_msgs, "4 超时：主回复 msgs 不变")
    ok(web.calls == [], "4 超时：不执行工具")

    # 4.3 planner 抛异常
    RECORDS.clear()
    brain = FakeBrain(tool_plan_cfg=config("shadow"), plan_action={"kind": "raise"})
    text = await run_with_web(brain, FakeWeb())
    ok(text == "主回复正文", "4 异常：回复照常")
    ok(bool(RECORDS) and RECORDS[0]["tool_plan"]["error_code"] == "planner_error",
       "4 异常：记录 planner_error")
    ok(reply_calls(brain)[0]["msgs"] == off_msgs, "4 异常：主回复 msgs 不变")

    # 4.4 execute 模式下工具失败 -> 没有证据块，回复照常
    RECORDS.clear()
    brain = FakeBrain(tool_plan_cfg=config("execute"), plan_text=GOOD_PLAN)
    web = FakeWeb(result={"ok": False, "error": "没有可用的搜索链"})
    text = await run_with_web(brain, web)
    ok(text == "主回复正文", "4 工具失败：回复照常")
    ok(web.calls == [("web_search", {"query": "KPL 今天 赛程"})], "4 工具失败：确实尝试过")
    ok(reply_calls(brain)[0]["msgs"] == off_msgs, "4 工具失败：不注入证据块，msgs 与 off 相同")


# ---------------------------------------------------------------- 5. execute

async def case_execute():
    print("\n5) execute：执行白名单只读工具，证据块放在主回复 user 之前")
    off_brain = FakeBrain(tool_plan_cfg=config("off"))
    await run_reply(off_brain)
    off_msgs = reply_calls(off_brain)[0]["msgs"]

    RECORDS.clear()
    web = FakeWeb()
    brain = FakeBrain(tool_plan_cfg=config("execute"), plan_text=GOOD_PLAN)
    text = await run_with_web(brain, web)
    ok(text == "主回复正文", "5 主回复照常返回")
    ok(web.calls == [("web_search", {"query": "KPL 今天 赛程"})], "5 执行了一次 web_search")
    ok(web.contexts == [GID], "5 执行前绑定了当前群")
    ok(web.group_at_execute == [GID], "5 execute 一进来看到的就是本群（无串群窗口）")
    ok(len(RECORDS) == 1 and RECORDS[0]["kind"] == "toolplan"
       and RECORDS[0]["tool_plan"]["mode"] == "execute", "5 记录仍是 toolplan，mode=execute")

    msgs = reply_calls(brain)[0]["msgs"]
    ev, rest = split_evidence(msgs)
    ok(len(ev) == 1, "5 主回复里恰好多了一条证据 system 消息")
    ok("今晚 19:00 开打" in ev[0]["content"], "5 证据里有工具结果正文")
    ok(rest == off_msgs, "5 去掉证据后主回复 msgs 与 off **逐字相同**")
    ok(tx.EVIDENCE_HEADER in str(msgs[-2]["content"] or ""), "5 证据紧挨在 user 消息之前")
    ok(msgs[-1]["role"] == "user" and msgs[-1]["content"] == (SPEAKER + "：" + QUESTION),
       "5 当前用户消息完整、未被改动")
    kw = reply_calls(brain)[0]["kw"]
    ok(bool(kw.get("tools")) and kw.get("tool_choice") == "auto",
       "5 主回复**仍然挂 tools**（tools=None 属阶段 C，本阶段不做）")

    # 空计划（need_tools=false）-> 不执行、不加证据
    web = FakeWeb()
    brain = FakeBrain(tool_plan_cfg=config("execute"), plan_text=EMPTY_PLAN)
    await run_with_web(brain, web)
    ok(web.calls == [] and reply_calls(brain)[0]["msgs"] == off_msgs,
       "5 need_tools=false：不执行、主线不变")


# ---------------------------------------------------------------- 6. 没有目录

async def case_no_catalog():
    print("\n6) web_search 未启用：search 直连仍可用（A7）-> 规划照跑，shadow 不执行")
    RECORDS.clear()
    web = FakeWeb(defs=[])                       # build_tools() 为空 = ai.search 没开
    brain = FakeBrain(tool_plan_cfg=config("shadow"), plan_text=GOOD_PLAN)
    text = await run_with_web(brain, web)
    ok(text == "主回复正文", "6 回复照常")
    ok([c["kind"] for c in brain.chat_calls] == ["toolplan", "reply"],
       "6 规划照跑（search 直连不依赖 web_search 是否启用）")
    ok(web.calls == [], "6 shadow 不执行 web_search")
    ok(len(RECORDS) == 1 and RECORDS[0]["kind"] == "toolplan", "6 只留一条规划记录")


# ---------------------------------------------------------------- 7. plan_tools 直测

class _Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, resp, kind, **kw):
        self.calls.append((kind, dict(kw)))


async def case_plan_tools_direct():
    print("\n7) plan_tools 直测：坏 JSON / 超时 / 异常 / 合法 / 空计划 / 无目录")
    cat = tp.normalize_catalog_safe([tp.ToolDescriptor(
        name="web_search", description="联网搜索",
        parameters={"type": "object", "properties": {"query": {"type": "string"}},
                    "required": ["query"]})])
    ok(len(cat) == 1, "7 目录归一成功")
    ok(tp.normalize_catalog_safe([]) == (), "7 空目录 -> ()（不抛）")

    records, usage = [], _Recorder()

    async def chat_ok(msgs, **kw):
        return _Resp(GOOD_PLAN), {"model": "m-small", "name": "p-small"}

    deps = tp.ToolPlanDeps(chat=chat_ok, config=config("shadow"), catalog=cat,
                           record=lambda **f: records.append(f), record_usage=usage)
    ctx = tp.PreflightContext(question=QUESTION, group_id=GID, speaker=SPEAKER)
    plan = await tp.plan_tools(ctx, deps=deps)
    ok(plan.status == "ok" and plan.tool_names == ["web_search"], "7 合法计划 -> status=ok")
    ok(len(records) == 1 and records[0]["ok"] is True, "7 写了一条成功记录")
    ok(records[0]["usage"] == {"prompt": 11, "completion": 7, "total": 18},
       "7 记录带 usage（与 kbplan 同形）")
    ok(usage.calls == [("toolplan", {"group_id": GID, "speaker": SPEAKER,
                                     "model": "m-small", "provider": "p-small",
                                     "ok": True, "error": ""})], "7 用量记了 kind=toolplan")

    async def chat_empty(msgs, **kw):
        return _Resp(EMPTY_PLAN), {"model": "m", "name": "p"}

    records.clear()
    plan = await tp.plan_tools(ctx, deps=tp.ToolPlanDeps(
        chat=chat_empty, config=config("shadow"), catalog=cat,
        record=lambda **f: records.append(f)))
    ok(plan.status == "empty" and plan.valid and plan.calls == [],
       "7 need_tools=false -> empty 且合法")

    async def chat_noisy(msgs, **kw):
        # 前后带说明文字（模型常见毛病）：容错解析要把它们剥掉，正文仍按契约校验
        return _Resp("先想一想：\n" + GOOD_PLAN + "\n以上"), {"model": "m", "name": "p"}

    records.clear()
    plan = await tp.plan_tools(ctx, deps=tp.ToolPlanDeps(
        chat=chat_noisy, config=config("shadow"), catalog=cat,
        record=lambda **f: records.append(f)))
    ok(plan.status == "ok" and plan.fence_stripped is True,
       "7 前后有字也能解析（P3 容错）")
    ok(records[0]["tool_plan"]["fence_stripped"] is True, "7 记录里标了 fence_stripped")

    async def chat_missing(msgs, **kw):
        return _Resp('{"need_tools": true}'), {"model": "m", "name": "p"}

    plan = await tp.plan_tools(ctx, deps=tp.ToolPlanDeps(
        chat=chat_missing, config=config("shadow"), catalog=cat,
        record=lambda **f: records.append(f)))
    ok(plan.status == "invalid" and plan.error_code == "calls_required",
       "7 缺字段 -> invalid（fail-closed）")

    async def chat_slow(msgs, **kw):
        await asyncio.sleep(1.0)
        return _Resp(GOOD_PLAN), {"model": "m", "name": "p"}

    records.clear()
    t0 = time.perf_counter()
    plan = await tp.plan_tools(ctx, deps=tp.ToolPlanDeps(
        chat=chat_slow, config=config("shadow", timeout=0.05), catalog=cat,
        record=lambda **f: records.append(f)))
    ok(plan.status == "invalid" and plan.error_code == tp.ERR_TIMEOUT, "7 超时 -> timeout")
    ok(time.perf_counter() - t0 < 0.9, "7 超时真的掐断了（没等满 1 秒）")
    ok(records[0]["ok"] is False, "7 超时记录 ok=False")

    async def chat_raise(msgs, **kw):
        raise RuntimeError("provider down")

    records.clear()
    plan = await tp.plan_tools(ctx, deps=tp.ToolPlanDeps(
        chat=chat_raise, config=config("shadow"), catalog=cat,
        record=lambda **f: records.append(f)))
    ok(plan.status == "invalid" and plan.error_code == tp.ERR_PLANNER_ERROR,
       "7 异常 -> planner_error（不向上抛）")

    async def chat_never(msgs, **kw):
        raise AssertionError("没有目录时不该调模型")

    records.clear()
    plan = await tp.plan_tools(ctx, deps=tp.ToolPlanDeps(
        chat=chat_never, config=config("shadow"), catalog=(),
        record=lambda **f: records.append(f)))
    ok(plan.status == "invalid" and plan.error_code == tp.ERR_NO_CATALOG, "7 无目录 -> no_catalog")
    ok(records == [], "7 无目录 -> 不写记录（没发生的事不记）")

    plan = await tp.plan_tools(tp.PreflightContext(question="  "), deps=tp.ToolPlanDeps(
        chat=chat_ok, config=config("shadow"), catalog=cat))
    ok(plan.error_code == tp.ERR_NO_QUESTION, "7 空问题 -> no_question（不发请求）")


# ---------------------------------------------------------------- 8. 记录层口径

async def case_record_contract():
    print("\n8) 记录口径：kind=toolplan、reason/memory_candidates 有界、不落候选正文")
    RECORDS.clear()
    payload = json.dumps({
        "need_tools": False,
        "memory_candidates": [{"claim": "c" * 500, "quote": "q" * 500}],
        "reason": "r" * 500}, ensure_ascii=False)
    brain = FakeBrain(tool_plan_cfg=config("shadow"), plan_text=payload)
    await run_with_web(brain, FakeWeb())
    rec = RECORDS[0]
    ok(rec["kind"] == "toolplan", "8 kind=toolplan")
    ok(rec["tool_plan"]["reason"] == ("r" * 200), "8 reason 截到 200 字")
    ok(rec["tool_plan"]["memory_candidates"] == 1, "8 记忆候选只记条数（不落结构化正文）")
    ok("claim" not in json.dumps(rec["tool_plan"], ensure_ascii=False),
       "8 记录的结构化字段里没有候选正文")
    ok(len(rec["reply"]) <= 800, "8 模型原始返回截到 800 字（排障用，但有界）")
    ok(isinstance(rec["msgs"], list) and bool(rec["msgs"]), "8 记录带 messages（网页可回看）")
    ok(rec["chars"] > 0 and rec["elapsed"] >= 0, "8 记录带 chars/elapsed")


async def main():
    await case_off()
    await case_shadow()
    await case_budget()
    await case_failclosed()
    await case_execute()
    await case_no_catalog()
    await case_plan_tools_direct()
    await case_record_contract()

    print("\n".join("  [OK] " + n for n in OK))
    if BAD:
        print("\n".join("  [FAIL] " + n for n in BAD))
        print("\n[FAIL] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)))
        return 1
    print("\n[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
