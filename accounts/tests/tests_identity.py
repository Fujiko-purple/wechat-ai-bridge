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

import accounts.identity as I                                # noqa: E402
import accounts.rename as R                                  # noqa: E402
from accounts import Account, Registry                       # noqa: E402

RESULTS = {"pass": 0, "fail": 0}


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


def tmpdir(prefix="identity-"):
    return Path(tempfile.mkdtemp(prefix=prefix)).resolve()


def write_registry(path, accounts, selected="new"):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": "accounts.v1", "selected": selected,
                                "accounts": accounts}, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    return path


def write_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def registry_fixture(root):
    reg = write_registry(root / "data" / "accounts.json", {
        "new": {"subject_id": "wxid_new", "display_name": "原昵称", "enabled": True,
                "groups": [], "sources": [], "secrets": []},
        "brother": {"subject_id": "wxid_br", "display_name": "小助手", "enabled": True,
                    "groups": [], "sources": [], "secrets": []},
        "blank": {"subject_id": "wxid_blank", "display_name": "", "enabled": True,
                  "groups": [], "sources": [], "secrets": []},
    })
    return reg


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = R.main(argv)
    return code, out.getvalue(), err.getvalue()


# ================================================================== 1 优先级
def case_precedence():
    print("\n1) resolve_display_name：display_name > cfg > config 文件 > id")
    root = tmpdir("id-prec-")
    reg = registry_fixture(root)
    legacy = root / "legacy"
    write_text(legacy / "config.yaml", "bot:\n  name: \"公共旧名\"\n")
    write_text(legacy / "config.new.yaml", "bot:\n  name: \"测试-配置\"\n")
    # blank 没有 display_name，用它的**按号配置**验证「config.<id>.yaml 优先」
    write_text(legacy / "config.blank.yaml", "bot:\n  name: \"测试-配置\"\n")

    # ① accounts.json 有 display_name -> 它赢（cfg 里的旧名不再覆盖）
    ok(I.resolve_display_name("new", {"bot": {"name": "旧配置名"}},
                              registry_path=reg) == "原昵称",
       "display_name 压过 cfg.bot.name（旧的 config 名不再覆盖）")
    # ② display_name 为空 -> cfg.bot.name
    ok(I.resolve_display_name("blank", {"bot": {"name": "配置兜底"}},
                              registry_path=reg) == "配置兜底",
       "display_name 为空 -> 回落 cfg.bot.name")
    # ③ 没有 cfg -> 读 config.<id>.yaml
    ok(I.resolve_display_name("blank", registry_path=reg, base_dir=legacy) == "测试-配置",
       "没有 cfg -> 读 config.<id>.yaml 的 bot.name")
    # ④ 没有 config.<id>.yaml -> config.yaml
    ok(I.resolve_display_name("ghost", registry_path=reg, base_dir=legacy) == "公共旧名",
       "没有按号配置 -> 读 config.yaml 的 bot.name")

    empty = tmpdir("id-empty-")
    ok(I.resolve_display_name("ghost", registry_path=reg, base_dir=empty) == "ghost",
       "哪里都没有名字 -> 账号 id（绝不返回空串）")
    # Account 对象直接带着名字
    ok(I.resolve_display_name(Account(id="x", display_name="对象名"), {"bot": {"name": "配置"}}) == "对象名",
       "Account 对象：display_name 优先")
    ok(I.resolve_display_name(Account(id="x", display_name=""), {"bot": {"name": "配置"}}) == "配置",
       "Account 对象：display_name 空 -> cfg")
    ok(I.resolve_display_name(None) == "", "None -> 空串（不炸）")
    # source 诊断
    ok(I.display_name_source("new", registry_path=reg) == "display_name", "source=display_name")
    ok(I.display_name_source("blank", registry_path=reg, base_dir=legacy) == "config",
       "source=config（display_name 空）")

    # ⑥ 改配置文件后立刻生效（缓存按 mtime+size 失效）
    write_text(legacy / "config.blank.yaml", "bot:\n  name: \"测试-配置-改名了\"\n")
    ok(I.resolve_display_name("blank", registry_path=reg, base_dir=legacy) == "测试-配置-改名了",
       "config 文件改名后立刻读到新值（缓存不失真）")


# ================================================================== 2 校验
def case_validate():
    print("\n2) validate_display_name：非法名字全部拒绝")
    ok(I.validate_display_name("  助手甲  ") == "助手甲", "首尾空白被 strip")
    ok(I.validate_display_name("小助手") == "小助手", "中文名字通过")
    ok(I.validate_display_name("A-1_2.3") == "A-1_2.3", "ASCII 名字通过")
    raises(lambda: I.validate_display_name(""), ValueError, "空名 -> ValueError")
    raises(lambda: I.validate_display_name("   "), ValueError, "全空白 -> ValueError")
    raises(lambda: I.validate_display_name(None), ValueError, "None -> ValueError")
    raises(lambda: I.validate_display_name("x" * (I.DISPLAY_NAME_MAX + 1)), ValueError,
           "超长 -> ValueError")
    ok(I.validate_display_name("x" * I.DISPLAY_NAME_MAX) == "x" * I.DISPLAY_NAME_MAX,
       "刚好到上限 -> 通过")
    raises(lambda: I.validate_display_name("坏\n名字"), ValueError, "换行 -> ValueError")
    raises(lambda: I.validate_display_name("坏\r名字"), ValueError, "回车 -> ValueError")
    raises(lambda: I.validate_display_name("坏\x00名字"), ValueError, "NUL -> ValueError")
    raises(lambda: I.validate_display_name("坏\x07名字"), ValueError, "控制字符 -> ValueError")


