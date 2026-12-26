# -*- coding: utf-8 -*-

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("WXBOT_TEST", "1")

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
from web_bundle import web_js_text, web_css_text, web_js_files, node_check_all  # noqa: E402

from fastapi.testclient import TestClient                    # noqa: E402

import admin.tests.tests_pool_pages as T                           # noqa: E402
from app import config_loader as CL                          # noqa: E402
from pool import schema                                      # noqa: E402

RESULTS = {"pass": 0, "fail": 0}
WEB = BASE / "admin" / "web"
G1 = T.G1

EMOJI = ('<msg><emoji fromusername="wxid_x" tousername="%s" type="3" '
         'md5="abc" cdnurl="http://x?a=1&amp;b=2"/></msg>') % G1
IMAGE = '<?xml version="1.0"?><msg><img aeskey="k" cdnthumbwidth="214"/></msg>'
QUOTE = ('<?xml version="1.0"?><msg><appmsg><title>收到</title><type>57</type>'
         '<refermsg><type>3</type><displayname>甲</displayname>'
         '<content>&lt;msg&gt;&lt;img aeskey="k"/&gt;&lt;/msg&gt;</content>'
         '</refermsg></appmsg></msg>')
FILE = '<msg><appmsg><title>报告.pdf</title><type>6</type></appmsg></msg>'
REVOKE = ('<sysmsg type="revokemsg"><revokemsg><content>"乙" 撤回了一条消息'
          '</content></revokemsg></sysmsg>')
BROKEN = "<msg><foo"


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def _row(local_id, sort_seq, text, local_type=1, kind=""):
    data = T._raw(local_id, sort_seq, text, "s%d" % local_id)
    data["local_type"] = local_type
    if kind:
        data["kind"] = kind
    return data


def _app(cfg, store=None):
    return T._make_app(cfg, store or T.FakeStore())


def _with_pool(pool, account, call):
    """临时把 WXBOT_POOL_DB 指到 pool，执行 call(client, cfg, store)。"""
    old = os.environ.get(schema.ENV_DB_PATH)
    os.environ[schema.ENV_DB_PATH] = str(pool)
    try:
        env = T._make_env(pool.parent)
        cfg = CL.load_config(account, base_dir=env["tmp"], registry_path=env["registry"])
        store = T.FakeStore()
        client = _app(cfg, store)
        return call(client, cfg, store)
    finally:
        if old is None:
            os.environ.pop(schema.ENV_DB_PATH, None)
        else:
            os.environ[schema.ENV_DB_PATH] = old


def _assert_display(items, where):
    print("\n%s：每条都有 kind/text/content_raw，且 text 不露 XML" % where)
    kinds = set()
    for item in items:
        kinds.add(item.get("kind"))
        ok(isinstance(item.get("text"), str) and bool(item["text"]),
           "%s/%s -> text 非空" % (where, item.get("kind")))
        ok(item.get("content_raw") == item.get("content"),
           "%s/%s -> content_raw == content（原文未改）" % (where, item.get("kind")))
        ok("<msg" not in item["text"] and "</msg" not in item["text"]
           and "<?xml" not in item["text"] and "<appmsg" not in item["text"],
           "%s/%s -> text 不含 XML 标签" % (where, item.get("kind")))
    return kinds


def test_pool_api(tmp):
    print("\n1) 池数据源：XML -> kind/text/content_raw")
    pool = Path(tmp) / "pool.db"
    rows = [
        _row(1, 1000, "普通文本", 1),
        _row(2, 2000, EMOJI, 47),
        _row(3, 3000, IMAGE, 3),
        _row(4, 4000, QUOTE, 49),
        _row(5, 5000, FILE, 49),
        _row(6, 6000, REVOKE, 10000),
        _row(7, 7000, BROKEN, 49),
    ]
    T._make_pool(pool, {G1: rows})

    def call(client, cfg, store):
        return client.get("/api/messages?group_id=%s&limit=20" % G1).json()

    data = _with_pool(pool, "brother", call)
    ok(data.get("source") == "pool", "source=pool")
    items = data.get("items") or []
    ok(len(items) == 7, "返回 7 条（实得 %d）" % len(items))
    kinds = _assert_display(items, "池")
    ok({"text", "emoji", "image", "quote", "file", "system", "other"} <= kinds,
       "覆盖 text/emoji/image/quote/file/system/other（实得 %s）" % sorted(kinds))

    by_kind = {}
    for item in items:
        by_kind.setdefault(item["kind"], []).append(item)
    ok(by_kind["text"][0]["text"] == "普通文本", "文本 -> 原文")
    ok(by_kind["emoji"][0]["text"] == "[表情]", "表情 -> [表情]")
    ok(by_kind["image"][0]["text"] == "[图片]", "图片 -> [图片]")
    ok(by_kind["file"][0]["text"] == "[文件] 报告.pdf", "文件 -> [文件] 报告.pdf")
    quote = by_kind["quote"][0]
    ok(quote["text"].startswith("[引用] 收到"), "引用 -> [引用] 回复正文")
    ok("甲：[图片]" in quote["text"], "引用 -> 带被引用内容（图片）")
    ok((quote.get("quote") or {}).get("kind") == "image", "引用 -> quote.kind=image")
    ok("撤回" in by_kind["system"][0]["text"], "系统 -> 撤回文案")
    ok(by_kind["other"][0]["text"] == "[未知消息]", "坏 XML -> [未知消息]")
    ok(by_kind["emoji"][0]["content"].startswith("<msg><emoji"),
       "content 仍是原始 XML（存储/接口契约未改）")
    ok(by_kind["emoji"][0]["content_raw"] == by_kind["emoji"][0]["content"],
       "content_raw 与 content 一致")

    # 排障元数据仍在
    ok(data.get("degraded") is False and data.get("account_id"),
       "distorted/degraded/account_id 元数据仍在")


