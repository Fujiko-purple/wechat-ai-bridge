# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import traceback

from pool import cursors, query, schema, sync

try:
    import zstandard
except Exception:                  # noqa: BLE001 - 没装就跳过 zstd 段（打印 SKIP）
    zstandard = None

FAILS = []
COUNT = 0
SKIPS = []
ROOT = ""
GROUP = "10003@chatroom"
GROUP2 = "10006@chatroom"
ACCT = "wxid_demo005"
ACCT2 = "wxid_demo004"

REAL_TABLE = "Msg_30e2f29f1d131ea4429cc570fa7f8efd"
#: SAVEPOINT 名允许的字符（不能带 @ / 引号）
SQL_ID_RE = re.compile(r"[0-9A-Za-z_]+")


def ok(condition, message):
    global COUNT
    COUNT += 1
    print(("[OK]   " if condition else "[FAIL] ") + message)
    if not condition:
        FAILS.append(message)


def skip(message):
    SKIPS.append(message)
    print("[SKIP] " + message)


CONNS = []


def new_conn(name):
    conn = schema.connect(os.path.join(ROOT, name + ".db"))
    CONNS.append(conn)
    return conn


def compress(text: str) -> bytes:
    return zstandard.ZstdCompressor().compress(text.encode("utf-8"))


# ---------------------------------------------------------------- fixture
class Boom(dict):
    """取值就炸的行（模拟数据源给出坏对象）。"""

    def get(self, *_args, **_kwargs):
        raise RuntimeError("坏行：取值失败")


class FakeSource:
    """假行源：只实现 sync 需要的 sessions / iter_raw。

    - rows: {group_id: [raw, ...]}，按 (sort_seq, local_id) 升序吐；
    - fail_groups: {group_id: exc} 一进 iter_raw 就抛（模拟缺 key/缺表）；
    - fail_page: {group_id: n} 第 n 页开始抛（模拟读到一半坏了）；
    - calls: 记录每次 (group_id, after, limit)，供「不重复读」断言。
    """

    def __init__(self, sessions=None):
        self.rows = {}
        self._sessions = list(sessions or [])
        self.fail_groups = {}
        self.fail_page = {}
        self.calls = []
        self._pages = {}

    # ---- 造数据 --------------------------------------------------------
    def add(self, group_id, row=None, **kwargs):
        if row is None:
            row = raw(**kwargs)
        self.rows.setdefault(group_id, []).append(row)
        return row

    def add_session(self, group_id=GROUP, **kwargs):
        self._sessions.append(session(group_id, **kwargs))

    # ---- 行源协议 ------------------------------------------------------
    def sessions(self):
        return list(self._sessions)

    def iter_raw(self, group_id, after=(0, 0), limit=sync.PAGE_SIZE):
        after = tuple(after)
        self.calls.append((group_id, after, limit))
        exc = self.fail_groups.get(group_id)
        if exc is not None:
            raise exc
        rows = sorted(self.rows.get(group_id, []),
                      key=lambda r: (int(r.get("sort_seq") or 0),
                                     int(r.get("local_id") or 0)))
        page = [r for r in rows
                if (int(r.get("sort_seq") or 0), int(r.get("local_id") or 0)) > after]
        page = page[:max(1, int(limit))]
        n = self._pages.get(group_id, 0) + 1
        self._pages[group_id] = n
        stop_at = self.fail_page.get(group_id)
        if stop_at is not None and n >= stop_at:
            raise RuntimeError("第 %d 页读失败（模拟分片半路坏了）" % n)
        return iter(page)

    def close(self):
        pass


