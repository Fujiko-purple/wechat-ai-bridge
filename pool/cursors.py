# -*- coding: utf-8 -*-
"""pool/cursors.py —— 同步游标、缺口账本、冷启动水位（设计 §4.5/§4.6）。

三件事
======
1. 游标：每 (账号, 群) 一行，键是 **(sort_seq, local_id)**，不是 local_id 单列。
   为什么：服务端补发的旧消息会拿到**更大的 local_id 但更早的 sort_seq**，
   只按 local_id 会乱序/漏读（docs/工程结构.md §6.2、§9 第 2 条）。
2. 缺口：sync_gaps 只增不删；状态 open -> filled / filled_with_loss / abandoned。
   原因码是稳定字符串（§4.6.2），写错就是 bug，所以 record_gap 默认严格校验。
3. 冷启动水位：SessionTable.last_msg_locald_id 是微信自己维护的「该群最后一条
   消息行号」，只当**探测水位**用，绝不单独当游标（行号会被补发消息破坏单调性）。

语义细节（阶段 2 的同步器按这个实现）
======================================
- set_cursor 默认**单调**：新键比旧键小 = cursor_regression，游标不动、记一笔缺口；
- 游标与数据必须同事务（写入方 pool/writer.py 里就是同一个 transaction）；
- seed_cursor_from_watermark 只给**没有游标**的 (账号, 群) 建初始值：
    tail 游标从 (0,0) 起（正向追新），backfill 指针从 head（水位）起（向旧补全），
    last_probe_local_id = SessionTable.last_msg_locald_id。
"""
from __future__ import annotations

import sqlite3
import time

from .schema import transaction

#: sync_cursors 里除主键外的列（顺序即 DDL 顺序）
CURSOR_FIELDS = (
    "sort_seq", "local_id", "tail_server_id", "last_probe_local_id",
    "backfill_sort_seq", "backfill_local_id", "backfill_done", "hot_days",
    "last_scan_at", "last_scan_rows", "last_error",
)

DEFAULT_CURSOR = {
    "sort_seq": 0, "local_id": 0, "tail_server_id": "",
    "last_probe_local_id": 0, "backfill_sort_seq": 0, "backfill_local_id": 0,
    "backfill_done": 0, "hot_days": 7, "last_scan_at": 0,
    "last_scan_rows": 0, "last_error": "",
}

#: 缺口原因码（设计 §4.6.2，稳定字符串；UI/日志/告警都按它分派）
GAP_REASONS = frozenset({
    "account_offline", "backfill_incomplete", "read_failed", "key_missing",
    "shard_missing", "table_missing", "sqlite_corrupt", "purge_suspected",
    "uid_collision", "ambiguous_match", "cursor_regression",
})

#: 缺口状态（设计 §4.6.3）
GAP_STATES = frozenset({"open", "filled", "filled_with_loss", "abandoned"})

#: 需要人工处理、不该自动重试的原因（设计 §4.6.3 末尾）
GAP_NO_RETRY = frozenset({"key_missing", "shard_missing", "sqlite_corrupt",
                          "purge_suspected", "uid_collision", "ambiguous_match"})


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------- 游标
def _row_to_cursor(row, account_id="", group_id="") -> dict:
    out = {"account_id": account_id, "group_id": group_id,
           "exists": row is not None}
    if row is None:
        out.update(DEFAULT_CURSOR)
        return out
    for name in CURSOR_FIELDS:
        try:
            out[name] = row[name]
        except (IndexError, KeyError):
            out[name] = DEFAULT_CURSOR.get(name)
    out["account_id"] = row["account_id"]
    out["group_id"] = row["group_id"]
    out["exists"] = True
    return out


def get_cursor(conn: sqlite3.Connection, account_id: str, group_id: str) -> dict:
    """读游标；没有时返回默认值（exists=False），**不建行**。"""
    account_id, group_id = _text(account_id), _text(group_id)
    if not account_id or not group_id:
        raise ValueError("get_cursor 需要 account_id 和 group_id")
    row = conn.execute(
        "SELECT * FROM sync_cursors WHERE account_id=? AND group_id=?",
        (account_id, group_id)).fetchone()
    return _row_to_cursor(row, account_id, group_id)


