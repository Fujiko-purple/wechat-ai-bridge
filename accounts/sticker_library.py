# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .paths import (
    AssetError,
    accounts_root,
    assert_writable,
    is_within,
    private_paths,
    resolve as _resolve_path,
)

log = logging.getLogger("accounts.stickers")

#: 一块表情库的 manifest（与 admin/webapp.py 的 STICKER_BLOCKS 同源：这里只关心"有没有库"）
MANIFEST_FILES = ("whale.json", "index.json")
#: 导入时的块布局（manifest 文件名, 图片子目录）——与 admin/webapp.py 的 STICKER_BLOCKS 对齐
STICKER_BLOCKS = (("whale.json", "whale"), ("index.json", "group"))
#: 表情图片扩展名（计数/导入统计用；与 admin/webapp.py 的 STICKER_IMAGE_EXT 对齐）
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
#: bootstrap 标记（写在私有层根；不含正文，只有来源/数量/时间）
MARKER_NAME = ".bootstrap.json"
MARKER_SCHEMA = "stickers.bootstrap.v1"
#: 锁文件名后缀（与私有目录同级，避免被当成表情索引）
LOCK_SUFFIX = ".bootstrap.lock"
#: 复制临时文件后缀（同目录 + os.replace 原子落盘）
TMP_SUFFIX = ".bootstrap-tmp"
#: 超过这个秒数的锁视为上次进程崩溃留下的（只影响一次重试，不会误删正在跑的锁）
STALE_LOCK_SEC = 600
#: legacy 回退开关默认值（2026-10-17 定版：有账号默认不回退旧项目）
DEFAULT_LEGACY_FALLBACK = False
#: 迁移继承导入后的 marker 模式/来源（UI 据此显示「已从旧库导入 N 张」）
LEGACY_IMPORT_MODE = "imported_legacy"
LEGACY_IMPORT_SOURCE = "legacy"

#: 进程内串行（同一进程多个请求同时首次访问一个号时，别互相踩）
_PROCESS_LOCK = threading.Lock()
#: 上次 bootstrap / import / reset 失败原因（进程内，供 describe/UI 显示；成功即清除）
_LAST_ERROR: dict[str, str] = {}
#: 复制时跳过的目录（回收站不抄）
_SKIP_DIRS = {"_deleted"}


def _clean(value) -> str:
    return str(value if value is not None else "").strip()


