# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import admin.webapp as _webapp
from app import config_loader as CL
from pool import schema, writer

RESULTS = {"pass": 0, "fail": 0}

G1 = "10003@chatroom"
G2 = "10006@chatroom"
ACCT_CANON = "wxid_brother_0001"
ACCT_NEW = "wxid_new_0002"


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def _write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _posix(p):
    return str(p).replace("\\", "/")


def _make_env(tmp):
    tmp = Path(tmp)
    registry = tmp / "data" / "accounts.json"
    _write(tmp / "config.yaml", """bot:
  name: "测试机器人"
  groups:
    - id: "%s"
      label: "正式群"
      sandbox: false
    - id: "%s"
      label: "实验群"
      sandbox: true
web:
  host: "127.0.0.1"
  port: 8787
  group_ids: ["%s"]
accounts:
  registry_path: "%s"
""" % (G1, G2, G1, _posix(registry)))
    _write(registry, json.dumps({
        "schema": "accounts.v1", "selected": "brother",
        "accounts": {
            "wxid_brother_0001": {
                "id": ACCT_CANON, "alias": "brother", "subject_id": ACCT_CANON,
                "display_name": "小助手", "enabled": True,
                "groups": [{"id": G1, "label": "正式群", "sandbox": False},
                           {"id": G2, "label": "实验群", "sandbox": True}],
                "sources": [], "secrets": [],
            },
            "wxid_new_0002": {
                "id": ACCT_NEW, "alias": "new", "subject_id": ACCT_NEW,
                "display_name": "助手乙", "enabled": True,
                "groups": [{"id": G1, "label": "正式群", "sandbox": False}],
                "sources": [], "secrets": [],
            },
        },
    }, ensure_ascii=False, indent=2))
    return {"tmp": tmp, "registry": registry}


def _raw(local_id, sort_seq, text, server_id):
    return {"local_id": local_id, "sort_seq": sort_seq,
            "server_id": server_id, "create_time": sort_seq // 1000,
            "local_type": 1, "status": 3, "sender_id": "wxid_x",
            "sender_name": "甲", "direction": 1, "kind": "text",
            "content": text.encode("utf-8"), "ctype": 0}


def _make_pool(path, groups, account=ACCT_CANON):
    conn = schema.connect(path)
    for gid, rows in (groups or {}).items():
        writer.upsert_messages(conn, gid, rows, account)
    conn.close()


class FakeStore:
    """旧 bot.db 的最小桩：内容明显区别于池，便于断言走的是哪条路。"""

    def __init__(self):
        self.calls = []

    def recent(self, group_id, n=30):
        self.calls.append(("recent", group_id))
        rows = [{"uid": "legacy:%s:%d" % (group_id, i), "ts": 9000 + i,
                 "sender": "wxid_legacy", "speaker": "旧库",
                 "content": "旧库消息 %d" % i, "is_own": False}
                for i in range(1, 4)]
        return rows[-n:]

    def count(self, group_id=None):
        self.calls.append(("count", group_id))
        return 42

    def request_ids_for(self, group_id, uids):
        return {}


def _make_app(cfg, store):
    old_seed = _webapp._seed_persona
    _webapp._seed_persona = lambda *a, **k: None      # 别碰真 data/persona.md
    try:
        app = _webapp.create_app(store, None, cfg)
    finally:
        _webapp._seed_persona = old_seed
    return TestClient(app, base_url="http://127.0.0.1")


def _client(env, account, pool_path, store=None):
    old = os.environ.get(schema.ENV_DB_PATH)
    os.environ[schema.ENV_DB_PATH] = str(pool_path)
    try:
        cfg = CL.load_config(account, base_dir=env["tmp"],
                             registry_path=env["registry"])
        store = store or FakeStore()
        return _make_app(cfg, store), store, cfg
    finally:
        if old is None:
            os.environ.pop(schema.ENV_DB_PATH, None)
        else:
            os.environ[schema.ENV_DB_PATH] = old


def _with_pool(pool_path, build):
    """临时把 WXBOT_POOL_DB 指向 pool_path 执行 build(client)；保证环境复原。"""
    pass


