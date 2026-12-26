# -*- coding: utf-8 -*-

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("WXBOT_TEST", "1")
os.environ.setdefault("BOT_DATA_DIR", tempfile.mkdtemp(prefix="wxb-effort-"))

import llm.brain as brain_mod                                    # noqa: E402
from llm.brain import Brain                                      # noqa: E402

OK, BAD = [], []


def ok(cond, name):
    (OK if cond else BAD).append(name)
    print("  [%s] %s" % ("OK" if cond else "FAIL", name))


BASE = "http://unit.test/v1"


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
    def __init__(self, content="好的"):
        self.choices = [_Choice(content)]
        self.usage = _Usage()


class _Completions:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    async def create(self, **kw):
        self.calls.append(dict(kw))
        item = self.script.pop(0) if self.script else _Resp()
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


def make_brain(root, client, model="pg-gemini-3.8-flash"):
    prov = {"name": "aistudio-cl", "base_url": BASE, "api_key": "k-test", "model": model}
    cfg = {"base_url": BASE, "api_key": "k-test", "model": model,
           "log_prompts": False, "stream_reply": False, "max_retries": 0,
           "temperature": 0.7, "max_tokens": 128,
           "learn_enabled": False, "web_tools_enabled": False,
           "prompt_log_dir": str(Path(root) / "prompts")}
    sp = Path(root) / "ai_settings.json"
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps({
        "providers": [{"id": "p1", "name": "aistudio-cl", "base_url": BASE,
                       "api_key": "k-test", "enabled": True,
                       "models": [{"id": model, "name": model, "enabled": True}]}],
        "active_provider": "p1", "active_model": model,
    }, ensure_ascii=False), encoding="utf-8")
    b = Brain(cfg, persona_path=str(Path(root) / "persona.md"),
              kb_dir=str(Path(root) / "kb"), settings_path=str(sp))
    b._provider_chain = lambda include_tripped=False: [dict(prov)]
    b._client_for = lambda *a, **k: client
    b.store = None
    b._tools_autoprobe_on = False
    b.persona = lambda group_id="": "你是测试机器人（人设桩）"
    b.sticker_tags = lambda: ""
    return b


MSGS = [{"role": "system", "content": "系统"}, {"role": "user", "content": "在吗"}]


# ============================================================
# 1) 判据
# ============================================================
def case_classify():
    print("\n1) 判据：只有 400/422 + 明确提 reasoning_effort 才降级")
    real = "Invalid reasoning_effort: max. Valid values are: high, low, medium, minimal, none"
    ok(bool(brain_mod._effort_reject_reason(_Err(400, real))), "1 实测原文 -> 判成挡位问题")
    ok(bool(brain_mod._effort_reject_reason(_Err(422, real))), "1 422 也算（部分中转写法）")
    ok(brain_mod._effort_reject_reason(_Err(400, "invalid model id: xyz")) == "",
       "1 别的 400 -> 不降级")
    ok(brain_mod._effort_reject_reason(_Err(500, real)) == "",
       "1 500 不降级（瞬时故障照旧重试/换家）")
    ok(brain_mod._effort_reject_reason(RuntimeError(real)) == "",
       "1 没有状态码 -> 不降级（网络错误不能误判）")


# ============================================================
# 2) 归一
# ============================================================
def case_normalize():
    print("\n2) 归一：ais-* 的 max->high；别的族原样；空值不发")
    brain_mod.reset_effort_memory()
    ok(brain_mod.effort_for_model(BASE, "ais-gemini-3.8-flash", "max") == "high",
       "2 ais-* + max -> high")
    ok(brain_mod.effort_for_model(BASE, "ais-gemini-3.7-flash", "max") == "high",
       "2 同族 3.7 也一样")
    ok(brain_mod.effort_for_model(BASE, "pg-gemini-3.8-flash", "max") == "max",
       "2 pg-* 保持 max")
    ok(brain_mod.effort_for_model(BASE, "build-gemini-3.8-flash", "max") == "max",
       "2 build-* 保持 max")
    ok(brain_mod.effort_for_model(BASE, "agy-gemini-3.8-flash-high", "max") == "max",
       "2 agy-* 保持 max")
    ok(brain_mod.effort_for_model(BASE, "ais-gemini-3.8-flash", "low") == "low",
       "2 ais-* + low 原样（low 本来就合法）")
    ok(brain_mod.effort_for_model(BASE, "ais-gemini-3.8-flash", "") == "",
       "2 空挡位 -> 不发")
    ok(brain_mod.effort_for_model(BASE, "pg-gemini-3.8-flash", "high") == "high",
       "2 非 max 值不参与映射")


