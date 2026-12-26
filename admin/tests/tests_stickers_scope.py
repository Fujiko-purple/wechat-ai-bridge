# -*- coding: utf-8 -*-

import json
import os
import sys
import tempfile
import types
from pathlib import Path

from fastapi.testclient import TestClient

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
from web_bundle import web_js_text, web_css_text, web_js_files  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

_TMP = Path(tempfile.mkdtemp(prefix="stk-scope-")).resolve()
_LEGACY = _TMP / "legacy"
_DATA_ROOT = _TMP / "v2data"
_OLD_DATA_ROOT = os.environ.get("WXBOT_DATA_ROOT")
_OLD_ACCOUNT = os.environ.get("BOT_ACCOUNT")
os.environ["WXBOT_DATA_ROOT"] = str(_DATA_ROOT)
os.environ.pop("BOT_ACCOUNT", None)

import admin.webapp as W                                          # noqa: E402
import expression.stickers as ST                                 # noqa: E402
from accounts import sticker_library as SL                        # noqa: E402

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


def make_env():
    shared = _LEGACY / "stickers"
    (shared / "whale").mkdir(parents=True)
    (shared / "group").mkdir(parents=True)
    (shared / "whale" / "w1.png").write_bytes(b"w1")
    (shared / "group" / "g1.png").write_bytes(b"g1")
    write_json(shared / "whale.json", [{"md5": "w1", "file": "w1.png", "tags": ["开心"]}])
    write_json(shared / "index.json", [{"md5": "g1", "file": "g1.png", "count": 4,
                                        "tags": ["嘲讽"]}])
    # 旧按号目录（默认不应被读）
    for acct in ("acct_old", "acct_fb"):
        old = _LEGACY / "data" / "stickers" / acct
        write_json(old / "index.json", [{"md5": "old", "file": "old.png", "count": 1}])
        (old / "group").mkdir(parents=True, exist_ok=True)
        (old / "group" / "old.png").write_bytes(b"old")
    registry = _DATA_ROOT / "accounts.json"
    write_json(registry, {"schema": "accounts.v1", "selected": "new", "accounts": {
        "new": {"id": "new", "subject_id": "wxid_new", "display_name": "助手乙",
                "state": "ready", "handle_generation": 1, "enabled": True,
                "groups": [{"id": "10003@chatroom", "label": "正式群",
                            "sandbox": False}], "sources": [], "secrets": []},
        "acct_old": {"id": "acct_old", "subject_id": "wxid_old", "display_name": "旧号",
                     "state": "ready", "handle_generation": 1, "enabled": True,
                     "groups": [], "sources": [], "secrets": []},
        "acct_fb": {"id": "acct_fb", "subject_id": "wxid_fb", "display_name": "回退号",
                    "state": "ready", "handle_generation": 1, "enabled": True,
                    "groups": [], "sources": [], "secrets": []},
        "broken": {"id": "broken", "subject_id": "wxid_broken", "display_name": "坏盘号",
                   "state": "ready", "handle_generation": 1, "enabled": True,
                   "groups": [], "sources": [], "secrets": []},
        "envacct": {"id": "envacct", "subject_id": "wxid_env", "display_name": "环境号",
                    "state": "ready", "handle_generation": 1, "enabled": True,
                    "groups": [], "sources": [], "secrets": []},
        "heir": {"id": "heir", "subject_id": "wxid_heir", "display_name": "继承号",
                 "state": "ready", "handle_generation": 1, "enabled": True,
                 "groups": [], "sources": [], "secrets": []}}})
    return shared, registry