# ------------------------------------------------------------------ cases
def test_pool_messages(tmp):
    print("\n1) 池里有这个群 -> /api/messages 读池")
    env = _make_env(tmp / "a")
    pool = tmp / "a" / "pool.db"
    _make_pool(pool, {G1: [_raw(1, 1000, "池消息一", "s1"),
                           _raw(2, 2000, "池消息二", "s2"),
                           _raw(3, 3000, "池消息三", "s3")]})
    old = os.environ.get(schema.ENV_DB_PATH)
    os.environ[schema.ENV_DB_PATH] = str(pool)
    try:
        cfg = CL.load_config("brother", base_dir=env["tmp"], registry_path=env["registry"])
        store = FakeStore()
        client = _make_app(cfg, store)
        r = client.get("/api/messages?group_id=%s&limit=10" % G1).json()
    finally:
        if old is None:
            os.environ.pop(schema.ENV_DB_PATH, None)
        else:
            os.environ[schema.ENV_DB_PATH] = old
    ok(r.get("source") == "pool", "source=pool（实得 %r）" % r.get("source"))
    ok(r.get("degraded") is False, "degraded=false")
    ok(r.get("total") == 3 and r.get("count") == 3, "total/count = 3")
    ok([x["content"] for x in r["items"]] == ["池消息三", "池消息二", "池消息一"],
       "新的在前，正文与池一致")
    ok(not [c for c in store.calls if c[0] == "recent"], "没有读旧库 recent")


def test_fallback_pool_empty(tmp):
    print("\n2) 池里没有这个群 -> 回退旧 store（degraded）")
    env = _make_env(tmp / "b")
    pool = tmp / "b" / "pool.db"
    _make_pool(pool, {G1: [_raw(1, 1000, "池消息一", "s1")]})
    old = os.environ.get(schema.ENV_DB_PATH)
    os.environ[schema.ENV_DB_PATH] = str(pool)
    try:
        cfg = CL.load_config("brother", base_dir=env["tmp"], registry_path=env["registry"])
        store = FakeStore()
        client = _make_app(cfg, store)
        r = client.get("/api/messages?group_id=%s&limit=10" % G2).json()
    finally:
        if old is None:
            os.environ.pop(schema.ENV_DB_PATH, None)
        else:
            os.environ[schema.ENV_DB_PATH] = old
    ok(r.get("source") == "legacy", "source=legacy")
    ok(r.get("degraded") is True and r.get("degraded_reason") == "pool_empty",
       "degraded=true 且 reason=pool_empty")
    ok(r.get("total") == 42, "total 来自旧库 count")
    ok(r["items"] and r["items"][0]["content"].startswith("旧库消息"),
       "正文来自旧库")
    ok(("recent", G2) in store.calls, "确实调用了旧库 recent")


def test_cross_account_isolation(tmp):
    print("\n3) 跨号隔离：切到助手乙看不到账号甲消息（同群也不回退）")
    env = _make_env(tmp / "c")
    pool = tmp / "c" / "pool.db"
    _make_pool(pool, {G1: [_raw(1, 1000, "账号甲才有的消息", "s1")]},
               account=ACCT_CANON)
    old = os.environ.get(schema.ENV_DB_PATH)
    os.environ[schema.ENV_DB_PATH] = str(pool)
    try:
        cfg = CL.load_config("new", base_dir=env["tmp"], registry_path=env["registry"])
        store = FakeStore()
        client = _make_app(cfg, store)
        r = client.get("/api/messages?group_id=%s&limit=10" % G1).json()
        g = client.get("/api/groups").json()
    finally:
        if old is None:
            os.environ.pop(schema.ENV_DB_PATH, None)
        else:
            os.environ[schema.ENV_DB_PATH] = old
    ok(r.get("source") == "pool", "同群池里有数据 -> source=pool")
    ok(r.get("count") == 0 and r.get("total") == 0, "助手乙看到 0 条（不串账号甲）")
    ok(r["items"] == [], "助手乙的消息列表为空")
    ok(not [c for c in store.calls if c[0] == "recent"],
       "**没有回退旧库**（旧库是混采，回退就会串号）")
    ok([x["group_id"] for x in g["items"]] == [G1], "助手乙的群列表只有正式群")
    ok(g["items"][0]["messages"] == 0 and g["items"][0]["source"] == "pool",
       "助手乙的群条数 0（池权威），不是旧库 42")
    ok(g["items"][0]["members"] == 0 or g["items"][0]["members"] is None,
       "助手乙的群没有账号甲名册也照实显示")