# ============================================================
# 3) ais：第一次就带 high（不白挨一次 400）
# ============================================================
async def case_ais_no_wasted_request(root):
    print("\n3) ais 模型：第一次请求就带 high（零多余请求）")
    brain_mod.reset_effort_memory()
    client = FakeClient([_Resp("你好")])
    b = make_brain(root / "case3", client, model="ais-gemini-3.8-flash")

    resp, prov = await b._chat(MSGS, temperature=0.7, max_tokens=64,
                               reasoning_effort="max")
    ok(len(client.calls) == 1, "3 只发一次（没有先 400 再重试）")
    ok(client.calls[0].get("reasoning_effort") == "high",
       "3 实际发出去的是 high")
    ok((resp.choices[0].message.content or "") == "你好", "3 正常拿到回复")
    ok(brain_mod.effort_unsupported(BASE, "ais-gemini-3.8-flash") is None,
       "3 没建立旁路（这不是错误，只是映射）")


# ============================================================
# 4) 未知模型：400 -> 去参数重试一次 + 旁路
# ============================================================
async def case_unknown_fallback(root):
    print("\n4) 未知模型：400 拒挡位 -> 去掉 reasoning_effort 重试一次")
    brain_mod.reset_effort_memory()
    real = "Invalid reasoning_effort: max. Valid values are: high, low, medium, minimal, none"
    client = FakeClient([_Err(400, real), _Resp("回答")])
    b = make_brain(root / "case4", client, model="foo-unknown-model")

    resp, _p = await b._chat(MSGS, temperature=0.7, max_tokens=64,
                             reasoning_effort="max")
    ok(len(client.calls) == 2, "4 多打一次（降级重试一次）")
    ok(client.calls[0].get("reasoning_effort") == "max", "4 第一次发的是 max")
    ok("reasoning_effort" not in client.calls[1], "4 重试不再带 reasoning_effort")
    ok((resp.choices[0].message.content or "") == "回答", "4 降级后拿到回复")
    ent = brain_mod.effort_unsupported(BASE, "foo-unknown-model")
    ok(bool(ent) and "reasoning_effort" in str(ent.get("reason") or ""),
       "4 内存旁路已记录（带原因）")

    # 第二次请求：旁路生效 -> 一次发出，且根本不带该参数
    client.completions.script.append(_Resp("第二次"))
    resp2, _p2 = await b._chat(MSGS, temperature=0.7, max_tokens=64,
                               reasoning_effort="max")
    ok(len(client.calls) == 3, "4 第二次只发一次（不再白挨 400）")
    ok("reasoning_effort" not in client.calls[2], "4 第二次直接不声明挡位")
    ok((resp2.choices[0].message.content or "") == "第二次", "4 第二次正常回复")


# ============================================================
# 5) 别的 400 不被误吞
# ============================================================
async def case_other_400(root):
    print("\n5) 别的 400：不降级、不吞异常、不建旁路")
    brain_mod.reset_effort_memory()
    client = FakeClient([_Err(400, "invalid model id: xyz")])
    b = make_brain(root / "case5", client, model="foo-unknown-model")
    caught = None
    try:
        await b._chat(MSGS, temperature=0.7, max_tokens=64, reasoning_effort="max")
    except Exception as e:                                       # noqa: BLE001
        caught = e
    ok(caught is not None, "5 直接失败（不吞异常）")
    ok(len(client.calls) == 1, "5 只发一次（没降级重试）")
    ok(brain_mod.effort_unsupported(BASE, "foo-unknown-model") is None,
       "5 没建立挡位旁路")


# ============================================================
# 6) pg 路径逐字不变
# ============================================================
async def case_pg_unchanged(root):
    print("\n6) pg 路径：挡位 max 原样发出（回归）")
    brain_mod.reset_effort_memory()
    client = FakeClient([_Resp("好")])
    b = make_brain(root / "case6", client, model="pg-gemini-3.8-flash")
    await b._chat(MSGS, temperature=0.7, max_tokens=64, reasoning_effort="max")
    ok(len(client.calls) == 1, "6 只发一次")
    ok(client.calls[0].get("reasoning_effort") == "max", "6 pg 的 max 原样发出")


# ============================================================
# main
# ============================================================
async def main():
    root = Path(tempfile.mkdtemp(prefix="wxb-effort-run-"))
    case_classify()
    case_normalize()
    await case_ais_no_wasted_request(root)
    await case_unknown_fallback(root)
    await case_other_400(root)
    await case_pg_unchanged(root)
    print("\n[%s] 共 %d 项检查通过，%d 项失败" % (
        "OK" if not BAD else "FAIL", len(OK), len(BAD)))
    if BAD:
        for name in BAD:
            print("  ✗ %s" % name)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
