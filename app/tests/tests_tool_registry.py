# -*- coding: utf-8 -*-
"""app/tests_tool_registry.py —— 阶段 6：公共工具层（public / account scope）回归。

跑法：PYTHONUTF8=1 python -m app.tests_tool_registry
隔离：WXBOT_DATA_ROOT / WXBOT_LEGACY_ROOT 指向 tempfile；不启动机器人、不连微信、
      不发消息；只用假 backend / 假账号目录。

覆盖：
  1. 内置 6 个工具：4 public（search/summary/games/kb）+ 2 account（persona/stickers）
  2. list_tools / groups 按 scope 过滤：无账号只有 public；有账号 public+account
  3. account 工具无账号 -> 不可见 / 不可调（account_required）；有账号 -> available
  4. 一次注册全号可见：public 新工具对 A/B/无账号都可见；account 新工具只对账号可见
  5. call_tool 校验：未注册 / 参数缺失 / 类型 / enum / 非法账号 / 账号不一致
  6. 执行：games 真跑；search/kb/summary 后端注入后真跑；后端缺失 fail-closed
  7. 账号隔离：persona/stickers 只读当前 account_id 的私有文件（A/B 不串）
  8. 注册表不随账号变化：fingerprint / 公共分组在 A/B 下完全一致
  9. 审计：成功/失败都记、有界、不含参数原值；指纹不受 bind_backend 影响
 10. dispatch 不抛；异常分类稳定（code 可被前端/日志消费）
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

_TMP = Path(tempfile.mkdtemp(prefix="tool-reg-"))
_OLD_DATA_ROOT = os.environ.get("WXBOT_DATA_ROOT")
_OLD_LEGACY_ROOT = os.environ.get("WXBOT_LEGACY_ROOT")
os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "v2data")
os.environ["WXBOT_LEGACY_ROOT"] = str(_TMP / "legacy")
(_TMP / "legacy").mkdir(parents=True, exist_ok=True)

from app import tool_registry as tr                              # noqa: E402

RESULTS = {"pass": 0, "fail": 0}


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def _restore_env():
    for key, value, old in (
        ("WXBOT_DATA_ROOT", str(_TMP / "v2data"), _OLD_DATA_ROOT),
        ("WXBOT_LEGACY_ROOT", str(_TMP / "legacy"), _OLD_LEGACY_ROOT),
    ):
        if old is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = old


def _write_persona(acct, text):
    p = Path(os.environ["WXBOT_DATA_ROOT"]) / "accounts" / acct / "persona.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _write_stickers(acct, tags):
    from accounts.private import AccountAssets
    assets = AccountAssets(acct)
    assets.write_stickers({"schema": "stickers.selection.v1", "enabled": True,
                           "ids": list(tags), "tags": list(tags), "blacklist": []})


def _names(rows):
    return [r["name"] for r in rows]


async def main_async():
    print("=" * 72)
    print("阶段 6 工具注册表回归：public/account scope + 账号上下文 + 执行闸门")
    print("=" * 72)

    # ============ 1. 内置工具与 fingerprint ============
    print("\n1) 内置工具：4 public + 2 account")
    d = tr.describe("acct-a")
    names = _names(d["groups"]["public"])
    check(names == ["search", "summary", "games", "kb"],
          "public 组 = search/summary/games/kb（实际 %s）" % names)
    acc_names = _names(d["groups"]["account"])
    check(acc_names == ["persona", "stickers"],
          "account 组 = persona/stickers（实际 %s）" % acc_names)
    check(all(t["scope"] == "public" for t in d["groups"]["public"]),
          "public 组内 scope 全是 public")
    check(all(t["scope"] == "account" for t in d["groups"]["account"]),
          "account 组内 scope 全是 account")
    check(d["counts"]["public"] == 4 and d["counts"]["account"] == 2,
          "counts = 4 public / 2 account")
    fp = tr.fingerprint()
    check(len(fp) == 64 and all(c in "0123456789abcdef" for c in fp),
          "fingerprint 是 64 位 sha256")
    check(d["schema"] == "tools.v1" and d["account_id"] == "acct-a",
          "describe schema / account_id 正确")
    check("所有账号自动可用" in d["note"], "describe 带公共/账号口径说明")

    # ============ 2. 按 scope 过滤 ============
    print("\n2) list_tools：无账号只有 public；有账号 public+account")
    no_acct = tr.list_tools()
    check(_names(no_acct) == ["search", "summary", "games", "kb"],
          "list_tools() 无账号 -> 只返回 public（4 个）")
    with_acct = tr.list_tools("acct-a")
    check(_names(with_acct) == ["search", "summary", "games", "kb", "persona", "stickers"],
          "list_tools(acct) -> public + account（6 个）")
    check(_names(tr.list_tools(scope="public")) == ["search", "summary", "games", "kb"],
          "scope=public 只返回公共组")
    check(tr.list_tools(scope="account") == [],
          "scope=account 且无账号 -> 空（不可见，不是可调列表）")
    check(_names(tr.list_tools("acct-a", scope="account")) == ["persona", "stickers"],
          "scope=account 且有账号 -> 只返回账号组")
    try:
        tr.list_tools(scope="group")
        check(False, "非法 scope 应报错")
    except tr.ToolArgumentError:
        check(True, "非法 scope -> ToolArgumentError")
    pub_no = {x["name"]: x for x in tr.groups()["public"]}
    check(pub_no["search"]["available"] is True and pub_no["search"]["visible"] is True,
          "public 工具无账号也 available/visible")
    acc_no = {x["name"]: x for x in tr.groups()["account"]}
    check(acc_no["persona"]["available"] is False and acc_no["persona"]["visible"] is False,
          "account 工具无账号 -> 不可见 + 不可用")
    check(acc_no["persona"]["available_reason"] == "no_account",
          "无账号原因 = no_account")
    acc_yes = {x["name"]: x for x in tr.groups("acct-a")["account"]}
    check(acc_yes["persona"]["available"] is True and acc_yes["persona"]["visible"] is True,
          "account 工具带账号 -> visible/available")
    check(acc_yes["persona"]["available_reason"] == "",
          "带账号时没有不可用原因")

    # ============ 3. 注册 / 注销 / 校验 ============
    print("\n3) 注册：一次登记，全号可见；重名/坏声明拒绝")

    def echo_handler(ctx, args):
        return {"echo": args.get("text", ""), "account_id": ctx.account_id,
                "scope": ctx.scope, "call_id": ctx.call_id}

    spec = tr.register({
        "name": "echo_tool", "description": "回显一段文本（测试用公共工具）",
        "scope": "public", "effect": "read", "category": "测试",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string"}}, "required": []},
        "handler": echo_handler,
    })
    check(spec.name == "echo_tool" and spec.scope == "public", "register 返回 ToolSpec")
    check("echo_tool" in _names(tr.list_tools()), "新 public 工具对无账号可见")
    check("echo_tool" in _names(tr.list_tools("acct-a")), "新 public 工具对账号 A 可见")
    check("echo_tool" in _names(tr.list_tools("acct-b")), "新 public 工具对账号 B 可见")
    try:
        tr.register({"name": "echo_tool", "description": "重名工具", "scope": "public",
                     "handler": echo_handler})
        check(False, "重名注册应失败")
    except tr.ToolDuplicate as e:
        check(e.code == "duplicate", "重名注册 -> duplicate")
    for bad, label in (
        ({"name": "Bad-Name", "description": "坏名字", "scope": "public"}, "坏名字"),
        ({"name": "bad_scope", "description": "坏作用域", "scope": "group"}, "坏 scope"),
        ({"name": "bad_effect", "description": "坏副作用", "scope": "public",
          "effect": "evil"}, "坏 effect"),
        ({"name": "short_desc", "description": "x", "scope": "public"}, "太短说明"),
        ({"name": "no_handler_backend", "description": "缺适配器", "scope": "public",
          "uses_backend": True}, "uses_backend 但无 handler"),
    ):
        try:
            tr.register(bad)
            check(False, "%s 应被拒绝" % label)
        except tr.ToolArgumentError:
            check(True, "%s -> ToolArgumentError" % label)
    check(tr.unregister("echo_tool") is True, "unregister 返回 True")
    check(tr.unregister("echo_tool") is False, "重复 unregister 返回 False")
    check("echo_tool" not in _names(tr.list_tools("acct-a")), "注销后对账号也不可见")

    async def who_handler(ctx, args):
        return {"who": ctx.account_id}

    tr.register({
        "name": "who_tool", "description": "返回当前账号（测试用账号工具）",
        "scope": "account", "effect": "read", "handler": who_handler,
        "parameters": {"type": "object", "properties": {}},
    })
    check("who_tool" not in _names(tr.list_tools()), "account 新工具对无账号不可见")
    check("who_tool" in _names(tr.list_tools("acct-a")), "account 新工具对 A 可见")
    check("who_tool" in _names(tr.list_tools("acct-b")), "account 新工具对 B 可见（同一声明）")

    # ============ 4. 调用闸门 ============
    print("\n4) call_tool：scope / 账号上下文 / 参数校验")
    out = await tr.call_tool("games", {}, "acct-a")
    check(isinstance(out, dict) and out.get("op") == "list", "games 真执行返回 op=list")
    check(out.get("count") == 3, "games 列出 3 个玩法（dice/tarot/blackjack）")
    res = await tr.dispatch("nope_tool", {}, "acct-a")
    check(res["ok"] is False and res["code"] == "not_found", "未注册 -> dispatch code=not_found")
    res = await tr.dispatch("persona", {}, "")
    check(res["ok"] is False and res["code"] == "account_required",
          "account 工具无账号 -> account_required")
    res = await tr.dispatch("persona", {}, "bad/../id")
    check(res["ok"] is False and res["code"] == "invalid_args",
          "非法 account_id -> invalid_args（路径守卫前就拒）")
    res = await tr.dispatch("persona", "not-a-dict", "acct-a")
    check(res["ok"] is False and res["code"] == "invalid_args", "args 非对象 -> invalid_args")
    res = await tr.dispatch("search", {}, "acct-a")
    check(res["ok"] is False and res["code"] == "invalid_args",
          "search 缺 query -> 先报 invalid_args（参数校验在后端检查之前）")
    res = await tr.dispatch("search", {"query": "x", "top_k": "many"}, "acct-a")
    check(res["ok"] is False and res["code"] == "invalid_args", "top_k 类型错 -> invalid_args")
    res = await tr.dispatch("search", {"query": "x"}, "acct-a", expected_account="acct-b")
    check(res["ok"] is False and res["code"] == "account_mismatch",
          "expected_account 不一致 -> account_mismatch")
    res = await tr.dispatch("search", {"query": "x"}, "acct-a")
    check(res["ok"] is False and res["code"] == "backend_not_bound",
          "后端没接线 -> backend_not_bound（fail-closed）")
    res = await tr.dispatch("games", {"op": "play"}, "acct-a")
    check(res["ok"] is False and res["code"] == "invalid_args", "enum 外取值 -> invalid_args")
    res = await tr.dispatch("who_tool", {}, "acct-a")
    check(res["ok"] is True and res["result"]["who"] == "acct-a",
          "account 工具拿到注入的 account_id")
    res = await tr.dispatch("who_tool", {}, "acct-b")
    check(res["result"]["who"] == "acct-b", "换账号后拿到 B（注册表不变）")

    # ============ 5. 后端注入 ============
    print("\n5) bind_backend：search/kb/summary 注入后真跑")
    seen = []

    async def fake_search(args, ctx):
        seen.append({"query": args.get("query"), "account": ctx.account_id,
                     "group": ctx.group_id, "epoch": ctx.epoch, "scope": ctx.scope})
        return {"hits": [{"text": "命中 " + str(args.get("query"))}], "top_k": args.get("top_k", 8)}

    tr.bind_backend("search", fake_search)
    check(tr.has_backend("search") is True, "bind_backend 后 has_backend=True")
    res = await tr.dispatch("search", {"query": "助手", "top_k": 3}, "acct-a",
                            group_id="g1@chatroom", epoch=7)
    check(res["ok"] is True and res["result"]["hits"][0]["text"] == "命中 助手",
          "search 真跑并返回后端结果")
    check(seen and seen[0]["account"] == "acct-a" and seen[0]["group"] == "g1@chatroom"
          and seen[0]["epoch"] == 7 and seen[0]["scope"] == "public",
          "ctx 注入 account/group/epoch/scope，工具无权自己选账号")
    check(tr.describe("acct-a")["groups"]["public"][0]["executable"] is True,
          "接线后 search executable=True")
    try:
        tr.bind_backend("search", fake_search)
        check(False, "重复 bind 应失败")
    except tr.ToolDuplicate:
        check(True, "重复 bind -> duplicate（replace=True 才覆盖）")
    tr.bind_backend("search", fake_search, replace=True)
    check(True, "replace=True 可覆盖后端")

    async def boom(args, ctx):
        raise RuntimeError("模拟后端爆炸")

    tr.bind_backend("kb", boom)
    res = await tr.dispatch("kb", {"query": "x"}, "acct-a")
    check(res["ok"] is False and res["code"] == "handler_error",
          "后端抛异常 -> handler_error（不静默）")

    tr.bind_backend("summary", lambda args, ctx: {"group": args.get("group_id", "")})
    res = await tr.dispatch("summary", {"group_id": "g1"}, "acct-a")
    check(res["ok"] is True and res["result"]["group"] == "g1", "sync backend 也支持")

    # ============ 6. 账号隔离（persona / stickers） ============
    print("\n6) 账号隔离：A 的人设/表情不会被 B 读到")
    _write_persona("acct-a", "我是 A 的人设")
    _write_persona("acct-b", "我是 B 的人设")
    a = await tr.call_tool("persona", {}, "acct-a")
    b = await tr.call_tool("persona", {}, "acct-b")
    check(a["text"] == "我是 A 的人设" and a["source"] == "private",
          "A 读到 A 的私有 persona")
    check(b["text"] == "我是 B 的人设" and b["source"] == "private",
          "B 读到 B 的私有 persona")
    check(a["path"] != b["path"], "A/B 人设路径不同")
    pa = await tr.call_tool("persona", {"op": "path"}, "acct-a")
    check(pa["path"].endswith("acct-a\\persona.md") or pa["path"].endswith("acct-a/persona.md"),
          "op=path 只返回当前账号路径")
    _write_stickers("acct-a", ["笑"])
    _write_stickers("acct-b", ["无语"])
    sa = await tr.call_tool("stickers", {}, "acct-a")
    sb = await tr.call_tool("stickers", {}, "acct-b")
    check(sa["selection"]["tags"] == ["笑"] and sb["selection"]["tags"] == ["无语"],
          "A/B 表情选择互不串")

    # ============ 7. 注册表不随账号变化 ============
    print("\n7) 不变量：注册表一个字节都不变")
    fp_a = tr.fingerprint()
    before_public = json.dumps(tr.groups("acct-a")["public"], ensure_ascii=False, sort_keys=True)
    await tr.call_tool("persona", {}, "acct-b")
    fp_b = tr.fingerprint()
    after_public = json.dumps(tr.groups("acct-b")["public"], ensure_ascii=False, sort_keys=True)
    check(fp_a == fp_b, "调用 A/B 后 fingerprint 不变")
    check(before_public == after_public, "A/B 下 public 分组描述逐字节一致")
    check(not hasattr(tr.DEFAULT_REGISTRY, "current_account")
          and not hasattr(tr.DEFAULT_REGISTRY, "account_state"),
          "注册表没有 current_account / account_state 这类账号状态")

    # ============ 8. 审计 ============
    print("\n8) 审计：有界、不含参数原值")
    calls = tr.recent_calls(5)
    check(len(calls) == 5, "recent_calls(5) 只返回 5 条")
    check(all("args_digest" in c and "args_keys" in c for c in calls),
          "审计含 args_digest / args_keys")
    check(all("query" not in json.dumps(c) for c in calls),
          "审计不含参数原值（只有 digest/键名）")
    small = tr.ToolRegistry(audit_size=3)
    small.register({"name": "tiny_tool", "description": "审计上限测试", "scope": "public",
                    "handler": echo_handler})
    for i in range(6):
        await small.call_tool("tiny_tool", {"text": str(i)})
    check(len(small.recent_calls(10)) == 3, "审计队列有界（audit_size=3）")
    check(small.recent_calls(1)[0]["ok"] is True, "最新一条审计在队首")

    # ============ 9. dispatch 不抛 + reset ============
    print("\n9) dispatch 永不抛；reset 回内置")
    res = await tr.dispatch("definitely_missing", {"x": 1}, None)
    check(res["ok"] is False and res["code"] == "not_found" and res["account_id"] == "",
          "dispatch 未知工具不抛，返回结构化错误")
    tr.register({"name": "temp_tool", "description": "临时工具", "scope": "public",
                 "handler": echo_handler})
    check("temp_tool" in _names(tr.list_tools()), "临时工具已登记")
    tr.reset()
    check("temp_tool" not in _names(tr.list_tools()), "reset 后临时工具消失")
    check(_names(tr.list_tools("acct-a")) == ["search", "summary", "games", "kb",
                                              "persona", "stickers"],
          "reset 后恢复 6 个内置工具")
    check(tr.has_backend("search") is False, "reset 也清掉 backend 绑定")

    # 清理账号工具（内置的 persona/stickers 保留）
    tr.unregister("who_tool")


def main():
    logging.basicConfig(level=logging.CRITICAL)
    try:
        asyncio.run(main_async())
    finally:
        _restore_env()
    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