def raw(local_id, sort_seq, *, server_id="", sender="wxid_a", text="你好",
        ctype=0, kind="text", direction=1, content=None, local_type=1,
        sender_name=None, create_time=None):
    """造一行 raw（键名与 sync.WeixinStoreSource.iter_raw 的输出一致）。"""
    return {
        "local_id": local_id,
        "sort_seq": sort_seq,
        "server_id": str(server_id or ""),
        "create_time": (sort_seq // 1000) if create_time is None else create_time,
        "local_type": local_type,
        "status": 3,
        "sender_id": sender,
        "sender_name": sender if sender_name is None else sender_name,
        "direction": direction,
        "kind": kind,
        "content": (text.encode("utf-8") if content is None else content),
        "ctype": ctype,
    }


def session(group_id=GROUP, probe=0, sort_ts=0, name="正式群", is_group=True):
    """造一行 SessionTable 会话（字段名与 local_reader.sessions() 一致）。"""
    return {
        "id": group_id, "talker": group_id, "username": group_id,
        "name": name, "display_name": name, "is_group": is_group, "kind": 2,
        "last_msg_locald_id": probe, "sort_timestamp": sort_ts,
        "last_timestamp": sort_ts // 1000 if sort_ts else 0, "unread_count": 0,
    }


def count_messages(conn, group_id):
    return int(conn.execute("SELECT COUNT(*) FROM messages WHERE group_id=?",
                            (group_id,)).fetchone()[0])


def count_sources(conn):
    return int(conn.execute("SELECT COUNT(*) FROM message_sources").fetchone()[0])


# ---------------------------------------------------------------- 1. 行 -> 消息
def test_message_from_raw():
    print("\n== 1. 行 -> 消息（zstd / 前缀 / 坏行） ==")
    # 明文（bytes）
    msg, status, kind = sync.message_from_raw(raw(1, 1700000000000), GROUP)
    ok(status == "plain" and kind == "plain", "明文字节 -> status=plain")
    ok(msg["text"] == "你好", "明文字节解码成正文")
    ok(msg["conversation_id"] == GROUP, "conversation_id 落群 id")
    ok(msg["localId"] == 1 and msg["sortSeq"] == 1700000000000,
       "localId/sortSeq 原样带出")
    ok(msg["createTime"] == 1700000000, "createTime 由 sort_seq//1000 推出")

    # 字符串正文
    msg2, status2, _ = sync.message_from_raw(raw(2, 1700000001000, content="纯文本"),
                                             GROUP)
    ok(msg2["text"] == "纯文本" and status2 == "plain", "字符串正文按明文处理")

    # ctype=4 zstd
    if zstandard is None:
        skip("zstandard 不可用，跳过 zstd 编解码用例")
    else:
        blob = compress("压缩正文 ok")
        msg3, status3, kind3 = sync.message_from_raw(
            raw(3, 1700000002000, ctype=4, content=blob), GROUP)
        ok(status3 == "zstd" and kind3 == "zstd_ok", "ctype=4 -> status=zstd")
        ok(msg3["text"] == "压缩正文 ok", "ctype=4 解出中文正文")
        ok(msg3.get("payload") is None, "正常解压不写 payload.decode_status")

        # ctype=0 但带魔术字节（ctype 不可靠时兜底）
        msg4, status4, _ = sync.message_from_raw(
            raw(4, 1700000003000, ctype=0, content=blob), GROUP)
        ok(status4 == "zstd" and msg4["text"] == "压缩正文 ok",
           "ctype=0 + zstd 魔术字节 -> 仍按 zstd 解")

        # 畸形帧：不抛、正文空、行仍可用
        msg5, status5, kind5 = sync.message_from_raw(
            raw(5, 1700000004000, ctype=4, content=b"\x28\xb5\x2f\xfd" + b"\x00" * 8),
            GROUP)
        ok(status5 in ("zstd_failed", "too_large"), "畸形 zstd -> zstd_failed")
        ok(msg5["text"] == "", "畸形 zstd -> 正文空串（不抛）")
        ok((msg5.get("payload") or {}).get("decode_status") == status5,
           "畸形 zstd 在 payload 里留 decode_status")

    # 发送者前缀
    plain = raw(6, 1700000005000, sender="", content="wxid_zzz:\n带前缀的正文")
    msg6, _, _ = sync.message_from_raw(plain, GROUP)
    ok(msg6["text"] == "带前缀的正文", "正文里的 wxid_x: 前缀被剥掉")
    ok(msg6["sender_id"] == "wxid_zzz", "发送者从正文前缀补出来")
    plain2 = raw(7, 1700000006000, sender="wxid_real",
                 content="wxid_zzz:\n正文")
    msg7, _, _ = sync.message_from_raw(plain2, GROUP)
    ok(msg7["sender_id"] == "wxid_real", "已有发送者不被前缀覆盖")
    ok(msg7["text"] == "正文", "前缀仍被剥掉")

    # is_send -> direction
    msg8, _, _ = sync.message_from_raw(
        {"local_id": 8, "sort_seq": 1700000007000, "content": b"hi", "is_send": 1},
        GROUP)
    ok(msg8["direction"] == 2, "is_send=1 -> direction=2")

    # 只有 create_time 的行
    msg9, _, _ = sync.message_from_raw(
        {"local_id": 9, "sort_seq": 0, "create_time": 1700000008,
         "content": b"x"}, GROUP)
    ok(msg9["sortSeq"] == 1700000008000, "没有 sort_seq 时用 create_time*1000")
    ok(msg9["localType"] == 0, "缺 local_type 时给 0（不抛）")

    # 坏行
    for label, bad in (
            ("非 dict", "not-a-dict"),
            ("content 类型不支持", raw(10, 1700000009000, content=12345)),
            ("既无 local_id 又无 sort_seq",
             {"local_id": 0, "sort_seq": 0, "content": b"x"}),
    ):
        try:
            sync.message_from_raw(bad, GROUP)
            ok(False, "坏行应该抛 RowError：%s" % label)
        except sync.RowError:
            ok(True, "坏行抛 RowError：%s" % label)

    # 解码 helper 本身
    ok(sync.decode_raw({"content": None, "ctype": 0})[1] == "empty",
       "空正文 -> status=empty")
    ok(sync.decode_raw({"content": b"", "ctype": 4})[1] == "empty",
       "空正文即使 ctype=4 也不算解压尝试")


# ---------------------------------------------------------------- 2. 小工具
def test_helpers():
    print("\n== 2. 表名 / 异常分类 / account 解析 ==")
    ok(sync.table_name_for(GROUP) == REAL_TABLE,
       "合成样本表名稳定（%s）" % REAL_TABLE)
    ok(sync.table_name_for(GROUP) != sync.table_name_for(GROUP2),
       "不同群的表名不同")
    ok(sync.table_name_for(GROUP) == sync.table_name_for(" " + GROUP + " "),
       "群 id 两端空白不影响表名")

    cases = [
        (sync.SourceUnavailable("table_missing"), "table_missing"),
        (RuntimeError("no such table: Msg_x"), "table_missing"),
        (RuntimeError("没有 message/message_0.db 的 key（salt=abc）"), "key_missing"),
        (RuntimeError("database disk image is malformed"), "sqlite_corrupt"),
        (RuntimeError("file is not a database"), "sqlite_corrupt"),
        (RuntimeError("随便什么错"), "read_failed"),
    ]
    for exc, want in cases:
        got = sync.classify_error(exc)
        ok(got == want, "异常分类 %s -> %s（实得 %s）" % (type(exc).__name__, want, got))

    class Acct:
        id = ACCT

    ok(sync._account_id(ACCT) == ACCT, "account 字符串")
    ok(sync._account_id(Acct()) == ACCT, "account 对象（.id）")
    ok(sync._account_id({"account_id": ACCT2}) == ACCT2, "account dict")
    ok(sync._account_id(None) == "", "account 为空 -> 空串")
    ok(sync._page_key([Boom(local_id=1, sort_seq=1)]) == (0, 0),
       "取值就炸的行不让 _page_key 抛异常（坏行另有兜底）")

    fake = FakeSource(sessions=[session(), session("wxid_private", is_group=False)])
    pairs = sync._resolve_groups(fake, None, {"a": 1})
    ok(len(pairs) == 0, "会话 map 里没有群会话 -> 不猜群")
    mapping = {GROUP: session()}
    ok(sync._resolve_groups(fake, [GROUP], mapping)[0][0] == GROUP,
       "列表形式 group id 被接受")
    ok(sync._resolve_groups(fake, [GROUP, GROUP], {}) == [(GROUP, None)],
       "重复 group id 去重")
    ok(sync._resolve_groups(fake, [" ", ""], {}) == [], "空 group id 被丢掉")


# ---------------------------------------------------------------- 3. 冷启动
def test_cold_start():
    print("\n== 3. 冷启动：分页 / 游标 / 幂等 ==")
    conn = new_conn("cold")
    src = FakeSource()
    src.add_session(probe=0, sort_ts=1700000000000)
    server_ids = [111, 222, 333, 444, 555, 666, 777]
    for index, sid in enumerate(server_ids):
        src.add(GROUP, local_id=index + 1, sort_seq=1700000000000 + index * 1000,
                server_id=sid, sender="wxid_a", text="第%d条" % (index + 1))

    stats = sync.cold_start(conn, ACCT, None, source=src, page_size=3)
    ok(stats["kind"] == "cold" and stats["account_id"] == ACCT, "统计带 kind/account")
    ok(stats["groups"] == 1 and stats["groups_ok"] == 1, "枚举到 1 个群且成功")
    ok(stats["seen"] == 7 and stats["inserted"] == 7, "7 行全读全插")
    ok(stats["pages"] == 3, "page_size=3 -> 3 页（%d）" % stats["pages"])
    ok(stats["skipped"] == 0 and stats["existed"] == 0, "没有跳过/没有旧行")
    ok(stats["elapsed"] >= 0 and stats["elapsed_ms"] >= 0, "统计带耗时字段")
    for key in ("seen", "inserted", "existed", "updated", "skipped", "elapsed"):
        ok(key in stats, "顶层统计含 %s" % key)

    ok(count_messages(conn, GROUP) == 7, "池里 7 行消息")
    ok(count_sources(conn) == 7, "池里 7 行来源")
    rows = query.messages(conn, GROUP, limit=20)
    ok([r["content"] for r in rows][:3] == ["第1条", "第2条", "第3条"],
       "query.messages 按时间正序返回正文")
    ok(rows[0]["sent_at_ms"] == 1700000000000, "sent_at_ms 用 sort_seq")

    cur = cursors.get_cursor(conn, ACCT, GROUP)
    ok(cur["exists"], "冷启动后游标存在")
    ok((cur["sort_seq"], cur["local_id"]) == (1700000006000, 7),
       "游标推到本页最后一个键（实得 %s）" % ((cur["sort_seq"], cur["local_id"]),))
    ok(cur["backfill_done"] == 1, "补齐后 backfill_done=1")
    ok(cur["hot_days"] == sync.DEFAULT_HOT_DAYS, "hot_days 落默认 7 天")

    group_row = conn.execute("SELECT display_name FROM groups WHERE group_id=?",
                             (GROUP,)).fetchone()
    ok(group_row is not None and group_row[0] == "正式群", "群展示名来自会话行")
    ok(query.can_read(conn, ACCT, GROUP), "扫描过的群自动登记读权限（§4.7）")

    # 重跑但游标已在末尾：一行都不重读（断点续跑的直接结果）
    stats2 = sync.cold_start(conn, ACCT, None, source=src, page_size=3)
    ok(stats2["seen"] == 0 and stats2["inserted"] == 0, "游标在末尾时重跑不重读")
    # 把游标退回起点再跑：重放必须全落 existed、不产生重复行
    cursors.set_cursor(conn, ACCT, GROUP, sort_seq=0, local_id=0,
                       allow_regression=True, backfill_done=0)
    stats3 = sync.cold_start(conn, ACCT, None, source=src, page_size=3)
    ok(stats3["seen"] == 7 and stats3["inserted"] == 0, "重放 inserted=0")
    ok(stats3["existed"] == 7, "重放全落 existed")
    ok(count_messages(conn, GROUP) == 7 and count_sources(conn) == 7,
       "重放不产生重复行")
    conn.close()


def test_cold_start_pages_and_keyset():
    print("\n== 4. 补发乱序：local_id 与 sort_seq 不同步 ==")
    conn = new_conn("keyset")
    src = FakeSource(sessions=[session(probe=99, sort_ts=1700000100000)])
    # local_id 5 的 sort_seq 早于 local_id 1（服务端补发的旧消息就是这样）
    src.add(GROUP, local_id=5, sort_seq=1700000000000, server_id=9005)
    src.add(GROUP, local_id=1, sort_seq=1700000100000, server_id=9001)
    src.add(GROUP, local_id=3, sort_seq=1700000200000, server_id=9003)
    stats = sync.cold_start(conn, ACCT, [GROUP], source=src, page_size=2,
                            sessions={})
    ok(stats["inserted"] == 3, "乱序行也全部落库")
    cur = cursors.get_cursor(conn, ACCT, GROUP)
    ok((cur["sort_seq"], cur["local_id"]) == (1700000200000, 3),
       "游标取 (sort_seq, local_id) 的最大组合")
    seqs = [r["local_id"] for r in query.messages(conn, GROUP, limit=10)]
    ok(seqs == [5, 1, 3], "池内按 sort_seq 排序（不是 local_id）")
    ok(cursors.get_cursor(conn, ACCT, GROUP)["last_probe_local_id"] == 0,
       "显式给 sessions={} 时不回源读水位（probe=0）")
    conn.close()


def test_page_budget_resume():
    print("\n== 5. 页预算：断点续跑 + backfill_incomplete ==")
    conn = new_conn("budget")
    src = FakeSource()
    src.add_session(probe=7, sort_ts=1700000006000)
    for index in range(7):
        src.add(GROUP, local_id=index + 1, sort_seq=1700000000000 + index * 1000,
                server_id=2000 + index)
    first = sync.cold_start(conn, ACCT, None, source=src, page_size=2, max_pages=2)
    ok(first["seen"] == 4 and first["inserted"] == 4, "预算 2 页 -> 只读 4 行")
    ok(first["per_group"][0]["backfill_done"] == 0, "没补齐时 backfill_done=0")
    gaps = cursors.list_gaps(conn, account_id=ACCT, group_id=GROUP)
    ok(any(g["reason"] == "backfill_incomplete" for g in gaps),
       "预算用尽记 backfill_incomplete 缺口")
    ok(cursors.get_cursor(conn, ACCT, GROUP)["local_id"] == 4,
       "游标停在第 4 行（可续跑）")

    second = sync.cold_start(conn, ACCT, None, source=src, page_size=2)
    ok(second["inserted"] == 3, "续跑补完剩下 3 行")
    ok(second["per_group"][0]["backfill_done"] == 1, "续跑后 backfill_done=1")
    ok(count_messages(conn, GROUP) == 7, "合计 7 行，无重复")
    conn.close()


# ---------------------------------------------------------------- 6. 增量
def test_incremental():
    print("\n== 6. 增量：游标之后 / 水位未变跳过 ==")
    conn = new_conn("incr")
    src = FakeSource()
    src.add_session(probe=3, sort_ts=1700000002000)
    for index in range(3):
        src.add(GROUP, local_id=index + 1, sort_seq=1700000000000 + index * 1000,
                server_id=3000 + index)
    sync.cold_start(conn, ACCT, None, source=src, page_size=10)
    ok(count_messages(conn, GROUP) == 3, "冷启动先落 3 行")

    # 水位没变 -> 跳过（不查库）
    src.calls.clear()
    skipped = sync.incremental(conn, ACCT, None, source=src, page_size=10)
    ok(skipped["per_group"][0]["probe_skipped"] is True, "水位未变 -> probe_skipped")
    ok(skipped["seen"] == 0, "水位未变 -> 不读行")
    ok(len(src.calls) == 0, "水位未变 -> 一次 iter_raw 都不发")

    # 新消息进来，水位前进
    src.add_session(probe=5, sort_ts=1700000004000)
    src.add(GROUP, local_id=4, sort_seq=1700000003000, server_id=3003)
    src.add(GROUP, local_id=5, sort_seq=1700000004000, server_id=3004)
    src.calls.clear()
    inc = sync.incremental(conn, ACCT, [GROUP], source=src, page_size=10,
                           sessions={})
    ok(inc["seen"] == 2 and inc["inserted"] == 2, "增量只加 2 行新消息")
    ok(inc["existed"] == 0, "增量不重读历史")
    ok(src.calls and src.calls[0][1] == (1700000002000, 3),
       "增量从上次游标之后读（实得 %s）" % ((src.calls[0][1] if src.calls else None),))
    cur = cursors.get_cursor(conn, ACCT, GROUP)
    ok((cur["sort_seq"], cur["local_id"]) == (1700000004000, 5), "增量推进游标")

    # 没有游标的群 -> 增量退回冷启动语义
    src.add(GROUP2, local_id=1, sort_seq=1700000005000, server_id=4001)
    fresh = sync.incremental(conn, ACCT, [GROUP2], source=src, page_size=10,
                             sessions={}, now=1700000100)
    ok(fresh["per_group"][0]["mode"] == "cold", "无游标 -> 实际按 cold 跑")
    ok(fresh["inserted"] == 1 and fresh["per_group"][0]["backfill_done"] == 1,
       "无游标 -> 把历史补齐并置 backfill_done=1")
    conn.close()


def test_incremental_after_backfill_incomplete():
    print("\n== 6b. 回填没完成时，增量不许因水位未变而跳过 ==")
    conn = new_conn("incr_open")
    src = FakeSource(sessions=[session(probe=9, sort_ts=1700000008000)])
    for index in range(5):
        src.add(GROUP, local_id=index + 1, sort_seq=1700000000000 + index * 1000,
                server_id=5000 + index)
    sync.cold_start(conn, ACCT, None, source=src, page_size=2, max_pages=1)
    ok(cursors.get_cursor(conn, ACCT, GROUP)["backfill_done"] == 0,
       "预算打断 -> backfill_done=0")
    resumed = sync.incremental(conn, ACCT, None, source=src, page_size=10)
    ok(resumed["per_group"][0]["probe_skipped"] is False,
       "回填未完成时不做水位跳过")
    ok(resumed["inserted"] == 3 and resumed["per_group"][0]["backfill_done"] == 1,
       "增量把剩下的历史补完")
    conn.close()


# ---------------------------------------------------------------- 7. 单消息失败
def test_single_row_failure():
    print("\n== 7. 单消息失败：跳过 + 记缺口 + 不重复读 ==")
    conn = new_conn("rowfail")
    src = FakeSource(sessions=[session(probe=5, sort_ts=1700000004000)])
    src.add(GROUP, local_id=1, sort_seq=1700000000000, server_id=7001)
    src.add(GROUP, local_id=2, sort_seq=1700000001000, server_id=7002,
            content=12345)                  # RowError：content 类型不支持
    src.add(GROUP, local_id=3, sort_seq=1700000002000, server_id=7003)
    src.add(GROUP, local_id=4, sort_seq=1700000003000, server_id=7004)
    src.add(GROUP, local_id=5, sort_seq=1700000004000, server_id=7005)

    # 第 3 行模拟「解析时炸了个非 RowError 的异常」：也不许中断本页
    original = sync.message_from_raw

    def boom(raw_row, group_id):
        if int(raw_row.get("local_id") or 0) == 3:
            raise RuntimeError("模拟解析炸了")
        return original(raw_row, group_id)

    sync.message_from_raw = boom
    try:
        stats = sync.cold_start(conn, ACCT, None, source=src, page_size=10)
    finally:
        sync.message_from_raw = original
    out = stats["per_group"][0]
    ok(out["ok"] is True, "单行坏不导致群失败")
    ok(stats["skipped"] == 2, "坏行计入 skipped（实得 %d）" % stats["skipped"])
    ok(stats["inserted"] == 3, "好行照常写入")
    ok(count_messages(conn, GROUP) == 3, "池里只有 3 行")
    reasons = stats["skipped_reasons"]
    ok(reasons.get("invalid_row") == 1, "invalid_row 计数")
    ok(reasons.get("row_error") == 1, "row_error 计数")
    gaps = cursors.list_gaps(conn, account_id=ACCT, group_id=GROUP,
                             reason="read_failed")
    ok(len(gaps) == 2, "每条坏行一条 read_failed 缺口（实得 %d）" % len(gaps))
    ok(all(g["reason"] == "read_failed" for g in gaps), "缺口原因码是 read_failed")

    cur = cursors.get_cursor(conn, ACCT, GROUP)
    ok((cur["sort_seq"], cur["local_id"]) == (1700000004000, 5),
       "游标推进到本页最后一行（越过坏行，靠缺口账本追溯）")

    # 下一轮增量不重读这一页
    src.calls.clear()
    again = sync.incremental(conn, ACCT, None, source=src, page_size=10)
    ok(again["seen"] == 0 and len(src.calls) == 0,
       "游标已过坏行 -> 下一轮不再重读")
    conn.close()


# ---------------------------------------------------------------- 8. 群级失败
def test_group_failure_rollback():
    print("\n== 8. 群级失败：回滚整群 + 记缺口 + 不影响其它群 ==")
    conn = new_conn("groupfail")
    good = FakeSource()
    good.add_session(GROUP, probe=2, sort_ts=1700000001000)
    good.add_session(GROUP2, probe=4, sort_ts=1700000003000)
    for index in range(2):
        good.add(GROUP, local_id=index + 1,
                 sort_seq=1700000000000 + index * 1000, server_id=8000 + index)
    for index in range(4):
        good.add(GROUP2, local_id=index + 1,
                 sort_seq=1700000000000 + index * 1000, server_id=8100 + index)
    good.fail_page[GROUP2] = 2      # 第二页开始抛

    stats = sync.cold_start(conn, ACCT, None, source=good, page_size=2)
    by_group = {g["group_id"]: g for g in stats["per_group"]}
    ok(stats["groups"] == 2 and stats["groups_ok"] == 1
       and stats["groups_failed"] == 1, "一群成功一群失败")
    ok(by_group[GROUP]["ok"] is True and by_group[GROUP]["inserted"] == 2,
       "好群照常写完")
    ok(by_group[GROUP2]["ok"] is False, "坏群标记失败")
    ok(by_group[GROUP2]["error_kind"] == "read_failed",
       "坏群错误分类 read_failed（实得 %s）" % by_group[GROUP2]["error_kind"])
    ok(count_messages(conn, GROUP2) == 0, "坏群第一页也被回滚（一行不留）")
    ok(not cursors.get_cursor(conn, ACCT, GROUP2)["exists"],
       "坏群没有留下游标")
    gaps = cursors.list_gaps(conn, account_id=ACCT, group_id=GROUP2)
    ok(len(gaps) == 1 and gaps[0]["reason"] == "read_failed",
       "坏群记一条 read_failed 缺口")
    ok(stats["errors"] and stats["errors"][0]["group_id"] == GROUP2,
       "统计里带错误明细")

    # 缺 key / 缺表 的分类也要传下去
    conn2 = new_conn("groupfail2")
    src = FakeSource(sessions=[session(GROUP, probe=1)])
    src.fail_groups[GROUP] = sync.SourceUnavailable(
        "key_missing", "没有 message/message_0.db 的 key")
    stats2 = sync.cold_start(conn2, ACCT, None, source=src, page_size=5)
    gap2 = cursors.list_gaps(conn2, account_id=ACCT, group_id=GROUP)
    ok(stats2["groups_failed"] == 1, "缺 key 的群失败")
    ok(gap2 and gap2[0]["reason"] == "key_missing",
       "缺 key 记 key_missing 缺口（实得 %s）" % (gap2[0]["reason"] if gap2 else None))
    ok(count_messages(conn2, GROUP) == 0, "缺 key 时不写入任何行")
    conn2.close()
    conn.close()


# ---------------------------------------------------------------- 9. zstd 端到端
def test_zstd_end_to_end():
    print("\n== 9. zstd 端到端：成功/失败都落行 ==")
    if zstandard is None:
        skip("zstandard 不可用，跳过 zstd 端到端")
        return
    conn = new_conn("zstd")
    src = FakeSource(sessions=[session(probe=3, sort_ts=1700000002000)])
    src.add(GROUP, local_id=1, sort_seq=1700000000000, server_id=9001,
            content="普通明文".encode("utf-8"))
    src.add(GROUP, local_id=2, sort_seq=1700000001000, server_id=9002,
            ctype=4, content=compress("压缩的正文"))
    src.add(GROUP, local_id=3, sort_seq=1700000002000, server_id=9003,
            ctype=4, content=b"\x28\xb5\x2f\xfd" + b"\x11" * 8)
    stats = sync.cold_start(conn, ACCT, None, source=src, page_size=10)
    ok(stats["zstd_attempted"] == 2, "2 行是压缩行（%d）" % stats["zstd_attempted"])
    ok(stats["zstd_ok"] == 1, "1 行解压成功")
    ok(stats["zstd_failed"] == 1, "1 行解压失败")
    ok(stats["plain"] == 1, "1 行明文")
    ok(stats["inserted"] == 3, "解压失败的那行也写进池")
    rows = {r["server_id"]: r for r in query.messages(conn, GROUP, limit=10)}
    ok(rows["9002"]["content"] == "压缩的正文", "压缩行正文解出来了")
    ok(rows["9003"]["content"] == "", "解压失败的行正文留空")
    ok(rows["9003"]["message_uid"] == "svr:9003", "解压失败仍有身份（server_id）")
    payload = conn.execute(
        "SELECT payload_json FROM messages WHERE message_uid='svr:9003'").fetchone()
    ok("decode_status" in json.loads(payload[0]), "失败原因留在 payload_json")
    conn.close()


# ---------------------------------------------------------------- 10. 两账号
def test_two_accounts():
    print("\n== 10. 两账号同一消息 -> 1 行消息 + 2 行来源 ==")
    conn = new_conn("two")
    rows = [(1, 1700000000000, 10001), (2, 1700000001000, 10002),
            (3, 1700000002000, 10003)]
    for acct in (ACCT, ACCT2):
        src = FakeSource(sessions=[session(probe=3, sort_ts=1700000002000)])
        for local_id, sort_seq, sid in rows:
            src.add(GROUP, local_id=local_id, sort_seq=sort_seq, server_id=sid,
                    sender="wxid_a", text="共同消息%d" % sid)
        stats = sync.cold_start(conn, acct, None, source=src, page_size=10)
        if acct == ACCT:
            ok(stats["inserted"] == 3, "第一个号插入 3 行")
        else:
            ok(stats["inserted"] == 0 and stats["existed"] == 3,
               "第二个号全部命中已有行（existed=3）")
    ok(count_messages(conn, GROUP) == 3, "消息仍然只有 3 行")
    ok(count_sources(conn) == 6, "来源 6 行（两号各 3 行）")
    accounts = conn.execute(
        "SELECT COUNT(DISTINCT account_id) FROM message_sources").fetchone()[0]
    ok(accounts == 2, "两个不同的 account_id 都在来源里")
    conn.close()


# ---------------------------------------------------------------- 11. check_keys
def test_sync_group_api():
    print("\n== 12. sync_group 入口 / 参数校验 ==")
    conn = new_conn("entry")
    src = FakeSource(sessions=[session(probe=2, sort_ts=1700000001000)])
    src.add(GROUP, local_id=1, sort_seq=1700000000000, server_id=12001)
    src.add(GROUP, local_id=2, sort_seq=1700000001000, server_id=12002)

    class Acct:
        id = ACCT

    out = sync.sync_group(conn, Acct(), GROUP, "cold", source=src, page_size=10)
    ok(out["ok"] is True and out["inserted"] == 2, "sync_group(cold) 写入 2 行")
    ok(out["mode"] == "cold" and out["backfill_done"] == 1, "模式与回填标记正确")
    ok(out["group_id"] == GROUP, "返回里带 group_id")
    ok(count_messages(conn, GROUP) == 2, "池里 2 行")

    out2 = sync.sync_group(conn, ACCT, GROUP, "incremental", source=src,
                           page_size=10)
    ok(out2["ok"] is True and out2["probe_skipped"] is True,
       "水位未变 -> 增量跳过")

    for bad_mode in ("bogus", "COLD2"):
        try:
            sync.sync_group(conn, ACCT, GROUP, bad_mode, source=src)
            ok(False, "非法 mode 应该抛 SyncError：%s" % bad_mode)
        except sync.SyncError:
            ok(True, "非法 mode 抛 SyncError：%s" % bad_mode)

    try:
        sync.sync_group(conn, ACCT, " ", "cold", source=src)
        ok(False, "空 group_id 应该抛 SyncError")
    except sync.SyncError:
        ok(True, "空 group_id 抛 SyncError")

    try:
        sync.cold_start(conn, "", [GROUP], source=src)
        ok(False, "空 account 应该抛 SyncError")
    except sync.SyncError:
        ok(True, "空 account 抛 SyncError")

    # 默认 cli 不许写默认路径
    ok(sync.main(["--wxid", "wxid_x", "--mode", "cold"]) == 2,
       "CLI 没给 --db 时拒绝执行（防误写生产库）")

    # 群 id 里带 @ 也能安全命名 savepoint
    ok(SQL_ID_RE.fullmatch(sync._savepoint_name(GROUP)) is not None,
       "savepoint 名只含安全字符")
    ok(sync._savepoint_name(GROUP) != sync._savepoint_name(GROUP2),
       "不同群的 savepoint 名不同")
    conn.close()


# ---------------------------------------------------------------- 13. 与 writer 口径
def test_stats_and_writer_seen():
    print("\n== 13. 统计口径：seen=读到的行，inserted=新行 ==")
    conn = new_conn("stats")
    src = FakeSource(sessions=[session(probe=2)])
    src.add(GROUP, local_id=1, sort_seq=1700000000000, server_id=13001,
            text="有 server_id 的消息")
    # 无 server_id：正文和时间都拉开，避免命中 §4.3.3 的 ±1s 软匹配
    src.add(GROUP, local_id=2, sort_seq=1700000009000, text="没有 server_id 的消息")
    stats = sync.cold_start(conn, ACCT, None, source=src, page_size=10)
    ok(stats["seen"] == 2, "seen 是源端读到的行数")
    ok(stats["inserted"] == 2, "无 server_id 的行靠内容哈希也有身份")
    uid = conn.execute("SELECT message_uid FROM messages WHERE server_id=''"
                       ).fetchone()[0]
    ok(uid.startswith("h:"), "无 server_id -> h: 哈希身份（%s）" % uid[:6])
    ok("uids" not in stats, "统计里不塞大对象")
    ok(stats["sources"] == 2, "来源行 2")
    conn.close()


# ---------------------------------------------------------------- 14. 整页写冲突
def test_page_write_fallback():
    print("\n== 14. 整页写冲突 -> 回滚半截 + 逐行隔离 ==")
    conn = new_conn("pagefallback")
    src = FakeSource(sessions=[session(probe=3, sort_ts=1700000002000)])
    for index in range(3):
        src.add(GROUP, local_id=index + 1, sort_seq=1700000000000 + index * 1000,
                server_id=14000 + index, text="第%d条" % index)
    orig = sync.writer.upsert_messages
    calls = {"page": 0, "row": 0}

    def flaky(conn_, group_id, messages, account_id, **kwargs):
        rows = list(messages)
        if len(rows) > 1:
            calls["page"] += 1
            orig(conn_, group_id, rows[:1], account_id, **kwargs)   # 先写半截
            raise sqlite3.IntegrityError("模拟整页写冲突")
        calls["row"] += 1
        if rows[0].get("serverId") == "14001":
            raise sqlite3.IntegrityError("模拟这一行永远写不进去")
        return orig(conn_, group_id, rows, account_id, **kwargs)

    sync.writer.upsert_messages = flaky
    try:
        stats = sync.cold_start(conn, ACCT, None, source=src, page_size=10)
    finally:
        sync.writer.upsert_messages = orig

    ok(calls["page"] == 1 and calls["row"] == 3,
       "整页失败后退化为逐行重试（page=%d row=%d）"
       % (calls["page"], calls["row"]))
    ok(stats["per_group"][0]["ok"] is True, "整页冲突不导致群失败")
    ok(count_messages(conn, GROUP) == 2, "好行 2 条落库，坏行被隔离")
    ok(stats["skipped"] == 1, "坏行计入 skipped（实得 %d）" % stats["skipped"])
    ok(stats["skipped_reasons"].get("write_error") == 1, "write_error 计数")
    ok(count_sources(conn) == 2, "来源行也是 2（半截写入被回滚，没有孤儿）")
    gaps = cursors.list_gaps(conn, account_id=ACCT, group_id=GROUP,
                             reason="read_failed")
    ok(len(gaps) == 1, "写失败的行记 read_failed 缺口")
    conn.close()


# ---------------------------------------------------------------- 主流程
def run_all():
    global ROOT
    with tempfile.TemporaryDirectory(prefix="pool-sync-tests-",
                                     ignore_cleanup_errors=True) as tmp:
        ROOT = tmp
        try:
            _run_cases()
        finally:
            # Windows 上没关的连接会锁住临时文件（清理失败会盖掉真正的报错）
            for conn in CONNS:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
            CONNS.clear()


def _run_cases():
    test_message_from_raw()
    test_helpers()
    test_cold_start()
    test_cold_start_pages_and_keyset()
    test_page_budget_resume()
    test_incremental()
    test_incremental_after_backfill_incomplete()
    test_single_row_failure()
    test_group_failure_rollback()
    test_zstd_end_to_end()
    test_two_accounts()
    test_sync_group_api()
    test_stats_and_writer_seen()
    test_page_write_fallback()


def main():
    try:
        run_all()
    except Exception:              # noqa: BLE001
        traceback.print_exc()
        print("[FAIL] 测试进程异常（见上方 traceback）")
        return 1
    print("")
    if SKIPS:
        print("[SKIP] %d 项跳过：" % len(SKIPS))
        for item in SKIPS:
            print("       - " + item)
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
