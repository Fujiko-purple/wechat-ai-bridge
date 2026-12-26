
from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import traceback
from pathlib import Path

import httpx

from accounts import Account, Source
from access.reader import (
    AlphaReader,
    DEFAULT_DEDUPE_MAX_PER_CONVERSATION,
    MessageDeduper,
    message_identity,
)

FAILS = []
COUNT = 0
GROUP = "123@chatroom"
GROUP2 = "456@chatroom"
UUID = "00000000-0000-4000-8000-000000000001"


def ok(condition, message):
    global COUNT
    COUNT += 1
    print(("[OK]   " if condition else "[FAIL] ") + message)
    if not condition:
        FAILS.append(message)


def make_account(root, acct_id="acct", subject="wxid_new"):
    db = Path(root) / ("db_" + acct_id)
    db.mkdir(parents=True, exist_ok=True)
    return Account(
        id=acct_id,
        subject_id=subject,
        display_name="助手乙",
        state="ready",
        sources=[Source(id="s-" + acct_id, role="session", location=str(db))],
    )


def alpha_row(local_id=7, server_id=1001, ts=1700000006000, text="你好",
              mid="msg-a", conversation=GROUP, **extra):
    row = {
        "conversation_id": conversation,
        "direction": 1,
        "id": mid,
        "kind": "text",
        "local_id": local_id,
        "platform_message_id": "",
        "refs": [],
        "sender_id": "wxid_b",
        "sender_name": "李四",
        "sent_at_unix_ms": ts,
        "server_id": server_id,
        "source_id": str(local_id),
        "source_type": 1,
        "text": text,
    }
    row.update(extra)
    return row


def weflow(row):

    return AlphaReader._to_weflow(row)


def no_server(local_id=7, conversation=GROUP, ts=1700000006000, mid=None):
    return weflow(alpha_row(
        local_id=local_id, server_id=None, conversation=conversation, ts=ts,
        mid=mid or ("row-%s" % local_id),
    ))


def reader_for(account, handler, *, poll_interval=0.005, **kwargs):
    return AlphaReader(
        account,
        {"reader": {"base_url": "http://alpha.test", "token": "tk"}},
        base_dir=".",
        transport=httpx.MockTransport(handler),
        poll_interval=poll_interval,
        **kwargs,
    )


async def close_agen(agen):
    try:
        await agen.aclose()
    except Exception:  # noqa: BLE001
        pass


# ============================================================
# 1) 跨账号身份：同 local_id 不同消息不能误删
# ============================================================
def test_cross_account_same_local_id_different_messages():
    deduper = MessageDeduper()
    # 同群、同 local_id、同毫秒 —— 旧键 (ms, localId) 会判成同一条；

    a = weflow(alpha_row(local_id=42, server_id=111, ts=1700000006000,
                         text="账号A看到的消息", mid="msg-a"))
    b = weflow(alpha_row(local_id=42, server_id=222, ts=1700000006000,
                         text="账号B看到的消息", mid="msg-b"))

    ok(message_identity(a).basis == "server_id"
       and message_identity(b).basis == "server_id",
       "身份: 两条都走 server_id 键")
    ok(message_identity(a).key != message_identity(b).key,
       "身份: 同 local_id/同毫秒但 server_id 不同 -> 键不同")
    # 旧实现（报告里的 (ms, localId)）在这里必然撞键；留一条显式回归断言。
    ok((a["sortSeq"], a["localId"]) == (b["sortSeq"], b["localId"]),
       "回归: 旧键 (ms, localId) 确实相同（证明这正是会被误删的场景）")
    ok(deduper.remember(a) is True, "跨账号: A 的消息保留")
    ok(deduper.remember(b) is True,
       "跨账号: B 的消息也保留（修复前 (ms, localId) 会误删）")
    ok(deduper.stats()["keys"] == 2 and deduper.stats()["duplicates"] == 0,
       "跨账号: 去重表里是 2 条键、0 次重复")
    ok("account_id" not in message_identity(a)._fields,
       "身份: 不含 account_id（同一条消息不能因账号不同而分裂）")


