# -*- coding: utf-8 -*-

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from contextlib import contextmanager

from . import cursors, query, schema, writer, zstd

#: 一页读取+写入的行数（设计 §4.5.1 给的是 100~1000；默认 500）
PAGE_SIZE = 500
#: 冷启动 hot_days（写进 sync_cursors.hot_days，供阶段 3 的热区策略用）
DEFAULT_HOT_DAYS = 7
#: 单轮 backfill 的页预算（设计 §4.5.1：每轮 200 页 * 1000 行）
BACKFILL_PAGE_BUDGET = 200

DEFAULT_SOURCE_ID = "local"

TABLE_PREFIX = "Msg_"
#: 正文开头的发送者前缀（与 local_reader._row 同一条正则）
SENDER_PREFIX_RE = re.compile(r"^(wxid_[0-9A-Za-z]+|[0-9]+@chatroom|gh_[0-9A-Za-z]+):\n")

#: 行源可抛的「读不了」原因（映射到 sync_gaps.reason 的稳定字符串）
SOURCE_REASONS = ("key_missing", "table_missing", "shard_missing", "read_failed")


class SyncError(RuntimeError):
    """同步器自身的错误（参数/状态）。"""


class RowError(ValueError):
    """单行数据不可用（缺键/类型不对）。只跳过这一行，不中断本页。"""


class SourceUnavailable(SyncError):
    """行源不可读（缺 key / 缺表 / 缺分片）。带稳定 reason。"""

    def __init__(self, reason, message="", *, detail=None):
        self.reason = reason if reason in SOURCE_REASONS else "read_failed"
        self.detail = dict(detail or {})
        super().__init__(message or self.reason)


# ---------------------------------------------------------------- 小工具
def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _merge_reason(bucket: dict, key: str, count: int = 1) -> None:
    bucket[key] = int(bucket.get(key, 0)) + int(count)


def _account_id(account) -> str:
    """account 可以是 account_id 字符串，也可以是任一有 .id 的对象（accounts.Account）。"""
    if account is None:
        return ""
    if isinstance(account, str):
        return account.strip()
    for name in ("id", "account_id", "accountId"):
        value = getattr(account, name, "")
        if _text(value):
            return _text(value)
    if isinstance(account, dict):
        for name in ("id", "account_id"):
            value = account.get(name)
            if _text(value):
                return _text(value)
    return ""


def data_dir_from_location(location) -> str:

    raw = _text(location)
    if not raw:
        return ""
    path = os.path.abspath(os.path.expanduser(raw))
    if os.path.basename(path).lower() == "db_storage":
        return path
    nested = os.path.join(path, "db_storage")
    if os.path.isdir(nested):
        return nested
    return path


def load_account(account_id, *, registry_path=None) -> dict:
    """从 accounts.json 解析账号（读不到 -> {}，绝不抛）。

    返回原始 dict（含 subject_id / sources / display_name）；id 由
    accounts.aliases.resolve_id 解析（支持 brother 这类旧短名）。
    """
    account_id = _text(account_id)
    if not account_id:
        return {}
    try:
        from accounts import aliases as _aliases
        accounts = _aliases.load_accounts(registry_path)
        rid = _aliases.resolve_id(account_id, registry_path=registry_path) or account_id
    except Exception:              # noqa: BLE001 - CLI 不能因为注册表坏了就崩
        return {}
    raw = accounts.get(rid)
    if not isinstance(raw, dict):
        raw = accounts.get(account_id)
    if not isinstance(raw, dict):
        return {}
    out = dict(raw)
    out.setdefault("id", rid)
    return out


def table_name_for(group_id: str) -> str:

    return TABLE_PREFIX + hashlib.md5(_text(group_id).encode("utf-8")).hexdigest()


def _savepoint_name(group_id: str) -> str:
    """SAVEPOINT 名只留安全字符（群 id 里可能有 @，不能直接拼 SQL）。"""
    digest = hashlib.sha1(_text(group_id).encode("utf-8")).hexdigest()[:12]
    return "pool_sync_%s" % digest


