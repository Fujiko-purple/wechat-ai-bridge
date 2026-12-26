# -*- coding: utf-8 -*-

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("WXBOT_TEST", "1")
os.environ.setdefault("WXBOT_DATA_ROOT", tempfile.mkdtemp(prefix="wxb-tool-exec-"))

from llm import tool_exec as tx                                   # noqa: E402
from llm.tool_plan_contract import ToolCall                            # noqa: E402

OK, BAD = [], []


def ok(cond, name):
    (OK if cond else BAD).append(name)


def calls(*items):
    return [ToolCall(name, args) for name, args in items]


class FakeWebTools:
    """假 web_tools：set_context 记群；execute 第一句（同步区）就读当前群。"""

    def __init__(self, result=None, exc=None, bind_exc=None):
        self.result = {"ok": True, "text": "3:1 赢了"} if result is None else result
        self.exc = exc
        self.bind_exc = bind_exc
        self.contexts = []
        self.calls = []
        #: execute **开始执行时**看到的群（还没 await 任何东西）——用来证明两者之间没有 await
        self.group_seen_at_execute = []
        self._current = "<unset>"

    def set_context(self, group_id=""):
        if self.bind_exc is not None:
            raise self.bind_exc
        self.contexts.append(group_id)
        self._current = group_id

    async def execute(self, name, arguments):
        # 第一句必须在任何 await 之前：此刻的群上下文就是 set_context 刚设的那个
        self.group_seen_at_execute.append(self._current)
        self.calls.append((name, dict(arguments or {})))
        if self.exc is not None:
            raise self.exc
        return self.result


class FakeRegistry:
    """假公共工具注册表（search）：dispatch 不抛，返回 {ok, result}。"""

    def __init__(self, result=None):
        self.result = ({"ok": True, "result": {"text": "检索结果：上道", "count": 1}}
                       if result is None else result)
        self.calls = []

    async def dispatch(self, name, args=None, account_id=None, **kwargs):
        self.calls.append((name, dict(args or {}), account_id, dict(kwargs)))
        return self.result


def deps_for(web, registry=None, **kw):
    events = []
    deps = tx.ToolExecDeps(web_tools=web, registry=registry or FakeRegistry(),
                           record_events=events.append, **kw)
    return deps, events


async def case_whitelist():
    print("\n1) 白名单：只执行 web_search；kb/search/summary 拒绝且不执行")
    web = FakeWebTools()
    deps, events = deps_for(web, max_calls=2)
    out = await tx.run_readonly(calls(("web_search", {"query": "KPL 决赛"})),
                                group_id="G1", account_id="A1", deps=deps)
    ok(len(out) == 1 and out[0].ok, "1 web_search 执行成功")
    ok(web.calls == [("web_search", {"query": "KPL 决赛"})], "1 后端收到的 name/args 正确")
    ok(out[0].text == "3:1 赢了" and out[0].source == "web", "1 结果进 ToolEvidence")
    ok(len(events) == 1 and events[0][0]["name"] == "web_search", "1 写了一条 tool_events")

    # search 现在**在**只读阶段白名单里（方案 A：search + web_search）
    web = FakeWebTools()
    reg = FakeRegistry()
    deps, events = deps_for(web, registry=reg, max_calls=2)
    out = await tx.run_readonly(calls(("search", {"query": "上道 是什么"})),
                                group_id="G1", account_id="A1", deps=deps)
    ok(len(out) == 1 and out[0].ok and "上道" in out[0].text, "1 search 走注册表并返回正文")
    ok(out[0].source == "registry", "1 search 的 source=registry")
    ok(reg.calls == [("search", {"query": "上道 是什么"}, "A1", {"group_id": "G1"})],
       "1 群/账号由执行层注入（模型给的 args 原样、不被覆盖）")
    ok(web.calls == [], "1 search 不碰 web_tools")

    for name in ("kb", "summary"):
        web = FakeWebTools()
        deps, events = deps_for(web)
        out = await tx.run_readonly(calls((name, {"query": "x"})), group_id="G1", deps=deps)
        ok(len(out) == 1 and not out[0].ok, "1 %s 被拒（ok=False）" % name)
        ok(out[0].code == tx.ERR_NOT_WHITELISTED, "1 %s 拒绝码 = tool_not_whitelisted" % name)
        ok(web.calls == [] and web.contexts == [], "1 %s **没有**碰到后端（不执行）" % name)
        ok(len(events) == 1 and events[0][0]["ok"] is False, "1 %s 拒绝也留痕" % name)


