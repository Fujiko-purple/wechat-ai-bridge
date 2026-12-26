# -*- coding: utf-8 -*-

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

import accounts.layout as L                                  # noqa: E402
import accounts.paths as P                                   # noqa: E402
from accounts.private import AccountAssets                   # noqa: E402

RESULTS = {"pass": 0, "fail": 0}

_SAVED_ENV = {k: os.environ.get(k) for k in (P.DATA_ROOT_ENV, P.LEGACY_ROOT_ENV)}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def raises(fn, exc, msg):
    try:
        fn()
    except exc:
        ok(True, msg)
        return True
    except Exception as e:                                   # noqa: BLE001
        ok(False, msg + "（抛了 %s 而不是 %s）" % (type(e).__name__, exc.__name__))
        return False
    ok(False, msg + "（没有抛异常）")
    return False


def tmpdir(prefix="layout-"):
    """新建临时根，并把写根指到 <root>/data（Windows 8.3 短名要 resolve 规整）。"""
    root = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
    os.environ[P.DATA_ROOT_ENV] = str(root / "data")
    (root / "data").mkdir(parents=True, exist_ok=True)
    return root


def write_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = L.main(argv)
    return code, out.getvalue(), err.getvalue()


# ================================================================== 1 唯一来源
def case_single_source():
    print("\n1) 唯一来源：LAYOUT 是私有路径的唯一表")
    kinds = set(L.LAYOUT)
    ok(kinds == {"persona", "stickers", "stickers_selection", "ai_settings",
                 "ai_settings_override", "groups", "memory", "avatar", "logs"},
       "LAYOUT 覆盖 persona/stickers/ai_settings(+override)/groups/memory/avatar/logs")
    ok(all(k in L.LAYOUT for k in ("persona", "stickers", "ai_settings", "groups",
                                   "memory", "avatar", "logs")),
       "任务要求的 7 个 kind 全部在 LAYOUT 里（含任务里写的 ai_settings）")
    ok(L.LAYOUT["persona"] == "persona.md" and L.LAYOUT["groups"] == "groups.yaml"
       and L.LAYOUT["memory"] == "memory.db" and L.LAYOUT["avatar"] == "avatar.png"
       and L.LAYOUT["logs"] == "logs",
       "文件名与任务书一致（persona.md / groups.yaml / memory.db / avatar.png / logs/）")
    # PRIVATE_TPL 必须从 LAYOUT 派生（改 LAYOUT 后私有 kind 跟着变，不会有两份定义）
    ok(P.PRIVATE_TPL["private_persona"] == L.ACCOUNT_DIRNAME + "/{id}/" + L.LAYOUT["persona"],
       "PRIVATE_TPL 从 LAYOUT 派生（private_persona）")
    ok(P.PRIVATE_TPL["private_ai_override"].endswith(L.LAYOUT["ai_settings_override"])
       and P.PRIVATE_TPL["private_groups"].endswith(L.LAYOUT["groups"])
       and P.PRIVATE_TPL["private_memory"].endswith(L.LAYOUT["memory"]),
       "PRIVATE_TPL 全部派生（override/groups/memory）")
    ok(set(P.PRIVATE_TPL) == set(P.PRIVATE_KINDS), "PRIVATE_KINDS 仍等于私有 kind 集合（6 个，契约不变）")


# ================================================================== 2 路径唯一性
def case_uniqueness():
    print("\n2) 路径唯一性：全部落在 <data root>/accounts/<id>/")
    root = tmpdir("layout-unique-")
    acct_dir = L.account_dir("wxid_aaa")
    ok(acct_dir == Path(os.environ[P.DATA_ROOT_ENV]).resolve() / "accounts" / "wxid_aaa",
       "account_dir = <data root>/accounts/<wxid>")
    paths = L.paths("wxid_aaa")
    ok(set(paths) == set(L.LAYOUT), "paths() 的键 = LAYOUT 的 kind")
    ok(all(P.is_within(acct_dir, p) for p in paths.values()),
       "所有 kind 都在 accounts/<id>/ 之下（没有逃出去的）")
    ok(len({str(p).lower() for p in paths.values()}) == len(paths),
       "9 个 kind 路径互不重复（没有两个 kind 抢同一个文件）")
    ok(paths["persona"].parent == acct_dir and paths["groups"].parent == acct_dir
       and paths["memory"].parent == acct_dir and paths["avatar"].parent == acct_dir,
       "persona/groups/memory/avatar 直接落在账号目录里")
    ok(paths["stickers"].parent == acct_dir and paths["stickers_selection"].parent == paths["stickers"],
       "stickers/ 是账号目录下的子目录，selection.json 在它里面")
    ok(paths["logs"] == acct_dir / "logs" and paths["ai_settings"] == acct_dir / "ai_settings.json"
       and paths["ai_settings_override"] == acct_dir / "ai_settings.override.json",
       "logs/ / ai_settings.json / ai_settings.override.json 都在账号目录")
    ok(L.path("wxid_aaa", "persona") == paths["persona"], "path(kind) 与 paths()[kind] 一致")
    raises(lambda: L.path("wxid_aaa", "nope"), ValueError, "未知 kind -> ValueError")
    for bad in ("", "..", "a/b", "a\\b", "x" * 129):
        raises(lambda b=bad: L.account_dir(b), ValueError, "非法账号 id 被拒: %r" % (bad,))
    ok(L.paths("a@b.c-d_1")["persona"].parent.name == "a@b.c-d_1"
       and L.paths("wxid_x_1234")["persona"].parent.name == "wxid_x_1234",
       "合法 id 形态被接受（@ . - _；wxid 目录名）")


