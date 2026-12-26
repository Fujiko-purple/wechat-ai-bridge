"""Alpha SSE accountId 解析/退避回归测试（不连真网络）。

运行：python -m access.tests_alpha_sse_account

覆盖（2026-10-18 修 HTTP_API_PUSH_ACCOUNT_REQUIRED）：
- /api/v1/accounts 按 wxid 映射 account UUID（带目录后缀也能命中）；
- SSE URL 固定带 ?accountId=<UUID>（不是 wxid / 不是 header）；
- 映射缓存 + 过期刷新 + force 刷新；
- sessions 的 account_id 只当提示，绝不串号；
- 400 ACCOUNT_REQUIRED / 409 account_unavailable 只刷新重试一次，随后回退轮询；
- 账号列表没有本号 -> 一次明确降级日志 + 轮询，不发 SSE、不刷 400；
- 旧版 Alpha 没有 /accounts 时退回 sessions 的兼容路径。
"""
from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import traceback
from pathlib import Path

import httpx

from accounts import Account, Source
from access.reader import AlphaReader, SSE_PATH, _SSE_SLOT

FAILS = []
COUNT = 0

WXID_BROTHER = "wxid_demo001"
WXID_QIU = "wxid_demo002"
UUID_BROTHER = "00000000-0000-4000-8000-000000000001"
UUID_BROTHER_NEW = "00000000-0000-4000-8000-000000000001"
UUID_QIU = "00000000-0000-4000-8000-000000000001"
GROUP = "10003@chatroom"
SSE_BODY = (
    "event: stream.ready\n"
    'data: {"accountId":"%s","replay":false,"watermarkUnixMs":1700000005000}\n\n'
    "event: message.new\n"
    'data: {"conversation_id":"%s","id":"msg-%s","local_id":2,'
    '"sent_at_unix_ms":1700000006000,"text":"hi","sender_id":"wxid_b"}\n\n'
)


def ok(condition, message):
    global COUNT
    COUNT += 1
    print(("[OK]   " if condition else "[FAIL] ") + message)
    if not condition:
        FAILS.append(message)


def make_account(root, acct_id="brother", subject=WXID_BROTHER):
    db = Path(root) / ("db_" + acct_id)
    db.mkdir(parents=True, exist_ok=True)
    return Account(
        id=acct_id,
        subject_id=subject,
        display_name="小助手",
        state="ready",
        sources=[Source(id="s-" + acct_id, role="session", location=str(db))],
    )


def accounts_payload(brother_uuid=UUID_BROTHER, brother_selected=True):
    return {
        "accounts": [
            {"id": UUID_QIU, "subject_id": WXID_QIU + "_0ef6",
             "selected": not brother_selected, "ready": True, "usable": True,
             "enabled": True, "state": 2},
            {"id": brother_uuid, "subject_id": WXID_BROTHER + "_e407",
             "selected": brother_selected, "ready": True, "usable": True,
             "enabled": True, "state": 2},
        ],
        "selected_account_id": brother_uuid if brother_selected else UUID_QIU,
        "count": 2,
    }


def reader_for(account, handler, root, **kwargs):
    return AlphaReader(
        account,
        {"reader": {"base_url": "http://alpha.test", "token": "tk"}},
        base_dir=str(root),
        transport=httpx.MockTransport(handler),
        poll_interval=0.005,
        sse_backoff_base=0.001,
        **kwargs
    )


async def close_agen(agen):
    try:
        await agen.aclose()
    except Exception:  # noqa: BLE001
        pass


class PollFeed:
    """给回退轮询的最小 Alpha 桩：sessions + messages（两轮后推出新消息）。"""

    def __init__(self):
        self.msg_calls = 0

    def handler(self, request):
        path = request.url.path
        if path == "/api/v1/sessions":
            return httpx.Response(200, json={
                "account_id": UUID_QIU,       # 故意给当前 selected 的号，测串号防护
                "items": [{"id": GROUP, "display_name": "G", "kind": 2}],
            })
        if path == "/api/v1/messages":
            self.msg_calls += 1
            rows = ([{"conversation_id": GROUP, "id": "poll-1", "local_id": 1,
                      "sent_at_unix_ms": 1700000001000, "text": "old",
                      "sender_id": "wxid_b"}] if self.msg_calls == 1 else
                    [{"conversation_id": GROUP, "id": "poll-2", "local_id": 2,
                      "sent_at_unix_ms": 1700000002000, "text": "new",
                      "sender_id": "wxid_b"},
                     {"conversation_id": GROUP, "id": "poll-1", "local_id": 1,
                      "sent_at_unix_ms": 1700000001000, "text": "old",
                      "sender_id": "wxid_b"}])
            return httpx.Response(200, json={"messages": rows, "hasMore": False})
        return httpx.Response(404, json={"error": "nope"})


