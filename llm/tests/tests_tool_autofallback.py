# -*- coding: utf-8 -*-

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("WXBOT_TEST", "1")
os.environ.setdefault("BOT_DATA_DIR", tempfile.mkdtemp(prefix="wxb-autofallback-"))

import llm.brain as brain_mod                                    # noqa: E402
from llm.brain import Brain                                      # noqa: E402

OK, BAD = [], []


def ok(cond, name):
    (OK if cond else BAD).append(name)


PROV = {"name": "aistudio-cl", "base_url": "http://unit.test/v1",
        "api_key": "k-test", "model": "pg-gemini-3.8-flash"}
TOOLS = [{"type": "function",
          "function": {"name": "kb", "description": "知识查询",
                       "parameters": {"type": "object", "properties": {}}}}]
NOW = 1_700_000_000.0


# ============================================================
# 最小假客户端（只实现 chat.completions.create）
# ============================================================
class _Err(Exception):
    """带 HTTP 状态码的假异常（openai APIStatusError 的最小替身）。"""

    def __init__(self, status, text):
        super().__init__(text)
        self.status_code = status
        self.body = {"error": {"message": text}}


class _Msg:
    def __init__(self, content="", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls
        self.reasoning_content = None


class _Choice:
    def __init__(self, content):
        self.message = _Msg(content)
        self.finish_reason = "stop"


class _Usage:
    prompt_tokens = 3
    completion_tokens = 5
    total_tokens = 8


class _Resp:
    def __init__(self, content):
        self.choices = [_Choice(content)]
        self.usage = _Usage()


class _Completions:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    async def create(self, **kw):
        self.calls.append(dict(kw))
        item = self.script.pop(0) if self.script else _Resp("（默认回复）")
        if callable(item):
            item = item(kw)
        if isinstance(item, Exception):
            raise item
        return item


class FakeClient:
    def __init__(self, script):
        self.completions = _Completions(script)
        self.chat = SimpleNamespace(completions=self.completions)

    @property
    def calls(self):
        return self.completions.calls


class _StubRetriever:
    async def retrieve(self, req):
        return SimpleNamespace(text="", items=[], plan=None)


def settings_with(tool_calls, model_id=None):
    return {
        "providers": [{
            "id": "p1", "name": PROV["name"], "base_url": PROV["base_url"],
            "api_key": PROV["api_key"], "enabled": True,
            "models": [{"id": model_id or PROV["model"], "name": model_id or PROV["model"],
                        "tool_calls": tool_calls, "enabled": True}],
        }],
        "active_provider": "p1",
        "active_model": model_id or PROV["model"],
    }


def make_brain(root, client, settings=None, cfg_extra=None):
    cfg = {"base_url": PROV["base_url"], "api_key": PROV["api_key"],
           "model": PROV["model"], "log_prompts": False, "stream_reply": False,
           "max_retries": 0, "temperature": 0.7, "max_tokens": 128,
           "learn_enabled": False, "web_tools_enabled": False,
           "prompt_log_dir": str(Path(root) / "prompts")}
    cfg.update(cfg_extra or {})
    sp = Path(root) / "ai_settings.json"
    sp.parent.mkdir(parents=True, exist_ok=True)
    if settings is not None:
        sp.write_text(json.dumps(settings, ensure_ascii=False), encoding="utf-8")
    b = Brain(cfg, persona_path=str(Path(root) / "persona.md"),
              kb_dir=str(Path(root) / "kb"), settings_path=str(sp))
    b._provider_chain = lambda include_tripped=False: [dict(PROV)]
    b._client_for = lambda *a, **k: client
    b.store = None
    # 单测里不让它自己挂后台探测任务（要测探测就显式打开并直接调 probe_tools_recovery）
    b._tools_autoprobe_on = False
    b.persona = lambda group_id="": "你是测试机器人（人设桩）"
    b.sticker_tags = lambda: ""
    return b


def new_client(*script):
    return FakeClient(script)


def tools_400(text="Playground 通道暂不支持 tools 声明"):
    """第一次挂 tools -> 400；不挂 tools -> 正常回复。"""
    def _f(kw):
        if kw.get("tools"):
            raise _Err(400, text)
        return _Resp("好的")
    return _f


# ============================================================
# 1) 错误分类（A 的判据）
# ============================================================
def case_classify():
    print("\n1) 错误分类：只有「400/422 + tools 类文本」才降级")
    ok(brain_mod._caps_error_kind("Playground 通道暂不支持 tools 声明") == "tools",
       "1 中文「不支持 tools 声明」判成 tools")
    ok(brain_mod._caps_error_kind("Function calling is not supported") == "tools",
       "1 function calling 判成 tools")
    ok(brain_mod._caps_error_kind("invalid model id: xyz") == "other",
       "1 普通 400 判成 other")
    ok(brain_mod._tools_reject_reason(_Err(400, "tools are not supported")) != "",
       "1 400 + tools -> 触发降级")
    ok(brain_mod._tools_reject_reason(_Err(500, "tools are not supported")) == "",
       "1 500 不触发降级")
    ok(brain_mod._tools_reject_reason(_Err(400, "invalid model")) == "",
       "1 400 + 非 tools -> 不降级")
    ok(brain_mod._tools_reject_reason(RuntimeError("tools not supported")) == "",
       "1 没有状态码 -> 不降级（网络错误不能误判）")


# ============================================================
# 2) A：_chat 自动降级 + 内存旁路
# ============================================================
async def case_autofallback(root):
    print("\n2) A 失败自动降级：400 -> 不挂 tools 重试 -> 成功；旁路对后续请求生效")
    brain_mod.reset_tool_caps_memory()
    client = new_client(tools_400(), _Resp("回答"), _Resp("回答"))
    b = make_brain(root, client)
    msgs = [{"role": "system", "content": "系统"}, {"role": "user", "content": "在吗"}]
    before = json.dumps(msgs, ensure_ascii=False)

    resp, prov = await b._chat(msgs, temperature=0.7, max_tokens=64,
                               tools=TOOLS, tool_choice="auto")
    ok(len(client.calls) == 2, "2 只多打了一次（降级重试一次）")
    ok(bool(client.calls[0].get("tools")), "2 第一次挂了 tools")
    ok(not client.calls[1].get("tools") and not client.calls[1].get("tool_choice"),
       "2 重试没挂 tools / tool_choice")
    ok(json.dumps(msgs, ensure_ascii=False) == before,
       "2 消息保持完整（调用方 msgs 未被改动）")
    ok((resp.choices[0].message.content or "") == "回答", "2 降级后拿到了回复")

    ent = brain_mod.tool_caps_override(PROV["base_url"], PROV["model"])
    ok(bool(ent) and ent.get("mode") == "text", "2 内存旁路已记录（mode=text）")
    ok("tools" in str(ent.get("reason") or ""), "2 旁路带上了错误原因")

    # 第二次请求：旁路生效 -> 一次就发出去，且根本不挂 tools
    resp2, _ = await b._chat(msgs, temperature=0.7, max_tokens=64,
                             tools=TOOLS, tool_choice="auto")
    ok(len(client.calls) == 3, "2 第二次只发一次（不再 400/重试）")
    ok(not client.calls[2].get("tools"), "2 第二次不挂 tools（文本协议路径）")
    ok((resp2.choices[0].message.content or "") == "回答", "2 第二次正常回复")


# ============================================================
# 3) 非 tools 的 400 不降级
# ============================================================
async def case_no_false_positive(root):
    print("\n3) 非 tools 的 400 / 500 / 无状态码 -> 不降级（保持原行为）")
    for i, exc in enumerate((_Err(400, "invalid model id: xyz"),
                             _Err(500, "tools are not supported"),
                             RuntimeError("connection reset by peer")), 1):
        brain_mod.reset_tool_caps_memory()
        client = new_client(exc)
        b = make_brain(root / ("case3_%d" % i), client)
        caught = None
        try:
            await b._chat([{"role": "user", "content": "hi"}],
                          tools=TOOLS, tool_choice="auto")
        except Exception as e:                                # noqa: BLE001
            caught = e
        ok(caught is not None, "3 #%d 直接失败（不吞异常）" % i)
        ok(len(client.calls) == 1, "3 #%d 只发一次（没降级重试）" % i)
        ok(brain_mod.tool_caps_override(PROV["base_url"], PROV["model"]) is None,
           "3 #%d 没建立内存旁路" % i)


# ============================================================
# 4) 内存旁路进入能力判断（native <-> text）
# ============================================================
def case_caps_override(root):
    print("\n4) 能力判断：内存旁路覆盖文件标记（下一轮立刻生效）")
    brain_mod.reset_tool_caps_memory()
    sp = root / "case4" / "ai_settings.json"
    sp.parent.mkdir(parents=True, exist_ok=True)
    client = new_client()
    b = make_brain(root / "case4", client, settings=settings_with(True))
    caps = b._active_caps()
    ok(caps.get("tool_calls") is True, "4 文件说支持 -> 挂 tools")

    sig_path, sig = b._settings_tool_sig()
    brain_mod.mark_tools_unavailable(PROV["base_url"], PROV["model"],
                                     reason="400 tools", sig_path=sig_path, sig=sig)
    caps = b._active_caps()
    ok(caps.get("tool_calls") is False, "4 旁路建立后 -> 立刻按不支持（不吃 5 秒缓存）")
    ok(caps.get("tool_caps_auto") == "text", "4 标记了来源 auto=text")
    ok(brain_mod.tool_mode_for(PROV["base_url"], PROV["model"], manual=True,
                               sig_path=sig_path, sig=sig)["tool_mode"] == "text",
       "4 tool_mode_for：旁路优先于手动 true")

    brain_mod.mark_tools_available(PROV["base_url"], PROV["model"],
                                   reason="探测通过", sig_path=sig_path, sig=sig)
    caps = b._active_caps()
    ok(caps.get("tool_calls") is True, "4 探测恢复后 -> 按 native")
    ok(brain_mod.tool_mode_for(PROV["base_url"], PROV["model"], manual=False,
                               sig_path=sig_path, sig=sig)["tool_mode"] == "native",
       "4 tool_mode_for：旁路 native 优先于手动 false")

    # 手动 > 自动：设置文件被改动 -> 旁路作废
    os.utime(sp, (sp.stat().st_atime, sp.stat().st_mtime + 30))
    ent = b._tools_mem_override(PROV["base_url"], PROV["model"])
    ok(ent is None, "4 设置文件改动后旁路作废（手动 > 自动）")
    ok(brain_mod.tool_caps_override(PROV["base_url"], PROV["model"]) is None,
       "4 旁路已从内存表删除")


# ============================================================
# 5) B：恢复探测成功 / 失败 + 频率限制
# ============================================================
async def case_probe_success(root):
    print("\n5) B 恢复探测成功：内存旁路清除 / 升级为 native（下轮起恢复）")
    brain_mod.reset_tool_caps_memory()
    client = new_client()
    b = make_brain(root / "case5", client, settings=settings_with(False))
    b._tools_autoprobe_on = True
    sig_path, sig = b._settings_tool_sig()
    brain_mod.mark_tools_unavailable(PROV["base_url"], PROV["model"],
                                     reason="旧结论", sig_path=sig_path, sig=sig)
    ok(b._active_caps().get("tool_calls") is False, "5 探测前：文本协议（文件 false + 旁路）")

    seen = []

    async def fake_probe(base, key, mid, timeout):
        seen.append((base, mid, timeout))
        return {"ok": True, "tool_calls": True, "requests": 1}

    out = await b.probe_tools_recovery(now=NOW, probe=fake_probe)
    ok(len(seen) == 1, "5 每个模型只发 1 个最小探测请求")
    ok(out["requests"] == 1, "5 请求数统计正确")
    ok([x["model"] for x in out["recovered"]] == [PROV["model"]],
       "5 结果里记了 recovered")
    ok(brain_mod.tool_caps_override(PROV["base_url"], PROV["model"])["mode"] == "native",
       "5 内存旁路升级为 native")
    ok(b._active_caps().get("tool_calls") is True, "5 下一轮起恢复 native（不等人工改文件）")


async def case_probe_fail_and_limit(root):
    print("\n6) B 探测失败：保持文本协议 + 6 小时冷却 + 每模型每天最多 2 次")
    brain_mod.reset_tool_caps_memory()
    client = new_client()
    b = make_brain(root / "case6", client, settings=settings_with(False))
    b._tools_autoprobe_on = True
    calls = []

    async def fake_fail(base, key, mid, timeout):
        calls.append(mid)
        return {"ok": False, "tool_calls": False, "requests": 1,
                "error": "400 tools not supported"}

    t0 = NOW
    out1 = await b.probe_tools_recovery(now=t0, probe=fake_fail)
    ok(len(out1["probed"]) == 1 and len(calls) == 1, "6 第一次探了 1 个")
    ok(brain_mod.tool_caps_override(PROV["base_url"], PROV["model"])["mode"] == "text",
       "6 失败后仍是文本协议")
    ok(b._active_caps().get("tool_calls") is False, "6 能力判断仍是 text")

    out2 = await b.probe_tools_recovery(now=t0 + 60, probe=fake_fail)
    ok(out2["probed"] == [] and len(out2["skipped"]) >= 1, "6 1 分钟后再探 -> 被冷却挡住")
    ok(len(calls) == 1, "6 真的没发请求（省额度）")

    out3 = await b.probe_tools_recovery(now=t0 + 6 * 3600 + 1, probe=fake_fail)
    ok(len(out3["probed"]) == 1 and len(calls) == 2, "6 6 小时后允许第二次")

    out4 = await b.probe_tools_recovery(now=t0 + 6 * 3600 + 2, probe=fake_fail)
    ok(out4["probed"] == [] and len(calls) == 2, "6 当天 2 次用完 -> 不再探")

    out5 = await b.probe_tools_recovery(now=t0 + 86400 + 1, probe=fake_fail)
    ok(len(out5["probed"]) == 1 and len(calls) == 3, "6 跨天后额度重置（允许再探）")


async def case_probe_unknown(root):
    print("\n7) B 未知模型：探到拒绝 -> 提前改文本协议；探到接受 -> native")
    brain_mod.reset_tool_caps_memory()
    client = new_client()
    b = make_brain(root / "case7", client, settings=settings_with(None, "mystery-model"))
    b._tools_autoprobe_on = True
    ok(b._active_caps().get("tool_calls") is True, "7 未知默认按支持（老行为）")

    async def fake_fail(base, key, mid, timeout):
        return {"ok": False, "tool_calls": False, "requests": 1}

    out = await b.probe_tools_recovery(now=NOW, probe=fake_fail)
    ok(len(out["probed"]) == 1 and out["probed"][0]["kind"] == "unknown",
       "7 未知模型进了探测名单")
    ok(b._active_caps().get("tool_calls") is False,
       "7 探到拒绝 -> 提前按文本协议（省掉一次注定 400）")

    brain_mod.reset_tool_caps_memory()
    client = new_client()
    b = make_brain(root / "case7b", client, settings=settings_with(None, "mystery-model"))
    b._tools_autoprobe_on = True

    async def fake_ok(base, key, mid, timeout):
        return {"ok": True, "tool_calls": True, "requests": 1}

    out = await b.probe_tools_recovery(now=NOW, probe=fake_ok)
    ok(out["recovered"] and b._active_caps().get("tool_calls") is True,
       "7 探到接受 -> native")


# ============================================================
# 8) 文本协议路径不受影响
# ============================================================
async def case_text_protocol(root):
    print("\n8) 文本协议：tool_calls=false 的模型仍走 [tool]（不被 native 改动影响）")
    brain_mod.reset_tool_caps_memory()
    client = new_client(
        _Resp('先查一下\n[tool] {"name":"kb","args":{"query":"猫"}}'),
        _Resp("猫是动物"),
    )
    b = make_brain(root / "case8", client, settings=settings_with(False))
    b._learn_tools = lambda: list(TOOLS)
    called = []

    async def fake_text_tools(calls, group_id="", speaker=""):
        called.append(calls)
        return "工具 kb 结果：猫是动物"

    b._run_text_tools = fake_text_tools
    orig = brain_mod.build_retriever
    brain_mod.build_retriever = lambda brain=None: _StubRetriever()
    try:
        text = await b.reply("在吗", "alice", group_id="")
    finally:
        brain_mod.build_retriever = orig

    ok(len(client.calls) == 2, "8 两次调用：首答带 [tool] -> 工具结果 -> 再答")
    ok(not client.calls[0].get("tools"), "8 第一次没挂 native tools")
    sys_msgs = [str(m.get("content") or "") for m in client.calls[0]["messages"]
                if m.get("role") == "system"]
    ok(any(brain_mod._TEXT_TOOL_HINT in s for s in sys_msgs), "8 挂了文本工具协议提示")
    ok(any(brain_mod._TEXT_MEMORY_HINT in s for s in sys_msgs), "8 挂了文本记忆提示")
    ok(len(called) == 1 and called[0][0]["name"] == "kb", "8 [tool] 被解析并执行")
    ok("[tool]" not in text and text == "猫是动物", "8 最终回复干净且正确")
    ok(any("【工具结果】" in str(m.get("content") or "")
           for m in client.calls[1]["messages"]), "8 工具结果喂回了模型")


# ============================================================
# 9) 后台探测任务：每个 Brain 一条（幂等 / 退出清理）
# ============================================================
async def case_watchdog(root):
    print("\n9) 后台恢复探测：同一 Brain 只挂一条任务，退出后清理")
    brain_mod._TOOLS_WATCHDOG.clear()
    client = new_client()
    b = make_brain(root / "case9", client, cfg_extra={"tools_autoprobe_delay": 3600})
    b._tools_autoprobe_on = True
    orig = brain_mod.is_test_process
    brain_mod.is_test_process = lambda: False
    try:
        b._ensure_tools_watchdog()
        key = "%s|%s" % (b.account_id, b._settings_path)
        t1 = brain_mod._TOOLS_WATCHDOG.get(key)
        ok(t1 is not None and not t1.done(), "9 第一次调用挂上了任务")
        b._ensure_tools_watchdog()
        ok(brain_mod._TOOLS_WATCHDOG.get(key) is t1, "9 重复调用不会挂第二条")
        ok(len(brain_mod._TOOLS_WATCHDOG) == 1, "9 任务表里只有一条")
        await asyncio.sleep(0.01)          # 让任务真正跑起来（否则取消时 finally 不会执行）
        t1.cancel()
        try:
            await t1
        except asyncio.CancelledError:
            pass
        ok(key not in brain_mod._TOOLS_WATCHDOG, "9 任务结束后清理任务表")
    finally:
        brain_mod.is_test_process = orig


# ============================================================
# 10) tool_mode_for / 探测总开关
# ============================================================
def case_tool_mode():
    print("\n10) 状态可见 + 探测总开关")
    brain_mod.reset_tool_caps_memory()
    ok(brain_mod.tool_mode_for("http://x/v1", "glm-4")["tool_mode"] == "native",
       "10 内置表说支持 -> native")
    ok(brain_mod.tool_mode_for("http://x/v1", "m", manual=False) ==
       {"tool_mode": "text", "tool_mode_src": "manual"}, "10 手动 false -> text/manual")
    ok(brain_mod.tool_mode_for("http://x/v1", "m", manual=True) ==
       {"tool_mode": "native", "tool_mode_src": "manual"}, "10 手动 true -> native/manual")
    ok(brain_mod.tool_mode_for("http://x/v1", "m") ==
       {"tool_mode": "unknown", "tool_mode_src": "unknown"}, "10 没信息 -> unknown")
    brain_mod.mark_tools_unavailable("http://x/v1", "m", reason="400")
    ok(brain_mod.tool_mode_for("http://x/v1", "m", manual=True) ==
       {"tool_mode": "text", "tool_mode_src": "auto"}, "10 自动实测优先于手动（本进程）")
    brain_mod.reset_tool_caps_memory()


async def main():
    root = Path(tempfile.mkdtemp(prefix="wxb-tool-caps-"))
    case_classify()
    await case_autofallback(root / "case2")
    await case_no_false_positive(root)
    case_caps_override(root)
    await case_probe_success(root)
    await case_probe_fail_and_limit(root)
    await case_probe_unknown(root)
    await case_text_protocol(root)
    await case_watchdog(root)
    case_tool_mode()

    print("\n".join("  [OK] " + n for n in OK))
    if BAD:
        print("\n".join("  [FAIL] " + n for n in BAD))
    print("\n[OK] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)) if not BAD
          else "\n[FAIL] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)))
    return 1 if BAD else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
