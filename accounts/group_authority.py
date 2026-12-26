# -*- coding: utf-8 -*-

from __future__ import annotations

from pathlib import Path

from . import aliases as _aliases


#: 群条目的字段（对外只暴露这三个；label 是配置别名/回退，展示名由 webapp 的 resolver 再取）
GROUP_FIELDS = ("id", "label", "sandbox")


class LoadedConfig(dict):
    """配置 dict + 来源元数据（元数据**不进 dict 内容**，不影响 JSON / 相等判断）。

    为什么用 dict 子类而不是往 cfg 里塞 "_account_id" 键：cfg 与手写 yaml 深合并结果
    必须逐键相等（app/tests_config_layer.py 有回归），多一个键就会把它打红。
    属性丢了（被 dict(cfg) / JSON 往返）只会退化成「没有账号 -> 回落全局」，不会报错。
    """

    def __init__(self, *args, account_id="", base_dir="", overlay_path="",
                 registry_path="", groups_source=""):
        super().__init__(*args)
        self.account_id = _clean(account_id)
        self.base_dir = _clean(base_dir)
        self.overlay_path = _clean(overlay_path)
        self.registry_path = _clean(registry_path)
        #: "accounts" / "config" / "global" —— 群列表最终来自哪一级（排障用）
        self.groups_source = _clean(groups_source)


def mark_config(cfg, *, account_id="", base_dir="", overlay_path="",
                registry_path="", groups_source=""):
    """给 load_config 的返回值挂来源属性（非 dict -> 原样返回，绝不抛）。"""
    if not isinstance(cfg, dict):
        return cfg
    if not isinstance(cfg, LoadedConfig):
        cfg = LoadedConfig(cfg)
    cfg.account_id = _clean(account_id)
    cfg.base_dir = _clean(base_dir)
    cfg.overlay_path = _clean(overlay_path)
    cfg.registry_path = _clean(registry_path)
    cfg.groups_source = _clean(groups_source)
    return cfg


def _clean(value) -> str:
    return str(value if value is not None else "").strip()


def _cfg_get(cfg, *keys, default=None):
    """cfg 的嵌套取值（任何一层缺失 -> default；与 admin/webapp.py::_cfg_get 同口径）。"""
    cur = cfg if isinstance(cfg, dict) else {}
    for key in keys:
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur.get(key)
    return default if cur is None else cur


def _add_group(out: list, gid, label="", sandbox=False) -> None:
    """去重保序地加一个群（空 id 丢掉；dict / 字符串两种配置写法都认）。"""
    gid = _clean(gid)
    if not gid or any(g["id"] == gid for g in out):
        return
    out.append({"id": gid, "label": _clean(label), "sandbox": bool(sandbox)})


def normalize_groups(raw) -> list:
    """把配置/accounts.json 的群列表规整成 [{id,label,sandbox}]。

    兼容两种写法：`[{id,label,sandbox}, ...]` 与 `["gid", ...]`；坏条目直接丢。
    """
    out: list = []
    if isinstance(raw, (list, tuple, set)):
        for item in raw:
            if isinstance(item, dict):
                _add_group(out, item.get("id") or item.get("group_id"),
                           item.get("label"), item.get("sandbox", False))
            else:
                _add_group(out, item)
    return out


def legacy_groups(cfg) -> list:
    """迁移前 `_bot_groups` 的群来源（**没有账号上下文时原样保留**）。

    = bot.groups（或旧的 bot.group_id）+ web.group_ids；空 id / 重复 id 丢掉。
    """
    out: list = []
    raw = _cfg_get(cfg, "bot", "groups", default=None)
    for g in normalize_groups(raw):
        _add_group(out, g["id"], g["label"], g["sandbox"])
    if not out:                                   # 兼容旧的单群写法
        _add_group(out, _cfg_get(cfg, "bot", "group_id", default=""))
    for item in _cfg_get(cfg, "web", "group_ids", default=[]) or []:
        if isinstance(item, dict):
            _add_group(out, item.get("id") or item.get("group_id"),
                       item.get("label"), item.get("sandbox", False))
        else:
            _add_group(out, item)
    return out


def registry_path(cfg=None, explicit=None) -> Path:
    """accounts.json 位置：显式参数 > cfg.accounts.registry_path > 账号路径默认值。"""
    raw = _clean(explicit)
    if not raw and isinstance(cfg, dict):
        raw = _clean(_cfg_get(cfg, "accounts", "registry_path", default=""))
    if not raw:
        raw = _clean(getattr(cfg, "registry_path", "")) if cfg is not None else ""
    if raw:
        return Path(raw)
    return _aliases.registry_path()


def load_account(account_id, *, registry_path=None) -> dict | None:

    acct = _clean(account_id)
    if not acct:
        return None
    try:
        accounts = _aliases.load_accounts(registry_path)
    except Exception:                                        # noqa: BLE001 - 映射可选，绝不拖挂页面
        return None
    raw = accounts.get(acct)
    if isinstance(raw, dict):
        return raw
    for item in accounts.values():
        item = item if isinstance(item, dict) else {}
        subject = _clean(item.get("subject_id"))
        if subject and (acct == subject or acct.startswith(subject + "_")):
            return item
    for acct_id, item in accounts.items():
        item = item if isinstance(item, dict) else {}
        alias = _clean(item.get("alias")) or _clean(acct_id)
        if alias == acct:
            return item
    return None


def _view(account_id: str, groups: list, source: str, scoped: bool) -> dict:
    groups = [dict(g) for g in (groups or [])]
    return {"account_id": _clean(account_id), "scoped": bool(scoped),
            "source": _clean(source) or "global", "groups": groups,
            "ids": [g["id"] for g in groups]}


def resolve(cfg, account_id=None) -> dict:
    """当前账号的群列表（唯一权威）。**不抛**：任何异常由调用方兜底成旧行为。

    没有账号上下文 -> scoped=False + 旧行为（全局 bot.groups / group_id + web.group_ids）。
    账号在 accounts.json 里有 groups -> 用它们（最高优先级）。
    否则 -> 用 cfg 里的 bot.groups（已含 config.<alias>.yaml 深合并；再没有就是全局）。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    acct = _clean(account_id if account_id is not None else getattr(cfg, "account_id", ""))
    if not acct:
        return _view("", legacy_groups(cfg), "global", False)

    row = load_account(acct, registry_path=registry_path(cfg))
    if isinstance(row, dict):
        own = normalize_groups(row.get("groups"))
        if own:

            cfg_groups = {g["id"]: g for g in legacy_groups(cfg)}
            for g in own:
                ref = cfg_groups.get(g["id"])
                if ref and not g["label"]:
                    g["label"] = ref["label"]
            return _view(acct, own, "accounts", True)

    # 账号存在但没登记群 / 注册表里找不到：用这份账号配置的群（overlay 优先，其次全局）
    groups = normalize_groups(_cfg_get(cfg, "bot", "groups", default=None))
    if not groups:
        groups = legacy_groups(cfg)
    source = _clean(getattr(cfg, "groups_source", "")) or "global"
    return _view(acct, groups, source, True)


__all__ = [
    "GROUP_FIELDS", "LoadedConfig", "legacy_groups", "load_account", "mark_config",
    "normalize_groups", "registry_path", "resolve",
]