# ============================================================
# 1) 按 wxid 映射 + URL 带 accountId
# ============================================================
async def test_resolve_by_wxid_and_url(root):
    calls = {"accounts": 0, "push": [], }

    def handler(request):
        path = request.url.path
        if path == "/api/v1/accounts":
            calls["accounts"] += 1
            return httpx.Response(200, json=accounts_payload())
        if path == SSE_PATH:
            calls["push"].append(dict(request.url.params))
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                content=(SSE_BODY % (UUID_BROTHER, GROUP, "a")).encode())
        return httpx.Response(404, json={"error": "nope"})

    reader = reader_for(make_account(root), handler, root)
    agen = reader.stream()
    event = await asyncio.wait_for(agen.__anext__(), 3)
    await close_agen(agen)
    ok(calls["accounts"] == 1, "映射: 连接前查 /api/v1/accounts 一次")
    ok(calls["push"] and calls["push"][0].get("accountId") == UUID_BROTHER,
       "URL: ?accountId=<账号甲 UUID>（不是 wxid）")
    ok("account_id" not in (calls["push"][0] if calls["push"] else {}),
       "URL: 不混用 snake_case account_id（避免 duplicate field）")
    ok(event.get("_alpha", {}).get("id") == "msg-a",
       "URL: 带对 accountId 后真收到 message.new")
    ok(_SSE_SLOT.get("owner") is None, "清理: 关闭后释放 SSE 订阅位")
    await reader.aclose()


# ============================================================
# 2) 缓存 / 过期刷新 / force 刷新
# ============================================================
async def test_cache_and_refresh(root):
    state = {"uuid": UUID_BROTHER, "accounts": 0}

    def handler(request):
        if request.url.path == "/api/v1/accounts":
            state["accounts"] += 1
            return httpx.Response(200, json=accounts_payload(state["uuid"]))
        return httpx.Response(404, json={"error": "nope"})

    reader = reader_for(make_account(root), handler, root)
    first = await reader._resolve_account_uuid()
    again = await reader._resolve_account_uuid()
    ok(first == UUID_BROTHER and again == UUID_BROTHER,
       "缓存: 首次按 wxid 解析出账号甲 UUID")
    ok(state["accounts"] == 1, "缓存: TTL 内不重复打 /api/v1/accounts")

    state["uuid"] = UUID_BROTHER_NEW
    reader._alpha_account_id_at = 0.0
    reader._alpha_accounts_at = 0.0
    refreshed = await reader._resolve_account_uuid()
    ok(refreshed == UUID_BROTHER_NEW,
       "刷新: 账号 UUID 重新登记后，过期重连自动跟上")
    ok(state["accounts"] == 2, "刷新: 只多打一次 /api/v1/accounts")

    state["uuid"] = UUID_BROTHER
    forced = await reader._resolve_account_uuid(force=True)
    ok(forced == UUID_BROTHER and state["accounts"] == 3,
       "刷新: force=True 立即重新拉账号列表")
    await reader.aclose()


# ============================================================
# 3) sessions 的 account_id 不能串号
# ============================================================
async def test_sessions_does_not_hijack(root):
    def handler(request):
        if request.url.path == "/api/v1/accounts":

            return httpx.Response(200, json=accounts_payload(brother_selected=False))
        if request.url.path == "/api/v1/sessions":
            return httpx.Response(200, json={
                "account_id": UUID_QIU,
                "items": [{"id": GROUP, "display_name": "G", "kind": 2}],
            })
        return httpx.Response(404, json={"error": "nope"})

    reader = reader_for(make_account(root), handler, root)
    await reader.sessions()
    resolved = await reader._resolve_account_uuid()
    ok(resolved == UUID_BROTHER,
       "串号: sessions 给的是助手乙的 UUID，也按 wxid 解析回账号甲")
    ok(reader._alpha_account_id_verified is True,
       "串号: 采用前已由 /api/v1/accounts 校验")
    reader._note_account_id({"account_id": UUID_QIU})
    ok(reader._alpha_account_id == UUID_BROTHER,
       "串号: 账号列表已缓存后，sessions 再给助手乙的 UUID 也不会覆盖账号甲")
    await reader.aclose()


