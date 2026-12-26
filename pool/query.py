# -*- coding: utf-8 -*-
"""pool/query.py —— 从公共池读消息（检索 / 聊天 / 管理台共用）。

设计依据：§4.8（池的读接口）、§4.7（读权限来自 group_memberships）。

返回形状
========
每条消息返回一个 dict，**前 6 个键与 storage/store.py 的冻结契约逐字对齐**
（uid / ts / sender / speaker / content / is_own），所以现有检索、上下文拼接、
网页「最近消息」的消费方可以直接吃；后面多出来的键是池自己的字段
（message_uid / sort_seq / sent_at_ms / kind / ...），旧代码按需取即可。

- ts 是 **Unix 秒**（与 store 一致）；池里存的是 sent_at_ms（毫秒）。
- is_own = direction == 2（local_reader 对「自己发的」给 2）。
- 读权限：can_read() 只认 group_memberships.state='active'，不认配置文件。

排序与分页
==========
- 唯一排序键 (sort_seq, local_id)，与游标/写入的 keyset 完全同一套口径；
- after=(sort_seq, local_id) 是**排他**下界，before 是**排他**上界；
- 也接受 since_ms / until_ms（毫秒时间范围，包含边界），给检索用。
"""
from __future__ import annotations

import sqlite3

#: store 冻结契约的 6 个键（顺序即 dict 顺序）
STORE_KEYS = ("uid", "ts", "sender", "speaker", "content", "is_own")

_BS = chr(92)                       # 反斜杠；用 chr 写，避免源码转义地狱
_LIKE = "text LIKE ? ESCAPE '" + _BS + "'"
_LIKE_SPECIAL = _BS + "%_"

#: 查消息时的列（顺序固定，row_to_message 按位置取）
_COLUMNS = (
    "message_uid, group_id, server_id, sort_seq, local_id, sender_id, sender_name, "
    "sent_at_ms, source_type, kind, direction, text, content_hash, state, "
    "merge_version, account_first_seen, first_seen_at, updated_at"
)


def _like_value(keyword: str) -> str:
    keyword = str(keyword or "")
    return "%" + "".join((_BS + ch) if ch in _LIKE_SPECIAL else ch
                         for ch in keyword) + "%"