# ================================================================== 3 解析优先级
def case_resolve():
    print("\n3) resolve：账号目录 > 旧按号 > 旧公共；写路径永不回落")
    root = tmpdir("layout-resolve-")
    legacy = root / "legacy"
    a_file = write_text(legacy / "data" / "persona.acct.md", "旧按号")
    pub = write_text(legacy / "data" / "persona.md", "旧公共")

    r = P.resolve("acct", "persona", base_dir=legacy)
    ok(r["legacy"] is True and r["source"] == "legacy_account" and r["path"] == a_file,
       "账号目录缺失 -> 读旧按号文件（legacy=True / legacy_account）")
    r_w = P.resolve("acct", "persona", base_dir=legacy, prefer_legacy_for_read=False)
    ok(r_w["legacy"] is False and r_w["source"] == "default"
       and r_w["path"] == L.path("acct", "persona"),
       "写路径 = 账号目录（不回落到旧按号文件）")

    # 建 B 之后：B 压过旧按号
    write_text(L.path("acct", "persona"), "账号目录")
    r2 = P.resolve("acct", "persona", base_dir=legacy)
    ok(r2["legacy"] is False and r2["source"] == "private" and r2["path"] == L.path("acct", "persona"),
       "账号目录存在 -> 选它（legacy=False / private）")
    ok(Path(r2["path"]).read_text(encoding="utf-8") == "账号目录", "读到的就是账号目录那份")

    # 只有公共文件：回落 public
    r3 = P.resolve("other", "persona", base_dir=legacy)
    ok(r3["legacy"] is True and r3["source"] == "legacy_public" and r3["path"] == pub,
       "只有旧公共文件 -> legacy_public")
    ok(P.resolve("other", "persona", base_dir=legacy,
                 prefer_legacy_for_read=False)["path"] == L.path("other", "persona"),
       "只有旧公共文件时，写路径仍是账号目录（绝不写公共）")

    # 什么都没有：写/读都指向账号目录（默认待建）
    empty = root / "empty"
    r4 = P.resolve("none", "persona", base_dir=empty)
    ok(r4["path"] == L.path("none", "persona") and not L.path("none", "persona").exists()
       and r4["legacy"] is False and r4["source"] == "default",
       "什么都没有 -> 路径指向账号目录（source=default / 尚未创建）")

    # ai_settings 同规则
    write_text(legacy / "data" / "ai_settings.acct.json", '{"active_model": "A"}')
    ra = P.resolve("acct", "ai_settings", base_dir=legacy)
    ok(ra["source"] == "legacy_account" and ra["path"].name == "ai_settings.acct.json",
       "ai_settings 也先读旧按号文件")
    ok(P.resolve("acct", "ai_settings", base_dir=legacy,
                 prefer_legacy_for_read=False)["path"] == L.path("acct", "ai_settings"),
       "ai_settings 写路径 = 账号目录/ai_settings.json")
    ok(P.resolve("acct", "ai_settings", base_dir=legacy)["source"] == "legacy_account",
       "账号目录还没有 ai_settings.json 时仍读旧文件（迁移期只读）")

    # groups/memory 没有 legacy 回落（不借别人的文件）
    for kind in ("groups", "memory"):
        rr = P.resolve("acct", kind, base_dir=legacy)
        ok(rr["path"] == L.path("acct", kind) and rr["legacy"] is False,
           "%s 没有旧文件回落（缺就是缺）" % kind)
    ok(L.resolve("acct", "ai_settings_override", base_dir=legacy)["legacy"] is False,
       "ai_settings_override 也没有旧文件回落")

    # data_dir 仍是旧语义（access.json 所在目录；本次不统一）
    rd = P.resolve("acct", "data_dir", base_dir=legacy)
    ok(rd["path"] == legacy / "data" / "accounts" / "acct",
       "data_dir 保持旧按号目录语义（access.json 不受影响）")

    # 旧项目里有文件也不能被写
    raises(lambda: P.assert_writable(legacy / "data" / "persona.acct.md"), P.AssetError,
           "写守卫拒绝旧项目里的文件")
    raises(lambda: P.resolve("", "persona"), ValueError, "空账号 id -> ValueError")


