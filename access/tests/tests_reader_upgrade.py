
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
    AlphaReader, MAX_MESSAGES, SSE_PATH, _SSE_SLOT,
)

FAILS = []
COUNT = 0
UUID = "00000000-0000-4000-8000-000000000001"
GROUP = "123@chatroom"
SHA = "abcdef0080000000000000000000000000000000000000000000000000000000"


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


def alpha_message(local_id=7, ts=1700000006000, text="\u4f60\u597d",
                  mid="msg-a", conversation=GROUP, **extra):

    # 唯一 ID；旧 fixture 全部相同，会把去重测成「只留一条」的假绿）。
    try:
        server_id = 9000100388599050475 + int(local_id)
    except (TypeError, ValueError):
        server_id = 9000100388599050475
    row = {
        "conversation_id": conversation,
        "direction": 1,
        "id": mid,
        "kind": "text",
        "local_id": local_id,
        "platform_message_id": "9000100388599050475",
        "refs": [],
        "sender_id": "wxid_b",
        "sender_name": "\u674e\u56db",
        "sent_at_unix_ms": ts,
        "server_id": server_id,
        "source_id": str(local_id),
        "source_type": 1,
        "text": text,
    }
    row.update(extra)
    return row


def frame(event, data):
    return "event: %s\ndata: %s\n\n" % (
        event, json.dumps(data, ensure_ascii=False))


HEARTBEAT = ":\n\n"


def sse_response(body):
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream; charset=utf-8"},
        content=body.encode("utf-8"),
    )


def reader_for(account, handler, *, base_url="http://alpha.test",
               poll_interval=0.02, **kwargs):
    return AlphaReader(
        account,
        {"reader": {"base_url": base_url, "token": "tk"}},
        base_dir=".",
        transport=httpx.MockTransport(handler),
        poll_interval=poll_interval,
        **kwargs
    )


async def close_agen(agen):
    try:
        await agen.aclose()
    except Exception:  # noqa: BLE001
        pass


# ============================================================
# 1) 字段映射 + messages 分页参数
# ============================================================
async def test_fields_and_messages(root):
    account = make_account(root, "fields")
    calls = []

    def handler(request):
        path = request.url.path
        if path == "/api/v1/sessions":
            return httpx.Response(200, json={
                "account_id": UUID,
                "items": [{"id": GROUP, "display_name": "\u6d4b\u8bd5\u7fa4", "kind": 2}],
            })
        if path == "/api/v1/messages":
            params = dict(request.url.params)
            calls.append(params)
            row = alpha_message(kind="media", source_type=3, text="")
            return httpx.Response(200, json={
                "messages": [row], "hasMore": True, "nextOffset": 9,
            })
        return httpx.Response(404, json={"error": "nope"})

    reader = reader_for(account, handler)
    data = await reader.messages(GROUP, limit=2, offset=1, order="desc")
    ok(calls and calls[-1] == {"session_id": GROUP, "limit": "2",
                               "offset": "1", "order": "desc"},
       "messages: offset/order/limit 原样下推给服务端")
    ok(data["hasMore"] is True and data["nextOffset"] == 9,
       "messages: 回传 hasMore / nextOffset")
    msg = data["messages"][0]
    ok(msg["conversation_id"] == GROUP, "字段: conversation_id 落顶层")
    ok(msg["source_id"] == "7" and msg["source_type"] == 3,
       "字段: source_id / source_type 落顶层")
    ok(msg["platform_message_id"] == "9000100388599050475",
       "字段: platform_message_id 落顶层")
    ok((msg["_alpha"].get("raw") or {}).get("direction") == 1,
       "字段: _alpha.raw 保留 Alpha 原始消息")
    ok(msg["localType"] == 0 and msg["_alpha"]["kind"] == "media",
       "字段: 非文本 localType 仍记 0（保持旧行为），kind 在 _alpha")

    calls.clear()
    await reader.messages(GROUP, limit=20000)
    ok(calls and calls[-1]["limit"] == str(MAX_MESSAGES) == "10000",
       "messages: limit 上限 10000（20000 -> 10000）")
    ok("offset" not in calls[-1] and "order" not in calls[-1],
       "messages: offset=0 不传（服务端默认），order 非法不传")

    calls.clear()
    await reader.messages(GROUP)
    ok(calls and calls[-1]["limit"] == "50",
       "messages: 对外默认 limit 仍是 50")
    await reader.aclose()


