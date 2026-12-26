# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import traceback
from pathlib import Path

from pool import query, schema, sync, writer

FAILS = []
COUNT = 0
ROOT = ""
CONNS = []

G1 = "10003@chatroom"
G2 = "10006@chatroom"
A = "wxid_a_0001"
B = "wxid_b_0002"


def ok(condition, message):
    global COUNT
    COUNT += 1
    print(("[OK]   " if condition else "[FAIL] ") + message)
    if not condition:
        FAILS.append(message)


def new_conn(name):
    conn = schema.connect(os.path.join(ROOT, name + ".db"))
    CONNS.append(conn)
    return conn


# ---------------------------------------------------------------- fixture
def raw(local_id, sort_seq, *, server_id="", sender="wxid_s", text="你好",
        direction=1, kind="text", content=None):
    return {
        "local_id": local_id,
        "sort_seq": sort_seq,
        "server_id": str(server_id or ""),
        "create_time": sort_seq // 1000,
        "local_type": 1,
        "status": 3,
        "sender_id": sender,
        "sender_name": sender,
        "direction": direction,
        "kind": kind,
        "content": (text.encode("utf-8") if content is None else content),
        "ctype": 0,
    }


def session(group_id=G1, probe=0, sort_ts=0, name="测试群", is_group=True):
    return {"id": group_id, "talker": group_id, "username": group_id,
            "name": name, "display_name": name, "is_group": is_group,
            "kind": 2 if is_group else 1,
            "last_msg_locald_id": probe, "sort_timestamp": sort_ts,
            "last_timestamp": sort_ts}


class FakeSource:
    """最小行源：sessions / iter_raw / group_members。"""

    def __init__(self, sessions=None):
        self.rows = {}
        self.roster = {}
        self._sessions = list(sessions or [])
        self.calls = []
        self.fail_groups = {}
        self.closed = False

    def add(self, group_id, row):
        self.rows.setdefault(group_id, []).append(row)

    def sessions(self):
        return list(self._sessions)

    def group_members(self, group_id):
        return list(self.roster.get(group_id, []))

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
        return iter(page[:max(1, int(limit))])

    def close(self):
        self.closed = True


# ---------------------------------------------------------------- 1 schema v2
def test_schema_v2_migration():
    print("\n1) schema v2 迁移（v1 -> v2）")
    path = os.path.join(ROOT, "v1.db")
    conn = sqlite3.connect(path)
    for sql in schema._V1:
        conn.execute(sql)
    conn.execute("PRAGMA user_version = 1")
    conn.execute("INSERT INTO schema_meta(k,v) VALUES('schema_version','1')")
    conn.execute("INSERT INTO groups(group_id, first_seen_at, updated_at) "
                 "VALUES(?,1,1)", (G1,))
    conn.execute("INSERT INTO messages(message_uid, group_id, server_id, sort_seq, "
                 "local_id, sent_at_ms, account_first_seen, first_seen_at, updated_at) "
                 "VALUES('svr:1',?, '1', 1000, 1, 1000, 'old', 1, 1)", (G1,))
    conn.commit()
    info = schema.ensure_schema(conn)
    ok(info["applied"] == [2], "v1 -> v2 只跑一次迁移（applied=%s）" % info["applied"])
    ok(schema.schema_version(conn) == 2, "user_version = 2")
    ok("group_members" in schema.list_tables(conn), "group_members 表已建")
    ok("idx_members_group" in schema.list_indexes(conn), "idx_members_group 已建")
    ok(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1,
       "迁移不丢旧消息")
    info2 = schema.ensure_schema(conn)
    ok(info2["applied"] == [], "重复 ensure 不再迁移（幂等）")
    conn.close()