def make_client(registry, account_id="new", extra_accounts=None):
    cfg = {
        "web": {"host": "127.0.0.1", "port": 8787},
        "bot": {"name": "测试机器人",
                "groups": [{"id": "10003@chatroom", "label": "正式群",
                            "sandbox": False}]},
        "ai": {},
        "accounts": {"registry_path": str(registry)},
    }
    if extra_accounts:
        cfg["accounts"].update(extra_accounts)
    old_seed, old_migrate = W._seed_persona, ST.migrate_group_images
    W._seed_persona = lambda *a, **k: None
    ST.migrate_group_images = lambda *a, **k: 0
    try:
        app = W.create_app(None, None, cfg)
    finally:
        W._seed_persona, ST.migrate_group_images = old_seed, old_migrate
    app.state.account_id = account_id
    W._ACTIVE_APP = app
    return TestClient(app, base_url="http://127.0.0.1"), app


def case_empty(shared, registry):
    print("\n1) 有账号：GET 首次 = 本号空库（不复制共享库）")
    client, app = make_client(registry, "new")
    try:
        res = client.get("/api/stickers")
        ok(res.status_code == 200, "HTTP 200")
        d = res.json()
        scope = d.get("scope") or {}
        ok(d.get("total") == 0 and d.get("grand_total") == 0, "0 条表情（空库）")
        ok(scope.get("account_id") == "new" and scope.get("scoped") is True,
           "scope.account_id=new / scoped=True")
        ok(scope.get("private") is True and scope.get("source") == "private",
           "scope.private=True / source=private")
        ok(scope.get("label") == "本号专属表情库", "label=本号专属表情库")
        ok(scope.get("display_name") == "助手乙", "display_name=助手乙")
        ok(scope.get("needs_bootstrap") is False, "needs_bootstrap=False")
        ok(scope.get("bootstrap_files") == 0, "scope.bootstrap_files=0")
        ok(scope.get("image_files") == 0 and scope.get("empty") is True, "scope 空库标记")
        expected = (_DATA_ROOT / "accounts" / "new" / "stickers").resolve()
        ok(Path(scope.get("path") or "").resolve() == expected,
           "scope.path == data/accounts/new/stickers")
        ok((expected / "index.json").is_file() and read_json(expected / "index.json") == [],
           "私有空 manifest 已落地")
        ok(not (expected / "group" / "g1.png").exists()
           and not (expected / "whale" / "w1.png").exists(), "共享库图片没有被复制")
        ok(scope.get("can_import_shared") is True and scope.get("can_reset") is True,
           "两个动作都可用")

        before = (expected / "index.json").stat().st_mtime_ns
        d2 = client.get("/api/stickers").json()
        after = (expected / "index.json").stat().st_mtime_ns
        ok(before == after, "二次 GET 不重复写（manifest mtime 不变）")
        ok((d2.get("scope") or {}).get("source") == "private",
           "二次 GET scope.source=private")
    finally:
        W._ACTIVE_APP = None


def case_import(shared, registry):
    print("\n2) POST /api/stickers/import-shared：导入 + 幂等")
    client, app = make_client(registry, "new")
    private = _DATA_ROOT / "accounts" / "new" / "stickers"
    try:
        res = client.post("/api/stickers/import-shared", json={})
        ok(res.status_code == 200, "POST import-shared -> 200")
        d = res.json()
        ok(d.get("imported") == 2 and d.get("imported_files") == 2, "导入 2 个文件")
        ok(d.get("imported_entries") == 2, "新增 2 条索引")
        ok((d.get("scope") or {}).get("imported_files") == 2, "scope.imported_files=2")
        d2 = client.get("/api/stickers").json()
        ok(d2.get("total") == 2, "导入后 GET total=2")
        scope2 = d2.get("scope") or {}
        ok(scope2.get("imported_files") == 2 and scope2.get("imported_at"),
           "GET scope 显示 imported 数量/时间")
        ok((private / "group" / "g1.png").is_file()
           and (private / "whale" / "w1.png").is_file(), "图片已复制到本号")
        res2 = client.post("/api/stickers/import-shared", json={})
        ok(res2.status_code == 200 and res2.json().get("imported") == 0,
           "再次导入 -> 0（幂等）")
        ok(res2.json().get("skipped") == 2, "再次导入跳过 2 个已存在文件")
        ok((shared / "group" / "g1.png").is_file(), "共享库没被动")
    finally:
        W._ACTIVE_APP = None


