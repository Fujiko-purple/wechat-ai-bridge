# -*- coding: utf-8 -*-

from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

os.environ.setdefault("WXBOT_TEST", "1")
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

from fastapi.testclient import TestClient                   # noqa: E402

import admin.webapp as W                                    # noqa: E402
from access.local_media import LocalMediaError              # noqa: E402
from admin.routers import media as M                        # noqa: E402
from admin.routers import messages as MSG                   # noqa: E402

RESULTS = {"pass": 0, "fail": 0, "skip": 0}


SYNTHETIC_XML = (
    '<msg><img aeskey="synthetic" encver="2" '
    'cdnbigimgurl="demo" '
    'hdlength="437830" hevc_mid_size="104088" length="65219" '
    'md5="abcdef00600000000000000000000000" />'
    '</msg>'
)
MD5 = "abcdef00600000000000000000000000"


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def skip(msg):
    """已知的「另一半还没落地」——不记失败（前端由主代理同时改）。"""
    RESULTS["skip"] += 1
    print("  [SKIP] " + msg)


class FakeStore:


    def kv_get(self, key, default=None):
        return default

    def kv_set(self, key, value):
        return True

    def count(self, group_id=None):
        return 0

    def kb_list(self, *a, **kw):
        return []

    def recent(self, group_id, n):
        return []


class StubMedia:
    """替身「本地取图」：记录被查的 ref，可返回字节或抛 LocalMediaError。"""

    def __init__(self, data=b"", mime="image/jpeg", error=None):
        self.data, self.mime, self.error = data, mime, error
        self.calls = []

    def media_bytes(self, ref):
        self.calls.append(ref)
        if self.error is not None:
            raise self.error
        return self.data, self.mime


class StubReader:
    """替身读通道：有 local_media() 就返回它；返回 None 时路由会退回 data_dir 造 LocalMedia。"""

    def __init__(self, media=None, data_dir="", keys_json=""):
        self._media = media
        self.data_dir = data_dir
        self.keys_json = keys_json

    def local_media(self):
        return self._media


def make_app(reader=None):
    """独立数据根 + 独立 app（一个进程建多个 app 是既有惯例，见 tests_web_host_guard）。"""
    tmp = Path(tempfile.mkdtemp(prefix="media-ref-"))
    (tmp / "data").mkdir(parents=True, exist_ok=True)
    cfg = {"bot": {"name": "媒体测试"},
           "web": {"host": "127.0.0.1", "port": 8787},
           "paths": {"data": str(tmp / "data")}}
    # 别让 create_app 去 seed 真 data/persona.md（与 tests_pool_pages._make_app 同一手法）
    old_seed = W._seed_persona
    W._seed_persona = lambda *a, **k: None
    try:
        app = W.create_app(FakeStore(), None, cfg, reader=reader)
    finally:
        W._seed_persona = old_seed
    return app, TestClient(app, base_url="http://127.0.0.1"), tmp


