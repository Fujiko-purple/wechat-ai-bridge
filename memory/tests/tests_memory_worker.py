# -*- coding: utf-8 -*-
"""memory/tests/tests_memory_worker.py —— 第 4 次：发送后的记忆判断（方案 A，2026-10-30）。

契约 09 §5 / §8：
  · 输入 = 共享前缀 + 工具结果 + 最终回复 + **记忆标准**（唯一规则源）；
  · 请求 tools = [save_memory]（阶段白名单，别的名字一律拒绝）；
  · 输出 save_memory 调用 / **空（合法）**；空输出不写库、也不算失败；
  · 工具结果不回环；失败只 warning，不影响已发送回复；
  · 幂等（同 request_id 只跑一次）+ 与主回复 save_memory 互斥；
  · 旧 memory_close_sys **不再被消费**（记忆标准是唯一规则源）。

跑法：python -m memory.tests.tests_memory_worker
"""
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("WXBOT_TEST", "1")
_TMP = tempfile.mkdtemp(prefix="wxb-memworker-a-")
os.environ.setdefault("WXBOT_DATA_ROOT", str(Path(_TMP) / "data"))

from memory import learn                                            # noqa: E402
from memory import worker as mw                                     # noqa: E402
from prompts import prompt_files                                    # noqa: E402
from storage.store import Store                                     # noqa: E402

OK, BAD = [], []
GID = "G-test@chatroom"


def ok(cond, name):
    (OK if cond else BAD).append(name)


class Msg:
    def __init__(self, content="", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls


class Resp:
    def __init__(self, content="", calls=None):
        self.choices = [type("C", (), {"message": Msg(content, calls),
                                       "finish_reason": "tool_calls" if calls else "stop"})()]
        self.usage = type("U", (), {"prompt_tokens": 5, "completion_tokens": 6,
                                    "total_tokens": 11})()


def tc(name, args, bad_json=False):
    raw = "{not json" if bad_json else json.dumps(args, ensure_ascii=False)
    return type("TC", (), {"id": "c1",
                           "function": type("F", (), {"name": name, "arguments": raw})()})()


class FakePromptLog:
    def __init__(self):
        self.records = []
        self.events = []

    def record(self, **fields):
        self.records.append(dict(fields))

    def set_tool_events(self, events):
        self.events.append(list(events))


def chat_with(calls=None, *, text="", delay=0.0, exc=None):
    state = {"calls": 0, "kw": []}

    async def _chat(msgs, **kw):
        state["calls"] += 1
        state["kw"].append(dict(kw))
        if delay:
            await asyncio.sleep(delay)
        if exc is not None:
            raise exc
        return Resp(text, calls), {"model": "fake-small", "name": "fake"}

    _chat.state = state
    return _chat


def make_deps(store, chat, *, timeout=8.0, prompt_log=None, usage=None):
    return mw.MemoryCloseDeps(
        chat=chat, store=store, prompt_log=prompt_log or FakePromptLog(),
        memory_target=lambda gid: "", model="fake-model",
        timeout=timeout, record_usage=usage)


def rows(store):
    out = []
    for cat in (learn.CATEGORY, learn.WORK_CATEGORY):
        try:
            out.extend(store.kb_list(group_id="", category=cat, enabled_only=False) or [])
        except Exception:                                       # noqa: BLE001
            pass
    return out


def has_content(store, needle):
    return any(needle in str(r.get("content") or "") for r in rows(store))


# ---------------------------------------------------------------- 1. 请求形态

async def case_request_shape(store):
    print("\n1) 请求形态：tools 只有 save_memory；system 用记忆标准；前缀在前")
    mw.reset_state()
    chat = chat_with([tc("save_memory", {"subject": "小明", "kind": "人物事实",
                                         "content": "小明喜欢猫"})])
    deps = make_deps(store, chat)
    s = await mw.run_memory_close(question="我喜欢猫", reply="记住啦", group_id=GID,
                                  speaker="alice", request_id="r-shape", prefix="PREFIX-X",
                                  deps=deps)
    kw = chat.state["kw"][0]
    names = [t["function"]["name"] for t in kw.get("tools") or []]
    ok(names == ["save_memory"], "1 请求 tools = [save_memory]（阶段白名单）")
    ok(kw.get("tool_choice") == "auto", "1 tool_choice=auto")
    ok(kw.get("kind") == "memory_judge", "1 kind=memory_judge（第 4 次记忆判断）")
    ok(s["status"] == "ok" and s["written"] == 1, "1 合法 save_memory -> 写入 1 条")
    ok(has_content(store, "小明喜欢猫"), "1 库里真的有这条（走 learn 写入漏斗）")
    ok(chat.state["calls"] == 1, "1 save_memory 结果**不回环**（只调用一次模型，契约 §5）")


async def case_messages(store):
    print("\n2) 消息结构：共享前缀 + 工具结果 + 最终回复 + 记忆标准（不再读旧提示词）")
    msgs = mw.build_messages("【当前用户问题】\n上道是啥", "标准答案", "工具结果：上道")
    ok(msgs[0]["role"] == "system" and msgs[1]["role"] == "user", "2 system + user 两段")
    ok("记忆标准" in msgs[0]["content"], "2 system 里写明唯一规则源是记忆标准")
    ok(learn.memory_criteria()[:20] in msgs[0]["content"], "2 system 里带上了当前记忆标准正文")
    ok(msgs[1]["content"].startswith("【当前用户问题】"), "2 共享前缀在最前")
    ok("【本轮工具结果】" in msgs[1]["content"] and "上道" in msgs[1]["content"], "2 工具结果在尾段")
    ok("【我的最终回复】" in msgs[1]["content"] and "标准答案" in msgs[1]["content"], "2 最终回复在尾段")
    ok(msgs[1]["content"].index("【当前用户问题】") < msgs[1]["content"].index("【我的最终回复】"),
       "2 稳定上下文在前、阶段材料在后")

    # 旧 memory_close_sys 不再被消费：让它一调就炸，流程照样走
    old = prompt_files.memory_close_text
    prompt_files.memory_close_text = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("不该读旧的"))
    try:
        mw.reset_state()
        s = await mw.run_memory_close(question="q", reply="r", request_id="r-oldprompt",
                                      deps=make_deps(store, chat_with([], text="")))
        ok(s["status"] == "empty", "2 旧 memory_close_sys 不被消费（照样跑完）")
    finally:
        prompt_files.memory_close_text = old


