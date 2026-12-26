# -*- coding: utf-8 -*-

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Iterable

from .paths import (
    ACCOUNT_DIRNAME, DIR_KINDS, LAYOUT, LEGACY_TEMPLATES, MIGRATABLE_KINDS,
    PUBLIC_FALLBACK_KINDS,
)

#: 全部 kind（= LAYOUT 的键）
ALL_KINDS: tuple[str, ...] = tuple(LAYOUT)


def _roots():
    """(data root, legacy root) —— 延迟 import，避免与 accounts.paths 循环。"""
    from .paths import data_root, legacy_root
    return data_root(), legacy_root()


def _check_private_id(account_id) -> str:

    from .paths import canonical_account_id, check_account_id
    return check_account_id(canonical_account_id(account_id))


def _check_lexical_id(account_id) -> str:
    """旧路径的词法校验（宽松，保持迁移前契约；同样先归一到规范 id）。"""
    from .paths import _check_name, canonical_account_id
    return _check_name(canonical_account_id(account_id), "账号 id")


def account_dir(account_id, *, root=None) -> Path:
    """账号目录：`<data root>/accounts/<id>`（不存在也返回路径，不建目录）。"""
    acct = _check_private_id(account_id)
    base = Path(root) if root is not None else _roots()[0]
    return Path(base) / ACCOUNT_DIRNAME / acct


def rel_path(kind: str) -> str:
    """kind 的相对路径（POSIX 字符串）。"""
    if kind not in LAYOUT:
        raise ValueError("未知布局类型: %s（可选: %s）" % (kind, ",".join(ALL_KINDS)))
    return LAYOUT[kind]


def path(account_id, kind: str, *, root=None) -> Path:
    """该账号某个 kind 的**唯一**路径（不判断存在性、不建目录）。"""
    base = account_dir(account_id, root=root)
    rel = rel_path(kind)
    return base / rel if rel else base


def paths(account_id, *, root=None) -> dict:
    """该账号全部 kind 的路径（键 = LAYOUT 的 kind；账号目录本身用 account_dir）。"""
    base = account_dir(account_id, root=root)
    return {kind: base / rel for kind, rel in LAYOUT.items()}


def legacy_candidates(account_id, kind: str, base_dir=".") -> list:
    """旧路径候选（只读回落用）：[(Path, source), ...]，按读取优先级排列。

    source: `legacy_account`（按号旧文件）/ `legacy_public`（旧公共文件）。
    词法非法（空 / 带分隔符）抛 ValueError —— 与迁移前一致。
    """
    if kind not in LEGACY_TEMPLATES:
        return []
    acct = _check_lexical_id(account_id)
    base = Path(base_dir)
    out = []
    for tpl in LEGACY_TEMPLATES[kind]:
        has_id = "{id}" in tpl
        out.append((base / tpl.format(id=acct),
                    "legacy_account" if has_id else "legacy_public"))
    return out


def _exists(p: Path) -> bool:
    try:
        return p.exists()
    except OSError:                                              # pragma: no cover - 极端路径
        return False


def resolve(account_id, kind: str, *, base_dir=".", prefer_legacy: bool = True,
            root=None) -> dict:

    if kind not in LAYOUT and kind not in LEGACY_TEMPLATES:
        raise ValueError("未知路径类型: %s（可选: %s）" % (kind, ",".join(ALL_KINDS)))

    private = None
    invalid_reason = None
    try:
        private = path(account_id, kind, root=root)
    except ValueError as exc:
        invalid_reason = exc

    candidates = []
    if prefer_legacy:
        try:
            candidates = legacy_candidates(account_id, kind, base_dir)
        except ValueError:
            candidates = []

    if private is None:
        # 严格 id 不合法：沿用旧词法语义（旧 kind 以前允许中文/空格）
        for cand, source in candidates:
            if _exists(cand):
                return {"path": cand, "legacy": True, "source": source, "exists": True}
        raise ValueError(str(invalid_reason))

    if not prefer_legacy:
        return {"path": private, "legacy": False, "source": "default",
                "exists": _exists(private)}

    if _exists(private):
        return {"path": private, "legacy": False, "source": "private", "exists": True}

    for cand, source in candidates:
        if _exists(cand):
            return {"path": cand, "legacy": True, "source": source, "exists": True}

    return {"path": private, "legacy": False, "source": "default", "exists": False}


