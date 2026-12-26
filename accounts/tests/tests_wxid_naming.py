# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import os
import shutil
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


REAL_ACCOUNTS = BASE / "data" / "accounts"

_TMP = Path(tempfile.mkdtemp(prefix="wxid-naming-")).resolve()
_OLD_DATA_ROOT = os.environ.get("WXBOT_DATA_ROOT")
os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "global-data")

from accounts import aliases as AL                             # noqa: E402
from accounts import layout as L                               # noqa: E402
from accounts import paths as P                                # noqa: E402
from accounts import private as PR                             # noqa: E402
from accounts import migrate_wxid as MW                        # noqa: E402
from accounts import migrate as AM                             # noqa: E402
from accounts.registry import Account, Registry               # noqa: E402
from app import config_loader as CL                            # noqa: E402

RESULTS = {"pass": 0, "fail": 0}
FAIL = []


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        FAIL.append(msg)
        print("  [FAIL] " + msg)


def raises(fn, exc, msg):
    try:
        fn()
    except exc:
        ok(True, msg)
        return True
    except Exception as e:                                     # noqa: BLE001
        ok(False, msg + "（抛了 %s 而不是 %s）" % (type(e).__name__, exc.__name__))
        return False
    ok(False, msg + "（没有抛异常）")
    return False


def real_dirs():
    try:
        return {p.name for p in REAL_ACCOUNTS.iterdir() if p.is_dir()}
    except OSError:
        return set()


def write_json(path, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_text(path, text):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def make_registry(tmp, accounts, selected=""):
    reg = Path(tmp) / "accounts.json"
    write_json(reg, {"schema": "accounts.v1", "selected": selected or next(iter(accounts)),
                     "accounts": accounts})
    return reg


# ====================================================================== 1
def case_resolve_id(tmp):
    print("\n1) resolve_id：旧短名 -> wxid（唯一解析入口）")
    reg = make_registry(tmp, {
        "wxid_demo001": {"id": "wxid_demo001",
                                "subject_id": "wxid_demo001",
                                "alias": "brother", "display_name": "小助手"},
        "wxid_demo002": {"id": "wxid_demo002",
                                "subject_id": "wxid_demo002",
                                "alias": "new", "display_name": "助手乙"},
    })
    ok(AL.resolve_id("brother", registry_path=reg) == "wxid_demo001",
       "alias brother -> wxid")
    ok(AL.resolve_id("BROTHER", registry_path=reg) == "wxid_demo001",
       "alias 大小写不敏感")
    ok(AL.resolve_id("wxid_demo002", registry_path=reg) == "wxid_demo002",
       "wxid 主键原样返回")
    ok(AL.resolve_id("wxid_demo002_abcd", registry_path=reg) == "wxid_demo002",
       "微信目录名（wxid_xxx_abcd）按前缀归一")
    ok(AL.resolve_id("nobody", registry_path=reg) == "nobody",
       "未知 id 原样返回（不抛）")
    ok(AL.resolve_id("", registry_path=reg) == "", "空标识 -> 空串")
    ok(AL.alias_for("wxid_demo001", registry_path=reg) == "brother",
       "alias_for(wxid) -> brother（config 回退用）")
    ok(AL.alias_for("brother", registry_path=reg) == "brother",
       "alias_for(旧短名) 仍是 brother")

    # 迁移清单兜底：注册表丢了也能解析旧短名
    root = Path(tmp) / "manifest-root"
    man = root / "accounts" / "_migrated_old" / "aliases.json"
    write_json(man, {"schema": "accounts.wxid-migration.v1",
                     "migrated": {"brother": "wxid_demo001"}})
    ok(AL.resolve_id("brother", registry_path=root / "accounts.json") == "wxid_demo001",
       "注册表缺失时用迁移清单兜底")
    ok(AL.migrated_aliases(root / "accounts.json") == {"brother": "wxid_demo001"},
       "migrated_aliases 读清单")


# ====================================================================== 2
def case_directory_naming(tmp):
    print("\n2) 目录命名：accounts/<wxid>/（旧短名输入也归一）")
    data_root = Path(tmp) / "dataroot"
    os.environ["WXBOT_DATA_ROOT"] = str(data_root)
    reg = make_registry(data_root, {
        "wxid_aaa": {"id": "wxid_aaa", "subject_id": "wxid_aaa",
                     "alias": "brother", "display_name": "小助手"},
    })
    try:
        ok(P.accounts_registry_path() == data_root / "accounts.json",
           "注册表在 <data root>/accounts.json")
        ok(L.account_dir("wxid_aaa") == data_root / "accounts" / "wxid_aaa",
           "account_dir(wxid) = data/accounts/<wxid>")
        ok(L.account_dir("brother") == data_root / "accounts" / "wxid_aaa",
           "account_dir(旧短名) 归一到 wxid 目录")
        pp = P.account_paths("brother", Path(tmp) / "legacy")
        ok(pp["private_persona"] == data_root / "accounts" / "wxid_aaa" / "persona.md",
           "私有层路径 = data/accounts/<wxid>/persona.md")
        ok(pp["persona"] == Path(tmp) / "legacy" / "data" / "persona.wxid_aaa.md",
           "legacy 按号人设也用规范 id（不再生成 persona.brother.md）")
        ok(P.private_paths("brother")["private_stickers"]
           == data_root / "accounts" / "wxid_aaa" / "stickers",
           "表情库路径同样在 wxid 目录")
        ok(not (data_root / "accounts" / "brother").exists(),
           "没有创建 brother 目录（解析不落盘）")
    finally:
        os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "global-data")
    raises(lambda: P.private_paths("../escape"), ValueError,
           "路径穿越 id 仍被拒绝")