# ---------------------------------------------------------------- 3. 空输出 / 白名单

async def case_empty_and_whitelist(store):
    print("\n3) 空输出合法；非白名单工具/坏参数拒绝")
    mw.reset_state()
    chat = chat_with([], text="")
    deps = make_deps(store, chat)
    s = await mw.run_memory_close(question="我喜欢猫", reply="好", request_id="r-empty",
                                  deps=deps)
    ok(s["status"] == "empty" and s["error"] == "empty_output", "3 空输出 -> status=empty/code")
    ok(s["written"] == 0 and chat.state["calls"] == 1, "3 空输出仍然算一次模型调用")

    mw.reset_state()
    s = await mw.run_memory_close(question="q", reply="r", request_id="r-wrong",
                                  deps=make_deps(store, chat_with([tc("web_search", {"query": "x"})])))
    ok(s["status"] == "ok" and s["written"] == 0
       and s["rejected"][0]["reason"] == "tool_not_whitelisted", "3 第 4 次拒绝 web_search")

    mw.reset_state()
    s = await mw.run_memory_close(question="q", reply="r", request_id="r-badargs",
                                  deps=make_deps(store, chat_with([tc("save_memory", {}, bad_json=True)])))
    ok(s["written"] == 0 and s["rejected"][0]["reason"] == "invalid_args", "3 坏 JSON 参数 -> invalid_args")

    mw.reset_state()
    s = await mw.run_memory_close(
        question="q", reply="r", request_id="r-tenant",
        deps=make_deps(store, chat_with([tc("save_memory", {"subject": "x", "kind": "群梗",
                                                             "content": "y",
                                                             "group_id": "OTHER"})])))
    ok(s["written"] == 0 and s["rejected"][0]["reason"] == "scope_denied", "3 跨群参数 -> scope_denied")


# ---------------------------------------------------------------- 4. 失败封闭