def cursor_key(cursor: dict) -> tuple:
    """游标 / 消息行的排序键：元组比较就是 keyset 比较。"""
    return (_int(cursor.get("sort_seq")), _int(cursor.get("local_id")))


def set_cursor(conn: sqlite3.Connection, account_id: str, group_id: str,
               sort_seq=None, local_id=None, *, allow_regression: bool = False,
               record_regression: bool = True, **fields) -> dict:
    """写游标（默认单调）。

    - sort_seq / local_id 传 None = 不改该列；
    - fields 只接受 CURSOR_FIELDS 里的列（防止拼错列名静默丢字段）；
    - 新键比旧键小且 allow_regression=False -> 游标不动，记
      sync_gaps(reason=cursor_regression)，返回 regressed=True；
      record_regression=False 只挡记账（回放旧页属于正常，不该刷缺口）。
    """
    account_id, group_id = _text(account_id), _text(group_id)
    if not account_id or not group_id:
        raise ValueError("set_cursor 需要 account_id 和 group_id")
    unknown = set(fields) - set(CURSOR_FIELDS)
    if unknown:
        raise TypeError("set_cursor 不认识的列：%s" % sorted(unknown))

    current = get_cursor(conn, account_id, group_id)
    values = {name: current.get(name, DEFAULT_CURSOR[name])
              for name in CURSOR_FIELDS}
    if sort_seq is not None:
        values["sort_seq"] = _int(sort_seq)
    if local_id is not None:
        values["local_id"] = _int(local_id)
    for name, value in fields.items():
        values[name] = value

    regressed = False
    gap_id = None
    if (not allow_regression
            and (values["sort_seq"], values["local_id"]) < cursor_key(current)):
        regressed = True
        if record_regression:
            gap_id = record_gap(
                conn, account_id, group_id, "cursor_regression",
                from_sort_seq=values["sort_seq"], to_sort_seq=current["sort_seq"],
                from_local_id=values["local_id"], to_local_id=current["local_id"],
                note="set_cursor 拒绝倒退：新键 %s < 旧键 %s"
                     % ((values["sort_seq"], values["local_id"]), cursor_key(current)),
                detected_by="set_cursor")
        values["sort_seq"] = current["sort_seq"]
        values["local_id"] = current["local_id"]

    columns = ("account_id", "group_id") + CURSOR_FIELDS
    params = [account_id, group_id] + [values[name] for name in CURSOR_FIELDS]
    updates = ", ".join("%s=excluded.%s" % (name, name) for name in CURSOR_FIELDS)
    with transaction(conn):
        conn.execute(
            "INSERT INTO sync_cursors(%s) VALUES(%s) ON CONFLICT(account_id, group_id) "
            "DO UPDATE SET %s" % (", ".join(columns),
                                  ", ".join("?" * len(columns)), updates),
            params)
    out = dict(values)
    out.update({"account_id": account_id, "group_id": group_id,
                "exists": True, "regressed": regressed, "gap_id": gap_id})
    return out


def note_probe(conn: sqlite3.Connection, account_id: str, group_id: str,
               probe_local_id, *, last_scan_at=None, last_scan_rows=None,
               last_error=None) -> dict:
    """记一次探测水位（SessionTable.last_msg_locald_id），不动 tail 游标。"""
    fields = {"last_probe_local_id": _int(probe_local_id)}
    if last_scan_at is not None:
        fields["last_scan_at"] = _int(last_scan_at)
    if last_scan_rows is not None:
        fields["last_scan_rows"] = _int(last_scan_rows)
    if last_error is not None:
        fields["last_error"] = str(last_error or "")
    return set_cursor(conn, account_id, group_id, allow_regression=True, **fields)


def all_cursors(conn: sqlite3.Connection, *, account_id=None) -> list:
    sql = "SELECT * FROM sync_cursors"
    params = []
    if account_id:
        sql += " WHERE account_id=?"
        params.append(_text(account_id))
    sql += " ORDER BY account_id, group_id"
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