def case_runtime_reload(shared, registry):
    print("\n2b) 回退模式 + 运行时：导入后页面从 shared 立即切到本号私有库")
    client, app = make_client(registry, "rt_fb",
                              extra_accounts={"sticker_legacy_fallback": True})
    private = (_DATA_ROOT / "accounts" / "rt_fb" / "stickers").resolve()

    class FakeRuntime:
        """只模拟 AccountRuntime 与表情库有关的两件事：stickers_dir / reload_stickers。"""

        def __init__(self):
            self._dir = shared
            self.stickers = types.SimpleNamespace(dir=str(shared))

        @property
        def stickers_dir(self):
            return self._dir

        def reload_stickers(self):
            has = ((private / "index.json").is_file()
                   or (private / "whale.json").is_file())
            self._dir = private if has else shared
            self.stickers = types.SimpleNamespace(dir=str(self._dir))
            return self.stickers

    rt = FakeRuntime()
    app.state.runtime = rt
    try:
        d = client.get("/api/stickers").json()
        ok((d.get("scope") or {}).get("source") == "shared", "导入前：运行时指共享库")
        ok(Path(rt.stickers_dir) == shared, "导入前 runtime.stickers_dir == shared")
        res = client.post("/api/stickers/import-shared", json={})
        ok(res.status_code == 200, "共享 -> 本号导入成功")
        ok((res.json().get("scope") or {}).get("source") == "private",
           "导入后 scope 立即变 private（调用了 runtime.reload_stickers）")
        ok(Path(rt.stickers_dir).resolve() == private, "导入后 runtime.stickers_dir == 本号私有库")
        d2 = client.get("/api/stickers").json()
        ok((d2.get("scope") or {}).get("private") is True, "后续 GET 仍是本号私有库")
        ok(d2.get("total") == 2, "数据来自本号（2 条）")
    finally:
        app.state.runtime = None
        W._ACTIVE_APP = None


def case_reset(shared, registry):
    print("\n3) POST /api/stickers/reset：二次确认 + 清空保留目录")
    client, app = make_client(registry, "new")
    private = _DATA_ROOT / "accounts" / "new" / "stickers"
    try:
        bad = client.post("/api/stickers/reset", json={})
        ok(bad.status_code == 400, "缺 confirm -> 400")
        ok(client.get("/api/stickers").json().get("total") == 2, "400 时数据没被清")
        bad2 = client.post("/api/stickers/reset", json={"confirm": "reset"})
        ok(bad2.status_code == 400, "confirm 大小写不对 -> 400")
        res = client.post("/api/stickers/reset", json={"confirm": "RESET"})
        ok(res.status_code == 200 and res.json().get("ok") is True, "confirm=RESET -> 200")
        ok(private.is_dir(), "目录保留")
        ok(read_json(private / "index.json") == [] and read_json(private / "whale.json") == [],
           "空 manifest 已写回")
        ok(not (private / "group").exists() and not (private / "whale").exists(),
           "图片已清空")
        d = client.get("/api/stickers").json()
        ok(d.get("total") == 0, "清空后 GET total=0")
        scope = d.get("scope") or {}
        ok(scope.get("reset_at") and scope.get("imported_at") == "", "scope 显示 reset_at")
        ok((shared / "group" / "g1.png").is_file(), "共享库没被动")
    finally:
        W._ACTIVE_APP = None


