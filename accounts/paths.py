# -*- coding: utf-8 -*-

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------- 根与守卫
#: v2 项目根（本文件在 accounts/ 下）。
V2_ROOT = Path(__file__).resolve().parents[1]

#: 写根环境变量（绝对路径；相对路径按 v2 根解析）。默认 `<v2>/data`。
DATA_ROOT_ENV = "WXBOT_DATA_ROOT"
#: 旧项目根环境变量（只读；与 legacy_paths.LEGACY_ROOT 同源）。
LEGACY_ROOT_ENV = "WXBOT_LEGACY_ROOT"

#: data root 的默认目录名（v2 自己的数据层）。
DATA_DIRNAME = "data"


ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_@.-]{1,128}$")


class AssetError(RuntimeError):
    pass


def _resolved(path) -> Path:
    """把路径解析成绝对/规范化形式（不要求存在）。"""
    try:
        return Path(path).resolve()
    except OSError:                                             # pragma: no cover - 极端路径
        return Path(os.path.abspath(str(path)))


def is_within(root, path) -> bool:
    """path 是否等于/位于 root 之下（大小写按平台语义，Windows 下不敏感）。"""
    rp, rr = _resolved(path), _resolved(root)
    return rp == rr or rr in rp.parents


def legacy_root() -> Path:
    """旧项目根（只读）：`WXBOT_LEGACY_ROOT` > 同级 `../wechat-ai-bot`。"""
    raw = (os.environ.get(LEGACY_ROOT_ENV) or "").strip()
    if raw:
        p = Path(raw).expanduser()
        return _resolved(p if p.is_absolute() else V2_ROOT / p)
    return _resolved(V2_ROOT.parent / "wechat-ai-bot")


def data_root() -> Path:
    """写根（v2 自己的数据层）：`WXBOT_DATA_ROOT` > `<v2>/data`。

    **写路径只允许从这里派生**。显式写根也不能位于旧项目下（fail-closed）。
    """
    raw = (os.environ.get(DATA_ROOT_ENV) or "").strip()
    if raw:
        p = Path(raw).expanduser()
        p = p if p.is_absolute() else V2_ROOT / p
    else:
        p = V2_ROOT / DATA_DIRNAME
    p = _resolved(p)
    old = legacy_root()
    if is_within(old, p):
        raise AssetError("写根不能位于旧项目下（旧项目只读）: %s（旧项目根 %s）" % (p, old))
    return p


def accounts_root() -> Path:
    """账号私有层根目录：`<data root>/accounts`（阶段 3 唯一的写目录根）。"""
    return data_root() / "accounts"


def accounts_registry_path() -> Path:
    """账号注册表：`<data root>/accounts.json`（与私有目录同根）。"""
    return data_root() / "accounts.json"


def _looks_like_legacy_ai_settings(p: Path) -> bool:
    """是否 legacy 全局模型文件（`<任意根>/data/ai_settings.json`，只读）。"""
    return p.name == "ai_settings.json" and p.parent.name == "data"


def assert_writable(path, *, explicit: bool = False, root=None) -> Path:
    """写路径守卫（阶段 3 审计 P1/R2）：不在允许根下 -> `AssetError: 写路径越界`。

    · 默认（explicit=False）：必须落在 data root 内；
    · `explicit=True`：调用方**显式指定**了目标文件（`--global-path` / 环境变量），允许在
      data root 之外，但**仍然拒绝**旧项目根与 legacy `data/ai_settings.json`（只读铁律）；
    · 旧项目根内的任何路径一律拒绝。
    """
    p = Path(path)
    rp = _resolved(p)
    old = legacy_root()
    if is_within(old, rp):
        raise AssetError("写路径越界：旧项目只读，拒绝写 %s（旧项目根 %s）" % (p, old))
    if _looks_like_legacy_ai_settings(rp):
        raise AssetError("写路径越界：%s 是 legacy 只读文件（data/ai_settings.json），拒绝写" % p)
    allowed = _resolved(root) if root is not None else data_root()
    if is_within(allowed, rp):
        return p
    if explicit:
        return p
    raise AssetError("写路径越界: %s（允许根: %s）" % (p, allowed))


# ---------------------------------------------------------------- 旧按号路径
BASE_KINDS = ("persona", "stickers", "ai_settings", "logs", "data_dir", "avatar")