def test_pool_missing(tmp):
    print("\n4) 池文件不存在 -> 回退旧库（pool_missing）")
    env = _make_env(tmp / "d")
    old = os.environ.get(schema.ENV_DB_PATH)
    os.environ[schema.ENV_DB_PATH] = str(tmp / "d" / "no-such-pool.db")
    try:
        cfg = CL.load_config("brother", base_dir=env["tmp"], registry_path=env["registry"])
        store = FakeStore()
        client = _make_app(cfg, store)
        r = client.get("/api/messages?group_id=%s" % G1).json()
    finally:
        if old is None:
            os.environ.pop(schema.ENV_DB_PATH, None)
        else:
            os.environ[schema.ENV_DB_PATH] = old
    ok(r.get("source") == "legacy" and r.get("degraded") is True,
       "source=legacy / degraded=true")
    ok(r.get("degraded_reason") == "pool_missing", "reason=pool_missing")


def test_pool_corrupt(tmp):
    print("\n5) 池文件损坏 -> 回退旧库（pool_error）")
    env = _make_env(tmp / "e")
    pool = tmp / "e" / "pool.db"
    pool.parent.mkdir(parents=True, exist_ok=True)
    pool.write_bytes(b"this is not a sqlite database at all")
    old = os.environ.get(schema.ENV_DB_PATH)
    os.environ[schema.ENV_DB_PATH] = str(pool)
    try:
        cfg = CL.load_config("brother", base_dir=env["tmp"], registry_path=env["registry"])
        store = FakeStore()
        client = _make_app(cfg, store)
        r = client.get("/api/messages?group_id=%s" % G1).json()
    finally:
        if old is None:
            os.environ.pop(schema.ENV_DB_PATH, None)
        else:
            os.environ[schema.ENV_DB_PATH] = old
    ok(r.get("source") == "legacy" and r.get("degraded") is True,
       "损坏库 -> 回退旧库")
    ok(r.get("degraded_reason") == "pool_error", "reason=pool_error")


def test_groups_mixed(tmp):
    print("\n6) /api/groups：池内群用池条数/成员数，池外群回退（mixed）")
    env = _make_env(tmp / "f")
    pool = tmp / "f" / "pool.db"
    _make_pool(pool, {G1: [_raw(1, 1000, "a", "s1"), _raw(2, 2000, "b", "s2")]})
    # 名册（G1 7 人）
    conn = schema.connect(pool)
    writer.upsert_members(conn, G1, [{"wxid": "wxid_%d" % i,
                                      "displayName": "成员%d" % i}
                                     for i in range(7)], ACCT_CANON)
    conn.close()
    old = os.environ.get(schema.ENV_DB_PATH)
    os.environ[schema.ENV_DB_PATH] = str(pool)
    try:
        cfg = CL.load_config("brother", base_dir=env["tmp"], registry_path=env["registry"])
        store = FakeStore()
        client = _make_app(cfg, store)
        g = client.get("/api/groups?fresh=1").json()
    finally:
        if old is None:
            os.environ.pop(schema.ENV_DB_PATH, None)
        else:
            os.environ[schema.ENV_DB_PATH] = old
    items = {x["group_id"]: x for x in g["items"]}
    ok(set(items) == {G1, G2}, "两个群都在（账号范围）")
    ok(items[G1]["messages"] == 2 and items[G1]["source"] == "pool",
       "G1 用池条数 2")
    ok(items[G1]["members"] == 7, "G1 真实成员数 7")
    ok(items[G2]["messages"] == 42 and items[G2]["source"] == "legacy",
       "G2 池里没有 -> 回退旧库 42")
    ok(items[G2]["members"] is None, "G2 没名册 -> members=None")
    ok(g.get("source") == "mixed" and g.get("degraded") is True,
       "响应 source=mixed / degraded=true")
    ok(g.get("degraded_groups") == [G2], "degraded_groups 只标回退的群")
    ok(set(g.get("account_keys") or []) == {"brother", ACCT_CANON},
       "account_keys 同时含短名和 wxid（池里按 wxid 存也能命中）")