# ============================================================
# 2) sessions 分页
# ============================================================
async def test_sessions_pagination(root):
    account = make_account(root, "pager")
    offsets = []
    pages = {
        0: ([{"id": "g1@chatroom", "display_name": "G1", "kind": 2},
             {"id": "g2@chatroom", "display_name": "G2", "kind": 2}], True, 2),
        2: ([{"id": "g3@chatroom", "display_name": "G3", "kind": 2},
             {"id": "g4@chatroom", "display_name": "G4", "kind": 2}], True, 4),
        4: ([{"id": "g5@chatroom", "display_name": "G5", "kind": 2}], False, None),
    }

    def handler(request):
        if request.url.path != "/api/v1/sessions":
            return httpx.Response(404, json={"error": "nope"})
        offset = int(request.url.params.get("offset") or 0)
        offsets.append(offset)
        items, has_more, next_offset = pages.get(offset, ([], False, None))
        return httpx.Response(200, json={
            "account_id": UUID, "items": items,
            "hasMore": has_more, "nextOffset": next_offset,
        })

    reader = reader_for(account, handler)
    sessions = await reader.sessions()
    ok(len(sessions) == 5, "sessions: 循环拉全 5 个会话（不是只看第一页）")
    ok(offsets == [0, 2, 4], "sessions: offset 按 nextOffset 前进 [0,2,4]")
    ok(offsets and reader._alpha_account_id == UUID,
       "sessions: 记下 account_id（SSE 的 accountId）")
    ok(sessions[0]["talker"] == "g1@chatroom" and sessions[0]["is_group"] is True,
       "sessions: talker / is_group 映射不变")

    # 保护上限：服务端永远 hasMore=true 也不会死循环
    endless_offsets = []

    def endless(request):
        offset = int(request.url.params.get("offset") or 0)
        endless_offsets.append(offset)
        return httpx.Response(200, json={
            "items": [{"id": "x%d@chatroom" % offset, "kind": 2},
                      {"id": "y%d@chatroom" % offset, "kind": 2}],
            "hasMore": True, "nextOffset": offset + 2,
        })

    reader2 = reader_for(account, endless)
    capped = await reader2.sessions(max_items=3)
    ok(len(capped) == 3, "sessions: max_items 保护上限生效（3 条）")
    ok(len(endless_offsets) <= 2, "sessions: 到上限立刻停，不再多拉一页")
    await reader.aclose()
    await reader2.aclose()


