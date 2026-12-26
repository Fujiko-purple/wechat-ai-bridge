# -*- coding: utf-8 -*-
"""app/tests_tool_backends.py —— 阶段 7：search / summary / kb 公共工具接活回归。

跑法：PYTHONUTF8=1 python -m app.tests_tool_backends
隔离：tempfile 数据根 + 临时 SQLite；不启动机器人、不连微信、不发消息；
      search 用假检索器（真 store.kb_search 取数，不调 LLM）。

覆盖：
  1. 绑定前 fail-closed：call_tool 抛/返回 backend_not_bound，管理台 wired=false
  2. 缺依赖不绑定：store/brain 为 None、store 缺方法 -> skipped + 原因
  3. 绑定 kb：真 store.kb_search，群范围 + 正文截断
  4. 绑定 summary：读 conv_summary / segs；无群/无摘要/读失败都返回空 + 原因，不抛
  5. 绑定 search：走 retrieval 契约（RetrieveResult.items），group/top_k/summary 透传
  6. 幂等：重复 bind_default_backends -> rebound（replace=True）
  7. brain._learn_tools()：只挂已接线的 search/summary/kb，schema 来自 DEFAULT_REGISTRY
  8. brain._run_memory_tools()：分发到 DEFAULT_REGISTRY.call_tool（mock 断言参数）
  9. 异常/未绑定/坏 JSON 不影响最终回复（仍返回第二跳内容）
 10. 账号隔离：ctx.account_id 原样传给注册表，不在后端里缓存
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
import types
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

_TMP = Path(tempfile.mkdtemp(prefix="tool-backends-"))
_OLD = {k: os.environ.get(k) for k in ("WXBOT_TEST", "WXBOT_DATA_ROOT", "WXBOT_LEGACY_ROOT")}
os.environ["WXBOT_TEST"] = "1"
os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "data")
os.environ["WXBOT_LEGACY_ROOT"] = str(_TMP / "legacy")
(_TMP / "legacy").mkdir(parents=True, exist_ok=True)

from app import tool_backends as tb                              # noqa: E402
from app import tool_registry as tr                             # noqa: E402
from llm.brain import Brain                                      # noqa: E402
from retrieval.contract import RetrieveResult                    # noqa: E402
from storage.store import Store                                  # noqa: E402

RESULTS = {"pass": 0, "fail": 0}
GID = "test-group@chatroom"
ACCT = "acct-test"


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def _restore_env():
    for key, old in _OLD.items():
        if old is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = old


# ------------------------------------------------------------------ 假对象
class FakeRetriever:
    """假检索器：用真 store.kb_search 取数，记录每次请求（不调 LLM）。"""

    def __init__(self, store):
        self.store = store
        self.requests = []

    async def retrieve(self, req):
        self.requests.append(req)
        rows = self.store.kb_search(req.query, limit=req.top_k or 8,
                                    group_id=req.group_id, enabled_only=True)
        items = []
        for i, row in enumerate(rows):
            items.append({
                "text": row["content"],
                "score": round(1.0 / (i + 1), 4),
                "source": "kb:" + row["category"],
                "entry_id": row["id"],
                "meta": {"title": row["title"], "category": row["category"],
                         "group_id": row["group_id"], "tags": row["tags"],
                         "rank": i + 1, "exact": False},
            })
        text = "\n\n".join(x["text"] for x in items)
        return RetrieveResult(items=items, text=text, trace={"impl": "fake"})


class Resp:
    class Choice:
        class Msg:
            content = "最终回复"
            tool_calls = None

        message = Msg()
        finish_reason = "stop"

    choices = [Choice()]
    usage = None


class FakeBrain(Brain):
    """不调 Brain.__init__（会建 client / 读账号目录），只补 _learn_tools 要用的属性。"""

    def __init__(self, store):
        self.store = store
        self.account_id = ACCT
        self.learn_enabled = False
        self.web_enabled = False
        self.default_city = "北京"
        self.learn_max_calls = 3
        self.model = "fake-model"
        self.sandbox_groups = set()
        self.chat_calls = 0

    async def _chat(self, *args, **kwargs):
        self.chat_calls += 1
        return Resp(), {"model": "fake-model", "name": "fake"}

    def _record_usage(self, *args, **kwargs):
        pass


def _tool_call(name, arguments):
    return types.SimpleNamespace(
        id="call-" + name,
        function=types.SimpleNamespace(name=name, arguments=arguments))


def _assistant(calls):
    return types.SimpleNamespace(content="", tool_calls=calls)


async def main_async():
    print("=" * 72)
    print("阶段 7 公共工具接活：search / summary / kb")
    print("=" * 72)

    store = Store(str(_TMP / "bot.db"))
    kb_id = store.kb_add("作品设定", "小助手 · 设定",
                         "小助手是群里的机器人，负责陪聊和查资料。",
                         tags="助手,机器人")
    store.kb_add("群里的梗", "上道", "上道的意思是懂规矩、会来事。", tags="梗")
    store.kb_add("群知识", "实验群专属词", "实验群专属知识：只有本群能查到的暗号。",
                 group_id=GID, tags="实验群")
    store.kb_add("作品设定", "长正文", "长" * 700, tags="长")
    store.kv_set("conv_summary:" + GID, "之前聊过小助手和上道。")
    store.kv_set("conv_summary_segs:" + GID, json.dumps(["之前聊过小助手和上道。"],
                                                        ensure_ascii=False))
    brain = FakeBrain(store)

    # ============ 1. 绑定前 fail-closed ============
    print("\n1) 绑定前：三个工具 fail-closed（backend_not_bound）")
    tr.reset()
    for name, args in (("search", {"query": "助手"}),
                       ("summary", {}),
                       ("kb", {"query": "助手"})):
        res = await tr.dispatch(name, args, ACCT)
        check(res["ok"] is False and res["code"] == "backend_not_bound",
              "%s 未绑定 -> backend_not_bound（实际 %s）" % (name, res.get("code")))
    rows = {x["name"]: x for x in tr.describe(ACCT)["groups"]["public"]}
    check(rows["search"]["wired"] is False and rows["summary"]["wired"] is False
          and rows["kb"]["wired"] is False, "管理台描述：三个 wired=false")
    check(rows["search"]["wire_reason"] == "backend_not_bound"
          and rows["summary"]["wire_reason"] == "backend_not_bound"
          and rows["kb"]["wire_reason"] == "backend_not_bound",
          "管理台描述：wire_reason=backend_not_bound（不假装已接线）")
    check(tr.describe(ACCT)["counts"]["executable"] == 3,
          "有账号 executable=3（games/persona/stickers，三个工具仍未接线）")
    check(brain._learn_tools() is None, "未接线 + learn/web 关 -> _learn_tools()=None（不送死工具）")

    info = tb.bind_default_backends()
    check(info["bound"] == [] and info["executable"] == 0,
          "无依赖调用 -> 一个都没绑")
    reasons = {x["name"]: x["reason"] for x in info["skipped"]}
    check(reasons.get("kb") == "store_missing"
          and reasons.get("summary") == "store_missing"
          and reasons.get("search") == "brain_missing",
          "无依赖原因：kb/summary=store_missing，search=brain_missing")
    check(tr.has_backend("kb") is False and tr.has_backend("summary") is False
          and tr.has_backend("search") is False, "失败后仍然没有绑定（fail-closed）")

    # ============ 2. 缺依赖 / 缺方法 ============
    print("\n2) 部分依赖：只绑 store 能提供的；缺方法的跳过")
    info = tb.bind_default_backends(store=store)
    check(set(info["bound"]) == {"kb", "summary"}, "只有 store -> 绑定 kb/summary")
    check(tr.has_backend("search") is False, "没有 brain -> search 仍未绑定")
    check({x["name"]: x["reason"] for x in info["skipped"]}.get("search") == "brain_missing",
          "search 跳过原因 = brain_missing")
    kb_res = await tr.call_tool("kb", {"query": "助手", "top_k": 3}, ACCT)
    check(isinstance(kb_res, dict) and kb_res["count"] >= 1,
          "只绑 store 时 kb 已经能真查")

    class BareStore:
        pass

    tr.reset()
    info = tb.bind_default_backends(store=BareStore(), brain=brain)
    reasons = {x["name"]: x["reason"] for x in info["skipped"]}
    check(reasons.get("kb") == "store_missing_kb_search", "store 缺 kb_search -> kb 跳过")
    check(reasons.get("summary") == "store_missing_kv_get", "store 缺 kv_get -> summary 跳过")
    check(reasons.get("search") == "store_missing_kb_search", "search 也要求 kb_search -> 跳过")
    check(info["executable"] == 0, "方法缺失时一个都不绑（不造假后端）")

    # ============ 3. 全量绑定 + kb 真跑 ============
    print("\n3) 全量绑定：kb 真查（群范围 / 正文截断 / 参数）")
    tr.reset()
    retriever = FakeRetriever(store)
    factory_calls = []

    def factory():
        factory_calls.append(1)
        return retriever

    info = tb.bind_default_backends(store=store, brain=brain,
                                    cfg={"retrieval": {"impl": "legacy"}},
                                    retriever_factory=factory)
    check(set(info["bound"]) == {"kb", "summary", "search"},
          "全量绑定 -> kb/summary/search（实际 %s）" % info["bound"])
    check(info["wired"] == {"search": True, "summary": True, "kb": True},
          "wired 三个都是 True")
    check(info["executable"] == 3 and len(factory_calls) == 1,
          "executable=3 且检索器只构造一次")
    check(tr.describe(ACCT)["counts"]["executable"] == 6,
          "有账号 executable=6（3 自带 + 3 已接线）")

    res = await tr.call_tool("kb", {"query": "助手", "top_k": 3}, ACCT, group_id=GID)
    check(res["count"] >= 1 and res["group_id"] == GID and res["top_k"] == 3,
          "kb 返回 count/group_id/top_k")
    first = res["items"][0]
    check(first["title"] and first["category"] and first["content"],
          "kb 条目保留 title/category/content")
    check(first["enabled"] is True and "content_chars" in first,
          "kb 条目带 enabled/content_chars")
    group_hit = await tr.call_tool("kb", {"query": "实验群专属词", "top_k": 5}, ACCT,
                                   group_id=GID)
    check(any("实验群专属" in it["content"] for it in group_hit["items"]),
          "kb 传群 id -> 能查到该群专属条目")
    no_group_hit = await tr.call_tool("kb", {"query": "实验群专属词", "top_k": 5}, ACCT)
    check(no_group_hit["count"] == 0, "kb 不传群 -> 只查全局，查不到群专属条目")
    long_res = await tr.call_tool("kb", {"query": "长正文", "top_k": 5}, ACCT)
    long_item = long_res["items"][0]
    check(len(long_item["content"]) == tb.KB_CONTENT_CHARS
          and long_item["content_chars"] == 700 and long_item["content_truncated"] is True,
          "kb 超长正文截断并标注（500/700）")
    clamp = await tr.call_tool("kb", {"query": "助手", "top_k": 999}, ACCT)
    check(clamp["top_k"] == tb.MAX_TOP_K, "kb top_k 超上限夹到 50")
    bad = await tr.dispatch("kb", {"query": ""}, ACCT)
    check(bad["ok"] is False and bad["code"] == "invalid_args",
          "kb 空 query -> invalid_args（注册表先拦）")

    # ============ 4. summary ============
    print("\n4) summary：有摘要 / 无群 / 无摘要 / 读失败")
    res = await tr.call_tool("summary", {}, ACCT, group_id=GID)
    check(res["summary"] == "之前聊过小助手和上道。" and res["chars"] == len(res["summary"]),
          "summary 读到群滚动摘要 + chars")
    check(res["has_summary"] is True and res["segs_count"] == 1 and res["available"] is True,
          "summary 带 has_summary/segs_count/available")
    no_group = await tr.call_tool("summary", {}, ACCT)
    check(no_group["available"] is False and no_group["reason"] == "no_group_id"
          and no_group["summary"] == "", "summary 无群 -> 空摘要 + no_group_id（不抛）")
    missing = await tr.call_tool("summary", {"group_id": "missing@chatroom"}, ACCT)
    check(missing["available"] is True and missing["summary"] == ""
          and missing["reason"] == "no_summary",
          "summary 群没有摘要 -> 空 + no_summary")

    class BoomStore:
        def kv_get(self, key, default=""):
            raise RuntimeError("模拟 kv 读取失败")

    tr.reset()
    boom_info = tb.bind_default_backends(store=BoomStore())
    check(boom_info["bound"] == ["summary"], "BoomStore -> 只绑 summary")
    boom = await tr.call_tool("summary", {"group_id": GID}, ACCT)
    check(boom["available"] is False and boom["reason"] == "read_error"
          and boom["summary"] == "", "summary 读失败 -> 空 + read_error（不抛）")

    # ============ 5. search ============
    print("\n5) search：走 retrieval 契约（假检索器 + 真 kb_search）")
    tr.reset()
    retriever = FakeRetriever(store)
    tb.bind_default_backends(store=store, brain=brain,
                             retriever_factory=lambda: retriever)
    res = await tr.call_tool("search", {"query": "助手", "top_k": 3}, ACCT, group_id=GID)
    check(res["count"] >= 1 and res["group_id"] == GID and res["top_k"] == 3,
          "search 返回 count/group_id/top_k")
    item = res["items"][0]
    check(item["id"] == item["entry_id"] and item["id"] is not None,
          "search 条目保留 id/entry_id")
    check(isinstance(item["score"], float) and item["score"] > 0, "search 条目有 score")
    check(item["text"] and item["title"] and item["category"], "search 条目有 text/title/category")
    check(res["plan"] == {"need": None, "domains": [], "classes": [], "entities": [],
                          "keywords": []},
          "search 返回五个 plan 键（假检索器默认空规划）")
    check(res["impl"] == "fake" and res["degraded"] is False,
          "search 返回 impl/degraded")
    req = retriever.requests[-1]
    check(req.group_id == GID and req.top_k == 3 and req.query == "助手",
          "RetrieveRequest 透传 query/group_id/top_k")
    check(req.summary == "之前聊过小助手和上道。",
          "RetrieveRequest 带上群滚动摘要（规划器同源上下文）")
    long_search = await tr.call_tool("search", {"query": "长正文", "top_k": 5}, ACCT)
    check(long_search["items"][0]["text_chars"] == 700
          and long_search["items"][0]["text_truncated"] is True,
          "search 超长条目 text 截断并标注")

    # ============ 6. 幂等 ============
    print("\n6) 幂等：重复绑定 -> replace=True 重绑")
    info2 = tb.bind_default_backends(store=store, brain=brain,
                                     retriever_factory=lambda: retriever)
    check(info2["bound"] == [] and set(info2["rebound"]) == {"kb", "summary", "search"},
          "第二次绑定 -> rebound 三个，bound 空")
    check(tr.has_backend("search") and tr.has_backend("summary") and tr.has_backend("kb"),
          "重绑后仍然全部 wired")

    # ============ 7. brain 工具列表 ============
    print("\n7) brain._learn_tools()：只挂已接线的三个，schema 来自注册表")
    tools = brain._learn_tools()
    check(isinstance(tools, list) and tools, "已接线 -> _learn_tools() 返回非空列表")
    names = [t["function"]["name"] for t in tools]
    check(names == ["search", "summary", "kb"], "工具名 = search/summary/kb（实际 %s）" % names)
    check(len(names) == len(set(names)), "没有重名工具")
    by_name = {t["function"]["name"]: t["function"] for t in tools}
    for name in ("search", "summary", "kb"):
        spec = tr.DEFAULT_REGISTRY.get(name)
        fn = by_name[name]
        check(fn["description"] == spec.description, "%s 描述来自 ToolSpec" % name)
        check(fn["parameters"] == json.loads(json.dumps(spec.parameters, ensure_ascii=False)),
              "%s 参数 schema 与 ToolSpec 一致" % name)
        check(fn["parameters"]["type"] == "object", "%s parameters.type=object" % name)
    check(by_name["search"]["parameters"]["required"] == ["query"],
          "search 必填 query")
    check(by_name["kb"]["parameters"]["required"] == ["query"], "kb 必填 query")
    check(by_name["summary"]["parameters"]["required"] == [], "summary 无必填参数")

    # ============ 8. _run_memory_tools 分发 ============
    print("\n8) _run_memory_tools()：分发到 DEFAULT_REGISTRY.call_tool")
    calls = []

    async def fake_call(name, args=None, account_id=None, **kwargs):
        calls.append({"name": name, "args": args, "account_id": account_id,
                      "group_id": kwargs.get("group_id")})
        return {"tool": name, "count": 1, "items": [{"id": 1, "text": "命中"}]}

    real_call = tr.DEFAULT_REGISTRY.call_tool
    tr.DEFAULT_REGISTRY.call_tool = fake_call
    try:
        msgs = []
        tc = _tool_call("search", '{"query": "助手", "top_k": 2}')
        out = await brain._run_memory_tools(
            msgs, _assistant([tc]), [tc], 0.7, 128,
            group_id=GID, speaker="成员丙", extra={})
    finally:
        tr.DEFAULT_REGISTRY.call_tool = real_call
    check(out == "最终回复", "分发后仍返回第二跳最终回复")
    check(len(calls) == 1 and calls[0]["name"] == "search",
          "call_tool 被调用一次且工具名=search")
    check(calls[0]["args"] == {"query": "助手", "top_k": 2},
          "工具参数 JSON 被解析成 dict 传给注册表")
    check(calls[0]["account_id"] == ACCT and calls[0]["group_id"] == GID,
          "account_id/group_id 原样注入（工具无权自己选）")
    tool_msg = msgs[-1]
    check(tool_msg["role"] == "tool" and tool_msg["tool_call_id"] == tc.id,
          "写回 role=tool 且 tool_call_id 对应")
    payload = json.loads(tool_msg["content"].split("\n（本轮")[0])
    check(payload.get("ok") is True and payload.get("count") == 1,
          "工具结果同形：ok/count 写回 tool 消息")

    # ============ 9. 异常不影响回复 ============
    print("\n9) 未绑定 / 异常 / 坏 JSON：只 warning，不影响回复")
    async def boom_call(name, args=None, account_id=None, **kwargs):
        raise RuntimeError("模拟注册表爆炸")

    tr.DEFAULT_REGISTRY.call_tool = boom_call
    try:
        msgs = []
        tc = _tool_call("kb", '{"query": "助手"}')
        out = await brain._run_memory_tools(
            msgs, _assistant([tc]), [tc], 0.7, 128, group_id=GID, speaker="成员丙", extra={})
    finally:
        tr.DEFAULT_REGISTRY.call_tool = real_call
    payload = json.loads(msgs[-1]["content"].split("\n（本轮")[0])
    check(out == "最终回复", "工具抛异常 -> 仍返回最终回复")
    check(payload.get("ok") is False and "执行失败" in payload.get("text", ""),
          "异常被转成 ok=false + 可读提示写回")

    msgs = []
    tc = _tool_call("summary", "不是 JSON")
    out = await brain._run_memory_tools(
        msgs, _assistant([tc]), [tc], 0.7, 128, group_id=GID, speaker="成员丙", extra={})
    payload = json.loads(msgs[-1]["content"].split("\n（本轮")[0])
    check(out == "最终回复" and payload.get("ok") is False,
          "坏 JSON -> ok=false，仍返回最终回复")

    tr.reset()                                   # 清掉全部后端 -> 真注册表 fail-closed
    msgs = []
    tc = _tool_call("search", '{"query": "助手"}')
    out = await brain._run_memory_tools(
        msgs, _assistant([tc]), [tc], 0.7, 128, group_id=GID, speaker="成员丙", extra={})
    payload = json.loads(msgs[-1]["content"].split("\n（本轮")[0])
    check(out == "最终回复", "未绑定 -> 仍返回最终回复")
    check("backend_not_bound" in msgs[-1]["content"] or payload.get("code") == "backend_not_bound",
          "未绑定错误写回 tool 消息（backend_not_bound）")
    check(brain._learn_tools() is None, "reset 后 _learn_tools() 不挂死工具")

    store.close()


def main():
    logging.basicConfig(level=logging.CRITICAL)
    try:
        asyncio.run(main_async())
    finally:
        _restore_env()
        shutil.rmtree(_TMP, ignore_errors=True)
    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败"
              % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