def case_failure(registry):
    print("\n4) 建空库失败：scope 如实标错；POST bootstrap -> 500；恢复后 200")
    client, app = make_client(registry, "broken")
    private = _DATA_ROOT / "accounts" / "broken" / "stickers"
    real_write = SL._write_json_atomic

    def boom(path, data):
        raise OSError("模拟磁盘写失败")

    SL._write_json_atomic = boom
    try:
        d = client.get("/api/stickers").json()
        scope = d.get("scope") or {}
        ok(scope.get("private") is True and scope.get("has_manifest") is False,
           "失败时仍指向本号私有层（不回落旧项目）")
        ok("模拟磁盘写失败" in (scope.get("error") or ""), "scope.error 带失败原因")
        ok(scope.get("needs_bootstrap") is True, "needs_bootstrap=True（页面可重试）")
        res = client.post("/api/stickers/bootstrap", json={})
        ok(res.status_code == 500, "POST bootstrap 失败 -> 500")
        ok(not (private / "index.json").is_file(), "失败时没有半截 manifest")
        ok((_LEGACY / "stickers" / "group" / "g1.png").is_file(),
           "失败时也没有去动共享库")
    finally:
        SL._write_json_atomic = real_write
    res = client.post("/api/stickers/bootstrap", json={})
    ok(res.status_code == 200 and res.json().get("ok") is True, "修好后 POST -> 200")
    d2 = client.get("/api/stickers").json()
    ok((d2.get("scope") or {}).get("private") is True
       and (d2.get("scope") or {}).get("needs_bootstrap") is False,
       "修复后 needs_bootstrap=False")
    W._ACTIVE_APP = None


def case_no_legacy_default(shared, registry):
    print("\n5) 有账号默认不回退 legacy（旧按号目录存在也读空库）")
    client, app = make_client(registry, "acct_old")
    try:
        d = client.get("/api/stickers").json()
        scope = d.get("scope") or {}
        ok(scope.get("source") == "private" and scope.get("private") is True,
           "source=private（不是 legacy_account）")
        ok(d.get("total") == 0, "读本号空库（0 条），没有借旧按号目录")
        expected = (_DATA_ROOT / "accounts" / "acct_old" / "stickers").resolve()
        ok(Path(scope.get("path") or "").resolve() == expected, "path 是本号私有层")
        ok((_LEGACY / "data" / "stickers" / "acct_old" / "group" / "old.png").is_file(),
           "旧按号目录文件原样保留")
    finally:
        W._ACTIVE_APP = None


def case_fallback_true(shared, registry):
    print("\n6) accounts.sticker_legacy_fallback=true：才读旧按号目录")
    client, app = make_client(registry, "acct_fb",
                              extra_accounts={"sticker_legacy_fallback": True})
    try:
        d = client.get("/api/stickers").json()
        scope = d.get("scope") or {}
        ok(scope.get("source") == "legacy_account", "source=legacy_account")
        ok(scope.get("fallback") is True, "scope.fallback=True")
        ok(d.get("total") == 1, "读到旧按号目录 1 条")
        ok(not (_DATA_ROOT / "accounts" / "acct_fb" / "stickers").exists(),
           "没有往本号私有层复制")
        ok(scope.get("can_import_shared") is False,
           "旧按号回退不给“从共享库导入”（避免建私有库遮住旧按号目录）")
    finally:
        W._ACTIVE_APP = None


def case_bot_account_env(shared, registry):
    print("\n7) 默认启动（BOT_ACCOUNT 环境、没有 app.state.account_id）：仍认本号空库")
    client, app = make_client(registry, account_id="")
    old = os.environ.get("BOT_ACCOUNT")
    os.environ["BOT_ACCOUNT"] = "envacct"
    try:
        d = client.get("/api/stickers").json()
        scope = d.get("scope") or {}
        ok(scope.get("account_id") == "envacct" and scope.get("private") is True,
           "BOT_ACCOUNT=envacct -> scope 认 envacct / private=True")
        expected = (_DATA_ROOT / "accounts" / "envacct" / "stickers").resolve()
        ok(Path(scope.get("path") or "").resolve() == expected,
           "默认启动路径也走 accounts/envacct/stickers")
        ok(d.get("total") == 0, "空库 0 条")
    finally:
        if old is None:
            os.environ.pop("BOT_ACCOUNT", None)
        else:
            os.environ["BOT_ACCOUNT"] = old
        W._ACTIVE_APP = None


