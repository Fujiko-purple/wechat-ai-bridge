# -*- coding: utf-8 -*-
"""usage 表 elapsed_ms（耗时）列的回归：写入 / 读回 / 老库自动迁移。

2026-11-30 用户要：用量明细里能看到「这次调用用了多久」。列是后加的：
  · 新记录：usage_add(..., elapsed_ms=1234) 原样存
  · 老记录：默认 0 = 没记过 -> 页面显示「—」（不硬造）
"""
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("WXBOT_TEST", "1")

from storage.store import Store

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


OLD_DDL = """
CREATE TABLE usage (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                INTEGER NOT NULL,
    model             TEXT    NOT NULL DEFAULT '',
    kind              TEXT    NOT NULL DEFAULT '',
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens      INTEGER NOT NULL DEFAULT 0,
    group_id          TEXT    NOT NULL DEFAULT '',
    speaker           TEXT    NOT NULL DEFAULT '',
    provider          TEXT    NOT NULL DEFAULT '',
    ok                INTEGER NOT NULL DEFAULT 1,
    error             TEXT    NOT NULL DEFAULT '',
    tokens_known      INTEGER NOT NULL DEFAULT 1,
    request_id        TEXT    NOT NULL DEFAULT ''
)
"""


def main():
    tmp = tempfile.mkdtemp(prefix="usage_elapsed_")
    try:
        # 1) 新库：写入 / 读回
        st = Store(os.path.join(tmp, "new.db"))
        st.usage_add("m1", "reply", 10, 20, provider="p1", elapsed_ms=1234)
        st.usage_add("m1", "toolplan", 1, 2, provider="p1")        # 不传 -> 0
        rows = {r["kind"]: r for r in st.usage_recent(limit=10)}   # 同一秒插入 -> 按 kind 取，不靠顺序
        check(rows["reply"]["elapsed_ms"] == 1234, "elapsed_ms 写入后能读回（1234）")
        check(rows["toolplan"]["elapsed_ms"] == 0, "不传 elapsed_ms -> 0（= 没记过）")
        check(rows["reply"]["total_tokens"] == 30, "token 列没被新列带歪")

        # 2) 老库：没有 elapsed_ms 列 -> 打开时自动补，老记录 0
        old_db = os.path.join(tmp, "old.db")
        con = sqlite3.connect(old_db)
        con.executescript(OLD_DDL)
        con.execute("INSERT INTO usage (ts, model, kind, prompt_tokens, completion_tokens, "
                    "total_tokens) VALUES (1, 'old', 'reply', 5, 6, 11)")
        con.commit()
        con.close()
        st2 = Store(old_db)
        cols = {r[1] for r in st2._conn.execute("PRAGMA table_info(usage)").fetchall()}
        check("elapsed_ms" in cols, "老库打开时自动补 elapsed_ms 列（幂等迁移）")
        old = [r for r in st2.usage_recent(limit=5) if r["model"] == "old"]
        check(bool(old) and old[0]["elapsed_ms"] == 0, "老记录 elapsed_ms = 0（页面显示「—」）")
        check(bool(old) and old[0]["total_tokens"] == 11, "老记录其它字段不受影响")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if BAD:
        print("[FAIL] %d/%d" % (len(BAD), len(OK) + len(BAD)))
        for n in BAD:
            print("  -", n)
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