def test_groups_all_pool(tmp):
    print("\n7) /api/groups：全部群都在池里 -> source=pool")
    env = _make_env(tmp / "g")
    pool = tmp / "g" / "pool.db"
    _make_pool(pool, {
        G1: [_raw(1, 1000, "a", "s1")],
        G2: [_raw(2, 2000, "b", "s2"), _raw(3, 3000, "c", "s3")],
    })
    conn = schema.connect(pool)
    writer.upsert_members(conn, G1, [{"wxid": "x1", "displayName": "甲"}], ACCT_CANON)
    writer.upsert_members(conn, G2, [{"wxid": "x2", "displayName": "乙"},
                                     {"wxid": "x3", "displayName": "丙"}], ACCT_CANON)
    conn.close()
    old = os.environ.get(schema.ENV_DB_PATH)
    os.environ[schema.ENV_DB_PATH] = str(pool)
    try:
        cfg = CL.load_config("brother", base_dir=env["tmp"], registry_path=env["registry"])
        store = FakeStore()
        client = _make_app(cfg, store)
        g = client.get("/api/groups?fresh=1").json()
    finally:
        if old is None:
            os.environ.pop(schema.ENV_DB_PATH, None)
        else:
            os.environ[schema.ENV_DB_PATH] = old
    items = {x["group_id"]: x for x in g["items"]}
    ok(g.get("source") == "pool" and g.get("degraded") is False,
       "source=pool / degraded=false")
    ok(items[G1]["messages"] == 1 and items[G2]["messages"] == 2, "条数来自池")
    ok(items[G1]["members"] == 1 and items[G2]["members"] == 2, "成员数来自名册")
    ok(not [c for c in store.calls if c[0] == "count"], "没有读旧库 count")


def test_messages_pagination(tmp):
    print("\n8) /api/messages 分页（limit/offset/has_more/total）")
    env = _make_env(tmp / "h")
    pool = tmp / "h" / "pool.db"
    _make_pool(pool, {G1: [_raw(i, i * 1000, "第 %d 条" % i, "s%d" % i)
                           for i in range(1, 6)]})
    old = os.environ.get(schema.ENV_DB_PATH)
    os.environ[schema.ENV_DB_PATH] = str(pool)
    try:
        cfg = CL.load_config("brother", base_dir=env["tmp"], registry_path=env["registry"])
        store = FakeStore()
        client = _make_app(cfg, store)
        p1 = client.get("/api/messages?group_id=%s&limit=2" % G1).json()
        p2 = client.get("/api/messages?group_id=%s&limit=2&offset=2" % G1).json()
    finally:
        if old is None:
            os.environ.pop(schema.ENV_DB_PATH, None)
        else:
            os.environ[schema.ENV_DB_PATH] = old
    ok([x["content"] for x in p1["items"]] == ["第 5 条", "第 4 条"],
       "第一页 = 最新 2 条")
    ok(p1["has_more"] is True and p1["total"] == 5 and p1["offset"] == 0,
       "第一页 has_more/total 正确")
    ok([x["content"] for x in p2["items"]] == ["第 3 条", "第 2 条"],
       "第二页 offset=2")
    ok(p2["offset"] == 2 and p2["total"] == 5, "第二页 offset/total 正确")


def run():
    with tempfile.TemporaryDirectory(prefix="admin-pool-pages-",
                                     ignore_cleanup_errors=True) as tmp:
        tmp = Path(tmp)
        for fn in (test_pool_messages, test_fallback_pool_empty,
                   test_cross_account_isolation, test_pool_missing,
                   test_pool_corrupt, test_groups_mixed,
                   test_groups_all_pool, test_messages_pagination):
            try:
                fn(tmp)
            except Exception:                  # noqa: BLE001
                import traceback
                traceback.print_exc()
                ok(False, fn.__name__ + " 抛异常（见 traceback）")
    print("")
    if RESULTS["fail"]:
        print("[FAIL] 共 %d 项（通过 %d / 失败 %d）"
              % (RESULTS["pass"] + RESULTS["fail"], RESULTS["pass"],
                 RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    print("[OK] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