@contextmanager
def _savepoint(conn: sqlite3.Connection, name: str):
    """群级事务边界。

    用 SAVEPOINT 而不是 with conn：外层 with conn 会 COMMIT 掉调用方已经开着的
    事务；SAVEPOINT 是嵌套安全的。pool 里的写入口用 schema.transaction()（已经
    开着事务就复用），所以在 savepoint 里写不会提前提交 —— 整群异常时
    ROLLBACK TO 能真的把这一群的写入全部退掉。
    """
    conn.execute("SAVEPOINT %s" % name)
    try:
        yield conn
    except BaseException:
        try:
            conn.execute("ROLLBACK TO %s" % name)
            conn.execute("RELEASE %s" % name)
        except sqlite3.Error:
            pass
        raise
    else:
        conn.execute("RELEASE %s" % name)


def classify_error(exc) -> str:
    """异常 -> sync_gaps.reason（只认 §4.6.2 的稳定码）。"""
    if isinstance(exc, SourceUnavailable):
        return exc.reason
    text = str(exc).lower()
    if "no such table" in text:
        return "table_missing"
    if "没有" in text and "key" in text:
        return "key_missing"
    if "key" in text and ("salt=" in text or "缺少" in text or "missing" in text):
        return "key_missing"
    if ("malformed" in text or "not a database" in text
            or "file is encrypted" in text or "database disk image" in text):
        return "sqlite_corrupt"
    return "read_failed"


# ---------------------------------------------------------------- 行 -> 消息
def _content_bytes(value):
    if value is None:
        return b""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8", "replace")
    raise RowError("message_content 类型不支持：%s" % type(value).__name__)


def _strip_sender_prefix(text: str):
    """去掉正文开头的 wxid_x:\\n；返回 (正文, 前缀里的发送者)。"""
    if not text:
        return "", ""
    match = SENDER_PREFIX_RE.match(text)
    if not match:
        return text, ""
    return text[match.end():], match.group(1)


def decode_raw(raw: dict):
    """raw.content -> (正文, 解码状态, zstd 状态计数键, 前缀发送者)。

    ctype=4 或魔术字节是 zstd 帧 -> 走 pool.zstd；其余按 UTF-8 明文。
    zstd 解不出来时返回空串（**不抛**），调用方仍会把消息行写进池。
    """
    blob = raw.get("content")
    ctype = _int(raw.get("ctype"))
    payload = _content_bytes(blob)
    compressed = (ctype == 4) or zstd.is_zstd(payload)
    if compressed and payload:
        info = zstd.decode_with_status(payload, ctype)
        status = _text(info.get("status")) or "zstd_failed"
        text = info.get("text") or ""
        if status == "zstd":
            kind = "zstd_ok"
        elif status in ("zstd_failed", "too_large", "no_backend"):
            kind = "zstd_failed"
        else:
            kind = "zstd_ok"
        text, prefix = _strip_sender_prefix(text)
        return text, status, kind, prefix
    text = payload.decode("utf-8", "replace") if payload else ""
    text, prefix = _strip_sender_prefix(text)
    return text, ("plain" if payload else "empty"), "plain", prefix


