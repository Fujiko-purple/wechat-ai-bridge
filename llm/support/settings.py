# -*- coding: utf-8 -*-
"""模块级模型设置读取 + 当前账号上下文（依赖表 #13）。

2026-10-19 从 llm/brain.py 整块抽出（第二阶段重构；行为逐字不变）：
  · 这些函数是**模块级**的（member_digest / web_tools / admin 拿不到 Brain 实例时也调用）；
  · 当前账号上下文 _ACTIVE_ACCOUNT 必须**单源**：只住在本模块，brain.py 只 re-export；
  · brain.py 里保留同名 import，外部 llm.brain.read_ai_settings / set_active_account 路径不变。
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

from legacy_paths import DATA_DIR
# 🔴 多账号（第 3 步）：模型设置的读取路径统一走 accounts.paths.resolve("ai_settings")。
#    以前这里和 admin/webapp.py::_ai_settings_path 各拼一遍路径 —— 两个读者两个源，
#    切号时必然「面板显示 A 号模型、机器人用 B 号模型」。
from app import account_paths as _account_paths

log = logging.getLogger("brain.settings")


def _brain_attr(name, default):
    """读 brain 模块上的同名属性（若存在）—— 兼容既有测试/调用方对 brain.DATA_DIR 的 monkeypatch。

    这些函数原来住在 brain.py 里，测试通过改 brain.DATA_DIR 指到临时目录；
    抽出来后必须保持同样的 monkeypatch 语义（2026-10-19 测试适配）。
    brain 未加载（独立单测）时用本模块自己的默认值。
    """
    mod = sys.modules.get("llm.brain")
    if mod is not None:
        val = getattr(mod, name, None)
        if val is not None:
            return val
    return default

#: 依赖表 #13：模块级 read_ai_settings() 的「当前账号」上下文。
#  由 AccountRuntime.reload_brain()/attach 写入（见 app/account_runtime.py）。
#  **默认空** = 不设账号 -> read_ai_settings 完全走迁移前的 process 环境路径，
#  行为逐字节不变；只有显式切号/按号启动才会绑。
_ACTIVE_ACCOUNT = {"account_id": "", "base_dir": "", "settings_path": ""}


def set_active_account(account_id="", *, base_dir=None, settings_path=None) -> dict:
    """绑定模块级设置读取的**当前账号**（依赖表 #13；AccountRuntime 调用）。

    · account_id 空 = 解绑（默认启动/无账号：read_ai_settings 完全按迁移前的进程环境解析）；
    · base_dir = 账号路径的解析根（生产 = 旧项目根）；
    · settings_path = 该号已解析的旧读路径（AccountRuntime / Brain 算好传进来，避免再猜）。
    返回绑定后的快照（纯读；不打日志、不写盘）。
    """
    _ACTIVE_ACCOUNT["account_id"] = str(account_id or "").strip()
    _ACTIVE_ACCOUNT["base_dir"] = str(base_dir or "")
    _ACTIVE_ACCOUNT["settings_path"] = str(settings_path or "")
    return dict(_ACTIVE_ACCOUNT)


def active_account_id() -> str:

    return _ACTIVE_ACCOUNT["account_id"]


def _settings_path_for(account_id="", base_dir=None) -> Path:
    """按号设置文件路径：账号 -> accounts.paths.resolve；无账号 -> 迁移前公共路径。"""
    base = Path(base_dir) if base_dir else Path(_brain_attr("DATA_DIR", DATA_DIR)).parent
    paths = _brain_attr("_account_paths", _account_paths)
    acct = str(account_id or "").strip()
    if acct:
        return Path(paths.read_path("ai_settings", base_dir=base, acct_id=acct))
    # 无账号：**不传 acct_id**，让统一入口继续认 BOT_ACCOUNT（迁移前行为逐字节不变）
    return Path(paths.read_path("ai_settings", base_dir=base))


def ai_settings_path(account_id=None, *, base_dir=None) -> Path:
    """按账号解析设置文件路径（依赖表 #13；Brain / webapp / 模块级共用）。

    account_id=None -> 用模块级当前账号（没绑 = 迁移前路径）；
    account_id=""   -> 显式无账号（迁移前路径）；
    显式给了 account_id 就只用它，不读上下文。
    """
    if account_id is not None:
        return _settings_path_for(account_id, base_dir)
    acct = _ACTIVE_ACCOUNT["account_id"]
    if not acct:
        return _settings_path_for("", base_dir)
    cached = _ACTIVE_ACCOUNT.get("settings_path")
    if cached and not base_dir:
        return Path(cached)
    base = base_dir or _ACTIVE_ACCOUNT.get("base_dir") or None
    return _settings_path_for(acct, base)


def _read_settings_json(path) -> dict:
    """读任意 ai_settings JSON：不存在 / 坏了 -> {}（**绝不抛**，与旧 read_ai_settings 一致）。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:                                     # noqa: BLE001
        return {}


