# -*- coding: utf-8 -*-

from __future__ import annotations

import json
from pathlib import Path

#: accounts.json 账号对象里的可选别名字段（历史 config 短名）
ALIAS_FIELD = "alias"
#: 账号配置文件模板（与 app/config_loader.py 保持一致）
CONFIG_NAME_TEMPLATE = "config.%s.yaml"

#: alias 的最大长度（够长但不至于拼出离谱文件名）
MAX_ALIAS_LEN = 64

#: 迁移备份目录（相对 `<data root>/accounts`）与迁移清单文件名
MIGRATION_DIRNAME = "_migrated_old"
MIGRATION_MANIFEST = "aliases.json"

#: accounts.json 解析缓存：{(path, mtime_ns, size): accounts dict}
_ACCOUNTS_CACHE: dict = {}
_ACCOUNTS_CACHE_MAX = 16


def is_safe_alias(name) -> bool:
    """这个短名能不能安全地拼进 `config.<name>.yaml`（不能 -> 视为没有映射）。"""
    s = str(name or "")
    if not s or len(s) > MAX_ALIAS_LEN:
        return False
    if s != s.strip():
        return False
    if "/" in s or "\\" in s or "\x00" in s:
        return False
    if ".." in s:
        return False
    if any(ord(ch) < 32 for ch in s):
        return False
    return True


def _clean(value) -> str:
    return str(value or "").strip()


def _registry_file(path=None) -> Path:
    """注册表路径：显式传入 > `<data root>/accounts.json` > `<v2>/data/accounts.json`。

    任何异常（例如 WXBOT_DATA_ROOT 指到旧项目下被守卫拒绝）都回落后一个 —— 映射是
    可选的（没有它只是退化成「id 就是短名」），不能因为路径守卫把启动搞挂。
    """
    if path is not None and str(path).strip():
        return Path(str(path).strip())
    try:
        from accounts.paths import accounts_registry_path
        return accounts_registry_path()
    except Exception:                                        # noqa: BLE001 - 见文档：绝不抛
        from accounts.paths import V2_ROOT
        return V2_ROOT / "data" / "accounts.json"


def registry_path(path=None) -> Path:
    """兼容旧 API：注册表路径（见 :func:`_registry_file`）。"""
    return _registry_file(path)


def load_accounts(path=None) -> dict:
    """读 accounts.json 的 accounts 段（只读缓存；坏文件/不存在 -> {}）。"""
    p = _registry_file(path)
    try:
        st = p.stat()
        key = (str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    hit = _ACCOUNTS_CACHE.get(key)
    if isinstance(hit, dict):
        return hit
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:                                        # noqa: BLE001
        return {}
    accounts = data.get("accounts") if isinstance(data, dict) else None
    accounts = accounts if isinstance(accounts, dict) else {}
    if len(_ACCOUNTS_CACHE) >= _ACCOUNTS_CACHE_MAX:
        _ACCOUNTS_CACHE.clear()
    _ACCOUNTS_CACHE[key] = accounts
    return accounts


def migration_manifest_path(registry_file=None) -> Path:
    """迁移清单路径：`<data root>/accounts/_migrated_old/aliases.json`。"""
    reg = _registry_file(registry_file)
    return reg.parent / "accounts" / MIGRATION_DIRNAME / MIGRATION_MANIFEST


def migrated_aliases(registry_file=None) -> dict:
    """读迁移清单里的 `{旧短名: wxid}` 映射（不存在/坏文件 -> {}；绝不抛）。"""
    try:
        data = json.loads(migration_manifest_path(registry_file).read_text(encoding="utf-8"))
    except Exception:                                        # noqa: BLE001
        return {}
    migrated = data.get("migrated") if isinstance(data, dict) else None
    if not isinstance(migrated, dict):
        return {}
    out = {}
    for old, new in migrated.items():
        old_s, new_s = _clean(old), _clean(new)
        if old_s and new_s and is_safe_alias(old_s):
            out[old_s] = new_s
    return out


def resolve_id(value, *, registry_path=None) -> str:

    acct = _clean(value)
    if not acct:
        return ""
    accounts = load_accounts(registry_path)
    low = acct.lower()

    # 1) 注册表主键（迁移后的规范 id）
    raw = accounts.get(acct)
    if isinstance(raw, dict):
        return _clean(raw.get("id")) or acct

    # 2) id 字段（键可能是旧名）
    for key, item in accounts.items():
        item = item if isinstance(item, dict) else {}
        if _clean(item.get("id")) == acct:
            return _clean(item.get("id")) or _clean(key)

    # 3) alias 字段（旧短名 brother/new）—— 迁移后的主解析路径
    for key, item in accounts.items():
        item = item if isinstance(item, dict) else {}
        if _clean(item.get(ALIAS_FIELD)).lower() == low:
            return _clean(item.get("id")) or _clean(key)


    for key, item in accounts.items():
        item = item if isinstance(item, dict) else {}
        subject = _clean(item.get("subject_id"))
        if subject and (acct == subject or acct.startswith(subject + "_")):
            return _clean(item.get("id")) or _clean(key)

    # 5) 迁移清单兜底（注册表回滚/损坏时旧短名仍能解析）
    for old, new in migrated_aliases(registry_path).items():
        if old.lower() == low:
            return new
    return acct


def aliases_map(path=None) -> dict:

    out = {}
    for acct_id, raw in load_accounts(path).items():
        raw = raw if isinstance(raw, dict) else {}
        alias = _clean(raw.get(ALIAS_FIELD)) or _clean(acct_id)
        out[str(acct_id)] = alias if is_safe_alias(alias) else ""
    return out


def alias_for(account_id, *, registry_path=None) -> str:

    acct = resolve_id(account_id, registry_path=registry_path)
    if not acct:
        return ""
    accounts = load_accounts(registry_path)
    raw = accounts.get(acct)
    if isinstance(raw, dict):
        alias = _clean(raw.get(ALIAS_FIELD)) or acct
        return alias if is_safe_alias(alias) else ""

    for acct_id, item in accounts.items():
        item = item if isinstance(item, dict) else {}
        subject = _clean(item.get("subject_id"))
        if not subject:
            continue
        if acct == subject or acct.startswith(subject + "_"):
            alias = _clean(item.get(ALIAS_FIELD)) or _clean(acct_id)
            return alias if is_safe_alias(alias) else ""
    return acct if is_safe_alias(acct) else ""


__all__ = [
    "ALIAS_FIELD", "CONFIG_NAME_TEMPLATE", "MAX_ALIAS_LEN",
    "MIGRATION_DIRNAME", "MIGRATION_MANIFEST",
    "alias_for", "aliases_map", "is_safe_alias", "load_accounts",
    "migrated_aliases", "migration_manifest_path", "registry_path", "resolve_id",
]