def case_no_account(shared, registry):
    print("\n8) 无账号：共享表达式标注，不复制（默认行为不变）")
    client, app = make_client(registry, account_id="")
    try:
        d = client.get("/api/stickers").json()
        scope = d.get("scope") or {}
        ok(scope.get("scoped") is False and scope.get("private") is False,
           "无账号：scoped=False / private=False")
        ok(scope.get("shared") is True and scope.get("label") == "共享表情库（无账号上下文）",
           "无账号：label 明确写共享（不冒充按号）")
        ok(Path(scope.get("path") or "").resolve() == shared.resolve(),
           "无账号：path == 旧公共 stickers/")
        ok(scope.get("can_import_shared") is False and scope.get("can_reset") is False,
           "无账号：两个动作都不可用")
        import shutil
        shutil.rmtree(_DATA_ROOT / "accounts" / "new", ignore_errors=True)
        ok(not (_DATA_ROOT / "accounts" / "new" / "stickers").exists(),
           "无账号：没有建私有表情目录")
        res = client.post("/api/stickers/bootstrap", json={})
        ok(res.status_code == 400, "无账号 POST bootstrap -> 400")
        res2 = client.post("/api/stickers/import-shared", json={})
        ok(res2.status_code == 400, "无账号 POST import-shared -> 400")
        res3 = client.post("/api/stickers/reset", json={"confirm": "RESET"})
        ok(res3.status_code == 400, "无账号 POST reset -> 400")
    finally:
        W._ACTIVE_APP = None


def case_legacy_inherit(shared, registry):
    print("\n8b) 按账号继承：heir=true -> 首次 GET 自动导入旧共享库（账号甲场景）")
    client, app = make_client(registry, "heir",
                              extra_accounts={"sticker_legacy_fallback": ["heir"]})
    private = (_DATA_ROOT / "accounts" / "heir" / "stickers").resolve()
    try:
        d = client.get("/api/stickers").json()
        scope = d.get("scope") or {}
        ok(d.get("total") == 2, "首次 GET 自动导入 -> total=2（不再是 0）")
        ok(scope.get("source") == "private" and scope.get("private") is True,
           "source=private（导入后读本号私有层）")
        ok(scope.get("legacy_imported") is True and scope.get("imported_files") == 2,
           "scope.legacy_imported=True / imported_files=2")
        ok(scope.get("legacy_imported_files") == 2, "scope.legacy_imported_files=2")
        ok(scope.get("bootstrap_source") == "legacy"
           and scope.get("bootstrap_mode") == "imported_legacy",
           ".bootstrap.json 记 source=legacy / mode=imported_legacy")
        ok(scope.get("label") == "本号专属表情库（已从旧库导入 2 张）",
           "label 明确写「本号专属（已从旧库导入 2 张）」")
        ok((private / "whale" / "w1.png").is_file()
           and (private / "group" / "g1.png").is_file(), "图片已落到本号私有库")
        before = (private / ".bootstrap.json").stat().st_mtime_ns
        d2 = client.get("/api/stickers").json()
        after = (private / ".bootstrap.json").stat().st_mtime_ns
        ok(d2.get("total") == 2 and before == after, "第二次 GET 不重复导入（mtime 不变）")
        ok((shared / "group" / "g1.png").is_file(), "旧共享库原样保留（只读）")
    finally:
        W._ACTIVE_APP = None


    client2, app2 = make_client(registry, "new",
                                extra_accounts={"sticker_legacy_fallback": ["heir"]})
    try:
        d3 = client2.get("/api/stickers").json()
        ok(d3.get("total") == 0, "new 未被列出 -> 空库 0 条（助手乙不继承）")
        sc = d3.get("scope") or {}
        ok(sc.get("private") is True and sc.get("legacy_imported") is False,
           "new source=private / 无 legacy 导入记录")
    finally:
        W._ACTIVE_APP = None


