# -*- coding: utf-8 -*-

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from pool import query as pool_query
from pool import render as pool_render
from pool import schema as pool_schema


class PoolUnavailable(RuntimeError):
    """池不可用（文件不存在 / 打不开 / 版本比代码新 / 表没建）。调用方回退旧库。"""


def pool_path() -> Path:
    """当前池路径（WXBOT_POOL_DB 可覆盖；默认 data/shared/pool.db）。"""
    return Path(pool_schema.default_db_path())


def pool_exists(path=None) -> bool:
    try:
        return Path(path or pool_path()).is_file()
    except OSError:
        return False


def open_pool(path=None) -> sqlite3.Connection:
    """**只读**打开池（不 ensure、不建文件、不改 journal_mode）。

    用 URI mode=ro 而不是 schema.connect()：页面每条请求都会开一次，绝不能因为
    「读一下」就创建 -wal/-shm 或改库头；池不存在/没建表 -> PoolUnavailable。
    """
    target = Path(path or pool_path())
    if not target.is_file():
        raise PoolUnavailable("pool.db 不存在：%s" % target)
    try:
        uri = target.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
    except Exception as exc:                 # noqa: BLE001 - 坏库/权限都走回退
        raise PoolUnavailable("pool.db 打不开：%s: %s"
                              % (type(exc).__name__, exc)) from exc
    try:
        has_messages = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages'"
        ).fetchone()
        if not has_messages:
            conn.close()
            raise PoolUnavailable("pool.db 还没有 messages 表（未初始化）")
    except PoolUnavailable:
        raise
    except sqlite3.Error as exc:
        conn.close()
        raise PoolUnavailable("pool.db 读不了：%s" % exc) from exc
    return conn


@contextmanager
def pool_conn(path=None):
    conn = open_pool(path)
    try:
        yield conn
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def account_keys(cfg=None, account_id=None) -> list:
    """当前账号的等价 id 列表（供 group_memberships 读权限与来源审计匹配）。

    包含：页面拿到的 account_id（可能就是 'brother'）+ accounts.json 里的
    id / subject_id / alias。读不到注册表时只回原值，绝不抛。
    2026-10-30：消息页按群成员标签读；message_sources 只做来源审计。
    """
    requested = str(account_id or "").strip()
    if not requested and cfg is not None:
        try:
            from accounts import group_authority as _ga
            requested = str(_ga.resolve(cfg).get("account_id") or "").strip()
        except Exception:                    # noqa: BLE001 - 页面不能被注册表拖垮
            requested = ""
    if not requested:
        return []
    out = [requested]

    def add(value):
        text = str(value or "").strip()
        if text and text not in out:
            out.append(text)

    try:
        from accounts import group_authority as _ga
        raw = _ga.load_account(requested,
                               registry_path=_ga.registry_path(cfg)) or {}
        for field in ("id", "subject_id", "alias"):
            add(raw.get(field))
    except Exception:                        # noqa: BLE001
        pass
    return out


def display_fields(row) -> dict:
    """池/旧库的一行 -> 展示三件套（kind / text / content_raw）。

    只读、纯展示：content 本身仍是原始微信 XML（存储/接口契约都不动），
    页面拿 text 渲染；content_raw 供「查看原文」折叠。解析失败也不会抛。
    """
    try:
        data = dict(row or {})
    except Exception:                        # noqa: BLE001 - 怪 row 也不能拖垮页面
        data = {}
    raw = data.get("content")
    if raw is None:
        raw = data.get("text")
    try:
        return pool_render.render_message(
            raw,
            source_type=data.get("source_type", 0) or 0,
            kind_hint=data.get("kind", "") or "",
        )
    except Exception:                        # noqa: BLE001 - 最后一道保险
        return {"kind": "other", "text": pool_render.UNKNOWN_TEXT,
                "content_raw": "" if raw is None else str(raw)}


def recent(conn: sqlite3.Connection, group_id: str, n: int, keys: list) -> list:
    return pool_query.recent(conn, group_id, n, account_id=keys)


def count(conn: sqlite3.Connection, group_id: str, keys: list) -> int:
    return pool_query.count(conn, group_id, account_id=keys)


def pool_group_ids(conn: sqlite3.Connection, group_ids) -> set:
    """这些群里**池内已有消息**的（不管哪个账号）—— 决定「池权威」还是「回退」。"""
    ids = [str(g) for g in (group_ids or []) if str(g)]
    if not ids:
        return set()
    rows = conn.execute(
        "SELECT DISTINCT group_id FROM messages WHERE group_id IN ("
        + ",".join("?" * len(ids)) + ")", ids).fetchall()
    return {row[0] for row in rows}


def group_counts(conn: sqlite3.Connection, group_ids, keys: list) -> dict:
    return pool_query.group_counts(conn, group_ids, account_id=keys)


def member_counts(conn: sqlite3.Connection, group_ids) -> dict:
    return pool_query.member_counts(conn, group_ids)


def meta(conn: sqlite3.Connection) -> dict:
    """池的自述（排障/页面提示用）。"""
    try:
        version = pool_schema.schema_version(conn)
    except sqlite3.Error:
        version = 0
    groups = conn.execute("SELECT COUNT(*) FROM groups").fetchone()
    messages = conn.execute("SELECT COUNT(*) FROM messages").fetchone()
    return {"path": str(pool_path()), "schema_version": int(version or 0),
            "groups": int(groups[0] or 0), "messages": int(messages[0] or 0)}


__all__ = [
    "PoolUnavailable", "pool_path", "pool_exists", "open_pool", "pool_conn",
    "account_keys", "display_fields", "recent", "count", "pool_group_ids", "group_counts",
    "member_counts", "meta",
]
