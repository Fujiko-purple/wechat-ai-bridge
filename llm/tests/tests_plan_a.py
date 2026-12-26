# -*- coding: utf-8 -*-
"""llm/tests/tests_plan_a.py —— 方案 A 的四次调用（契约 09，2026-10-30，全 fake）。

一次成功轮：
  R1 粗检索（retrieval，不经 _chat）
  R2 工具规划（shared prefix + tools=[search, web_search]）
  R3 主回复（原结构；**不挂 tools / tool_choice**）
  R4 发送后记忆判断（shared prefix + 工具结果 + 回复 + 记忆标准；tools=[save_memory]）

验收点（09 §9）：
  1. R2/R4 共享前缀逐字节一致（阶段尾段除外）；
  2. R2 只能 search/web_search，R4 只能 save_memory；
  3. R3 请求里没有 tools / tool_choice；
  4. R2/R4 空输出合法（不产生工具调用，也不算失败）；
  5. 发送失败 -> R4 不执行；
  6. 旧 memory_close_sys 不再被消费（记忆标准是唯一源）。

跑法：python -m llm.tests.tests_plan_a
"""
import asyncio
import copy
import json
import logging
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("WXBOT_TEST", "1")
_TMP = tempfile.mkdtemp(prefix="wxb-plan-a-")
os.environ.setdefault("WXBOT_DATA_ROOT", str(Path(_TMP) / "data"))

import llm.brain as brain_mod                                   # noqa: E402
import llm.web_tools as web_tools_mod                           # noqa: E402
from chat.turn_finish import TurnFinishDeps, finish_turn        # noqa: E402
from llm import preflight                                       # noqa: E402
from llm import tool_plan as tp                                 # noqa: E402
from llm.brain import Brain                                     # noqa: E402
from memory import worker as mw                                 # noqa: E402
from prompts import prompt_log                                  # noqa: E402

RECORDS = []


def _capture_record(**fields):
    RECORDS.append(dict(fields))

OK, BAD = [], []
QUESTION = "上道是啥？"
SPEAKER = "alice"
GID = "G-plan-a@chatroom"


def ok(cond, name):
    (OK if cond else BAD).append(name)


# ---------------------------------------------------------------- 假对象