# ============================================================
# 2) 同一条消息（同 server_id）从两个账号读到 -> 一条
# ============================================================
def test_same_server_id_from_two_accounts():
    deduper = MessageDeduper()
    a = weflow(alpha_row(local_id=7, server_id=987654321, ts=1700000006000,
                         text="同一条", mid="msg-a"))
    b = weflow(alpha_row(local_id=99, server_id=987654321, ts=1700000006100,
                         text="同一条", mid="msg-b"))

    ok(message_identity(a).key == message_identity(b).key,
       "同 server_id: 不同 local_id 仍是同一个键")
    # Alpha/JSON 可能把 server_id 给成 int 或 str，键必须一致，否则跨账号
    # 会因序列化类型不同而分裂成两条。
    c = weflow(alpha_row(local_id=100, server_id="987654321",
                         text="同一条", mid="msg-c"))
    ok(message_identity(a).key == message_identity(c).key,
       "同 server_id: int 123 与 str \"123\" 归一成同一个键")
    ok(deduper.remember(a) is True, "同 server_id: A 账号先读到 -> 保留")
    ok(deduper.remember(b) is False,
       "同 server_id: B 账号再读到 -> 去重成一条（消息级，不是账号级）")
    ok(deduper.stats()["keys"] == 1 and deduper.stats()["duplicates"] == 1,
       "同 server_id: 去重表 1 条键、1 次重复")


async def test_shared_deduper_across_readers(root):
    shared = MessageDeduper()
    row_a = alpha_row(local_id=7, server_id=5550001, text="同一条", mid="m-a")
    row_b = alpha_row(local_id=99, server_id=5550001, text="同一条", mid="m-b")

    def handler_a(request):
        return httpx.Response(200, json={"messages": [row_a], "hasMore": False})

    def handler_b(request):
        return httpx.Response(200, json={"messages": [row_b], "hasMore": False})

    account_a = make_account(root / "a", "shared-a")
    account_b = make_account(root / "b", "shared-b")
    reader_a = reader_for(account_a, handler_a, deduper=shared, sse=False)
    reader_b = reader_for(account_b, handler_b, deduper=shared, sse=False)

    data_a = await reader_a.messages(GROUP)
    data_b = await reader_b.messages(GROUP)
    msg_a = data_a["messages"][0]
    msg_b = data_b["messages"][0]

    ok(reader_a.deduper is shared and reader_b.deduper is shared,
       "共享表: 两个账号实例可复用同一张 deduper（公共池地基）")
    ok(reader_a._is_duplicate_message(msg_a) is False,
       "共享表: A 账号先处理 -> 新消息")
    ok(reader_b._is_duplicate_message(msg_b) is True,
       "共享表: B 账号同 server_id -> 跳过（跨账号只留一条）")
    # messages() 是读接口，不做跨调用去重；第二次仍返回该账号自己的行。
    again = await reader_a.messages(GROUP)
    ok(len(again["messages"]) == 1
       and again["messages"][0]["conversation_id"] == GROUP,
       "共享表: messages() 行为不变（仍返回本账号的消息，不被去重表过滤）")
    await reader_a.aclose()
    await reader_b.aclose()