def main() -> int:
    print("=" * 72)
    print("admin/tests/tests_media_ref.py —— 最近消息图片（media_ref + /api/media）")
    print("=" * 72)

    # ------------------------------------------------------------------ ① 纯函数
    print("\n1) media_ref_of：从原始 XML 里取图片 md5（零 IO）")
    ok(MSG.media_ref_of("image", SYNTHETIC_XML) == MD5,
       "① 真实图片 XML -> md5=%s" % MSG.media_ref_of("image", SYNTHETIC_XML))
    ok(MSG.media_ref_of("text", SYNTHETIC_XML) is None, "① kind=text 不取（同一段 XML）")
    ok(MSG.media_ref_of("emoji", SYNTHETIC_XML) is None, "① kind=emoji 不取（表情走别的链路）")
    ok(MSG.media_ref_of("", SYNTHETIC_XML) is None, "① kind 为空 -> None")
    ok(MSG.media_ref_of("image", "") is None, "① 空 content -> None")
    ok(MSG.media_ref_of("image", None) is None, "① content=None -> None")
    ok(MSG.media_ref_of("image", '<msg><img hdlength="437830" length="65219" /></msg>') is None,
       "① 图片但没有 md5 -> None")
    ok(MSG.media_ref_of("image",
                        '<msg><img md5="ABCDEF00600000000000000000000000" length="1" /></msg>') == MD5,
       "① 大写 md5 归一成小写")
    ok(MSG.media_ref_of("image",
                        '<msg><img hdlength="437830" hevc_mid_size="104088" length="65219" md5="abcdef00600000000000000000000000" /></msg>') == MD5,
       "① 纯数字属性（hdlength / length / hevc_mid_size）在前、md5 在后也能取到")
    ok(MSG.media_ref_of("image", '<msg><img hdlength="437830" /></msg>') is None,
       "① 只有 hdlength 不会被误当成 md5")
    ok(MSG.media_ref_of("image",
                        '<msg><img length="65219" /><x md5="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"/></msg>') is None,
       "① 只认 <img> 里的 md5（别的标签的 md5 不取）")
    ok(MSG.media_ref_of("image",
                        "<msg><img md5='abcdef00600000000000000000000000' /></msg>") == MD5,
       "① 单引号属性的 XML 也认（历史格式）")
    ok(isinstance(MSG._MD5_ATTR_RE, re.Pattern) and isinstance(MSG._IMG_TAG_RE, re.Pattern),
       "① 两个正则都是模块级编译好的 re.Pattern（不是每行现编译）")
    ok(MSG.media_ref_of("image", SYNTHETIC_XML) == MD5 and "://" not in (MSG.media_ref_of("image", SYNTHETIC_XML) or ""),
       "① 返回的就是裸 md5（不含任何 URI/路径包装）")

    # ------------------------------------------------------------------ ② ref 校验
    print("\n2) ref 校验（只收 32 位 hex）")
    ok(M.normalize_ref(MD5) == MD5, "② 32 位小写 hex 通过")
    ok(M.normalize_ref("ABCDEF00600000000000000000000000") == MD5, "② 大写 -> 小写")
    ok(M.normalize_ref("  " + MD5 + "  ") == MD5, "② 前后空白 strip 后通过")
    ok(M.normalize_ref(MD5 + "\n") == MD5, "② 行尾换行 strip 后通过")
    BAD_REFS = (
        "..\\..\\x",
        "C:/x",
        "alpha-media://x",
        "local-media://md5/" + MD5,
        "",
        "../../../etc/passwd",
        "cba82f9bb32e086def1725c164b6a30",        # 31 位
        "abcdef007000000000000000000000000",      # 33 位
        "zzz82f9bb32e086def1725c164b6a308",       # 非 hex
        "\\xwechat_files\\x\\msg\\attach",
        "file:///C:/Windows/win.ini",
    )
    for bad in BAD_REFS:
        got = M.normalize_ref(bad)
        ok(got == "", "② 拒绝 %r -> %r" % (bad, got))

    # ------------------------------------------------------------------ ③ 路由注册
    print("\n3) 路由已注册（静态 + 真打 TestClient）")
    src = (BASE / "admin" / "webapp.py").read_text(encoding="utf-8")
    ok("from admin.routers import media as _router_media" in src,
       "③ webapp.py 里 import 了 routers/media")
    ok("app.include_router(_router_media.router)" in src,
       "③ webapp.py 里 include_router 了 media 路由")
    ok(any(getattr(r, "path", "") == "/api/media" for r in M.router.routes),
       "③ media 路由表里有 /api/media")
    # ⚠️ 当前 FastAPI 的 include_router 会把子路由包成 _IncludedRouter（不摊平进 app.routes），
    #    所以"注册成功"要按 OpenAPI 路径 + 真打一次来判断，别去数 app.routes。
    app0, client0, _tmp0 = make_app()
    ok("/api/media" in app0.openapi().get("paths", {}),
       "③ create_app 之后的 OpenAPI paths 里有 /api/media")

    print("\n4) GET /api/media —— 非法 ref 一律 400")
    r = client0.get("/api/media", params={"ref": "zzz"})
    body = r.json()
    ok(r.status_code == 400 and body.get("ok") is False and body.get("reason") == "bad_ref",
       "④ ref=zzz -> %d %s" % (r.status_code, body.get("reason")))
    r = client0.get("/api/media")           # 没带 ref
    ok(r.status_code == 400 and r.json().get("reason") == "bad_ref",
       "④ 不带 ref -> %d %s" % (r.status_code, r.json().get("reason")))
    for bad in ("..\\..\\config.yaml", "C:/Windows/win.ini",
                "alpha-media://sha256/abc", "local-media://md5/" + MD5):
        r = client0.get("/api/media", params={"ref": bad})
        ok(r.status_code == 400 and r.json().get("reason") == "bad_ref",
           "④ 穿越 / URI 引用 %r -> %d %s" % (bad, r.status_code, r.json().get("reason")))

    print("\n5) 没有本地读通道 -> 404 no_reader（不是 500）")
    r = client0.get("/api/media", params={"ref": MD5})
    body = r.json()
    ok(r.status_code == 404 and body.get("ok") is False and body.get("reason") == "no_reader",
       "⑤ 无 reader -> %d %s" % (r.status_code, body.get("reason")))

    print("\n6) 有读通道 -> 200 + 头（ETag / X-Media-Reason / Cache-Control）")
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    stub = StubMedia(png, "image/png")
    _app, client1, _tmp1 = make_app(reader=StubReader(media=stub))
    r = client1.get("/api/media", params={"ref": MD5})
    ok(r.status_code == 200, "⑥ 正常取图 -> %d" % r.status_code)
    ok(r.content == png, "⑥ 响应体就是取图实现给的字节（%d 字节）" % len(r.content))
    ok(r.headers.get("content-type", "").startswith("image/png"),
       "⑥ Content-Type = %s" % r.headers.get("content-type"))
    ok(r.headers.get("etag") == '"' + MD5 + '"', "⑥ ETag = %s" % r.headers.get("etag"))
    ok(r.headers.get("x-media-reason") == "ok",
       "⑥ X-Media-Reason = %s" % r.headers.get("x-media-reason"))
    cc = r.headers.get("cache-control", "")
    ok(cc in (M.CACHE_CONTROL_OK, "no-cache, must-revalidate"),
       "⑥ Cache-Control = %r（路由设 %r；被 webapp 的 /api/* 中间件改写成 no-cache 时靠 ETag 304 兜住）"
       % (cc, M.CACHE_CONTROL_OK))
    ok(stub.calls == [MD5], "⑥ 传给取图实现的正是 md5（不是路径/URI）：%s" % (stub.calls,))

    print("\n7) If-None-Match 命中 -> 304（不重复解密）")
    r = client1.get("/api/media", params={"ref": MD5},
                    headers={"If-None-Match": '"' + MD5 + '"'})
    ok(r.status_code == 304, "⑦ 带 ETag 再请求 -> %d" % r.status_code)
    ok(len(stub.calls) == 1, "⑦ 304 那次没有再调取图实现（调用次数=%d）" % len(stub.calls))

    print("\n8) LocalMediaError -> 404 + reason（「本机缓存里没有」，不是服务器错）")
    boom = StubMedia(error=LocalMediaError("hardlink 索引里没有 md5=" + MD5,
                                           reason="index_miss", md5=MD5))
    _a, client2, _t2 = make_app(reader=StubReader(media=boom))
    r = client2.get("/api/media", params={"ref": MD5})
    body = r.json()
    ok(r.status_code == 404 and body.get("reason") == "index_miss",
       "⑧ index_miss -> %d %s" % (r.status_code, body.get("reason")))
    ok(bool(body.get("message")) and len(body["message"]) <= 300,
       "⑧ message 有内容且截到 300 字内（%d 字）" % len(body.get("message") or ""))
    for reason in ("no_image_key", "file_missing", "decrypt_failed", "wxgf_failed", "bad_ref"):
        m = StubMedia(error=LocalMediaError("x", reason=reason))
        _a2, c, _t3 = make_app(reader=StubReader(media=m))
        rr = c.get("/api/media", params={"ref": MD5})
        ok(rr.status_code == 404 and rr.json().get("reason") == reason,
           "⑧ %-14s -> %d %s" % (reason, rr.status_code, rr.json().get("reason")))

    print("\n9) 超过 16MB -> 413")
    big = b"x" * (M.MEDIA_MAX_BYTES + 1)
    _a, client3, _t4 = make_app(reader=StubReader(media=StubMedia(big)))
    r = client3.get("/api/media", params={"ref": MD5})
    body = r.json()
    ok(r.status_code == 413 and body.get("reason") == "too_large",
       "⑨ %d 字节 -> %d %s" % (len(big), r.status_code, body.get("reason")))

    print("\n10) 读通道没 local_media() 时退回 data_dir（同一实现）")
    missing = Path(tempfile.mkdtemp(prefix="media-ref-nodir-")) / "db_storage"
    _a, client4, _t5 = make_app(reader=StubReader(media=None, data_dir=str(missing)))
    r = client4.get("/api/media", params={"ref": MD5})
    body = r.json()
    ok(r.status_code == 404 and body.get("reason") == "data_dir_missing",
       "⑩ 目录不存在 -> %d %s（LocalMedia 自己给的 reason）" % (r.status_code, body.get("reason")))
    _a, client5, _t6 = make_app(reader=StubReader(media=None, data_dir=""))
    r = client5.get("/api/media", params={"ref": MD5})
    ok(r.status_code == 404 and r.json().get("reason") == "no_reader",
       "⑩ local_media() 返回 None 且没有 data_dir -> 404 no_reader")

    # ------------------------------------------------------------------ ④ 前端契约
    print("\n11) /api/messages 端到端：每行都有 media_ref 键（池数据源）")
    # 夹具直接用 tests_pool_pages 的（tests_message_render_api 也是这么复用的）。
    import admin.tests.tests_pool_pages as T
    from app import config_loader as CL
    from pool import schema
    pool_tmp = Path(tempfile.mkdtemp(prefix="media-ref-pool-"))
    pool = pool_tmp / "pool.db"
    xml_img = ('<msg><img aeskey="k" hdlength="437830" length="65219" '
               'md5="abcdef00600000000000000000000000" /></msg>')
    xml_img_nomd5 = '<msg><img aeskey="k" cdnthumbwidth="214"/></msg>'
    xml_emoji = ('<msg><emoji fromusername="wxid_x" tousername="%s" type="3" '
                 'md5="abcdef00600000000000000000000000"/></msg>') % T.G1
    rows = [T._raw(1, 1000, "普通文本", "s1"),
            T._raw(2, 2000, xml_img, "s2"),
            T._raw(3, 3000, xml_img_nomd5, "s3"),
            T._raw(4, 4000, xml_emoji, "s4")]
    rows[1]["local_type"] = 3          # 图片
    rows[2]["local_type"] = 3          # 图片（老格式，没有 md5）
    rows[3]["local_type"] = 47         # 表情
    T._make_pool(pool, {T.G1: rows})
    env = T._make_env(pool_tmp)
    old_pool = os.environ.get(schema.ENV_DB_PATH)
    os.environ[schema.ENV_DB_PATH] = str(pool)
    try:
        cfg_msg = CL.load_config("brother", base_dir=env["tmp"], registry_path=env["registry"])
        client_msg = T._make_app(cfg_msg, T.FakeStore())
        data = client_msg.get("/api/messages?group_id=%s&limit=20" % T.G1).json()
    finally:
        if old_pool is None:
            os.environ.pop(schema.ENV_DB_PATH, None)
        else:
            os.environ[schema.ENV_DB_PATH] = old_pool
    items = data.get("items") or []
    ok(len(items) == 4, "⑪ 池路径返回 4 条（实得 %d）" % len(items))
    ok(all("media_ref" in x for x in items),
       "⑪ **每一行**都有 media_ref 键（不是时有时无）")
    by_kind = {}
    for x in items:
        by_kind.setdefault(x.get("kind"), []).append(x)
    imgs = by_kind.get("image") or []
    ok(len(imgs) == 2, "⑪ 两条图片行（实得 %d）" % len(imgs))
    # 列表是「新的在前」，别按位置断言；按 XML 里有没有 md5 分组（这才是因果）。
    with_md5 = [x for x in imgs if "md5=" in (x.get("content_raw") or "")]
    without_md5 = [x for x in imgs if "md5=" not in (x.get("content_raw") or "")]
    ok(len(with_md5) == 1 and with_md5[0].get("media_ref") == MD5,
       "⑪ 有 md5 的图片行 -> %s" % ([x.get("media_ref") for x in with_md5] or "缺行"))
    ok(len(without_md5) == 1 and without_md5[0].get("media_ref") is None,
       "⑪ 没有 md5 的图片行 -> %s" % ([x.get("media_ref") for x in without_md5] or "缺行"))
    ok((by_kind.get("text") or [{}])[0].get("media_ref") is None, "⑪ 文本行 -> None")
    ok((by_kind.get("emoji") or [{}])[0].get("media_ref") is None,
       "⑪ 表情行 -> None（表情有 md5 但不用它取图）")
    ok(data.get("source") == "pool", "⑪ 端到端走的是池数据源（source=%s）" % data.get("source"))

    print("\n12) 前端契约（静态；前端正由主代理同时改）")
    js = BASE / "admin" / "web" / "js" / "pages" / "25-messages.js"
    ok(js.is_file(), "⑫ 25-messages.js 存在（%s）" % js.name)
    src_js = js.read_text(encoding="utf-8") if js.is_file() else ""
    has_url = "/api/media?ref=" in src_js
    has_cls = "msg-img" in src_js
    if has_url and has_cls:
        ok(True, "⑫ 前端已接上：/api/media?ref= 与 msg-img 都在")
    else:
        skip("⑫ 前端还没接上（/api/media?ref=%s，msg-img=%s）—— TODO 主代理写，后端契约已就绪"
             % (has_url, has_cls))

    print("\n13) 反向契约：缓存豁免 + 图表浮层 + 绑定接线（2026-12-07 主代理侧）")
    web_src = (BASE / "admin" / "webapp.py").read_text(encoding="utf-8")
    ok('not path.startswith("/api/media")' in web_src,
       "⑬ /api/media 不被 /api/* 的 no-cache 中间件覆写（按 md5 寻址，缓存一天才对）")
    usage_js = (BASE / "admin" / "web" / "js" / "pages" / "30-usage.js").read_text(encoding="utf-8")
    ok("chart-tip" in usage_js and "bindUsageChart" in usage_js,
       "⑬ 用量图表改成页面浮层（.chart-tip + bindUsageChart）")
    # ⚠️ 注释里会提到 <title>（写明"为什么去掉"），所以先剥掉块注释再断言 —— 判的是**代码**不再产出它
    code_only = re.sub(r"/\*.*?\*/", "", usage_js, flags=re.S)
    ok("<title>" not in code_only,
       "⑬ 图表**代码**里不再产出 SVG 原生 <title>（原来那种要等 1 秒、样式不可控、触屏没有）")
    css_txt = (BASE / "admin" / "web" / "css" / "25-pages-data.css").read_text(encoding="utf-8")
    ok(".chart-tip" in css_txt and ".chart-day" in css_txt, "⑬ 浮层与「高亮这一组」的样式在 25-pages-data.css")
    ok(".msg-img" in css_txt and ".msg-img-err" in css_txt, "⑬ 图片与「取不到」的回退样式都在")
    boot_js = (BASE / "admin" / "web" / "js" / "boot.js").read_text(encoding="utf-8")
    ok("bindUsageChart" in boot_js and "bindMessagesEvents" in boot_js,
       "⑬ 两个新绑定都由 boot.js 的 bootBind 接线（不是顶层立即执行）")

    print("")
    print("[%s] 共 %d 项检查通过，%d 项失败%s"
          % ("OK" if RESULTS["fail"] == 0 else "FAIL", RESULTS["pass"], RESULTS["fail"],
             ("（另有 %d 项跳过：前端待主代理）" % RESULTS["skip"]) if RESULTS["skip"] else ""))
    return 0 if RESULTS["fail"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
