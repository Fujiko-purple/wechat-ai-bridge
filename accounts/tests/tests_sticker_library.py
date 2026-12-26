# -*- coding: utf-8 -*-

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

_TMP = Path(tempfile.mkdtemp(prefix="stickers-lib-")).resolve()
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
    """旧项目共享表情库（只读来源）：whale + group 两块 + 回收站/备份等噪音。"""
    shared = _LEGACY / "stickers"
    (shared / "whale").mkdir(parents=True, exist_ok=True)
    (shared / "group").mkdir(parents=True, exist_ok=True)
    (shared / "whale" / "w1.png").write_bytes(b"w1")
    (shared / "whale" / "w2.png").write_bytes(b"w2")
    (shared / "group" / "g1.png").write_bytes(b"g1")
    write_json(shared / "whale.json", [{"md5": "w1", "file": "w1.png", "tags": ["开心"]},
                                        {"md5": "w2", "file": "w2.png", "tags": ["吃瓜"]}])
    write_json(shared / "index.json", [{"md5": "g1", "file": "g1.png", "count": 3,
                                        "tags": ["嘲讽"]}])
    (shared / "_deleted").mkdir(exist_ok=True)
    (shared / "_deleted" / "old.png").write_bytes(b"old")
    (shared / "index.json.bak-0920").write_text("{}", encoding="utf-8")
    (shared / "whale.json.tmp").write_text("{}", encoding="utf-8")
    write_json(shared / "selection.json", {"ids": ["w1"]})
    return shared


def private_dir(acct):
    return (_DATA_ROOT / "accounts" / acct / "stickers").resolve()


def case_default_unchanged(shared):
    print("\n1) 无账号：路径 = 旧公共 stickers/（不复制、不建目录）")
    info = SL.resolve("", base_dir=_LEGACY)
    ok(Path(info["path"]) == shared, "path == legacy/stickers（逐字节同路径）")
    ok(info["scoped"] is False and info["private"] is False and info["shared"] is True,
       "scoped=False / private=False / shared=True")
    ok(info["legacy"] is True and info["can_bootstrap"] is False,
       "legacy=True / can_bootstrap=False")
    ok(not (_DATA_ROOT / "accounts").exists(), "没有账号时不建 accounts/ 目录")


def case_empty_bootstrap(shared):
    print("\n2) 有账号：首次访问只建空库（不复制共享库）")
    info = SL.resolve("acct1", base_dir=_LEGACY)
    private = private_dir("acct1")
    ok(Path(info["path"]).resolve() == private, "path == data root 的 accounts/acct1/stickers")
    ok(info["source"] == "private" and info["private"] is True, "source=private / private=True")
    ok(info["scoped"] is True and info["legacy"] is False, "scoped=True / legacy=False")
    ok((private / "index.json").is_file() and (private / "whale.json").is_file(),
       "两份 manifest 都已创建")
    ok(read_json(private / "index.json") == [] and read_json(private / "whale.json") == [],
       "manifest 是空数组（空库）")
    ok((private / ".bootstrap.json").is_file(), "写了 .bootstrap.json 归属标记")
    marker = read_json(private / ".bootstrap.json")
    ok(marker.get("account_id") == "acct1" and marker.get("files") == 0,
       "标记记录账号 + files=0")
    ok(not (private / "whale" / "w1.png").exists()
       and not (private / "group" / "g1.png").exists(), "共享库图片一张都没复制")
    ok(info["bootstrap_files"] == 0 and info["image_files"] == 0, "bootstrap_files=0 / 0 张")
    ok(read_json(shared / "index.json") == [{"md5": "g1", "file": "g1.png", "count": 3,
                                              "tags": ["嘲讽"]}],
       "共享库本身没被改动（只读来源）")
    return private


def case_idempotent(private, shared):
    print("\n3) 幂等：第二次访问不再复制/重写")
    before = (private / "index.json").stat().st_mtime_ns
    info = SL.resolve("acct1", base_dir=_LEGACY)
    after = (private / "index.json").stat().st_mtime_ns
    ok(info["source"] == "private" and info["bootstrapped"] is True,
       "第二次 source=private / bootstrapped=True（标记还在）")
    ok(before == after, "manifest mtime 没变（没有重新写）")
    ok((shared / "group" / "g1.png").is_file() and (shared / "whale" / "w1.png").is_file()
       and (shared / "whale" / "w2.png").is_file(), "共享库图片仍是 3 张（没被搬走/删掉）")