def message_from_raw(raw: dict, group_id: str):
    """一行 raw -> (local_reader 形状的 msg, 解码状态, 计数键)。

    抛 RowError 表示这一行不能要（缺键/类型错），调用方跳过并记缺口。
    """
    if not isinstance(raw, dict):
        raise RowError("行不是 dict：%s" % type(raw).__name__)
    local_id = _int(raw.get("local_id"))
    sort_seq = _int(raw.get("sort_seq"))
    if local_id <= 0 and sort_seq <= 0:
        raise RowError("行既没有 local_id 也没有 sort_seq，无法 keyset 翻页")
    create_time = _int(raw.get("create_time")) or (sort_seq // 1000 if sort_seq else 0)
    if not sort_seq:
        sort_seq = create_time * 1000
    text, status, kind, prefix = decode_raw(raw)
    sender = _text(raw.get("sender_id")) or prefix
    sender_name = _text(raw.get("sender_name")) or sender
    direction = _int(raw.get("direction"))
    if not direction and _int(raw.get("is_send") or raw.get("isSend")) == 1:
        direction = 2
    msg = {
        "conversation_id": _text(raw.get("conversation_id")) or group_id,
        "sender_id": sender,
        "sender_name": sender_name,
        "senderUsername": sender,
        "text": text,
        "content": text,
        "rawContent": text,
        "kind": _text(raw.get("kind")),
        "direction": direction,
        "localId": local_id,
        "serverId": _text(raw.get("server_id")),
        "localType": _int(raw.get("local_type")),
        "createTime": create_time,
        "sortSeq": sort_seq,
        "isSend": 1 if direction == 2 else 0,
    }
    if status in ("zstd_failed", "too_large", "no_backend"):
        # 解压失败留痕：pool.messages.payload_json 里能查到（不影响正文合并）
        msg["payload"] = {"decode_status": status}
    return msg, status, kind


def _page_key(rows) -> tuple:
    """一页的 keyset 上界：本页最大的 (sort_seq, local_id)。

    单行取值炸了也不许把整页带走（坏行由 _prepare_page 跳过并记账）。
    """
    best = (0, 0)
    for raw in rows:
        try:
            key = (_int(raw.get("sort_seq")), _int(raw.get("local_id")))
        except Exception:          # noqa: BLE001 - 连取值都炸的行直接跳过
            continue
        if key > best:
            best = key
    return best


# ---------------------------------------------------------------- 统计
def _new_stats(kind: str, account_id: str) -> dict:

    return {
        "kind": kind,
        "account_id": account_id,
        "groups": 0,
        "groups_ok": 0,
        "groups_failed": 0,
        "pages": 0,
        "seen": 0,
        "inserted": 0,
        "existed": 0,
        "updated": 0,
        "skipped": 0,
        "sources": 0,
        "merge_bumped": 0,
        "gaps_opened": 0,
        "zstd_attempted": 0,
        "zstd_ok": 0,
        "zstd_failed": 0,
        "plain": 0,
        "members_seen": 0,
        "members_written": 0,
        "skipped_reasons": {},
        "per_group": [],
        "errors": [],
        "elapsed": 0.0,
        "elapsed_ms": 0,
    }


def _new_group_stats(group_id: str, mode: str) -> dict:
    return {
        "group_id": group_id, "mode": mode, "ok": False, "error": "",
        "error_kind": "", "pages": 0, "seen": 0, "inserted": 0, "existed": 0,
        "updated": 0, "skipped": 0, "sources": 0, "gaps_opened": 0,
        "zstd_attempted": 0, "zstd_ok": 0, "zstd_failed": 0, "plain": 0,
        "members_seen": 0, "members_written": 0, "members_inserted": 0,
        "members_updated": 0, "warnings": [],
        "skipped_reasons": {}, "backfill_done": 0, "probe_skipped": False,
        "cursor_before": [0, 0], "cursor_after": [0, 0], "elapsed": 0.0,
    }


def _merge_stats(total: dict, group: dict) -> None:
    for key in ("pages", "seen", "inserted", "existed", "updated", "skipped",
                "sources", "merge_bumped", "gaps_opened", "zstd_attempted",
                "zstd_ok", "zstd_failed", "plain", "members_seen",
                "members_written", "members_inserted", "members_updated"):
        if key in group:
            total[key] = int(total.get(key, 0)) + int(group.get(key, 0) or 0)
    for reason, count in (group.get("skipped_reasons") or {}).items():
        _merge_reason(total["skipped_reasons"], reason, count)
    total["per_group"].append(group)
    total["groups"] += 1
    if group.get("ok"):
        total["groups_ok"] += 1
    else:
        total["groups_failed"] += 1
        total["errors"].append({"group_id": group.get("group_id"),
                                "kind": group.get("error_kind"),
                                "error": group.get("error")})


def _merge_writer(total: dict, stats: dict) -> None:
    """把 writer.upsert_messages 的返回并入统计（seen 由同步器自己算）。"""
    for key in ("inserted", "existed", "updated", "skipped", "sources",
                "merge_bumped", "gaps_opened"):
        total[key] = int(total.get(key, 0)) + int(stats.get(key, 0) or 0)
    for reason, count in (stats.get("skipped_reasons") or {}).items():
        _merge_reason(total["skipped_reasons"], reason, count)


# ---------------------------------------------------------------- 页写入
def _write_page(conn, group_id, msgs, account_id, *, out, ctx, page_key,
                page_rows, probe, now) -> None:
    """写一页 + 在同一事务里推进游标（设计 §4.5.5）。

    游标推到「本页最后一个键」，而不是「本页写成功的最大键」：被跳过/写失败的
    行已经记进缺口账本，游标停在它们前面只会让下一轮反复重读同一页。
    """
    log = writer.upsert_messages(
        conn, group_id, msgs, account_id,
        source_id=ctx.get("source_id") or DEFAULT_SOURCE_ID,
        advance_cursor=False,
        display_name=ctx.get("display_name") or "",
        now=now)
    _merge_writer(out, log)
    cursors.set_cursor(
        conn, account_id, group_id,
        sort_seq=page_key[0], local_id=page_key[1],
        last_probe_local_id=probe, last_scan_at=int(now),
        last_scan_rows=int(page_rows))


def _write_page_resilient(conn, group_id, msgs, account_id, *, out, ctx,
                          page_key, page_rows, probe, now) -> None:
    """整页写失败时退化为逐行写（隔离坏行），单行失败只跳这一行。

    整页写包在自己的 savepoint 里：失败时先把这一页的**半截写入**退掉，再逐行重试
    （writer 内部用的是 schema.transaction()，它「已有事务就复用」，不会替我们
    回滚，所以这里必须自己给一页的原子性）。
    """
    page_sp = "pool_sync_page_" + hashlib.sha1(
        ("%s|%s|%s" % (group_id, page_key[0], page_key[1])).encode("utf-8")
    ).hexdigest()[:12]
    try:
        with _savepoint(conn, page_sp):
            _write_page(conn, group_id, msgs, account_id, out=out, ctx=ctx,
                        page_key=page_key, page_rows=page_rows, probe=probe,
                        now=now)
        return
    except sqlite3.OperationalError:
        raise                      # 锁/磁盘这类是环境问题：整群回滚，下一轮再试
    except (sqlite3.IntegrityError, sqlite3.ProgrammingError, RowError,
            TypeError, ValueError, OverflowError):
        pass                       # 数据问题：逐行隔离（页内半截写入已回滚）

    for msg in msgs:
        name = "pool_sync_row_" + hashlib.sha1(
            ("%s|%s|%s" % (group_id, msg.get("localId"), msg.get("sortSeq")))
            .encode("utf-8")).hexdigest()[:12]
        try:
            with _savepoint(conn, name):
                _write_page(conn, group_id, [msg], account_id, out=out,
                            ctx=ctx, page_key=page_key, page_rows=1,
                            probe=probe, now=now)
        except sqlite3.OperationalError:
            raise
        except Exception as exc:   # noqa: BLE001 - 单行失败不许拖垮整页
            out["skipped"] += 1
            _merge_reason(out["skipped_reasons"], "write_error")
            _record_row_gap(conn, account_id, group_id, msg,
                            "write_error: %s: %s" % (type(exc).__name__, exc))


def _record_row_gap(conn, account_id, group_id, msg, note) -> None:
    """单消息失败 -> 一条 read_failed 缺口（设计 §4.6.2）。"""
    try:
        sort_seq = _int((msg or {}).get("sortSeq"))
        local_id = _int((msg or {}).get("localId"))
    except Exception:              # noqa: BLE001 - 连取值都炸的行，位置记 0 即可
        sort_seq, local_id = 0, 0
    try:
        cursors.record_gap(
            conn, account_id, group_id, "read_failed",
            from_sort_seq=sort_seq, to_sort_seq=sort_seq,
            from_local_id=local_id, to_local_id=local_id,
            note=_text(note)[:400], detected_by="sync")
    except Exception:              # noqa: BLE001 - 记账失败不许中断同步
        pass


# ---------------------------------------------------------------- 单群同步
def _sessions_map(source) -> dict:
    """source.sessions() -> {group_id: session_row}（读失败返回空字典）。"""
    mapping = {}
    try:
        rows = source.sessions() or []
    except Exception:              # noqa: BLE001 - 会话读不到不该让整轮失败
        return mapping
    for row in rows:
        if not isinstance(row, dict):
            continue
        gid = _text(row.get("id") or row.get("talker") or row.get("username"))
        if gid:
            mapping[gid] = row
    return mapping


def _is_group_session(row) -> bool:
    if not isinstance(row, dict):
        return False
    if row.get("is_group") is not None:
        return bool(row.get("is_group"))
    gid = _text(row.get("id") or row.get("talker") or row.get("username"))
    return gid.endswith("@chatroom")


def _resolve_groups(source, groups, sessions=None) -> list:
    """把 groups 参数规整成 [(group_id, session_row|None)]。

    - None  -> 用 SessionTable 里的群会话（设计 §4.5.1：唯一权威源）
    - list[str] -> 直接当群 id（会话行从 sessions 里补）
    - list[dict] -> 当会话行用（带 last_msg_locald_id 的水位）
    """
    mapping = dict(sessions or {})
    if groups is None:
        return [(gid, row) for gid, row in sorted(mapping.items())
                if _is_group_session(row)]
    out = []
    seen = set()
    for item in groups:
        if isinstance(item, dict):
            gid = _text(item.get("id") or item.get("talker")
                        or item.get("username") or item.get("group_id"))
            session = item
        else:
            gid = _text(item)
            session = mapping.get(gid)
        if not gid or gid in seen:
            continue
        seen.add(gid)
        out.append((gid, session))
    return out


def _sync_group_inner(conn, account_id, group_id, mode, *, ctx, session, out) -> None:
    source = ctx["source"]
    now = ctx["now"]
    page_size = max(1, int(ctx.get("page_size") or PAGE_SIZE))
    max_pages = max(1, int(ctx.get("max_pages") or BACKFILL_PAGE_BUDGET))
    hot_days = int(ctx.get("hot_days") or DEFAULT_HOT_DAYS)

    watermark = cursors.watermark_from_session(session or {})
    watermark["group_id"] = group_id
    probe = _int(watermark.get("last_probe_local_id"))

    cursor = cursors.get_cursor(conn, account_id, group_id)
    out["cursor_before"] = [int(cursor["sort_seq"]), int(cursor["local_id"])]

    if mode == "incremental":
        if not cursor.get("exists"):
            # 没游标就没有「之后」：退回冷启动语义，别从 0 开始假装增量
            mode = "cold"
            out["mode"] = mode
        elif int(cursor.get("backfill_done") or 0) and not cursors.probe_changed(
                conn, account_id, group_id, watermark):
            out["probe_skipped"] = True
            out["ok"] = True
            out["backfill_done"] = int(cursor.get("backfill_done") or 0)
            out["cursor_after"] = out["cursor_before"]
            return

    if mode == "cold":
        # 段 1：用 SessionTable.last_msg_locald_id / sort_timestamp 定水位（只当
        # 探测水位，不当游标）；已有游标时只刷新水位，不倒退（可断点续跑）。
        cursors.seed_cursor_from_watermark(conn, account_id, group_id, watermark,
                                           hot_days=hot_days)
        cursor = cursors.get_cursor(conn, account_id, group_id)
    after = cursors.cursor_key(cursor)

    exhausted = False
    pages = 0
    while pages < max_pages:
        rows = list(source.iter_raw(group_id, after=after, limit=page_size))
        if not rows:
            exhausted = True
            break
        pages += 1
        out["pages"] += 1
        out["seen"] += len(rows)
        msgs, _skipped = _prepare_page(conn, account_id, group_id, rows, out)
        key = _page_key(rows)
        if key <= after:
            # 行源没按 keyset 推进：宁可停也不许死循环
            raise SyncError("行源没有推进游标：after=%s page_key=%s" % (after, key))
        if msgs:
            _write_page_resilient(conn, group_id, msgs, account_id, out=out,
                                  ctx=ctx, page_key=key, page_rows=len(rows),
                                  probe=probe, now=now)
        else:
            # 整页都被跳过：仍要推进游标，否则下一轮重读同一页（缺口已记账）
            cursors.set_cursor(conn, account_id, group_id,
                               sort_seq=key[0], local_id=key[1],
                               last_probe_local_id=probe, last_scan_at=int(now),
                               last_scan_rows=len(rows))
        after = key
        if len(rows) < page_size:
            exhausted = True
            break

    if exhausted:
        # 「游标之后没有更多行」= 历史已补齐（cold 的段 2 / incremental 追平都算）
        cursors.set_cursor(conn, account_id, group_id, allow_regression=True,
                           backfill_done=1,
                           backfill_sort_seq=after[0], backfill_local_id=after[1],
                           last_probe_local_id=probe, last_scan_at=int(now))
    elif not exhausted and mode == "cold":
        cursors.record_gap(
            conn, account_id, group_id, "backfill_incomplete",
            from_sort_seq=after[0], to_sort_seq=after[0],
            from_local_id=after[1], to_local_id=after[1],
            note="本轮页预算 %d 页用尽，未补齐（下一轮从游标续跑）" % max_pages,
            detected_by="sync")
        out["gaps_opened"] += 1

    final = cursors.get_cursor(conn, account_id, group_id)
    out["cursor_after"] = [int(final["sort_seq"]), int(final["local_id"])]
    out["backfill_done"] = int(final.get("backfill_done") or 0)


def _prepare_page(conn, account_id, group_id, rows, out):
    """raw 页 -> (可写的 msg 列表, 跳过行数)；坏行当场记缺口。"""
    msgs = []
    skipped = 0
    for raw in rows:
        try:
            msg, _status, kind = message_from_raw(raw, group_id)
        except RowError as exc:
            skipped += 1
            out["skipped"] += 1
            _merge_reason(out["skipped_reasons"], "invalid_row")
            _record_row_gap(conn, account_id, group_id,
                            raw if isinstance(raw, dict) else {}, exc)
            continue
        except Exception as exc:   # noqa: BLE001 - 单行异常不许中断本页
            skipped += 1
            out["skipped"] += 1
            _merge_reason(out["skipped_reasons"], "row_error")
            _record_row_gap(conn, account_id, group_id,
                            raw if isinstance(raw, dict) else {}, exc)
            continue
        if kind in ("zstd_ok", "zstd_failed"):
            out["zstd_attempted"] += 1
        out[kind] = int(out.get(kind, 0)) + 1
        msgs.append(msg)
    return msgs, skipped


def _run_group(conn, account_id, group_id, mode, *, ctx, session) -> dict:

    out = _new_group_stats(group_id, mode)
    started = time.perf_counter()
    savepoint = _savepoint_name(group_id)
    try:
        with _savepoint(conn, savepoint):
            _sync_group_inner(conn, account_id, group_id, mode, ctx=ctx,
                              session=session, out=out)
        out["ok"] = True
        if (ctx.get("register_membership") and out["seen"]
                and not conn.in_transaction):
            # 会话扫描到的群就是「这个号在这个群里」（读权限的唯一来源，§4.7）。
            # 必须在事务外调用：query.set_membership 用的是 with conn（会提交），
            # 在 savepoint 里调用会把整群事务提前提交掉。
            try:
                query.set_membership(conn, account_id, group_id,
                                     origin=ctx.get("membership_origin")
                                     or "session_scan", now=ctx["now"])
            except Exception:      # noqa: BLE001 - 登记失败不影响已写入的数据
                pass
    except Exception as exc:       # noqa: BLE001 - 群级失败不中断整轮
        out["ok"] = False
        out["error"] = "%s: %s" % (type(exc).__name__, exc)
        out["error_kind"] = classify_error(exc)
        out["cursor_after"] = out["cursor_before"]
        try:
            cursors.record_gap(
                conn, account_id, group_id, out["error_kind"],
                from_sort_seq=out["cursor_before"][0],
                to_sort_seq=out["cursor_before"][0],
                from_local_id=out["cursor_before"][1],
                to_local_id=out["cursor_before"][1],
                note=("sync %s 失败（已回滚本群事务）：%s" % (mode, out["error"]))[:400],
                detected_by="sync")
            out["gaps_opened"] += 1
        except Exception:          # noqa: BLE001 - 记账失败也要把错误报上去
            pass
    out["elapsed"] = round(time.perf_counter() - started, 3)
    return out


def _sync_members(conn, account_id, group_id, source, out, now) -> None:
    """把群成员名册写进池（v2；失败只记 warning，绝不影响消息同步）。"""
    fn = getattr(source, "group_members", None)
    out.setdefault("members_seen", 0)
    out.setdefault("members_written", 0)
    if not callable(fn):
        return
    try:
        rows = list(fn(group_id) or [])
    except Exception as exc:       # noqa: BLE001 - 名册是附加信息
        out.setdefault("warnings", []).append("members: %s: %s"
                                              % (type(exc).__name__, exc))
        return
    out["members_seen"] = len(rows)
    if not rows:
        return
    try:
        stats = writer.upsert_members(conn, group_id, rows, account_id, now=now)
        out["members_written"] = stats["inserted"] + stats["updated"]
        out["members_inserted"] = stats["inserted"]
        out["members_updated"] = stats["updated"]
    except Exception as exc:       # noqa: BLE001
        out.setdefault("warnings", []).append("members: %s: %s"
                                              % (type(exc).__name__, exc))


def _sync(conn, account, groups, *, mode, source=None, sessions=None,
          page_size=PAGE_SIZE, max_pages=BACKFILL_PAGE_BUDGET,
          hot_days=DEFAULT_HOT_DAYS, source_id=DEFAULT_SOURCE_ID,
          register_membership=True, membership_origin="session_scan",
          sync_members=True, now=None) -> dict:
    account_id = _account_id(account)
    if not account_id:
        raise SyncError("需要 account（account_id 字符串或带 .id 的账号对象）")
    src = source if source is not None else open_source(account)
    own_source = source is None
    stats = _new_stats(mode, account_id)
    started = time.perf_counter()
    try:
        # 调用方给了 sessions 就用它（不再多读一次 SessionTable），否则现查
        sess_map = dict(sessions) if sessions is not None else _sessions_map(src)
        pairs = _resolve_groups(src, groups, sess_map)
        # 注意：groups 计数由 _merge_stats 累加，这里不预置（否则会翻倍）
        ctx = {"source": src, "page_size": page_size, "max_pages": max_pages,
               "hot_days": hot_days, "source_id": source_id,
               "register_membership": register_membership,
               "membership_origin": membership_origin,
               "now": int(now if now is not None else time.time()),
               "display_name": ""}
        for gid, session in pairs:
            ctx["display_name"] = _text((session or {}).get("name")
                                        or (session or {}).get("display_name"))
            out = _run_group(conn, account_id, gid, mode, ctx=ctx, session=session)
            if sync_members and out.get("ok"):
                _sync_members(conn, account_id, gid, src, out, ctx["now"])
            _merge_stats(stats, out)
    finally:
        if own_source:
            try:
                src.close()
            except Exception:      # noqa: BLE001 - 关闭失败不改变结果
                pass
    stats["elapsed"] = round(time.perf_counter() - started, 3)
    stats["elapsed_ms"] = int(round(stats["elapsed"] * 1000))
    return stats


# ---------------------------------------------------------------- 对外接口
def cold_start(conn, account, groups=None, *, source=None, page_size=PAGE_SIZE,
               max_pages=BACKFILL_PAGE_BUDGET, hot_days=DEFAULT_HOT_DAYS,
               source_id=DEFAULT_SOURCE_ID, sessions=None,
               register_membership=True, sync_members=True, now=None) -> dict:
    """冷启动：① SessionTable 水位 seed 游标 ② keyset 正向补齐历史。

    - 可断点续跑：游标每页推进一次，中途停掉/页预算用尽，下次从游标继续；
    - 补齐时置 backfill_done=1；页预算用尽记 backfill_incomplete 缺口；
    - groups 见 _resolve_groups（None = SessionTable 里的全部群）。
    """
    return _sync(conn, account, groups, mode="cold", source=source,
                 sessions=sessions, page_size=page_size, max_pages=max_pages,
                 hot_days=hot_days, source_id=source_id,
                 register_membership=register_membership,
                 sync_members=sync_members, now=now)


def incremental(conn, account, groups=None, *, source=None, page_size=PAGE_SIZE,
                max_pages=BACKFILL_PAGE_BUDGET, hot_days=DEFAULT_HOT_DAYS,
                source_id=DEFAULT_SOURCE_ID, sessions=None,
                register_membership=True, sync_members=True, now=None) -> dict:
    """单轮增量：读游标之后的消息 -> 写池 -> 更新游标。

    供 fs.watch 事件或 30s 轮询调用（阶段 3 的调度器）。
    - 探测水位（last_msg_locald_id）没变且回填已完成 -> 跳过该群（设计 §4.5.1）；
    - 没有游标的群退回冷启动语义（否则会漏掉全部历史）。
    """
    return _sync(conn, account, groups, mode="incremental", source=source,
                 sessions=sessions, page_size=page_size, max_pages=max_pages,
                 hot_days=hot_days, source_id=source_id,
                 register_membership=register_membership,
                 sync_members=sync_members, now=now)


def sync_group(conn, account, group_id, mode="incremental", *, source=None,
               page_size=PAGE_SIZE, max_pages=BACKFILL_PAGE_BUDGET,
               hot_days=DEFAULT_HOT_DAYS, source_id=DEFAULT_SOURCE_ID,
               session=None, sessions=None, register_membership=True,
               sync_members=True, now=None) -> dict:

    mode = _text(mode).lower() or "incremental"
    if mode not in ("cold", "incremental"):
        raise SyncError("mode 只能是 cold / incremental，收到 %r" % mode)
    group_id = _text(group_id)
    if not group_id:
        raise SyncError("sync_group 需要 group_id")
    account_id = _account_id(account)
    if not account_id:
        raise SyncError("需要 account（account_id 字符串或带 .id 的账号对象）")
    src = source if source is not None else open_source(account)
    own_source = source is None
    try:
        sess_map = {}
        if session is None:      # 调用方没直接给会话行才需要查水位
            sess_map = (dict(sessions) if sessions is not None
                        else _sessions_map(src))
        real_session = session if session is not None else sess_map.get(group_id)
        ctx = {"source": src, "page_size": page_size, "max_pages": max_pages,
               "hot_days": hot_days, "source_id": source_id,
               "register_membership": register_membership,
               "membership_origin": "session_scan",
               "now": int(now if now is not None else time.time()),
               "display_name": _text((real_session or {}).get("name"))}
        out = _run_group(conn, account_id, group_id, mode, ctx=ctx,
                         session=real_session)
        if sync_members and out.get("ok"):
            _sync_members(conn, account_id, group_id, src, out, ctx["now"])
        return out
    finally:
        if own_source:
            try:
                src.close()
            except Exception:      # noqa: BLE001
                pass


def open_source(*args, **kwargs):
    raise RuntimeError("Only explicit authorized message sources are supported.")

def resolve_cli_target(*, account="", wxid="", data_dir="", registry_path=None) -> dict:
    """CLI 的 --account / --wxid / --data-dir -> {account_id, wxid, data_dir, account}。

    --account 直接读 accounts.json（brother 这类旧短名也能解析），从 sources[role=session]
    取 db_storage；显式 --wxid/--data-dir 优先（离线对照/别的号）。
    """
    account = _text(account)
    wxid = _text(wxid)
    data_dir = _text(data_dir)
    raw = {}
    if account:
        raw = load_account(account, registry_path=registry_path)
        if not raw:
            raise SyncError("accounts.json 里找不到账号：%s" % account)
        account_id = _text(raw.get("id")) or account
        if not wxid:
            wxid = _text(raw.get("subject_id"))
        if not data_dir:
            sources = [s for s in (raw.get("sources") or []) if isinstance(s, dict)]
            src = next((s for s in sources if _text(s.get("role")) in ("", "session")),
                       None) or (sources[0] if sources else None)
            if src:
                data_dir = data_dir_from_location(src.get("location"))
    else:
        account_id = wxid
    if not wxid:
        raise SyncError("需要 --account 或 --wxid")
    if not data_dir:
        raise SyncError("无法从账号解析数据目录，请显式给 --data-dir")
    return {"account_id": account_id or wxid, "wxid": wxid,
            "data_dir": data_dir, "account": raw}


class ExportSource:
    """An explicitly supplied, authorized JSON export grouped by room."""
    def __init__(self, rows):
        self.rows = {}
        for room, entries in rows.items():
            if not room.endswith("@chatroom") or not isinstance(entries, list):
                raise ValueError("expected room -> list of rows")
            self.rows[room] = sorted(entries, key=self.position)

    @staticmethod
    def position(row):
        return int(row["sort_seq"]), int(row["local_id"])

    def sessions(self):
        return [{"group_id": room, "username": room, "talker": room, "is_group": True,
                 "last_msg_locald_id": max((int(r["local_id"]) for r in rows), default=0)}
                for room, rows in self.rows.items()]

    def iter_raw(self, group_id, after=(0, 0), limit=PAGE_SIZE):
        import itertools
        return itertools.islice((r for r in self.rows.get(group_id, [])
                                 if self.position(r) > tuple(after)), limit)


def main(argv=None):
    import argparse
    import json
    from pathlib import Path
    from pool import schema
    parser = argparse.ArgumentParser(description="Import an authorized JSON export")
    parser.add_argument("--wxid", required=True)
    parser.add_argument("--db")
    parser.add_argument("--input")
    parser.add_argument("--mode", choices=["cold", "incremental"], default="cold")
    args = parser.parse_args(argv)
    if not args.db or not args.input:
        return 2
    source = ExportSource(json.loads(Path(args.input).read_text(encoding="utf-8-sig")))
    conn = schema.connect(args.db)
    try:
        run = cold_start if args.mode == "cold" else incremental
        result = run(conn, args.wxid, groups=list(source.rows), source=source)
        return 1 if result["groups_failed"] else 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