async def case_failures(store):
    print("\n4) 超时 / 异常：不写库、不抛")
    mw.reset_state()
    deps = make_deps(store, chat_with([], delay=2.0), timeout=0.5)
    t0 = time.perf_counter()
    s = await mw.run_memory_close(question="q", reply="r", request_id="r-slow", deps=deps)
    ok(s["status"] == "error" and s["error"] == "timeout", "4 超时 -> error/timeout")
    ok(time.perf_counter() - t0 < 1.5, "4 超时被掐断（没等满 2 秒）")

    mw.reset_state()
    s = await mw.run_memory_close(question="q", reply="r", request_id="r-boom",
                                  deps=make_deps(store, chat_with(exc=RuntimeError("down"))))
    ok(s["status"] == "error" and s["error"] == "chat_error", "4 异常 -> error（不向上抛）")

    mw.reset_state()
    plog = FakePromptLog()
    await mw.run_memory_close(question="q", reply="r", request_id="r-rec-fail",
                              deps=make_deps(store, chat_with([], delay=2.0), timeout=0.5,
                                             prompt_log=plog))
    rec = plog.records[-1]
    ok(rec["kind"] == mw.MEMORY_KIND and rec["ok"] is False, "4 失败也写一条 kind=memory_judge 记录")
    ok(rec["request_id"] == "r-rec-fail" and rec["error"] == "timeout", "4 记录带 request_id + 错误码")
    ok(rec["memory_judge"]["status"] == "error", "4 记录里 status=error")


# ---------------------------------------------------------------- 5. 幂等 / 互斥

async def case_idempotent(store):
    print("\n5) 幂等 + 与主回复互斥 + 空轮")
    mw.reset_state()
    chat = chat_with([tc("save_memory", {"subject": "小红", "kind": "人物事实",
                                         "content": "小红住在云桥镇"})])
    deps = make_deps(store, chat)
    t1 = mw.submit_memory_close(question="我住在云桥镇", reply="好", uid="u1",
                                request_id="r-idem", deps=deps)
    t2 = mw.submit_memory_close(question="我住在云桥镇", reply="好", uid="u1",
                                request_id="r-idem", deps=deps)
    ok(t1 is not None and t2 is None, "5 第二次 submit 被幂等挡掉")
    await t1
    ok(chat.state["calls"] == 1, "5 同 request_id 只调一次模型")
    t3 = mw.submit_memory_close(question="我住在云桥镇", reply="好", uid="u1",
                                request_id="r-idem", deps=deps)
    ok(t3 is None, "5 已经跑过的 request_id 不再跑（不双写）")

    mw.reset_state()
    mw.mark_main_reply_wrote("r-mutex")
    chat2 = chat_with([tc("save_memory", {"subject": "x", "kind": "群梗", "content": "y"})])
    s = await mw.run_memory_close(question="q", reply="r", request_id="r-mutex",
                                  deps=make_deps(store, chat2))
    ok(s["skipped"] == "main_reply_wrote" and chat2.state["calls"] == 0,
       "5 主回复写过记忆 -> 收尾跳过（连模型都不调）")

    mw.reset_state()
    s = await mw.run_memory_close(question="", reply="r", request_id="r-empty-turn",
                                  deps=make_deps(store, chat_with([])))
    ok(s["skipped"] == "empty_turn", "5 空问题 -> 跳过")


# ---------------------------------------------------------------- 6. 记录 / 事件

async def case_records(store):
    print("\n6) 记录/用量/工具事件")
    mw.reset_state()
    plog, usage = FakePromptLog(), []
    deps = mw.MemoryCloseDeps(
        chat=chat_with([tc("save_memory", {"subject": "小刚", "kind": "人物事实",
                                           "content": "小刚是程序员"})]),
        store=store, prompt_log=plog, memory_target=lambda gid: "", model="fake-model",
        record_usage=lambda resp, kind, **kw: usage.append((kind, dict(kw))))
    await mw.run_memory_close(question="q", reply="r", group_id=GID, speaker="alice",
                              request_id="r-rec", deps=deps)
    ok(len(plog.records) == 1, "6 写了一条结构化结果记录（时间线要看得到 R4）")
    rec = plog.records[0]
    ok(rec["kind"] == mw.MEMORY_KIND and rec["ok"] is True, "6 kind=memory_judge / ok=True")
    ok(rec["request_id"] == "r-rec" and rec["group"] == GID, "6 记录带 request_id + 群")
    ok(rec["memory_judge"]["written"] == 1, "6 记录里写了 written=1")
    ok(rec["tool_events"] and rec["tool_events"][0]["name"] == "save_memory",
       "6 工具事件附在同一条记录上（不再走 contextvar 漏到下一行）")
    ev = rec["tool_events"][0]
    ok(set(ev) >= {"name", "ms", "ok", "error", "args_chars", "result_chars"},
       "6 事件形状与其它工具一致（时间线可展示）")
    ok(usage and usage[0][0] == mw.MEMORY_KIND and usage[0][1].get("ok") is True,
       "6 用量记了 kind=memory_judge")


# ---------------------------------------------------------------- 7. 薄壳