def case_import(private_root, shared):
    print("\n4) 显式 import-shared：复制 + 各号独立")
    r = SL.import_shared("acct1", base_dir=_LEGACY)
    a = private_dir("acct1")
    ok(r.get("ok") is True and r.get("imported_files") == 3, "acct1 导入 3 张图")
    ok((a / "whale" / "w1.png").is_file() and (a / "group" / "g1.png").is_file(),
       "图片按块子目录复制")
    ok(not (a / "_deleted").exists() and not (a / "index.json.bak-0920").exists()
       and not (a / "whale.json.tmp").exists(), "回收站/备份/临时文件没有抄")
    ok(not (a / "selection.json").exists(), "共享 selection.json 不抄（本号选择独立）")

    # A 号删一张图 + 从索引里移除（模拟网页删除接口的效果）
    (a / "group" / "g1.png").unlink()
    rows = [r2 for r2 in read_json(a / "index.json") if r2.get("file") != "g1.png"]
    write_json(a / "index.json", rows)

    info_b = SL.resolve("acct2", base_dir=_LEGACY)
    b = private_dir("acct2")
    ok(Path(info_b["path"]).resolve() == b and info_b["image_files"] == 0,
       "B 号首次访问仍是空库（不会自动复制）")
    rb = SL.import_shared("acct2", base_dir=_LEGACY)
    ok(rb.get("ok") is True and (b / "group" / "g1.png").is_file(),
       "B 号显式导入后有 g1.png（A 的删除不影响 B）")
    ok((shared / "group" / "g1.png").is_file(), "共享库仍有 g1.png（旧项目只读）")
    ok(not (a / "group" / "g1.png").exists(), "A 号确实删掉了自己的 g1.png")
    ok(read_json(a / "index.json") != read_json(b / "index.json"),
       "两号索引已经不同（独立增删）")


def case_private_wins():
    print("\n5) 私有层已有 manifest：直接用它（不覆盖、不复制）")
    private = private_dir("acct3")
    write_json(private / "index.json", [{"md5": "own", "file": "own.png", "count": 1}])
    (private / "own.png").write_bytes(b"own")
    info = SL.resolve("acct3", base_dir=_LEGACY)
    ok(Path(info["path"]).resolve() == private and info["source"] == "private",
       "path == 私有层 / source=private")
    ok(len(read_json(private / "index.json")) == 1, "私有索引没有被共享库覆盖")
    ok(not (private / "whale.json").exists(), "没有额外创建/复制共享库的 whale.json")


def case_legacy_account():
    print("\n6) 旧按号 data/stickers/<id>：默认不读；fallback=true 才读（不复制）")
    legacy_dir = _LEGACY / "data" / "stickers" / "acct4"
    write_json(legacy_dir / "index.json", [{"md5": "l", "file": "l.png", "count": 1}])
    (legacy_dir / "l.png").write_bytes(b"l")
    info = SL.resolve("acct4", base_dir=_LEGACY)
    ok(Path(info["path"]).resolve() == private_dir("acct4") and info["source"] == "private",
       "默认：path == 本号空库 / source=private")
    ok(info["image_files"] == 0 and (legacy_dir / "l.png").is_file(),
       "没有借旧按号目录（旧文件原样保留）")
    legacy_dir_b = _LEGACY / "data" / "stickers" / "acct4b"
    write_json(legacy_dir_b / "index.json", [{"md5": "lb", "file": "lb.png", "count": 1}])
    (legacy_dir_b / "lb.png").write_bytes(b"lb")
    info2 = SL.resolve("acct4b", base_dir=_LEGACY, legacy_fallback=True)
    ok(Path(info2["path"]) == legacy_dir_b and info2["source"] == "legacy_account",
       "fallback=true：读旧按号目录（legacy_account）")
    ok(not private_dir("acct4b").exists(), "fallback=true 没有往私有层复制")