async def test_cross_reader_stream_dedupe(root):

    shared = MessageDeduper()
    old_a = alpha_row(local_id=1, server_id=8001, ts=1700000001000,
                      text="旧", mid="old-a")
    new_a = alpha_row(local_id=2, server_id=9001, ts=1700000002000,
                      text="同一条", mid="new-a")
    old_b = alpha_row(local_id=11, server_id=8002, ts=1700000001000,
                      text="旧", mid="old-b")
    new_b = alpha_row(local_id=99, server_id=9001, ts=1700000002000,
                      text="同一条", mid="new-b")   # 同 server_id，不同 local_id

    def make_handler(old, new):
        calls = {"n": 0}

        def handler(request):
            path = request.url.path
            if path == "/api/v1/sessions":
                return httpx.Response(200, json={
                    "account_id": UUID,
                    "items": [{"id": GROUP, "display_name": "G", "kind": 2}],
                })
            if path == "/api/v1/messages":
                calls["n"] += 1
                rows = [old] if calls["n"] == 1 else [old, new]
                return httpx.Response(200, json={"messages": rows,
                                                 "hasMore": False})
            return httpx.Response(404, json={"error": "nope"})

        return handler

    account_a = make_account(root / "sa", "stream-a")
    account_b = make_account(root / "sb", "stream-b")
    reader_a = reader_for(account_a, make_handler(old_a, new_a),
                          deduper=shared, sse=False, poll_interval=0.005)
    reader_b = reader_for(account_b, make_handler(old_b, new_b),
                          deduper=shared, sse=False, poll_interval=0.005)

    agen_a = reader_a.stream()
    event_a = await asyncio.wait_for(agen_a.__anext__(), 3)
    await close_agen(agen_a)
    ok(event_a.get("localId") == 2
       and event_a.get("conversation_id") == GROUP,
       "stream 跨账号: A 账号的消息正常推出")

    agen_b = reader_b.stream()
    try:
        await asyncio.wait_for(agen_b.__anext__(), 0.4)
        duplicate_yielded = True
    except asyncio.TimeoutError:
        duplicate_yielded = False
    finally:
        await close_agen(agen_b)
    ok(duplicate_yielded is False,
       "stream 跨账号: B 的同 server_id 消息不再 yield（消息级去重）")
    await reader_a.aclose()
    await reader_b.aclose()


# ============================================================
# 3) server_id 缺失 -> 回退 (conversation_id, local_id)
# ============================================================
def test_server_id_missing_fallback():
    deduper = MessageDeduper()
    a = no_server(local_id=5, conversation=GROUP, ts=1700000006000)
    b = no_server(local_id=5, conversation=GROUP, ts=1700000006000)
    c = no_server(local_id=5, conversation=GROUP2, ts=1700000006000)
    d = no_server(local_id=5, conversation=GROUP, ts=1700000009999)
    zero = weflow(alpha_row(local_id=5, server_id=0, conversation=GROUP,
                            ts=1700000006000, mid="zero"))

    identity = message_identity(a)
    ok(identity is not None and identity.basis == "conversation_local"
       and identity.server_id == "",
       "回退: server_id 缺失 -> basis=conversation_local")
    ok(deduper.remember(a) is True, "回退: 第一条保留")
    ok(deduper.remember(b) is False,
       "回退: 同群同 local_id 的重复 -> 去重")
    ok(deduper.remember(c) is True,
       "回退: 同 local_id 不同群 -> 保留（不能跨群误删）")
    ok(deduper.remember(d) is False,
       "回退: 键不看毫秒（同群同 local_id 仍算同一条）")
    ok(message_identity(zero).basis == "conversation_local",
       "回退: server_id=0 视为没有（走回退键）")

    # 没有安全键：既不唯一也不分区 -> 不拦，宁可重复不可误删
    naked = weflow(alpha_row(local_id=None, server_id=None, conversation="",
                             platform_message_id="", mid="naked"))
    naked2 = weflow(alpha_row(local_id=None, server_id=None, conversation="",
                              platform_message_id="", mid="naked2"))
    ok(message_identity(naked) is None and message_identity(naked2) is None,
       "回退: 无 conversation/local/server -> 无安全键")
    ok(deduper.remember(naked) is True and deduper.remember(naked2) is True,
       "回退: 无安全键不参与去重（不误删）")


def test_same_local_id_different_conversation():
    deduper = MessageDeduper()
    a = no_server(local_id=8, conversation=GROUP)
    b = no_server(local_id=8, conversation=GROUP2)
    ok(message_identity(a).key != message_identity(b).key,
       "分区: 同 local_id 不同 conversation -> 键不同")
    ok(deduper.remember(a) is True and deduper.remember(b) is True,
       "分区: 同 local_id 不同群 -> 都保留")
    ok(deduper.stats()["conversations"] == 2
       and deduper.stats()["keys"] == 2,
       "分区: 两个 conversation 各 1 条键")