# ---------------------------------------------------------------- 缺口
def record_gap(conn: sqlite3.Connection, account_id: str, group_id: str,
               reason: str, *, from_sort_seq=0, to_sort_seq=0,
               from_local_id=0, to_local_id=0, note: str = "",
               detected_by: str = "scanner", detected_at=None,
               state: str = "open", strict: bool = True) -> int:
    """记一笔缺口，返回 gap_id。**只增不删**；重复调用会多行（各自一次事件）。"""
    account_id, group_id = _text(account_id), _text(group_id)
    reason = _text(reason)
    state = _text(state) or "open"
    if strict and reason not in GAP_REASONS:
        raise ValueError("未知缺口原因码 %r（见设计 §4.6.2）" % reason)
    if state not in GAP_STATES:
        raise ValueError("未知缺口状态 %r（见设计 §4.6.3）" % state)
    now = _int(detected_at) or int(time.time())
    with transaction(conn):
        cur = conn.execute(
            "INSERT INTO sync_gaps(account_id, group_id, from_sort_seq, to_sort_seq, "
            "from_local_id, to_local_id, reason, state, detected_at, detected_by, note) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (account_id, group_id, _int(from_sort_seq), _int(to_sort_seq),
             _int(from_local_id), _int(to_local_id), reason, state, now,
             _text(detected_by) or "scanner", str(note or "")))
    return int(cur.lastrowid)


def list_gaps(conn: sqlite3.Connection, *, account_id=None, group_id=None,
              state=None, reason=None, limit: int = 200) -> list:
    """查缺口；默认按时间倒序（最近的先看）。state=None 表示不过滤。"""
    sql = "SELECT * FROM sync_gaps WHERE 1=1"
    params = []
    if account_id:
        sql += " AND account_id=?"
        params.append(_text(account_id))
    if group_id:
        sql += " AND group_id=?"
        params.append(_text(group_id))
    if state:
        sql += " AND state=?"
        params.append(_text(state))
    if reason:
        sql += " AND reason=?"
        params.append(_text(reason))
    sql += " ORDER BY detected_at DESC, gap_id DESC"
    if limit:
        sql += " LIMIT ?"
        params.append(int(limit))
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def close_gap(conn: sqlite3.Connection, gap_id: int, state: str = "filled",
              *, note=None, filled_at=None) -> bool:
    """把缺口置为终态（filled / filled_with_loss / abandoned）。"""
    state = _text(state) or "filled"
    if state not in GAP_STATES:
        raise ValueError("未知缺口状态 %r" % state)
    sets = ["state=?", "filled_at=?"]
    params = [state, _int(filled_at) or int(time.time())]
    if note is not None:
        sets.append("note=?")
        params.append(str(note or ""))
    params.append(int(gap_id))
    with transaction(conn):
        cur = conn.execute("UPDATE sync_gaps SET %s WHERE gap_id=?" % ", ".join(sets),
                           params)
    return cur.rowcount > 0


def retry_gap(conn: sqlite3.Connection, gap_id: int, *, note=None,
              at=None) -> bool:
    """补漏尝试计数 +1（指数退避由调用方决定，本函数只记账）。"""
    sets = ["attempts=attempts+1", "last_attempt_at=?"]
    params = [_int(at) or int(time.time())]
    if note is not None:
        sets.append("note=?")
        params.append(str(note or ""))
    params.append(int(gap_id))
    with transaction(conn):
        cur = conn.execute("UPDATE sync_gaps SET %s WHERE gap_id=?" % ", ".join(sets),
                           params)
    return cur.rowcount > 0


def count_gaps(conn: sqlite3.Connection, *, account_id=None, group_id=None,
               state: str = "open") -> int:
    sql = "SELECT COUNT(*) FROM sync_gaps WHERE 1=1"
    params = []
    if state:
        sql += " AND state=?"
        params.append(_text(state))
    if account_id:
        sql += " AND account_id=?"
        params.append(_text(account_id))
    if group_id:
        sql += " AND group_id=?"
        params.append(_text(group_id))
    return int(conn.execute(sql, params).fetchone()[0] or 0)