def case_import_failure(shared):
    print("\n7) import 失败：不写坏索引、空库仍在；恢复后重试成功")
    info = SL.resolve("acct5", base_dir=_LEGACY)
    private = Path(info["path"])
    real_copy = SL._copy_one

    def boom(src, dst):
        raise OSError("模拟磁盘写入失败")

    SL._copy_one = boom
    try:
        r = SL.import_shared("acct5", base_dir=_LEGACY)
    finally:
        SL._copy_one = real_copy
    ok(r.get("ok") is False and "模拟磁盘写入失败" in (r.get("error") or ""),
       "import 失败如实返回 error")
    ok((private / "index.json").is_file() and read_json(private / "index.json") == [],
       "失败后仍是合法空库（索引没写坏）")
    r2 = SL.import_shared("acct5", base_dir=_LEGACY)
    ok(r2.get("ok") is True and r2.get("imported_files") == 3, "恢复后重试成功")


def case_no_source():
    print("\n8) 没有共享 manifest：新号仍是空库；import 明确报错")
    empty_legacy = _TMP / "legacy-empty"
    (empty_legacy / "stickers").mkdir(parents=True)
    info = SL.resolve("acct6", base_dir=empty_legacy)
    ok(info["private"] is True and info["image_files"] == 0, "新号空库")
    ok(private_dir("acct6").is_dir(), "本号表情目录已建")
    r = SL.import_shared("acct6", base_dir=empty_legacy)
    ok(r.get("ok") is False and "没有可导入" in (r.get("error") or ""),
       "import 明确报没有可导入内容")


def case_bad_id(shared):
    print("\n9) 非法账号 id：不抛，不进入私有层")
    try:
        info = SL.resolve("../evil", base_dir=_LEGACY)
        ok(True, "resolve 不抛异常")
    except Exception as e:                                   # noqa: BLE001
        info = {}
        ok(False, "resolve 抛了异常：%s" % e)
    ok(info.get("scoped") is True and info.get("private") is False,
       "非法 id 不进入私有层")


def case_account_paths_entry(private):
    print("\n10) app.account_paths.read_path 走同一条解析")
    from app.account_paths import read_path
    os.environ["BOT_ACCOUNT"] = "acct1"
    try:
        p = read_path("stickers", base_dir=str(_LEGACY))
        ok(Path(p).resolve() == private, "read_path(stickers) == 私有层（bot/webapp/runtime 同一入口）")
    finally:
        os.environ.pop("BOT_ACCOUNT", None)


def case_describe(shared):
    print("\n12) describe 按真实目录分类")
    private = private_dir("acct1")
    d = SL.describe("acct1", base_dir=_LEGACY, folder=private)
    ok(d["source"] == "private" and d["can_import_shared"] is True and d["can_reset"] is True,
       "私有层：source=private / 可导入 / 可清空")
    legacy = _LEGACY / "data" / "stickers" / "acct4"
    d2 = SL.describe("acct4", base_dir=_LEGACY, folder=legacy, legacy_fallback=True)
    ok(d2["source"] == "legacy_account", "旧按号目录：source=legacy_account")
    d3 = SL.describe("", base_dir=_LEGACY, folder=shared)
    ok(d3["source"] == "shared" and d3["scoped"] is False, "无账号共享目录：source=shared")


def case_per_account_config():
    print("\n13) 按账号继承配置：bool / list / dict / 字符串")
    cfg_list = {"accounts": {"sticker_legacy_fallback": ["brother"]}}
    ok(SL.legacy_fallback_for_account(cfg_list, "brother") is True,
       "list [brother] -> brother=True")
    ok(SL.legacy_fallback_for_account(cfg_list, "new") is False,
       "list [brother] -> new=False（助手乙不继承）")
    cfg_dict = {"accounts": {"sticker_legacy_fallback": {"brother": True, "new": False}}}
    ok(SL.legacy_fallback_for_account(cfg_dict, "brother") is True,
       "dict {brother:true} -> brother=True")
    ok(SL.legacy_fallback_for_account(cfg_dict, "new") is False,
       "dict {brother:true,new:false} -> new=False")
    cfg_default = {"accounts": {"sticker_legacy_fallback": {"default": True, "new": False}}}
    ok(SL.legacy_fallback_for_account(cfg_default, "someone") is True,
       "dict default:true -> 未列出的号继承")
    ok(SL.legacy_fallback_for_account(cfg_default, "new") is False,
       "dict 精确账号优先于 default")
    ok(SL.legacy_fallback_for_account(
        {"accounts": {"sticker_legacy_fallback": True}}, "any") is True,
       "bool true -> 所有账号（旧语义不变）")
    ok(SL.legacy_fallback_for_account(
        {"accounts": {"sticker_legacy_fallback": False}}, "any") is False,
       "bool false -> 所有账号都不继承（默认）")
    ok(SL.legacy_fallback_for_account(
        {"accounts": {"sticker_legacy_fallback": "brother,new"}}, "new") is True,
       "逗号分隔账号字符串 -> new=True")
    ok(SL.legacy_fallback_for_account({}, "brother") is False, "配置缺失 -> 默认 False")