def _base(base_dir) -> Path:
    return Path(base_dir) if base_dir is not None else Path(".")


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _bool_value(value, default: bool = False) -> bool:
    """把配置值规整成 bool（兼容 YAML 布尔 / 数字 / "true/false/1/0/yes/no/on/off"）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        val = value.strip().lower()
        if val in ("1", "true", "yes", "on", "all", "*"):
            return True
        if val in ("0", "false", "no", "off", ""):
            return False
    return bool(default)


def _account_keys(raw) -> list[str]:

    keys = []
    for item in raw:
        val = _clean(item).lower()
        if val:
            keys.append(val)
    return keys


def _same_account(key, account_id) -> bool:
    """配置里的账号标识是否指向同一个号（兼容旧短名 brother/new ↔ wxid）。

    先比字符串（大小写不敏感，测试/无注册表环境行为不变），再走
    accounts.aliases.resolve_id 归一后比较。绝不抛。
    """
    k, a = _clean(key).lower(), _clean(account_id).lower()
    if not k or not a:
        return False
    if k == a:
        return True
    try:
        from .aliases import resolve_id
        return _clean(resolve_id(k)).lower() == _clean(resolve_id(a)).lower()
    except Exception:                                        # noqa: BLE001 - 配置解析不能炸
        return False


def _legacy_value_for_account(raw, account_id: str, default: bool) -> bool:

    acct = _clean(account_id).lower()
    if raw is None:
        return bool(default)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        val = raw.strip()
        low = val.lower()
        if low in ("1", "true", "yes", "on", "all", "*"):
            return True
        if low in ("0", "false", "no", "off", ""):
            return False

        keys = [x.strip() for x in val.split(",") if x.strip()]
        return bool(acct and any(_same_account(k, acct) for k in keys))
    if isinstance(raw, (list, tuple, set)):
        keys = _account_keys(raw)
        if "*" in keys or "all" in keys:
            return True
        return bool(acct and any(_same_account(k, acct) for k in keys))
    if isinstance(raw, dict):
        # 先看精确账号（键名大小写不敏感；旧短名走 resolve_id 归一），再看 default / "*" 兜底
        for key, value in raw.items():
            if acct and _same_account(key, acct):
                return _bool_value(value, default)
        for key, value in raw.items():
            if _clean(key).lower() in ("*", "all", "default"):
                return _bool_value(value, default)
        return bool(default)
    return bool(default)


def legacy_fallback_from_config(cfg, default: bool = DEFAULT_LEGACY_FALLBACK,
                                account_id: str = "") -> bool:
    """读 accounts.sticker_legacy_fallback（唯一实现；默认 False）。

    兼容：bool / "true..." 字符串 / 按账号 list / 按账号 dict（见 _legacy_value_for_account）。
    account_id 为空 -> 只有全量开关生效（布尔 true/false 的旧行为保持不变）。
    无账号模式不走这个开关（无账号永远读旧公共 stickers/，行为不变）。
    """
    if not isinstance(cfg, dict):
        return bool(default)
    sec = cfg.get("accounts")
    if not isinstance(sec, dict):
        return bool(default)
    raw = sec.get("sticker_legacy_fallback", None)
    return _legacy_value_for_account(raw, account_id, default)


def legacy_fallback_for_account(cfg, account_id="",
                                default: bool = DEFAULT_LEGACY_FALLBACK) -> bool:
    """该账号是否配置为「legacy 继承者」（按账号 list/dict 的核心入口）。"""
    return legacy_fallback_from_config(cfg, default, account_id=account_id)


def _fallback_enabled(value) -> bool:
    if value is None:
        return DEFAULT_LEGACY_FALLBACK
    if isinstance(value, str):
        return legacy_fallback_from_config({"accounts": {"sticker_legacy_fallback": value}})
    return bool(value)


def has_manifest(folder) -> bool:
    """目录里是否有任意一份表情 manifest（= 这一块算“已初始化”，空库也算）。"""
    p = Path(folder)
    return any((p / name).is_file() for name in MANIFEST_FILES)


def manifest_names(folder) -> list[str]:
    """实际存在的 manifest 文件名（排障/UI 用）。"""
    p = Path(folder)
    return [name for name in MANIFEST_FILES if (p / name).is_file()]


def _private_dir(account_id: str):

    try:
        return Path(private_paths(_clean(account_id))["private_stickers"])
    except (ValueError, AssetError):
        return None


def _legacy_account_dir(account_id: str, base: Path):
    """旧按号目录 <base>/data/stickers/<id>；id 不合法 -> None。"""
    acct = _clean(account_id)
    if not acct or acct in (".", "..") or "/" in acct or "\\" in acct or "\x00" in acct:
        return None
    return base / "data" / "stickers" / acct


def _shared_dir(base: Path) -> Path:
    return base / "stickers"


def _count_images(folder) -> int:
    """目录里的表情图片张数（跳过 _deleted 回收站；只读，不抛）。"""
    p = Path(folder)
    if not p.is_dir():
        return 0
    n = 0
    try:
        for f in p.rglob("*"):
            if not f.is_file() or f.suffix.lower() not in IMAGE_EXTS:
                continue
            try:
                rel = f.relative_to(p)
            except ValueError:
                continue
            if rel.parts and rel.parts[0] in _SKIP_DIRS:
                continue
            n += 1
    except OSError:
        return n
    return n


def _read_marker(folder: Path) -> dict:
    p = Path(folder) / MARKER_NAME
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _info(account_id: str, folder, *, source: str, legacy: bool,
          can_bootstrap: bool = False, bootstrap: dict | None = None,
          error: str = "", fallback: bool = False,
          can_import_shared: bool = False, can_reset: bool = False) -> dict:
    """统一的对外结构（bot / webapp / 测试都读这一份，避免两套字段）。"""
    p = Path(folder)
    marker = _read_marker(p) if p.is_dir() else {}
    is_private = source in ("private", "bootstrapped")
    is_shared = source == "shared"
    images = _count_images(p)
    b_files = marker.get("files")
    if b_files is None and bootstrap is not None:
        b_files = bootstrap.get("files")
    marker_source = _clean(marker.get("source"))
    marker_mode = _clean(marker.get("mode"))
    legacy_imported = (marker_source == LEGACY_IMPORT_SOURCE
                       or marker_mode == LEGACY_IMPORT_MODE)
    imported_origin = _clean(marker.get("imported_origin"))
    if not imported_origin and _clean(marker.get("imported_at")):
        imported_origin = "legacy" if legacy_imported else "shared"
    legacy_files = marker.get("legacy_imported_files")
    if legacy_files is None and legacy_imported:
        # 兼容本次改动前已经导入过的 marker（没有 legacy_imported_files 字段）
        legacy_files = marker.get("imported_files")
    return {
        "account_id": _clean(account_id),
        "scoped": bool(_clean(account_id)),
        "path": str(p),
        "source": source,
        "legacy": bool(legacy),
        "private": bool(is_private),
        "shared": bool(is_shared),
        "manifest": manifest_names(p),
        "has_manifest": has_manifest(p),
        "can_bootstrap": bool(can_bootstrap),
        "bootstrapped": bool(marker) or bool((bootstrap or {}).get("bootstrapped")),
        "bootstrap_at": _clean(marker.get("at")),
        "bootstrap_files": b_files,
        "bootstrap_source": marker_source,
        "bootstrap_mode": marker_mode,
        "legacy_imported": bool(legacy_imported),
        "legacy_imported_files": legacy_files,
        "legacy_imported_at": _clean(marker.get("legacy_imported_at")),
        "imported_origin": imported_origin,
        "bootstrap": bootstrap or None,
        "error": _clean(error) or _LAST_ERROR.get(_clean(account_id), ""),
        # 2026-10-17 新增：显式导入 / 清空 / 空库状态（页面据此显示按钮与数量）
        "imported_files": marker.get("imported_files"),
        "imported_entries": marker.get("imported_entries"),
        "imported_skipped": marker.get("imported_skipped"),
        "imported_at": _clean(marker.get("imported_at")),
        "imported_source": _clean(marker.get("imported_source")),
        "reset_at": _clean(marker.get("reset_at")),
        "reset_removed": marker.get("reset_removed"),
        "image_files": images,
        "empty": images == 0,
        "can_import_shared": bool(can_import_shared),
        "can_reset": bool(can_reset),
        "fallback": bool(fallback),
    }


def _iter_source_files(src: Path):
    """列出要复制的文件：跳过回收站/备份/临时/私有选择文件；manifest 由调用方单独处理。"""
    for p in sorted(src.rglob("*")):
        if p.is_dir() or p.is_symlink():
            continue
        rel = p.relative_to(src)
        if rel.parts and rel.parts[0] in _SKIP_DIRS:
            continue
        name = p.name
        if name.startswith(".") or ".bak" in name or name.endswith(".tmp"):
            continue
        if name == "selection.json":          # 私有表情选择属于本号，不从共享库抄
            continue
        yield p


def _write_json_atomic(path: Path, data) -> None:
    """JSON 原子写（同目录临时文件 + os.replace）；目标必须在 data root 内。"""
    assert_writable(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = None, None
    try:
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + "-",
                                   suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        fd = None
        os.replace(tmp, str(path))
        tmp = None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _copy_one(src: Path, dst: Path) -> bool:
    """复制单个文件；目标已存在 -> 跳过（返回 False）。临时文件 + replace 保证不留半截。"""
    if dst.exists():
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + TMP_SUFFIX)
    shutil.copy2(str(src), str(tmp))
    os.replace(str(tmp), str(dst))
    return True


def _acquire_lock(lock: Path) -> bool:
    """拿账号级库锁；拿不到（别人在跑 / 刚崩溃的旧锁）返回 False。"""
    for attempt in range(2):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, ("%d %f" % (os.getpid(), time.time())).encode("ascii"))
            finally:
                os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > STALE_LOCK_SEC:
                    lock.unlink()
                    continue
            except OSError:
                pass
            return False
        except OSError:
            return False
    return False


def _prepare_private(acct: str, private: Path) -> Path:
    """写守卫 + 建账号目录，返回账号目录（锁文件放这里）。"""
    assert_writable(private)
    account_dir = accounts_root() / acct
    if not is_within(account_dir, private):
        raise AssetError("私有表情目录越界: %s" % private)
    account_dir.mkdir(parents=True, exist_ok=True)
    return account_dir


@contextmanager
def _locked_library(account_dir: Path, private: Path):
    """同一账号的表情库写操作串行；拿不到锁 yield False（调用方给 busy 错误）。"""
    lock = account_dir / (private.name + LOCK_SUFFIX)
    with _PROCESS_LOCK:
        if not _acquire_lock(lock):
            yield False
            return
        try:
            yield True
        finally:
            try:
                lock.unlink()
            except OSError:
                pass


def _write_empty_library(private: Path, acct: str) -> dict:
    """写两份空 manifest + 空库标记（调用方必须已持锁）。"""
    now = _now()
    private.mkdir(parents=True, exist_ok=True)
    for name in MANIFEST_FILES:
        _write_json_atomic(private / name, [])
    marker = {
        "schema": MARKER_SCHEMA,
        "account_id": acct,
        "mode": "empty",
        "source": "empty",
        "files": 0,
        "skipped": 0,
        "bytes": 0,
        "at": now,
    }
    _write_json_atomic(private / MARKER_NAME, marker)
    return marker


def _load_manifest_rows(path: Path):
    """读一份 manifest 为 list；文件不存在 -> []；坏格式/不是数组 -> None（调用方 fail-closed）。"""
    p = Path(path)
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict):
        data = data.get("items") or data.get("data") or []
    if not isinstance(data, list):
        return None
    return data


def _plain_name(name) -> str:
    """只接受纯文件名（防目录穿越；manifest 里的 file 字段）。"""
    n = _clean(name).replace("\\", "/")
    if not n or "/" in n or ".." in n or n.startswith("."):
        return ""
    return n


def bootstrap(account_id: str, *, base_dir=".", source=None) -> dict:
    """创建空的本号表情库（幂等、可重试）。不复制任何文件。

    2026-10-17 语义调整：以前这里会把共享库 492 个文件复制过来；现在新账号默认就是
    空库（用户要求）。需要共享库内容请显式调用 import_shared。
    source 参数仅为兼容旧调用保留，不再使用。

    返回：{ok, already, created, copied, skipped, files, source, path, marker, error}
      · ok=True  already=True  -> 私有层本来就有 manifest（没有改动）
      · ok=True  already=False -> 本次创建空库（files=0）
      · ok=False              -> 不修改任何已有文件，调用方显示错误
    """
    acct = _clean(account_id)
    _base(base_dir)                                           # 兼容旧签名，不再使用 source
    out = {"ok": False, "already": False, "created": False, "copied": 0, "skipped": 0,
           "files": 0, "source": "empty", "path": "", "marker": "",
           "error": "", "account_id": acct}
    if not acct:
        out["error"] = "没有账号上下文"
        return out
    private = _private_dir(acct)
    if private is None:
        out["error"] = "账号 id 不合法（不能建私有表情目录）"
        return out
    out["path"] = str(private)
    out["marker"] = str(private / MARKER_NAME)
    if has_manifest(private):
        out.update(ok=True, already=True, source="private")
        return out
    try:
        account_dir = _prepare_private(acct, private)
    except (AssetError, OSError, ValueError) as e:
        out["error"] = "初始化私有表情目录失败: %s" % e
        return out

    with _locked_library(account_dir, private) as got:
        if not got:
            if has_manifest(private):
                out.update(ok=True, already=True, source="private")
            else:
                out["error"] = "另一个初始化正在进行（拿不到锁）"
            return out
        try:
            if has_manifest(private):                      # 双检：拿锁期间别人可能已完成
                out.update(ok=True, already=True, source="private")
                return out
            _write_empty_library(private, acct)
            _LAST_ERROR.pop(acct, None)
            out.update(ok=True, already=False, created=True, files=0,
                       copied=0, skipped=0, source="empty")
            log.info("账号 %s 表情库已创建为空库：%s（0 个文件）", acct, private)
            return out
        except Exception as e:                             # noqa: BLE001 - 不拖垮页面/机器人
            msg = "%s: %s" % (type(e).__name__, e)
            _LAST_ERROR[acct] = msg
            out["error"] = msg
            log.warning("账号 %s 空表情库创建失败: %s", acct, msg)
            return out


def import_shared(account_id: str, *, base_dir=".", source=None,
                  origin: str = "shared") -> dict:

    acct = _clean(account_id)
    base = _base(base_dir)
    origin = _clean(origin).lower() or "shared"
    if origin not in ("shared", "legacy"):
        origin = "shared"
    out = {"ok": False, "already": False, "copied": 0, "skipped": 0,
           "entries_added": 0, "imported_files": 0, "imported_entries": 0,
           "source": "", "path": "", "marker": "", "origin": origin,
           "error": "", "account_id": acct}
    if not acct:
        out["error"] = "没有账号上下文"
        return out
    private = _private_dir(acct)
    if private is None:
        out["error"] = "账号 id 不合法（不能导入到私有表情目录）"
        return out
    out["path"] = str(private)
    out["marker"] = str(private / MARKER_NAME)
    src = Path(source) if source is not None else _shared_dir(base)
    out["source"] = str(src)
    if not has_manifest(src):
        out["error"] = "共享表情库没有 index.json / whale.json（没有可导入的内容）: %s" % src
        return out
    if is_within(private, src):
        out["error"] = "来源目录在私有目录内（拒绝自导入）: %s" % src
        return out
    try:
        account_dir = _prepare_private(acct, private)
    except (AssetError, OSError, ValueError) as e:
        out["error"] = "准备私有表情目录失败: %s" % e
        return out

    with _locked_library(account_dir, private) as got:
        if not got:
            out["error"] = "另一个表情库操作正在进行（拿不到锁）"
            return out
        try:
            if not has_manifest(private):
                # 先落一个合法空库（导入中途失败时仍是可用的空库，不会 500）
                _write_empty_library(private, acct)
            copied = skipped = images = entries_added = 0
            files = list(_iter_source_files(src))
            manifests = [p for p in files if p.parent == src and p.name in MANIFEST_FILES]
            others = [p for p in files if p not in manifests]
            for p in others:                            # 图片/其他文件先复制
                dst = private / p.relative_to(src)
                if _copy_one(p, dst):
                    copied += 1
                    if p.suffix.lower() in IMAGE_EXTS:
                        images += 1
                else:
                    skipped += 1
            # manifest 按 md5 合并；图片按块子目录补齐（兼容旧共享库根目录散图）
            for fname, sub in STICKER_BLOCKS:
                src_manifest = src / fname
                if not src_manifest.is_file():
                    continue
                src_rows = _load_manifest_rows(src_manifest)
                if src_rows is None:
                    raise ValueError("共享库 %s 读不了（拒绝半导入）" % fname)
                target_manifest = private / fname
                target_rows = _load_manifest_rows(target_manifest)
                if target_rows is None:
                    raise ValueError("本号 %s 读不了（拒绝覆盖）" % fname)
                have = {_clean(r.get("md5")) for r in target_rows if isinstance(r, dict)}
                added_here = 0
                for row in src_rows:
                    if not isinstance(row, dict):
                        continue
                    md5 = _clean(row.get("md5"))
                    if not md5 or md5 in have:
                        continue
                    target_rows.append(row)
                    have.add(md5)
                    added_here += 1
                # 保证导入条目在私有层对应块目录下真的有图
                for row in src_rows:
                    if not isinstance(row, dict):
                        continue
                    name = _plain_name(row.get("file"))
                    if not name:
                        continue
                    dst = (private / sub / name) if sub else (private / name)
                    if dst.exists():
                        continue
                    cands = [(src / sub / name), (src / name)]
                    hit = next((c for c in cands if c.is_file()), None)
                    if hit is not None and _copy_one(hit, dst):
                        copied += 1
                        images += 1
                if added_here > 0:
                    _write_json_atomic(target_manifest, target_rows)
                entries_added += added_here
            marker = _read_marker(private)
            marker.update({
                "schema": MARKER_SCHEMA,
                "account_id": acct,
                "mode": (LEGACY_IMPORT_MODE if origin == "legacy" else "imported"),
                "imported_origin": origin,
                "imported_files": images,
                "imported_entries": entries_added,
                "imported_skipped": skipped,
                "imported_at": _now(),
                "imported_source": str(src),
            })
            if origin == "legacy":
                marker["source"] = LEGACY_IMPORT_SOURCE       # 记「来自旧库」，UI 据此显示
                # 单独记「从旧库导入的历史张数」：后续用户再点「从共享库导入」时
                # imported_files 会被覆盖成 0，但归属行仍应显示旧库导入的 N 张。
                try:
                    prev_legacy = int(marker.get("legacy_imported_files") or 0)
                except (TypeError, ValueError):
                    prev_legacy = 0
                marker["legacy_imported_files"] = prev_legacy + images
                marker["legacy_imported_at"] = _now()
            else:
                marker.setdefault("source", "empty")
            marker.setdefault("files", 0)
            marker.setdefault("skipped", 0)
            marker.setdefault("at", _now())
            _write_json_atomic(private / MARKER_NAME, marker)
            _LAST_ERROR.pop(acct, None)
            out.update(ok=True, already=(copied == 0 and entries_added == 0),
                       copied=copied, skipped=skipped, entries_added=entries_added,
                       imported_files=images, imported_entries=entries_added)
            log.info("账号 %s 表情库已从%s导入：复制 %d 个文件（%d 张图）、"
                     "新增 %d 条索引（跳过 %d 个已存在文件） -> %s",
                     acct, "旧项目" if origin == "legacy" else "共享库",
                     copied, images, entries_added, skipped, private)
            return out
        except Exception as e:                         # noqa: BLE001 - 页面需要看到真实原因
            msg = "%s: %s" % (type(e).__name__, e)
            _LAST_ERROR[acct] = msg
            out["error"] = msg
            log.warning("账号 %s 从共享库导入失败: %s", acct, msg)
            return out


def import_legacy(account_id: str, *, base_dir=".") -> dict:
    """迁移期首次访问的自动导入：从旧项目共享 stickers/ 复制一次到本号。

    与 import_shared 同一套复制/合并/加锁逻辑，只是 origin=legacy，
    并在 .bootstrap.json 写 source=legacy / mode=imported_legacy。
    旧项目目录始终只读（不删、不改）。
    """
    base = _base(base_dir)
    return import_shared(account_id, base_dir=base, source=_shared_dir(base),
                         origin="legacy")


def _needs_legacy_import(private: Path, shared: Path, fallback: bool) -> bool:
    """本号私有库为空 + 该号是 legacy 继承者 + 旧共享库有图 -> 需要自动导入一次。

    · 显式 reset 过的空库不自动导入（尊重用户的「清空重建」）；
    · 已经导入过（marker source=legacy / mode=imported_legacy / imported_at）不重复；
    · 只有旧共享库有图才导入（0 张图时导入没有意义）。
    """
    if not fallback:
        return False
    if has_manifest(private):
        marker = _read_marker(private)
        mode = _clean(marker.get("mode"))
        if mode == "reset":
            return False
        if _clean(marker.get("source")) == LEGACY_IMPORT_SOURCE or mode == LEGACY_IMPORT_MODE:
            return False
        if _clean(marker.get("imported_at")):
            return False
        try:
            imported = int(marker.get("imported_files") or 0)
        except (TypeError, ValueError):
            imported = 0
        if imported > 0:
            return False
        if _count_images(private) > 0:
            return False
    if not has_manifest(shared):
        return False
    return _count_images(shared) > 0


def reset(account_id: str, *, base_dir=".") -> dict:
    """把本号表情库清空为空库（保留目录、写回空 manifest；只动本号私有层）。

    绝不触碰旧项目共享库 / 旧按号目录；也不删除目录本身。
    返回：{ok, removed, created, path, marker, error}
    """
    acct = _clean(account_id)
    _base(base_dir)                                           # 兼容旧签名
    out = {"ok": False, "removed": 0, "created": False, "path": "", "marker": "",
           "error": "", "account_id": acct}
    if not acct:
        out["error"] = "没有账号上下文"
        return out
    private = _private_dir(acct)
    if private is None:
        out["error"] = "账号 id 不合法（不能清空私有表情目录）"
        return out
    out["path"] = str(private)
    out["marker"] = str(private / MARKER_NAME)
    try:
        account_dir = _prepare_private(acct, private)
    except (AssetError, OSError, ValueError) as e:
        out["error"] = "准备私有表情目录失败: %s" % e
        return out

    with _locked_library(account_dir, private) as got:
        if not got:
            out["error"] = "另一个表情库操作正在进行（拿不到锁）"
            return out
        try:
            private.mkdir(parents=True, exist_ok=True)
            # 先写空 manifest（fail-closed：即使随后删文件失败，索引已经是空库）
            for name in MANIFEST_FILES:
                _write_json_atomic(private / name, [])
            removed = 0
            for child in list(private.iterdir()):
                if child.name in MANIFEST_FILES or child.name == MARKER_NAME:
                    continue
                if child.is_symlink() or child.is_file():
                    child.unlink()
                    removed += 1
                elif child.is_dir():
                    removed += sum(1 for _ in child.rglob("*"))
                    shutil.rmtree(child)
            marker = {
                "schema": MARKER_SCHEMA,
                "account_id": acct,
                "mode": "reset",
                "source": "empty",
                "files": 0,
                "skipped": 0,
                "bytes": 0,
                "at": _now(),
                "reset_at": _now(),
                "reset_removed": removed,
            }
            _write_json_atomic(private / MARKER_NAME, marker)
            _LAST_ERROR.pop(acct, None)
            out.update(ok=True, removed=removed, created=True)
            log.warning("账号 %s 表情库已清空重建为空库：%s（移除 %d 项）",
                        acct, private, removed)
            return out
        except Exception as e:                         # noqa: BLE001
            msg = "%s: %s" % (type(e).__name__, e)
            _LAST_ERROR[acct] = msg
            out["error"] = msg
            log.warning("账号 %s 清空表情库失败: %s", acct, msg)
            return out


def resolve(account_id="", *, base_dir=".", allow_bootstrap: bool = True,
            legacy_fallback=None) -> dict:
    """解析该账号实际使用的表情库目录（有账号时优先真按号）。

    legacy_fallback：None -> 默认 False（不回退旧项目）；True -> 迁移期旧读取顺序。
    返回结构见 _info。不会抛：异常都回落到旧路径/共享（页面不因表情库挂掉）。
    """
    base = _base(base_dir)
    acct = _clean(account_id)
    shared = _shared_dir(base)
    if not acct:
        # 默认启动 / 无账号：与迁移前逐字节相同（共享 stickers/，不复制、不建目录）
        return _info("", shared, source="shared", legacy=True)

    fallback = _fallback_enabled(legacy_fallback)
    shared_ok = has_manifest(shared)
    try:
        private = _private_dir(acct)
    except Exception:                                        # noqa: BLE001
        private = None
    if private is None:

        try:
            r = _resolve_path(acct, "stickers", base_dir=str(base))
            path = Path(r["path"])
            # 路径统一（任务 A）：resolve 显式给出 source；旧版只靠 legacy 布尔推断
            _src = str(r.get("source") or "")
            if _src in ("legacy_account", "legacy_public"):
                src = "shared" if _src == "legacy_public" else "legacy_account"
            else:
                src = "shared" if r["legacy"] else "legacy_account"
            return _info(acct, path, source=src, legacy=bool(r["legacy"]),
                         can_import_shared=False, can_reset=False)
        except (AssetError, ValueError, OSError) as e:
            return _info(acct, shared, source="shared", legacy=True, error=str(e))

    if has_manifest(private):
        # 本号私有一旦有 manifest（包括用户显式清空后的空库）就永远优先，不再回退旧项目。
        # 但 legacy 继承者若私有库是空的（旧版建的空库 / 首次导入失败留下的空库），
        # 首次访问自动从旧共享库导入一次；导入后仍是私有层，不再回退。
        if allow_bootstrap and _needs_legacy_import(private, shared, fallback):
            result = import_legacy(acct, base_dir=base)
            if result.get("ok"):
                return _info(acct, private, source="private", legacy=False,
                             bootstrap=result, can_import_shared=shared_ok,
                             can_reset=True, fallback=fallback)

            return _info(acct, private, source="private", legacy=False,
                         bootstrap=result, can_import_shared=shared_ok,
                         can_reset=True, fallback=fallback,
                         error=_clean(result.get("error")))
        return _info(acct, private, source="private", legacy=False,
                     can_import_shared=shared_ok, can_reset=True,
                     fallback=fallback)

    if fallback:
        legacy = _legacy_account_dir(acct, base)
        if legacy is not None and has_manifest(legacy):
            # 迁移期：旧按号目录本来就是这个号的数据，原样只读（不复制）
            return _info(acct, legacy, source="legacy_account", legacy=False,
                         can_import_shared=shared_ok, can_reset=False,
                         fallback=True)
        if shared_ok:
            # legacy 继承者首次访问：自动从旧共享库导入一次（复制到本号私有层）
            if allow_bootstrap and _needs_legacy_import(private, shared, fallback):
                result = import_legacy(acct, base_dir=base)
                if result.get("ok") and has_manifest(private):
                    return _info(acct, private, source="private", legacy=False,
                                 bootstrap=result, can_import_shared=shared_ok,
                                 can_reset=True, fallback=fallback)
                # 导入失败：不假装成功，退回旧共享库只读并带 error（下次访问会重试）
                return _info(acct, shared, source="shared", legacy=True,
                             can_import_shared=True, can_reset=False,
                             fallback=True, error=_clean(result.get("error")))
            # 迁移期兼容：旧共享目录没有图 / 非继承者 -> 仍然只读旧项目
            return _info(acct, shared, source="shared", legacy=True,
                         can_import_shared=True, can_reset=False,
                         fallback=True)

    if allow_bootstrap:
        result = bootstrap(acct, base_dir=base)
        if result.get("ok") and has_manifest(private):
            return _info(acct, private, source="private", legacy=False,
                         bootstrap=result, can_import_shared=shared_ok,
                         can_reset=True, fallback=fallback)
        # 建空库失败：不回落旧项目（默认语义就是读空库），如实带出错误让页面重试
        return _info(acct, private, source="private", legacy=False,
                     can_bootstrap=True, bootstrap=result,
                     can_import_shared=shared_ok, can_reset=private.is_dir(),
                     fallback=fallback, error=_clean(result.get("error")))

    # describe 等只读调用：不建目录，路径仍指向本号私有层
    return _info(acct, private, source="private", legacy=False,
                 can_bootstrap=True, can_import_shared=shared_ok,
                 can_reset=private.is_dir(), fallback=fallback)


def describe(account_id="", *, base_dir=".", folder=None, legacy_fallback=None) -> dict:

    base = _base(base_dir)
    info = resolve(account_id, base_dir=base, allow_bootstrap=False,
                   legacy_fallback=legacy_fallback)
    if folder is None:
        return info
    p = Path(folder)
    acct = _clean(account_id)
    private = _private_dir(acct) if acct else None
    legacy = _legacy_account_dir(acct, base) if acct else None
    shared = _shared_dir(base)
    if private is not None and (p == private or is_within(private, p)):
        source = "private"
    elif legacy is not None and (p == legacy or is_within(legacy, p)):
        source = "legacy_account"
    elif p == shared:
        source = "shared"
    else:
        source = "external"
    private_ok = private is not None and has_manifest(private)
    shared_ok = has_manifest(shared)
    # 旧按号回退（legacy_account）不给“从共享库导入”：那会把私有库建出来并遮住旧按号目录，
    # 属于单向切换；迁移旧按号目录不在本次范围（见 docs 的边界）。
    can_import = bool(acct and shared_ok and private is not None
                      and source in ("private", "shared"))
    can_reset = bool(acct and private is not None and source == "private" and p.is_dir())
    can_bootstrap = bool(acct and private is not None and not private_ok
                         and source != "external")
    return _info(acct, p, source=source,
                 legacy=(source not in ("private", "legacy_account")),
                 can_bootstrap=can_bootstrap,
                 can_import_shared=can_import, can_reset=can_reset,
                 error=info.get("error", ""), fallback=info.get("fallback", False))


__all__ = [
    "DEFAULT_LEGACY_FALLBACK", "IMAGE_EXTS", "LEGACY_IMPORT_MODE",
    "LEGACY_IMPORT_SOURCE", "MANIFEST_FILES", "MARKER_NAME",
    "MARKER_SCHEMA", "STICKER_BLOCKS", "bootstrap", "describe", "has_manifest",
    "import_legacy", "import_shared", "legacy_fallback_for_account",
    "legacy_fallback_from_config", "manifest_names", "reset",
    "resolve",
]
