# -*- coding: utf-8 -*-

import os
from pathlib import Path
from typing import Optional

from accounts.paths import resolve

#: v2 项目根（本文件在 app/ 下）——账号注册表 data/accounts.json 在 v2，不在旧项目里
V2_ROOT = Path(__file__).resolve().parents[1]

#: 迁移前（= 无账号时）各 kind 的公共路径（相对 base_dir）—— 与改造前逐字节一致
DEFAULT_REL = {
    "persona": "data/persona.md",
    "ai_settings": "data/ai_settings.json",
    "stickers": "stickers",
    "logs": "logs",
    "data_dir": "data/accounts",
    "avatar": "data/avatar.png",
}


def _canonical_id(value) -> str:
    """账号标识 -> 规范 id（wxid）：BOT_ACCOUNT 里的旧短名（brother/new）也归一。

    解析集中在 accounts.aliases.resolve_id；读不到映射时原样返回（测试/无注册表环境
    行为不变）。绝不抛 —— 路径解析不能因为注册表坏了把页面拖垮。
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        from accounts.aliases import resolve_id
        return resolve_id(raw) or raw
    except Exception:                                        # noqa: BLE001 - 见 docstring
        return raw


def current_account_id() -> str:

    return _canonical_id(os.environ.get("BOT_ACCOUNT"))


def registry_path() -> Path:
    """账号注册表路径（v2 自己的 data/accounts.json）。"""
    return V2_ROOT / "data" / "accounts.json"


def sticker_legacy_fallback(cfg, acct_id=None) -> bool:
    """表情库迁移期继承开关（accounts.sticker_legacy_fallback，默认 False）。

    唯一实现放在 accounts.sticker_library（纯函数，不依赖 app 层）；
    这里只是给 bot / runtime / webapp 一个共同的读取入口。

    acct_id：要判断的账号；None -> 当前进程 BOT_ACCOUNT（兼容旧调用），
    空字符串 -> 无账号（只有全量 true / default 生效）。
    配置支持 bool / 按账号 list / 按账号 dict（见 sticker_library）。
    """
    from accounts import sticker_library
    acct = current_account_id() if acct_id is None else _canonical_id(acct_id)
    return sticker_library.legacy_fallback_for_account(cfg, acct)


def resolve_path(kind: str, base_dir=None, acct_id: Optional[str] = None,
                 legacy_fallback=None) -> dict:
    """解析某个 kind 的实际路径，返回 {"path": Path, "legacy": bool}。

    kind 见 accounts.paths.KINDS；base_dir 默认 v2 根（旧数据时传旧项目根，见调用点）。
    无账号（acct_id 为空）时返回迁移前的公共路径，legacy 记 True（表示"不是按号文件"）。

    ⚠️ stickers 特例（2026-10-17 语义调整）：有账号时统一走
    accounts.sticker_library.resolve —— 默认**只创建空库**（不复制共享库）；
    共享库内容要用户显式点「从共享库导入」。无账号 -> 仍是旧公共 stickers/，
    逐字节不变、不复制、不建目录。

    legacy_fallback：只有 kind=stickers 有意义。None -> 默认 False（不回退旧项目）；
    True -> 迁移期旧读取顺序（旧按号目录 / 共享目录）；由调用方从 cfg 读出来传进来。
    """
    base = Path(base_dir) if base_dir else V2_ROOT
    acct = current_account_id() if acct_id is None else _canonical_id(acct_id)
    if not acct:
        if kind not in DEFAULT_REL:
            raise ValueError("未知路径类型: %s（无账号时没有公共默认）" % (kind,))
        return {"path": base / DEFAULT_REL[kind], "legacy": True}
    if kind == "stickers":
        # 真按号（私有层）优先；首次访问建空库；是否回退旧项目由开关决定。
        from accounts import sticker_library
        info = sticker_library.resolve(acct, base_dir=base,
                                       legacy_fallback=legacy_fallback)
        return {"path": Path(info["path"]), "legacy": bool(info["legacy"])}
    # 按号文件优先；不存在时 resolve 自己回落公共文件（legacy=True）。
    return resolve(acct, kind, base_dir=base)


def read_path(kind: str, base_dir=None, acct_id: Optional[str] = None,
              legacy_fallback=None) -> Path:
    """只要路径时的便捷版（读/写都由调用方自己决定，本函数不建文件）。"""
    return Path(resolve_path(kind, base_dir=base_dir, acct_id=acct_id,
                             legacy_fallback=legacy_fallback)["path"])
