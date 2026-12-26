# -*- coding: utf-8 -*-

from __future__ import annotations

import logging
import os
from pathlib import Path

import yaml

from accounts import aliases as _aliases
from accounts.group_authority import mark_config as _mark_config

log = logging.getLogger("bot.config")

#: 公共配置文件名（旧项目根）
BASE_NAME = "config.yaml"
#: 账号覆盖配置模板（与 accounts/aliases.py 的 CONFIG_NAME_TEMPLATE 一致）
ACCOUNT_TEMPLATE = _aliases.CONFIG_NAME_TEMPLATE
#: 旧端口覆盖环境变量（v2 与旧机器人并行试跑时用；直接跑 bot 时仍兼容）
PORT_ENV = "BOT_PORT"
#: 启动器给的内部端口（launcher 拥有对外端口，bot 只绑 127.0.0.1 的这个端口）
INTERNAL_PORT_ENV = "BOT_INTERNAL_PORT"


class ConfigError(RuntimeError):
    """配置读不了 / 顶层不是对象（fail-closed：绝不拿半份配置启动）。"""


def default_base_dir() -> Path:
    """配置文件所在目录：旧项目根（`WXBOT_LEGACY_ROOT` > 同级 `../wechat-ai-bot`）。"""
    try:
        from legacy_paths import LEGACY_ROOT
        return Path(LEGACY_ROOT)
    except Exception:                                        # noqa: BLE001 - 目录布局兜底
        return Path(__file__).resolve().parents[2] / "wechat-ai-bot"


def deep_merge(dst: dict, src) -> dict:
    """与迁移前 bot.py 内联的 `_deep_merge` **完全同语义**：dict 递归合并，其它整体覆盖。

    原地修改 dst（调用方拿到的就是它），返回 dst 便于链式使用。
    """
    for key, value in (src or {}).items():
        if isinstance(value, dict) and isinstance(dst.get(key), dict):
            deep_merge(dst[key], value)
        else:
            dst[key] = value
    return dst


def _load_yaml_file(path: Path) -> dict:
    """读一份 YAML（空文件 -> {}；顶层不是对象 -> ConfigError）。"""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError("读配置失败：%s（%s: %s）" % (path, type(exc).__name__, exc)) from exc
    data = yaml.safe_load(text)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError("配置顶层不是对象（%s）：%s" % (path, type(data).__name__))
    return data


def apply_env_overrides(cfg: dict, logger=None) -> dict:
    """端口覆盖（顺序与迁移前一致：公共配置之后、账号覆盖之前）。

    优先级：**BOT_INTERNAL_PORT**（启动器给的内部端口）> BOT_PORT（旧兼容）> 配置文件。
    启动器常驻时自己占对外端口（默认 8789），子进程只绑 BOT_INTERNAL_PORT（默认 8799），
    页面上的所有请求由启动器反代 —— 直接 `python -m app.bot` 时行为完全不变。
    """
    lg = logger or log
    raw_internal = (os.environ.get(INTERNAL_PORT_ENV) or "").strip()
    if raw_internal:
        try:
            cfg.setdefault("web", {})["port"] = int(raw_internal)
            lg.warning("端口被 BOT_INTERNAL_PORT 覆盖为 %s", raw_internal)
            return cfg
        except ValueError:
            lg.warning("BOT_INTERNAL_PORT=%s 不是合法端口，忽略", raw_internal)
    raw = (os.environ.get(PORT_ENV) or "").strip()
    if not raw:
        return cfg
    try:
        cfg.setdefault("web", {})["port"] = int(raw)
        lg.warning("端口被 BOT_PORT 覆盖为 %s", raw)
    except ValueError:
        lg.warning("BOT_PORT=%s 不是合法端口，忽略", raw)
    return cfg