# ============================================================
# 4) 列表没有本号 -> 一次降级 + 轮询（不发 SSE）
# ============================================================
async def test_no_matching_account_degrades(root):
    push_calls = {"n": 0}
    poll = PollFeed()

    def handler(request):
        path = request.url.path
        if path == "/api/v1/accounts":
            return httpx.Response(200, json={"accounts": [
                {"id": UUID_QIU, "subject_id": WXID_QIU + "_0ef6",
                 "selected": True, "ready": True, "usable": True,
                 "enabled": True, "state": 2},
            ], "selected_account_id": UUID_QIU})
        if path == SSE_PATH:
            push_calls["n"] += 1
            return httpx.Response(400, json={
                "error": {"code": "HTTP_API_PUSH_ACCOUNT_REQUIRED"}})
        return poll.handler(request)

    reader = reader_for(make_account(root), handler, root, sse_max_failures=2)
    warnings = []
    old_warning = logging.getLogger("access.reader").warning

    def capture(message, *args, **kwargs):
        warnings.append(str(message) % args if args else str(message))

    logging.getLogger("access.reader").warning = capture
    try:
        agen = reader.stream()
        event = await asyncio.wait_for(agen.__anext__(), 3)
        await close_agen(agen)
    finally:
        logging.getLogger("access.reader").warning = old_warning
    ok(push_calls["n"] == 0,
       "降级: 账号列表没有本号时，一次 SSE 都不发（不会每 5 秒 400）")
    ok(reader.sse_fallback is True and "没有 wxid" in reader.sse_last_error,
       "降级: 明确记录「账号列表里没有本号」")
    ok(any("没有 wxid" in item for item in warnings),
       "降级: 日志里有一条明确原因（只一次）")
    ok(event.get("talker") == GROUP or event.get("conversation_id") == GROUP,
       "降级: 轮询照常推出消息")
    await reader.aclose()


# ============================================================
# 5) 400 ACCOUNT_REQUIRED -> 只刷新重试一次 -> 轮询
# ============================================================
async def test_400_retries_once_then_poll(root):
    calls = {"accounts": 0, "push": 0}
    poll = PollFeed()

    def handler(request):
        path = request.url.path
        if path == "/api/v1/accounts":
            calls["accounts"] += 1
            return httpx.Response(200, json=accounts_payload())
        if path == SSE_PATH:
            calls["push"] += 1
            return httpx.Response(400, json={
                "error": {"code": "HTTP_API_PUSH_ACCOUNT_REQUIRED"}})
        return poll.handler(request)

    reader = reader_for(make_account(root), handler, root, sse_max_failures=3)
    agen = reader.stream()
    event = await asyncio.wait_for(agen.__anext__(), 3)
    await close_agen(agen)
    ok(calls["push"] == 2,
       "400: 首次 + 刷新账号列表后重试一次（共 2 次），不会无限刷")
    ok(calls["accounts"] == 2, "400: 重试前重新拉了一次 /api/v1/accounts")
    ok(reader.sse_fallback is True and "400" in reader.sse_last_error,
       "400: 放弃 SSE 并记录原因")
    ok(event.get("conversation_id") == GROUP, "400: 回退轮询仍能收到消息")
    await reader.aclose()


# ============================================================
# 6) 409 account_unavailable -> 刷新拿到新 UUID 后恢复
# ============================================================
async def test_409_refresh_recovers(root):
    state = {"uuid": UUID_BROTHER, "accounts": 0, "push": []}

    def handler(request):
        path = request.url.path
        if path == "/api/v1/accounts":
            state["accounts"] += 1
            return httpx.Response(200, json=accounts_payload(state["uuid"]))
        if path == SSE_PATH:
            state["push"].append(dict(request.url.params))
            if len(state["push"]) == 1:
                # 模拟账号被重新登记：下一次 /accounts 返回新 UUID
                state["uuid"] = UUID_BROTHER_NEW
                return httpx.Response(409, json={"code": "push.account_unavailable"})
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                content=(SSE_BODY % (state["uuid"], GROUP, "b")).encode())
        return httpx.Response(404, json={"error": "nope"})

    reader = reader_for(make_account(root), handler, root)
    # 第一次解析拿到旧 UUID；握手 409 后强制刷新列表 -> 新 UUID
    agen = reader.stream()
    event = await asyncio.wait_for(agen.__anext__(), 3)
    await close_agen(agen)
    ok([item.get("accountId") for item in state["push"]]
       == [UUID_BROTHER, UUID_BROTHER_NEW],
       "409: 旧 UUID -> 刷新账号列表 -> 新 UUID 重试")
    ok(event.get("_alpha", {}).get("id") == "msg-b",
       "409: 刷新后真连上并收到消息")
    ok(state["accounts"] == 2,
       "409: 首次解析 + 409 后刷新各一次（不是每 5 秒重拉）")
    await reader.aclose()


