# -*- coding: utf-8 -*-
"""accounts.tests_readiness —— 可读/可发/只读原因派生（不连 Alpha / 不启动机器人）

跑法：python -m accounts.tests_readiness
覆盖：
  1. 没配置 Alpha 时回退旧判据（ready = 登录匹配 + 源存在）
  2. Alpha 选中别的号 -> alpha_not_selected（不是 not_logged_in）
  3. Alpha 选中本号、微信登录别的号 -> 可读不可发 / wechat_logged_in_as_other
  4. Alpha locked / waiting_for_key -> no_keys
  5. Alpha 探针失败 -> alpha_unreachable
  6. Alpha 列表没有本号 -> alpha_account_missing
  7. 本地 reader 无 secrets -> no_keys；有 secrets + 源 -> 可读
  8. 停用/源缺失优先级；readonly_reasons 保留全部原因
"""
import tempfile
from pathlib import Path

from accounts import Account, SecretRef, Source
from accounts import state as st

RESULTS = {"pass": 0, "fail": 0}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def _account(acct_id, subject, source_dir, *, secrets=True, enabled=True):
    return Account(
        id=acct_id, subject_id=subject, display_name=acct_id.upper(),
        enabled=enabled,
        sources=[Source(id="s-" + acct_id, location=str(source_dir))],
        secrets=([SecretRef(ref="vault://wechat/" + acct_id)] if secrets else []),
    )


def _row(subject, *, state="ready", handle="open", selected=False,
         display=None, key_error=""):
    return {
        "id": "uuid-" + subject, "subject_id": subject,
        "subject_key": subject.lower(), "display_name": display or subject,
        "state": state, "handle_state": handle, "selected": selected,
        "enabled": True, "usable": True, "ready": state == "ready",
        "last_error_code": key_error, "handle_error_code": key_error,
    }


def _snap(rows, selected_id=None):
    selected_id = selected_id or (rows[0]["id"] if rows else "")
    selected = next((r for r in rows if r["id"] == selected_id), None)
    return {
        "ok": True, "error": "", "error_code": "", "accounts": rows,
        "count": len(rows), "selected_account_id": selected_id,
        "selected": selected, "by_wxid": {r["subject_key"]: r for r in rows},
        "fetched_at": 0.0, "cached": False,
    }