def ensure(account_id, kind: str, *, base_dir=".", root=None) -> Path:
    """确保该 kind 的**写路径**存在（目录建目录 / 文件建父目录），返回 B 路径。"""
    from .paths import assert_writable
    target = path(account_id, kind, root=root)
    assert_writable(target)
    if kind in DIR_KINDS:
        target.mkdir(parents=True, exist_ok=True)
    elif target.suffix:
        target.parent.mkdir(parents=True, exist_ok=True)
    else:                                                        # pragma: no cover - 无后缀文件不存在
        target.parent.mkdir(parents=True, exist_ok=True)
    return target


# ====================================================================== 迁移
def _file_size(p: Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return -1


def migrate_account(account_id, *, base_dir=".", root=None, overwrite: bool = False,
                    kinds: Iterable[str] = MIGRATABLE_KINDS,
                    allow_public: bool = True, dry_run: bool = False) -> dict:
    """把旧文件**复制**到 B 层（幂等；旧文件保留不删）。

    · 目标已存在且 overwrite=False -> 记在 kept（内容一个字节都不动）；
    · allow_public=False 时只认旧按号文件（不把别人的公共文件搬成这个号的）；
    · 复制保留 mtime（shutil.copy2），失败记进 errors 不抛（迁移不该中断其它资产）。
    """
    acct = _check_private_id(account_id)
    target_root = Path(root) if root is not None else _roots()[0]
    out = {"account_id": acct, "migrated": [], "kept": [], "missing": [],
           "errors": [], "dry_run": bool(dry_run)}
    for kind in kinds:
        if kind not in LAYOUT:
            out["errors"].append({"kind": kind, "error": "未知布局类型"})
            continue
        target = path(acct, kind, root=target_root)
        if _exists(target) and not overwrite:
            out["kept"].append({"kind": kind, "target": str(target),
                                "bytes": _file_size(target)})
            continue
        source = None
        try:
            candidates = legacy_candidates(acct, kind, base_dir)
        except ValueError as exc:
            out["errors"].append({"kind": kind, "error": str(exc)})
            continue
        for cand, src in candidates:
            if src == "legacy_public" and (not allow_public or kind not in PUBLIC_FALLBACK_KINDS):
                continue
            if _exists(cand) and cand.is_file():
                source = (cand, src)
                break
        if source is None:
            out["missing"].append({"kind": kind, "target": str(target)})
            continue
        cand, src = source
        row = {"kind": kind, "source": str(cand), "source_kind": src,
               "target": str(target), "bytes": _file_size(cand)}
        if dry_run:
            out["migrated"].append(row)
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(cand), str(target))
            out["migrated"].append(row)
        except OSError as exc:
            out["errors"].append({"kind": kind, "source": str(cand),
                                  "target": str(target), "error": str(exc)})
    return out


def migrate(account_ids=None, *, base_dir=".", root=None, overwrite: bool = False,
            allow_public: bool = True, dry_run: bool = False) -> dict:
    """批量迁移（账号列表缺省 = 注册表 + 已有账号目录，见 accounts.private.account_ids）。"""
    ids = list(account_ids or [])
    if not ids:
        try:
            from .private import account_ids as _ids
            ids = _ids()
        except Exception:                                        # noqa: BLE001 - 枚举失败也要能跑
            ids = []
    out = {"accounts": [], "dry_run": bool(dry_run)}
    for acct in ids:
        out["accounts"].append(migrate_account(
            acct, base_dir=base_dir, root=root, overwrite=overwrite,
            allow_public=allow_public, dry_run=dry_run))
    return out