# ---------------------------------------------------------------- 2 账号隔离
def test_account_read_isolation():
    print("\n2) 账号读隔离（message_sources.account_id）")
    conn = new_conn("isolation")
    writer.upsert_messages(conn, G1, [raw(1, 1000, server_id="s1", text="A 的消息")], A)
    writer.upsert_messages(conn, G1, [raw(2, 2000, server_id="s2", text="B 的消息")], B)
    shared = raw(3, 3000, server_id="s3", text="两个号都看到")
    writer.upsert_messages(conn, G1, [shared], A)
    writer.upsert_messages(conn, G1, [shared], B)

    ok(query.count(conn, G1) == 3, "不过滤账号 = 3 条（旧行为）")
    ok(query.count(conn, G1, account_id=A) == 2, "A 看到 2 条（A1 + 共享）")
    ok(query.count(conn, G1, account_id=B) == 2, "B 看到 2 条（B1 + 共享）")
    texts_a = [m["content"] for m in query.recent(conn, G1, 10, account_id=[A])]
    ok(texts_a == ["A 的消息", "两个号都看到"], "A 的正文只有自己的来源行")
    texts_b = [m["content"] for m in query.recent(conn, G1, 10, account_id=[B])]
    ok(texts_b == ["B 的消息", "两个号都看到"], "B 的正文只有自己的来源行")
    ok(query.recent(conn, G1, 10, account_id=["wxid_other"]) == [],
       "无关账号 -> 0 条（跨号不串）")
    ok(len(query.search(conn, [G1], "A 的", account_id=[A])) == 1,
       "检索按账号过滤：A 能搜到")
    ok(query.search(conn, [G1], "A 的", account_id=[B]) == [],
       "检索按账号过滤：B 搜不到 A 的")
    st_a = query.stats(conn, G1, account_id=[A])
    st_b = query.stats(conn, G1, account_id=[B])
    ok(st_a["messages"] == 2 and st_b["messages"] == 2, "stats 也按账号过滤")
    ok(query.has_group_messages(conn, G1) is True and
       query.has_group_messages(conn, G2) is False,
       "has_group_messages 判断池里有没有这个群")
    counts = query.group_counts(conn, [G1, G2], account_id=[A])
    ok(counts.get(G1) == 2 and counts.get(G2, 0) == 0, "group_counts 一次查多群")

    # 2026-10-30：一旦两个号都打上群标签，读权限改为群级，不再看谁先看到。
    query.set_membership(conn, A, G1, origin="test")
    query.set_membership(conn, B, G1, origin="test")
    ok(query.count(conn, G1, account_id=A) == 3,
       "A active 群标签 -> 读到本群全部 3 条")
    ok(query.count(conn, G1, account_id=B) == 3,
       "B active 群标签 -> 读到本群全部 3 条")
    texts_b2 = [m["content"] for m in query.recent(conn, G1, 10, account_id=[B])]
    ok("A 的消息" in texts_b2, "B 能读到 A 单独看到的消息（群级共享）")
    ok(query.count(conn, G1, account_id=["wxid_other"]) == 0,
       "没有群标签且没有来源的账号 -> 0 条")
    query.set_membership(conn, B, G1, origin="test", state="inactive")
    ok(query.count(conn, G1, account_id=B) == 0,
       "B 标签 inactive -> 读不到消息")
    query.set_membership(conn, B, G1, origin="test", state="active")


# ---------------------------------------------------------------- 3 writer 幂等
def test_writer_idempotency():
    print("\n3) writer 幂等 / 来源唯一 / merge_version")
    conn = new_conn("idem")
    page = [raw(1, 1000, server_id="s1", text="第一版")]
    first = writer.upsert_messages(conn, G1, page, A)
    again = writer.upsert_messages(conn, G1, page, A)
    ok(first["inserted"] == 1 and first["sources"] == 1, "首写：1 行消息 + 1 行来源")
    ok(again["inserted"] == 0 and again["existed"] == 1, "重放：0 新建 / 1 已存在")
    ok(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1,
       "重放不产生重复消息")
    ok(conn.execute("SELECT COUNT(*) FROM message_sources").fetchone()[0] == 1,
       "重放不产生重复来源")
    ok(conn.execute("SELECT merge_version FROM messages").fetchone()[0] == 1,
       "内容没变 -> merge_version 不涨")

    changed = writer.upsert_messages(
        conn, G1, [raw(1, 1000, server_id="s1", text="第二版")], A)
    ok(changed["updated"] == 1, "内容变化 -> updated")
    row = conn.execute("SELECT merge_version, text FROM messages").fetchone()
    ok(row[0] == 2 and row[1] == "第二版", "merge_version=2 且正文更新")

    # 同一消息被第二个账号看到：仍是 1 行消息 + 2 行来源
    writer.upsert_messages(
        conn, G1, [raw(1, 1000, server_id="s1", text="第二版")], B)
    ok(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1,
       "两账号看同一条 -> 消息仍 1 行")
    ok(conn.execute("SELECT COUNT(*) FROM message_sources").fetchone()[0] == 2,
       "两账号看同一条 -> 来源 2 行")

    # 正文不做 strip：XML/系统消息尾部的换行要与微信源逐字一致
    writer.upsert_messages(
        conn, G1, [raw(9, 9000, server_id="s9", text="  <msg>\n尾部\n</msg>\n")], A)
    exact = conn.execute(
        "SELECT text FROM messages WHERE server_id='s9'").fetchone()[0]
    ok(exact == "  <msg>\n尾部\n</msg>\n",
       "正文保留首尾空白（与源逐字一致）")