class Msg:
    def __init__(self, content="", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls


class Resp:
    def __init__(self, content="", calls=None):
        self.choices = [type("C", (), {"message": Msg(content, calls),
                                       "finish_reason": "tool_calls" if calls else "stop"})()]
        self.usage = type("U", (), {"prompt_tokens": 3, "completion_tokens": 4,
                                    "total_tokens": 7})()


def tc(name, args):
    return type("TC", (), {"id": "c-" + name,
                           "function": type("F", (), {"name": name,
                                                      "arguments": json.dumps(args, ensure_ascii=False)})()})()


class StubRetriever:
    """R1：返回带第一部分的 context 与细检索文本（给共享前缀用）。"""

    def __init__(self):
        self.calls = 0

    async def retrieve(self, req):
        self.calls += 1
        return type("R", (), {
            "text": "【你记得的事】\n上道 = 懂规矩、会来事。",
            "items": [], "plan": {"need": True, "keywords": ["上道"]},
            "trace": {"items_count": 1}, "degraded": False, "error_code": ""})()


class FakeWeb:
    def __init__(self):
        self.calls = []

    def build_tools(self, default_city=""):
        return [{"type": "function",
                 "function": {"name": "web_search", "description": "联网搜索",
                              "parameters": {"type": "object",
                                             "properties": {"query": {"type": "string"}}}}}]

    def set_context(self, group_id=""):
        pass

    async def execute(self, name, arguments):
        self.calls.append((name, dict(arguments or {})))
        return {"ok": True, "text": "搜索结果：上道出自挑杯"}


class FakeRegistry:
    def __init__(self):
        self.calls = []

    def has_backend(self, name):
        return name == "search"

    async def dispatch(self, name, args=None, account_id=None, **kwargs):
        self.calls.append((name, dict(args or {}), dict(kwargs)))
        return {"ok": True, "result": {"text": "检索正文：上道 = 懂规矩"}}

    class DEFAULT_REGISTRY:
        @staticmethod
        def get(name):
            return None


class FakeBrain(Brain):
    """不跑 __init__：把 reply 需要的桩补齐；_chat 按 kind 分派（R2/R3/R4）。"""

    def __init__(self, *, r2=None, r4=None, reply_text="最终回复", mode="execute",
                 main_tools="none", memory_worker="auto"):
        self.store = None
        self.account_id = "acct"
        self.model = "fake-model"
        self.learn_enabled = True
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
        self.tool_plan_cfg = tp.ToolPlanConfig(mode=mode)
        self.main_reply_tools = str(main_tools)   # 方案 A：默认 none（R3 不挂工具）
        self.text_tools = "off"
        self.text_memory = "off"
        self._account_base_dir = ""
        # A6：memory_worker=on + R3 仍挂工具 -> 也要有共享前缀
        self._cfg = {} if str(memory_worker) == "auto" else {"memory_worker": str(memory_worker)}
        self.direct_queries = []                  # A7：直连检索收到的 query
        self.r2 = r2                            # R2 的假响应（None = 用默认 search 调用）
        self.r4 = r4                            # R4 的假响应（None = 默认 save_memory）
        self.reply_text = reply_text
        self.calls = []

    # ---- reply 依赖 ----
    def persona(self, group_id=""):
        return "人设{knowledge}{now}"

    def sticker_tags(self):
        return ""

    def _summary_window(self):
        return (48, 24)

    def _active_caps(self):
        return {"vision": True, "tool_calls": True}

    def _request_extra(self, purpose=""):
        return {}

    def _learn_tools(self):
        if self.main_reply_tools == "none":
            raise AssertionError("main_reply_tools=none 时不该调 _learn_tools")
        return [{"type": "function",
                 "function": {"name": "save_memory", "description": "记一条",
                              "parameters": {"type": "object", "properties": {}}}}]

    def load_knowledge(self, query, top_n=None, group_id="", speaker="", history=None,
                       kb_queries=None):
        """A7：直连检索的桩（同步；Brain._direct_search 会丢到线程里跑）。"""
        self.direct_queries.append(str(query))
        return "直连知识：上道 = 懂规矩（%s）" % query

    def _tools_mem_override(self, base_url="", model=""):
        return None

    def _record_usage(self, *a, **k):
        pass

    def _aux_chat(self, key, msgs, **kw):
        return self._chat(msgs, **kw)

    def _aux_model(self, key):
        return self.model

    async def _chat(self, msgs, *, kind="", group_id="", speaker="", **kw):
        self.calls.append({"kind": kind, "msgs": copy.deepcopy(msgs), "kw": dict(kw)})
        if kind == "toolplan":
            if self.r2 is not None:
                return self.r2
            return Resp("", [tc("search", {"query": "上道 是什么"})]), {"model": "m", "name": "f"}
        if kind == "memory_judge":
            if self.r4 is not None:
                return self.r4
            return Resp("", [tc("save_memory", {"subject": "上道", "kind": "群梗",
                                                "content": "上道就是懂规矩、会来事"})]), {
                "model": "m", "name": "f"}
        return Resp(self.reply_text), {"model": "m", "name": "f"}


class FakeStore:
    def __init__(self):
        self.rows = []

    def add_message(self, gid, msg):
        self.rows.append((gid, msg))
        return True


class PromptLog:
    def current_request_id(self):
        return brain_mod.prompt_log.current_request_id()


def make_st():
    return type("St", (), {"label": "群", "gid": GID, "history": []})()


def make_finish_deps(worker):
    return TurnFinishDeps(
        stickers=type("S", (), {"pick": staticmethod(lambda t: None),
                                "items": lambda self: [], "bump": staticmethod(lambda n: 0)})(),
        sender=None, store=FakeStore(), bot_name="小助手", self_wxid="wx",
        prompt_log=PromptLog(), next_reply_seq=lambda: 1, mark_sent=lambda *a: None,
        maybe_roll_summary=lambda st: asyncio.sleep(0), mark_replied=lambda *a: None,
        log=logging.getLogger("test"), memory_worker=worker)


def make_worker(brain):
    return mw.MemoryWorker(get_brain=lambda: brain, get_store=lambda: None,
                           get_cfg=lambda: {"main_reply_tools": "none"},
                           prompt_log=PromptLog())


async def run_turn(brain, *, sent_ok=True):
    """R1+R2 -> R3 -> 发送 -> R4（与生产调用顺序一致）。"""
    retriever = StubRetriever()
    orig = brain_mod.build_retriever
    orig_record = prompt_log.record
    RECORDS.clear()
    brain_mod.build_retriever = lambda brain=None: retriever
    prompt_log.record = _capture_record
    try:
        text = await brain.reply(QUESTION, SPEAKER, history=[{"role": "user", "content": "在吗"},
                                                             {"role": "assistant", "content": "在"}],
                                 group_id=GID, summary="之前聊过挑杯")
    finally:
        brain_mod.build_retriever = orig
        prompt_log.record = orig_record
    worker = make_worker(brain)
    await finish_turn(st=make_st(), speaker=SPEAKER, reply=text, question=QUESTION, uid="u1",
                      parts=[text], sent_ok=sent_ok, sent_ts=1, emo_tag="",
                      deps=make_finish_deps(worker))
    await mw.wait_pending(2.0)
    return text, retriever


def by_kind(brain, kind):
    return [c for c in brain.calls if c["kind"] == kind]


def user_text(call):
    return str(call["msgs"][-1]["content"])


# ---------------------------------------------------------------- 1. 四次调用

async def case_four_calls():
    print("\n1) 四次调用：R1 -> R2 -> R3 -> R4（R4 在发送成功之后）")
    mw.reset_state()
    brain = FakeBrain()
    web, reg = FakeWeb(), FakeRegistry()
    o = (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         __import__("app.tool_registry", fromlist=["x"]).has_backend,
         __import__("app.tool_registry", fromlist=["x"]).dispatch)
    tr = __import__("app.tool_registry", fromlist=["x"])
    web_tools_mod.build_tools = web.build_tools
    web_tools_mod.set_context = web.set_context
    web_tools_mod.execute = web.execute
    tr.has_backend = reg.has_backend
    tr.dispatch = reg.dispatch
    try:
        text, retriever = await run_turn(brain)
    finally:
        (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         tr.has_backend, tr.dispatch) = o
    ok(retriever.calls == 1, "1 R1 粗检索执行了 1 次（不经 _chat）")
    ok([c["kind"] for c in brain.calls] == ["toolplan", "reply", "memory_judge"],
       "1 模型调用顺序 = R2 -> R3 -> R4")
    ok(text == "最终回复", "1 主回复正文正常")
    ok(brain.direct_queries == ["上道 是什么"], "1 R2 的 search 走了直连检索（A7）")
    ok(reg.calls == [], "1 search **不再**走注册表（不触发 kb_plan 那次模型调用）")


# ---------------------------------------------------------------- 2. 工具与 R3

async def case_tools_and_r3():
    print("\n2) R2 tools=search+web_search；R4 tools=save_memory；R3 没有 tools/tool_choice")
    mw.reset_state()
    brain = FakeBrain()
    web, reg = FakeWeb(), FakeRegistry()
    tr = __import__("app.tool_registry", fromlist=["x"])
    o = (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         tr.has_backend, tr.dispatch)
    web_tools_mod.build_tools = web.build_tools
    web_tools_mod.set_context = web.set_context
    web_tools_mod.execute = web.execute
    tr.has_backend = reg.has_backend
    tr.dispatch = reg.dispatch
    try:
        await run_turn(brain)
    finally:
        (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         tr.has_backend, tr.dispatch) = o
    r2, r3, r4 = (by_kind(brain, "toolplan")[0], by_kind(brain, "reply")[0],
                  by_kind(brain, "memory_judge")[0])
    r2_tools = sorted(t["function"]["name"] for t in r2["kw"].get("tools") or [])
    ok(r2_tools == ["search", "web_search"], "2 R2 请求 tools = search + web_search")
    ok(r2["kw"].get("tool_choice") == "auto", "2 R2 tool_choice=auto")
    ok("tools" not in r3["kw"] and "tool_choice" not in r3["kw"], "2 R3 **没有** tools/tool_choice")
    r4_tools = [t["function"]["name"] for t in r4["kw"].get("tools") or []]
    ok(r4_tools == ["save_memory"], "2 R4 请求 tools = [save_memory]")
    ok(r3["msgs"][0]["role"] == "system" and "人设" in r3["msgs"][0]["content"],
       "2 R3 第一条仍是主回复人设（结构不变）")
    ok(r3["msgs"][-1]["role"] == "user" and r3["msgs"][-1]["content"].endswith(QUESTION),
       "2 R3 最后一条仍是当前用户问题")


# ---------------------------------------------------------------- 3. 共享前缀

async def case_shared_prefix():
    print("\n3) 共享前缀：R2/R4 逐字节一致，顺序沿用契约 §2")
    mw.reset_state()
    brain = FakeBrain()
    web, reg = FakeWeb(), FakeRegistry()
    tr = __import__("app.tool_registry", fromlist=["x"])
    o = (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         tr.has_backend, tr.dispatch)
    web_tools_mod.build_tools = web.build_tools
    web_tools_mod.set_context = web.set_context
    web_tools_mod.execute = web.execute
    tr.has_backend = reg.has_backend
    tr.dispatch = reg.dispatch
    try:
        await run_turn(brain)
    finally:
        (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         tr.has_backend, tr.dispatch) = o
    r2_text = user_text(by_kind(brain, "toolplan")[0])
    r4_text = user_text(by_kind(brain, "memory_judge")[0])
    prefix2 = r2_text.split("工具目录：")[0].rstrip()
    prefix4 = r4_text.split("【本轮工具结果】")[0].rstrip()
    ok(prefix2 == prefix4, "3 R2/R4 前缀逐字节一致")
    ok(prefix2.startswith(preflight.FIRST_TAG), "3 前缀从【第一部分】开始（群聊背景）")
    order = [prefix2.find(tag) for tag in preflight.SECTION_TAGS if tag in prefix2]
    ok(order == sorted(order) and len(order) >= 3, "3 前缀段落顺序 = 契约 §2（现有上下文顺序）")
    ok(preflight.SUMMARY_TAG in prefix2 and "之前聊过挑杯" in prefix2, "3 备忘在完整上下文之前")
    ok(preflight.FINE_TAG in prefix2 and "懂规矩" in prefix2, "3 细检索有界注入")
    ok(preflight.QUESTION_TAG in prefix2 and QUESTION in prefix2, "3 前缀带当前问题")
    ok(prefix2.rstrip().endswith(QUESTION) and preflight.QUESTION_TAG in prefix2,
       "3 当前问题在最后")


# ---------------------------------------------------------------- 4. 空输出合法

async def case_empty_outputs():
    print("\n4) R2/R4 空输出合法：不产生工具调用，也不算失败")
    mw.reset_state()
    brain = FakeBrain(r2=(Resp("", []), {"model": "m", "name": "f"}),
                      r4=(Resp("", []), {"model": "m", "name": "f"}))
    web, reg = FakeWeb(), FakeRegistry()
    tr = __import__("app.tool_registry", fromlist=["x"])
    o = (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         tr.has_backend, tr.dispatch)
    web_tools_mod.build_tools = web.build_tools
    web_tools_mod.set_context = web.set_context
    web_tools_mod.execute = web.execute
    tr.has_backend = reg.has_backend
    tr.dispatch = reg.dispatch
    try:
        text, _ = await run_turn(brain)
    finally:
        (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         tr.has_backend, tr.dispatch) = o
    ok(len(by_kind(brain, "toolplan")) == 1 and len(by_kind(brain, "memory_judge")) == 1,
       "4 空输出**仍然发生了模型调用**（不记成没调用）")
    ok(reg.calls == [] and web.calls == [], "4 R2 空输出 -> 不执行任何工具")
    ok(text == "最终回复", "4 R3 照常出字")
    plans = [r for r in RECORDS if r.get("kind") == "toolplan"]
    ok(len(plans) == 1, "4 R2 仍然留痕（不是没发生）")
    ok(plans and plans[0]["tool_plan"]["status"] == "empty",
       "4 记录里 status=empty（合法空输出）")
    ok(plans and plans[0]["tool_plan"]["error_code"] == "empty_output",
       "4 记录里有稳定短码 empty_output")
    ok(plans and plans[0]["ok"] is True, "4 空输出**不算失败**（ok=True）")


# ---------------------------------------------------------------- 5. 发送失败

async def case_send_failed():
    print("\n5) 发送失败 -> 第 4 次不执行")
    mw.reset_state()
    brain = FakeBrain()
    web, reg = FakeWeb(), FakeRegistry()
    tr = __import__("app.tool_registry", fromlist=["x"])
    o = (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         tr.has_backend, tr.dispatch)
    web_tools_mod.build_tools = web.build_tools
    web_tools_mod.set_context = web.set_context
    web_tools_mod.execute = web.execute
    tr.has_backend = reg.has_backend
    tr.dispatch = reg.dispatch
    try:
        await run_turn(brain, sent_ok=False)
    finally:
        (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         tr.has_backend, tr.dispatch) = o
    ok([c["kind"] for c in brain.calls] == ["toolplan", "reply"], "5 发送失败：没有 R4 调用")


# ---------------------------------------------------------------- 6. 白名单

async def case_r2_whitelist():
    print("\n6) R2 越权：模型要 kb -> 不执行（目录里没有）")
    mw.reset_state()
    brain = FakeBrain(r2=(Resp("", [tc("kb", {"query": "x"})]), {"model": "m", "name": "f"}))
    web, reg = FakeWeb(), FakeRegistry()
    tr = __import__("app.tool_registry", fromlist=["x"])
    o = (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         tr.has_backend, tr.dispatch)
    web_tools_mod.build_tools = web.build_tools
    web_tools_mod.set_context = web.set_context
    web_tools_mod.execute = web.execute
    tr.has_backend = reg.has_backend
    tr.dispatch = reg.dispatch
    try:
        text, _ = await run_turn(brain)
    finally:
        (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         tr.has_backend, tr.dispatch) = o
    ok(reg.calls == [] and web.calls == [], "6 kb 不在 R2 白名单 -> 一次都没执行")
    ok(text == "最终回复", "6 越权不影响回复")


async def case_r4_whitelist():
    print("\n7) R4 越权：模型要 web_search -> 只记拒收，不执行、不写库")
    mw.reset_state()
    brain = FakeBrain(r4=(Resp("", [tc("web_search", {"query": "x"})]), {"model": "m", "name": "f"}))
    summary = await mw.run_memory_close(
        question=QUESTION, reply="最终回复", group_id=GID, request_id="r-r4-bad",
        prefix="【当前用户问题】\n" + QUESTION,
        deps=mw.MemoryCloseDeps(chat=brain._chat, store=None,
                                prompt_log=PromptLog(), memory_target=lambda gid: "",
                                model="fake-model"))
    ok(summary["status"] == "ok" and summary["written"] == 0, "7 越权工具：一条都没写")
    ok(summary["rejected"] and summary["rejected"][0]["reason"] == "tool_not_whitelisted",
       "7 拒收原因 = tool_not_whitelisted（留痕）")
    ok([c["kind"] for c in brain.calls] == ["memory_judge"], "7 只跑了第 4 次")


# ---------------------------------------------------------------- 8. A4 两个工具

async def case_two_tools():
    print("\n8) A4：默认允许 2 个调用，执行器也真的跑两个")
    mw.reset_state()
    brain = FakeBrain(r2=(Resp("", [tc("search", {"query": "上道"}),
                                   tc("web_search", {"query": "KPL 决赛"})]),
                          {"model": "m", "name": "f"}))
    web, reg = FakeWeb(), FakeRegistry()
    tr = __import__("app.tool_registry", fromlist=["x"])
    o = (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         tr.has_backend, tr.dispatch)
    web_tools_mod.build_tools = web.build_tools
    web_tools_mod.set_context = web.set_context
    web_tools_mod.execute = web.execute
    tr.has_backend = reg.has_backend
    tr.dispatch = reg.dispatch
    try:
        text, _ = await run_turn(brain)
    finally:
        (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         tr.has_backend, tr.dispatch) = o
    ok(tp.DEFAULT_MAX_CALLS == 2, "8 R2 默认 max_calls=2（A4）")
    ok(brain.direct_queries == ["上道"], "8 第一个调用（search）执行了")
    ok(web.calls == [("web_search", {"query": "KPL 决赛"})], "8 第二个调用（web_search）也执行了")
    r3 = by_kind(brain, "reply")[0]
    joined = "\n".join(str(m.get("content") or "") for m in r3["msgs"])
    ok("直连知识" in joined and "搜索结果" in joined, "8 两条证据都进了 R3")


# ---------------------------------------------------------------- 9. A6 前缀

async def case_prefix_when_r4_on():
    print("\n9) A6：memory_worker=on 且 R3 仍挂工具 -> 也有共享前缀")
    mw.reset_state()
    brain = FakeBrain(main_tools="auto", memory_worker="on")
    web, reg = FakeWeb(), FakeRegistry()
    tr = __import__("app.tool_registry", fromlist=["x"])
    o = (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         tr.has_backend, tr.dispatch)
    web_tools_mod.build_tools = web.build_tools
    web_tools_mod.set_context = web.set_context
    web_tools_mod.execute = web.execute
    tr.has_backend = reg.has_backend
    tr.dispatch = reg.dispatch
    try:
        await run_turn(brain)
    finally:
        (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         tr.has_backend, tr.dispatch) = o
    r2 = by_kind(brain, "toolplan")[0]
    r4 = by_kind(brain, "memory_judge")[0]
    p2 = user_text(r2).split("工具目录：")[0]
    p4 = user_text(r4).split("【本轮工具结果】")[0]
    ok(p2 == p4 and p2.strip(), "9 R2/R4 前缀一致且非空（R3 挂工具也构造了）")
    ok(preflight.FIRST_TAG in p2, "9 前缀带群聊背景（第一部分）")


# ---------------------------------------------------------------- 10. A5 JSON 空计划

async def case_json_empty_plan():
    print("\n10) A5：JSON 空计划 -> 稳定短码 empty_output，不算失败")
    mw.reset_state()
    brain = FakeBrain(r2=(Resp('{"need_tools": false, "calls": []}'), {"model": "m", "name": "f"}))
    web, reg = FakeWeb(), FakeRegistry()
    tr = __import__("app.tool_registry", fromlist=["x"])
    o = (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         tr.has_backend, tr.dispatch)
    web_tools_mod.build_tools = web.build_tools
    web_tools_mod.set_context = web.set_context
    web_tools_mod.execute = web.execute
    tr.has_backend = reg.has_backend
    tr.dispatch = reg.dispatch
    try:
        await run_turn(brain)
    finally:
        (web_tools_mod.build_tools, web_tools_mod.set_context, web_tools_mod.execute,
         tr.has_backend, tr.dispatch) = o
    plans = [r for r in RECORDS if r.get("kind") == "toolplan"]
    ok(plans and plans[0]["tool_plan"]["status"] == "empty", "10 空计划 status=empty")
    ok(plans and plans[0]["tool_plan"]["error_code"] == "empty_output", "10 空计划有稳定短码")
    ok(plans and plans[0]["ok"] is True, "10 空计划不算失败")
    ok(web.calls == [] and brain.direct_queries == [], "10 空计划不执行任何工具")


# ---------------------------------------------------------------- 11. A8 剥掉 tools

async def case_tools_stripped():
    print("\n11) A8：模型不支持 tools -> R4 报 tools_stripped（不静默当空输出）")
    from llm import provider_loop as pl
    mw.reset_state()

    class StrippedBrain(FakeBrain):
        async def _chat(self, msgs, *, kind="", group_id="", speaker="", **kw):
            self.calls.append({"kind": kind, "msgs": copy.deepcopy(msgs), "kw": dict(kw)})
            if kind == "memory_judge":
                pl.note_tools_stripped("test:unsupported")   # 模拟 provider_loop 剥掉 tools
                return Resp("", []), {"model": "m", "name": "f"}
            return Resp(self.reply_text), {"model": "m", "name": "f"}

    brain = StrippedBrain()
    plog = []
    summary = await mw.run_memory_close(
        question=QUESTION, reply="最终回复", group_id=GID, request_id="r-stripped",
        prefix="【当前用户问题】\n" + QUESTION,
        deps=mw.MemoryCloseDeps(
            chat=brain._chat, store=None,
            prompt_log=type("P", (), {"record": lambda self, **kw: plog.append(kw)})(),
            memory_target=lambda gid: "", model="fake-model"))
    ok(summary["status"] == "error" and summary["error"] == "tools_stripped",
       "11 空输出 + tools 被剥 -> error/tools_stripped")
    ok(plog and plog[-1]["ok"] is False and plog[-1]["error"] == "tools_stripped",
       "11 记录里 ok=False / error=tools_stripped（可审计）")


async def main():
    await case_four_calls()
    await case_tools_and_r3()
    await case_shared_prefix()
    await case_empty_outputs()
    await case_send_failed()
    await case_r2_whitelist()
    await case_r4_whitelist()
    await case_two_tools()
    await case_prefix_when_r4_on()
    await case_json_empty_plan()
    await case_tools_stripped()

    print("\n".join("  [OK] " + n for n in OK))
    if BAD:
        print("\n".join("  [FAIL] " + n for n in BAD))
        print("\n[FAIL] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)))
        return 1
    print("\n[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