def case_auto_import_legacy(shared):
    print("\n14) legacy 继承者首次访问：自动从旧共享库导入一次（兄账号甲场景）")
    info = SL.resolve("heir_auto", base_dir=_LEGACY, legacy_fallback=True)
    private = private_dir("heir_auto")
    ok(Path(info["path"]).resolve() == private and info["source"] == "private",
       "首次访问直接落到本号私有层")
    ok(info["legacy_imported"] is True and info["imported_files"] == 3,
       "legacy_imported=True / 导入 3 张")
    ok(info["legacy_imported_files"] == 3, "legacy_imported_files=3（历史导入张数）")
    ok(info["image_files"] == 3 and info["empty"] is False, "私有库现在有 3 张（不是空库）")
    marker = read_json(private / ".bootstrap.json")
    ok(marker.get("source") == "legacy" and marker.get("mode") == "imported_legacy",
       "marker source=legacy / mode=imported_legacy")
    ok(marker.get("imported_files") == 3 and marker.get("imported_entries") == 3,
       "marker 记录导入数量/索引条数")
    ok((shared / "whale" / "w1.png").is_file() and (shared / "whale" / "w2.png").is_file()
       and (shared / "group" / "g1.png").is_file(), "旧共享库原样保留（只读）")
    before = (private / ".bootstrap.json").stat().st_mtime_ns
    info2 = SL.resolve("heir_auto", base_dir=_LEGACY, legacy_fallback=True)
    after = (private / ".bootstrap.json").stat().st_mtime_ns
    ok(before == after, "第二次访问不重复导入（marker mtime 不变）")
    ok(info2["source"] == "private" and info2["imported_files"] == 3, "仍是私有库 / 3 张")
    # 用户后来再点「从共享库导入」：imported_files 会变成本次 0，但归属行历史张数不能丢
    SL.import_shared("heir_auto", base_dir=_LEGACY)
    info3 = SL.resolve("heir_auto", base_dir=_LEGACY, legacy_fallback=True)
    ok(info3["legacy_imported"] is True and info3["legacy_imported_files"] == 3,
       "显式再导入后 legacy_imported_files 仍是 3（标签不会变成 0）")


    empty = SL.resolve("heir_empty_then_true", base_dir=_LEGACY)
    ok(empty["image_files"] == 0 and empty["bootstrap_mode"] == "empty",
       "先建空库（mode=empty / 0 张）")
    upgraded = SL.resolve("heir_empty_then_true", base_dir=_LEGACY, legacy_fallback=True)
    ok(upgraded["source"] == "private" and upgraded["legacy_imported"] is True
       and upgraded["image_files"] == 3, "空库 + 继承开关 -> 自动导入 3 张")

    other = SL.resolve("heir_other_false", base_dir=_LEGACY)
    ok(other["image_files"] == 0 and other["legacy_imported"] is False,
       "未标记的号仍空库（助手乙）")


def case_reset_blocks_reimport(shared):
    print("\n15) 继承者显式清空后不再自动导入（尊重 reset）")
    info = SL.resolve("heir_reset", base_dir=_LEGACY, legacy_fallback=True)
    ok(info["image_files"] == 3, "先自动导入 3 张")
    r = SL.reset("heir_reset")
    ok(r.get("ok") is True, "reset 成功")
    info2 = SL.resolve("heir_reset", base_dir=_LEGACY, legacy_fallback=True)
    ok(info2["source"] == "private" and info2["image_files"] == 0,
       "reset 后仍是空库（不因继承开关复活）")
    ok(info2["bootstrap_mode"] == "reset", "marker mode=reset")


def main():
    shared = make_shared()
    case_default_unchanged(shared)
    private = case_empty_bootstrap(shared)
    case_idempotent(private, shared)
    case_import(_DATA_ROOT, shared)
    case_private_wins()
    case_legacy_account()
    case_import_failure(shared)
    case_no_source()
    case_bad_id(shared)
    case_account_paths_entry(private)
    case_describe(shared)
    case_per_account_config()
    case_auto_import_legacy(shared)
    case_reset_blocks_reimport(shared)

    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