# ---------------------------------------------------------------- 4 成员名册
def test_members():
    print("\n4) 群成员名册（v2）")
    conn = new_conn("members")
    first = writer.upsert_members(conn, G1, [
        {"wxid": "wxid_a", "displayName": "甲"},
        {"wxid": "wxid_b", "displayName": "乙"},
        {"wxid": "", "displayName": "坏行"},
    ], A)
    ok(first["inserted"] == 2 and first["skipped"] == 1,
       "首写：2 人入库，空 wxid 跳过")
    second = writer.upsert_members(conn, G1, [
        {"wxid": "wxid_a", "displayName": "甲改名"},
        {"wxid": "wxid_b", "displayName": "乙"},
        {"wxid": "wxid_c", "displayName": "丙"},
    ], A)
    ok(second["inserted"] == 1 and second["updated"] == 1
       and second["unchanged"] == 1,
       "重跑：+1 新增 / 1 改名 / 1 不变（幂等）")
    ok(query.member_counts(conn, [G1]).get(G1) == 3, "member_counts = 3")
    names = [m["display_name"] for m in query.members(conn, G1)]
    ok(names == ["丙", "乙", "甲改名"], "members 按名字排序且是改名后的值")
    ok(query.member_counts(conn, [G2]).get(G2, 0) == 0, "别的群 0 人")


# ---------------------------------------------------------------- 5 冷启动分页
def test_cold_start_pagination_and_roster():
    print("\n5) 冷启动：分页 + 游标 + 名册 + backfill_done")
    conn = new_conn("cold")
    src = FakeSource([session(G1, probe=1205, sort_ts=1205000)])
    for i in range(1, 1206):
        src.add(G1, raw(i, i * 1000, server_id="svr%d" % i, text="第 %d 条" % i))
    src.roster[G1] = [{"wxid": "wxid_a", "displayName": "甲"},
                      {"wxid": "wxid_b", "displayName": "乙"}]
    stats = sync.cold_start(conn, A, source=src, page_size=500)
    ok(stats["groups"] == 1 and stats["groups_ok"] == 1, "1 个群成功")
    ok(stats["pages"] == 3, "1205 行按 500/页 = 3 页（实得 %d）" % stats["pages"])
    ok(stats["seen"] == 1205 and stats["inserted"] == 1205, "全部落库（1205）")
    ok(stats["members_seen"] == 2 and stats["members_written"] == 2,
       "名册 2 人也落库")
    ok(query.count(conn, G1) == 1205, "池内 1205 条")
    ok(query.member_counts(conn, [G1]).get(G1) == 2, "池内成员 2")
    cur = sync.cursors.get_cursor(conn, A, G1)
    ok(cur and cur["backfill_done"] == 1, "backfill_done=1")
    ok(cur and (cur["sort_seq"], cur["local_id"]) == (1205000, 1205),
       "游标停在本页最后一个键")
    ok(len(src.calls) == 3, "只读了 3 页（每页一次 iter_raw）")

    again = sync.cold_start(conn, A, source=src, page_size=500)
    ok(again["seen"] == 0 and again["inserted"] == 0, "重跑冷启动：0 行重读")

    # 增量：水位推进 -> 只读新行
    src.add(G1, raw(1206, 1206000, server_id="svr1206", text="新 1"))
    src.add(G1, raw(1207, 1207000, server_id="svr1207", text="新 2"))
    src._sessions = [session(G1, probe=1207, sort_ts=1207000)]
    inc = sync.incremental(conn, A, source=src, page_size=500)
    ok(inc["inserted"] == 2, "增量只拉新 2 条")
    before = len(src.calls)
    inc2 = sync.incremental(conn, A, source=src, page_size=500)
    ok(inc2["per_group"][0]["probe_skipped"] is True, "水位没变 -> probe_skipped")
    ok(len(src.calls) == before, "水位没变 -> 一次 iter_raw 都不发")