#: 旧按号路径模板（相对 legacy 读根 = `base_dir`）。
LEGACY_TPL = {
    "persona": "data/persona.{id}.md",
    "stickers": "data/stickers/{id}",
    "ai_settings": "data/ai_settings.{id}.json",
    "logs": "logs/{id}",
    "data_dir": "data/accounts/{id}",
    "avatar": "data/avatar.{id}.png",
}

#: 迁移期回落（旧公共文件，相对 legacy 读根）。
FALLBACK = {
    "persona": "data/persona.md",
    "stickers": "stickers",
    "ai_settings": "data/ai_settings.json",
    "logs": "logs",
}

# ---------------------------------------------------------------- 账号私有层（阶段 3）
# ---------------------------------------------------------------- 统一布局（任务 A）
#: 账号私有层目录名（相对 data root）。**一账号一目录**：accounts/<id>/...
ACCOUNT_DIRNAME = "accounts"

#: **唯一**的账号目录布局表：kind -> 相对账号目录的路径。
#: ⚠️ 新增/改文件名只改这里 —— PRIVATE_TPL、AccountAssets、accounts.layout 都从它派生，
#:    绝不允许第二个地方再拼一遍 `accounts/<id>/persona.md`（「状态有两个源」的老坑）。
LAYOUT = {
    "persona": "persona.md",
    "stickers": "stickers",
    "stickers_selection": "stickers/selection.json",
    "ai_settings": "ai_settings.json",
    "ai_settings_override": "ai_settings.override.json",
    "groups": "groups.yaml",
    "memory": "memory.db",
    "avatar": "avatar.png",
    "logs": "logs",
}

#: 各 kind 的**旧文件**候选（顺序 = 读取优先级：按号 -> 公共）。
#: 没有列在这里的 kind（groups/memory/ai_settings_override）**没有** legacy 回落。
LEGACY_TEMPLATES = {
    "persona": ("data/persona.{id}.md", "data/persona.md"),
    "ai_settings": ("data/ai_settings.{id}.json", "data/ai_settings.json"),
    "stickers": ("data/stickers/{id}", "stickers"),
    "avatar": ("data/avatar.{id}.png", "data/avatar.png"),
    "logs": ("logs/{id}", "logs"),
}

#: 允许「旧公共文件」作为迁移来源的 kind（只有 persona）。
#: ai_settings 不在里面：`data/ai_settings.json` 是全局生效配置，复制进每个号 = 各自一份
#: 快照、不再跟随全局；ai_settings 的正式分层是 private override + `data/shared/ai_settings.json`。
PUBLIC_FALLBACK_KINDS = ("persona",)

#: 目录型 kind（ensure 建目录而不是父目录）
DIR_KINDS = ("stickers", "logs")

#: 迁移时要复制的 kind（表情库有自己的导入语义，不在这里搬；groups/memory 是新资产）
MIGRATABLE_KINDS = ("persona", "ai_settings", "avatar")

#: 私有层路径模板（相对 **data root**，不是项目根）。全部落在 `accounts/<id>/` 下。
#: 注意：**这些 kind 没有 FALLBACK** —— 缺文件就是缺，不借别的号。
#: 键名是历史契约（private_*），文件名从 LAYOUT 派生，不在这里重复写。
PRIVATE_KIND_LAYOUT = {
    "private_persona": "persona",
    "private_ai_override": "ai_settings_override",
    "private_stickers": "stickers",
    "private_stickers_selection": "stickers_selection",
    "private_groups": "groups",
    "private_memory": "memory",
}
PRIVATE_TPL = {
    kind: ACCOUNT_DIRNAME + "/{id}/" + LAYOUT[layout_kind]
    for kind, layout_kind in PRIVATE_KIND_LAYOUT.items()
}
PRIVATE_KINDS = tuple(PRIVATE_TPL)

#: 路径统一（任务 A）新增的统一 kind：同样落在账号目录里，**没有** legacy 回落
#: （groups.yaml / memory.db 是 v2 自己的新资产，旧项目里没有对应文件）。
LAYOUT_ONLY_KINDS = ("groups", "memory")

#: 全部可用 kind（旧按号 + 私有层 + 统一 kind）。`resolve/ensure/account_paths` 都认。
#: 注：`ai_settings_override` / `stickers_selection` 只以 `private_*` 别名对外
#: （私有层契约不变），需要布局原名时用 accounts.layout.path。
KINDS = BASE_KINDS + PRIVATE_KINDS + LAYOUT_ONLY_KINDS