def _account_ids(value) -> list:
    """账号过滤值 -> [id]（支持 str / list；空表示不过滤）。

    为什么允许多个：accounts.json 迁移后主键是 wxid，但页面/配置里仍可能拿旧短名
    （brother / new）。调用方（admin/pool_data.account_keys）把主键、alias、subject_id
    一起传进来，池里按其中任意一个匹配都算「这个账号的数据」。
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        out = []
        for item in value:
            text = str(item or "").strip()
            if text and text not in out:
                out.append(text)
        return out
    text = str(value or "").strip()
    return [text] if text else []


def _key(value):
    """把 after/before 规整成 (sort_seq, local_id)；None 表示没有边界。"""
    if value is None:
        return None
    if isinstance(value, (tuple, list)):
        seq = int(value[0] or 0) if len(value) > 0 else 0
        lid = int(value[1] or 0) if len(value) > 1 else 0
        return (seq, lid)
    return (int(value or 0), 0)


def row_to_message(row) -> dict:
    """池的一行 -> 与 store 兼容的 dict（多带池字段）。"""
    keys = ("message_uid", "group_id", "server_id", "sort_seq", "local_id",
            "sender_id", "sender_name", "sent_at_ms", "source_type", "kind",
            "direction", "text", "content_hash", "state", "merge_version",
            "account_first_seen", "first_seen_at", "updated_at")
    data = {name: row[name] for name in keys}
    sent_at_ms = int(data["sent_at_ms"] or 0)
    out = {
        "uid": data["message_uid"] or "",
        "ts": sent_at_ms // 1000 if sent_at_ms else 0,
        "sender": data["sender_id"] or "",
        "speaker": data["sender_name"] or data["sender_id"] or "",
        "content": data["text"] or "",
        "is_own": int(data["direction"] or 0) == 2,
    }
    out.update({
        "message_uid": data["message_uid"] or "",
        "group_id": data["group_id"] or "",
        "server_id": data["server_id"] or "",
        "sort_seq": int(data["sort_seq"] or 0),
        "local_id": int(data["local_id"] or 0),
        "sent_at_ms": sent_at_ms,
        "source_type": int(data["source_type"] or 0),
        "kind": data["kind"] or "",
        "direction": int(data["direction"] or 0),
        "state": data["state"] or "active",
        "content_hash": data["content_hash"] or "",
        "merge_version": int(data["merge_version"] or 1),
        "account_first_seen": data["account_first_seen"] or "",
        "first_seen_at": int(data["first_seen_at"] or 0),
        "updated_at": int(data["updated_at"] or 0),
    })
    return out


def _where(group_id=None, group_ids=None, keyword="", sender_id=None,
           include_recalled=True, since_ms=None, until_ms=None,
           after=None, before=None, order="asc", account_id=""):
    sql = []
    params = []
    if group_id:
        sql.append("group_id = ?")
        params.append(str(group_id))
    elif group_ids:
        ids = [str(g) for g in group_ids if str(g)]
        if not ids:
            return None, []
        sql.append("group_id IN (" + ",".join("?" * len(ids)) + ")")
        params.extend(ids)
    if keyword:
        sql.append(_LIKE)
        params.append(_like_value(keyword))
    if sender_id:
        sql.append("sender_id = ?")
        params.append(str(sender_id))
    if not include_recalled:
        sql.append("state <> 'recalled'")
    if since_ms is not None:
        sql.append("sent_at_ms >= ?")
        params.append(int(since_ms))
    if until_ms is not None:
        sql.append("sent_at_ms <= ?")
        params.append(int(until_ms))
    after_key = _key(after)
    if after_key is not None:
        sql.append("(sort_seq > ? OR (sort_seq = ? AND local_id > ?))")
        params.extend([after_key[0], after_key[0], after_key[1]])
    before_key = _key(before)
    if before_key is not None:
        sql.append("(sort_seq < ? OR (sort_seq = ? AND local_id < ?))")
        params.extend([before_key[0], before_key[0], before_key[1]])

    # messages 是群级公共事实，不再用 message_sources 限制可见性；来源行只做审计/补拉。
    # 过渡兼容：如果这个账号在该群完全没有任何 membership 行，才退回旧 message_sources
    # 语义（老库/尚未扫描群标签的账号）；一旦有标签（active 或 inactive）就以标签为准。
    accts = _account_ids(account_id)
    if accts:
        marks = ",".join("?" * len(accts))
        active = ("EXISTS (SELECT 1 FROM group_memberships m "
                  "WHERE m.group_id = messages.group_id "
                  "AND m.account_id IN (" + marks + ") AND m.state = 'active')")
        tagged = ("EXISTS (SELECT 1 FROM group_memberships m "
                  "WHERE m.group_id = messages.group_id "
                  "AND m.account_id IN (" + marks + "))")
        source = ("EXISTS (SELECT 1 FROM message_sources src "
                  "WHERE src.message_uid = messages.message_uid "
                  "AND src.account_id IN (" + marks + "))")
        sql.append("(" + active + " OR (NOT " + tagged + " AND " + source + "))")
        params.extend(accts * 3)
    return " AND ".join(sql), params


def messages(conn: sqlite3.Connection, group_id: str, *, after=None, before=None,
             limit: int = 200, order: str = "asc", keyword: str = "",
             sender_id=None, since_ms=None, until_ms=None,
             include_recalled: bool = False, account_id: str = "") -> list:

    if not group_id:
        return []
    order = "desc" if str(order or "asc").lower().startswith("desc") else "asc"
    where, params = _where(group_id=group_id, keyword=keyword,
                           sender_id=sender_id,
                           include_recalled=include_recalled,
                           since_ms=since_ms, until_ms=until_ms,
                           after=after, before=before, account_id=account_id)
    if where is None:
        return []
    sql = "SELECT %s FROM messages" % _COLUMNS
    if where:
        sql += " WHERE " + where
    sql += (" ORDER BY sort_seq DESC, local_id DESC" if order == "desc"
            else " ORDER BY sort_seq ASC, local_id ASC")
    sql += " LIMIT ?"
    params.append(max(1, int(limit)))
    return [row_to_message(row) for row in conn.execute(sql, params).fetchall()]


def recent(conn: sqlite3.Connection, group_id: str, n: int = 30, **kwargs) -> list:
    """最近 n 条，按时间正序返回（与 storage/store.py 的 recent 同语义）。"""
    rows = messages(conn, group_id, limit=n, order="desc", **kwargs)
    return list(reversed(rows))


def search(conn: sqlite3.Connection, group_ids, query: str, *, limit: int = 50,
           include_recalled: bool = False, account_id: str = "") -> list:
    """跨群关键词检索（子串匹配，最新的在前）。

    这是阶段 1 的**兜底检索**：没有建 FTS/向量索引，只看 text 子串。
    阶段 2 起应换成池内索引，本函数留作「索引没建好也能用」的退路。
    """
    if isinstance(group_ids, str):
        group_ids = [group_ids]
    group_ids = [str(g) for g in (group_ids or []) if str(g)]
    keyword = str(query or "").strip()
    if not group_ids or not keyword:
        return []
    where, params = _where(group_ids=group_ids, keyword=keyword,
                           include_recalled=include_recalled, account_id=account_id)
    if where is None:
        return []
    sql = ("SELECT %s FROM messages WHERE %s "
           "ORDER BY sort_seq DESC, local_id DESC LIMIT ?" % (_COLUMNS, where))
    params.append(max(1, int(limit)))
    return [row_to_message(row) for row in conn.execute(sql, params).fetchall()]


def count(conn: sqlite3.Connection, group_id=None, *, keyword: str = "",
          account_id: str = "") -> int:
    where, params = _where(group_id=group_id or None, keyword=keyword,
                           include_recalled=True, account_id=account_id)
    sql = "SELECT COUNT(*) FROM messages"
    if where:
        sql += " WHERE " + where
    return int(conn.execute(sql, params).fetchone()[0] or 0)


def stats(conn: sqlite3.Connection, group_id: str, *, account_id: str = "") -> dict:
    """群的池健康度：条数/时间跨度/来源账号数/未闭合缺口数。

    account_id 非空 -> 只统计该账号来源行覆盖的消息（与 messages() 的隔离口径一致）。
    """
    group_id = str(group_id or "")
    if not group_id:
        return {}
    extra = ""
    params = [group_id]
    accts = _account_ids(account_id)
    if accts:
        extra = (" AND EXISTS (SELECT 1 FROM message_sources src "
                 "WHERE src.message_uid = messages.message_uid AND src.account_id IN ("
                 + ",".join("?" * len(accts)) + "))")
        params.extend(accts)
    row = conn.execute(
        "SELECT COUNT(*), MIN(sent_at_ms), MAX(sent_at_ms), "
        "COUNT(DISTINCT sender_id) FROM messages WHERE group_id=?" + extra,
        params).fetchone()
    src_extra = ""
    src_params = [group_id]
    if accts:
        src_extra = " AND account_id IN (" + ",".join("?" * len(accts)) + ")"
        src_params.extend(accts)
    sources = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT account_id) FROM message_sources WHERE "
        "message_uid IN (SELECT message_uid FROM messages WHERE group_id=?)"
        + src_extra,
        src_params).fetchone()
    gaps = conn.execute(
        "SELECT COUNT(*) FROM sync_gaps WHERE group_id=? AND state='open'",
        (group_id,)).fetchone()
    return {
        "group_id": group_id,
        "messages": int(row[0] or 0),
        "first_ms": int(row[1] or 0),
        "last_ms": int(row[2] or 0),
        "senders": int(row[3] or 0),
        "sources": int(sources[0] or 0),
        "accounts": int(sources[1] or 0),
        "gaps_open": int(gaps[0] or 0),
    }


def groups(conn: sqlite3.Connection) -> list:
    """池里登记的全部群（含展示名）。"""
    rows = conn.execute(
        "SELECT group_id, display_name, alias, sandbox, updated_at FROM groups "
        "ORDER BY group_id").fetchall()
    return [dict(row) for row in rows]


def groups_for(conn: sqlite3.Connection, account_id: str) -> list:
    """这个账号**能读**的群（成员关系为准，不是配置文件）。"""
    account_id = str(account_id or "")
    if not account_id:
        return []
    rows = conn.execute(
        "SELECT g.group_id, g.display_name, g.alias, g.sandbox, m.origin, m.state "
        "FROM group_memberships m JOIN groups g ON g.group_id = m.group_id "
        "WHERE m.account_id=? AND m.state='active' ORDER BY g.group_id",
        (account_id,)).fetchall()
    return [dict(row) for row in rows]


def can_read(conn: sqlite3.Connection, account_id: str, group_id: str) -> bool:
    """读池权限：该账号在该群且 state='active'（设计 §4.7）。"""
    if not account_id or not group_id:
        return False
    row = conn.execute(
        "SELECT 1 FROM group_memberships WHERE account_id=? AND group_id=? "
        "AND state='active' LIMIT 1", (str(account_id), str(group_id))).fetchone()
    return row is not None


def set_membership(conn: sqlite3.Connection, account_id: str, group_id: str, *,
                   origin: str = "config", state: str = "active", now=None) -> None:
    """登记/更新「账号在某群」（读权限的唯一来源）。同步器扫描到会话时调用。"""
    import time
    now = int(now if now is not None else time.time())
    with conn:
        conn.execute(
            "INSERT INTO group_memberships(account_id, group_id, origin, state, "
            "first_seen_at, last_seen_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(account_id, group_id) DO UPDATE SET "
            "origin=excluded.origin, state=excluded.state, "
            "last_seen_at=excluded.last_seen_at",
            (str(account_id), str(group_id), str(origin or "config"),
             str(state or "active"), now, now))


# ---------------------------------------------------------------- 页面用的小查询
def has_group_messages(conn: sqlite3.Connection, group_id: str) -> bool:
    """池里这个群**有没有任何消息**（不管哪个账号看到）。

    页面回退判据：群在池里有数据 -> 池是权威；群成员读权限可能让无标签账号
    看到 0 条，但仍**不回退旧库**（避免串号）；群在池里完全没数据 -> 才回退旧 bot.db
    （标 degraded）。
    """
    group_id = str(group_id or "")
    if not group_id:
        return False
    row = conn.execute(
        "SELECT 1 FROM messages WHERE group_id=? LIMIT 1", (group_id,)).fetchone()
    return row is not None


def group_counts(conn: sqlite3.Connection, group_ids, *,
                 account_id: str = "") -> dict:
    """一次查出多个群的条数：{group_id: count}。

    account_id 非空 -> 按来源账号过滤（跨号隔离）。
    """
    ids = [str(g) for g in (group_ids or []) if str(g)]
    if not ids:
        return {}
    sql = ("SELECT group_id, COUNT(*) FROM messages WHERE group_id IN ("
           + ",".join("?" * len(ids)) + ")")
    params = list(ids)
    accts = _account_ids(account_id)
    if accts:
        sql += (" AND EXISTS (SELECT 1 FROM message_sources src "
                "WHERE src.message_uid = messages.message_uid AND src.account_id IN ("
                + ",".join("?" * len(accts)) + "))")
        params.extend(accts)
    sql += " GROUP BY group_id"
    return {row[0]: int(row[1] or 0) for row in conn.execute(sql, params).fetchall()}


def members(conn: sqlite3.Connection, group_id: str) -> list:
    """群的成员名册（v2；按 display_name 排序）。"""
    group_id = str(group_id or "")
    if not group_id:
        return []
    rows = conn.execute(
        "SELECT group_id, wxid, display_name, group_nickname, source_account, "
        "first_seen_at, updated_at FROM group_members WHERE group_id=? "
        "ORDER BY display_name, wxid", (group_id,)).fetchall()
    return [dict(row) for row in rows]


def member_counts(conn: sqlite3.Connection, group_ids=None) -> dict:
    """一次查出多个群的成员数：{group_id: count}。群成员是群的事实，不按账号过滤。"""
    ids = [str(g) for g in (group_ids or []) if str(g)]
    if ids:
        sql = ("SELECT group_id, COUNT(*) FROM group_members WHERE group_id IN ("
               + ",".join("?" * len(ids)) + ") GROUP BY group_id")
        rows = conn.execute(sql, list(ids)).fetchall()
    else:
        rows = conn.execute(
            "SELECT group_id, COUNT(*) FROM group_members GROUP BY group_id").fetchall()
    return {row[0]: int(row[1] or 0) for row in rows}


__all__ = [
    "STORE_KEYS", "row_to_message", "messages", "recent", "search", "count",
    "stats", "groups", "groups_for", "can_read", "set_membership",
    "has_group_messages", "group_counts", "members", "member_counts",
]