# ---------------------------------------------------------------- 6 跨号同步
def test_two_accounts_same_group():
    print("\n6) 两账号同步同一个群：消息共用、来源各记各的")
    conn = new_conn("twoacct")
    src_a = FakeSource([session(G1, probe=2, sort_ts=2000)])
    src_a.add(G1, raw(1, 1000, server_id="sa1", text="A1"))
    src_a.add(G1, raw(2, 2000, server_id="sa2", text="A2"))
    src_b = FakeSource([session(G1, probe=1, sort_ts=3000)])
    src_b.add(G1, raw(1, 3000, server_id="sb1", text="B1"))
    sync.cold_start(conn, A, source=src_a)
    sync.cold_start(conn, B, source=src_b)
    ok(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 3,
       "池里 3 条消息（一行一条）")
    ok(conn.execute("SELECT COUNT(DISTINCT account_id) FROM message_sources")
       .fetchone()[0] == 2, "来源 2 个账号")
    ok(query.count(conn, G1, account_id=[A]) == 3, "A 查 = 3（群级）")
    ok(query.count(conn, G1, account_id=[B]) == 3, "B 查 = 3（群级）")
    ok([m["content"] for m in query.recent(conn, G1, 10, account_id=[B])] == ["A1", "A2", "B1"],
       "B 也能读到 A 的消息（同一群公共池）")


# ---------------------------------------------------------------- 7 CLI 解析
def test_cli_resolution():
    print("\n7) CLI：--account 解析 accounts.json / --full|--incremental")
    root = Path(ROOT)
    ds = root / "wxid_b_1" / "db_storage"
    ds.mkdir(parents=True)
    registry = root / "accounts.json"
    registry.write_text(json.dumps({
        "schema": "accounts.v1", "selected": "brother",
        "accounts": {"wxid_b": {
            "id": "wxid_b", "alias": "brother", "subject_id": "wxid_b",
            "display_name": "弟", "enabled": True, "groups": [],
            "sources": [{"id": "s", "role": "session",
                         "location": str(ds), "read_mode": "live-ro"}],
        }},
    }, ensure_ascii=False), encoding="utf-8")
    t = sync.resolve_cli_target(account="brother", registry_path=str(registry))
    ok(t["account_id"] == "wxid_b", "别名 brother -> 规范 id wxid_b")
    ok(t["wxid"] == "wxid_b", "wxid 来自 subject_id")
    ok(os.path.normcase(t["data_dir"]) == os.path.normcase(str(ds)),
       "data_dir = sources.location（db_storage）")
    t2 = sync.resolve_cli_target(wxid="wxid_x", data_dir="/tmp/xx")
    ok(t2["account_id"] == "wxid_x", "显式 --wxid/--data-dir 不需要注册表")
    try:
        sync.resolve_cli_target(account="nope", registry_path=str(registry))
        ok(False, "找不到账号应该抛 SyncError")
    except sync.SyncError:
        ok(True, "找不到账号 -> SyncError")

    # location 只写到按号目录（没有 db_storage 后缀）也能修正
    alt = root / "alt" / "wxid_c_9"
    (alt / "db_storage").mkdir(parents=True)
    ok(os.path.normcase(sync.data_dir_from_location(str(alt)))
       == os.path.normcase(str(alt / "db_storage")),
       "data_dir_from_location 自动补 db_storage")


def _run_cases():
    test_schema_v2_migration()
    test_account_read_isolation()
    test_writer_idempotency()
    test_members()
    test_cold_start_pagination_and_roster()
    test_two_accounts_same_group()
    test_cli_resolution()


def main():
    global ROOT
    with tempfile.TemporaryDirectory(prefix="pool-history-tests-",
                                     ignore_cleanup_errors=True) as tmp:
        ROOT = tmp
        try:
            _run_cases()
        except Exception:              # noqa: BLE001
            traceback.print_exc()
            print("[FAIL] 测试进程异常（见上方 traceback）")
            return 1
        finally:
            for conn in CONNS:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
            CONNS.clear()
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