async def case_write_denied():
    print("\n2) 写操作：save_memory 即使在白名单里也拒绝")
    web = FakeWebTools()
    deps, events = deps_for(web, whitelist=("web_search", "save_memory"))
    out = await tx.run_readonly(calls(("save_memory", {"title": "x", "content": "y"})),
                                group_id="G1", deps=deps)
    ok(not out[0].ok and out[0].code == tx.ERR_WRITE_ACTION_DENIED,
       "2 save_memory -> write_action_denied")
    ok(web.calls == [], "2 写操作**完全没有**被执行")
    ok(not tx.render_evidence_block(out), "2 失败证据不进主回复")


async def case_scope_denied():
    print("\n3) 跨群：args 带 group_id / account_id -> scope_denied，不执行")
    for key in ("group_id", "account_id", "tenant_scope"):
        web = FakeWebTools()
        deps, _ = deps_for(web)
        out = await tx.run_readonly(
            calls(("web_search", {"query": "x", key: "OTHER@chatroom"})),
            group_id="G1", deps=deps)
        ok(not out[0].ok and out[0].code == tx.ERR_SCOPE_DENIED,
           "3 %s -> scope_denied" % key)
        ok(web.calls == [], "3 %s：后端一次都没被调用（跨群数据不外泄）" % key)


async def case_group_binding():
    print("\n4) 群绑定：set_context(本群) -> execute，中间没有 await")
    web = FakeWebTools()
    deps, _ = deps_for(web)
    await tx.run_readonly(calls(("web_search", {"query": "x"})), group_id="G-abc", deps=deps)
    ok(web.contexts == ["G-abc"], "4 set_context 收到当前群")
    ok(web.group_seen_at_execute == ["G-abc"],
       "4 execute 一进来就看到本群（证明 set_context 与 execute 之间没有 await）")

    # 反向证明：如果中间插一个 await，另一任务能在窗口里改掉全局群 -> execute 会看到别的群。
    # 这里用两个任务交叉跑，断言每个任务自己的 execute 看到的都是自己的群。
    web = FakeWebTools()
    deps, _ = deps_for(web)

    async def one(gid):
        return await tx.run_readonly(calls(("web_search", {"query": gid})),
                                     group_id=gid, deps=deps)

    await asyncio.gather(one("G-A"), one("G-B"))
    ok(web.group_seen_at_execute == ["G-A", "G-B"],
       "4 两个群交叉：各自 execute 看到的都是自己的群（无串群窗口）")


async def case_max_calls():
    print("\n5) 上限：默认 2（A4）-> 三个调用只跑前两个")
    web = FakeWebTools()
    deps, events = deps_for(web)
    ok(deps.max_calls == 2, "5 默认 max_calls=2（A4：search + web_search 两个工具）")
    out = await tx.run_readonly(calls(("web_search", {"query": "a"}),
                                      ("web_search", {"query": "b"}),
                                      ("web_search", {"query": "c"})),
                                group_id="G1", deps=deps)
    ok(len(out) == 2 and len(web.calls) == 2, "5 三个调用 -> 只执行前 2 个")
    ok(len(events) == 2, "5 只记 2 条事件（没执行的调用不留假事件）")
    big = tx.ToolExecDeps(web_tools=FakeWebTools(), max_calls=99)
    ok(big.max_calls == tx.MAX_CALLS, "5 max_calls 被夹紧到契约上限 2")