# ====================================================================== CLI
def _build_parser():
    import argparse
    ap = argparse.ArgumentParser(
        prog="python -m accounts.layout",
        description="账号目录布局：查看 / 迁移（data/accounts/<id>/ 下的私有文件）")
    ap.add_argument("accounts", nargs="*", help="要处理的账号 id（缺省 = 全部）")
    ap.add_argument("--base-dir", default="", help="legacy 只读根（缺省 = WXBOT_LEGACY_ROOT / ../wechat-ai-bot）")
    ap.add_argument("--data-root", default="", help="写根（缺省 = WXBOT_DATA_ROOT / <v2>/data）")
    ap.add_argument("--status", action="store_true", help="只打印每个 kind 的当前解析结果")
    ap.add_argument("--migrate", action="store_true", help="把旧文件复制到账号目录（幂等）")
    ap.add_argument("--overwrite", action="store_true", help="目标已存在也覆盖（慎用）")
    ap.add_argument("--no-public", action="store_true", help="不把旧公共文件当成来源")
    ap.add_argument("--dry-run", action="store_true", help="只报告，不写盘")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    return ap


def _status_rows(account_ids, base_dir, root) -> list:
    rows = []
    for acct in account_ids:
        item = {"account_id": acct}
        try:
            item["dir"] = str(account_dir(acct, root=root))
        except ValueError as exc:
            item["error"] = str(exc)
            rows.append(item)
            continue
        item["kinds"] = {}
        for kind in ALL_KINDS:
            r = resolve(acct, kind, base_dir=base_dir, root=root)
            item["kinds"][kind] = {"path": str(r["path"]), "legacy": r["legacy"],
                                   "source": r["source"], "exists": r["exists"]}
        rows.append(item)
    return rows


def main(argv=None) -> int:
    import json as _json
    from .paths import data_root, legacy_root
    args = _build_parser().parse_args(argv)

    base_dir = Path(args.base_dir).expanduser() if args.base_dir else legacy_root()
    root = Path(args.data_root).expanduser() if args.data_root else data_root()
    ids = [str(x).strip() for x in args.accounts if str(x).strip()]
    if not ids:
        try:
            from .private import account_ids as _ids
            ids = _ids(registry_path=None, base_dir=None)
        except Exception:                                        # noqa: BLE001
            ids = []

    if not args.migrate:
        rows = _status_rows(ids, base_dir, root)
        if args.json:
            print(_json.dumps({"data_root": str(root), "legacy_root": str(base_dir),
                               "accounts": rows}, ensure_ascii=False, indent=2))
            return 0
        print("data root  : %s" % root)
        print("legacy root: %s" % base_dir)
        for row in rows:
            print("\n账号 %s" % row.get("account_id"))
            if row.get("error"):
                print("  [ERR] %s" % row["error"])
                continue
            print("  目录: %s" % row["dir"])
            for kind, info in (row.get("kinds") or {}).items():
                mark = "旧文件" if info["legacy"] else ("存在" if info["exists"] else "待建")
                print("  %-22s %-8s %s" % (kind, mark, info["path"]))
        return 0

    report = migrate(ids, base_dir=base_dir, root=root, overwrite=args.overwrite,
                     allow_public=not args.no_public, dry_run=args.dry_run)
    report["data_root"] = str(root)
    report["legacy_root"] = str(base_dir)
    if args.json:
        print(_json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if not any(a.get("errors") for a in report["accounts"]) else 1
    print("data root  : %s" % root)
    print("legacy root: %s" % base_dir)
    for acct in report["accounts"]:
        print("\n账号 %s" % acct["account_id"])
        for row in acct["migrated"]:
            print("  [COPY] %-12s %s -> %s（%s 字节）"
                  % (row["kind"], row["source"], row["target"], row["bytes"]))
        for row in acct["kept"]:
            print("  [KEEP] %-12s %s（已存在，%s 字节）" % (row["kind"], row["target"], row["bytes"]))
        for row in acct["missing"]:
            print("  [ -  ] %-12s %s（没有旧文件，保持待建）" % (row["kind"], row["target"]))
        for row in acct["errors"]:
            print("  [ERR ] %-12s %s" % (row["kind"], row.get("error")))
    bad = any(a.get("errors") for a in report["accounts"])
    return 1 if bad else 0


__all__ = [
    "ACCOUNT_DIRNAME", "ALL_KINDS", "DIR_KINDS", "LAYOUT", "LEGACY_TEMPLATES",
    "MIGRATABLE_KINDS", "account_dir", "ensure", "legacy_candidates", "main",
    "migrate", "migrate_account", "path", "paths", "rel_path", "resolve",
]


if __name__ == "__main__":
    raise SystemExit(main())
