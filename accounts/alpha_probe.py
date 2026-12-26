# -*- coding: utf-8 -*-

from __future__ import annotations

import hashlib
import os
import threading
import time
from typing import Optional

import httpx

DEFAULT_BASE_URL = "http://127.0.0.1:5031"
ACCOUNTS_PATH = "/api/v1/accounts"
DEFAULT_TIMEOUT = 1.5
DEFAULT_TTL = 2.0

#: Alpha 的 state 是 1-based 枚举（main.js mapAccount：states[state-1]）
STATE_NAMES = ("discovered", "ready", "locked", "degraded", "disabled")
#: handle_state 也是 1-based（main.js mapAccount：handleStates[handleState-1]）
HANDLE_STATE_NAMES = ("inactive", "waiting_for_probe", "waiting_for_key", "open", "error")

#: 这些错误码说明「缺数据库密钥」，不是「微信没登录」
KEY_ERROR_MARKERS = (
    "ACCOUNT_DATABASE_KEY_REQUIRED",
    "ACCOUNT_KEY_REQUIRED",
    "ACCOUNT_KEY_INVALID",
    "DATABASE_KEY_REQUIRED",
    "KEY_REQUIRED",
    "NEEDS_KEY",
)

_TOKEN_ENV_KEYS = ("ALPHA_TOKEN", "WECHAT_AI_ALPHA_TOKEN")
_CACHE = {}
_CACHE_LOCK = threading.Lock()


def _cfg_get(cfg, *path, default=None):
    """dict 配置取值（不依赖 webapp._cfg_get，避免循环导入）。"""
    cur = cfg
    for key in path:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(key)
    return default if cur is None else cur


def _normalize_wxid(value) -> str:

    text = str(value or "").strip()
    if not text:
        return ""
    if "_" in text:
        head, _, tail = text.rpartition("_")
        if head.startswith("wxid_") and len(tail) == 4:
            try:
                int(tail, 16)
            except ValueError:
                pass
            else:
                text = head
    return text.lower()


def _enum_name(value, names, default="") -> str:
    """数字/字符串枚举 -> 稳定名字；未知值原样返回（排障不丢信息）。"""
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            value = int(text)
        else:
            return text.lower() or default
    try:
        index = int(value)
    except (TypeError, ValueError):
        return default
    if 1 <= index <= len(names):
        return names[index - 1]
    return "unknown(%s)" % value


