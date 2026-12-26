"""access 模块冒烟测试（不依赖微信 / Alpha / 网络）。

运行：python -m access.tests_smoke

约束：
- 所有 HTTP 走 httpx.MockTransport（同步假处理器），绝不打真网络；
- 发送通道只测试手动通道与假 hook，绝不给真微信发消息；
- 控制台只用 ASCII 的 [OK] / [FAIL] 前缀（GBK 控制台打不了 ✓/✗）。
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import shutil
import tempfile
import traceback
from pathlib import Path

import httpx

from accounts import Account, Registry, Source
from access.reader import AlphaReader, build_reader, TYPE_TEXT
from access.sender import (
    ERR_ACCOUNT_NOT_READY, ERR_EMPTY_TEXT, ERR_HOOK_REJECTED, ERR_NOT_LOGGED_IN,
    HookSender, ManualSender, build_sender,
)
from access.switch import SwitchAborted, SwitchRejected, SwitchUnconfirmed, switch

FAILS = []
COUNT = 0


def ok(condition, message):
    global COUNT
    COUNT += 1
    print(("[OK]   " if condition else "[FAIL] ") + message)
    if not condition:
        FAILS.append(message)


def make_account(root, acct_id="new", subject="wxid_new", state="ready", display="助手乙"):

    db = Path(root) / ("db_" + acct_id)
    db.mkdir(parents=True, exist_ok=True)
    return Account(
        id=acct_id,
        subject_id=subject,
        display_name=display,
        state=state,
        sources=[Source(id="sess-" + acct_id, role="session", location=str(db))],
    )


# ============================================================
# 假 Alpha HTTP
# ============================================================
class FakeAlpha:
    def __init__(self):
        self.self_name = "助手乙"
        self.calls = []
        self.last_limit = None
        self.last_offset = None
        self.last_headers = {}

    def messages_payload(self):
        rows = [
            (105, 2, "wxid_new", self.self_name, "第五条", [{"sender_id": "wxid_q"}]),
            (104, 1, "wxid_b", "李四", "第四条", []),
            (103, 1, "wxid_b", "李四", "第三条", []),
            (102, 1, "wxid_c", "王五", "第二条", []),
            (101, 1, "wxid_c", "王五", "第一条", []),
        ]
        out = []
        for local_id, direction, sender_id, sender_name, text, refs in rows:
            out.append({
                "id": "m%d" % local_id,
                "local_id": local_id,
                "server_id": "s%d" % local_id,
                "sent_at_unix_ms": 1700000000000 + local_id * 1000,
                "direction": direction,
                "kind": "text",
                "text": text,
                "sender_id": sender_id,
                "sender_name": sender_name,
                "refs": refs,
            })
        return out

    def handler(self, request):
        path = request.url.path
        self.calls.append(path)
        self.last_headers = dict(request.headers)
        if path == "/health":
            return httpx.Response(200, json={"status": "ok", "engine": "responding"})
        if path == "/api/v1/sessions":
            return httpx.Response(200, json={"items": [
                {"id": "123@chatroom", "display_name": "正式群", "kind": 2},
                {"id": "wxid_x", "display_name": "张三", "kind": 1},
            ]})
        if path == "/api/v1/messages":
            limit = int(request.url.params.get("limit") or 50)
            offset = int(request.url.params.get("offset") or 0)
            self.last_limit = limit
            self.last_offset = offset
            rows = self.messages_payload()
            return httpx.Response(200, json={
                "messages": rows[offset:offset + limit],
                "hasMore": offset + limit < len(rows),
                "nextOffset": offset + limit,
            })
        return httpx.Response(404, json={"error": "not found"})


class FakeStream:
    """第一次轮询只定位，第二次多出一条新消息。"""

    def __init__(self):
        self.round = 0

    @staticmethod
    def message(local_id):
        return {
            "id": "s%d" % local_id,
            "local_id": local_id,
            "sent_at_unix_ms": 1700000000000 + local_id,
            "direction": 1,
            "kind": "text",
            "text": "m%d" % local_id,
            "sender_id": "wxid_b",
            "sender_name": "李四",
        }

    def handler(self, request):
        path = request.url.path
        if path == "/api/v1/sessions":
            return httpx.Response(200, json={"items": [
                {"id": "123@chatroom", "display_name": "正式群", "kind": 2},
            ]})
        if path == "/api/v1/messages":
            self.round += 1
            rows = [self.message(100)] if self.round == 1 else [self.message(101), self.message(100)]
            return httpx.Response(200, json={"messages": rows, "hasMore": False})
        return httpx.Response(404, json={"error": "not found"})


# ============================================================
# 1) 读通道
# ============================================================
async def test_reader(root):
    root = Path(root)
    account = make_account(root)
    fake = FakeAlpha()
    reader = AlphaReader(
        account,
        {"reader": {"base_url": "http://alpha.test", "token": "tk1"}},
        base_dir=root,
        transport=httpx.MockTransport(fake.handler),
    )
    ok(reader.self_wxid == "wxid_new", "reader: 自己的 wxid 取 account.subject_id")
    ok(reader.source_location == account.source().location,
       "reader: 数据源取 account.source(session).location")

    health = await reader.health()
    ok(health.get("success") is True, "reader.health: status=ok + engine=responding -> success=True")
    ok(fake.last_headers.get("authorization") == "Bearer tk1",
       "reader: 请求带 Authorization: Bearer token")

    sessions = await reader.sessions()
    ok(len(sessions) == 2, "reader.sessions: 返回 2 个会话")
    ok(sessions[0]["talker"] == "123@chatroom" and sessions[0]["is_group"] is True,
       "reader.sessions: talker / is_group 映射正确")
    ok(sessions[1]["is_group"] is False, "reader.sessions: 单聊 is_group=False")

    data = await reader.messages("123@chatroom", limit=2, offset=1)
    ok(fake.last_limit == 2 and fake.last_offset == 1,
       "reader.messages: offset/limit 原样下推（服务端真支持 offset）")
    ok(data["count"] == 2 and data["messages"][0]["localId"] == 104,
       "reader.messages: 服务端 offset 返回正确")
    msg = data["messages"][0]
    ok(msg["serverId"] == "s104" and msg["createTime"] == 1700000104
       and msg["sortSeq"] == 1700000104000,
       "字段映射: serverId / createTime(秒) / sortSeq(毫秒)")
    ok(msg["isSend"] == 0 and msg["senderUsername"] == "wxid_b" and msg["content"] == "第四条",
       "字段映射: isSend / senderUsername / content")
    ok(msg["localType"] == TYPE_TEXT and AlphaReader.is_text(msg),
       "字段映射: localType=1 且 is_text=True")

    all_msgs = await reader.messages("123@chatroom", limit=5)
    ok(AlphaReader.is_own(all_msgs["messages"][0]) is True,
       "is_own: direction=2（自己发的）-> True")
    ok(AlphaReader.is_own(all_msgs["messages"][1]) is False,
       "is_own: direction=1（别人发的）-> False")
    ok(AlphaReader.quoted_sender(all_msgs["messages"][0]) == "wxid_q",
       "quoted_sender: Alpha refs 优先")
    xml_msg = AlphaReader._to_weflow({
        "local_id": 1, "sent_at_unix_ms": 0, "kind": "text",
        "text": "<msg><refermsg><fromusr>wxid_r</fromusr></refermsg></msg>",
    })
    ok(AlphaReader.quoted_sender(xml_msg) == "wxid_r",
       "quoted_sender: rawContent XML 兜底")

    mapping = await reader.name_map("123@chatroom")
    ok(mapping.get("wxid_new") == "助手乙" and mapping.get("wxid_b") == "李四",
       "name_map: 用最近消息反推成员显示名")

    name = await reader.resolve_self_name()
    ok(name == "助手乙" and reader.self_wxid == "wxid_new",
       "resolve_self_name: 从消息 sender_name 动态解析当前昵称")

    ok(reader.parse_mention("@助手乙\u2005看图") == "看图",
       "parse_mention: @昵称+U+2005 -> 去掉标记")
    ok(reader.parse_mention("看图 @助手乙") == "看图",
       "parse_mention: @ 在末尾也保留前文")
    ok(reader.parse_mention("大家好啊") is None, "parse_mention: 未 @ -> None")
    reader.set_self_aliases(["小助手"])
    ok(reader.parse_mention("@成员丙\u2005小助手怎么寄了") is None,
       "parse_mention: 别人 @ 后面带机器人名字 -> 不触发")
    ok(reader.parse_mention("小助手怎么寄了") is None,
       "parse_mention: 正文只出现名字 -> 不触发")
    ok(reader.parse_mention("@小助手\u2005在吗") == "在吗",
       "parse_mention: 配置别名兜底")
    fake.self_name = "助手乙改"
    renamed = await reader.resolve_self_name()
    ok(renamed == "助手乙改" and reader.parse_mention("@助手乙改\u2005在吗") == "在吗",
       "parse_mention: 改名后动态跟随（无需重启）")

    # 每号 access.json（走 accounts.paths.resolve 定位）
    acc_dir = root / "data" / "accounts" / "new"
    acc_dir.mkdir(parents=True, exist_ok=True)
    (acc_dir / "access.json").write_text(
        json.dumps({"base_url": "http://file.test", "token": "file-token"}),
        encoding="utf-8",
    )
    reader_file = AlphaReader(account, base_dir=root,
                              transport=httpx.MockTransport(fake.handler))
    ok(reader_file.base == "http://file.test" and reader_file.token == "file-token",
       "配置: 每号 access.json 覆盖 base_url/token（resolve 定位）")
    await reader_file.aclose()

    wf = build_reader(account,
                      {"reader": {"kind": "weflow", "base_url": "http://wf.test", "token": "w"}},
                      base_dir=root)
    ok(type(wf).__name__ == "WeFlowReader", "build_reader(kind=weflow) -> 兼容层")
    await wf.aclose()

    stream_account = make_account(root / "stream", "s", "wxid_s", "ready", "S")
    stream_reader = AlphaReader(
        stream_account,
        {"reader": {"base_url": "http://alpha.test"}},
        base_dir=root / "stream",
        transport=httpx.MockTransport(FakeStream().handler),
        poll_interval=0.05,
    )
    generator = stream_reader.stream()
    fresh = None
    try:
        fresh = await asyncio.wait_for(generator.__anext__(), timeout=5)
    except Exception as exc:  # noqa: BLE001
        print("[FAIL] stream 等待失败：" + repr(exc))
    finally:
        await generator.aclose()
    ok(bool(fresh) and fresh.get("localId") == 101
       and fresh.get("talker") == "123@chatroom",
       "stream: 首次只定位游标，第二次只推新消息")
    await stream_reader.aclose()
    await reader.aclose()


# ============================================================
# 2) 发送通道
# ============================================================
async def test_senders(root):
    root = Path(root)
    ready = make_account(root, "new", "wxid_new", "ready")
    locked = make_account(root, "brother", "wxid_bro", "locked", "小助手")

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        result = await ManualSender(ready, bot_name="助手乙", logged_in="wxid_new").send_text(
            "123@chatroom", "你好")
    printed = buffer.getvalue()
    ok(result.ok and result.raw.get("mode") == "manual" and "你好" in printed,
       "ManualSender: 安全账号可发（只打印，不真发）")
    ok(not hasattr(ManualSender(ready, logged_in="wxid_new"), "_c"),
       "ManualSender: 不持有 HTTP client（结构上不可能联网）")

    denied = await ManualSender(locked, bot_name="小助手", logged_in="wxid_bro").send_text(
        "123@chatroom", "你好")
    ok(not denied.ok and denied.error_code == ERR_ACCOUNT_NOT_READY,
       "ManualSender: state!=ready -> account_not_ready（拒绝）")

    posts = []

    def hook_handler(request):
        posts.append((request.url.path, json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json={"ret": 0})

    sender = HookSender(ready, "http://hook.test", bot_name="助手乙", logged_in="wxid_new",
                        transport=httpx.MockTransport(hook_handler))
    sent = await sender.send_text("123@chatroom", "你好")
    ok(sent.ok, "HookSender: ready + 登录号一致 -> 发送成功")
    ok(bool(posts) and posts[-1][0] == "/SendTextMsg", "HookSender: POST /SendTextMsg")
    payload = posts[-1][1] if posts else {}
    ok(payload.get("wxidorgid") == "123@chatroom" and payload.get("msg") == "你好"
       and payload.get("bot_name") == "助手乙",
       "HookSender: payload 带群 id / 文本 / bot_name")

    posts.clear()
    locked_sender = HookSender(locked, "http://hook.test", bot_name="小助手",
                               logged_in="wxid_bro",
                               transport=httpx.MockTransport(hook_handler))
    denied = await locked_sender.send_text("123@chatroom", "你好")
    ok(not denied.ok and denied.error_code == ERR_ACCOUNT_NOT_READY,
       "HookSender: state!=ready -> account_not_ready")
    ok(not posts, "HookSender: 被拒时没有发出任何 HTTP 请求")

    posts.clear()
    mismatch = HookSender(ready, "http://hook.test", logged_in="wxid_other",
                          transport=httpx.MockTransport(hook_handler))
    denied = await mismatch.send_text("123@chatroom", "你好")
    ok(not denied.ok and denied.error_code == ERR_NOT_LOGGED_IN,
       "HookSender: 登录号不匹配 -> not_logged_in")
    ok(not posts, "HookSender: 串号拒绝时零网络请求")

    no_login = HookSender(ready, "http://hook.test", logged_in="",
                          transport=httpx.MockTransport(hook_handler))
    denied = await no_login.send_text("123@chatroom", "你好")
    ok(not denied.ok and denied.error_code == ERR_NOT_LOGGED_IN,
       "HookSender: 未探测到登录 -> not_logged_in")

    posts.clear()
    empty = await sender.send_text("123@chatroom", "   ")
    ok(not empty.ok and empty.error_code == ERR_EMPTY_TEXT and not posts,
       "HookSender: 空文本 -> empty_text，不发请求")

    rejected_posts = []

    def reject_handler(request):
        rejected_posts.append(request.url.path)
        return httpx.Response(200, json={"ret": 1})

    rejected = await HookSender(ready, "http://hook.test", logged_in="wxid_new",
                                transport=httpx.MockTransport(reject_handler)).send_text(
        "123@chatroom", "你好")
    ok(not rejected.ok and rejected.error_code == ERR_HOOK_REJECTED,
       "HookSender: hook ret!=0 -> hook_rejected")
    ok(bool(rejected_posts), "HookSender: 拒绝判定发生在真实请求之后（可排障）")

    image = root / "face.png"
    image.write_bytes(b"\x89PNG\r\n")
    posts.clear()
    image_result = await sender.send_image("123@chatroom", str(image))
    ok(image_result.ok and posts and posts[-1][0] == "/SendImgMsg",
       "HookSender: POST /SendImgMsg（图片）")
    ok(posts[-1][1].get("path", "").endswith("face.png")
       and posts[-1][1].get("bot_name") == "助手乙",
       "HookSender: 图片 payload 带路径 / bot_name")

    posts.clear()
    denied = await locked_sender.send_image("123@chatroom", str(image))
    ok(not denied.ok and denied.error_code == ERR_ACCOUNT_NOT_READY and not posts,
       "HookSender: 发图同样硬校验（state!=ready 拒绝）")

    stage_root = Path(tempfile.mkdtemp(prefix="access-stage-"))
    try:
        if not stage_root.as_posix().isascii():
            print("[SKIP] 临时目录不是 ASCII，跳过图片路径暂存测试")
        else:
            chinese_dir = root / "中文目录"
            chinese_dir.mkdir(parents=True, exist_ok=True)
            chinese_image = chinese_dir / "表情.png"
            chinese_image.write_bytes(b"png")
            posts.clear()
            staged_sender = HookSender(ready, "http://hook.test", logged_in="wxid_new",
                                       transport=httpx.MockTransport(hook_handler),
                                       stage_dir=str(stage_root))
            staged_result = await staged_sender.send_image("123@chatroom",
                                                           str(chinese_image))
            staged_path = posts[-1][1].get("path", "") if posts else ""
            ok(staged_result.ok and staged_path and staged_path.isascii()
               and Path(staged_path).is_file(),
               "HookSender: 非 ASCII 图片路径先暂存到 ASCII 目录再发")
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)

    manual = build_sender(ready, {"sender": {"mode": "manual"}, "bot": {"name": "助手乙"}},
                          logged_in="wxid_new")
    ok(isinstance(manual, ManualSender) and manual.bot_name == "助手乙",
       "build_sender: manual 模式 / bot_name 来自配置")
    hook = build_sender(ready,
                        {"sender": {"mode": "hook", "hook_base_url": "http://hook.test"}},
                        logged_in="wxid_new",
                        transport=httpx.MockTransport(hook_handler))
    ok(isinstance(hook, HookSender) and hook.base == "http://hook.test",
       "build_sender: hook 模式与地址")
    await sender.aclose()
    await locked_sender.aclose()
    await mismatch.aclose()
    await no_login.aclose()
    await hook.aclose()


# ============================================================
# 3) 切换编排
# ============================================================
class RecordingRegistry(Registry):
    """记录 select/save/load 的顺序，用来证明「先停后切」。"""

    def __init__(self, path):
        self.events = []
        super().__init__(path)

    def select(self, acct_id):
        self.events.append("select:" + acct_id)
        return super().select(acct_id)

    def save(self):
        self.events.append("save")
        return super().save()

    def load(self):
        self.events.append("load")
        return super().load()


class TamperRegistry(RecordingRegistry):
    """回读时故意篡改，模拟「磁盘状态和预期不一致」。"""

    def __init__(self, path):
        self.armed = False
        self.tamper = {}
        super().__init__(path)

    def load(self):
        data = super().load()
        if self.armed:
            if self.tamper.get("selected") is not None:
                self._data["selected"] = self.tamper["selected"]
            for acct_id, patch in (self.tamper.get("accounts") or {}).items():
                raw = self._data["accounts"].get(acct_id)
                if raw:
                    raw.update(patch)
        return data


class CorruptRegistry(RecordingRegistry):
    """写盘后把文件写坏，模拟「磁盘回读失败」。"""

    def __init__(self, path):
        self.armed = False
        super().__init__(path)

    def save(self):
        result = super().save()
        if self.armed:
            Path(self.path).write_text("{ not valid json", encoding="utf-8")
        return result


def seed(registry, specs, selected="a"):
    for account in specs:
        registry.upsert(account)
    registry.select(selected)
    registry.save()
    registry.events.clear()


async def test_switch(root):
    root = Path(root)

    print("-- 正常切换 --")
    base = root / "ok" / "acc"
    registry = RecordingRegistry(root / "ok" / "accounts.json")
    seed(registry, [
        make_account(base, "a", "wxid_a", "ready", "A"),
        make_account(base, "b", "wxid_b", "discovered", "B"),
    ])

    def stop_sse():
        registry.events.append("stop:sse")

    async def stop_poll():
        registry.events.append("stop:poll")

    result = await switch(registry, "b", [stop_sse, stop_poll], logged_in="wxid_b")
    ok(registry.events[:3] == ["stop:sse", "stop:poll", "select:b"],
       "switch: 先停生产（全部 stop 完成）后才 select")
    ok(result["generation"] == 2 and registry.get("b").handle_generation == 2,
       "switch: select 后 generation 1 -> 2")
    ok(result["account"].id == "b" and result["state"] == "ready",
       "switch: 返回 {account, generation, state}")
    ok(result["previous"] == "a" and registry.selected_id() == "b",
       "switch: 对账后 selected=b")
    ok(registry.get("b").state == "ready",
       "switch: 目标 state 由 discovered 重新推导为 ready 并写盘")

    print("-- 回读 selected 不一致 --")
    reg_bad = TamperRegistry(root / "bad_selected" / "accounts.json")
    base = root / "bad_selected" / "acc"
    seed(reg_bad, [
        make_account(base, "a", "wxid_a", "ready", "A"),
        make_account(base, "b", "wxid_b", "ready", "B"),
    ])
    reg_bad.armed = True
    reg_bad.tamper = {"selected": "a"}
    try:
        await switch(reg_bad, "b", [lambda: None], logged_in="wxid_b")
        ok(False, "switch: 回读 selected 不一致应抛 SwitchUnconfirmed")
    except SwitchUnconfirmed as exc:
        ok(exc.code == "switch_unconfirmed" and getattr(exc, "reason", "") == "readback_mismatch",
           "switch: 回读 selected 不一致 -> SwitchUnconfirmed")
        ok(reg_bad.events.count("select:b") == 1,
           "switch: 失败后不自动重试（select 只发生一次）")

    print("-- 回读 state 不一致 --")
    reg_state = TamperRegistry(root / "bad_state" / "accounts.json")
    base = root / "bad_state" / "acc"
    seed(reg_state, [
        make_account(base, "a", "wxid_a", "ready", "A"),
        make_account(base, "b", "wxid_b", "ready", "B"),
    ])
    reg_state.armed = True
    reg_state.tamper = {"accounts": {"b": {"state": "locked"}}}
    try:
        await switch(reg_state, "b", [lambda: None], logged_in="wxid_b")
        ok(False, "switch: 回读 state 不一致应抛 SwitchUnconfirmed")
    except SwitchUnconfirmed as exc:
        problems = getattr(exc, "problems", [])
        ok(exc.code == "switch_unconfirmed"
           and any(p.get("check") == "state" for p in problems),
           "switch: 回读 state 不一致 -> SwitchUnconfirmed")
        ok(getattr(exc, "reason", "") == "readback_mismatch",
           "switch: 对账失败原因标记为 readback_mismatch")

    print("-- 磁盘回读失败 --")
    reg_disk = CorruptRegistry(root / "bad_disk" / "accounts.json")
    base = root / "bad_disk" / "acc"
    seed(reg_disk, [
        make_account(base, "a", "wxid_a", "ready", "A"),
        make_account(base, "b", "wxid_b", "ready", "B"),
    ])
    reg_disk.armed = True
    try:
        await switch(reg_disk, "b", [lambda: None], logged_in="wxid_b")
        ok(False, "switch: 磁盘回读失败应抛 SwitchUnconfirmed")
    except SwitchUnconfirmed as exc:
        ok(getattr(exc, "reason", "") == "readback_failed",
           "switch: 磁盘回读失败 -> SwitchUnconfirmed(readback_failed)")

    print("-- 停止回调失败 --")
    reg_stop = RecordingRegistry(root / "stop_fail" / "accounts.json")
    base = root / "stop_fail" / "acc"
    seed(reg_stop, [
        make_account(base, "a", "wxid_a", "ready", "A"),
        make_account(base, "b", "wxid_b", "ready", "B"),
    ])

    async def bad_stop():
        reg_stop.events.append("stop:bad")
        raise RuntimeError("模拟 SSE 关闭失败")

    async def good_stop():
        reg_stop.events.append("stop:good")

    try:
        await switch(reg_stop, "b", [bad_stop, good_stop], logged_in="wxid_b")
        ok(False, "switch: 停止失败应抛 SwitchAborted")
    except SwitchAborted as exc:
        ok(exc.code == "stop_failed", "switch: 停止失败 -> SwitchAborted(stop_failed)")
    ok(reg_stop.events == ["stop:bad", "stop:good"],
       "switch: 一个 stop 失败仍尝试停完其余组件")
    ok("select:b" not in reg_stop.events and reg_stop.selected_id() == "a",
       "switch: 停止失败不 select，不按新号继续")

    print("-- 目标校验 --")
    reg_reject = RecordingRegistry(root / "reject" / "accounts.json")
    base = root / "reject" / "acc"
    disabled = make_account(base, "c", "wxid_c", "disabled", "C")
    disabled.enabled = False
    inconsistent = make_account(base, "d", "wxid_d", "disabled", "D")
    # enabled 仍为 True，但 state=disabled：数据不一致，也必须拒绝
    seed(reg_reject, [
        make_account(base, "a", "wxid_a", "ready", "A"),
        disabled,
        inconsistent,
    ])
    touched = []

    def must_not_run():
        touched.append(1)

    try:
        await switch(reg_reject, "c", [must_not_run], logged_in="wxid_c")
        ok(False, "switch: disabled 目标应被拒绝")
    except SwitchRejected as exc:
        ok(exc.code == "account_disabled", "switch: disabled 目标 -> account_disabled")
    ok(not touched, "switch: 目标被拒时生产还没被动过（不调用 stop）")

    try:
        await switch(reg_reject, "d", [must_not_run], logged_in="wxid_d")
        ok(False, "switch: state=disabled 但 enabled=True 应被拒绝")
    except SwitchRejected as exc:
        ok(exc.code == "account_disabled",
           "switch: enabled=True 但 state=disabled 也拒绝（数据不一致）")
    ok(not touched, "switch: 不一致目标被拒时也不调用 stop")

    try:
        await switch(reg_reject, "nope", [must_not_run], logged_in="")
        ok(False, "switch: 不存在的目标应被拒绝")
    except SwitchRejected as exc:
        ok(exc.code == "account_not_found", "switch: 目标不存在 -> account_not_found")
    ok(not touched, "switch: 目标不存在时也不调用 stop")


# ============================================================
# 入口
# ============================================================
async def run_all():
    with tempfile.TemporaryDirectory(prefix="access-test-") as tmp:
        root = Path(tmp)
        print("== 1) reader ==")
        await test_reader(root / "reader")
        print("")
        print("== 2) sender ==")
        await test_senders(root / "sender")
        print("")
        print("== 3) switch ==")
        await test_switch(root / "switch")


def main():
    # 测试关注断言；安全闸的 warning 日志会把 GBK 控制台输出行冲乱。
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