# ============================================================
# 8) 权威列表见过一次后网络失败 -> 不盲信 sessions
# ============================================================
async def test_authoritative_seen_blocks_blind_fallback(root):
    state = {"accounts_fail": False}

    def handler(request):
        if request.url.path == "/api/v1/accounts":
            if state["accounts_fail"]:
                return httpx.Response(500, json={"code": "boom"})
            return httpx.Response(200, json=accounts_payload())
        if request.url.path == "/api/v1/sessions":
            return httpx.Response(200, json={
                "account_id": UUID_QIU,
                "items": [{"id": GROUP, "display_name": "G", "kind": 2}],
            })
        return httpx.Response(404, json={"error": "nope"})

    reader = reader_for(make_account(root), handler, root)
    first = await reader._resolve_account_uuid()
    ok(first == UUID_BROTHER, "权威列表: 首次解析成功")
    state["accounts_fail"] = True
    reader._alpha_account_id = ""
    reader._alpha_account_id_at = 0.0
    reader._alpha_accounts_at = 0.0
    resolved = await reader._resolve_account_uuid()
    ok(resolved == "",
       "权威列表: 网络失败时宁可不连 SSE，也不拿 sessions 的助手乙 UUID 串号")
    ok(reader._alpha_account_id == "",
       "权威列表: 未把 sessions 的 UUID 记成可用 accountId")
    await reader.aclose()


# ============================================================
# 7) 旧版 Alpha 没有 /accounts -> 退回 sessions（兼容）
# ============================================================
async def test_accounts_unavailable_legacy_fallback(root):
    push_params = []

    def handler(request):
        path = request.url.path
        if path == "/api/v1/accounts":
            return httpx.Response(404, json={"error": "not found"})
        if path == "/api/v1/sessions":
            return httpx.Response(200, json={
                "account_id": UUID_BROTHER,
                "items": [{"id": GROUP, "display_name": "G", "kind": 2}],
            })
        if path == SSE_PATH:
            push_params.append(dict(request.url.params))
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                content=(SSE_BODY % (UUID_BROTHER, GROUP, "c")).encode())
        return httpx.Response(404, json={"error": "nope"})

    reader = reader_for(make_account(root), handler, root)
    agen = reader.stream()
    event = await asyncio.wait_for(agen.__anext__(), 3)
    await close_agen(agen)
    ok(push_params and push_params[0].get("accountId") == UUID_BROTHER,
       "兼容: /accounts 不可用时退回 sessions 的 account_id")
    ok(event.get("_alpha", {}).get("id") == "msg-c",
       "兼容: 旧版 Alpha 仍能收到 SSE 消息")
    await reader.aclose()


async def run_all():
    with tempfile.TemporaryDirectory(prefix="alpha-sse-account-") as tmp:
        root = Path(tmp)
        print("== 1) wxid 映射 + URL ==")
        await test_resolve_by_wxid_and_url(root / "one")
        print("\n== 2) 缓存 / 刷新 ==")
        await test_cache_and_refresh(root / "two")
        print("\n== 3) 防串号 ==")
        await test_sessions_does_not_hijack(root / "three")
        print("\n== 4) 无本号降级 ==")
        await test_no_matching_account_degrades(root / "four")
        print("\n== 5) 400 只重试一次 ==")
        await test_400_retries_once_then_poll(root / "five")
        print("\n== 6) 409 刷新恢复 ==")
        await test_409_refresh_recovers(root / "six")
        print("\n== 7) 旧版兼容 ==")
        await test_accounts_unavailable_legacy_fallback(root / "seven")
        print("\n== 8) 权威列表见过后不盲信 sessions ==")
        await test_authoritative_seen_blocks_blind_fallback(root / "eight")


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