async def case_shell(store):
    print("\n7) MemoryWorker 薄壳：auto 默认关；none 模式自动开；没有 brain 不抛")
    mw.reset_state()

    class FakeBrain:
        learn_enabled = True
        model = "fake-model"
        # 生产 Brain 的这个属性是字符串（会遮蔽同名方法）——R4 不能再调用它
        _aux_model = "fake-summary-model"
        _account_base_dir = ""

        async def _chat(self, msgs, **kw):
            return Resp("", []), {"model": "fake-model", "name": "f"}

        def _memory_target(self, gid):
            return ""

    brain = FakeBrain()
    w_off = mw.MemoryWorker(get_brain=lambda: brain, get_store=lambda: store,
                            get_cfg=lambda: {"main_reply_tools": "auto"},
                            prompt_log=FakePromptLog())
    ok(w_off.submit(question="q", reply="r", uid="u-off") is None,
       "7 auto + 主回复挂工具 -> 不做记忆判断（默认行为不变）")
    w_on = mw.MemoryWorker(get_brain=lambda: brain, get_store=lambda: store,
                           get_cfg=lambda: {"main_reply_tools": "none"},
                           prompt_log=FakePromptLog())
    task = w_on.submit(question="q", reply="r", uid="u-on")
    ok(task is not None, "7 none 模式 -> 自动开启")
    await task
    w_none = mw.MemoryWorker(get_brain=lambda: None, get_store=lambda: store,
                             get_cfg=lambda: {}, prompt_log=FakePromptLog())
    ok(w_none.submit(question="q", reply="r", uid="u-none") is None, "7 没有 brain -> 跳过（不抛）")
    ok(mw.enabled({}, learn_enabled=False) is False, "7 learn_enabled=False -> 不做判断")


# ---------------------------------------------------------------- 8. 上限 / 跳过 / 前缀

async def case_limits_and_skips(store):
    print("\n8) B2/B3/B5：R4 只执行第一条；跳过也有轻记录；前缀原样使用")
    ok(mw.DEFAULT_MAX_CALLS == 1, "8 R4 默认只执行 1 个调用（B2）")
    mw.reset_state()
    deps = mw.MemoryCloseDeps(
        chat=chat_with([tc("save_memory", {"subject": "小甲", "kind": "人物事实",
                                           "content": "小甲是设计"}),
                        tc("save_memory", {"subject": "小乙", "kind": "人物事实",
                                           "content": "小乙是运营"})]),
        store=store, prompt_log=FakePromptLog(), memory_target=lambda gid: "",
        model="fake-model")
    s = await mw.run_memory_close(question="q", reply="r", request_id="r-two-tools", deps=deps)
    ok(s["calls"] == 2 and s["written"] == 1, "8 模型给了 2 个调用，只写第 1 条（B2）")
    ok(has_content(store, "小甲是设计") and not has_content(store, "小乙是运营"),
       "8 第 2 条**没有**落库")

    # B3：跳过要留轻记录（时间线能看出"为什么没有 R4 判断"）
    mw.reset_state()
    mw.mark_main_reply_wrote("r-skip")
    plog = FakePromptLog()
    s = await mw.run_memory_close(question="q", reply="r", request_id="r-skip",
                                  deps=make_deps(store, chat_with([]), prompt_log=plog))
    ok(s["skipped"] == "main_reply_wrote", "8 互斥跳过")
    ok(len(plog.records) == 1 and plog.records[0]["memory_judge"]["status"] == "skipped",
       "8 跳过也写一条轻记录（status=skipped）")
    ok(plog.records[0]["memory_judge"]["skipped"] == "main_reply_wrote",
       "8 轻记录里带跳过原因")
    ok(plog.records[0]["msgs"] == [] and plog.records[0]["usage"] is None,
       "8 轻记录不带 msgs / 不计用量（省体积）")

    # B5：前缀原样使用（不 strip；R2/R4 一致性由 tests_plan_a 钉住）
    msgs = mw.build_messages("  RAW-PREFIX\n", "回复", "")
    ok(msgs[1]["content"].startswith("  RAW-PREFIX"), "8 共享前缀原样使用，不 strip（B5）")


async def main():
    store = Store(str(Path(_TMP) / "bot.db"))
    await case_request_shape(store)
    await case_messages(store)
    await case_empty_and_whitelist(store)
    await case_failures(store)
    await case_idempotent(store)
    await case_records(store)
    await case_shell(store)
    await case_limits_and_skips(store)

    print("\n".join("  [OK] " + n for n in OK))
    if BAD:
        print("\n".join("  [FAIL] " + n for n in BAD))
        print("\n[FAIL] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)))
        return 1
    print("\n[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