def _as_bool(value, default=False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _first(*values):
    for value in values:
        if value not in (None, ""):
            return value
    return ""


def resolve_settings(cfg=None, *, base_url=None, token=None) -> dict:
    """解析 Alpha 连接参数：显式参数 > 配置 > 环境变量 > 默认。

    配置路径与 access/reader.py 保持一致：`weflow.base_url` / `weflow.token`。
    额外接受 `reader.*` / `alpha.*`，方便测试与迁移期配置。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    env_token = next((os.environ.get(k, "") for k in _TOKEN_ENV_KEYS if os.environ.get(k)), "")
    url = _first(
        base_url,
        _cfg_get(cfg, "weflow", "base_url"),
        _cfg_get(cfg, "reader", "base_url"),
        _cfg_get(cfg, "alpha", "base_url"),
        os.environ.get("ALPHA_BASE_URL"),
        DEFAULT_BASE_URL,
    )
    secret = _first(
        token,
        _cfg_get(cfg, "weflow", "token"),
        _cfg_get(cfg, "reader", "token"),
        _cfg_get(cfg, "alpha", "token"),
        env_token,
    )
    return {
        "base_url": str(url or DEFAULT_BASE_URL).strip().rstrip("/"),
        "token": str(secret or "").strip(),
    }


def configured(cfg=None) -> bool:
    """是否配置了可用的 Alpha 连接（base_url + token 都有）。

    ⚠️ 没配置 token 时**不要**探针：测试/独立台没有 Alpha，探测会把结果变成
       环境依赖；生产 config.yaml 里两者都有。
    """
    settings = resolve_settings(cfg)
    return bool(settings["base_url"] and settings["token"])


def _error_text(code: str, detail: str = "") -> str:
    text = {
        "alpha_unconfigured": "没有配置 Alpha base_url/token",
        "alpha_unauthorized": "Alpha 拒绝鉴权（token 无效）",
        "alpha_forbidden": "Alpha 拒绝访问（Origin/Host 限制）",
        "alpha_timeout": "连接 Alpha 超时",
        "alpha_unreachable": "连不上 Alpha（5031 未启动/端口不通）",
        "alpha_bad_response": "Alpha 返回的不是预期 JSON",
        "alpha_http_error": "Alpha 返回 HTTP 错误",
    }.get(code, "Alpha 探针失败")
    detail = str(detail or "").strip()
    return text + ("：" + detail[:200] if detail else "")


def _normalize_row(raw: dict, selected_id: str = "") -> dict:
    row = dict(raw)
    subject_id = str(row.get("subject_id") or row.get("subjectId") or "")
    row_id = str(row.get("id") or "")
    return {
        "id": row_id,
        "subject_id": subject_id,
        "subject_key": _normalize_wxid(subject_id) or _normalize_wxid(row_id),
        "display_name": str(row.get("display_name") or row.get("displayName") or subject_id or row_id),
        "source_profile": str(row.get("source_profile") or row.get("sourceProfile") or ""),
        "schema_profile": str(row.get("schema_profile") or row.get("schemaProfile") or ""),
        "state": _enum_name(row.get("state"), STATE_NAMES),
        "handle_state": _enum_name(row.get("handle_state", row.get("handleState")),
                                   HANDLE_STATE_NAMES),
        "handle_generation": row.get("handle_generation", row.get("handleGeneration")),
        "active_handle_generation": row.get("active_handle_generation",
                                            row.get("activeHandleGeneration")),
        "last_error_code": str(row.get("last_error_code") or row.get("lastErrorCode") or ""),
        "handle_error_code": str(row.get("handle_error_code") or row.get("handleErrorCode") or ""),
        "selected": _as_bool(row.get("selected")),
        "enabled": _as_bool(row.get("enabled"), True),
        "usable": _as_bool(row.get("usable")),
        "ready": _as_bool(row.get("ready")),
        "verified": _as_bool(row.get("verified")),
        "detected": _as_bool(row.get("detected")),
    }


def key_missing(row: Optional[dict]) -> bool:
    """该 Alpha 账号是否「缺数据库密钥」（locked / waiting_for_key / KEY_REQUIRED）。"""
    if not isinstance(row, dict):
        return False
    if str(row.get("state") or "") == "locked":
        return True
    if str(row.get("handle_state") or "") == "waiting_for_key":
        return True
    errors = " ".join(str(row.get(k) or "") for k in ("last_error_code", "handle_error_code"))
    upper = errors.upper()
    return any(marker in upper for marker in KEY_ERROR_MARKERS)


def _cache_key(settings: dict) -> str:
    token = str(settings.get("token") or "")
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16] if token else ""
    return str(settings.get("base_url") or "") + "|" + digest


def _empty(settings: dict, code: str, detail: str = "", status: int = 0) -> dict:
    return {
        "ok": False,
        "error": _error_text(code, detail),
        "error_code": code,
        "status": status,
        "base_url": settings.get("base_url") or DEFAULT_BASE_URL,
        "accounts": [],
        "count": 0,
        "selected_account_id": "",
        "selected": None,
        "by_wxid": {},
        "fetched_at": time.time(),
        "cached": False,
    }


def probe_alpha(cfg=None, *, base_url=None, token=None, timeout=None, ttl=DEFAULT_TTL,
                force=False, transport=None) -> dict:
    """只读拉取 Alpha 账号列表；永不抛异常。

    返回::

        {ok, error, error_code, status, base_url, accounts[], count,
         selected_account_id, selected, by_wxid, fetched_at, cached}

    `ttl` 秒内重复调用走缓存；`force=True` 强制刷新（切号预检用）。
    """
    settings = resolve_settings(cfg, base_url=base_url, token=token)
    if not settings["token"]:
        return _empty(settings, "alpha_unconfigured")

    key = _cache_key(settings)
    now = time.time()
    if not force and ttl and ttl > 0:
        with _CACHE_LOCK:
            hit = _CACHE.get(key)
        if hit and (now - float(hit.get("at") or 0.0)) <= float(ttl):
            snapshot = dict(hit.get("snapshot") or {})
            snapshot["cached"] = True
            return snapshot

    timeout_value = DEFAULT_TIMEOUT if timeout is None else max(0.2, float(timeout))
    headers = {"Authorization": "Bearer " + settings["token"], "Accept": "application/json"}
    try:
        client_kwargs = {"timeout": timeout_value, "trust_env": False,
                         "follow_redirects": False}
        if transport is not None:
            client_kwargs["transport"] = transport
        with httpx.Client(**client_kwargs) as client:
            response = client.get(settings["base_url"] + ACCOUNTS_PATH, headers=headers)
    except httpx.TimeoutException as exc:
        snapshot = _empty(settings, "alpha_timeout", type(exc).__name__)
    except httpx.HTTPError as exc:
        snapshot = _empty(settings, "alpha_unreachable", "%s: %s" % (type(exc).__name__, exc))
    except Exception as exc:                                     # noqa: BLE001 - 探针绝不抛
        snapshot = _empty(settings, "alpha_unreachable", "%s: %s" % (type(exc).__name__, exc))
    else:
        if response.status_code in (401, 403):
            code = "alpha_unauthorized" if response.status_code == 401 else "alpha_forbidden"
            snapshot = _empty(settings, code, "HTTP %s" % response.status_code,
                              status=response.status_code)
        elif response.status_code >= 400:
            snapshot = _empty(settings, "alpha_http_error",
                              "HTTP %s %s" % (response.status_code, (response.text or "")[:160]),
                              status=response.status_code)
        else:
            try:
                payload = response.json()
            except Exception as exc:                             # noqa: BLE001
                payload = None
                snapshot = _empty(settings, "alpha_bad_response",
                                  "%s: %s" % (type(exc).__name__, exc),
                                  status=response.status_code)
            if payload is not None:
                snapshot = _from_payload(settings, payload, status=response.status_code)

    with _CACHE_LOCK:
        _CACHE[key] = {"at": time.time(), "snapshot": snapshot}
        # 防止长期运行累积（只保留最近 16 个 key）
        if len(_CACHE) > 16:
            for stale in sorted(_CACHE, key=lambda k: _CACHE[k].get("at") or 0)[:-16]:
                _CACHE.pop(stale, None)
    out = dict(snapshot)
    out["cached"] = False
    return out


def _from_payload(settings: dict, payload, *, status: int = 200) -> dict:
    if isinstance(payload, dict):
        raw_rows = payload.get("accounts")
        selected_id = str(payload.get("selected_account_id")
                          or payload.get("selectedAccountId") or "").strip()
    elif isinstance(payload, list):
        raw_rows = payload
        selected_id = ""
    else:
        return _empty(settings, "alpha_bad_response", "顶层不是对象/数组", status=status)
    if not isinstance(raw_rows, list):
        return _empty(settings, "alpha_bad_response", "accounts 不是数组", status=status)

    rows = [_normalize_row(item, selected_id) for item in raw_rows if isinstance(item, dict)]
    by_wxid = {}
    for row in rows:
        if row["subject_key"]:
            by_wxid[row["subject_key"]] = row
        if row["id"]:
            by_wxid.setdefault(_normalize_wxid(row["id"]), row)
    selected = next((row for row in rows if row["id"] == selected_id), None)
    if selected is None:
        selected = next((row for row in rows if row["selected"]), None)
        if selected is not None:
            selected_id = selected["id"]
    return {
        "ok": True,
        "error": "",
        "error_code": "",
        "status": status,
        "base_url": settings.get("base_url") or DEFAULT_BASE_URL,
        "accounts": rows,
        "count": len(rows),
        "selected_account_id": selected_id,
        "selected": selected,
        "by_wxid": by_wxid,
        "fetched_at": time.time(),
        "cached": False,
    }


def match_account(snapshot, account) -> Optional[dict]:
    """在 Alpha 快照里按 wxid 找我们的账号；找不到返回 None。"""
    if not isinstance(snapshot, dict) or not snapshot.get("ok"):
        return None
    keys = []
    subject = _normalize_wxid(getattr(account, "subject_id", ""))
    if subject:
        keys.append(subject)
    acct_id = _normalize_wxid(getattr(account, "id", ""))
    if acct_id and acct_id not in keys:
        keys.append(acct_id)
    by_wxid = snapshot.get("by_wxid")
    if isinstance(by_wxid, dict):
        for key in keys:
            row = by_wxid.get(key)
            if isinstance(row, dict):
                return row
    for row in snapshot.get("accounts") or []:
        if not isinstance(row, dict):
            continue
        if row.get("subject_key") in keys or _normalize_wxid(row.get("id")) in keys:
            return row
    return None


def summary(snapshot) -> dict:
    """给 /api/accounts 顶层用的精简快照（不返回 token / 不返回全部行）。"""
    if not isinstance(snapshot, dict):
        return {"configured": False, "ok": False, "error": "", "error_code": "",
                "selected_account_id": "", "selected_display_name": "",
                "selected_subject_id": "", "count": 0, "cached": False}
    selected = snapshot.get("selected") if isinstance(snapshot.get("selected"), dict) else {}
    return {
        "configured": True,
        "ok": bool(snapshot.get("ok")),
        "error": str(snapshot.get("error") or ""),
        "error_code": str(snapshot.get("error_code") or ""),
        "base_url": str(snapshot.get("base_url") or ""),
        "selected_account_id": str(snapshot.get("selected_account_id") or ""),
        "selected_display_name": str(selected.get("display_name") or ""),
        "selected_subject_id": str(selected.get("subject_id") or ""),
        "count": int(snapshot.get("count") or 0),
        "cached": bool(snapshot.get("cached")),
        "fetched_at": snapshot.get("fetched_at"),
    }


__all__ = [
    "DEFAULT_BASE_URL", "ACCOUNTS_PATH", "DEFAULT_TIMEOUT", "DEFAULT_TTL",
    "STATE_NAMES", "HANDLE_STATE_NAMES", "KEY_ERROR_MARKERS",
    "configured", "resolve_settings", "probe_alpha", "match_account",
    "key_missing", "summary",
]