async def case_failures():
    print("\n6) 失败：抛异常 / ok=False 都变成 ToolEvidence，绝不向上抛")
    web = FakeWebTools(exc=RuntimeError("连接超时"))
    deps, events = deps_for(web)
    out = await tx.run_readonly(calls(("web_search", {"query": "x"})), group_id="G1", deps=deps)
    ok(len(out) == 1 and not out[0].ok, "6 异常 -> ok=False")
    ok(out[0].code == tx.ERR_TOOL_FAILED and "连接超时" in out[0].error, "6 错误原因保留")
    ok(events[0][0]["ok"] is False and "连接超时" in events[0][0]["error"], "6 失败也留痕")

    web = FakeWebTools(result={"ok": False, "error": "没有可用的搜索链", "code": "no_chain"})
    deps, _ = deps_for(web)
    out = await tx.run_readonly(calls(("web_search", {"query": "x"})), group_id="G1", deps=deps)
    ok(not out[0].ok and out[0].code == "no_chain", "6 后端 ok=False -> 原样保留 code")
    ok(not tx.render_evidence_block(out), "6 失败证据不注入主回复")

    # 后端没接线（web_tools=None）-> fail-closed
    deps, _ = deps_for(None)
    out = await tx.run_readonly(calls(("web_search", {"query": "x"})), group_id="G1", deps=deps)
    ok(not out[0].ok and out[0].code == tx.ERR_TOOL_UNAVAILABLE, "6 未接线 -> tool_unavailable")

    # 绑群失败 -> 不执行
    web = FakeWebTools(bind_exc=RuntimeError("boom"))
    deps, _ = deps_for(web)
    out = await tx.run_readonly(calls(("web_search", {"query": "x"})), group_id="G1", deps=deps)
    ok(not out[0].ok and out[0].code == tx.ERR_BIND_FAILED, "6 绑群失败 -> context_bind_failed")
    ok(web.calls == [], "6 绑群失败时**不执行**（宁可没证据，不能不懂群就查）")


async def case_truncate_and_events():
    print("\n7) 截断 + 事件形状")
    long_text = "长" * 10000
    web = FakeWebTools(result={"ok": True, "text": long_text})
    deps, events = deps_for(web, max_chars=500)
    out = await tx.run_readonly(calls(("web_search", {"query": "x"})), group_id="G1", deps=deps)
    ok(len(out[0].text) == 500, "7 正文截到 max_chars")
    ok(out[0].result_chars == 500, "7 result_chars = 截断后长度")
    ok(out[0].raw_chars == 10000, "7 raw_chars = 工具原始返回字数（面板显示用）")
    ok(len(tx.render_evidence_block(out, limit=500)) < 700, "7 证据块也受 limit 约束")
    ev = events[0][0]
    ok(set(ev) >= {"name", "ms", "ok", "error", "args_chars", "result_chars", "raw_chars",
                    "args", "text"},
       "7 tool_events 形状包含可回看的参数/结果")
    # 🔴 2026-12-06（用户：「不要截断，有多少内容就完整展示」）：事件存**全文**（10000 字），
    #    进 prompt 的那份仍受 max_chars 约束（500）—— 两件事分开。
    ok(ev.get("text") == long_text and len(ev.get("text") or "") == 10000,
       "7 事件存完整原文（10000 字全在；进 prompt 的仍是 500 字）")
    ok(ev.get("args") == {"query": "x"}, "7 事件保留调用参数")

    # 事件记录器自己炸了 -> 不影响结果
    def boom(_events):
        raise RuntimeError("记录炸了")
    deps = tx.ToolExecDeps(web_tools=FakeWebTools(), record_events=boom)
    out = await tx.run_readonly(calls(("web_search", {"query": "x"})), group_id="G1", deps=deps)
    ok(out[0].ok, "7 记录失败不影响执行结果")


async def case_event_keeps_full_result():
    print("\n7a) 事件正文不再有任何字数上限（面板「记录」要能看全）")
    # 🔴 2026-12-06（用户）：「不要搞这种截断 有多少内容就完整展示出来」。
    #    以前 to_event() 砍到 2000 -> 面板正文半句话断掉；现在记录存全文（raw_text），不设上限。
    body = "字" * 4000
    web = FakeWebTools(result={"ok": True, "text": body})
    deps, events = deps_for(web)                       # 默认 max_chars=4000
    out = await tx.run_readonly(calls(("web_search", {"query": "x"})), group_id="G1", deps=deps)
    ev = events[0][0]
    ok(ev.get("result_chars") == 4000, "7a result_chars=4000（在 max_chars 上限内）")
    ok(len(ev.get("text") or "") == 4000,
       "7a 事件保留全量 4000 字（以前只到 2000，面板正文在半句话处断掉）")
    _big = tx.ToolEvidence(name="web_search", ok=True, text="字" * 30000).to_event()
    ok(len(_big["text"]) == 30000, "7a 记录**不设字数上限**（30000 字也全存，用户要求完整展示）")