# ====================================================================== 3
def case_registry_alias(tmp):
    print("\n3) Registry：alias 兼容 + 主键仍是 wxid")
    reg_path = make_registry(tmp, {
        "wxid_aaa": {"id": "wxid_aaa", "subject_id": "wxid_aaa",
                     "display_name": "小助手", "alias": "brother"},
    })
    reg = Registry(reg_path)
    row = reg.get("brother")
    ok(row is not None and row.id == "wxid_aaa" and row.alias == "brother",
       "get(旧短名) 命中的是 wxid 账号，alias 字段可读")
    gen = reg.select("brother")
    ok(reg.selected_id() == "wxid_aaa" and gen == 1,
       "select(旧短名) 的 selected 是 wxid")
    reg.set_display_name("brother", "助手甲")
    reg.save()
    ok(read_json(reg_path)["accounts"]["wxid_aaa"]["display_name"] == "助手甲",
       "set_display_name(旧短名) 写到 wxid 账号")
    upserted = reg.upsert(Account(id="brother", display_name="助手甲2", alias="brother"))
    ok(upserted.id == "wxid_aaa" and "brother" not in read_json(reg_path)["accounts"],
       "upsert(旧短名) 合并到 wxid，不新增 brother 主键")


# ====================================================================== 4
def case_migration(tmp):
    print("\n4) 迁移工具：目录/注册表/配置 + 幂等 + 回滚")
    root = Path(tmp) / "mig"
    accounts_root = root / "accounts"
    reg_path = root / "accounts.json"
    legacy = Path(tmp) / "legacy-mig"
    for old, wxid in (("brother", "wxid_demo001"),
                      ("new", "wxid_demo002")):
        d = accounts_root / old
        (d / "stickers" / "whale").mkdir(parents=True)
        write_text(d / "persona.md", "persona-" + old)
        (d / "stickers" / "whale" / "a.png").write_bytes(("png-" + old).encode())
        (d / "stickers" / "index.json").write_text("[]", encoding="utf-8")
        write_text(legacy / ("config.%s.yaml" % old),
                   "bot:\n  name: \"%s\"\n  expected_wxid: \"%s\"\n" % (old, wxid))
    write_json(reg_path, {"schema": "accounts.v1", "selected": "new", "accounts": {
        "brother": {"id": "brother", "subject_id": "wxid_demo001",
                    "display_name": "小助手", "groups": [{"id": "g1@chatroom"}]},
        "new": {"id": "new", "subject_id": "wxid_demo002",
                "display_name": "助手乙"},
    }})
    before = read_json(reg_path)

    report = MW.apply_migration(registry_file=reg_path, accounts_root=accounts_root,
                                legacy_root=legacy)
    ok(report["ok"] is True, "迁移报告 ok")
    ok(report["accounts"]["brother"]["dir_status"] == "copied_backed_up",
       "brother 复制并备份旧目录")
    ok((accounts_root / "wxid_demo001" / "persona.md").is_file(),
       "新目录 persona.md 存在")
    ok(not (accounts_root / "brother").exists(), "旧 brother 目录已移走")
    ok((accounts_root / "_migrated_old" / "brother" / "persona.md").is_file(),
       "备份 _migrated_old/brother/persona.md 存在")
    ok((accounts_root / "_migrated_old" / "accounts.json.bak").is_file(),
       "注册表备份存在")
    new_reg = read_json(reg_path)
    ok(set(new_reg["accounts"]) == {"wxid_demo001", "wxid_demo002"},
       "注册表主键改为 wxid")
    ok(new_reg["selected"] == "wxid_demo002", "selected 跟随映射")
    row = new_reg["accounts"]["wxid_demo001"]
    ok(row["id"] == row["subject_id"] == "wxid_demo001",
       "id 与 subject_id 都是 wxid")
    ok(row["alias"] == "brother" and row["display_name"] == "小助手",
       "alias=brother / display_name 保留")
    ok((legacy / "config.wxid_demo001.yaml").is_file()
       and (legacy / "config.brother.yaml").is_file(),
       "config 复制成 wxid 文件，旧文件保留")
    man = read_json(accounts_root / "_migrated_old" / "aliases.json")
    ok(man["migrated"] == {"brother": "wxid_demo001",
                           "new": "wxid_demo002"}, "迁移清单映射正确")

    # 幂等：再跑一次，注册表/目录/配置都不再变
    reg_bytes = reg_path.read_bytes()
    report2 = MW.apply_migration(registry_file=reg_path, accounts_root=accounts_root,
                                 legacy_root=legacy)
    ok(report2["registry_changed"] is False, "重跑：注册表不再变更")
    ok(reg_path.read_bytes() == reg_bytes, "重跑：注册表字节不变")
    ok(report2["accounts"]["wxid_demo001"]["dir_status"] == "canonical",
       "重跑：wxid 目录已就位（canonical）")
    ok(report2["configs"]["wxid_demo001"]["status"] == "canonical",
       "重跑：wxid 配置已就位（不覆盖）")
    ok(sorted(p.name for p in accounts_root.iterdir())
       == ["_migrated_old", "wxid_demo001", "wxid_demo002"],
       "重跑：没有第二份目录")

    # 防回滚前先确认备份与复制一致
    ok(MW.compare_trees(accounts_root / "_migrated_old" / "brother",
                        accounts_root / "wxid_demo001")["equal"],
       "备份目录与 wxid 目录逐文件一致")

    rb = MW.rollback_migration(registry_file=reg_path, accounts_root=accounts_root)
    ok(rb["ok"] is True and rb["restored_registry"] is True, "回滚：注册表已还原")
    ok(read_json(reg_path)["accounts"] == before["accounts"], "回滚：账号键/字段回到迁移前")
    ok((accounts_root / "brother" / "persona.md").is_file(), "回滚：旧目录移回")
    ok((accounts_root / "wxid_demo001" / "persona.md").is_file(),
       "回滚：wxid 目录保留（不删数据）")