# ============================================================
# 3) group_members 真接口 + 回退
# ============================================================
async def test_group_members(root):
    account = make_account(root, "members")
    seen = {}

    def handler(request):
        path = request.url.path
        if path == "/api/v1/group-members":
            seen.update(dict(request.url.params))
            return httpx.Response(200, json={"members": [
                {"wxid": "wxid_a", "nickname": "A\u6635\u79f0", "displayName": "A",
                 "groupNickname": "", "alias": "aa", "isOwner": True},
                {"wxid": "wxid_b", "nickname": "B", "displayName": "",
                 "groupNickname": "B\u7fa4\u6635", "isAdmin": True},
                {"wxid": "", "nickname": "\u6ca1\u6709 wxid"},
            ]})
        if path == "/api/v1/messages":
            return httpx.Response(200, json={"messages": [
                alpha_message(local_id=1, mid="m1", sender_id="wxid_c",
                              sender_name="\u738b\u4e94"),
            ]})
        return httpx.Response(404, json={"error": "nope"})

    reader = reader_for(account, handler)
    members = await reader.group_members(GROUP)
    ok(seen.get("chatroomId") == GROUP,
       "group_members: 真接口参数是 camelCase chatroomId")
    ok(len(members) == 2, "group_members: 真接口返回 2 人（无 wxid 的行被丢弃）")
    first = members[0]
    ok(first["wxid"] == "wxid_a" and first["displayName"] == "A"
       and first["groupNickname"] == "A",
       "group_members: displayName 优先，groupNickname 空则回落")
    ok(first.get("isOwner") is True and first.get("alias") == "aa",
       "group_members: 保留 isOwner/alias 等真接口字段")
    ok(members[1]["groupNickname"] == "B\u7fa4\u6635"
       and members[1]["displayName"] == "B",
       "group_members: 群昵称 / 昵称分别落位")

    def broken(request):
        if request.url.path == "/api/v1/group-members":
            return httpx.Response(500, json={"code": "boom"})
        if request.url.path == "/api/v1/messages":
            return httpx.Response(200, json={"messages": [
                alpha_message(local_id=1, mid="m1", sender_id="wxid_c",
                              sender_name="\u738b\u4e94"),
                alpha_message(local_id=2, mid="m2", sender_id="wxid_d",
                              sender_name="\u8d75\u516d"),
            ]})
        return httpx.Response(404, json={"error": "nope"})

    reader2 = reader_for(account, broken)
    fallback = await reader2.group_members(GROUP)
    names = {item["wxid"]: item["displayName"] for item in fallback}
    ok(names.get("wxid_c") == "\u738b\u4e94" and names.get("wxid_d") == "\u8d75\u516d",
       "group_members: 真接口失败 -> 回退消息反推")
    await reader.aclose()
    await reader2.aclose()


# ============================================================
# 4) media_bytes
# ============================================================
async def test_media(root):
    account = make_account(root, "media")
    paths = []

    def handler(request):
        paths.append(request.url.path)
        if request.url.path == "/api/v1/media/" + SHA:
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\n",
                                  headers={"content-type": "image/png"})
        return httpx.Response(404, json={"code": "media.not_found"})

    reader = reader_for(account, handler)
    ref = {"id": SHA, "kind": "image", "mime_type": "image/png",
           "uri": "alpha-media://sha256/" + SHA}
    payload = await reader.media_bytes(ref)
    ok(payload == b"\x89PNG\r\n\x1a\n", "media_bytes: refs.id -> 原图字节")
    ok(paths[-1] == "/api/v1/media/" + SHA,
       "media_bytes: GET /api/v1/media/{sha256}")

    payload2 = await reader.media_bytes("alpha-media://sha256/" + SHA)
    ok(payload2 == payload, "media_bytes: alpha-media:// URI 也能取")

    await reader.media_bytes(SHA.upper())
    ok(paths[-1] == "/api/v1/media/" + SHA,
       "media_bytes: sha256 统一转小写再拼路径")

    for bad in ("", "not-a-hash", {"id": "msg-123"}, None):
        try:
            await reader.media_bytes(bad)
            ok(False, "media_bytes: 非法引用应抛 ValueError")
            break
        except ValueError:
            pass
    else:
        ok(True, "media_bytes: 非法引用 ValueError（不猜 sha256）")
    await reader.aclose()


