"""登录状态与账号状态推导（v2/accounts/state.py）

Alpha 的关键设计：账号存在与否与登录**解耦**（state=locked 仍可读历史）。
我们必须显式区分「未登录」和「缺密钥」，不能只给模糊的"待确认"（Alpha 的坑之一）。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from .registry import Registry, Account

# last_error_code 约定值
ERR_NOT_LOGGED_IN = "not_logged_in"
ERR_NEEDS_KEY = "needs_key"
ERR_SOURCE_MISSING = "source_missing"
ERR_DISABLED = "disabled"

#: 精确只读原因（对外契约；前端只认这些码，文案由后端给）
REASON_DISABLED = "disabled"
REASON_SOURCE_MISSING = "source_missing"
REASON_NO_KEYS = "no_keys"
REASON_ALPHA_UNREACHABLE = "alpha_unreachable"
REASON_ALPHA_ACCOUNT_MISSING = "alpha_account_missing"
REASON_ALPHA_NOT_READY = "alpha_not_ready"
REASON_ALPHA_HANDLE_NOT_OPEN = "alpha_handle_not_open"
REASON_ALPHA_NOT_SELECTED = "alpha_not_selected"
REASON_WECHAT_NOT_LOGGED_IN = "wechat_not_logged_in"
REASON_WECHAT_LOGGED_IN_AS_OTHER = "wechat_logged_in_as_other"

#: 只读原因优先级（第一个 = 主原因；越靠前越「根上」）
REASON_PRIORITY = (
    REASON_DISABLED,
    REASON_SOURCE_MISSING,
    REASON_NO_KEYS,
    REASON_ALPHA_UNREACHABLE,
    REASON_ALPHA_ACCOUNT_MISSING,
    REASON_ALPHA_NOT_READY,
    REASON_ALPHA_HANDLE_NOT_OPEN,
    REASON_ALPHA_NOT_SELECTED,
    REASON_WECHAT_NOT_LOGGED_IN,
    REASON_WECHAT_LOGGED_IN_AS_OTHER,
)


REASON_TEXT = {
    REASON_DISABLED: "账号已停用",
    REASON_SOURCE_MISSING: "数据源缺失",
    REASON_NO_KEYS: "缺少数据库密钥",
    REASON_ALPHA_UNREACHABLE: "连不上 Alpha",
    REASON_ALPHA_ACCOUNT_MISSING: "Alpha 账号列表里没有本号",
    REASON_ALPHA_NOT_READY: "Alpha 账号未就绪",
    REASON_ALPHA_HANDLE_NOT_OPEN: "Alpha 句柄未打开",
    REASON_ALPHA_NOT_SELECTED: "Alpha 当前选中的是别的号",
    REASON_WECHAT_NOT_LOGGED_IN: "未探测到微信登录",
    REASON_WECHAT_LOGGED_IN_AS_OTHER: "微信当前登录的是别的号",
}


def detect_logged_in(userprofile: Optional[str] = None) -> str:

    up = userprofile or os.environ.get("USERPROFILE") or ""
    if not up:
        return ""
    base = Path(up) / "xwechat_files" / "all_users" / "login"
    if not base.is_dir():
        return ""
    best, best_m = "", 0.0
    try:
        for d in base.iterdir():
            f = d / "key_info.db"
            if not d.is_dir() or not f.exists():
                continue
            m = f.stat().st_mtime
            if m > best_m:
                best, best_m = d.name, m
    except OSError:
        return ""
    return best


def derive_state(acct: Account, logged_in: str) -> tuple:
    """推导账号 state 与 last_error_code。返回 (state, error_code)。"""
    if not acct.enabled:
        return "disabled", ERR_DISABLED
    src = acct.source()
    if src is None or not src.location:
        return "degraded", ERR_SOURCE_MISSING
    # 数据源存在性（目录或文件）
    try:
        exists = Path(src.location).exists()
    except OSError:
        exists = False
    if not exists:
        return "degraded", ERR_SOURCE_MISSING
    # 登录态：登录号 == 账号 wxid → ready（可收发）；否则 locked（只读）
    if logged_in and acct.subject_id and logged_in == acct.subject_id:
        return "ready", ""
    if not logged_in:
        return "locked", ERR_NOT_LOGGED_IN
    return "locked", ERR_NOT_LOGGED_IN


def _source_exists(acct: Account) -> tuple:
    """数据源存在性（目录/文件都认）。返回 (exists, location)。"""
    src = acct.source()
    location = str(getattr(src, "location", "") or "") if src is not None else ""
    if not location:
        return False, ""
    try:
        return Path(location).exists(), location
    except OSError:
        return False, location


def _account_name(acct: Account) -> str:
    return str(getattr(acct, "display_name", "") or getattr(acct, "id", "") or "")


def _reason_text(reason: str, *, acct: Account, alpha_row, alpha: dict,
                 logged_in: str, location: str) -> str:
    """把原因码翻成一句带证据的人话（前端直接显示；不用自己再拼）。"""
    name = _account_name(acct) or str(getattr(acct, "id", "") or "")
    if reason == REASON_DISABLED:
        return "账号已停用"
    if reason == REASON_SOURCE_MISSING:
        return "数据源缺失：%s" % (location or "（未配置 sources）")
    if reason == REASON_NO_KEYS:
        if isinstance(alpha_row, dict):
            return "缺少数据库密钥（Alpha 账号「%s」未解锁）" % (
                alpha_row.get("display_name") or alpha_row.get("subject_id") or name)
        return "缺少数据库密钥（账号没有 secrets / 本地 keys）"
    if reason == REASON_ALPHA_UNREACHABLE:
        err = str((alpha or {}).get("error") or "")
        return "连不上 Alpha（5031）" + ("：" + err if err else "")
    if reason == REASON_ALPHA_ACCOUNT_MISSING:
        subject = str(getattr(acct, "subject_id", "") or getattr(acct, "id", "") or "")
        return "Alpha 账号列表里没有本号（wxid=%s）" % subject
    if reason == REASON_ALPHA_NOT_READY:
        state = str((alpha_row or {}).get("state") or "")
        return "Alpha 账号未就绪（state=%s）" % (state or "?")
    if reason == REASON_ALPHA_HANDLE_NOT_OPEN:
        handle = str((alpha_row or {}).get("handle_state") or "")
        return "Alpha 句柄未打开（handle_state=%s）" % (handle or "?")
    if reason == REASON_ALPHA_NOT_SELECTED:
        selected = (alpha or {}).get("selected") if isinstance(alpha, dict) else None
        selected_name = ""
        if isinstance(selected, dict):
            selected_name = str(selected.get("display_name")
                                or selected.get("subject_id") or selected.get("id") or "")
        return "Alpha 当前选中的是「%s」，不是本号「%s」" % (selected_name or "其他账号", name)
    if reason == REASON_WECHAT_NOT_LOGGED_IN:
        return "未探测到微信登录"
    if reason == REASON_WECHAT_LOGGED_IN_AS_OTHER:
        return "微信当前登录的是「%s」，不是本号「%s」" % (logged_in or "其他账号", name)
    return REASON_TEXT.get(reason, reason or "账号不可用")


def _legacy_error(reason: str) -> str:
    """精确原因 -> 旧 error_code（保持既有前端/测试契约）。"""
    if reason in (REASON_WECHAT_NOT_LOGGED_IN, REASON_WECHAT_LOGGED_IN_AS_OTHER):
        return ERR_NOT_LOGGED_IN
    if reason == REASON_NO_KEYS:
        return ERR_NEEDS_KEY
    if reason == REASON_DISABLED:
        return ERR_DISABLED
    if reason == REASON_SOURCE_MISSING:
        return ERR_SOURCE_MISSING
    return reason or ""


def _sort_reasons(reasons) -> list:
    seen = []
    for reason in REASON_PRIORITY:
        if reason in reasons and reason not in seen:
            seen.append(reason)
    for reason in reasons:
        if reason and reason not in seen:
            seen.append(reason)
    return seen


def derive_access(acct: Account, logged_in: str, *, alpha=None,
                  reader_kind: str = "alpha", reader_fallback: str = "",
                  source_exists: Optional[bool] = None,
                  keys_declared: Optional[bool] = None) -> dict:

    enabled = bool(getattr(acct, "enabled", True))
    subject = str(getattr(acct, "subject_id", "") or "").strip()
    login = str(logged_in or "").strip()
    reader_kind = str(reader_kind or "alpha").strip().lower()
    reader_fallback = str(reader_fallback or "").strip().lower()
    local_reader = reader_kind in ("local", "weflow")

    if source_exists is None:
        exists, location = _source_exists(acct)
    else:
        exists = bool(source_exists)
        src = acct.source()
        location = str(getattr(src, "location", "") or "") if src is not None else ""
    source_ok = bool(exists)
    if keys_declared is None:
        keys_declared = bool(getattr(acct, "secrets", None) or [])
    keys_declared = bool(keys_declared)

    # ---- 微信登录（只决定「能不能发」，不决定「能不能读 Alpha」）----
    if not login:
        wechat_state = "not_logged_in"
    elif subject and login == subject:
        wechat_state = "same"
    else:
        wechat_state = "other"
    login_match = wechat_state == "same"

    # ---- Alpha 行（只读探针；None = 未配置）----
    alpha_configured = isinstance(alpha, dict)
    alpha_ok = bool((alpha or {}).get("ok")) if alpha_configured else False
    alpha_row = None
    if alpha_ok:
        try:
            from .alpha_probe import match_account as _match_alpha
            alpha_row = _match_alpha(alpha, acct)
        except Exception:                                    # noqa: BLE001 - 探针失败不挡派生
            alpha_row = None
    alpha_state = str((alpha_row or {}).get("state") or "")
    alpha_handle = str((alpha_row or {}).get("handle_state") or "")
    alpha_selected_id = str((alpha or {}).get("selected_account_id") or "") if alpha_configured else ""
    alpha_selected = bool(alpha_row and (alpha_row.get("selected")
                                         or (alpha_selected_id
                                             and str(alpha_row.get("id") or "") == alpha_selected_id)))
    alpha_key_missing = False
    if isinstance(alpha_row, dict):
        try:
            from .alpha_probe import key_missing as _alpha_key_missing
            alpha_key_missing = bool(_alpha_key_missing(alpha_row))
        except Exception:                                    # noqa: BLE001
            alpha_key_missing = alpha_state == "locked" or alpha_handle == "waiting_for_key"
    alpha_ready = bool(alpha_row and alpha_state == "ready"
                       and bool((alpha_row or {}).get("enabled", True)))
    alpha_handle_open = alpha_handle in ("open", "")

    # ---- 原因收集 ----
    reasons = []
    if not enabled:
        reasons.append(REASON_DISABLED)
    if not source_ok:
        reasons.append(REASON_SOURCE_MISSING)

    if local_reader:
        if not keys_declared:
            reasons.append(REASON_NO_KEYS)
        can_read = bool(enabled and source_ok and keys_declared)
    elif alpha_configured:
        if not alpha_ok:
            reasons.append(REASON_ALPHA_UNREACHABLE)
        elif alpha_row is None:
            reasons.append(REASON_ALPHA_ACCOUNT_MISSING)
        else:
            if alpha_key_missing:
                reasons.append(REASON_NO_KEYS)
            if not alpha_ready:
                reasons.append(REASON_ALPHA_NOT_READY)
            elif not alpha_selected:
                reasons.append(REASON_ALPHA_NOT_SELECTED)
            elif not alpha_handle_open:
                reasons.append(REASON_ALPHA_HANDLE_NOT_OPEN)
        can_read = bool(enabled and source_ok and alpha_ok and alpha_row is not None
                        and alpha_ready and alpha_selected and alpha_handle_open
                        and not alpha_key_missing)
    else:
        # 没配置 Alpha（测试/独立台/旧部署）：沿用旧判据，避免把环境依赖带进测试
        can_read = bool(enabled and source_ok)

    if not login:
        reasons.append(REASON_WECHAT_NOT_LOGGED_IN)
    elif not login_match:
        reasons.append(REASON_WECHAT_LOGGED_IN_AS_OTHER)

    can_send = bool(enabled and source_ok and login_match)
    read_only = not (can_read and can_send)
    ordered = _sort_reasons(reasons)
    primary = ordered[0] if read_only and ordered else ""
    readonly_text = _reason_text(primary, acct=acct, alpha_row=alpha_row, alpha=alpha,
                                 logged_in=login, location=location) if primary else ""

    if not enabled:
        state, error_code = "disabled", ERR_DISABLED
    elif not source_ok:
        state, error_code = "degraded", ERR_SOURCE_MISSING
    elif can_read and can_send:
        state, error_code = "ready", ""
    else:
        state, error_code = "locked", _legacy_error(primary)

    alpha_view = {
        "configured": alpha_configured,
        "ok": alpha_ok,
        "error": str((alpha or {}).get("error") or "") if alpha_configured else "",
        "error_code": str((alpha or {}).get("error_code") or "") if alpha_configured else "",
        "account_id": str((alpha_row or {}).get("id") or ""),
        "subject_id": str((alpha_row or {}).get("subject_id") or ""),
        "state": alpha_state,
        "handle_state": alpha_handle,
        "selected": alpha_selected,
        "selected_account_id": alpha_selected_id,
        "selected_display_name": str(((alpha or {}).get("selected") or {}).get("display_name")
                                     or "") if alpha_configured else "",
        "key_missing": alpha_key_missing,
        "ready": alpha_ready,
        "handle_open": alpha_handle_open,
    }
    detail = {
        "account": str(getattr(acct, "id", "") or ""),
        "subject_id": subject,
        "enabled": enabled,
        "source": {"location": location, "exists": source_ok},
        "reader": {"kind": reader_kind, "fallback": reader_fallback},
        "wechat": {"logged_in": login, "matched": login_match, "state": wechat_state},
        "alpha": alpha_view,
        "keys": {"declared": keys_declared, "alpha_missing": alpha_key_missing},
        "reasons": ordered,
    }
    return {
        "state": state,
        "error_code": error_code,
        "can_read": bool(can_read),
        "can_send": bool(can_send),
        "read_only": bool(read_only),
        "readonly_reason": primary,
        "readonly_reasons": ordered,
        "readonly_text": readonly_text,
        "readonly_detail": detail,
        "wechat": {"logged_in": login, "matched": login_match, "state": wechat_state},
        "alpha": alpha_view,
        "keys": {"declared": keys_declared, "alpha_missing": alpha_key_missing},
        "reader": {"kind": reader_kind, "fallback": reader_fallback},
    }


def refresh(reg: Registry, logged_in: Optional[str] = None) -> dict:
    """刷新所有账号的 state（不自动保存，调用方决定）。返回摘要。"""
    li = detect_logged_in() if logged_in is None else logged_in
    summary = {"logged_in": li, "accounts": {}}
    for a in reg.list():
        st, err = derive_state(a, li)
        reg.set_state(a.id, st, err)
        access = derive_access(a, li)
        summary["accounts"][a.id] = {
            "state": st, "error_code": err,
            "can_send": access["can_send"], "can_read": access["can_read"],
            "readonly_reason": access["readonly_reason"],
        }
    return summary


def match(logged_in: str, reg: Registry) -> Optional[Account]:
    """登录号 → 对应账号（前端切号/启动时定位活动账号的天然探测点）。"""
    if not logged_in:
        return None
    for a in reg.list():
        if a.subject_id and a.subject_id == logged_in:
            return a
    return None


def active(reg: Registry) -> Optional[Account]:
    """当前活动账号：优先 selected；没有就用登录号匹配；再没有返回 None。"""
    sel = reg.selected()
    if sel:
        return sel
    return match(detect_logged_in(), reg)