def config_candidates(account_id, *, registry_path=None, logger=None) -> list:

    acct = str(account_id or "").strip()
    if not acct:
        return []
    lg = logger or log
    names = []

    def _add(name):
        name = str(name or "").strip()
        if name and name not in names and _aliases.is_safe_alias(name):
            names.append(name)

    try:
        canonical = _aliases.resolve_id(acct, registry_path=registry_path)
    except Exception as exc:                                 # noqa: BLE001 - 映射是可选的
        lg.debug("解析账号 id 失败（按原样继续）：%s: %s", type(exc).__name__, exc)
        canonical = acct
    _add(canonical)
    _add(acct)
    try:
        alias = _aliases.alias_for(canonical or acct, registry_path=registry_path)
    except Exception as exc:                                 # noqa: BLE001
        lg.debug("解析账号别名失败（按公共配置继续）：%s: %s", type(exc).__name__, exc)
        alias = ""
    _add(alias)
    return names


def resolve_account_config(account_id, *, base_dir, registry_path=None, logger=None):

    acct = str(account_id or "").strip()
    base = Path(base_dir)
    if not acct:
        return None, ""
    lg = logger or log
    names = config_candidates(acct, registry_path=registry_path, logger=lg)
    for idx, name in enumerate(names):
        path = base / (ACCOUNT_TEMPLATE % name)
        if not path.is_file():
            continue
        if idx > 0 and name != acct:
            lg.warning("账号 id=%s 按 alias 映射到 %s", acct, path.name)
        return path, name
    return None, acct


def load_config_with_meta(account_id="", *, base_dir=None, registry_path=None,
                          logger=None) -> dict:

    lg = logger or log
    base = Path(base_dir) if base_dir is not None else default_base_dir()
    base_path = base / BASE_NAME
    cfg = _load_yaml_file(base_path)
    apply_env_overrides(cfg, lg)

    acct = str(account_id or "").strip()
    overlay_path = None
    overlay_data = {}
    alias = ""
    merged = False
    if acct:
        overlay_path, alias = resolve_account_config(
            acct, base_dir=base, registry_path=registry_path, logger=lg)
        if overlay_path is not None:
            overlay_data = _load_yaml_file(overlay_path)
            deep_merge(cfg, overlay_data)
            merged = True
            lg.warning("已应用账号覆盖: %s", Path(overlay_path).name)
        else:
            lg.warning("BOT_ACCOUNT=%s 但找不到 %s（按公共配置继续）",
                       acct, ACCOUNT_TEMPLATE % acct)
    # 2026-10-17（群列表串号修复）：把「这份配置属于哪个账号」挂成 dict 子类属性
    # （不写进 dict 内容 —— JSON/dump/相等判断与迁移前逐字节一致）。
    # groups_source：群列表来自账号覆盖（config.<alias>.yaml 写了 bot.groups）还是全局 config.yaml。
    bot_overlay = overlay_data.get("bot") if isinstance(overlay_data, dict) else None
    groups_source = ("config" if (isinstance(bot_overlay, dict)
                                  and isinstance(bot_overlay.get("groups"), (list, tuple))
                                  and bot_overlay.get("groups")) else "global")
    cfg = _mark_config(
        cfg, account_id=acct, base_dir=str(base),
        overlay_path=str(overlay_path) if overlay_path else "",
        registry_path=str(registry_path) if registry_path else "",
        groups_source=groups_source)
    return {
        "cfg": cfg,
        "account_id": acct,
        "alias": alias or acct,
        "base_path": str(base_path),
        "overlay_path": str(overlay_path) if overlay_path else "",
        "merged": merged,
    }


def load_config(account_id="", *, base_dir=None, registry_path=None, logger=None) -> dict:
    """`account_id` 的完整配置（公共 + 端口覆盖 + 账号深合并）。默认 = 只读 config.yaml。"""
    return load_config_with_meta(
        account_id, base_dir=base_dir, registry_path=registry_path, logger=logger)["cfg"]


__all__ = [
    "ACCOUNT_TEMPLATE", "BASE_NAME", "ConfigError", "PORT_ENV", "INTERNAL_PORT_ENV",
    "apply_env_overrides", "config_candidates", "deep_merge", "default_base_dir",
    "load_config", "load_config_with_meta", "resolve_account_config",
]
