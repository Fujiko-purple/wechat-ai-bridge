# -*- coding: utf-8 -*-

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from .aliases import (
    MIGRATION_DIRNAME, MIGRATION_MANIFEST, is_safe_alias, registry_path as _registry_path,
)
from .paths import is_valid_account_id, legacy_root as _legacy_root

SCHEMA = "accounts.wxid-migration.v1"
#: 注册表备份文件名（跟迁移清单同目录）
REGISTRY_BACKUP = "accounts.json.bak"
#: 写盘目标不存在时 copytree 的复制函数（保留 mtime）
_COPY = shutil.copy2


# ---------------------------------------------------------------- 基础工具
def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _clean(value) -> str:
    return str(value or "").strip()


def _read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:                                            # noqa: BLE001
        return default


def _atomic_write_json(path: Path, data) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".migrate-wxid-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(raw)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return path


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def tree_hashes(root) -> dict:
    """`{相对 POSIX 路径: [大小, sha256]}`（只算普通文件；链接跳过）。"""
    root = Path(root)
    out = {}
    if not root.is_dir():
        return out
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        rel = p.relative_to(root).as_posix()
        out[rel] = [p.stat().st_size, _sha256_file(p)]
    return out


def tree_summary(hashes: dict) -> dict:
    """{files, bytes, tree_sha256}（目录内容指纹，用于校验/审计）。"""
    h = hashlib.sha256()
    total = 0
    for rel in sorted(hashes):
        size, digest = hashes[rel]
        total += int(size)
        h.update(("%s\0%s\0%s\n" % (rel, size, digest)).encode("utf-8"))
    return {"files": len(hashes), "bytes": total, "tree_sha256": h.hexdigest()}


def compare_trees(a_root, b_root, a_hashes=None, b_hashes=None) -> dict:
    """逐文件比较两个目录；返回 {equal, diffs}（diffs 最多 20 条）。"""
    a = a_hashes if a_hashes is not None else tree_hashes(a_root)
    b = b_hashes if b_hashes is not None else tree_hashes(b_root)
    diffs = []
    for rel in sorted(set(a) | set(b)):
        if rel not in a:
            diffs.append("only_in_target: " + rel)
        elif rel not in b:
            diffs.append("only_in_source: " + rel)
        elif a[rel] != b[rel]:
            diffs.append("content_differs: " + rel)
        if len(diffs) >= 20:
            break
    return {"equal": not diffs, "diffs": diffs}


def _paths(registry_file=None, accounts_root=None, legacy_root=None):
    reg = Path(registry_file) if registry_file else Path(_registry_path())
    root = Path(accounts_root) if accounts_root else reg.parent / "accounts"
    legacy = Path(legacy_root) if legacy_root else Path(_legacy_root())
    return reg, root, legacy


# ---------------------------------------------------------------- 迁移计划
def plan_migration(accounts: dict, existing_manifest: dict) -> dict:
    """`{旧 id: 新 id}`（来自注册表 subject_id + 已有迁移清单；不含无效项）。"""
    out = {}
    for key, raw in (accounts or {}).items():
        old = _clean(key)
        if not old:
            continue
        raw = raw if isinstance(raw, dict) else {}
        subject = _clean(raw.get("subject_id"))
        target = subject if (subject and is_valid_account_id(subject)) else old
        if not is_valid_account_id(target):
            continue
        out[old] = target
    for old, new in (existing_manifest or {}).items():
        old, new = _clean(old), _clean(new)
        if not old or not new or old in out or not is_valid_account_id(new):
            continue
        # 已经是规范主键（old == new）的账号优先；旧短名的清单映射只是备用，
        # 否则重跑时会出现「wxid 和 brother 都映射到同一 wxid」的假冲突。
        if new in out.values() or new in (accounts or {}):
            continue
        out[old] = new
    return out


def _account_alias(old: str, new: str, raw: dict) -> str:
    alias = _clean((raw or {}).get("alias"))
    if alias:
        return alias
    if old != new and is_safe_alias(old):
        return old
    return ""


def _config_names(legacy: Path, old: str, new: str):
    return (legacy / ("config.%s.yaml" % old), legacy / ("config.%s.yaml" % new))


