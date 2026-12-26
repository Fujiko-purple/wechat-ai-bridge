# -*- coding: utf-8 -*-
"""llm/tests_support_units.py —— llm/support/* 直接单测（2026-10-19 第二阶段重构）

为什么单独补：这些纯工具以前只被 brain.py 的巨石测试间接覆盖；
拆分后必须独立验证，防未来漂移。覆盖：
1) errors：超时判定 / HTTP 状态 / 错误摘要不抛
2) caps：内置能力表 / 错误分类 / 参数剥离 / 优先级合并
3) effort：挡位按模型族归一 / 「这家不支持」记忆 / 重置
4) stream：流式 chunk 累加 / 假响应形状 / 空响应预算判断
5) settings：设置路径解析 / JSON 读取兜底 / 当前账号绑定
"""
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, ".")

from llm.support import caps as C
from llm.support import effort as E
from llm.support import errors as ERR
from llm.support import settings as S
from llm.support import stream as STR

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


def main():
    # 1) errors
    check(ERR._is_timeout(TimeoutError()) is True, "1 TimeoutError -> 超时")
    check(ERR._is_timeout(ValueError("x")) is False, "1 普通异常不是超时")
    check(ERR._brief_err(ValueError("坏了")) == "坏了", "1 错误摘要取异常文本")
    check(ERR._msg_shape(SimpleNamespace(content="", tool_calls=None)) is not None, "1 _msg_shape 不抛")
    e400 = SimpleNamespace(status_code=400)
    check(ERR._http_status(e400) == 400, "1 取 HTTP 状态码")
    check(ERR._http_status(ValueError("x")) is None, "1 没状态码 -> None")

    # 2) caps
    b = C.builtin_caps("gpt-4o-mini")
    check(isinstance(b, dict) and b.get("tool_calls") in (True, False), "2 内置表命中 gpt-4o")
    check(C.builtin_caps("totally-unknown-model") == {}, "2 未知模型 -> 空（交给探测）")
    check(C._caps_error_kind("stream error: image not supported") == "image", "2 错误分类 image")
    check(C._caps_error_kind("Playground 通道暂不支持 tools 声明") == "tools", "2 错误分类 tools（中文）")
    check(C._caps_error_kind("rate limit") == "other", "2 其它错误分类 other")
    kw = {"tools": [1], "tool_choice": "auto", "temperature": 0.3}
    stripped = C._strip_tools(kw)
    check("tools" not in stripped and stripped.get("temperature") == 0.3, "2 剥离 tools 不原地改")
    check("tools" in kw, "2 原 dict 未被修改")
    check(C._tools_reject_reason(e400) == "", "2 400 但文本不是 tools -> 不降级")
    check(C.resolve_caps({"vision": True}, {"tool_calls": True}, "gpt-x")["vision"] is True,
          "2 手动能力优先")
    check(C.resolve_caps({}, {}, "nope-model")["vision"] is None, "2 全未知 -> None")
    check(C._prov_name({"base_url": "https://x"}) == "https://x", "2 服务商名字兜底 base_url")

    # 3) effort
    check(E.effort_for_model("", "ais-gemini-3.8-flash", "max") in ("high", "max"), "3 ais 族 max 归一")
    E.reset_effort_memory()
    check(E.effort_unsupported("https://a", "m") is None, "3 未标记 -> None")
    E.mark_effort_unsupported("https://a", "m", reason="400")
    got = E.effort_unsupported("https://a", "m")
    check(got is not None and "400" in str(got), "3 标记后能读回原因")
    check(E.effort_for_model("https://a", "m", "max") == "", "3 不支持挡位的模型 -> 不发该参数")
    E.reset_effort_memory()
    check(E.effort_unsupported("https://a", "m") is None, "3 reset 清空记忆")

    # 4) stream
    acc = {"content": [], "reason": [], "tools": {}, "finish": "",
           "usage": None, "chunks": 0, "last": None}
    c1 = SimpleNamespace(
        usage=None, choices=[SimpleNamespace(
            finish_reason=None,
            delta=SimpleNamespace(content="你好", reasoning_content="想一下",
                                  tool_calls=[SimpleNamespace(index=0, id="call_1",
                                                              function=SimpleNamespace(name="kb", arguments='{"q"'))]))])
    c2 = SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=2, total_tokens=3),
        choices=[SimpleNamespace(
            finish_reason="tool_calls",
            delta=SimpleNamespace(content=None, reasoning_content=None,
                                  tool_calls=[SimpleNamespace(index=0, id=None,
                                                              function=SimpleNamespace(name=None, arguments=': 1}'))]))])
    STR._absorb_chunk(acc, c1)
    STR._absorb_chunk(acc, c2)
    check("".join(acc["content"]) == "你好", "4 正文累加")
    check("".join(acc["reason"]) == "想一下", "4 思考累加")
    check(acc["finish"] == "tool_calls", "4 finish_reason 记录")
    check(acc["usage"] is not None and acc["usage"].total_tokens == 3, "4 usage 记录")
    check(acc["tools"][0]["id"] == "call_1" and acc["tools"][0]["name"] == "kb", "4 tool_calls 分片拼接")
    resp = STR._fake_resp(acc, {"ttfb": 1})
    check(resp.choices[0].message.content == "你好", "4 假响应正文")
    check(resp.choices[0].message.tool_calls[0].function.arguments == '{"q": 1}', "4 假响应工具参数完整")
    check(resp.choices[0].finish_reason == "tool_calls", "4 假响应 finish_reason")
    check(resp.usage is not None and resp._stream_meta == {"ttfb": 1}, "4 假响应 usage/meta")
    empty_len = ERR._EmptyResponse("x", resp=SimpleNamespace(
        choices=[SimpleNamespace(finish_reason="length")]))
    check(STR._empty_needs_budget(empty_len) is True, "4 finish=length 值得加预算重试")
    empty_stop = ERR._EmptyResponse("x", resp=SimpleNamespace(
        choices=[SimpleNamespace(finish_reason="stop")]))
    check(STR._empty_needs_budget(empty_stop) is False, "4 finish=stop 不值得重试")
    check(STR._empty_needs_budget(RuntimeError("x")) is False, "4 非空响应异常 -> False")
    check(STR._MAX_RETRY_BUDGET == 30000, "4 重试预算上限 30000")

    # 5) settings
    calls = []
    orig_read = S._account_paths.read_path
    tmp = Path(tempfile.mkdtemp(prefix="wxbot_support_settings_"))
    try:
        S._account_paths.read_path = lambda kind, base_dir=None, acct_id=None: (
            calls.append((kind, str(base_dir) if base_dir else "", acct_id))
            or str(tmp / "ai.json"))
        p = S._settings_path_for("", tmp)
        check(calls[-1][2] is None, "5 无账号 -> 不传 acct_id（走迁移前路径）")
        p2 = S._settings_path_for("acct_a", tmp)
        check(calls[-1][2] == "acct_a" and str(p2).endswith("ai.json"), "5 按号 -> acct_id 传递")
    finally:
        S._account_paths.read_path = orig_read

    f = tmp / "ai.json"
    f.write_text(json.dumps({"model": "m1"}), encoding="utf-8")
    check(S.read_ai_settings(path=f) == {"model": "m1"}, "5 显式 path 读取")
    check(S.read_ai_settings(path=tmp / "nope.json") == {}, "5 不存在 -> {}（不抛）")
    bad = tmp / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    check(S.read_ai_settings(path=bad) == {}, "5 坏 JSON -> {}（不抛）")
    S.set_active_account("", settings_path=str(f))
    check(S.active_account_id() == "", "5 解绑后 active_account_id 为空")
    S.set_active_account("acct_b", settings_path=str(f))
    check(S.active_account_id() == "acct_b", "5 绑定当前账号")
    check(str(S.ai_settings_path()) == str(f), "5 绑定时优先用已解析的 settings_path")
    S.set_active_account("")
    merged = S._merge_account_settings("__no_such_account__", tmp, {"model": "m1"})
    check(isinstance(merged, dict) and "model" in merged, "5 合并兜底：坏/无账号也保留底稿")

    print("\n".join("  [OK] " + n for n in OK))
    print("\n".join("  [FAIL] " + n for n in BAD))
    print("\n[OK] 共 %d 项检查通过" % len(OK) if not BAD
          else "\n[FAIL] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)))
    return 1 if BAD else 0


if __name__ == "__main__":
    sys.exit(main())
