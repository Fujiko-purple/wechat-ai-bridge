# -*- coding: utf-8 -*-

from __future__ import annotations

from .cursors import (
    GAP_NO_RETRY,
    GAP_REASONS,
    GAP_STATES,
    close_gap,
    count_gaps,
    get_cursor,
    list_gaps,
    note_probe,
    probe_changed,
    record_gap,
    retry_gap,
    seed_cursor_from_watermark,
    set_cursor,
    watermark_from_session,
)
from .identity import (
    BASIS_HASH,
    BASIS_SERVER,
    BASIS_SOFT,
    MessageUid,
    build_uid,
    message_uid,
    normalize_server_id,
    server_id_of,
    uid_from_message,
)
from .query import (
    STORE_KEYS,
    can_read,
    group_counts,
    groups_for,
    has_group_messages,
    member_counts,
    members,
    messages,
    recent,
    search,
    set_membership,
    stats,
)
from .schema import (
    SCHEMA_VERSION,
    connect,
    default_db_path,
    ensure_schema,
    schema_version,
)
from .writer import normalize_row, upsert_members, upsert_messages

__version__ = "0.2.0"

__all__ = [
    # schema
    "SCHEMA_VERSION", "connect", "default_db_path", "ensure_schema",
    "schema_version",
    # identity
    "MessageUid", "build_uid", "message_uid", "uid_from_message",
    "normalize_server_id", "server_id_of", "BASIS_SERVER", "BASIS_HASH",
    "BASIS_SOFT",
    # writer
    "upsert_messages", "upsert_members", "normalize_row",
    # cursors
    "get_cursor", "set_cursor", "note_probe", "record_gap", "list_gaps",
    "close_gap", "retry_gap", "count_gaps", "watermark_from_session",
    "seed_cursor_from_watermark", "probe_changed", "GAP_REASONS", "GAP_STATES",
    "GAP_NO_RETRY",
    # query
    "messages", "recent", "search", "stats", "groups_for", "can_read",
    "set_membership", "STORE_KEYS", "has_group_messages", "group_counts",
    "members", "member_counts",
    "__version__",
]