# ================================================================== 4 ensure
def case_ensure():
    print("\n4) ensure：写路径建在账号目录，旧根零文件")
    root = tmpdir("layout-ensure-")
    legacy = root / "legacy"
    legacy.mkdir(parents=True, exist_ok=True)
    p = P.ensure("acct", "persona", base_dir=legacy)
    ok(p == L.path("acct", "persona") and p.parent.is_dir() and not p.exists(),
       "ensure(persona) 建出账号目录（文件本身不建）")
    d = P.ensure("acct", "stickers", base_dir=legacy)
    ok(d == L.path("acct", "stickers") and d.is_dir(), "ensure(stickers) 建目录")
    lg = P.ensure("acct", "logs", base_dir=legacy)
    ok(lg == L.path("acct", "logs") and lg.is_dir(), "ensure(logs) 建目录")
    ok(not (legacy / "data").exists(),
       "旧项目根下一个文件/目录都没建（旧项目只读）")
    dd = P.ensure("acct", "data_dir", base_dir=root)
    ok(dd == root / "data" / "accounts" / "acct", "ensure(data_dir) 仍是旧语义")


# ================================================================== 5 迁移
def case_migrate():
    print("\n5) 迁移：复制 / 幂等 / overwrite / dry-run / allow_public")
    root = tmpdir("layout-mig-")
    legacy = root / "legacy"
    src_acct = write_text(legacy / "data" / "persona.acct.md", "旧按号人设\n")
    src_pub = write_text(legacy / "data" / "persona.md", "旧公共人设\n")
    src_ai = write_text(legacy / "data" / "ai_settings.acct.json", '{"model": "m1"}')
    before = {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in (src_acct, src_pub, src_ai)}

    rep = L.migrate_account("acct", base_dir=legacy)
    kinds = {row["kind"]: row for row in rep["migrated"]}
    ok(set(kinds) == {"persona", "ai_settings"}, "迁移 persona + ai_settings（没有 avatar 就不报假）")
    ok(kinds["persona"]["source_kind"] == "legacy_account"
       and kinds["persona"]["source"] == str(src_acct),
       "persona 来源 = 旧按号文件（优先于公共）")
    ok(L.path("acct", "persona").read_text(encoding="utf-8") == "旧按号人设\n",
       "账号目录 persona.md 内容 = 旧按号内容")
    ok(L.path("acct", "ai_settings").read_text(encoding="utf-8") == '{"model": "m1"}',
       "ai_settings 也复制到账号目录")
    ok(all(p.exists() and (p.stat().st_size, p.stat().st_mtime_ns) == before[p]
           for p in before),
       "旧文件全部保留（复制不是移动；size/mtime 都没变）")

    rep2 = L.migrate_account("acct", base_dir=legacy)
    ok(rep2["migrated"] == [] and {r["kind"] for r in rep2["kept"]} == {"persona", "ai_settings"},
       "第二次迁移 -> 全部 kept（幂等，不覆盖）")
    ok(L.path("acct", "persona").read_text(encoding="utf-8") == "旧按号人设\n",
       "幂等运行后内容不变")

    # overwrite：显式要求才覆盖
    write_text(src_acct, "旧按号人设 v2\n")
    rep3 = L.migrate_account("acct", base_dir=legacy, overwrite=True)
    ok(any(r["kind"] == "persona" for r in rep3["migrated"])
       and L.path("acct", "persona").read_text(encoding="utf-8") == "旧按号人设 v2\n",
       "overwrite=True 才覆盖账号目录文件")

    # 只有公共文件 + allow_public
    rep4 = L.migrate_account("other", base_dir=legacy)
    kinds4 = {r["kind"]: r for r in rep4["migrated"]}
    ok(kinds4.get("persona", {}).get("source_kind") == "legacy_public",
       "没有旧按号文件 -> allow_public 默认允许用公共人设")
    rep5 = L.migrate_account("nopub", base_dir=legacy, allow_public=False)
    ok(not any(r["kind"] == "persona" for r in rep5["migrated"])
       and any(r["kind"] == "persona" for r in rep5["missing"]),
       "allow_public=False -> 不把公共人设当成别人的（记 missing）")

    # dry-run 不落盘
    rep6 = L.migrate_account("dry", base_dir=legacy, dry_run=True)
    ok(rep6["dry_run"] is True and rep6["migrated"]
       and not L.path("dry", "persona").exists(),
       "dry_run=True 只报告不写盘")

    # 批量迁移按注册表/目录枚举
    rep7 = L.migrate(base_dir=legacy)
    ids = {a["account_id"] for a in rep7["accounts"]}
    ok({"acct", "other"} <= ids, "批量迁移覆盖已有账号目录/注册表里的账号")
    ok(all(not a["errors"] for a in rep7["accounts"]), "批量迁移没有错误")


