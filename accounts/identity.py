# -*- coding: utf-8 -*-

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Optional

#: 显示名长度上限（纯展示字段；前端 esc() 输出，这里再挡掉换行/控制字符）
DISPLAY_NAME_MAX = 64

#: config 文件解析缓存：{(path, mtime_ns, size): bot.name}
_CONFIG_CACHE: dict = {}
_CONFIG_CACHE_MAX = 64


def _text(value) -> str:
    return str(value if value is not None else "").strip()


def _cfg_registry_path(cfg) -> Optional[Path]:
    """配置里指定的注册表路径（cfg.accounts.registry_path）；没有 -> None。

    必须有这条：管理台可能用 `accounts.registry_path` 指向别的文件（部署/测试），
    只按 data root 默认路径读会出现「/api/accounts 是新名、/api/status 还是 config 旧名」。
    """
    if not isinstance(cfg, dict):
        return None
    section = cfg.get("accounts")
    if not isinstance(section, dict):
        return None
    raw = str(section.get("registry_path") or "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    return p if p.is_absolute() else (Path.cwd() / p)


def _registry_path(registry_path=None, cfg=None) -> Path:
    if registry_path is not None and str(registry_path).strip():
        return Path(str(registry_path).strip())
    from_cfg = _cfg_registry_path(cfg)
    if from_cfg is not None:
        return from_cfg
    from .paths import accounts_registry_path
    return accounts_registry_path()


def _legacy_root(base_dir=None) -> Path:
    if base_dir is not None and str(base_dir).strip():
        return Path(str(base_dir).strip())
    from .paths import legacy_root
    return legacy_root()


def _load_row(account_id, registry_path=None, cfg=None) -> dict:
    """读注册表里这个账号的原始 dict（找不到 / 注册表坏 -> {}；**绝不抛**）。"""
    acct = _text(account_id)
    if not acct:
        return {}
    try:
        from .registry import Registry
        path = _registry_path(registry_path, cfg)
        if not path.is_file():
            return {}
        row = Registry(path).get(acct)
        if row is None:
            return {}
        return {"id": row.id, "display_name": row.display_name,
                "subject_id": row.subject_id}
    except Exception:                                            # noqa: BLE001 - 显示名不能拖垮页面
        return {}


def _config_bot_name(path) -> str:
    """从一个 yaml 文件里读 bot.name（只读；带缓存；坏文件 -> ""）。"""
    p = Path(path)
    try:
        st = p.stat()
        key = (str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        return ""
    hit = _CONFIG_CACHE.get(key)
    if hit is not None:
        return hit
    name = ""
    try:
        import yaml
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        if isinstance(data, dict):
            bot = data.get("bot")
            if isinstance(bot, dict):
                name = _text(bot.get("name"))
    except Exception:                                            # noqa: BLE001 - 配置半截/坏编码
        name = ""
    if len(_CONFIG_CACHE) >= _CONFIG_CACHE_MAX:
        _CONFIG_CACHE.clear()
    _CONFIG_CACHE[key] = name
    return name


def config_bot_name(account_id="", *, base_dir=None) -> str:

    base = _legacy_root(base_dir)
    acct = _text(account_id)
    if acct:
        try:
            from .aliases import alias_for, resolve_id
            canonical = resolve_id(acct)
            alias = alias_for(canonical)
        except Exception:                                    # noqa: BLE001 - 名字不能拖垮页面
            canonical, alias = acct, ""
        for cand in (canonical, acct, alias):
            cand = _text(cand)
            if not cand:
                continue
            name = _config_bot_name(base / ("config.%s.yaml" % cand))
            if name:
                return name
    return _config_bot_name(base / "config.yaml")


def _display_of(acct) -> str:
    """从 Account / dict / 其它对象里取 display_name（取不到 -> ""）。"""
    if isinstance(acct, dict):
        return _text(acct.get("display_name") or acct.get("name"))
    return _text(getattr(acct, "display_name", ""))


def _id_of(acct) -> str:
    if isinstance(acct, dict):
        return _text(acct.get("id") or acct.get("account_id"))
    if isinstance(acct, str):
        return _text(acct)
    return _text(getattr(acct, "id", ""))


def resolve_display_name(acct, cfg=None, *, config_name: str = "",
                         registry_path=None, base_dir=None) -> str:

    acct_id = _id_of(acct)
    name = _display_of(acct)
    if not name and acct_id:
        name = _text(_load_row(acct_id, registry_path, cfg).get("display_name"))
    if not name and isinstance(cfg, dict):
        bot = cfg.get("bot")
        if isinstance(bot, dict):
            name = _text(bot.get("name"))
    if not name:
        name = _text(config_name)
    if not name and acct_id:
        try:
            name = config_bot_name(acct_id, base_dir=base_dir)
        except Exception:                                        # noqa: BLE001
            name = ""
    return name or acct_id


def display_name_source(acct, cfg=None, *, config_name: str = "",
                        registry_path=None, base_dir=None) -> str:
    """这个名字来自哪（display_name / config / id）—— 给人看的诊断/测试用。"""
    acct_id = _id_of(acct)
    if _display_of(acct) or (acct_id and _text(
            _load_row(acct_id, registry_path, cfg).get("display_name"))):
        return "display_name"
    if isinstance(cfg, dict) and isinstance(cfg.get("bot"), dict) \
            and _text(cfg["bot"].get("name")):
        return "config"
    if _text(config_name) or (acct_id and config_bot_name(acct_id, base_dir=base_dir)):
        return "config"
    return "id"


def validate_display_name(name) -> str:
    """校验显示名：非空、无换行/控制字符、长度 <= DISPLAY_NAME_MAX。失败抛 ValueError。"""
    text = _text(name)
    if not text:
        raise ValueError("显示名不能为空")
    if len(text) > DISPLAY_NAME_MAX:
        raise ValueError("显示名太长（最多 %d 个字符）" % DISPLAY_NAME_MAX)
    if any(ch in text for ch in ("\n", "\r", "\t", "\x00")):
        raise ValueError("显示名不能含换行/制表符/NUL")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        raise ValueError("显示名不能含控制字符")
    return text


def set_display_name(account_id, name, *, registry_path=None, dry_run: bool = False) -> dict:
    """改显示名（**唯一写者**）：只写 accounts.json 的 display_name，不动 config。

    返回 {ok, account_id, display_name, previous, changed, registry, dry_run}。
    账号不存在 -> KeyError；名字非法 -> ValueError。
    """
    acct = _text(account_id)
    if not acct:
        raise ValueError("账号 id 不能为空")
    try:
        from .aliases import resolve_id
        acct = resolve_id(acct, registry_path=registry_path) or acct
    except Exception:                                        # noqa: BLE001 - 解析失败按原值查
        pass
    clean = validate_display_name(name)
    from .registry import Registry
    path = _registry_path(registry_path)
    reg = Registry(path)
    row = reg.get(acct)
    if row is None:
        raise KeyError("账号不存在: %s（注册表：%s）" % (acct, path))
    previous = _text(row.display_name)
    out = {"ok": True, "account_id": acct, "display_name": clean,
           "previous": previous, "changed": previous != clean,
           "registry": str(path), "dry_run": bool(dry_run)}
    if dry_run or previous == clean:
        return out
    reg.set_display_name(acct, clean)
    reg.save()
    return out


def list_display_names(*, registry_path=None, cfg=None, base_dir=None) -> list:
    """注册表里所有账号的显示名（id/name/source）—— CLI 与页面诊断用。"""
    from .registry import Registry
    path = _registry_path(registry_path)
    out = []
    try:
        reg = Registry(path)
    except Exception:                                            # noqa: BLE001
        return out
    for row in reg.list():
        out.append({
            "id": row.id,
            "display_name": resolve_display_name(row, cfg, registry_path=path,
                                                 base_dir=base_dir),
            "source": display_name_source(row, cfg, registry_path=path, base_dir=base_dir),
            "config_name": config_bot_name(row.id, base_dir=base_dir),
        })
    return out


__all__ = [
    "DISPLAY_NAME_MAX", "config_bot_name", "display_name_source",
    "list_display_names", "resolve_display_name", "set_display_name",
    "validate_display_name",
]