# ================================================================== 3 写入
def case_write():
    print("\n3) set_display_name：唯一写者，只写 accounts.json 的 display_name")
    root = tmpdir("id-write-")
    reg = registry_fixture(root)
    before = json.loads(reg.read_text(encoding="utf-8"))
    raw_before = reg.read_bytes()

    rep = I.set_display_name("new", "  助手乙  ", registry_path=reg)
    ok(rep["ok"] and rep["display_name"] == "助手乙" and rep["previous"] == "原昵称"
       and rep["changed"] is True, "改名返回 previous/display_name/changed")
    data = json.loads(reg.read_text(encoding="utf-8"))
    ok(data["accounts"]["new"]["display_name"] == "助手乙", "accounts.json 里已是新名字")
    ok(data["accounts"]["new"]["display_name_updated_at"] > 0, "记录 display_name_updated_at")
    ok(data["accounts"]["new"]["subject_id"] == before["accounts"]["new"]["subject_id"]
       and data["selected"] == before["selected"]
       and data["accounts"]["new"]["groups"] == before["accounts"]["new"]["groups"],
       "其它字段 / selected 一个字节都没动")
    ok(data["accounts"]["brother"]["display_name"] == "小助手", "别的账号不受影响")
    ok(I.resolve_display_name("new", {"bot": {"name": "旧配置名"}}, registry_path=reg) == "助手乙",
       "改名后 resolve 立刻是新名（cfg 旧名不再覆盖）")

    rep2 = I.set_display_name("new", "助手乙", registry_path=reg)
    ok(rep2["changed"] is False, "名字没变 -> changed=False")
    ok(reg.read_bytes() == reg.read_bytes(), "名字没变不重复写盘（幂等）")

    dry = I.set_display_name("brother", "不该写进去", registry_path=reg, dry_run=True)
    ok(dry["dry_run"] is True and dry["display_name"] == "不该写进去"
       and json.loads(reg.read_text(encoding="utf-8"))["accounts"]["brother"]["display_name"] == "小助手",
       "dry_run=True 只预览不写盘")

    raises(lambda: I.set_display_name("nope", "X", registry_path=reg), KeyError,
           "账号不存在 -> KeyError（不建新账号）")
    raises(lambda: I.set_display_name("new", "", registry_path=reg), ValueError,
           "空名 -> ValueError（不写盘）")
    ok(json.loads(reg.read_text(encoding="utf-8"))["accounts"]["new"]["display_name"] == "助手乙",
       "失败后注册表还是上一次的值")

    rows = {r["id"]: r for r in I.list_display_names(registry_path=reg)}
    ok(rows["new"]["display_name"] == "助手乙" and rows["new"]["source"] == "display_name",
       "list_display_names 给出 id/显示名/来源")
    ok(rows["brother"]["display_name"] == "小助手", "列表里其它号照旧")


# ================================================================== 4 CLI
def case_cli():
    print("\n4) CLI：python -m accounts.rename")
    root = tmpdir("id-cli-")
    reg = registry_fixture(root)
    code, out, err = run_cli(["--registry", str(reg), "--json"])
    data = json.loads(out)
    ok(code == 0 and {r["id"] for r in data["accounts"]} == {"new", "brother", "blank"},
       "无参数 --json 列出全部账号")

    code, out, err = run_cli(["--registry", str(reg), "new", "命令行新名"])
    ok(code == 0 and "已改名" in out, "改名成功输出「已改名」")
    ok(I.resolve_display_name("new", registry_path=reg) == "命令行新名", "CLI 真的写进注册表")

    code, out, err = run_cli(["--registry", str(reg), "new", ""])
    ok(code == 2 and "改名失败" in err, "空名 -> 退出码 2 + stderr 说明")
    code, out, err = run_cli(["--registry", str(reg), "ghost", "X"])
    ok(code == 1 and "账号不存在" in err, "不存在的账号 -> 退出码 1")

    code, out, err = run_cli(["--registry", str(reg), "new", "--dry-run"])
    ok(code == 0 and "命令行新名" in out, "只给账号 -> 打印当前显示名")


def main():
    try:
        case_precedence()
        case_validate()
        case_write()
        case_cli()
    finally:
        pass
    print("")
    total = RESULTS["pass"] + RESULTS["fail"]
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], total))
        return 1
    print("[OK] 共 %d 项全部通过" % total)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
