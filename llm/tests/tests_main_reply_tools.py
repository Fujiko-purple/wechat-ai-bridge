# -*- coding: utf-8 -*-

import asyncio
import copy
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("WXBOT_TEST", "1")
os.environ.setdefault("WXBOT_DATA_ROOT", tempfile.mkdtemp(prefix="wxb-main-tools-"))

import llm.brain as brain_mod                                    # noqa: E402
from llm.brain import Brain, _TEXT_MEMORY_HINT, _TEXT_TOOL_HINT  # noqa: E402

OK, BAD = [], []


def ok(cond, name):
    (OK if cond else BAD).append(name)


QUESTION = "在吗"
SPEAKER = "alice"
GID = "G@chatroom"

FAKE_TOOLS = [{"type": "function",
               "function": {"name": "save_memory", "description": "记事实",
                            "parameters": {"type": "object", "properties": {}}}}]
FAKE_NOTE = "【本次没有联网/记忆工具】"


class _Msg:
    def __init__(self, content="", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls


class _Resp:
    def __init__(self, content):
        self.choices = [type("C", (), {"message": _Msg(content), "finish_reason": "stop"})()]
        self.usage = None


class _StubRetriever:
    async def retrieve(self, req):
        return type("R", (), {"text": "", "items": [], "plan": {"need": False, "keywords": []},
                              "trace": {}, "degraded": False, "error_code": ""})()


class FakeBrain(Brain):
    """不跑 __init__：只补 reply 要用的属性/桩；_learn_tools 计数（none 模式下必须为 0）。"""

    def __init__(self, *, main_reply_tools=None, text_tools=None, text_memory=None,
                 caps=None, reply_text="主回复正文", learn_raises=False):
        self.store = None
        self.account_id = "acct"
        self.model = "fake-model"
        self.learn_enabled = True
        self.web_enabled = False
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
        if main_reply_tools is not None:
            self.main_reply_tools = main_reply_tools
        if text_tools is not None:
            self.text_tools = text_tools
        if text_memory is not None:
            self.text_memory = text_memory
        self.caps = caps if caps is not None else {"vision": True, "tool_calls": True}
        self.reply_text = reply_text
        self.learn_raises = learn_raises
        self.learn_calls = 0
        self.chat_calls = []
        self.text_tool_calls = 0
        self.text_memory_calls = 0

    # ---- reply 依赖的桩 ----
    def persona(self, group_id=""):
        return "人设{knowledge}{now}"

    def sticker_tags(self):
        return ""

    def _summary_window(self):
        return (48, 24)

    def _active_caps(self):
        return dict(self.caps)

    def _request_extra(self, purpose=""):
        return {}

    def _learn_tools(self):
        self.learn_calls += 1
        if self.learn_raises:
            raise AssertionError("main_reply_tools=none 时不该调用 _learn_tools")
        return copy.deepcopy(FAKE_TOOLS)

    def _tools_mem_override(self, base_url="", model=""):
        return None

    def _record_usage(self, resp, kind, **kw):
        pass

    async def _run_text_tools(self, calls, group_id="", speaker=""):
        self.text_tool_calls += 1
        return "工具结果"

    async def _apply_text_memory(self, text, group_id, speaker):
        self.text_memory_calls += 1
        return text.replace("[记住]", "").strip()

    async def _chat(self, msgs, *, kind="", group_id="", speaker="", **kw):
        self.chat_calls.append({"kind": kind, "msgs": copy.deepcopy(msgs), "kw": dict(kw)})
        # 第一跳给脚本里那段（可能带 [tool]/[记住]）；二跳起给干净正文（模拟模型照做）
        content = self.reply_text if len(self.chat_calls) == 1 else "主回复正文"
        return _Resp(content), {"model": "fake-model", "name": "fake",
                                "base_url": "http://fake/v1"}


async def run_reply(brain):
    orig = brain_mod.build_retriever
    brain_mod.build_retriever = lambda brain=None: _StubRetriever()
    try:
        return await brain.reply(QUESTION, SPEAKER, history=[], group_id=GID)
    finally:
        brain_mod.build_retriever = orig


def reply_msgs(brain):
    return brain.chat_calls[-1]["msgs"]


def has_system(msgs, needle):
    return any(needle in str(m.get("content") or "") for m in msgs if m.get("role") == "system")


# ---------------------------------------------------------------- 1. auto 等价

async def case_auto_unchanged():
    print("\n1) auto（默认）：与改动前逐字等价（挂 tools / 无文本协议提示 / 只 1 次调用）")
    old = FakeBrain()                       # 没有 main_reply_tools 属性 = 老 FakeBrain
    new = FakeBrain(main_reply_tools="auto")
    await run_reply(old)
    await run_reply(new)
    ok(old.chat_calls[0]["msgs"] == new.chat_calls[0]["msgs"], "1 老对象 == 显式 auto（msgs 逐字相同）")
    ok(old.chat_calls[0]["kw"] == new.chat_calls[0]["kw"], "1 请求参数相同")
    ok(bool(new.chat_calls[0]["kw"].get("tools")), "1 auto 仍然挂 tools")
    ok(new.chat_calls[0]["kw"].get("tool_choice") == "auto", "1 auto 仍然设置 tool_choice")
    ok(new.learn_calls == 1, "1 auto 会调用 _learn_tools")
    ok(not has_system(reply_msgs(new), _TEXT_TOOL_HINT), "1 auto 不挂文本工具协议提示")
    ok(not has_system(reply_msgs(new), _TEXT_MEMORY_HINT), "1 auto 不挂文本记忆提示")


# ---------------------------------------------------------------- 2. none 基本形态

async def case_none_basic():
    print("\n2) none：不挂 tools/tool_choice、不调 _learn_tools、无假提示、仍然只 1 次主回复调用")
    b = FakeBrain(main_reply_tools="none", learn_raises=True)
    text = await run_reply(b)
    ok(text == "主回复正文", "2 回复正常返回")
    ok(b.learn_calls == 0, "2 **没有**调用 _learn_tools")
    ok(len(b.chat_calls) == 1, "2 只有 1 次主回复模型调用")
    kw = b.chat_calls[0]["kw"]
    ok("tools" not in kw and "tool_choice" not in kw, "2 extra 里没有 tools/tool_choice")
    ok(not has_system(reply_msgs(b), _TEXT_TOOL_HINT), "2 不挂 [tool] 提示（默认 auto -> 关）")
    ok(not has_system(reply_msgs(b), _TEXT_MEMORY_HINT), "2 不挂 [记住] 提示（默认 auto -> 关）")
    ok(not has_system(reply_msgs(b), FAKE_NOTE), "2 没有「没有联网/记忆工具」假提示")
    ok(not has_system(reply_msgs(b), "换个模型再问"), "2 不会向用户甩锅给模型")


async def case_none_caps_unsupported():
    print("\n3) none + 模型不支持工具调用：仍然没有假提示（那是 auto 才有的真话分支）")
    b = FakeBrain(main_reply_tools="none", caps={"vision": True, "tool_calls": False})
    await run_reply(b)
    ok(not has_system(reply_msgs(b), FAKE_NOTE), "3 none 模式不出现假提示")
    ok(len(b.chat_calls) == 1, "3 只有 1 次调用")

    auto = FakeBrain(main_reply_tools="auto", caps={"vision": True, "tool_calls": False})
    await run_reply(auto)
    ok(has_system(reply_msgs(auto), FAKE_NOTE), "3 auto 模式保持现状（模型不支持时提示）")
    ok(has_system(reply_msgs(auto), _TEXT_TOOL_HINT), "3 auto 模式仍挂 [tool] 提示（现状）")
    ok(has_system(reply_msgs(auto), _TEXT_MEMORY_HINT), "3 auto 模式仍挂 [记住] 提示（现状）")


# ---------------------------------------------------------------- 4. 文本协议不执行

async def case_text_protocol_off():
    print("\n4) 文本协议默认关：只剥标记、不执行（[tool] / [记住]）")
    b = FakeBrain(main_reply_tools="none",
                  reply_text='这是回复\n[tool] {"name":"kb","args":{"query":"x"}}\n[记住] {"kind":"人物事实","subject":"小明","content":"喜欢猫"}')
    text = await run_reply(b)
    ok("[tool]" not in text and "[记住]" not in text, "4 标记被剥掉（不漏给用户）")
    ok("这是回复" in text, "4 正文保留")
    ok(b.text_tool_calls == 0, "4 [tool] **没有**被执行")
    ok(b.text_memory_calls == 0, "4 [记住] **没有**被执行")
    ok(len(b.chat_calls) == 1, "4 没有第二轮模型调用")

    # auto + 模型不支持 tools（= 现状里唯一会走文本协议的路径）：[记住] 照旧执行
    b2 = FakeBrain(caps={"vision": True, "tool_calls": False},
                   reply_text='答\n[记住] {"kind":"群梗","subject":"上道","content":"梗"}')
    await run_reply(b2)
    ok(b2.learn_calls == 1 and b2.text_memory_calls == 1, "4 auto 模式保持现状（[记住] 照旧执行）")


async def case_text_protocol_on():
    print("\n5) 独立开关：text_tools=on / text_memory=on 在 none 模式下仍可用（显式选择）")
    b = FakeBrain(main_reply_tools="none", text_tools="on",
                  reply_text='先查\n[tool] {"name":"kb","args":{"query":"x"}}')
    text = await run_reply(b)
    ok(has_system(reply_msgs(b), _TEXT_TOOL_HINT), "5 text_tools=on 挂提示")
    ok(b.text_tool_calls == 1, "5 text_tools=on 会执行 [tool]")
    ok(len(b.chat_calls) == 2, "5 执行后有第二轮模型调用")
    ok(text == "主回复正文", "5 最终拿二跳正文")

    b2 = FakeBrain(main_reply_tools="none", text_memory="on",
                   reply_text='答\n[记住] {"kind":"群梗","subject":"上道","content":"梗"}')
    await run_reply(b2)
    ok(has_system(reply_msgs(b2), _TEXT_MEMORY_HINT), "5 text_memory=on 挂提示")
    ok(b2.text_memory_calls == 1, "5 text_memory=on 会执行 [记住]")


async def case_text_protocol_off_explicit():
    print("\n6) 显式 off：auto 模式下（模型不支持 tools）也不执行，但标记照样剥掉、提示也不挂")
    b = FakeBrain(caps={"vision": True, "tool_calls": False}, text_tools="off", text_memory="off",
                  reply_text='答\n[tool] {"name":"kb","args":{"query":"x"}}\n[记住] {"kind":"群梗","subject":"x","content":"y"}')
    text = await run_reply(b)
    ok(b.learn_calls == 1, "6 auto 仍会调 _learn_tools（模式没变）")
    ok(b.text_tool_calls == 0 and b.text_memory_calls == 0, "6 文本协议都**不执行**")
    ok("[tool]" not in text and "[记住]" not in text, "6 标记仍然被剥掉（不漏给用户）")
    ok(not has_system(reply_msgs(b), _TEXT_TOOL_HINT), "6 off 时连提示也不挂")


async def case_auto_no_tools_available():
    print("\n7) auto + 没有任何可挂的工具（_learn_tools=None）：**不挂**文本协议（现状不变）")
    b = FakeBrain()
    b._learn_tools = lambda: None                 # learn/web 全关 + 注册表空
    await run_reply(b)
    ok(not has_system(reply_msgs(b), _TEXT_TOOL_HINT), "7 不挂 [tool] 提示（以前也不挂）")
    ok(not has_system(reply_msgs(b), _TEXT_MEMORY_HINT), "7 不挂 [记住] 提示（以前也不挂）")
    ok(b.chat_calls[0]["kw"].get("tools") is None, "7 没有 tools 字段")
    ok(len(b.chat_calls) == 1, "7 只有 1 次调用")


async def main():
    await case_auto_unchanged()
    await case_none_basic()
    await case_none_caps_unsupported()
    await case_text_protocol_off()
    await case_text_protocol_on()
    await case_text_protocol_off_explicit()
    await case_auto_no_tools_available()

    print("\n".join("  [OK] " + n for n in OK))
    if BAD:
        print("\n".join("  [FAIL] " + n for n in BAD))
        print("\n[FAIL] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)))
        return 1
    print("\n[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