# ============================================================
# 4) 输出必须带 conversation_id
# ============================================================
async def test_outputs_include_conversation_id(root):
    mapped = weflow(alpha_row(local_id=3, conversation=GROUP))
    ok(mapped["conversation_id"] == GROUP,
       "输出: _to_weflow 顶层带 conversation_id")

    def handler(request):
        if request.url.path == "/api/v1/messages":
            row = alpha_row(local_id=4, conversation=GROUP)
            row.pop("conversation_id")     # 模拟 Alpha 没回填
            return httpx.Response(200, json={"messages": [row], "hasMore": False})
        return httpx.Response(404, json={"error": "nope"})

    account = make_account(root / "out", "outputs")
    reader = reader_for(account, handler)
    data = await reader.messages(GROUP)
    ok(data["messages"] and all(
        m.get("conversation_id") == GROUP for m in data["messages"]),
       "输出: messages() 每条都带 conversation_id（Alpha 缺失时用 talker 兜底）")
    await reader.aclose()


async def test_sse_envelope_conversation_id(root):
    account = make_account(root / "sse-env", "sse-env")
    reader = reader_for(account, lambda request: httpx.Response(404))
    event = reader._sse_build_event(
        "message.revoke",
        [json.dumps({"conversation_id": GROUP, "id": "msg-a"})],
        {"ready": False},
    )
    ok(event.get("conversation_id") == GROUP,
       "输出: SSE 事件外壳（revoke/未知事件）也带 conversation_id")
    await reader.aclose()


async def test_poll_stream_output(root):
    calls = {"n": 0}
    old = alpha_row(local_id=1, server_id=7001, ts=1700000001000,
                    text="旧", mid="old")
    new = alpha_row(local_id=2, server_id=7002, ts=1700000002000,
                    text="新", mid="new")
    for row in (old, new):
        row.pop("conversation_id")        # 让 messages() 用 talker 兜底

    def handler(request):
        path = request.url.path
        if path == "/api/v1/sessions":
            return httpx.Response(200, json={
                "account_id": UUID,
                "items": [{"id": GROUP, "display_name": "G", "kind": 2}],
            })
        if path == "/api/v1/messages":
            calls["n"] += 1
            rows = [old] if calls["n"] == 1 else [old, new]
            return httpx.Response(200, json={"messages": rows, "hasMore": False})
        return httpx.Response(404, json={"error": "nope"})

    account = make_account(root / "stream", "stream")
    reader = reader_for(account, handler, sse=False)
    agen = reader.stream()
    event = await asyncio.wait_for(agen.__anext__(), 3)
    await close_agen(agen)
    ok(event.get("localId") == 2 and event.get("conversation_id") == GROUP,
       "输出: stream() 轮询消息带 conversation_id")
    ok(event.get("serverId") == 7002 and event.get("talker") == GROUP,
       "输出: stream() 同时保留 serverId / talker")
    await reader.aclose()


# ============================================================
# 5) 去重表内存有界 + 配置
# ============================================================
def test_bounded_table():
    deduper = MessageDeduper(3)
    items = [no_server(local_id=i, conversation=GROUP, ts=1700000006000 + i)
             for i in range(1, 4)]
    for item in items:
        ok(deduper.remember(item) is True, "有界: 前 3 条都保留")
    ok(deduper.is_duplicate(items[0]) is True, "有界: 窗口内的旧键仍可识别重复")

    fourth = no_server(local_id=4, conversation=GROUP, ts=1700000007000)
    ok(deduper.remember(fourth) is True, "有界: 第 4 条仍接受")
    stats = deduper.stats()
    ok(stats["keys"] == 3 and stats["evicted"] == 1,
       "有界: 超过 N=3 后只留 3 条键，最旧的被淘汰")
    ok(deduper.is_duplicate(items[0]) is False,
       "有界: 被淘汰的旧键不再命中（内存不泄漏）")
    ok(deduper.is_duplicate(items[1]) is True and deduper.is_duplicate(fourth) is True,
       "有界: 其余键不受影响")

    # 分区独立：一个群满了不挤掉另一个群的键
    other = no_server(local_id=4, conversation=GROUP2, ts=1700000008000)
    ok(deduper.remember(other) is True, "有界: 另一个群独立计数")
    stats = deduper.stats()
    ok(stats["conversations"] == 2 and stats["keys"] == 4,
       "有界: 每群 N 条（总键数 = 群数 × 窗口）")