def main():
    tmp = Path(tempfile.mkdtemp(prefix="acct-readiness-"))
    src = tmp / "db"
    src.mkdir()
    brother = _account("brother", "wxid_brother", src)
    qiu = _account("qiu", "wxid_qiu", src)

    print("\n1) 没配置 Alpha：回退旧判据（保持测试/独立台行为）")
    a = st.derive_access(brother, "wxid_brother", alpha=None)
    ok(a["state"] == "ready" and a["can_read"] and a["can_send"] and not a["read_only"],
       "登录匹配 + 源存在 -> ready/可读可发")
    ok(a["readonly_reason"] == "" and a["alpha"]["configured"] is False,
       "没有 Alpha 快照时不产生 alpha_* 原因")

    print("\n2) Alpha 选中账号甲：助手乙 -> alpha_not_selected")
    snap = _snap([_row("wxid_brother", handle="open", selected=True),
                  _row("wxid_qiu", handle="inactive", selected=False)],
                 selected_id="uuid-wxid_brother")
    a = st.derive_access(qiu, "wxid_brother", alpha=snap)
    ok(a["can_read"] is False and a["can_send"] is False and a["state"] == "locked",
       "助手乙不可读/不可发/state=locked")
    ok(a["readonly_reason"] == st.REASON_ALPHA_NOT_SELECTED,
       "主原因 = alpha_not_selected（不是 not_logged_in）")
    ok("Alpha 当前选中的是" in a["readonly_text"] and "不是本号" in a["readonly_text"],
       "文案说明 Alpha 选中的是别的号")
    ok(st.REASON_WECHAT_LOGGED_IN_AS_OTHER in a["readonly_reasons"],
       "同时保留微信登录别的号这一条（可解释为什么也不能发）")

    print("\n3) Alpha 选中助手乙、微信登录账号甲：可读不可发")
    snap = _snap([_row("wxid_brother", handle="inactive", selected=False),
                  _row("wxid_qiu", handle="open", selected=True)],
                 selected_id="uuid-wxid_qiu")
    a = st.derive_access(qiu, "wxid_brother", alpha=snap)
    ok(a["can_read"] is True and a["can_send"] is False and a["read_only"] is True,
       "助手乙可读、不可发 -> 只读")
    ok(a["readonly_reason"] == st.REASON_WECHAT_LOGGED_IN_AS_OTHER,
       "主原因 = wechat_logged_in_as_other")
    ok(a["state"] == "locked" and a["error_code"] == "not_logged_in",
       "旧字段兼容：locked + not_logged_in")

    print("\n4) Alpha 缺密钥：no_keys")
    snap = _snap([_row("wxid_qiu", state="locked", handle="waiting_for_key",
                       selected=True, key_error="ACCOUNT_DATABASE_KEY_REQUIRED")],
                 selected_id="uuid-wxid_qiu")
    a = st.derive_access(qiu, "wxid_qiu", alpha=snap)
    ok(a["can_read"] is False and a["readonly_reason"] == st.REASON_NO_KEYS,
       "locked/waiting_for_key -> no_keys")
    ok(a["keys"]["alpha_missing"] is True and "密钥" in a["readonly_text"],
       "keys.alpha_missing + 文案")

    print("\n5) Alpha 探针失败：alpha_unreachable")
    a = st.derive_access(qiu, "wxid_qiu", alpha={
        "ok": False, "error": "连不上 Alpha（测试）", "error_code": "alpha_unreachable",
        "accounts": [], "by_wxid": {}, "selected_account_id": "", "selected": None})
    ok(a["can_read"] is False and a["readonly_reason"] == st.REASON_ALPHA_UNREACHABLE,
       "探针失败 -> alpha_unreachable（不假装可读）")

    print("\n6) Alpha 列表没有本号：alpha_account_missing")
    snap = _snap([_row("wxid_brother", selected=True)], selected_id="uuid-wxid_brother")
    a = st.derive_access(qiu, "wxid_qiu", alpha=snap)
    ok(a["can_read"] is False and a["readonly_reason"] == st.REASON_ALPHA_ACCOUNT_MISSING,
       "按 wxid 匹配不到 -> alpha_account_missing")

    print("\n7) 本地 reader：无 secrets -> no_keys；有 secrets -> 可读")
    a = st.derive_access(qiu, "wxid_qiu", alpha=None, reader_kind="local",
                         keys_declared=False)
    ok(a["can_read"] is False and a["readonly_reason"] == st.REASON_NO_KEYS,
       "本地 reader 无密钥 -> no_keys")
    a = st.derive_access(qiu, "wxid_qiu", alpha=None, reader_kind="local",
                         keys_declared=True)
    ok(a["can_read"] is True and a["read_only"] is False,
       "本地 reader 有密钥 + 源存在 -> ready")

    print("\n8) 停用/源缺失优先级")
    off = _account("off", "wxid_off", src, enabled=False)
    a = st.derive_access(off, "wxid_off", alpha=None)
    ok(a["state"] == "disabled" and a["readonly_reason"] == st.REASON_DISABLED,
       "停用 -> disabled（主原因）")
    missing = _account("missing", "wxid_missing", tmp / "nope")
    a = st.derive_access(missing, "wxid_missing", alpha=None)
    ok(a["state"] == "degraded" and a["readonly_reason"] == st.REASON_SOURCE_MISSING,
       "源不存在 -> degraded/source_missing（先于微信原因）")

    print("")
    print("[%s] 共 %d 项检查通过，%d 项失败"
          % ("OK" if RESULTS["fail"] == 0 else "FAIL",
             RESULTS["pass"], RESULTS["fail"]))
    return 0 if RESULTS["fail"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