# ====================================================================== 5
def case_import_naming(tmp):
    print("\n5) 新账号导入：id 自动取 source 的 wxid")
    proj = Path(tmp) / "legacy-import"
    write_text(proj / "config.yaml", "bot:\n  name: \"公共\"\n")
    write_text(proj / "config.brother.yaml",
               "bot:\n  name: \"小助手\"\n  expected_wxid: \"wxid_demo001\"\n")
    write_text(proj / "config.wxid_demo001.yaml",
               "bot:\n  name: \"小助手\"\n  expected_wxid: \"wxid_demo001\"\n")
    out = Path(tmp) / "import-accounts.json"
    r = AM.migrate(proj, out)
    ok(r["migrated"] == ["wxid_demo001"], "导入 id = expected_wxid（不是 brother）")
    reg = read_json(out)
    row = reg["accounts"]["wxid_demo001"]
    ok(row["id"] == "wxid_demo001" and row["subject_id"] == "wxid_demo001",
       "id/subject_id 都是 wxid")
    ok(row["alias"] == "brother", "旧短名保留在 alias")
    ok(row["display_name"] == "小助手", "display_name 用微信昵称（bot.name）")


    proj2 = Path(tmp) / "legacy-import2"
    write_text(proj2 / "config.yaml", "bot: {}\n")
    write_text(proj2 / "config.qiu.yaml",
               "bot:\n  expected_wxid: \"wxid_demo002\"\n")
    out2 = Path(tmp) / "import-accounts2.json"
    AM.migrate(proj2, out2)
    row2 = read_json(out2)["accounts"]["wxid_demo002"]
    ok(row2["display_name"] == "wxid_demo002",
       "没有昵称时 display_name 默认 wxid")