def test_legacy_api(tmp):
    print("\n2) 旧库回退：同样补齐展示字段")

    class XmlStore:
        def __init__(self):
            self.calls = []

        def recent(self, group_id, n=30):
            self.calls.append(("recent", group_id))
            return [
                {"uid": "l1", "ts": 1000, "sender": "wxid_a", "speaker": "甲",
                 "content": EMOJI, "is_own": False},
                {"uid": "l2", "ts": 2000, "sender": "wxid_b", "speaker": "乙",
                 "content": QUOTE, "is_own": False},
                {"uid": "l3", "ts": 3000, "sender": "wxid_c", "speaker": "丙",
                 "content": "旧库文本", "is_own": False},
            ]

        def count(self, group_id=None):
            self.calls.append(("count", group_id))
            return 3

        def request_ids_for(self, group_id, uids):
            return {}

    env = T._make_env(Path(tmp))
    cfg = CL.load_config("brother", base_dir=env["tmp"], registry_path=env["registry"])
    store = XmlStore()
    old = os.environ.get(schema.ENV_DB_PATH)
    os.environ[schema.ENV_DB_PATH] = str(Path(tmp) / "no-such-pool.db")
    try:
        client = _app(cfg, store)
        data = client.get("/api/messages?group_id=%s&limit=10" % G1).json()
    finally:
        if old is None:
            os.environ.pop(schema.ENV_DB_PATH, None)
        else:
            os.environ[schema.ENV_DB_PATH] = old
    ok(data.get("source") == "legacy" and data.get("degraded") is True,
       "source=legacy / degraded=true")
    items = data.get("items") or []
    ok(len(items) == 3, "旧库 3 条都在")
    kinds = _assert_display(items, "旧库")
    ok({"text", "emoji", "quote"} <= kinds,
       "旧库也覆盖 emoji/quote/text（实得 %s）" % sorted(kinds))
    ok(("recent", G1) in store.calls, "确实走了旧库 recent")


def test_frontend_static(tmp=None):
    print("\n3) 前端静态契约：text + kind + 查看原文（不再 esc(m.content)）")
    js = web_js_text(WEB)
    css = web_css_text(WEB)

    ok("function msgText(" in js, "app.js 有 msgText()")
    ok("function msgBodyHtml(" in js, "app.js 有 msgBodyHtml()")
    ok("function msgKindMeta(" in js, "app.js 有 msgKindMeta()")
    ok("m.text !== undefined" in js, "msgText 优先用后端 text")
    ok("content_raw" in js and "查看原文" in js, "有 content_raw 的「查看原文」入口")
    ok("msg-kind" in js and "k-" in js, "body 带 kind 类名/徽标")
    ok("+ msgBodyHtml(m)" in js, "最近消息列表用 msgBodyHtml(m) 渲染")
    ok("esc(m.content)" not in js, "消息列表不再直接 esc(m.content)")
    ok(js.count("msgText(m)") >= 2, "dashboard 最近 2 条也改用 msgText()")
    for kind in ("text", "image", "emoji", "voice", "video", "file",
                 "link", "card", "quote", "system", "other"):
        ok(("  %s:" % kind) in js, "MSG_KINDS 含 %s" % kind)

    ok(".msg .body .msg-kind" in css, "style.css 有 kind 徽标样式")
    ok(".msg .body .msg-raw" in css, "style.css 有原文折叠样式")
    ok(".msg .body.k-image" in css and ".msg .body.k-emoji" in css,
       "图片/表情有独立配色")
    ok("var(--neutral-bg)" in css and "var(--think-soft)" in css,
       "配色使用主题令牌（深色模式自动跟随）")

    _st, _bad = node_check_all(WEB)
    if _st is None:
        ok(True, "本机没有 node，跳过 --check（不计失败）")
    else:
        ok(_st, "node --check 全部 %d 个 js 通过" % len(web_js_files(WEB)))
        for _name, _err in _bad[:2]:
            print("  ✗ %s：%s" % (_name, _err))


def run():
    print("=" * 72)
    print("admin.tests_message_render_api —— /api/messages 归一化 + 前端静态契约")
    print("=" * 72)
    with tempfile.TemporaryDirectory(prefix="admin-msg-render-",
                                     ignore_cleanup_errors=True) as tmp:
        for fn in (test_pool_api, test_legacy_api, test_frontend_static):
            try:
                fn(tmp)
            except Exception:                  # noqa: BLE001
                import traceback
                traceback.print_exc()
                ok(False, fn.__name__ + " 抛异常（见 traceback）")
    print("")
    if RESULTS["fail"]:
        print("[FAIL] 共 %d 项（通过 %d / 失败 %d）"
              % (RESULTS["pass"] + RESULTS["fail"],
                 RESULTS["pass"], RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    print("[OK] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