def _merge_account_settings(account_id: str, base_dir, data: dict) -> dict:
    """把账号私有 override / 共享模型池合并进「旧读法」的结果（依赖表 #13）。

    优先级（与 accounts.private.resolve_ai_settings 的结论一致，但**不覆盖旧行为**）：
      旧按号文件 data/ai_settings.<id>.json（没有则 data/ai_settings.json）  = 底稿
      + 全局共享池 data/shared/ai_settings.json 里**显式配过**的键
      + 账号 override 里**显式配过**的键（最高）
    内置默认（builtin 来源）**不覆盖**底稿 —— 否则「网页没动过 -> 行为不变」就破了。
    全局层若是 legacy 回落（就是底稿那份），不重复覆盖（按号文件比公共文件更具体）。
    失败一律返回底稿（只读兜底，绝不抛）。
    """
    try:
        from accounts.private import resolve_ai_settings as _resolve
        merged = _resolve(account_id, base_dir=base_dir)
    except Exception:                                     # noqa: BLE001 - 坏文件/坏 id 不拖垮对话
        return data
    if not isinstance(merged, dict):
        return data
    meta = merged.get("_resolve")
    meta = meta if isinstance(meta, dict) else {}
    sources = meta.get("sources") if isinstance(meta.get("sources"), dict) else {}
    global_info = meta.get("global") if isinstance(meta.get("global"), dict) else {}
    global_source = str(global_info.get("source") or "")
    out = dict(data or {})
    for key, value in merged.items():
        if str(key).startswith("_"):
            continue
        source = sources.get(key)
        if source == "override":
            out[key] = value
        elif source == "global" and global_source == "shared":
            out[key] = value
    return out


def read_ai_settings(path=None, *, account_id=None, base_dir=None) -> dict:
    """读模型设置（不存在 / 坏了 -> {}，绝不抛）。模块级，供本模块 + member_digest 用。

    路径（依赖表 #13）：
      · 显式 path：读它；
      · 没给 path：按账号解析（显式 account_id > 模块级当前账号 > BOT_ACCOUNT 环境），
        没有账号时仍走迁移前的 data/ai_settings.json —— 默认启动行为逐字节不变。
    账号模式会再用 accounts.private.resolve_ai_settings 合并（override > 共享池），
    只覆盖**显式配过**的键，所以「没配置 -> 与旧读法完全一样」。
    """
    acct = (str(account_id or "").strip()
            if account_id is not None
            else ("" if path else _ACTIVE_ACCOUNT["account_id"]))
    base = Path(base_dir) if base_dir else None
    if base is None and acct:
        base = (Path(_ACTIVE_ACCOUNT["base_dir"]) if _ACTIVE_ACCOUNT["base_dir"]
                else Path(_brain_attr("DATA_DIR", DATA_DIR)).parent)
    p = Path(path) if path else ai_settings_path(
        (acct if account_id is not None else ("" if path else None)), base_dir=base)
    data = _read_settings_json(p)
    if acct:
        data = _merge_account_settings(acct, base, data)
    return data