def case_frontend():
    print("\n9) 前端占位：归属提示 + 两个动作按钮 + 真实来源渲染")
    html = (BASE / "admin" / "web" / "index.html").read_text(encoding="utf-8")
    js = web_js_text(BASE / "admin" / "web")
    ok('id="stScope"' in html, "index.html 有 #stScope 归属提示")
    ok('id="stImportShared"' in html, "index.html 有 #stImportShared（从共享库导入）")
    ok('id="stResetLib"' in html, "index.html 有 #stResetLib（清空重建）")
    ok("从共享库导入" in html and "清空重建" in html, "按钮文案正确")
    ok("function renderStickerScope" in js, "app.js 有 renderStickerScope")
    ok("/api/stickers/import-shared" in js, "app.js 请求 POST /api/stickers/import-shared")
    ok("/api/stickers/reset" in js and "confirm: 'RESET'" in js,
       "app.js 请求 POST /api/stickers/reset 且带 confirm=RESET")
    ok("d.scope" in js and "needs_bootstrap" in js, "渲染读 scope / needs_bootstrap（不写死）")
    ok("can_import_shared" in js and "can_reset" in js, "按 scope 控制两个按钮显隐")
    ok("legacy_imported" in js and "已从旧库导入" in js,
       "归属行区分「已从旧库导入 N 张」")
    ok("读的是旧项目共享库（建议导入）" in js, "共享回退提示「建议导入」")
    ok(html.count("data-tab=") == 13, "data-tab 仍然恰好 13 处")

    print("\n9b) 拖拽导入：整页可拖、默认零占位（2026-12-07 用户：「挤压下面表情包的位置」）")
    drops = (BASE / "admin" / "web" / "js" / "core" / "70-events.js").read_text(encoding="utf-8")
    css = web_css_text(BASE / "admin" / "web")
    ok('id="stDropOverlay"' in html, "index.html 有拖拽提示层 #stDropOverlay")
    ok('id="stDropZone"' in html and 'class="sub st-drop-status" id="stDropZone" hidden' in html,
       "#stDropZone 退化成页头里的**状态行**（默认 hidden，不再占两行横幅）")
    banner_gone = "也可以把表情图片<b>直接拖到这里</b>" not in html
    ok(banner_gone, "原来那条通栏横幅已删除（它在筛选栏和网格之间，挤压表情网格）")
    ok('$('#page-stickers')' in drops and "dragenter" in drops and "dragover" in drops
       and "dragleave" in drops and "'drop'" in drops,
       "拖拽事件绑在 #page-stickers（整页可拖），不是绑某个小框")
    ok("stHasFiles" in drops and "indexOf.call(t, 'Files')" in drops,
       "只认 Files：拖文字/链接（页面里选字拖拽）不会弹提示")
    ok("stDepth" in drops, "dragenter/dragleave 计数器（拖过子元素会连发 leave，不复位会闪）")
    ok(".st-drop-overlay{" in css and "pointer-events:none" in css,
       "提示层 pointer-events:none（出现时照样能点页面）")
    ok(".st-drop-status[hidden]{display:none}" in css,
       "状态行 hidden 显式 display:none（项目踩过 4 次的坑）")


def main():
    shared, registry = make_env()
    old_base = W.BASE_DIR
    W.BASE_DIR = _LEGACY
    try:
        case_empty(shared, registry)
        case_import(shared, registry)
        case_runtime_reload(shared, registry)
        case_reset(shared, registry)
        case_failure(registry)
        case_no_legacy_default(shared, registry)
        case_fallback_true(shared, registry)
        case_bot_account_env(shared, registry)
        case_no_account(shared, registry)
        case_legacy_inherit(shared, registry)
        case_frontend()
    finally:
        W.BASE_DIR = old_base
        W._ACTIVE_APP = None
        if _OLD_DATA_ROOT is None:
            os.environ.pop("WXBOT_DATA_ROOT", None)
        else:
            os.environ["WXBOT_DATA_ROOT"] = _OLD_DATA_ROOT
        if _OLD_ACCOUNT is None:
            os.environ.pop("BOT_ACCOUNT", None)
        else:
            os.environ["BOT_ACCOUNT"] = _OLD_ACCOUNT

    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
