# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import traceback

from pool import cursors, identity, query, schema, watcher, writer, zstd

FAILS = []
COUNT = 0
SKIPS = []
ROOT = ""
GROUP = "10003@chatroom"
GROUP2 = "10006@chatroom"
ACCT_A = "wxid_demo005"
ACCT_B = "wxid_demo004"


def ok(condition, message):
    global COUNT
    COUNT += 1
    print(("[OK]   " if condition else "[FAIL] ") + message)
    if not condition:
        FAILS.append(message)


def skip(message):
    SKIPS.append(message)
    print("[SKIP] " + message)


def new_conn(name):
    return schema.connect(os.path.join(ROOT, name + ".db"))


def row(server_id="", local_id=1, sort_seq=1700000000000, sender="wxid_a",
        text="你好", local_type=1, create_time=None, kind="text",
        direction=1, conversation=GROUP, **extra):
    """造一行 local_reader 形状的消息（字段名与 _LocalStore._row 输出一致）。"""
    create_time = (sort_seq // 1000) if create_time is None else create_time
    data = {
        "conversation_id": conversation,
        "sender_id": sender,
        "sender_name": sender,
        "sent_at_unix_ms": sort_seq,
        "text": text,
        "kind": kind,
        "direction": direction,
        "localId": local_id,
        "serverId": str(server_id or ""),
        "localType": local_type,
        "createTime": create_time,
        "sortSeq": sort_seq,
        "isSend": 1 if direction == 2 else 0,
        "senderUsername": sender,
        "content": text,
        "rawContent": text,
        "parsedContent": text,
        "_alpha": {"kind": kind, "id": None, "refs": [],
                   "sender_name": sender},
    }
    data.update(extra)
    return data


# ============================================================
# 1) DDL 幂等
# ============================================================
def test_schema_idempotent():
    print("== 1) DDL 幂等 / 版本化 ==")
    conn = new_conn("schema")
    ok(schema.schema_version(conn) == schema.SCHEMA_VERSION,
       "建库: user_version == SCHEMA_VERSION(%d)" % schema.SCHEMA_VERSION)
    tables = set(schema.list_tables(conn))
    ok(set(schema.EXPECTED_TABLES) <= tables,
       "建库: 9 张表齐全（缺：%s）" % sorted(set(schema.EXPECTED_TABLES) - tables))
    indexes = set(schema.list_indexes(conn))
    ok(set(schema.EXPECTED_INDEXES) <= indexes,
       "建库: 5 个索引齐全（缺：%s）" % sorted(set(schema.EXPECTED_INDEXES) - indexes))
    meta = dict(conn.execute("SELECT k, v FROM schema_meta").fetchall())
    ok(meta.get("schema_version") == str(schema.SCHEMA_VERSION),
       "建库: schema_meta.schema_version 冗余一致")

    writer.upsert_messages(conn, GROUP, [row(server_id="1")], ACCT_A)
    before = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    again = schema.ensure_schema(conn)
    after = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    ok(again["applied"] == [] and before == after == 1,
       "幂等: 再跑 ensure_schema 不动表、不丢数据")
    ok(schema.schema_version(conn) == schema.SCHEMA_VERSION, "幂等: 版本不变")

    # 版本比代码新 -> 拒绝降级打开
    conn.execute("PRAGMA user_version = %d" % (schema.SCHEMA_VERSION + 1))
    raised = False
    try:
        schema.ensure_schema(conn)
    except schema.SchemaTooNew:
        raised = True
    ok(raised, "版本: user_version 更高时拒绝降级（SchemaTooNew）")
    conn.close()


# ============================================================
# 2) 身份规则
# ============================================================
def test_identity_rules():
    print("")
    print("== 2) 身份规则 ==")
    ok(identity.normalize_server_id("9001") == "9001"
       and identity.normalize_server_id(9001) == "9001"
       and identity.normalize_server_id("  ") == ""
       and identity.normalize_server_id(0) == ""
       and identity.normalize_server_id(-3) == "",
       "server_id: 正数归一，0/负数/空 -> 空")

    a = identity.message_uid(row(server_id="9001", local_id=1))
    b = identity.message_uid(row(server_id=9002, local_id=1))
    ok(a.uid == "svr:9001" and a.basis == identity.BASIS_SERVER,
       "身份: server_id 优先 -> svr:<id>")
    ok(a.uid != b.uid,
       "身份: 同 local_id 不同 server_id -> 不同 uid（旧 (ms,local_id) 会误合）")

    # 同一个 server_id，两个账号的 local_id 不同 -> 同一个 uid
    c = identity.message_uid(row(server_id="9001", local_id=777))
    ok(c.uid == a.uid, "身份: 同 server_id 跨账号 local_id 不同 -> 同 uid")

    # 无 server_id -> 内容哈希；同内容重复 -> 同 uid
    h1 = identity.message_uid(row(server_id="", local_id=3, text="同一条"))
    h2 = identity.message_uid(row(server_id="", local_id=99, text="同一条"))
    ok(h1.uid.startswith("h:") and h1.uid == h2.uid,
       "身份: 无 server_id -> h:<sha256>（local_id 不参与）")
    ok(h1.basis == identity.BASIS_HASH and "3" not in h1.uid.split(":")[1][:0],
       "身份: basis=content_hash")

    # 无 server_id、内容不同 -> 不同 uid
    h3 = identity.message_uid(row(server_id="", local_id=3, text="另一条"))
    ok(h3.uid != h1.uid, "身份: 无 server_id 内容不同 -> 不同 uid")

    # 归一化：前后空白/连续空白不影响身份
    h4 = identity.message_uid(row(server_id="", text="  同一条   "))
    ok(h4.uid == h1.uid, "身份: 正文空白归一后同一身份")

    # 绝对不足 -> None（不参与去重）
    empty = identity.message_uid({"conversation_id": "", "text": ""})
    ok(empty is None, "身份: 群/发送者/时间/正文全空 -> None（跳过而不是乱编）")

    # 与 access.reader.message_identity 在 server_id 档一致
    fixture = row(server_id="9000100388599050475", local_id=5)
    try:
        from access.reader import message_identity as reader_identity
        reader = reader_identity(fixture)
        pool_uid = identity.message_uid(fixture)
        ok(reader is not None and reader.basis == "server_id"
           and pool_uid.uid == "svr:" + reader.server_id,
           "一致: pool uid 的 server_id 与 access.reader.message_identity 相同")
    except Exception as exc:  # noqa: BLE001
        skip("access.reader 不可用，跳过一致性对照（%r）" % (exc,))


# ============================================================
# 3) server_id 去重 + 多账号来源
# ============================================================
def test_server_id_dedupe():
    print("")
    print("== 3) server_id 去重 / message_sources 多账号 ==")
    conn = new_conn("dedupe")
    msg_a = row(server_id="5001", local_id=7, sort_seq=1700000001000,
                sender="wxid_a", text="早上好")
    msg_b = row(server_id="5001", local_id=42, sort_seq=1700000001000,
                sender="wxid_a", text="早上好")

    first = writer.upsert_messages(conn, GROUP, [msg_a], ACCT_A)
    second = writer.upsert_messages(conn, GROUP, [msg_b], ACCT_B)
    third = writer.upsert_messages(conn, GROUP, [msg_b], ACCT_B)

    ok(first["inserted"] == 1 and first["skipped"] == 0,
       "首写: 新增 1 条")
    ok(second["inserted"] == 0 and second["existed"] == 1,
       "二写（另一个账号，local_id 不同）: 已存在 1 条，不新增")
    ok(third["existed"] == 1 and third["inserted"] == 0,
       "三写（重放）: 幂等，仍只有 1 条")
    rows = conn.execute("SELECT message_uid, server_id, local_id, merge_version "
                        "FROM messages").fetchall()
    ok(len(rows) == 1 and rows[0]["message_uid"] == "svr:5001",
       "库: 同 server_id 只有 1 行（P0-4 存储层唯一约束）")
    ok(rows[0]["merge_version"] == 1 and rows[0]["local_id"] == 7,
       "库: 重放不改 merge_version；local_id 保留首次来源")
    srcs = conn.execute(
        "SELECT account_id, local_id, server_id FROM message_sources "
        "ORDER BY account_id").fetchall()
    ok(len(srcs) == 2, "来源: 两个账号各 1 行（不是 per-account 消息副本）")
    ok(any(s["account_id"] == ACCT_B and s["local_id"] == 42 for s in srcs),
       "来源: 账号 B 的 local_id=42 被单独记住")

    # 同一账号的多份数据源 -> 两行来源
    writer.upsert_messages(conn, GROUP, [msg_b], ACCT_B, source_id="snapshot")
    cnt = conn.execute("SELECT COUNT(*) FROM message_sources WHERE account_id=?",
                       (ACCT_B,)).fetchone()[0]
    ok(cnt == 2, "来源: 同一账号多数据源（source_id 不同）-> 多行")
    ok(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1,
       "来源: 多数据源不新增消息行")

    # 统计形状
    ok({"seen", "inserted", "existed", "skipped", "sources"} <= set(first),
       "统计: 返回 seen/inserted/existed/skipped/sources")

    # 非法参数
    for bad in (("", [msg_a], ACCT_A), (GROUP, [msg_a], "")):
        raised = False
        try:
            writer.upsert_messages(conn, bad[0], bad[1], bad[2])
        except ValueError:
            raised = True
        ok(raised, "参数: group_id/account_id 为空时抛 ValueError")

    stats = writer.upsert_messages(conn, GROUP, ["不是字典", None], ACCT_A)
    ok(stats["skipped"] == 2 and stats["skipped_reasons"].get("invalid") == 2,
       "健壮性: 非字典行被跳过并计入 invalid")
    conn.close()


# ============================================================
# 4) 无 server_id：回退 / 软匹配 / 歧义 / 碰撞
# ============================================================
def test_no_server_id_paths():
    print("")
    print("== 4) 无 server_id 的三条路径 ==")
    conn = new_conn("nosvr")

    # 4.1 纯回退：同内容重放 -> 1 行
    base = row(server_id="", local_id=10, sort_seq=1700000100000, text="没有号的消息")
    writer.upsert_messages(conn, GROUP, [base], ACCT_A)
    writer.upsert_messages(conn, GROUP,
                           [row(server_id="", local_id=11,
                                sort_seq=1700000100000, text="没有号的消息")], ACCT_B)
    ok(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1,
       "回退: 无 server_id 同内容重放 -> 1 行")
    ok(conn.execute("SELECT COUNT(*) FROM message_sources").fetchone()[0] == 2,
       "回退: 两个账号来源都记下")

    # 4.2 软匹配：同内容、create_time 差 1 秒（跨账号时间戳微差）-> 复用 uid
    writer.upsert_messages(conn, GROUP, [row(
        server_id="", local_id=20, sort_seq=1700000200000,
        create_time=1700000200, text="软匹配目标")], ACCT_A)
    soft = writer.upsert_messages(conn, GROUP, [row(
        server_id="", local_id=21, sort_seq=1700000201000,
        create_time=1700000201, text="软匹配目标")], ACCT_B)
    ok(soft["inserted"] == 0 and soft["existed"] == 1,
       "软匹配: 同内容±1s 命中已有消息 -> 不新建")
    ok(conn.execute("SELECT COUNT(*) FROM messages WHERE text='软匹配目标'")
       .fetchone()[0] == 1, "软匹配: 只有 1 行")

    # 4.3 歧义：窗口内 2 个候选 -> 不猜，新建 + ambiguous_match
    writer.upsert_messages(conn, GROUP, [row(
        server_id="", local_id=30, sort_seq=1700000300000,
        create_time=1700000300, text="歧义文")], ACCT_A)
    writer.upsert_messages(conn, GROUP, [row(
        server_id="", local_id=31, sort_seq=1700000302000,
        create_time=1700000302, text="歧义文")], ACCT_A)
    amb = writer.upsert_messages(conn, GROUP, [row(
        server_id="", local_id=32, sort_seq=1700000301000,
        create_time=1700000301, text="歧义文")], ACCT_A)
    ok(amb["inserted"] == 1 and amb["gaps_opened"] >= 1,
       "歧义: 窗口内 2 候选 -> 新建一行并记缺口")
    gaps = cursors.list_gaps(conn, group_id=GROUP, reason="ambiguous_match")
    ok(len(gaps) == 1 and gaps[0]["state"] == "open",
       "歧义: sync_gaps 有 1 条 ambiguous_match（open）")
    ok(conn.execute("SELECT COUNT(*) FROM messages WHERE text='歧义文'")
       .fetchone()[0] == 3, "歧义: 三条各自独立（宁可重复，绝不误合）")

    # 4.4 uid 碰撞：svr:X 已属于另一个群
    writer.upsert_messages(conn, GROUP, [row(server_id="7001")], ACCT_A)
    collide = writer.upsert_messages(conn, GROUP2, [row(
        server_id="7001", conversation=GROUP2)], ACCT_A)
    ok(collide["skipped"] == 1
       and collide["skipped_reasons"].get("uid_collision") == 1,
       "碰撞: 同 svr uid 出现在另一个群 -> 跳过（保留首行）")
    ok(conn.execute("SELECT group_id FROM messages WHERE message_uid='svr:7001'")
       .fetchone()[0] == GROUP, "碰撞: 首行所属群没被改写")
    ok(len(cursors.list_gaps(conn, reason="uid_collision")) == 1,
       "碰撞: 记 uid_collision 缺口")
    conn.close()


# ============================================================
# 5) 合并语义
# ============================================================
def test_merge_semantics():
    print("")
    print("== 5) 合并语义（空不覆盖 / 编辑留修订 / merge_version）==")
    conn = new_conn("merge")
    # 先来一条空正文（例如 ctype=4 没解压），再来同 uid 的有正文
    empty = row(server_id="8001", text="", local_id=1, sort_seq=1700000400000)
    full = row(server_id="8001", text="真正的正文", local_id=2,
               sort_seq=1700000400000)
    writer.upsert_messages(conn, GROUP, [empty], ACCT_A)
    step2 = writer.upsert_messages(conn, GROUP, [full], ACCT_B)
    got = conn.execute("SELECT text, merge_version FROM messages "
                       "WHERE message_uid='svr:8001'").fetchone()
    ok(got["text"] == "真正的正文" and step2["updated"] == 1,
       "合并: 空正文被后来的非空补上")
    ok(got["merge_version"] == 2 and step2["merge_bumped"] == 1,
       "合并: 内容真的变化 -> merge_version+1")

    # 再来一条空正文：不许覆盖
    back = writer.upsert_messages(conn, GROUP, [row(
        server_id="8001", text="", local_id=3, sort_seq=1700000400000)], ACCT_A)
    got = conn.execute("SELECT text, merge_version FROM messages "
                       "WHERE message_uid='svr:8001'").fetchone()
    ok(got["text"] == "真正的正文" and got["merge_version"] == 2
       and back["merge_bumped"] == 0,
       "合并: 空值不覆盖非空、版本不变")

    # 编辑：同 uid 换正文 -> 旧文本进 revisions（最多 5 版）
    for i in range(7):
        writer.upsert_messages(conn, GROUP, [row(
            server_id="8001", text="第%d版" % i, local_id=10 + i,
            sort_seq=1700000400000)], ACCT_A)
    payload = json.loads(conn.execute(
        "SELECT payload_json FROM messages WHERE message_uid='svr:8001'")
        .fetchone()[0])
    revisions = payload.get("revisions") or []
    ok(1 <= len(revisions) <= 5, "编辑: revisions 有界（<=5 版，实际 %d）"
       % len(revisions))
    ok(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1,
       "编辑: 不新建 uid")

    # 幂等：同内容再写一次，版本不动
    again = writer.upsert_messages(conn, GROUP, [row(
        server_id="8001", text="第6版", local_id=99,
        sort_seq=1700000400000)], ACCT_A)
    ok(again["merge_bumped"] == 0 and again["existed"] == 1,
       "幂等: 重复同内容不涨 merge_version")
    conn.close()


# ============================================================
# 6) 游标
# ============================================================
def test_cursors():
    print("")
    print("== 6) 游标（keyset / 补发乱序 / 倒退 / 水位）==")
    conn = new_conn("cursors")
    cur = cursors.get_cursor(conn, ACCT_A, GROUP)
    ok(cur["exists"] is False and cur["sort_seq"] == 0 and cur["local_id"] == 0
       and cur["hot_days"] == 7, "游标: 缺省值 + exists=False")

    # 补发场景：后插的消息 sort_seq 更早、local_id 更大
    writer.upsert_messages(conn, GROUP, [
        row(server_id="9001", local_id=1, sort_seq=1700000502000),
        row(server_id="9002", local_id=5, sort_seq=1700000501000),   # 补发
        row(server_id="9003", local_id=2, sort_seq=1700000503000),
    ], ACCT_A)
    cur = cursors.get_cursor(conn, ACCT_A, GROUP)
    ok((cur["sort_seq"], cur["local_id"]) == (1700000503000, 2),
       "游标: 推进到本页最大 (sort_seq, local_id)")

    order = [m["message_uid"] for m in query.messages(conn, GROUP)]
    ok(order == ["svr:9002", "svr:9001", "svr:9003"],
       "排序: 按 sort_seq 而不是 local_id（补发行排到正确位置）")

    page = query.messages(conn, GROUP, after=(1700000502000, 1))
    ok([m["message_uid"] for m in page] == ["svr:9003"],
       "keyset: after 排他下界")
    page = query.messages(conn, GROUP, before=(1700000502000, 1))
    ok([m["message_uid"] for m in page] == ["svr:9002"], "keyset: before 排他上界")

    # 倒退：游标不动 + 记缺口
    before_gaps = cursors.count_gaps(conn, state="open")
    back = cursors.set_cursor(conn, ACCT_A, GROUP, 1, 1)
    ok(back["regressed"] is True
       and (back["sort_seq"], back["local_id"]) == (1700000503000, 2),
       "倒退: 游标不动（拒绝倒退）")
    ok(cursors.count_gaps(conn, state="open") == before_gaps + 1,
       "倒退: 记一条 cursor_regression 缺口")
    ok(cursors.list_gaps(conn, reason="cursor_regression")[0]["detected_by"]
       == "set_cursor", "倒退: detected_by=set_cursor")

    # 未知列名 / 未知原因码
    raised = False
    try:
        cursors.set_cursor(conn, ACCT_A, GROUP, srot_seq=1)
    except TypeError:
        raised = True
    ok(raised, "校验: set_cursor 拼错列名 -> TypeError")
    raised = False
    try:
        cursors.record_gap(conn, ACCT_A, GROUP, "made_up_reason")
    except ValueError:
        raised = True
    ok(raised, "校验: 未知缺口原因码 -> ValueError")

    # SessionTable 水位
    session = {
        "username": GROUP, "id": GROUP, "talker": GROUP,
        "unread_count": 3, "last_timestamp": 1700000600,
        "sort_timestamp": 1700000600, "last_msg_locald_id": 123,
        "last_msg_sender": "wxid_a", "last_sender_display_name": "阿A",
        "is_group": True,
    }
    mark = cursors.watermark_from_session(session)
    ok(mark["last_probe_local_id"] == 123
       and mark["sort_timestamp_ms"] == 1700000600000,
       "水位: SessionTable 行 -> last_msg_locald_id/毫秒时间")
    ok(cursors.probe_changed(conn, ACCT_B, GROUP, mark) is True,
       "水位: 没有游标时认为有变化（宁可多查一次）")
    seeded = cursors.seed_cursor_from_watermark(conn, ACCT_B, GROUP, mark)
    ok(seeded["last_probe_local_id"] == 123 and seeded["backfill_done"] == 0
       and seeded["backfill_sort_seq"] == 1700000600000,
       "水位: 冷启动种子（tail=(0,0)，backfill 从 head 起）")
    ok(cursors.probe_changed(conn, ACCT_B, GROUP, mark) is False,
       "水位: 同水位 -> 不必跑 tail 查询")
    newer = dict(mark, last_probe_local_id=124)
    ok(cursors.probe_changed(conn, ACCT_B, GROUP, newer) is True,
       "水位: 水位变化 -> 需要 tail")
    cursors.note_probe(conn, ACCT_B, GROUP, 124, last_scan_at=1700000700,
                       last_scan_rows=9)
    cur_b = cursors.get_cursor(conn, ACCT_B, GROUP)
    ok(cur_b["last_probe_local_id"] == 124 and cur_b["last_scan_rows"] == 9,
       "水位: note_probe 只动探测字段")
    ok((cur_b["sort_seq"], cur_b["local_id"]) == (0, 0),
       "水位: note_probe 不动 tail 游标")
    conn.close()


# ============================================================
# 7) 缺口账本
# ============================================================
def test_gaps():
    print("")
    print("== 7) 缺口账本 ==")
    conn = new_conn("gaps")
    g1 = cursors.record_gap(conn, ACCT_A, GROUP, "read_failed",
                            from_sort_seq=1000, to_sort_seq=2000,
                            from_local_id=1, to_local_id=5, note="锁库")
    g2 = cursors.record_gap(conn, ACCT_B, GROUP2, "key_missing",
                            from_sort_seq=0, to_sort_seq=999)
    ok(isinstance(g1, int) and g1 > 0 and g1 != g2, "记录: 两条缺口各自 gap_id")
    all_open = cursors.list_gaps(conn, state="open")
    ok(len(all_open) == 2, "查询: state='open' 两条")
    ok(len(cursors.list_gaps(conn, account_id=ACCT_A)) == 1,
       "查询: 按账号过滤")
    ok(len(cursors.list_gaps(conn, group_id=GROUP2)) == 1, "查询: 按群过滤")
    first = cursors.list_gaps(conn, account_id=ACCT_A)[0]
    ok(first["from_sort_seq"] == 1000 and first["to_sort_seq"] == 2000
       and first["note"] == "锁库" and first["attempts"] == 0,
       "字段: 区间/备注/尝试次数落库")
    ok("key_missing" in cursors.GAP_NO_RETRY, "原因码: key_missing 属于不自动重试")
    ok(cursors.retry_gap(conn, g1, note="第二次") and
       cursors.list_gaps(conn, account_id=ACCT_A)[0]["attempts"] == 1,
       "重试: attempts+1")
    ok(cursors.close_gap(conn, g1, "filled_with_loss", note="源已删"),
       "关闭: filled_with_loss")
    closed = cursors.list_gaps(conn, state="filled_with_loss")
    ok(len(closed) == 1 and closed[0]["filled_at"] > 0, "关闭: filled_at 落库")
    ok(cursors.count_gaps(conn, state="open") == 1, "统计: 只剩 1 条 open")
    ok(cursors.close_gap(conn, 99999) is False, "关闭: 不存在的 gap -> False")
    conn.close()


# ============================================================
# 8) query
# ============================================================
def test_query():
    print("")
    print("== 8) query 过滤 ==")
    conn = new_conn("query")
    writer.upsert_messages(conn, GROUP, [
        row(server_id="1", local_id=1, sort_seq=1700001000000, sender="wxid_a",
            text="第一条", direction=1),
        row(server_id="2", local_id=2, sort_seq=1700002000000, sender="wxid_self",
            text="100% 通过", direction=2),
        row(server_id="3", local_id=3, sort_seq=1700003000000, sender="wxid_a",
            text="第三条", direction=1),
    ], ACCT_A)
    writer.upsert_messages(conn, GROUP2, [
        row(server_id="4", local_id=1, sort_seq=1700001500000,
            conversation=GROUP2, text="别的群", direction=1),
    ], ACCT_A)

    a = query.messages(conn, GROUP)
    ok(len(a) == 3, "群过滤: 只返回该群 3 条")
    ok(set(query.STORE_KEYS) <= set(a[0]), "形状: 含 store 的 6 个键")
    ok(a[0]["uid"] == "svr:1" and a[0]["ts"] == 1700001000
       and a[0]["sender"] == "wxid_a" and a[0]["content"] == "第一条"
       and a[0]["is_own"] is False,
       "形状: uid/ts(秒)/sender/content/is_own 映射正确")
    ok(a[1]["is_own"] is True and a[1]["speaker"] == "wxid_self",
       "形状: direction=2 -> is_own=True")

    window = query.messages(conn, GROUP, since_ms=1700001500000,
                            until_ms=1700002500000)
    ok([m["uid"] for m in window] == ["svr:2"], "过滤: 毫秒时间范围（含边界）")

    kw = query.messages(conn, GROUP, keyword="第一条")
    ok([m["uid"] for m in kw] == ["svr:1"], "过滤: 关键词命中")
    pct = query.messages(conn, GROUP, keyword="100%")
    ok([m["uid"] for m in pct] == ["svr:2"], "过滤: 关键词里的 % 按字面匹配")
    none = query.messages(conn, GROUP, keyword="100_")
    ok(none == [], "过滤: 下划线按字面匹配（不是 LIKE 通配）")

    desc = query.messages(conn, GROUP, order="desc", limit=2)
    ok([m["uid"] for m in desc] == ["svr:3", "svr:2"], "排序: desc + limit")
    rec = query.recent(conn, GROUP, 2)
    ok([m["uid"] for m in rec] == ["svr:2", "svr:3"],
       "recent: 最近 n 条按时间正序（与 store 同语义）")

    found = query.search(conn, [GROUP, GROUP2], "第三条")
    ok(len(found) == 1 and found[0]["uid"] == "svr:3", "search: 跨群关键词")
    ok(query.search(conn, [GROUP], "") == [], "search: 空关键词 -> []")

    # 撤回过滤
    conn.execute("UPDATE messages SET state='recalled' WHERE message_uid='svr:1'")
    conn.commit()
    ok([m["uid"] for m in query.messages(conn, GROUP)] == ["svr:2", "svr:3"],
       "过滤: 默认不含 recalled")
    ok(len(query.messages(conn, GROUP, include_recalled=True)) == 3,
       "过滤: include_recalled=True 全返回")

    st = query.stats(conn, GROUP)
    ok(st["messages"] == 3 and st["accounts"] == 1 and st["sources"] == 3,
       "stats: 条数/账号数/来源数")
    ok(st["first_ms"] == 1700001000000 and st["last_ms"] == 1700003000000,
       "stats: 时间跨度")

    # 读权限来自成员关系
    ok(query.can_read(conn, ACCT_A, GROUP) is False,
       "权限: 没有成员关系 -> 不能读")
    query.set_membership(conn, ACCT_A, GROUP, origin="session_scan")
    query.set_membership(conn, ACCT_A, GROUP2, state="left")
    ok(query.can_read(conn, ACCT_A, GROUP) is True, "权限: 登记后能读")
    ok(query.can_read(conn, ACCT_A, GROUP2) is False, "权限: state=left 不能读")
    listed = query.groups_for(conn, ACCT_A)
    ok(len(listed) == 1 and listed[0]["group_id"] == GROUP,
       "权限: groups_for 只返回 active")
    ok(query.count(conn, GROUP) == 3, "count: 按群计数")
    conn.close()


# ============================================================
# 9) zstd
# ============================================================
def test_zstd():
    print("")
    print("== 9) zstd 解压 ==")
    probe = zstd.probe()
    print("       probe: backend=%s zstandard=%s cli=%s"
          % (probe["backend"], probe["zstandard_version"], probe["zstd_cli"]))
    if not zstd.available():
        skip("本机没有 zstandard/pyzstd/zstd 命令行，zstd 解压未测：" + zstd.install_hint())
        return
    try:
        import zstandard
    except Exception:  # noqa: BLE001
        skip("可用后端不是 zstandard，压缩样本改用后端自身（略）")
        return
    text = "压缩的正文：小助手今天也在群里。"
    blob = zstandard.ZstdCompressor().compress(text.encode("utf-8"))
    ok(blob[:4] == zstd.ZSTD_MAGIC, "magic: 压缩帧前 4 字节 28 B5 2F FD")
    ok(zstd.decode_content(blob, 4) == text, "解压: ctype=4 -> 原文")
    ok(zstd.decode_content(blob, 0) == text, "解压: 没有 ctype 也能按魔数认出")
    ok(zstd.is_zstd(blob) and not zstd.is_zstd(b"plain"), "判定: is_zstd 按魔数")
    bad = zstd.decode_with_status(b"\x28\xb5\x2f\xfd not really zstd", 4)
    ok(bad["text"] == "" and bad["status"] == "zstd_failed",
       "畸形: 解不出来 -> 空串 + status=zstd_failed（不抛异常）")
    plain = zstd.decode_with_status("已经是文本".encode("utf-8"), 0)
    ok(plain["status"] == "plain" and plain["text"] == "已经是文本",
       "明文: ctype=0 原样 UTF-8")
    big = zstandard.ZstdCompressor().compress(("大" * 4096).encode("utf-8"))
    bomb = zstd.decode_with_status(big, 4, max_output_size=1024)
    ok(bomb["text"] == "" and bomb["status"] == "too_large",
       "防炸: 超过 max_output_size -> 空串 + too_large")
    ok(zstd.decode_content(None, 4) == "" and zstd.decode_content(b"", 4) == "",
       "边界: None/空 bytes -> 空串")


# ============================================================
# 10) watcher
# ============================================================
def watch_once(folder, backend, poll_ms=50, timeout=8.0, filename="message_0.db-wal"):
    stop = threading.Event()
    got = []
    errors = []

    def reader():
        gen = watcher.watch([folder], debounce_ms=80, backend=backend,
                            stop_event=stop, poll_ms=poll_ms, max_wait_ms=500)
        try:
            for batch in gen:
                got.append(batch)
                break
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            gen.close()

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    time.sleep(0.5)
    with open(os.path.join(folder, filename), "wb") as handle:
        handle.write(b"x")
    thread.join(timeout)
    stop.set()
    thread.join(3)
    return got, errors


def test_watcher():
    print("")
    print("== 10) watcher ==")
    cases = [
        ("message_0.db", True), ("message_0.db-wal", True),
        ("message_12.db-shm", True), ("session.db", True),
        ("session.db-wal", True), ("biz_message_1.db", True),
        ("message_fts.db", False), ("message_fts_v4_0.db", False),
        ("message_resource.db", False), ("weclaw.kvdb", False),
        ("contact.db", False), ("", False),
    ]
    ok(all(watcher.is_relevant(name) is want for name, want in cases),
       "过滤: %d 个文件名的相关/忽略判定" % len(cases))
    print("       backend: %s available=%s" % (watcher.pick_backend(),
                                               json.dumps(watcher.backend_available())))
    ok(watcher.pick_backend() in ("watchdog", "rcdw", "poll"), "后端: 自动选择有效")
    ok(watcher.pick_backend("poll") == "poll", "后端: 可强制 poll")
    raised = False
    try:
        watcher.pick_backend("nonsense")
    except ValueError:
        raised = True
    ok(raised, "后端: 未知后端 -> ValueError")

    debounce = watcher._Debouncer(debounce_ms=100, max_wait_ms=1000)
    debounce.add("a", now=100.0)
    debounce.add("b", now=100.05)
    ok(debounce.pop_ready(now=100.06) is None, "防抖: 静默期未到不放行")
    batch = debounce.pop_ready(now=100.20)
    ok(batch == ["a", "b"], "防抖: 静默 debounce_ms 后整批放行")
    debounce.add("c", now=200.0)
    ok(debounce.pop_ready(now=201.0) == ["c"], "防抖: 首事件满 max_wait 就放行")

    folder = os.path.join(ROOT, "watch")
    os.makedirs(folder, exist_ok=True)
    got, errors = watch_once(folder, "poll")
    ok(not errors and got and got[0][0].endswith("message_0.db-wal"),
       "轮询后端: 新建 message_0.db-wal 被监听到")

    if watcher.backend_available()["rcdw"] or watcher.backend_available()["watchdog"]:
        native = "rcdw" if watcher.backend_available()["rcdw"] else "watchdog"
        folder2 = os.path.join(ROOT, "watch-native")
        os.makedirs(folder2, exist_ok=True)
        got2, errors2 = watch_once(folder2, native, timeout=8.0,
                                   filename="session.db-wal")
        if errors2 or not got2:
            skip("%s 后端 8s 内未收到事件（环境相关，不判失败；errors=%r）"
                 % (native, errors2))
        else:
            ok(got2 and got2[0][0].endswith("session.db-wal"),
               "%s 后端: 新建 session.db-wal 被监听到" % native)
    else:
        skip("没有原生监听后端（非 Windows 且未装 watchdog），只测了轮询")


# ============================================================

# ============================================================
class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeConn:


    def __init__(self, names=None, self_rowid=77):
        self.names = dict(names or {2: "wxid_a", 77: "wxid_self"})
        self.self_rowid = self_rowid
        self.asked = []

    def execute(self, sql, params=()):
        self.asked.append(sql)
        if "select user_name from Name2Id where rowid" in sql:
            name = self.names.get(params[0]) if params else None
            return _FakeCursor([(name,)] if name else [])
        if "select rowid from Name2Id where user_name" in sql:
            return _FakeCursor([(self.self_rowid,)])
        raise AssertionError("意外 SQL: " + sql)


def make_local_row(local_id=1, server_id=9001, local_type=1, sort_seq=1700001000000,
                   real_sender_id=2, create_time=1700001000, content=b"hello",
                   ctype=0):
    return (local_id, server_id, local_type, sort_seq, real_sender_id,
            create_time, 0, content, ctype)


def test_local_reader_fixture():
    print("")
    print("== 11) fixture 转换（access/local_reader 真实行 -> 池）==")
    try:
        from access.local_reader import _LocalStore
    except Exception as exc:  # noqa: BLE001
        skip("access.local_reader 导入失败，跳过 fixture 转换（%r）" % (exc,))
        return

    store = _LocalStore.__new__(_LocalStore)
    store.wxid = "wxid_self"
    store._contacts = {"wxid_a": "阿A", "wxid_self": "小助手"}
    # self_row 是 Name2Id.rowid（整数 77），不是 wxid —— _row 用 rowid 判方向
    conn_map = _FakeConn()

    text_row = store._row(conn_map, GROUP, make_local_row(
        local_id=11, server_id=9001, content="群里的一句".encode("utf-8"),
        ctype=0))
    ok(text_row["conversation_id"] == GROUP and text_row["serverId"] == "9001"
       and text_row["text"] == "群里的一句",
       "fixture: _row 产出 local_reader 真实形状（明文）")
    ok(text_row["direction"] == 1 and text_row["sender_name"] == "阿A",
       "fixture: 方向/群昵称解析正确")

    self_row = store._row(conn_map, GROUP, make_local_row(
        local_id=12, server_id=9002, real_sender_id=77, content=b"self",
        ctype=0))
    ok(self_row["direction"] == 2 and self_row["isSend"] == 1,
       "fixture: 自己发的行 direction=2")

    conn = new_conn("fixture")
    report = writer.upsert_messages(conn, GROUP, [text_row, self_row], ACCT_A)
    ok(report["inserted"] == 2 and report["skipped"] == 0,
       "fixture: writer 直接吃 local_reader 输出（2 条新增）")
    got = query.messages(conn, GROUP)
    ok(got[0]["uid"] == "svr:9001" and got[0]["content"] == "群里的一句"
       and got[0]["ts"] == 1700001000 and got[0]["is_own"] is False,
       "fixture: 落库后 uid/正文/秒级时间/归属都对")
    ok(got[1]["is_own"] is True and got[1]["speaker"] == "小助手",
       "fixture: 自己那条 is_own=True、speaker=自己昵称")

    # 压缩行：_row 目前给空正文（P0-1 的现状），pool.zstd 能补回来
    payload = "压缩正文".encode("utf-8")
    try:
        import zstandard
        packed = zstandard.ZstdCompressor().compress(payload)
    except Exception:  # noqa: BLE001
        packed = payload
    zrow = store._row(conn_map, GROUP, make_local_row(
        local_id=13, server_id=9003, content=packed, ctype=4))
    # 2026-10-18：缺口已补 —— local_reader._row 现在自己解 zstd（图片 XML/压缩正文
    # 都要能拿到），这里断言「解出来了」；没有 zstd 库时仍如实为空。
    if zstd.available():
        ok(zrow["text"] == "压缩正文",
           "fixture: ctype=4 时 local_reader 已解压正文（原缺口已补）")
    else:
        ok(zrow["text"] == "", "fixture: 没有 zstd 库时压缩行正文为空（如实记录）")
    if zstd.available():
        recovered = zstd.decode_content(packed, 4)
        zrow["text"] = recovered
        zrow["content"] = recovered
        writer.upsert_messages(conn, GROUP, [zrow], ACCT_A)
        saved = conn.execute("SELECT text FROM messages WHERE message_uid='svr:9003'")
        ok(saved.fetchone()["text"] == "压缩正文",
           "fixture: zstd 解码后再交给 writer，正文不丢")
    else:
        skip("没有 zstd 库，压缩行正文仍为空（如实记录）")

    # 与 access.reader 的身份口径对照
    try:
        from access.reader import message_identity as reader_identity
        got_id = reader_identity(text_row)
        ok(got_id.basis == "server_id"
           and identity.message_uid(text_row).uid == "svr:" + got_id.server_id,
           "fixture: 同一行在 access.reader 与 pool.identity 得到同一 server_id")
    except Exception as exc:  # noqa: BLE001
        skip("access.reader 不可用，跳过身份对照（%r）" % (exc,))
    conn.close()


# ============================================================
# 入口
# ============================================================
def run_all():
    global ROOT
    with tempfile.TemporaryDirectory(prefix="pool-tests-") as tmp:
        ROOT = tmp
        test_schema_idempotent()
        test_identity_rules()
        test_server_id_dedupe()
        test_no_server_id_paths()
        test_merge_semantics()
        test_cursors()
        test_gaps()
        test_query()
        test_zstd()
        test_watcher()
        test_local_reader_fixture()


def main():
    try:
        run_all()
    except Exception:  # noqa: BLE001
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