async def test_dedupe_config(root):
    account = make_account(root / "cfg", "cfg")

    def settings(config=None, **kwargs):
        return AlphaReader(
            account, config, base_dir=".",
            transport=httpx.MockTransport(lambda request: httpx.Response(404)),
            **kwargs)

    default_reader = settings()
    ok(default_reader.deduper.max_per_conversation
       == DEFAULT_DEDUPE_MAX_PER_CONVERSATION == 2000,
       "配置: 默认每群 2000 条键")

    configured = settings({"reader": {"dedupe_max_per_conversation": 5}})
    ok(configured.deduper.max_per_conversation == 5,
       "配置: reader.dedupe_max_per_conversation 可配")

    explicit = settings(dedupe_max_per_conversation=7)
    ok(explicit.deduper.max_per_conversation == 7,
       "配置: 构造参数优先")

    invalid = settings(dedupe_max_per_conversation=0)
    ok(invalid.deduper.max_per_conversation
       == DEFAULT_DEDUPE_MAX_PER_CONVERSATION,
       "配置: 非法 0 -> 回默认（不会把去重关掉）")

    await default_reader.aclose()
    await configured.aclose()
    await explicit.aclose()
    await invalid.aclose()


# ============================================================
# 6) 重复跳过有 DEBUG 日志（三个身份字段）
# ============================================================
async def test_duplicate_debug_log(root):
    logger = logging.getLogger("access.reader")
    old_level = logger.level
    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = Capture()
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logging.disable(logging.NOTSET)
    try:
        account = make_account(root / "log", "log")
        reader = reader_for(account, lambda request: httpx.Response(404),
                            sse=False)
        msg = weflow(alpha_row(local_id=42, server_id=123456789,
                               conversation=GROUP, mid="log-msg"))
        first = reader._is_duplicate_message(msg)
        second = reader._is_duplicate_message(msg)
        text = "中".join(r.getMessage() for r in records
                         if "stream 去重跳过" in r.getMessage())
        ok(first is False and second is True, "日志: 第一次新、第二次重复")
        ok(any("stream 去重跳过" in r.getMessage() and r.levelno == logging.DEBUG
               for r in records), "日志: 重复跳过打 DEBUG 日志")
        ok("conversation_id=" + GROUP in text,
           "日志: 含 conversation_id")
        ok("server_id=123456789" in text, "日志: 含 server_id")
        ok("local_id=42" in text, "日志: 含 local_id")
        await reader.aclose()
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        logging.disable(logging.CRITICAL)


# ============================================================
# 入口
# ============================================================
async def run_all():
    with tempfile.TemporaryDirectory(prefix="access-dedupe-") as tmp:
        root = Path(tmp)
        print("== 1) 跨账号同 local_id 不同消息 ==")
        test_cross_account_same_local_id_different_messages()
        print("")
        print("== 2) 同 server_id 从两个账号读到 ==")
        test_same_server_id_from_two_accounts()
        await test_shared_deduper_across_readers(root / "shared")
        await test_cross_reader_stream_dedupe(root / "shared-stream")
        print("")
        print("== 3) server_id 缺失回退 ==")
        test_server_id_missing_fallback()
        test_same_local_id_different_conversation()
        print("")
        print("== 4) 输出 conversation_id ==")
        await test_outputs_include_conversation_id(root / "outputs")
        await test_sse_envelope_conversation_id(root / "sse-env")
        await test_poll_stream_output(root / "poll")
        print("")
        print("== 5) 有界 + 配置 ==")
        test_bounded_table()
        await test_dedupe_config(root / "config")
        print("")
        print("== 6) 去重日志 ==")
        await test_duplicate_debug_log(root / "debug")


def main():
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(run_all())
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        print("[FAIL] 测试进程异常（见上方 traceback）")
        return 1
    print("")
    if FAILS:
        print("[FAIL] %d/%d 项失败：" % (len(FAILS), COUNT))
        for item in FAILS:
            print("       - " + item)
        return 1
    print("[OK] 共 %d 项检查通过" % COUNT)
    print("[OK] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
