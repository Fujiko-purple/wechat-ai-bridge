# -*- coding: utf-8 -*-
"""pool/writer.py —— 把读到的消息幂等写进公共池（设计 §4.3/§4.4/§4.5.5）。

一句话
======
upsert_messages() 是同步器唯一需要的写入口：**按 message_uid 幂等**写
messages + message_sources，顺手推进 sync_cursors，返回一份统计。

语义（照设计抄，别自己发明）
==========================
1. 幂等：同一页重放不产生重复行（message_uid 主键 + ux_messages_svr 兜底）；
   内容没变时 merge_version 不涨（设计 §4.4 末段）。
2. 合并取「最完整」：空文本**不覆盖**非空；payload 合并时**旧键优先**（新键不覆盖旧值）；
   文本真的变化 -> merge_version+1，旧文本进 payload.revisions（最多 5 版）。
3. 来源全保留：一条消息被 N 个账号看到就是 N 行 message_sources
   （主键 message_uid + account_id + source_id）。
4. 无 server_id：先按 §4.3.3 做有界软匹配（同群+同发送者+同类型+±1s+同正文哈希），
   唯一命中就挂到已有 uid；命中两条不猜，按哈希建新行并记 ambiguous_match。
5. 冲突不静默：uid 已存在但 group_id 不同 -> 保留首行、记 uid_collision、本行跳过。
6. 游标与数据同事务：先写数据、后推游标；异常整页回滚（设计 §4.5.5）。

统计口径
========
    seen      本页给进来的行数
    inserted  新建的 messages 行
    existed   已存在且**内容没变**（幂等重放会全落这里）
    updated   已存在但内容/名字被合并更新
    skipped   没有安全身份 / 非法行 / uid 碰撞（明细在 skipped_reasons）
    sources   写入或刷新的 message_sources 行数
    merge_bumped  merge_version 真正 +1 的次数
    gaps_opened  本页新增的缺口条数
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time

from . import identity
from .cursors import record_gap, set_cursor
from .schema import transaction

#: 一页最多写入多少行（设计 §4.5.1：1000 行/页、每页一个短事务）
PAGE_SIZE = 1000
#: payload.revisions 最多留几版（设计 §4.4）
MAX_REVISIONS = 5


def _now(now=None) -> int:
    return int(now if now is not None else time.time())


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace").strip()
    return str(value).strip()


def _body_text(value) -> str:
    """消息正文：**不裁首尾空白**（XML/系统消息尾部有换行，裁了就与微信源不一致）。

    身份与哈希仍走 identity.normalize_text（空白归一），所以这里保留原样不会让
    message_uid 漂移；只有落库正文与源逐字一致。其它字段（发送者/kind）仍用 _text。
    """
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _json_dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)


def _json_load(value, default=None):
    if isinstance(value, dict):
        return dict(value)
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {} if default is None else default
    return parsed if isinstance(parsed, dict) else ({} if default is None else default)


def _raw_digest(msg: dict) -> str:
    try:
        blob = _json_dump(msg)
    except Exception:  # noqa: BLE001 - 审计字段不能因为奇怪对象把整页写失败
        blob = repr(msg)
    return hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()


def normalize_row(msg: dict, group_id: str) -> dict:
    """把 local_reader / Alpha / WeFlow 的行拍平成池列（不做身份判断）。"""
    sort_seq = identity.sort_seq_of(msg)
    create_time = identity.create_time_of(msg)
    sent_at_ms = sort_seq or (create_time * 1000 if create_time > 0 else 0)
    direction = _int(msg.get("direction"))
    if not direction and _int(msg.get("isSend")) == 1:
        direction = 2
    raw_text = msg.get("text")
    if raw_text in (None, ""):
        raw_text = msg.get("content")
    if raw_text in (None, ""):
        raw_text = msg.get("rawContent")
    text = _body_text(raw_text)
    payload = msg.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    state = _text(msg.get("state")) or "active"
    return {
        "group_id": group_id,
        "server_id": identity.server_id_of(msg),
        "sort_seq": sort_seq,
        "local_id": _int(msg.get("localId") if msg.get("localId") is not None
                         else msg.get("local_id")),
        "sender_id": identity.sender_id_of(msg),
        "sender_name": _text(msg.get("sender_name")
                             or (msg.get("_alpha") or {}).get("sender_name")
                             or msg.get("speaker")),
        "sent_at_ms": sent_at_ms,
        "source_type": identity.source_type_of(msg),
        "kind": _text(msg.get("kind")),
        "direction": direction,
        "text": text,
        "content_hash": identity.text_hash(text),
        "payload_json": _json_dump(payload),
        "state": state,
    }


def ensure_group(conn: sqlite3.Connection, group_id: str, *, now=None,
                 display_name: str = "") -> None:
    """确保 groups 有一行（messages.group_id 是外键，FK 打开时不能缺）。"""
    now = _now(now)
    conn.execute(
        "INSERT INTO groups(group_id, display_name, first_seen_at, updated_at) "
        "VALUES(?,?,?,?) ON CONFLICT(group_id) DO UPDATE SET "
        "updated_at=excluded.updated_at, "
        "display_name=CASE WHEN excluded.display_name<>'' THEN excluded.display_name "
        "ELSE groups.display_name END, "
        "name_updated_at=CASE WHEN excluded.display_name<>'' THEN excluded.updated_at "
        "ELSE groups.name_updated_at END",
        (_text(group_id), _text(display_name), now, now))


def _soft_match(conn: sqlite3.Connection, row: dict) -> list:
    """§4.3.3 有界软匹配：只在无 server_id、正文非空、发送者非空时做。"""
    if row["server_id"] or not row["content_hash"] or not row["sender_id"]:
        return []
    if row["sent_at_ms"] <= 0:
        return []
    window = identity.SOFT_MATCH_WINDOW_MS
    rows = conn.execute(
        "SELECT message_uid FROM messages WHERE group_id=? AND sender_id=? "
        "AND source_type=? AND sent_at_ms BETWEEN ? AND ? AND content_hash=? "
        "LIMIT 2",
        (row["group_id"], row["sender_id"], row["source_type"],
         row["sent_at_ms"] - window, row["sent_at_ms"] + window,
         row["content_hash"])).fetchall()
    return [r[0] for r in rows]


def _merge_text_and_payload(existing: dict, row: dict, now: int):
    """返回 (text, content_hash, payload_json, changed)。空值不覆盖非空。"""
    old_text = existing["text"] or ""
    new_text = row["text"] or ""
    text = new_text if new_text else old_text
    text_changed = text != old_text

    old_payload = _json_load(existing["payload_json"])
    new_payload = _json_load(row["payload_json"])
    merged = dict(old_payload)
    for key, value in new_payload.items():
        merged.setdefault(key, value)          # 旧键优先：新值不覆盖旧值
    if text_changed and old_text:
        revisions = merged.get("revisions")
        if not isinstance(revisions, list):
            revisions = []
        revisions.append({"text": old_text, "at": now})
        merged["revisions"] = revisions[-MAX_REVISIONS:]
    payload_json = _json_dump(merged)
    payload_changed = payload_json != (_json_dump(old_payload)
                                       if existing["payload_json"] else "{}")
    changed = text_changed or payload_changed
    if text:
        content_hash = identity.text_hash(text)
    else:
        content_hash = existing["content_hash"] if old_text else ""
    return text, content_hash, payload_json, changed


def _apply_row(conn: sqlite3.Connection, row: dict, account_id: str, *,
               source_id: str, now: int) -> dict:
    """写一行（消息 + 来源），返回本行结果。调用方负责事务。"""
    result = {"status": "skipped", "reason": "", "gap_id": None,
              "merge_bumped": False}
    uid_info = identity.build_uid(
        group_id=row["group_id"], server_id=row["server_id"],
        sender_id=row["sender_id"],
        create_time=(row["sent_at_ms"] // 1000 if row["sent_at_ms"] else 0),
        source_type=row["source_type"], text=row["text"])
    if uid_info is None:
        result["reason"] = "no_identity"
        return result
    uid_info = uid_info._replace(sort_seq=row["sort_seq"], local_id=row["local_id"])

    uid = uid_info.uid
    basis = uid_info.basis
    ambiguous = []
    # ---- 无 server_id 的软匹配（§4.3.3）--------------------------------
    if basis == identity.BASIS_HASH:
        candidates = _soft_match(conn, row)
        if len(candidates) == 1 and candidates[0] != uid:
            uid = candidates[0]
            basis = identity.BASIS_SOFT
        elif len(candidates) >= 2:
            ambiguous = candidates

    existing = conn.execute(
        "SELECT message_uid, group_id, text, content_hash, payload_json, "
        "sender_name, state, merge_version FROM messages WHERE message_uid=?",
        (uid,)).fetchone()

    if existing is not None and existing["group_id"] != row["group_id"]:
        # 全局主键 svr:X 撞到别的群：保留首行、记账、不覆盖（设计 §4.3.4）
        gap = record_gap(
            conn, account_id, row["group_id"], "uid_collision",
            from_sort_seq=row["sort_seq"], to_sort_seq=row["sort_seq"],
            from_local_id=row["local_id"], to_local_id=row["local_id"],
            note="uid=%s 已属于群 %s，本行来自群 %s"
                 % (uid, existing["group_id"], row["group_id"]),
            detected_by="writer")
        result.update({"reason": "uid_collision", "gap_id": gap})
        return result

    if existing is None:
        if ambiguous:
            # 只有「真的新建了第二行」才记歧义缺口 —— 重放同一页不该刷缺口
            gap = record_gap(
                conn, account_id, row["group_id"], "ambiguous_match",
                from_sort_seq=row["sort_seq"], to_sort_seq=row["sort_seq"],
                from_local_id=row["local_id"], to_local_id=row["local_id"],
                note="软匹配命中 %d 条：%s" % (len(ambiguous), ambiguous),
                detected_by="writer")
            result["gap_id"] = gap
            result["ambiguous"] = True
        conn.execute(
            "INSERT INTO messages(message_uid, group_id, server_id, sort_seq, "
            "local_id, sender_id, sender_name, sent_at_ms, source_type, kind, "
            "direction, text, content_hash, payload_json, account_first_seen, "
            "merge_version, state, first_seen_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (uid, row["group_id"], row["server_id"], row["sort_seq"],
             row["local_id"], row["sender_id"], row["sender_name"],
             row["sent_at_ms"], row["source_type"], row["kind"],
             row["direction"], row["text"], row["content_hash"],
             row["payload_json"], account_id, 1, row["state"], now, now))
        result["status"] = "inserted"
    else:
        text, content_hash, payload_json, changed = _merge_text_and_payload(
            existing, row, now)
        name = existing["sender_name"] or row["sender_name"]
        name_filled = (not existing["sender_name"]) and bool(row["sender_name"])
        state = row["state"] if row["state"] and row["state"] != "active" \
            else (existing["state"] or "active")
        if changed or name_filled or state != existing["state"]:
            bump = 1 if changed else 0
            conn.execute(
                "UPDATE messages SET text=?, content_hash=?, payload_json=?, "
                "sender_name=?, state=?, merge_version=merge_version+?, updated_at=? "
                "WHERE message_uid=?",
                (text, content_hash, payload_json, name, state, bump, now, uid))
            result["status"] = "updated"
            result["merge_bumped"] = bool(bump)
        else:
            result["status"] = "existed"

    # ---- 来源行（谁在哪个库的哪一行看到它）----------------------------
    conn.execute(
        "INSERT INTO message_sources(message_uid, account_id, source_id, local_id, "
        "server_id, sort_seq, content_hash, raw_digest, first_seen_at, last_seen_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(message_uid, account_id, source_id) "
        "DO UPDATE SET local_id=excluded.local_id, server_id=excluded.server_id, "
        "sort_seq=excluded.sort_seq, content_hash=excluded.content_hash, "
        "raw_digest=excluded.raw_digest, last_seen_at=excluded.last_seen_at",
        (uid, account_id, _text(source_id), row["local_id"], row["server_id"],
         row["sort_seq"], row["content_hash"], row.get("raw_digest", ""),
         now, now))
    result["source_written"] = True
    result["uid"] = uid
    result["basis"] = basis
    return result


def upsert_messages(conn: sqlite3.Connection, group_id: str, messages, account_id: str,
                    *, source_id: str = "", now=None, advance_cursor: bool = True,
                    display_name: str = "", probe_local_id=None) -> dict:

    group_id = _text(group_id)
    account_id = _text(account_id)
    if not group_id:
        raise ValueError("upsert_messages 需要 group_id")
    if not account_id:
        raise ValueError("upsert_messages 需要 account_id")
    rows = list(messages or [])
    now = _now(now)
    stats = {
        "group_id": group_id, "account_id": account_id, "source_id": _text(source_id),
        "seen": len(rows), "inserted": 0, "existed": 0, "updated": 0,
        "skipped": 0, "sources": 0, "merge_bumped": 0, "gaps_opened": 0,
        "skipped_reasons": {},
    }
    # 游标是 (sort_seq, local_id) 二元组：必须取**同一个行**上的最大键，
    # 不能分别取 max(sort_seq) 和 max(local_id)（补发消息会让 local_id 更大、
    # sort_seq 更早，拆开取会推出一个实际不存在的游标位置）。
    max_key = (0, 0)
    with transaction(conn):
        if rows:
            ensure_group(conn, group_id, now=now, display_name=display_name)
        for msg in rows:
            if not isinstance(msg, dict):
                stats["skipped"] += 1
                stats["skipped_reasons"]["invalid"] = \
                    stats["skipped_reasons"].get("invalid", 0) + 1
                continue
            row = normalize_row(msg, group_id)
            row["raw_digest"] = _raw_digest(msg)
            result = _apply_row(conn, row, account_id, source_id=source_id, now=now)
            status = result["status"]
            if status == "inserted":
                stats["inserted"] += 1
            elif status == "updated":
                stats["updated"] += 1
                stats["existed"] += 1
            elif status == "existed":
                stats["existed"] += 1
            else:
                stats["skipped"] += 1
                reason = result.get("reason") or "unknown"
                stats["skipped_reasons"][reason] = \
                    stats["skipped_reasons"].get(reason, 0) + 1
            if result.get("merge_bumped"):
                stats["merge_bumped"] += 1
            if result.get("gap_id"):
                stats["gaps_opened"] += 1
            if result.get("source_written"):
                stats["sources"] += 1
            if status in ("inserted", "updated", "existed"):
                key = (row["sort_seq"], row["local_id"])
                if key > max_key:
                    max_key = key

        if advance_cursor and (max_key[0] or max_key[1]
                               or probe_local_id is not None):
            fields = {"last_scan_at": now, "last_scan_rows": len(rows)}
            if probe_local_id is not None:
                fields["last_probe_local_id"] = _int(probe_local_id)
            # 回放旧页（backfill 重跑）会让本页最大键小于游标：游标不动，
            # 但这是正常现象，不刷 cursor_regression 缺口（那由同步器判）。
            stats["cursor"] = set_cursor(
                conn, account_id, group_id,
                sort_seq=max_key[0] or None, local_id=max_key[1] or None,
                record_regression=False, **fields)
        else:
            stats["cursor"] = None
    return stats


def upsert_members(conn: sqlite3.Connection, group_id: str, members,
                   account_id: str, *, now=None) -> dict:
    """幂等写群成员名册（v2：给 /api/groups 的「群成员数」用）。

    - 主键 (group_id, wxid)：重跑同一份名册不产生重复行；
    - 群成员是**群的事实**，不按账号复制；source_account 只记「谁同步进来的」；
    - 空 wxid 的行跳过（WeChat 的 chatroom_member 偶尔有脏行）。
    返回 {"seen", "inserted", "updated", "unchanged", "skipped"}。
    """
    group_id = _text(group_id)
    if not group_id:
        raise ValueError("upsert_members 需要 group_id")
    rows = list(members or [])
    now = _now(now)
    stats = {"group_id": group_id, "seen": len(rows), "inserted": 0,
             "updated": 0, "unchanged": 0, "skipped": 0}
    with transaction(conn):
        ensure_group(conn, group_id, now=now)
        for item in rows:
            if not isinstance(item, dict):
                stats["skipped"] += 1
                continue
            wxid = _text(item.get("wxid") or item.get("username")
                         or item.get("userName") or item.get("sender_id"))
            if not wxid:
                stats["skipped"] += 1
                continue
            name = _text(item.get("display_name") or item.get("displayName"))
            nick = _text(item.get("group_nickname") or item.get("groupNickname"))
            if not name:
                name = nick or wxid
            existing = conn.execute(
                "SELECT display_name, group_nickname, source_account FROM group_members "
                "WHERE group_id=? AND wxid=?", (group_id, wxid)).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO group_members(group_id, wxid, display_name, "
                    "group_nickname, source_account, first_seen_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (group_id, wxid, name, nick, _text(account_id), now, now))
                stats["inserted"] += 1
            elif (existing["display_name"] != name
                  or existing["group_nickname"] != nick
                  or existing["source_account"] != _text(account_id)):
                conn.execute(
                    "UPDATE group_members SET display_name=?, group_nickname=?, "
                    "source_account=?, updated_at=? WHERE group_id=? AND wxid=?",
                    (name, nick, _text(account_id), now, group_id, wxid))
                stats["updated"] += 1
            else:
                stats["unchanged"] += 1
    return stats


__all__ = ["PAGE_SIZE", "MAX_REVISIONS", "normalize_row", "ensure_group",
           "upsert_messages", "upsert_members"]
