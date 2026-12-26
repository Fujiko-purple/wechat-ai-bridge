# -*- coding: utf-8 -*-
"""新上下文记录字段：完整请求元信息 / 工具 schema / 工具耗时。"""
import os
import sys
import time

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import prompts.prompt_log as pl
import llm.brain as brain

RESULTS = {"pass": 0, "fail": 0}


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def case_request_meta():
    cap = {}
    orig = brain.prompt_log.record
    brain.prompt_log.record = lambda **kw: cap.update(kw)
    try:
        msgs = [{"role": "user", "content": "hi"}]
        kw = {"temperature": 0.7, "max_tokens": 256,
              "tools": [{"type": "function",
                         "function": {"name": "web_search",
                                      "parameters": {"type": "object"}}}]}
        brain._prompt_log_record(msgs, kw, kind="reply", group_id="g", speaker="s",
                                 p={"name": "prov", "model": "m1"}, resp=None,
                                 attempts=[], ok=True, error="",
                                 started=time.perf_counter() - 0.01)
    finally:
        brain.prompt_log.record = orig
    req = cap.get("request") or {}
    check(req.get("model") == "m1", "request.model 落盘")
    check(req.get("temperature") == 0.7, "request.temperature 落盘")
    check(bool(req.get("tools")) and req["tools"][0]["function"]["name"] == "web_search",
          "request.tools 带完整 schema")
    check("api_key" not in req and "base_url" not in req, "请求元信息不含密钥")
    check(cap.get("msgs") == msgs, "messages 仍是原样")


def case_tool_events():
    got = []
    orig_ensure = pl._ensure_thread
    orig_put = pl._q.put_nowait
    orig_enabled = pl._cfg.get("enabled")
    pl._ensure_thread = lambda: None
    pl._q.put_nowait = lambda item: got.append(item)
    pl._cfg["enabled"] = True
    try:
        pl.set_tool_events([{"name": "web_search", "ms": 12.5, "ok": True,
                             "args_chars": 10, "result_chars": 20}])
        pl.record(kind="reply", group="g", speaker="s", msgs=[],
                  request={"model": "m1", "tools": []})
    finally:
        pl._ensure_thread = orig_ensure
        pl._q.put_nowait = orig_put
        pl._cfg["enabled"] = orig_enabled
        pl.TOOL_EVENTS.set(None)
    item = got[-1] if got else {}
    ev = item.get("tool_events") or []
    check(bool(ev) and ev[0].get("name") == "web_search", "tool_events 跟随记录")
    check(ev and ev[0].get("ms") == 12.5, "工具耗时 ms 落盘")
    check((item.get("request") or {}).get("model") == "m1", "request 原样入队")


def main():
    case_request_meta()
    case_tool_events()
    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
