"""accounts 模块冒烟测试（不依赖微信/alpha，可随时跑）。

运行: python -m accounts.tests_smoke
"""
from pathlib import Path
import os
import tempfile

from accounts.registry import Account, Registry, SecretRef, Source
from accounts import state as st
from accounts.paths import account_paths, resolve, ensure

FAIL = []


def ok(cond, msg):
    print(("  ✓ " if cond else "  ✗ ") + msg)
    if not cond:
        FAIL.append(msg)


REAL_ACCOUNTS = Path(__file__).resolve().parents[2] / "data" / "accounts"


def _real_dirs():
    try:
        return {p.name for p in REAL_ACCOUNTS.iterdir() if p.is_dir()}
    except OSError:
        return set()


def main():
    real_before = _real_dirs()
    tmp = Path(tempfile.mkdtemp(prefix="acct-test-"))
    # 私有层写路径来自 data root（不是 base_dir）：必须显式指到临时目录，

    old_data_root = os.environ.get("WXBOT_DATA_ROOT")
    os.environ["WXBOT_DATA_ROOT"] = str(tmp / "data-root")
    reg = Registry(tmp / "accounts.json")

    print("1) 增删查 + 单例 select")
    reg.upsert(Account(id="a", subject_id="wxid_a", display_name="A"))
    reg.upsert(Account(id="b", subject_id="wxid_b", display_name="B"))
    ok(len(reg.list()) == 2, "两个账号")
    gen1 = reg.select("a")
    ok(reg.selected_id() == "a" and gen1 == 2, "选中 a，句柄代数 1→2")
    gen2 = reg.select("b")
    ok(reg.selected_id() == "b" and gen2 == 2, "再选 b，b 的代数也 1→2（单例）")
    ok(reg.remove("a") and reg.get("a") is None, "删除 a")

    print("2) state 机 + 错误码")
    reg.upsert(Account(id="c", subject_id="wxid_c", display_name="C",
                       sources=[Source(id="s", location=str(tmp / "nope"))]))
    s, e = st.derive_state(reg.get("c"), "wxid_c")
    ok(s == "degraded" and e == st.ERR_SOURCE_MISSING, "数据源不存在 → degraded/source_missing")
    d = tmp / "db"
    d.mkdir()
    reg.upsert(Account(id="d", subject_id="wxid_d", display_name="D",
                       sources=[Source(id="s", location=str(d))]))
    s, e = st.derive_state(reg.get("d"), "wxid_d")
    ok(s == "ready" and e == "", "登录号匹配+源在 → ready")
    s, e = st.derive_state(reg.get("d"), "wxid_other")
    ok(s == "locked" and e == st.ERR_NOT_LOGGED_IN, "登录号不匹配 → locked/not_logged_in（可读不可发）")
    s, e = st.derive_state(reg.get("d"), "")
    ok(s == "locked", "无登录 → locked")
    a = reg.get("d")
    ok(a.can_send is False and a.can_read is True, "locked: 不可发、可读")
    reg.set_state("d", "ready")
    ok(reg.get("d").can_send is True, "ready: 可发")

    print("3) 状态刷新 + match/active")
    summ = st.refresh(reg, "wxid_d")
    ok(summ["logged_in"] == "wxid_d", "刷新时记录登录号")
    ok(st.match("wxid_d", reg).id == "d", "match(登录号) → 账号 d")
    reg.select("c")
    ok(st.active(reg).id == "c", "active 优先 selected")
    reg.select("b") if reg.get("b") else None

    print("4) 路径映射 + 旧数据回落")
    pp = account_paths("zzz", tmp)
    ok(pp["persona"].name == "persona.zzz.md", "按号人设文件名")
    ok(resolve("zzz", "persona", tmp)["legacy"] is False, "按号文件不存在且无旧文件 → legacy=False")
    (tmp / "data").mkdir(exist_ok=True)
    (tmp / "data" / "persona.md").write_text("old", encoding="utf-8")
    r = resolve("zzz", "persona", tmp)
    ok(r["legacy"] is True and r["path"].name == "persona.md", "旧公共文件存在 → 回落读它（legacy=True）")
    p = ensure("zzz", "stickers", tmp)
    ok(p.is_dir(), "ensure 建出按号表情目录")
    ok(Path(p).resolve().is_relative_to(Path(tmp).resolve()),
       "私有层写在临时 data root（不是真实 data/）")


    if old_data_root is None:
        os.environ.pop("WXBOT_DATA_ROOT", None)
    else:
        os.environ["WXBOT_DATA_ROOT"] = old_data_root
    ok(_real_dirs() == real_before, "真实 data/accounts 没有新增目录（测试已隔离）")
    ok(not (REAL_ACCOUNTS / "zzz").exists(), "真实 data/accounts 下没有 zzz 残留")

    print()
    if FAIL:
        print("[FAIL]", len(FAIL), "项:", FAIL)
        return 1
    print("[OK] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