# ================================================================== 6 读写一致
def case_consistency():
    print("\n6) 读写一致：写完再解析是同一条路径（app.account_paths 同源）")
    root = tmpdir("layout-consistent-")
    legacy = root / "legacy"
    write_text(legacy / "data" / "persona.acct.md", "旧按号")
    from app import account_paths as AP

    wpath = AP.read_path("persona", base_dir=legacy, acct_id="acct")  # 想写？先看读
    ok(wpath == legacy / "data" / "persona.acct.md", "有旧按号文件时，读路径仍是旧文件（迁移期）")
    wpath = P.resolve("acct", "persona", base_dir=legacy,
                      prefer_legacy_for_read=False)["path"]
    write_text(wpath, "新的人设")
    ok(AP.read_path("persona", base_dir=legacy, acct_id="acct") == wpath,
       "写进账号目录后，读解析立刻指向同一个文件（读写一致）")

    # app.account_paths：有账号 -> 账号目录；无账号 -> 迁移前公共路径（逐字节不变）
    ok(AP.read_path("ai_settings", base_dir=legacy, acct_id="acct")
       == L.path("acct", "ai_settings"),
       "app.account_paths.read_path(ai_settings, 有账号) = 账号目录")
    old = os.environ.pop("BOT_ACCOUNT", None)
    try:
        ok(AP.read_path("ai_settings", base_dir=legacy) == legacy / "data" / "ai_settings.json",
           "无账号 -> data/ai_settings.json（默认行为逐字节不变）")
        ok(AP.read_path("persona", base_dir=legacy) == legacy / "data" / "persona.md",
           "无账号 -> data/persona.md（默认行为逐字节不变）")
    finally:
        if old is not None:
            os.environ["BOT_ACCOUNT"] = old

    # AccountAssets 的 source 与 layout 的 source 一致（旧按号不能误判成 legacy_public）
    other = tmpdir("layout-assets-")
    write_text(other / "data" / "persona.wxid_z.md", "旧按号")
    info = AccountAssets("wxid_z", other).read_persona()
    ok(info["source"] == "legacy_account" and info["legacy"] is True,
       "AccountAssets 读旧按号 -> source=legacy_account（不再误判 legacy_public）")
    pref = AccountAssets("wxid_z", other).path("private_persona")
    ok(pref == L.path("wxid_z", "persona"), "AccountAssets 私有路径 = layout 的 persona 路径")


# ================================================================== 7 CLI
def case_cli():
    print("\n7) CLI：--status / --migrate / --json")
    root = tmpdir("layout-cli-")
    legacy = root / "legacy"
    write_text(legacy / "data" / "persona.md", "公共")

    base = ["--base-dir", str(legacy)]
    L.ensure("acct", "persona")
    code, out, err = run_cli(base + ["--status", "--json"])
    ok(code == 0 and '"data_root"' in out and '"kinds"' in out,
       "--status --json 输出 data_root + kinds")
    code, out, err = run_cli(base + ["acct", "--migrate", "--json"])
    data = json.loads(out)
    ok(code == 0 and data["accounts"][0]["account_id"] == "acct"
       and any(r["kind"] == "persona" for r in data["accounts"][0]["migrated"]),
       "--migrate acct --json 报告迁移结果")
    ok(L.path("acct", "persona").read_text(encoding="utf-8") == "公共",
       "CLI 真的把公共人设复制进账号目录")
    code, out, err = run_cli(base + ["acct", "--migrate"])
    ok(code == 0 and "[KEEP]" in out, "再次 --migrate 输出 [KEEP]（幂等）")
    code, out, err = run_cli(base + ["acct"])
    ok(code == 0 and "账号 acct" in out and "persona" in out, "无参数 -> 打印当前解析状态")
    ok(L.path("acct", "persona").exists() and str(root) in str(L.path("acct", "persona")),
       "CLI 写盘只在测试临时 data root（不碰真实 data/）")


def main():
    try:
        case_single_source()
        case_uniqueness()
        case_resolve()
        case_ensure()
        case_migrate()
        case_consistency()
        case_cli()
    finally:
        for key, value in _SAVED_ENV.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    print("")
    total = RESULTS["pass"] + RESULTS["fail"]
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], total))
        return 1
    print("[OK] 共 %d 项全部通过" % total)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