# ---------------------------------------------------------------- 冷启动水位
def watermark_from_session(session: dict) -> dict:
    """把 SessionTable 的一行（local_reader.sessions() 的输出）适配成水位。

    local_reader 的会话行带 username/unread_count/last_timestamp/sort_timestamp/
    last_msg_locald_id/last_msg_sender/last_sender_display_name，另外还有 id/talker
    同义字段 —— 这里都兼容。
    """
    session = session or {}
    group_id = _text(session.get("id") or session.get("talker")
                     or session.get("username") or session.get("group_id"))
    last_ts = _int(session.get("last_timestamp") or session.get("lastTimestamp"))
    sort_ts = _int(session.get("sort_timestamp") or session.get("sortTimestamp"))
    probe = _int(session.get("last_msg_locald_id")
                 or session.get("lastMsgLocaldId"))
    return {
        "group_id": group_id,
        "last_probe_local_id": probe,
        "last_timestamp": last_ts,
        "sort_timestamp": sort_ts,
        "last_timestamp_ms": last_ts * 1000 if last_ts else 0,
        "sort_timestamp_ms": sort_ts * 1000 if sort_ts else 0,
        "unread_count": _int(session.get("unread_count")),
        "last_msg_sender": _text(session.get("last_msg_sender")),
        "last_sender_display_name": _text(session.get("last_sender_display_name")),
        "is_group": bool(session.get("is_group")),
    }


def seed_cursor_from_watermark(conn: sqlite3.Connection, account_id: str,
                               group_id: str, watermark: dict,
                               *, hot_days: int = 7,
                               overwrite: bool = False) -> dict:
    """冷启动：给还没有游标的 (账号, 群) 建初始值。

    - tail 游标 = (0,0)：正向追新，阶段 2 的同步器从最旧读到最新；
    - backfill 指针 = head（水位毫秒 + last_msg_locald_id）：向旧补全从这里起；
    - last_probe_local_id = 水位，用于「没变化就跳过 tail 查询」。

    overwrite=False（默认）时已有游标只刷新探测水位，不动 tail/backfill。
    """
    account_id, group_id = _text(account_id), _text(group_id)
    if not group_id:
        raise ValueError("seed_cursor_from_watermark 需要 group_id")
    watermark = watermark or {}
    probe = _int(watermark.get("last_probe_local_id"))
    head_sort = _int(watermark.get("sort_timestamp_ms")
                     or watermark.get("last_timestamp_ms"))
    current = get_cursor(conn, account_id, group_id)
    if current.get("exists") and not overwrite:
        return note_probe(conn, account_id, group_id, probe)
    return set_cursor(
        conn, account_id, group_id,
        sort_seq=0, local_id=0,
        allow_regression=True,
        last_probe_local_id=probe,
        backfill_sort_seq=head_sort,
        backfill_local_id=probe,
        backfill_done=0,
        hot_days=_int(hot_days) or 7,
    )


def probe_changed(conn: sqlite3.Connection, account_id: str, group_id: str,
                  watermark: dict) -> bool:
    """探测水位是否变化：变了才值得跑一次 tail keyset 查询。

    没有游标 / 没有记录过水位 -> True（宁可多查一次，不丢消息）。
    """
    probe = _int((watermark or {}).get("last_probe_local_id"))
    current = get_cursor(conn, account_id, group_id)
    if not current.get("exists"):
        return True
    last = _int(current.get("last_probe_local_id"))
    if not last:
        return True
    return last != probe


__all__ = [
    "CURSOR_FIELDS", "DEFAULT_CURSOR", "GAP_REASONS", "GAP_STATES",
    "GAP_NO_RETRY", "get_cursor", "set_cursor", "note_probe", "cursor_key",
    "all_cursors", "record_gap", "list_gaps", "close_gap", "retry_gap",
    "count_gaps", "watermark_from_session", "seed_cursor_from_watermark",
    "probe_changed",
]