def _copy_config(old_cfg: Path, new_cfg: Path) -> dict:
    """把旧短名配置复制成 wxid 配置（目标存在 -> kept，永不覆盖）。"""
    if new_cfg.is_file():
        return {"old": str(old_cfg), "new": str(new_cfg), "status": "kept"}
    if not old_cfg.is_file():
        return {"old": str(old_cfg), "new": str(new_cfg), "status": "missing"}
    text = old_cfg.read_text(encoding="utf-8")
    header = ("# 账号 %s（wxid 主键）—— 由 %s 迁移；旧文件保留只读兼容。\n"
              % (new_cfg.stem[len("config."):], old_cfg.name))
    new_cfg.write_text(header + text, encoding="utf-8", newline="\n")
    return {"old": str(old_cfg), "new": str(new_cfg), "status": "copied"}


# ---------------------------------------------------------------- 迁移执行
def apply_migration(*, registry_file=None, accounts_root=None, legacy_root=None,
                    dry_run: bool = False, logger=None) -> dict:
    """执行 wxid 命名迁移（幂等）。返回报告；失败抛 RuntimeError（不写注册表）。"""
    lg = logger
    reg_path, root, legacy = _paths(registry_file, accounts_root, legacy_root)
    backup_root = root / MIGRATION_DIRNAME
    manifest_path = backup_root / MIGRATION_MANIFEST

    data = _read_json(reg_path)
    if not isinstance(data, dict):
        raise RuntimeError("accounts.json 不存在或不是对象：%s" % reg_path)
    accounts = data.get("accounts") if isinstance(data.get("accounts"), dict) else {}

    manifest = _read_json(manifest_path, {}) or {}
    old_manifest = manifest.get("migrated") if isinstance(manifest.get("migrated"), dict) else {}
    mapping = plan_migration(accounts, old_manifest)

    # ---- 预检（任何冲突都在写盘前失败）----
    targets = {}
    for old, new in mapping.items():
        if not is_valid_account_id(new):
            raise RuntimeError("账号 %s 的 subject_id 不是合法 wxid：%r" % (old, new))
        if new in targets and targets[new] != old:
            raise RuntimeError("两个旧账号映射到同一个 wxid：%s / %s -> %s"
                               % (targets[new], old, new))
        targets[new] = old

    report = {"ok": True, "dry_run": bool(dry_run), "registry": str(reg_path),
              "accounts_root": str(root), "legacy_root": str(legacy),
              "backup_root": str(backup_root), "migrated": dict(mapping),
              "accounts": {}, "configs": {}, "registry_changed": False,
              "warnings": [], "errors": []}

    # ---- 目录 ----
    for old, new in mapping.items():
        old_dir, new_dir = root / old, root / new
        row = {"old_id": old, "new_id": new, "old_dir": str(old_dir),
               "new_dir": str(new_dir), "dir_status": "noop",
               "config": {}, "tree": None}
        if old == new:
            row["dir_status"] = "canonical" if old_dir.is_dir() else "noop"
            report["accounts"][old] = row
            continue
        if not old_dir.is_dir():
            row["dir_status"] = "already_migrated" if new_dir.is_dir() else "missing"
            report["accounts"][old] = row
            continue
        old_hashes = tree_hashes(old_dir)
        row["tree"] = tree_summary(old_hashes)
        if new_dir.exists():
            check = compare_trees(old_dir, new_dir, old_hashes)
            if not check["equal"]:
                raise RuntimeError("目标目录已存在且内容不同，拒绝覆盖：%s（%s）"
                                   % (new_dir, "; ".join(check["diffs"])))
            row["dir_status"] = "already_present_equal"
            if dry_run:
                report["accounts"][old] = row
                continue
            # 源是已验证的重复副本 -> 收进备份（若备份已存在则核对后删源）
            bak = backup_root / old
            if bak.exists():
                if not compare_trees(old_dir, bak, old_hashes)["equal"]:
                    raise RuntimeError("备份目录已存在且内容不同：%s" % bak)
                shutil.rmtree(old_dir)
                row["dir_status"] = "duplicate_removed"
            else:
                backup_root.mkdir(parents=True, exist_ok=True)
                shutil.move(str(old_dir), str(bak))
                row["dir_status"] = "duplicate_backed_up"
            report["accounts"][old] = row
            continue
        row["dir_status"] = "would_copy" if dry_run else "copied"
        if dry_run:
            report["accounts"][old] = row
            continue
        # 复制 -> 校验 -> 源目录收进备份
        shutil.copytree(str(old_dir), str(new_dir), copy_function=_COPY)
        check = compare_trees(old_dir, new_dir, old_hashes)
        if not check["equal"]:
            raise RuntimeError("复制后校验失败：%s -> %s（%s）"
                               % (old_dir, new_dir, "; ".join(check["diffs"])))
        bak = backup_root / old
        backup_root.mkdir(parents=True, exist_ok=True)
        if bak.exists():
            if not compare_trees(old_dir, bak, old_hashes)["equal"]:
                raise RuntimeError("备份目录已存在且内容不同：%s" % bak)
            shutil.rmtree(old_dir)
            row["dir_status"] = "copied_backup_existing"
        else:
            shutil.move(str(old_dir), str(bak))
            row["dir_status"] = "copied_backed_up"
        new_hashes = tree_hashes(new_dir)
        row["new_tree"] = tree_summary(new_hashes)
        row["tree_verified"] = True
        report["accounts"][old] = row

    # ---- 配置 ----
    for old, new in mapping.items():
        old_cfg, new_cfg = _config_names(legacy, old, new)
        row = {"old": str(old_cfg), "new": str(new_cfg), "status": "noop"}
        if old == new:
            row["status"] = "canonical" if new_cfg.is_file() else "missing"
        else:
            row = _copy_config(old_cfg, new_cfg) if not dry_run else {
                "old": str(old_cfg), "new": str(new_cfg),
                "status": ("kept" if new_cfg.is_file() else
                           ("would_copy" if old_cfg.is_file() else "missing")),
            }
        report["configs"][old] = row
        if report["accounts"].get(old) is not None:
            report["accounts"][old]["config"] = row

    # ---- 注册表 ----
    new_accounts = {}
    selected = _clean(data.get("selected"))
    for key, raw in accounts.items():
        old = _clean(key)
        new = mapping.get(old, old)
        if new in new_accounts:
            raise RuntimeError("注册表合并冲突：多个账号 -> %s" % new)
        obj = dict(raw) if isinstance(raw, dict) else {}
        obj["id"] = new
        # subject_id 与 id 一致（wxid 是不变身份）；已是规范主键的号补上空字段。
        if new != old or not _clean(obj.get("subject_id")):
            obj["subject_id"] = new
        alias = _account_alias(old, new, obj)
        if alias:
            obj["alias"] = alias
        new_accounts[new] = obj
    if selected and selected in mapping:
        selected = mapping[selected]
    new_data = dict(data)
    new_data["accounts"] = new_accounts
    if selected:
        new_data["selected"] = selected
    changed = new_data != data
    report["registry_changed"] = bool(changed)
    report["selected"] = selected

    if dry_run:
        return report

    if changed:
        backup_root.mkdir(parents=True, exist_ok=True)
        reg_bak = backup_root / REGISTRY_BACKUP
        if not reg_bak.is_file():
            shutil.copy2(str(reg_path), str(reg_bak))
        _atomic_write_json(reg_path, new_data)

    # ---- 迁移清单（不覆盖首份：保留最初备份映射，便于回滚）----
    merged = dict(old_manifest)
    merged.update(mapping)
    manifest_out = dict(manifest) if isinstance(manifest, dict) else {}
    manifest_out.update({
        "schema": SCHEMA,
        "created_at": manifest_out.get("created_at") or _now(),
        "updated_at": _now(),
        "registry": str(reg_path),
        "accounts_root": str(root),
        "legacy_root": str(legacy),
        "migrated": merged,
        "accounts": {**dict(manifest_out.get("accounts") or {}),
                     **{k: v for k, v in report["accounts"].items()}},
        "configs": {**dict(manifest_out.get("configs") or {}),
                    **{k: v for k, v in report["configs"].items()}},
    })
    _atomic_write_json(manifest_path, manifest_out)
    return report