# ====================================================================== 6
def case_config_loader(tmp):
    print("\n6) config_loader：wxid 配置优先，旧 alias 文件回退")
    root = Path(tmp) / "cfg"
    base = root / "legacy"
    write_text(base / "config.yaml", "bot:\n  name: \"公共\"\n")
    write_text(base / "config.wxid_demo001.yaml",
               "bot:\n  name: \"wxid配置\"\n")
    write_text(base / "config.brother.yaml", "bot:\n  name: \"别名配置\"\n")
    reg = make_registry(root / "data", {
        "wxid_demo001": {"id": "wxid_demo001",
                                "subject_id": "wxid_demo001",
                                "alias": "brother", "display_name": "小助手"},
    })
    meta = CL.load_config_with_meta("brother", base_dir=base, registry_path=reg)
    ok(meta["cfg"]["bot"]["name"] == "wxid配置", "BOT_ACCOUNT=brother 优先读 wxid 配置")
    ok(meta["alias"] == "wxid_demo001"
       and meta["overlay_path"].endswith("config.wxid_demo001.yaml"),
       "meta 记录实际命中的 wxid 文件")
    meta2 = CL.load_config_with_meta("wxid_demo001", base_dir=base,
                                    registry_path=reg)
    ok(meta2["cfg"]["bot"]["name"] == "wxid配置", "直接给 wxid 同样命中")

    (base / "config.wxid_demo001.yaml").unlink()
    meta3 = CL.load_config_with_meta("brother", base_dir=base, registry_path=reg)
    ok(meta3["cfg"]["bot"]["name"] == "别名配置"
       and meta3["overlay_path"].endswith("config.brother.yaml"),
       "wxid 文件缺失 -> 回落旧 alias 文件")
    meta4 = CL.load_config_with_meta("wxid_demo001", base_dir=base,
                                    registry_path=reg)
    ok(meta4["cfg"]["bot"]["name"] == "别名配置", "wxid 输入也回落 alias 文件")
    ok(CL.config_candidates("brother", registry_path=reg)[0] == "wxid_demo001",
       "候选顺序：wxid 在旧短名前")


# ====================================================================== 7
def case_account_ids(tmp):
    print("\n7) account_ids：备份目录不算账号")
    data_root = Path(tmp) / "ids-root"
    os.environ["WXBOT_DATA_ROOT"] = str(data_root)
    try:
        reg = make_registry(data_root, {
            "wxid_aaa": {"id": "wxid_aaa", "subject_id": "wxid_aaa", "alias": "brother"},
        })
        (data_root / "accounts" / "wxid_aaa" / "stickers").mkdir(parents=True)
        (data_root / "accounts" / "_migrated_old" / "brother").mkdir(parents=True)
        (data_root / "accounts" / ".hidden").mkdir(parents=True)
        ids = PR.account_ids(registry_path=reg)
        ok(ids == ["wxid_aaa"], "只返回 wxid 账号（跳过 _migrated_old/.hidden）")
    finally:
        os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "global-data")


# ====================================================================== main
def main():
    real_before = real_dirs()
    tmp = Path(tempfile.mkdtemp(prefix="wxid-cases-")).resolve()
    try:
        case_resolve_id(tmp / "case1")
        case_directory_naming(tmp / "case2")
        case_registry_alias(tmp / "case3")
        case_migration(tmp / "case4")
        case_import_naming(tmp / "case5")
        case_config_loader(tmp / "case6")
        case_account_ids(tmp / "case7")
    finally:
        if _OLD_DATA_ROOT is None:
            os.environ.pop("WXBOT_DATA_ROOT", None)
        else:
            os.environ["WXBOT_DATA_ROOT"] = _OLD_DATA_ROOT
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n8) 防回归：真实 data/accounts 无残留")
    ok(real_dirs() == real_before, "真实 data/accounts 没有新增目录")
    ok(not (REAL_ACCOUNTS / "zzz").exists(), "没有 zzz 残留")

    print()
    if FAIL:
        print("[FAIL] %d 项：%s" % (len(FAIL), FAIL))
        return 1
    print("[OK] 共 %d 项全部通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