async def case_search_provider():
    print("\n7b) web_search 实际搜索商写入 tool_events")
    web = FakeWebTools(result={
        "ok": True, "text": "搜索结果",
        "data": {"count": 2, "provider": "tavily",
                 "model": "gemini-search", "strategy": "native"},
    })
    deps, events = deps_for(web)
    out = await tx.run_readonly(calls(("web_search", {"query": "x"})), group_id="G1", deps=deps)
    ev = events[0][0]
    ok(out[0].ok, "7b 搜索成功")
    ok(ev.get("provider") == "tavily", "7b tool_event 带实际搜索商")
    ok(ev.get("search_model") == "gemini-search", "7b tool_event 带搜索模型")
    ok(ev.get("strategy") == "native", "7b tool_event 带搜索策略")


async def case_evidence_block():
    print("\n8) 证据块：只注入成功的正文")
    good = tx.ToolEvidence(name="web_search", ok=True, text="比分 3:1", ms=12.0)
    bad = tx.ToolEvidence(name="web_search", ok=False, error="超时")
    block = tx.render_evidence_block([bad, good])
    ok(block.startswith(tx.EVIDENCE_HEADER), "8 有标题（明确这是系统查的）")
    ok("【工具结果 · web_search】" in block and "比分 3:1" in block, "8 成功证据进正文")
    ok("超时" not in block, "8 失败证据不进正文")
    ok(tx.render_evidence_block([bad]) == "", "8 全失败 -> 空串（主回复一个字节都不加）")
    ok(tx.render_evidence_block([]) == "", "8 没有证据 -> 空串")
    ok("…（已截断）" in tx.render_evidence_block([tx.ToolEvidence(name="web_search", ok=True,
                                                                 text="x" * 100)], limit=10),
       "8 截断有明确标记")


async def case_edges():
    print("\n9) 边界：空调用 / 空名字 / 非 mapping 参数")
    web = FakeWebTools()
    deps, events = deps_for(web)
    ok(await tx.run_readonly([], group_id="G1", deps=deps) == [], "9 空 calls -> 空结果")
    ok(events == [], "9 没执行就**不写**工具事件")
    out = await tx.run_readonly([SimpleNamespace(name="", args={})], group_id="G1", deps=deps)
    ok(not out[0].ok and out[0].code == tx.ERR_ARGS_INVALID, "9 空工具名 -> args_invalid")
    web = FakeWebTools()
    deps, _ = deps_for(web)
    out = await tx.run_readonly([SimpleNamespace(name="web_search", args="not-a-dict")],
                                group_id="G1", deps=deps)
    ok(out[0].ok and web.calls == [("web_search", {})], "9 非 dict 参数按空对象处理（不炸）")


async def case_direct_search():
    print("\n10) A7：注入 direct_search -> search 走直连，不碰注册表")
    reg = FakeRegistry()
    seen = []

    async def direct(q):
        seen.append(q)
        return "直连正文：" + q

    deps = tx.ToolExecDeps(web_tools=FakeWebTools(), registry=reg, direct_search=direct)
    out = await tx.run_readonly(calls(("search", {"query": "上道"})), group_id="G1",
                                account_id="A1", deps=deps)
    ok(out[0].ok and out[0].source == "direct" and "直连正文" in out[0].text,
       "10 search 走直连并返回正文")
    ok(seen == ["上道"] and reg.calls == [], "10 直连时**不调用**注册表（不触发 kb_plan）")

    async def boom(q):
        raise RuntimeError("检索炸了")

    deps2 = tx.ToolExecDeps(web_tools=FakeWebTools(), registry=reg, direct_search=boom)
    out2 = await tx.run_readonly(calls(("search", {"query": "x"})), group_id="G1", deps=deps2)
    ok(not out2[0].ok and out2[0].code == tx.ERR_TOOL_FAILED, "10 直连异常 -> tool_failed（不抛）")

    deps3 = tx.ToolExecDeps(web_tools=FakeWebTools(), registry=reg, direct_search=direct)
    out3 = await tx.run_readonly(calls(("search", {"query": "  "})), group_id="G1", deps=deps3)
    ok(not out3[0].ok and out3[0].code == tx.ERR_ARGS_INVALID, "10 空 query -> args_invalid")


async def main():
    await case_whitelist()
    await case_write_denied()
    await case_scope_denied()
    await case_group_binding()
    await case_max_calls()
    await case_failures()
    await case_truncate_and_events()
    await case_event_keeps_full_result()
    await case_search_provider()
    await case_evidence_block()
    await case_edges()
    await case_direct_search()

    print("\n".join("  [OK] " + n for n in OK))
    if BAD:
        print("\n".join("  [FAIL] " + n for n in BAD))
        print("\n[FAIL] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)))
        return 1
    print("\n[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