# ---------------------------------------------------------------- 回滚
def rollback_migration(*, registry_file=None, accounts_root=None,
                       dry_run: bool = False) -> dict:
    """还原注册表备份 + 把备份目录移回旧短名目录（wxid 目录不动）。"""
    reg_path, root, _legacy = _paths(registry_file, accounts_root, None)
    backup_root = root / MIGRATION_DIRNAME
    manifest = _read_json(backup_root / MIGRATION_MANIFEST, {}) or {}
    migrated = manifest.get("migrated") if isinstance(manifest.get("migrated"), dict) else {}
    reg_bak = backup_root / REGISTRY_BACKUP
    report = {"ok": True, "dry_run": bool(dry_run), "registry": str(reg_path),
              "restored_registry": False, "restored_dirs": [], "kept_dirs": [],
              "missing_backups": [], "errors": []}
    if not migrated:
        report["ok"] = False
        report["errors"].append("找不到迁移清单：%s" % (backup_root / MIGRATION_MANIFEST))
        return report
    if dry_run:
        report["would_restore_registry"] = reg_bak.is_file()
        report["would_restore_dirs"] = [
            {"old": old, "new": new} for old, new in migrated.items()
            if (backup_root / old).is_dir() and not (root / old).exists()]
        return report
    if reg_path.is_file():
        shutil.copy2(str(reg_path), str(backup_root / "accounts.json.after-migrate.bak"))
    if reg_bak.is_file():
        shutil.copy2(str(reg_bak), str(reg_path))
        report["restored_registry"] = True
    else:
        report["errors"].append("找不到注册表备份：%s" % reg_bak)
    for old, new in migrated.items():
        src, dst = backup_root / old, root / old
        if src.is_dir() and not dst.exists():
            shutil.move(str(src), str(dst))
            report["restored_dirs"].append({"old": old, "new": new, "to": str(dst)})
        elif dst.exists():
            report["kept_dirs"].append({"old": old, "new": new, "reason": "旧目录已存在"})
        else:
            report["missing_backups"].append({"old": old, "new": new, "backup": str(src)})
    report["ok"] = not report["errors"]
    return report