def _check_name(value, label: str) -> str:

    s = str(value if value is not None else "").strip()
    if not s:
        raise ValueError("%s 不能为空" % label)
    if s in (".", "..") or "/" in s or "\\" in s or "\x00" in s:
        raise ValueError("%s 非法（不能含路径分隔符/..）: %r" % (label, value))
    return s


def check_account_id(value) -> str:

    s = str(value if value is not None else "").strip()
    if not s:
        raise ValueError("账号 id 不能为空")
    if not s.strip("."):
        # "." / ".." / "..."：Win32 会吞掉尾点或直接穿越，一律拒绝
        raise ValueError("账号 id 非法（不能只由 . 组成）: %r" % (value,))
    if not ACCOUNT_ID_RE.match(s):
        raise ValueError("账号 id 非法（只允许 A-Za-z0-9_@.-，长度 1-128）: %r" % (value,))
    return s


def is_valid_account_id(value) -> bool:

    try:
        check_account_id(value)
        return True
    except ValueError:
        return False


def canonical_account_id(value) -> str:

    raw = str(value if value is not None else "").strip()
    if not raw:
        return ""
    try:
        from .aliases import resolve_id
        return resolve_id(raw) or raw
    except Exception:                                            # noqa: BLE001 - 见 docstring
        return raw


def _legacy_paths(acct_id, base_dir=".") -> dict:
    """旧 kind 的路径（相对 legacy 读根 `base_dir`，只做词法校验，不含私有 kind）。"""
    acct = _check_name(acct_id, "账号 id")
    base = Path(base_dir)
    return {kind: base / tpl.format(id=acct) for kind, tpl in LEGACY_TPL.items()}


def account_paths(acct_id: str, base_dir=".") -> dict:
    """返回该账号的全套路径（不判断存在性）。

    · 旧 kind：相对 `base_dir`（legacy 读根）；
    · 私有 kind：相对 **data root**（写层，`base_dir` 不参与）。
    """
    acct = canonical_account_id(acct_id)
    out = dict(_legacy_paths(acct, base_dir))
    out.update(private_paths(acct))
    return out


def private_paths(acct_id: str, base_dir=None) -> dict:

    acct = check_account_id(canonical_account_id(acct_id))
    root = data_root()
    return {kind: root / PRIVATE_TPL[kind].format(id=acct) for kind in PRIVATE_KINDS}


def _assert_private_path(acct_id: str, path) -> Path:
    """私有层路径必须落在 `<data root>/accounts/<id>/` 下（阶段 3 审计 P3）。"""
    acct = check_account_id(canonical_account_id(acct_id))
    root = accounts_root() / acct
    if not is_within(root, path):
        raise AssetError("写路径越界: %s（私有层必须在 %s 下）" % (path, root))
    return Path(path)


def _layout_mod():
    """延迟 import accounts.layout（表在本文件，逻辑在 layout；避免 import 期循环）。"""
    from . import layout as mod
    return mod


def _private_path_or_asset_error(acct_id: str, kind: str) -> Path:
    try:
        return private_paths(acct_id)[kind]
    except ValueError as e:
        raise AssetError(str(e)) from e


def resolve(acct_id: str, kind: str, base_dir=".", prefer_legacy_for_read: bool = True) -> dict:
    """解析实际使用的路径。

    返回 {"path": Path, "legacy": bool, "source": str}
      legacy=True 表示：账号目录里还没有 -> 读的是旧文件（旧按号 / 旧公共，迁移期兼容）。

    私有 kind（`private_*`）：**不回落**、路径固定在 data root，非法 id 抛 `AssetError`。
    base kind（persona/stickers/ai_settings/avatar/logs）：路径统一走
    :mod:`accounts.layout`（`<data root>/accounts/<id>/...`）：
      · prefer_legacy_for_read=True（读）  -> B 优先，缺失时**只读**回落旧文件；
      · prefer_legacy_for_read=False（写） -> **永远** B，绝不写旧文件/旧项目。
    `data_dir` 例外（**不是**本次统一的 kind）：它指 access.json 所在的旧项目按号目录，
    继续按 `base_dir` 解析（默认行为逐字节不变）。
    """
    if kind not in KINDS:
        raise ValueError("未知路径类型: " + str(kind) + "（可选: " + ",".join(KINDS) + "）")
    # data_dir = 旧项目 per-account 目录（access.json），保持迁移前的 base_dir 语义，不归一
    if kind != "data_dir":
        acct_id = canonical_account_id(acct_id)
    if kind in PRIVATE_KINDS:
        p = _assert_private_path(acct_id, _private_path_or_asset_error(acct_id, kind))
        return {"path": p, "legacy": False}
    if kind == "data_dir":
        return _resolve_legacy_kind(acct_id, kind, base_dir, prefer_legacy_for_read)
    r = _layout_mod().resolve(acct_id, kind, base_dir=base_dir,
                              prefer_legacy=prefer_legacy_for_read)
    return {"path": Path(r["path"]), "legacy": bool(r["legacy"]), "source": str(r["source"])}


