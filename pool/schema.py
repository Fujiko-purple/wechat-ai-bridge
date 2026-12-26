# -*- coding: utf-8 -*-
"""pool/schema.py —— 群级公共消息池的 DDL 与版本化迁移（阶段 1 地基）。

定位
====
- 设计依据：docs/00_契约/10_群级公共池读权限方案.md §4.2（9 张表 + 5 个索引；v2 追加 group_members
  = 10 张表 + 6 个索引）、§4.1（单库 + group_id
  分区，用户拍板 Q5=单库）、§3.3（data/shared/pool.db）、附录 B（DDL 索引）。
- 本文件只负责「建库/建表/升级」。写入在 pool/writer.py，读取在 pool/query.py，
  游标与缺口在 pool/cursors.py。**不做迁移**（旧 bot.db 是阶段 2）、**不碰微信库**。

硬约束
======
1. 幂等：ensure_schema() 可以重复调用，不丢数据、不重复建索引；
2. 版本以 SQLite 自带的 PRAGMA user_version 为准（schema_meta 里冗余一份，方便人查）；
3. import 本模块**不创建任何文件**；只有 connect()/ensure_schema() 才会真正落盘；
4. 默认路径 data/shared/pool.db 只是「算出来的建议路径」，阶段 1 不自动建库。

用法
====
    from pool import schema
    with schema.connect() as conn:          # 自动 ensure_schema
        ...
    # 或者自己拿连接：
    conn = schema.connect(":memory:", ensure=True)
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

#: 池 schema 版本。每次改 DDL 必须 +1 并追加一条 MIGRATIONS。
#: v2（2026-10-18）：新增 group_members（群成员名册），给管理台的「群成员数」用。
SCHEMA_VERSION = 2

#: 环境变量覆盖（测试/多环境）
ENV_DB_PATH = "WXBOT_POOL_DB"
#: 池文件名（设计 §3.3 / §4.1）
DB_FILENAME = "pool.db"

#: §4.2 的 9 张表 + v2 的 group_members（测试与自检用；顺序与文档一致）
EXPECTED_TABLES = (
    "schema_meta",
    "groups",
    "group_memberships",
    "messages",
    "message_sources",
    "sync_cursors",
    "sync_gaps",
    "account_message_state",
    "sync_runs",
    "group_members",
)

#: §4.2 的 5 个索引（ux_messages_svr 是**部分唯一索引**，见设计 §4.2/§4.3）
EXPECTED_INDEXES = (
    "idx_messages_group_sort",
    "idx_messages_sender",
    "ux_messages_svr",
    "idx_sources_account",
    "idx_gaps_open",
    "idx_members_group",
)

# ---------------------------------------------------------------- DDL 正文
# 说明：逐条执行（而不是 executescript），这样整个迁移能落在一个事务里；
# executescript 会先隐式 COMMIT 掉当前事务，半途失败会留下「版本没升但表建了一半」。
_V1 = (
    # 元信息：schema_version 冗余一份；其余键留给阶段 2 的迁移标记
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        k TEXT PRIMARY KEY,
        v TEXT NOT NULL
    )
    """,
    # 群：池的分区键 + 展示名（真名优先，别名只作回退）
    """
    CREATE TABLE IF NOT EXISTS groups (
        group_id        TEXT PRIMARY KEY,
        kind            TEXT NOT NULL DEFAULT 'group',
        display_name    TEXT NOT NULL DEFAULT '',
        alias           TEXT NOT NULL DEFAULT '',
        sandbox         INTEGER NOT NULL DEFAULT 0,
        name_updated_at INTEGER NOT NULL DEFAULT 0,
        first_seen_at   INTEGER NOT NULL,
        updated_at      INTEGER NOT NULL
    )
    """,
    # 账号×群：读池权限的唯一来源（配置只是初值，见设计 §4.7）
    """
    CREATE TABLE IF NOT EXISTS group_memberships (
        account_id    TEXT NOT NULL,
        group_id      TEXT NOT NULL,
        origin        TEXT NOT NULL DEFAULT 'config',
        state         TEXT NOT NULL DEFAULT 'active',
        first_seen_at INTEGER NOT NULL,
        last_seen_at  INTEGER NOT NULL,
        PRIMARY KEY(account_id, group_id)
    )
    """,
    # 公共消息事实：一条消息一行（不管几个号看到）。

    #    message_sources 只做“谁实际看到过”的审计/补拉，不再决定页面可见性。
    #    无任何 membership 的旧库/账号才退回 message_sources 来源过滤（过渡兼容）。
    """
    CREATE TABLE IF NOT EXISTS messages (
        message_uid        TEXT PRIMARY KEY,
        group_id           TEXT NOT NULL REFERENCES groups(group_id),
        server_id          TEXT NOT NULL DEFAULT '',
        sort_seq           INTEGER NOT NULL DEFAULT 0,
        local_id           INTEGER NOT NULL DEFAULT 0,
        sender_id          TEXT NOT NULL DEFAULT '',
        sender_name        TEXT NOT NULL DEFAULT '',
        sent_at_ms         INTEGER NOT NULL DEFAULT 0,
        source_type        INTEGER NOT NULL DEFAULT 0,
        kind               TEXT NOT NULL DEFAULT '',
        direction          INTEGER NOT NULL DEFAULT 0,
        text               TEXT NOT NULL DEFAULT '',
        content_hash       TEXT NOT NULL DEFAULT '',
        payload_json       TEXT NOT NULL DEFAULT '{}',
        account_first_seen TEXT NOT NULL,
        merge_version      INTEGER NOT NULL DEFAULT 1,
        state              TEXT NOT NULL DEFAULT 'active',
        first_seen_at      INTEGER NOT NULL,
        updated_at         INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_messages_group_sort "
    "ON messages(group_id, sort_seq, local_id)",
    "CREATE INDEX IF NOT EXISTS idx_messages_sender "
    "ON messages(group_id, sender_id, sort_seq)",
    # 存储层兜底：同群同 server_id 只允许一行（进程内 deduper 重启就丢，不能只靠它）
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_messages_svr "
    "ON messages(group_id, server_id) WHERE server_id <> ''",
    # 来源：谁在哪个库的哪一行看到它（一条消息可多行）
    """
    CREATE TABLE IF NOT EXISTS message_sources (
        message_uid   TEXT NOT NULL REFERENCES messages(message_uid) ON DELETE CASCADE,
        account_id    TEXT NOT NULL,
        source_id     TEXT NOT NULL DEFAULT '',
        local_id      INTEGER NOT NULL DEFAULT 0,
        server_id     TEXT NOT NULL DEFAULT '',
        sort_seq      INTEGER NOT NULL DEFAULT 0,
        content_hash  TEXT NOT NULL DEFAULT '',
        raw_digest    TEXT NOT NULL DEFAULT '',
        first_seen_at INTEGER NOT NULL,
        last_seen_at  INTEGER NOT NULL,
        PRIMARY KEY(message_uid, account_id, source_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sources_account "
    "ON message_sources(account_id, message_uid)",
    # 游标：每账号×每群一行；tail=向新追到哪，backfill=向旧补到哪
    """
    CREATE TABLE IF NOT EXISTS sync_cursors (
        account_id          TEXT NOT NULL,
        group_id            TEXT NOT NULL,
        sort_seq            INTEGER NOT NULL DEFAULT 0,
        local_id            INTEGER NOT NULL DEFAULT 0,
        tail_server_id      TEXT NOT NULL DEFAULT '',
        last_probe_local_id INTEGER NOT NULL DEFAULT 0,
        backfill_sort_seq   INTEGER NOT NULL DEFAULT 0,
        backfill_local_id   INTEGER NOT NULL DEFAULT 0,
        backfill_done       INTEGER NOT NULL DEFAULT 0,
        hot_days            INTEGER NOT NULL DEFAULT 7,
        last_scan_at        INTEGER NOT NULL DEFAULT 0,
        last_scan_rows      INTEGER NOT NULL DEFAULT 0,
        last_error          TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(account_id, group_id)
    )
    """,
    # 缺口账本：只增不删（filled 保留 90 天，见设计 §4.6.3）
    """
    CREATE TABLE IF NOT EXISTS sync_gaps (
        gap_id          INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id      TEXT NOT NULL,
        group_id        TEXT NOT NULL,
        from_sort_seq   INTEGER NOT NULL,
        to_sort_seq     INTEGER NOT NULL,
        from_local_id   INTEGER NOT NULL DEFAULT 0,
        to_local_id     INTEGER NOT NULL DEFAULT 0,
        reason          TEXT NOT NULL,
        state           TEXT NOT NULL DEFAULT 'open',
        detected_at     INTEGER NOT NULL,
        detected_by     TEXT NOT NULL DEFAULT 'scanner',
        attempts        INTEGER NOT NULL DEFAULT 0,
        last_attempt_at INTEGER NOT NULL DEFAULT 0,
        filled_at       INTEGER,
        note            TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_gaps_open "
    "ON sync_gaps(account_id, group_id, state)",
    # 账号私有状态：已读/撤回/标签（不删公共行）
    """
    CREATE TABLE IF NOT EXISTS account_message_state (
        account_id   TEXT NOT NULL,
        message_uid  TEXT NOT NULL,
        is_read      INTEGER NOT NULL DEFAULT 0,
        is_recalled  INTEGER NOT NULL DEFAULT 0,
        labels_json  TEXT NOT NULL DEFAULT '{}',
        updated_at   INTEGER NOT NULL,
        PRIMARY KEY(account_id, message_uid)
    )
    """,
    # 审计：每次同步一行（排障用，可定期清理）
    """
    CREATE TABLE IF NOT EXISTS sync_runs (
        run_id       INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id   TEXT NOT NULL,
        group_id     TEXT NOT NULL DEFAULT '',
        kind         TEXT NOT NULL,
        started_at   INTEGER NOT NULL,
        finished_at  INTEGER,
        rows_seen    INTEGER NOT NULL DEFAULT 0,
        rows_written INTEGER NOT NULL DEFAULT 0,
        gaps_opened  INTEGER NOT NULL DEFAULT 0,
        error        TEXT NOT NULL DEFAULT ''
    )
    """,
)

#: v2：群成员名册（谁在这个群里）。群成员是**群的事实**，不按账号复制；
#: source_account 只记录「是谁同步进来的」，用于排障/来源追溯。
_V2 = (
    """
    CREATE TABLE IF NOT EXISTS group_members (
        group_id       TEXT NOT NULL REFERENCES groups(group_id),
        wxid           TEXT NOT NULL,
        display_name   TEXT NOT NULL DEFAULT '',
        group_nickname TEXT NOT NULL DEFAULT '',
        source_account TEXT NOT NULL DEFAULT '',
        first_seen_at  INTEGER NOT NULL,
        updated_at     INTEGER NOT NULL,
        PRIMARY KEY(group_id, wxid)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_members_group "
    "ON group_members(group_id, wxid)",
)

#: (版本号, 该版本新增的语句元组)。只追加，不修改历史条目。
MIGRATIONS = (
    (1, _V1),
    (2, _V2),
)


class SchemaTooNew(RuntimeError):
    """库的 user_version 比本代码支持的版本还新（不允许降级打开）。"""


# ---------------------------------------------------------------- 路径
def default_db_path() -> Path:
    """设计建议路径：data/shared/pool.db（阶段 1 只算不建）。

    可用环境变量 WXBOT_POOL_DB 覆盖（测试/多环境）。
    路径解析用 __file__，不随 cwd 漂移（与 storage/store.py 同一套思路）。
    """
    override = (os.environ.get(ENV_DB_PATH) or "").strip()
    if override:
        return Path(override).expanduser()
    return Path(__file__).resolve().parent.parent / "data" / "shared" / DB_FILENAME


# ---------------------------------------------------------------- 版本
def schema_version(conn: sqlite3.Connection) -> int:
    """当前库的 schema 版本（SQLite 头里的 user_version，整型）。"""
    row = conn.execute("PRAGMA user_version").fetchone()
    return int(row[0] or 0) if row else 0


@contextmanager
def transaction(conn: sqlite3.Connection):
    """可嵌套事务：调用方已经开了事务就复用，不擅自 COMMIT 别人的工作。"""
    if conn.in_transaction:
        yield conn
        return
    with conn:
        yield conn


def ensure_schema(conn: sqlite3.Connection) -> dict:
    """幂等建表 / 升级到 SCHEMA_VERSION。

    返回 {"version": 当前版本, "applied": [本次跑过的版本号], "tables": [...]}。
    已经是最新版时不做任何写操作（连 schema_meta 都不碰）。
    """
    current = schema_version(conn)
    if current > SCHEMA_VERSION:
        raise SchemaTooNew(
            "pool.db 的 schema 版本 %d 高于本代码支持的 %d；拒绝降级打开（先升级代码）"
            % (current, SCHEMA_VERSION))
    applied = []
    for version, statements in MIGRATIONS:
        if version <= current:
            continue
        with transaction(conn):
            for sql in statements:
                conn.execute(sql)
            # PRAGMA 不能参数化；version 是本模块里的整型常量，不是外部输入
            conn.execute("PRAGMA user_version = %d" % int(version))
            conn.execute(
                "INSERT INTO schema_meta(k, v) VALUES('schema_version', ?) "
                "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (str(int(version)),))
        applied.append(version)
    return {"version": schema_version(conn), "applied": applied,
            "tables": list_tables(conn)}


def list_tables(conn: sqlite3.Connection) -> list:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
    return [r[0] for r in rows]


def list_indexes(conn: sqlite3.Connection) -> list:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
    return [r[0] for r in rows]


# ---------------------------------------------------------------- 连接
def connect(path=None, *, ensure: bool = True, timeout: float = 5.0,
            check_same_thread: bool = True) -> sqlite3.Connection:
    """打开池库并（默认）建表。

    - path 为 None -> default_db_path()；":memory:" 用于测试；
    - 只在这个函数里创建父目录（import 不建文件）；
    - PRAGMA 按设计 §4.2：WAL / synchronous=NORMAL / busy_timeout=5000 / foreign_keys=ON。
    - row_factory=sqlite3.Row：查询结果既能按名也能按下标取。
    """
    target = str(path) if path is not None else str(default_db_path())
    if target != ":memory:":
        parent = Path(target).expanduser().resolve().parent
        parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=float(timeout),
                           check_same_thread=bool(check_same_thread))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL").fetchone()
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
    except sqlite3.Error:
        # :memory: 或只读介质上可能失败；不影响建表（与 storage/store.py 同口径）
        pass
    if ensure:
        ensure_schema(conn)
    return conn


__all__ = [
    "SCHEMA_VERSION", "ENV_DB_PATH", "DB_FILENAME", "EXPECTED_TABLES",
    "EXPECTED_INDEXES", "MIGRATIONS", "SchemaTooNew", "default_db_path",
    "schema_version", "ensure_schema", "list_tables", "list_indexes",
    "connect", "transaction",
]