# ---------------------------------------------------------------- CLI
def _build_parser():
    ap = argparse.ArgumentParser(
        prog="python -m accounts.migrate_wxid",
        description="账号命名迁移：旧短名 -> wxid（幂等/可回滚）")
    ap.add_argument("--registry", default="", help="accounts.json（默认 <data root>/accounts.json）")
    ap.add_argument("--accounts-root", default="", help="账号目录根（默认 accounts.json 同级的 accounts/）")
    ap.add_argument("--legacy-root", default="", help="config.<x>.yaml 所在旧项目根（默认 ../wechat-ai-bot）")
    ap.add_argument("--apply", action="store_true", help="真的写盘（默认只预览）")
    ap.add_argument("--rollback", action="store_true", help="回滚（需同时给 --apply）")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    return ap


def _print_report(report: dict) -> None:
    print("注册表: %s" % report.get("registry"))
    print("账号根: %s" % report.get("accounts_root"))
    print("备份  : %s" % report.get("backup_root"))
    if report.get("dry_run"):
        print("（dry-run：没有写盘；加 --apply 执行）")
    for old, row in (report.get("accounts") or {}).items():
        print("  账号 %-10s -> %-28s 目录=%s" % (old, row.get("new_id"), row.get("dir_status")))
        cfg = row.get("config") or {}
        if cfg:
            print("       配置 %-22s %s" % (cfg.get("status"), cfg.get("new")))
    if report.get("registry_changed"):
        print("注册表: 已改（selected=%s）" % report.get("selected"))
    for w in report.get("warnings") or []:
        print("  [WARN] %s" % w)
    for e in report.get("errors") or []:
        print("  [ERR ] %s" % e)


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    kw = {
        "registry_file": args.registry or None,
        "accounts_root": args.accounts_root or None,
    }
    try:
        if args.rollback:
            report = rollback_migration(dry_run=not args.apply, **kw)
        else:
            report = apply_migration(dry_run=not args.apply,
                                     legacy_root=args.legacy_root or None, **kw)
    except Exception as exc:                                     # noqa: BLE001 - CLI 如实报错
        if args.json:
            print(json.dumps({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)},
                             ensure_ascii=False, indent=2))
        else:
            print("迁移失败：%s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_report(report)
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