def _resolve_legacy_kind(acct_id: str, kind: str, base_dir, prefer_legacy: bool) -> dict:
    """「纯旧 kind」的解析（目前只有 data_dir）：与迁移前逐字节相同的回落顺序。"""
    p = _legacy_paths(acct_id, base_dir)[kind]
    if p.exists():
        return {"path": p, "legacy": False, "source": "legacy_account"}
    if prefer_legacy and kind in FALLBACK:
        fb = Path(base_dir) / FALLBACK[kind]
        if fb.exists():
            return {"path": fb, "legacy": True, "source": "legacy_public"}
    return {"path": p, "legacy": False, "source": "legacy_account"}


def _mkdir_path(p: Path) -> None:
    if p.suffix:
        p.parent.mkdir(parents=True, exist_ok=True)
    else:
        p.mkdir(parents=True, exist_ok=True)


def ensure(acct_id: str, kind: str, base_dir=".") -> Path:
    """确保按号路径存在（目录建出来 / 文件父目录建出来），返回该路径。

    私有 kind 会先过写守卫（必须在 data root / `accounts/<id>/` 下）再落盘；
    非法 id 抛 `AssetError`。
    base kind **写路径永远在账号目录**（路径统一；旧项目只读铁律由 layout 的写守卫保证）。
    """
    if kind not in KINDS:
        raise ValueError("未知路径类型: " + str(kind) + "（可选: " + ",".join(KINDS) + "）")
    # data_dir 例外同 resolve（见上）：保留旧项目按号目录语义
    if kind != "data_dir":
        acct_id = canonical_account_id(acct_id)
    if kind in PRIVATE_KINDS:
        p = _assert_private_path(acct_id, _private_path_or_asset_error(acct_id, kind))
        assert_writable(p)
        _mkdir_path(p)
        return p
    if kind == "data_dir":
        p = _legacy_paths(acct_id, base_dir)[kind]

        # explicit=True 表示「目标由调用方给的 base_dir 决定」，只挡旧项目 / legacy 文件。
        assert_writable(p, explicit=True)
        _mkdir_path(p)
        return p
    return _layout_mod().ensure(acct_id, kind, base_dir=base_dir)


# ---------------------------------------------------------------- 群级 / 公共层
def group_paths(group_id: str, base_dir=".") -> dict:
    """群级目录（设计 §3.3）。目前只落 memory.db；meta/members/knowledge 后续阶段用。

    群级数据属于 v2 自己的数据层，但本阶段不写它（只给路径）—— 路径仍按 `base_dir`
    解析，保持 memory_scope 的既有契约不变（阶段 4/5 接入时再按 data root 收口）。
    """
    gid = _check_name(group_id, "群 id")
    base = Path(base_dir) / "data" / "groups" / gid
    return {
        "dir": base,
        "memory": base / "memory.db",
        "meta": base / "meta.json",
        "members": base / "members.json",
        "knowledge": base / "knowledge",
    }


def shared_paths(base_dir=None) -> dict:
    """公共素材/共享层目录（设计 §3.3）。

    共享层是 v2 写层：路径只来自 data root（`WXBOT_DATA_ROOT` 可覆盖），`base_dir` 仅为
    兼容旧调用保留、不参与。
    """
    base = data_root() / "shared"
    return {
        "dir": base,
        "ai_settings": base / "ai_settings.json",
        "memory": base / "memory.db",
        "persona_templates": base / "templates" / "persona",
        "assets": base / "assets",
        "pool": base / "pool.db",
    }


def legacy_public_paths(base_dir=".") -> dict:
    """迁移前的公共文件（只读兜底）。键与 FALLBACK 一致：persona/stickers/ai_settings/logs。"""
    base = Path(base_dir)
    return {kind: base / rel for kind, rel in FALLBACK.items()}
