# -*- coding: utf-8 -*-

import json
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
from web_bundle import web_js_text, web_css_text, web_js_files  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

_TMP = Path(tempfile.mkdtemp(prefix="stk-empty-")).resolve()
_LEGACY = _TMP / "legacy"
_DATA_ROOT = _TMP / "v2data"
_OLD_DATA_ROOT = os.environ.get("WXBOT_DATA_ROOT")
_OLD_ACCOUNT = os.environ.get("BOT_ACCOUNT")
os.environ["WXBOT_DATA_ROOT"] = str(_DATA_ROOT)
os.environ.pop("BOT_ACCOUNT", None)

from accounts import sticker_library as SL                     # noqa: E402

RESULTS = {"pass": 0, "fail": 0}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def write_json(path, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def make_shared():

    shared = _LEGACY / "stickers"
    (shared / "whale").mkdir(parents=True, exist_ok=True)
    (shared / "group").mkdir(parents=True, exist_ok=True)
    (shared / "whale" / "w1.png").write_bytes(b"w1")
    (shared / "whale" / "w2.png").write_bytes(b"w2")
    (shared / "group" / "g1.png").write_bytes(b"g1")
    write_json(shared / "whale.json", [
        {"md5": "w1", "file": "w1.png", "tags": ["开心"]},
        {"md5": "w2", "file": "w2.png", "tags": ["吃瓜"]},
    ])
    write_json(shared / "index.json", [
        {"md5": "g1", "file": "g1.png", "count": 3, "tags": ["嘲讽"]},
    ])
    (shared / "_deleted").mkdir(exist_ok=True)
    (shared / "_deleted" / "old.png").write_bytes(b"old")
    (shared / "index.json.bak-0920").write_text("{}", encoding="utf-8")
    (shared / "whale.json.tmp").write_text("{}", encoding="utf-8")
    write_json(shared / "selection.json", {"ids": ["w1"]})
    return shared


def private_dir(acct):
    return (_DATA_ROOT / "accounts" / acct / "stickers").resolve()


def case_no_account(shared):
    print("\n1) 无账号：旧公共 stickers/，不复制、不建目录（行为不变）")
    info = SL.resolve("", base_dir=_LEGACY)
    ok(Path(info["path"]) == shared, "path == legacy/stickers（逐字节同路径）")
    ok(info["scoped"] is False and info["private"] is False and info["shared"] is True,
       "scoped=False / private=False / shared=True")
    ok(info["legacy"] is True and info["image_files"] == 3, "legacy=True / 3 张图")
    ok(not (_DATA_ROOT / "accounts").exists(), "没有账号时不建 accounts/ 目录")


def case_new_is_empty(shared):
    print("\n2)(a) 新账号首次访问 = 空库（0 文件，不从共享库复制）")
    info = SL.resolve("acct_new", base_dir=_LEGACY)
    private = private_dir("acct_new")
    ok(Path(info["path"]).resolve() == private, "path == data/accounts/acct_new/stickers")
    ok(info["source"] in ("private", "bootstrapped") and info["private"] is True,
       "source=private / private=True")
    ok(info["scoped"] is True and info["legacy"] is False, "scoped=True / legacy=False")
    ok(info["image_files"] == 0 and info["empty"] is True, "0 张图 / empty=True")
    ok(sorted(info["manifest"]) == ["index.json", "whale.json"], "两份空 manifest 都已创建")
    ok(read_json(private / "index.json") == [] and read_json(private / "whale.json") == [],
       "manifest 内容是空数组")
    ok(info["bootstrap_files"] == 0, "bootstrap_files=0")
    ok(read_json(private / ".bootstrap.json").get("files") == 0,
       ".bootstrap.json 记录 files=0")
    ok(not (private / "whale" / "w1.png").exists()
       and not (private / "group" / "g1.png").exists(), "共享库图片没有被复制")
    ok(not (private / "_deleted").exists() and not (private / "selection.json").exists(),
       "回收站/私有选择文件没有被复制")
    ok((shared / "whale" / "w1.png").is_file() and (shared / "group" / "g1.png").is_file(),
       "共享库文件原样还在（只读来源没被搬走）")
    return private


def case_idempotent(private):
    print("\n3) 幂等：第二次访问不重写空库")
    before = (private / "index.json").stat().st_mtime_ns
    info = SL.resolve("acct_new", base_dir=_LEGACY)
    after = (private / "index.json").stat().st_mtime_ns
    ok(info["source"] == "private" and info["private"] is True, "第二次仍是本号私有库")
    ok(before == after, "manifest mtime 没变（没有重写）")


def case_import(shared):
    print("\n4)(b) import-shared：复制 3 张图 + 合并 3 条索引，幂等")
    r = SL.import_shared("acct_new", base_dir=_LEGACY)
    private = private_dir("acct_new")
    ok(r.get("ok") is True, "import ok=True")
    ok(r.get("imported_files") == 3 and r.get("copied") == 3, "导入 3 张图（copied=3）")
    ok(r.get("entries_added") == 3, "按 md5 合并 3 条索引")
    ok((private / "whale" / "w1.png").is_file() and (private / "whale" / "w2.png").is_file()
       and (private / "group" / "g1.png").is_file(), "图片按块子目录落地")
    ok(len(read_json(private / "whale.json")) == 2 and len(read_json(private / "index.json")) == 1,
       "manifest 已合并")
    ok(not (private / "_deleted").exists() and not (private / "selection.json").exists(),
       "噪音（回收站/备份/私有选择）没有被导入")
    info = SL.resolve("acct_new", base_dir=_LEGACY)
    ok(info["imported_files"] == 3 and info["imported_at"], "scope 记录 imported_files=3 + 时间")
    ok(info["image_files"] == 3, "库里有 3 张图")

    r2 = SL.import_shared("acct_new", base_dir=_LEGACY)
    ok(r2.get("ok") is True and r2.get("already") is True, "第二次 already=True")
    ok(r2.get("imported_files") == 0 and r2.get("entries_added") == 0, "第二次 0 新增")
    ok(r2.get("skipped") == 3, "第二次跳过 3 个已存在文件")
    ok(len(read_json(private / "whale.json")) == 2,
       "第二次导入不重复追加索引（仍 2 条）")
    ok((shared / "whale" / "w1.png").is_file() and (shared / "group" / "g1.png").is_file(),
       "共享库仍完整（导入只读来源）")


def case_import_merge_keeps_own():
    print("\n5) import-shared 不覆盖本号已有条目")
    info = SL.resolve("acct_merge", base_dir=_LEGACY)
    private = Path(info["path"])
    (private / "group").mkdir(parents=True, exist_ok=True)
    (private / "group" / "own.png").write_bytes(b"own")
    rows = read_json(private / "index.json")
    rows.append({"md5": "own", "file": "own.png", "count": 9, "tags": ["其他"]})
    write_json(private / "index.json", rows)
    r = SL.import_shared("acct_merge", base_dir=_LEGACY)
    merged = read_json(private / "index.json")
    ok(r.get("ok") is True and r.get("entries_added") == 3, "新增 3 条共享索引")
    ok(any(x.get("md5") == "own" for x in merged), "本号自己的条目还在")
    ok(any(x.get("md5") == "g1" for x in merged), "共享条目也进来了")
    ok((private / "group" / "own.png").is_file(), "本号自己的图片没被动")
    whale = read_json(private / "whale.json")
    ok(len(merged) == 2 and len(whale) == 2,
       "块内合并正确：群友 index 2 条（own+g1）、自设 whale 2 条（w1+w2）")


def case_reset(shared):
    print("\n6)(c) reset：清空为空库、保留目录、空 manifest、旧项目零改动")
    private = private_dir("acct_new")
    old_legacy = _LEGACY / "data" / "stickers" / "acct_new"
    old_legacy.mkdir(parents=True, exist_ok=True)
    write_json(old_legacy / "index.json", [{"md5": "old", "file": "old.png"}])
    (old_legacy / "old.png").write_bytes(b"old")
    r = SL.reset("acct_new")
    ok(r.get("ok") is True, "reset ok=True")
    ok(private.is_dir(), "目录保留（没有被删）")
    ok(sorted(p.name for p in private.iterdir()) == [".bootstrap.json", "index.json", "whale.json"],
       "目录里只剩空 manifest + 标记")
    ok(read_json(private / "index.json") == [] and read_json(private / "whale.json") == [],
       "manifest 已写回空数组")
    ok(not (private / "whale").exists() and not (private / "group").exists(),
       "图片子目录已清空")
    ok(r.get("removed") >= 3, "removed 统计删掉的项（至少 3 个图片文件）")
    ok((shared / "whale" / "w1.png").is_file() and (shared / "group" / "g1.png").is_file(),
       "共享库一个文件都没少")
    ok((old_legacy / "index.json").is_file() and (old_legacy / "old.png").is_file(),
       "旧按号目录一个文件都没少（旧项目只读）")
    info = SL.resolve("acct_new", base_dir=_LEGACY)
    ok(info["image_files"] == 0 and info["empty"] is True, "清空后读到的就是空库")
    ok(info["imported_at"] == "", "旧 imported 记录已随重建清掉")
    ok(info["reset_at"], "scope 记录 reset_at")
    r2 = SL.reset("acct_fresh_reset")
    ok(r2.get("ok") is True and private_dir("acct_fresh_reset").is_dir(),
       "对不存在的库 reset 也能建出空库目录")


def case_default_no_legacy(shared):
    print("\n7)(d) 有账号默认不回退 legacy（旧按号 / 共享都不读）")
    old = _LEGACY / "data" / "stickers" / "acct_old"
    old.mkdir(parents=True, exist_ok=True)
    write_json(old / "index.json", [{"md5": "o", "file": "o.png", "count": 1}])
    (old / "o.png").write_bytes(b"o")
    info = SL.resolve("acct_old", base_dir=_LEGACY)
    private = private_dir("acct_old")
    ok(Path(info["path"]).resolve() == private, "旧按号存在也不读：path == 本号私有层")
    ok(info["source"] == "private" and info["private"] is True, "source=private / private=True")
    ok(info["image_files"] == 0, "本号空库（0 张），没有借旧按号目录")
    ok(old.is_dir() and (old / "o.png").is_file(), "旧按号目录原样保留")

    info2 = SL.resolve("acct_old_shared", base_dir=_LEGACY)
    ok(Path(info2["path"]).resolve() == private_dir("acct_old_shared"),
       "共享库存在也不读：path == 本号私有层")
    ok(info2["shared"] is False and info2["image_files"] == 0, "shared=False / 0 张")
    ok(not (_DATA_ROOT / "accounts" / "acct_old_shared" / "stickers" / "group").exists(),
       "没有从共享库复制 group/")


def case_fallback_true(shared):
    print("\n8)(+) legacy_fallback=true：旧按号只读；旧共享库首次访问自动导入一次")
    old = _LEGACY / "data" / "stickers" / "acct_fb"
    old.mkdir(parents=True, exist_ok=True)
    write_json(old / "index.json", [{"md5": "f", "file": "f.png", "count": 1}])
    (old / "f.png").write_bytes(b"f")
    info = SL.resolve("acct_fb", base_dir=_LEGACY, legacy_fallback=True)
    ok(Path(info["path"]) == old and info["source"] == "legacy_account",
       "旧按号目录优先：source=legacy_account（只读、不复制）")
    ok(not private_dir("acct_fb").exists(), "没有建本号私有目录（旧项目只读）")

    info2 = SL.resolve("acct_fb_shared", base_dir=_LEGACY, legacy_fallback=True)
    private2 = private_dir("acct_fb_shared")
    ok(Path(info2["path"]).resolve() == private2 and info2["source"] == "private",
       "没有旧按号时首次访问自动导入旧共享库 -> source=private")
    ok(info2["legacy_imported"] is True and info2["imported_files"] == 3,
       "legacy_imported=True / imported_files=3（旧库 3 张）")
    ok(info2["legacy_imported_files"] == 3, "legacy_imported_files=3（归属行历史张数）")
    ok(info2["image_files"] == 3 and info2["empty"] is False, "本号私有库有 3 张图")
    marker = read_json(private2 / ".bootstrap.json")
    ok(marker.get("source") == "legacy" and marker.get("mode") == "imported_legacy",
       ".bootstrap.json 记 source=legacy / mode=imported_legacy")
    ok((shared / "whale" / "w1.png").is_file() and (shared / "group" / "g1.png").is_file(),
       "旧共享库一个文件没少（只读来源）")
    info2b = SL.resolve("acct_fb_shared", base_dir=_LEGACY, legacy_fallback=True)
    ok(info2b["source"] == "private" and info2b["imported_files"] == 3,
       "第二次访问仍是私有库（不重复导入）")

    ok(SL.legacy_fallback_from_config({}) is False, "配置缺失 -> 默认 False")
    ok(SL.legacy_fallback_from_config({"accounts": {"sticker_legacy_fallback": True}}) is True,
       "配置 true -> True")
    ok(SL.legacy_fallback_from_config(
        {"accounts": {"sticker_legacy_fallback": "false"}}) is False, "字符串 false -> False")


def case_lock():
    print("\n9)(+) 账号级锁：拿不到锁时 import/reset 明确报 busy，不写坏库")
    info = SL.resolve("acct_locked", base_dir=_LEGACY)
    ok(info["private"] is True, "先建空库")
    lock = _DATA_ROOT / "accounts" / "acct_locked" / "stickers.bootstrap.lock"
    lock.write_text("held", encoding="utf-8")
    try:
        r = SL.import_shared("acct_locked", base_dir=_LEGACY)
        ok(r.get("ok") is False and "正在进行" in (r.get("error") or ""),
           "import 拿不到锁 -> ok=False / 明确 busy")
        r = SL.reset("acct_locked")
        ok(r.get("ok") is False and "正在进行" in (r.get("error") or ""),
           "reset 拿不到锁 -> ok=False / 明确 busy")
    finally:
        lock.unlink(missing_ok=True)
    r = SL.reset("acct_locked")
    ok(r.get("ok") is True, "锁释放后 reset 成功")


def case_no_shared_manifest():
    print("\n10)(+) 没有共享 manifest：新号仍是空库；import 明确报“没有可导入”")
    empty_legacy = _TMP / "legacy-empty"
    (empty_legacy / "stickers").mkdir(parents=True)
    info = SL.resolve("acct_nosrc", base_dir=empty_legacy)
    ok(info["private"] is True and info["image_files"] == 0, "新号空库")
    r = SL.import_shared("acct_nosrc", base_dir=empty_legacy)
    ok(r.get("ok") is False and "没有可导入" in (r.get("error") or ""),
       "import -> 明确报没有可导入内容")


def case_bad_id(shared):
    print("\n11) 非法账号 id：不抛、不进入私有层")
    try:
        info = SL.resolve("../evil", base_dir=_LEGACY)
        ok(True, "resolve 不抛异常")
    except Exception as e:                                   # noqa: BLE001
        info = {}
        ok(False, "resolve 抛了异常：%s" % e)
    ok(info.get("scoped") is True and info.get("private") is False,
       "非法 id 不进入私有层")


def case_read_path(shared):
    print("\n12)(f) app.account_paths.read_path 走同一个开关")
    from app.account_paths import read_path, sticker_legacy_fallback
    os.environ["BOT_ACCOUNT"] = "acct_new"
    try:
        p = read_path("stickers", base_dir=str(_LEGACY))
        ok(Path(p).resolve() == private_dir("acct_new"), "read_path == 本号私有层")
        ok(sticker_legacy_fallback({}) is False, "sticker_legacy_fallback 默认 False")
        ok(sticker_legacy_fallback({"accounts": {"sticker_legacy_fallback": True}}) is True,
           "sticker_legacy_fallback 读配置 true")
    finally:
        os.environ.pop("BOT_ACCOUNT", None)


def case_api(shared):
    print("\n13)(f) API：GET 空库 / POST import-shared / POST reset(confirm)")
    from fastapi.testclient import TestClient
    import admin.webapp as W
    import expression.stickers as ST

    registry = _DATA_ROOT / "accounts.json"
    write_json(registry, {"schema": "accounts.v1", "selected": "api1", "accounts": {
        "api1": {"id": "api1", "subject_id": "wxid_api1", "display_name": "测试号",
                 "state": "ready", "handle_generation": 1, "enabled": True,
                 "groups": [], "sources": [], "secrets": []}}})
    cfg = {"web": {"host": "127.0.0.1", "port": 8787},
           "bot": {"name": "测试机器人", "groups": []}, "ai": {},
           "accounts": {"registry_path": str(registry)}}
    old_base = W.BASE_DIR
    old_seed, old_migrate = W._seed_persona, ST.migrate_group_images
    W.BASE_DIR = _LEGACY
    W._seed_persona = lambda *a, **k: None
    ST.migrate_group_images = lambda *a, **k: 0

    def client_for(acct):
        app = W.create_app(None, None, cfg)
        app.state.account_id = acct
        W._ACTIVE_APP = app
        return TestClient(app, base_url="http://127.0.0.1"), app

    try:
        client, app = client_for("api1")
        d = client.get("/api/stickers").json()
        scope = d.get("scope") or {}
        ok(d.get("total") == 0 and d.get("grand_total") == 0, "GET 首次：空库 0 条")
        ok(scope.get("private") is True and scope.get("source") == "private",
           "scope=private")
        ok(scope.get("bootstrap_files") == 0, "scope.bootstrap_files=0")
        ok(scope.get("image_files") == 0 and scope.get("empty") is True, "scope 空库标记")
        api_private = Path(scope.get("path") or "")
        ok((api_private / "index.json").is_file() and (api_private / "whale.json").is_file(),
           "私有空 manifest 已落地")
        before = (api_private / "index.json").stat().st_mtime_ns
        client.get("/api/stickers")
        ok((api_private / "index.json").stat().st_mtime_ns == before, "二次 GET 不重写")

        res = client.post("/api/stickers/import-shared", json={})
        ok(res.status_code == 200, "POST import-shared -> 200")
        body = res.json()
        ok(body.get("imported") == 3, "导入 3 个文件")
        ok((body.get("scope") or {}).get("imported_files") == 3, "scope.imported_files=3")
        d2 = client.get("/api/stickers").json()
        ok(d2.get("total") == 3, "导入后 GET total=3")
        res2 = client.post("/api/stickers/import-shared", json={})
        ok(res2.status_code == 200 and res2.json().get("imported") == 0,
           "再次 import -> 0（幂等）")

        bad = client.post("/api/stickers/reset", json={})
        ok(bad.status_code == 400, "reset 缺 confirm -> 400")
        ok(client.get("/api/stickers").json().get("total") == 3, "400 后数据没被清")
        res3 = client.post("/api/stickers/reset", json={"confirm": "RESET"})
        ok(res3.status_code == 200 and res3.json().get("ok") is True, "reset confirm=RESET -> 200")
        ok(api_private.is_dir(), "reset 后目录保留")
        ok(read_json(api_private / "index.json") == [], "reset 后 manifest 为空")
        d3 = client.get("/api/stickers").json()
        ok(d3.get("total") == 0, "reset 后 GET total=0")
        ok((d3.get("scope") or {}).get("reset_at"), "scope 有 reset_at")
        ok((shared / "group" / "g1.png").is_file(), "API reset 没动共享库")

        # 有账号默认不回退：legacy 目录存在也读空库
        old = _LEGACY / "data" / "stickers" / "api_legacy"
        old.mkdir(parents=True, exist_ok=True)
        write_json(old / "index.json", [{"md5": "lg", "file": "lg.png"}])
        client2, app2 = client_for("api_legacy")
        d4 = client2.get("/api/stickers").json()
        ok((d4.get("scope") or {}).get("source") == "private" and d4.get("total") == 0,
           "默认不回退：旧按号目录存在也读本号空库")

        # 无账号：仍读共享、不建目录
        client3, app3 = client_for("")
        d5 = client3.get("/api/stickers").json()
        scope5 = d5.get("scope") or {}
        ok(scope5.get("scoped") is False and scope5.get("shared") is True,
           "无账号：scope=shared")
        ok(Path(scope5.get("path") or "").resolve() == shared.resolve(),
           "无账号：path == 旧公共 stickers/")
        r = client3.post("/api/stickers/import-shared", json={})
        ok(r.status_code == 400, "无账号 import-shared -> 400")
    finally:
        W.BASE_DIR = old_base
        W._seed_persona, ST.migrate_group_images = old_seed, old_migrate
        W._ACTIVE_APP = None


def case_frontend():
    print("\n14)(f) 前端：两个按钮 + 两个接口 + confirm=RESET + data-tab 仍 13")
    html = (BASE / "admin" / "web" / "index.html").read_text(encoding="utf-8")
    js = web_js_text(BASE / "admin" / "web")
    ok('id="stImportShared"' in html, "index.html 有 #stImportShared（从共享库导入）")
    ok('id="stResetLib"' in html, "index.html 有 #stResetLib（清空重建）")
    ok("从共享库导入" in html and "清空重建" in html, "按钮文案正确")
    ok("function renderStickerScope" in js, "app.js 有 renderStickerScope")
    ok("/api/stickers/import-shared" in js, "app.js 请求 POST /api/stickers/import-shared")
    ok("/api/stickers/reset" in js and "confirm: 'RESET'" in js,
       "app.js 请求 POST /api/stickers/reset 且带 confirm RESET")
    ok("can_import_shared" in js and "can_reset" in js, "按 scope 控制两个按钮显隐")
    ok("data-tab=" in html and html.count("data-tab=") == 13, "data-tab 仍然恰好 13 处")
    ok('data-tab="stickers"' in html, "表情页 data-tab=stickers 未变")


def main():
    shared = make_shared()
    case_no_account(shared)
    private = case_new_is_empty(shared)
    case_idempotent(private)
    case_import(shared)
    case_import_merge_keeps_own()
    case_reset(shared)
    case_default_no_legacy(shared)
    case_fallback_true(shared)
    case_lock()
    case_no_shared_manifest()
    case_bad_id(shared)
    case_read_path(shared)
    case_api(shared)
    case_frontend()

    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