# ============================================================
# 5) SSE 解析：ready / 心跳 / 消息 / 去重 / watermark
# ============================================================
class SseServer:
    """按 attempts 依次返回 bodies；支持 0..n 个 JSON 500。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.attempts = 0
        self.push_params = []
        self.push_headers = []
        self.msg_calls = 0

    def handler(self, request):
        path = request.url.path
        if path == SSE_PATH:
            index = min(self.attempts, len(self.responses) - 1)
            self.attempts += 1
            self.push_params.append(dict(request.url.params))
            self.push_headers.append(dict(request.headers))
            item = self.responses[index]
            if isinstance(item, int):
                return httpx.Response(item, json={"code": "boom"})
            return sse_response(item)
        if path == "/api/v1/sessions":
            return httpx.Response(200, json={
                "account_id": UUID,
                "items": [{"id": GROUP, "display_name": "G", "kind": 2}],
            })
        if path == "/api/v1/messages":
            self.msg_calls += 1
            rows = ([alpha_message(local_id=1, mid="poll-1", ts=1700000001000)]
                    if self.msg_calls == 1 else
                    [alpha_message(local_id=2, mid="poll-2", ts=1700000002000),
                     alpha_message(local_id=1, mid="poll-1", ts=1700000001000)])
            return httpx.Response(200, json={"messages": rows, "hasMore": False})
        return httpx.Response(404, json={"error": "nope"})


async def test_sse_parse(root):
    account = make_account(root, "sse-parse")
    body = (
        HEARTBEAT
        + frame("stream.ready", {"accountId": UUID, "replay": False,
                                 "watermarkUnixMs": 1700000005000})
        + HEARTBEAT
        + frame("message.new", alpha_message(local_id=1, mid="msg-old",
                                             ts=1700000004000, text="\u65e7"))
        + frame("message.new", alpha_message(local_id=2, mid="msg-a",
                                             ts=1700000006000, text="\u65b0"))
        + frame("message.new", alpha_message(local_id=2, mid="msg-a",
                                             ts=1700000006000, text="\u65b0"))
        + frame("message.new", alpha_message(local_id=3, mid="msg-b",
                                             ts=1700000007000, text="\u518d"))
    )
    server = SseServer([body])
    reader = reader_for(account, server.handler)
    agen = reader.stream()
    first = await asyncio.wait_for(agen.__anext__(), 3)
    second = await asyncio.wait_for(agen.__anext__(), 3)
    await close_agen(agen)

    ok(server.push_params and server.push_params[0].get("accountId") == UUID,
       "SSE: 连接带 accountId（来自 sessions 的 UUID）")
    ok(server.push_headers and
       "text/event-stream" in (server.push_headers[0].get("accept") or ""),
       "SSE: 请求头 Accept: text/event-stream")
    ok(reader._watermark_ms == 1700000005000,
       "SSE: stream.ready 记录 watermarkUnixMs")
    ok(first["event"] == "message.new" and first["_event"] == "message.new",
       "SSE: message.new 映射成现有 yield 契约（event 标记）")
    ok(first["talker"] == GROUP and first["sessionId"] == GROUP,
       "SSE: talker / sessionId = conversation_id")
    ok(first["sourceName"] == "\u674e\u56db" and first["timestamp"] == 1700000006
       and first["rawid"] == "msg-a" and first["content"] == "\u65b0",
       "SSE: sourceName/timestamp/rawid/content（bot.normalize 兼容字段）")
    ok(first["localId"] == 2 and first["conversation_id"] == GROUP
       and first["source_type"] == 1,
       "SSE: 同时保留 WeFlow 字段 + 新补 4 字段")
    ok((first.get("_raw") or {}).get("id") == "msg-a"
       and (first["_alpha"].get("raw") or {}).get("id") == "msg-a",
       "SSE: 原始 data 原样保留（_raw / _alpha.raw）")
    ok(first["_alpha"]["id"] == "msg-a",
       "SSE: watermark 之前的 msg-old 没有重放")
    ok(second["_alpha"]["id"] == "msg-b",
       "SSE: 60s overlap 内同 id 的消息被去重")
    ok(reader.sse_connected is True,
       "SSE: 连接状态可观测（describe 用）")
    await reader.aclose()


async def test_sse_revoke_and_unknown(root):
    account = make_account(root, "sse-revoke")
    body = (
        frame("stream.ready", {"accountId": UUID, "replay": False,
                               "watermarkUnixMs": 1700000005000})
        + frame("message.revoke", {"conversation_id": GROUP, "id": "msg-a"})
        + frame("official", {"foo": "bar"})
    )
    server = SseServer([body])
    reader = reader_for(account, server.handler)
    agen = reader.stream()
    first = await asyncio.wait_for(agen.__anext__(), 3)
    second = await asyncio.wait_for(agen.__anext__(), 3)
    await close_agen(agen)
    ok(first["_event"] == "message.revoke" and first["data"]["id"] == "msg-a",
       "SSE: message.revoke 原样 yield（含 data）")
    ok(second["_event"] == "official" and second["_raw"]["foo"] == "bar",
       "SSE: 未识别事件原样 yield（不猜字段）")
    await reader.aclose()


# ============================================================
# 6) SSE 失败 -> 回退轮询
# ============================================================
async def test_sse_fallback(root):
    account = make_account(root, "sse-fallback")
    server = SseServer([404])
    reader = reader_for(account, server.handler)
    agen = reader.stream()
    event = await asyncio.wait_for(agen.__anext__(), 3)
    await close_agen(agen)
    ok(event.get("localId") == 2 and event.get("talker") == GROUP,
       "SSE 404 -> 自动回退轮询并推出新消息")
    ok(reader.sse_fallback is True, "回退: reader.sse_fallback=True")
    ok("404" in reader.sse_last_error, "回退: 记录原因（HTTP 404）")
    ok(server.attempts == 1, "回退: 404 属不可恢复错误，只试 1 次就切轮询")
    await reader.aclose()


async def test_sse_retry_backoff(root):
    account = make_account(root, "sse-retry")
    success = (
        frame("stream.ready", {"accountId": UUID, "replay": False,
                               "watermarkUnixMs": 1700000005000})
        + frame("message.new", alpha_message(local_id=2, mid="msg-a",
                                             ts=1700000006000))
    )
    server = SseServer([500, 500, success])
    reader = reader_for(account, server.handler, sse_backoff_base=0.01)
    delays = []

    async def fake_sleep(delay):
        delays.append(round(delay, 6))

    reader._sleep = fake_sleep
    agen = reader.stream()
    event = await asyncio.wait_for(agen.__anext__(), 3)
    await close_agen(agen)
    ok(server.attempts == 3, "重连: 500 两次后第 3 次连上")
    ok(delays == [0.01, 0.02], "重连: 指数退避 1x/2x（测试基数 0.01）")
    ok(event["_alpha"]["id"] == "msg-a", "重连: 恢复后消息正常推出")
    ok(_SSE_SLOT.get("owner") is None, "重连: 关闭后释放 SSE 订阅位")
    await reader.aclose()


async def test_sse_stream_error(root):
    account = make_account(root, "sse-error")
    success = (
        frame("stream.ready", {"accountId": UUID, "replay": False,
                               "watermarkUnixMs": 1700000005000})
        + frame("message.new", alpha_message(local_id=2, mid="msg-a",
                                             ts=1700000006000))
    )
    server = SseServer([
        frame("stream.error", {"code": "push.filter_changed"}),
        success,
    ])
    reader = reader_for(account, server.handler, sse_backoff_base=0.01)
    delays = []

    async def fake_sleep(delay):
        delays.append(round(delay, 6))

    reader._sleep = fake_sleep
    agen = reader.stream()
    event = await asyncio.wait_for(agen.__anext__(), 3)
    await close_agen(agen)
    ok(server.attempts == 2 and delays == [0.01],
       "SSE: stream.error 当可恢复错误，退避后重连")
    ok(event["_alpha"]["id"] == "msg-a", "SSE: stream.error 后仍能收消息")
    await reader.aclose()


async def test_sse_gives_up_to_poll(root):
    account = make_account(root, "sse-giveup")
    server = SseServer([500])
    reader = reader_for(account, server.handler, sse_backoff_base=0.01,
                        sse_max_failures=2, poll_interval=0.005)
    delays = []

    async def fake_sleep(delay):
        delays.append(round(delay, 6))

    reader._sleep = fake_sleep
    agen = reader.stream()
    event = await asyncio.wait_for(agen.__anext__(), 3)
    await close_agen(agen)
    ok(server.attempts == 2, "放弃: 连续失败 N=2 次后不再试 SSE")
    ok(bool(delays) and delays[0] == 0.01 and 0.02 not in delays,
       "放弃: 两次尝试之间只退避一次（0.01），没有第 2 次退避")
    ok(reader.sse_fallback is True and "500" in reader.sse_last_error,
       "放弃: 标记回退并保留失败原因")
    ok(event.get("localId") == 2, "放弃: 轮询仍能推出新消息")
    await reader.aclose()


async def test_sse_fatal_401(root):
    account = make_account(root, "sse-401")
    server = SseServer([401])
    reader = reader_for(account, server.handler, sse_backoff_base=0.01,
                        poll_interval=0.005)
    delays = []

    async def fake_sleep(delay):
        delays.append(round(delay, 6))

    reader._sleep = fake_sleep
    agen = reader.stream()
    await asyncio.wait_for(agen.__anext__(), 3)
    await close_agen(agen)
    ok(server.attempts == 1 and 0.01 not in delays,
       "SSE: 401 是不可恢复错误，不重试直接回退")
    ok("401" in reader.sse_last_error, "SSE: 401 原因可查")
    await reader.aclose()


# ============================================================
# 7) 单进程只开 1 条 SSE
# ============================================================
async def test_single_sse_slot(root):
    account_a = make_account(root / "a", "a")
    body_a = (
        frame("stream.ready", {"accountId": UUID, "replay": False,
                               "watermarkUnixMs": 1700000005000})
        + frame("message.new", alpha_message(local_id=2, mid="msg-a",
                                             ts=1700000006000))
    )
    server_a = SseServer([body_a])
    reader_a = reader_for(account_a, server_a.handler)
    agen_a = reader_a.stream()
    await asyncio.wait_for(agen_a.__anext__(), 3)
    ok(_SSE_SLOT.get("owner") is reader_a, "订阅位: A 持有唯一 SSE 槽")

    account_b = make_account(root / "b", "b")
    server_b = SseServer([
        frame("stream.ready", {"accountId": UUID, "replay": False,
                               "watermarkUnixMs": 1700000005000})])
    reader_b = reader_for(account_b, server_b.handler)
    agen_b = reader_b.stream()
    event_b = await asyncio.wait_for(agen_b.__anext__(), 3)
    ok(server_b.attempts == 0, "订阅位: B 不去抢第 2 条 SSE（全机 8 位）")
    ok(reader_b.sse_fallback is True
       and reader_b.sse_last_error == "sse_slot_busy",
       "订阅位: B 直接回退轮询并记录原因")
    ok(event_b.get("localId") == 2, "订阅位: B 的轮询仍可用")
    await close_agen(agen_b)
    await close_agen(agen_a)
    ok(_SSE_SLOT.get("owner") is None, "订阅位: 关闭 A 后释放")
    await reader_a.aclose()
    await reader_b.aclose()


async def test_sse_disabled(root):
    account = make_account(root, "sse-off")
    server = SseServer([500])
    reader = reader_for(account, server.handler, sse=False)
    agen = reader.stream()
    event = await asyncio.wait_for(agen.__anext__(), 3)
    await close_agen(agen)
    ok(server.attempts == 0, "reader.sse=false: 完全不走 SSE")
    ok(reader.sse_fallback is True and reader.sse_last_error == "sse_disabled",
       "reader.sse=false: 明确标记原因")
    ok(event.get("localId") == 2, "reader.sse=false: 轮询正常")
    await reader.aclose()


# ============================================================
# 入口
# ============================================================
async def run_all():
    with tempfile.TemporaryDirectory(prefix="access-upgrade-") as tmp:
        root = Path(tmp)
        print("== 1) 字段 / messages ==")
        await test_fields_and_messages(root / "fields")
        print("")
        print("== 2) sessions 分页 ==")
        await test_sessions_pagination(root / "pager")
        print("")
        print("== 3) group_members ==")
        await test_group_members(root / "members")
        print("")
        print("== 4) media_bytes ==")
        await test_media(root / "media")
        print("")
        print("== 5) SSE 帧解析 ==")
        await test_sse_parse(root / "sse")
        await test_sse_revoke_and_unknown(root / "sse2")
        print("")
        print("== 6) SSE 失败 / 重连 / 回退 ==")
        await test_sse_fallback(root / "fallback")
        await test_sse_retry_backoff(root / "retry")
        await test_sse_stream_error(root / "streamerr")
        await test_sse_gives_up_to_poll(root / "giveup")
        await test_sse_fatal_401(root / "auth")
        print("")
        print("== 7) 订阅位 / 开关 ==")
        await test_single_sse_slot(root / "slot")
        await test_sse_disabled(root / "off")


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
