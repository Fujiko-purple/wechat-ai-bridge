# -*- coding: utf-8 -*-

from __future__ import annotations

import argparse
import copy
import json
import logging
import math
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterable, Optional

import yaml

from .paths import (
    DATA_ROOT_ENV,
    PRIVATE_KINDS,
    V2_ROOT,
    AssetError,
    accounts_registry_path,
    accounts_root,
    assert_writable,
    data_root,
    is_valid_account_id,
    legacy_public_paths,
    private_paths,
    resolve,
    shared_paths,
)
from .registry import Registry

log = logging.getLogger("accounts.private")

# v2 项目根从 accounts.paths 引入（private.V2_ROOT 仍然可用，避免两处常量漂移）。

#: 共享模型池路径可用环境变量覆盖（相对路径按 **data root** 解析，不按 base_dir）。
SHARED_AI_SETTINGS_ENV = "WXBOT_SHARED_AI_SETTINGS"

#: 数值范围（阶段 3 审计 P9：数据层也做基本合法性，别把 0 / -1 写进生产配置）。
TEMPERATURE_MIN, TEMPERATURE_MAX = 0.0, 2.0
MAX_TOKENS_MIN, MAX_TOKENS_MAX = 1, 10_000_000

#: 账号层允许覆盖的键（附录 E 的 Q3：模型名 / 温度 / 最大 token / 推理档位）。
#: active_provider 与 active_model 是「模型名」的完整表达：不带上家，跨服务商换模型会指错。
OVERRIDE_KEYS = ("active_provider", "active_model", "temperature", "max_tokens", "reasoning_effort")

#: 一键共享只推这几个键（服务商列表/搜索/故障转移链属于全局基础设施，不按号推）。
PUSH_KEYS = OVERRIDE_KEYS

#: 内置默认：**只保证键存在**，数值是代码兜底占位（生产以全局层为准）。
#: 依据：llm/brain.py 的 __init__ 默认值（temperature 0.8 / max_tokens 500 /
#: image_temperature 0.2 / image_max_tokens 800）；ttfb_timeout 15s 是模块默认。
BUILTIN_AI_SETTINGS = {
    "providers": [],
    "active_provider": "",
    "active_model": "",
    "reasoning_effort": "",
    "temperature": 0.8,
    "max_tokens": 500,
    "image_temperature": 0.2,
    "image_max_tokens": 800,
    "search": {},
    "aux": {},
    "failover": {},
    "ttfb_timeout": 15.0,
}

#: 首次初始化的人设模板（data/shared/templates/persona/default.md 不存在时用它）。
#: 刻意保持中性、不写死任何账号的名字 —— 名字属于 identity.json（后续阶段）。
DEFAULT_PERSONA_TEMPLATE = """# 人设（账号私有）

> 本文件由 accounts.private.AccountAssets.ensure() 首次创建，之后归这个账号所有。
> 模板只在首次初始化时复制一次；改模板不会改已初始化的人设（设计 §6.1）。

你是这个微信号在群里的聊天机器人。请按下面的设定说话：

- 语气：自然、简短，像群友聊天，不用客服腔。
- 边界：不冒充群友、不编造没见过的事、不主动索要隐私。
- 记忆：群里的公共记忆可以共享；你自己的私有记忆只属于当前账号。

（把这里换成你想要的完整人设。群级覆盖放 overrides/<群 id>/persona.md，后续阶段实现。）
"""

STICKER_SELECTION_SCHEMA = "stickers.selection.v1"
GROUPS_SCHEMA = "groups.v1"

#: 表情选择默认值（空选择 = 不发表情；不借别的号）。
DEFAULT_STICKER_SELECTION = {
    "schema": STICKER_SELECTION_SCHEMA,
    "enabled": True,
    "ids": [],
    "tags": [],
    "blacklist": [],
}


# AssetError 定义在 accounts.paths（路径守卫与资产读写共用），这里导入后重新导出：
#   from accounts.private import AssetError   # 仍然可用
#   from accounts.paths   import AssetError   # 也可用


# ====================================================================== 基础读写
def _as_base_dir(base_dir=None) -> Path:
    return Path(base_dir) if base_dir is not None else V2_ROOT


def _read_text(path, label: str) -> str:
    p = Path(path)
    try:
        return p.read_text(encoding="utf-8-sig")
    except UnicodeError as e:                                  # P7：坏编码也要 AssetError
        raise AssetError("读%s失败（不是合法 UTF-8）: %s (%s)" % (label, p, e)) from e
    except OSError as e:
        raise AssetError("读%s失败: %s (%s)" % (label, p, e)) from e


def _read_json(path, label: str) -> dict:
    """读 JSON 对象。文件不存在 -> {}；空文件 -> {}（支持「空 override = 完全继承」）。"""
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    except UnicodeError as e:                                  # P7：坏编码也要 AssetError
        raise AssetError("读%s失败（不是合法 UTF-8）: %s (%s)" % (label, p, e)) from e
    except OSError as e:
        raise AssetError("读%s失败: %s (%s)" % (label, p, e)) from e
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except Exception as e:                                     # noqa: BLE001
        raise AssetError("%s不是合法 JSON: %s (%s)" % (label, p, e)) from e
    if not isinstance(data, dict):
        raise AssetError("%s顶层必须是对象: %s" % (label, p))
    return data


def _atomic_write_text(path, text: str, *, explicit: bool = False) -> Path:

    target = Path(path)
    assert_writable(target, explicit=explicit)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix="." + target.name + "-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        last = None
        for i in range(12):
            try:
                os.replace(tmp, str(target))
                return target
            except PermissionError as e:                       # WinError 5：目标被占用
                last = e
                time.sleep(0.05 * (i + 1))
        try:                                                   # 兜底：就地写，绝不丢用户编辑
            with open(str(target), "w", encoding="utf-8", newline="") as f:
                f.write(text)
            os.unlink(tmp)
            return target
        except OSError:
            raise last if last is not None else AssetError("写文件失败: %s" % target)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _dump_json(data) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _dump_yaml(data) -> str:
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)


def _normalize_text(text) -> str:
    if not isinstance(text, str):
        raise AssetError("正文必须是 str，收到 %s" % type(text).__name__)
    return text if text.endswith("\n") else text + "\n"


def _ensure_dir(path) -> Path:
    """建目录（先过写守卫，与 _atomic_write_text 同一套允许根）。"""
    p = Path(path)
    assert_writable(p)
    p.mkdir(parents=True, exist_ok=True)
    return p


# ====================================================================== 密钥脱敏
#: 需要脱敏的键名（providers[].api_key / search.api_key / token / secret ...）。
#: 注意 `max_tokens` 不匹配（以 "tokens" 结尾，不是 "token"）。
SECRET_KEY_RE = re.compile(
    r"(api_?key|access_?key|secret|token|password|passwd|credential|authorization|_key)$",
    re.I,
)

#: 引用型值（env:/vault:/file:/$VAR）不是密钥本体，原样显示。
_SECRET_REF_PREFIXES = ("env:", "vault:", "file:", "op:", "$")


def mask_secret(value):
    """把密钥值脱敏成 `sk-****abcd`。

    · env:/vault:/file:/$VAR 是引用不是密钥本体 -> 原样保留；
    · <= 4 字符 -> `****`；5-11 字符 -> `****` + 末 2 位（不暴露大部分字符）；
    · >= 12 字符 -> 前 3 + `****` + 末 4（审计报告建议的 `sk-****abcd` 形状）。
    """
    if not isinstance(value, str):
        return "****"
    s = value.strip()
    if not s:
        return value
    if s.lower().startswith(_SECRET_REF_PREFIXES):
        return value
    if len(s) <= 4:
        return "****"
    if len(s) < 12:
        return "****" + s[-2:]
    return s[:3] + "****" + s[-4:]


def _redact_walk(value, path: str, out_paths: list):
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            kp = "%s.%s" % (path, key) if path else str(key)
            if isinstance(item, str) and item.strip() and SECRET_KEY_RE.search(str(key)):
                masked = mask_secret(item)
                out[key] = masked
                if masked != item:                             # env:/vault: 引用不算被脱敏
                    out_paths.append(kp)
            else:
                out[key] = _redact_walk(item, kp, out_paths)
        return out
    if isinstance(value, list):
        return [_redact_walk(item, "%s[%d]" % (path, i), out_paths)
                for i, item in enumerate(value)]
    return copy.deepcopy(value)


def redact_secrets(data):
    """返回 (脱敏副本, 被脱敏的字段路径列表)。`_resolve` 元信息原样保留（不含密钥）。"""
    if not isinstance(data, dict):
        return data, []
    meta = data.get("_resolve")
    redacted = []
    out = _redact_walk({k: v for k, v in data.items() if k != "_resolve"}, "", redacted)
    if meta is not None:
        out["_resolve"] = copy.deepcopy(meta)
    return out, redacted


# ====================================================================== 校验
def _validate_ai_override(data, *, allow_unknown: bool = False):
    """校验并归一化 override。返回 (clean, ignored_unknown_keys)。

    None 一律视为「删除该覆盖」，不写进 clean；未知键要么忽略（allow_unknown=True），
    要么直接报错（写路径默认严格，防止把拼错的键静默吞掉）。
    """
    if not isinstance(data, dict):
        raise AssetError("账号模型 override 必须是 JSON 对象，收到 %s" % type(data).__name__)
    clean = {}
    ignored = []
    for key, value in data.items():
        k = str(key)
        if k not in OVERRIDE_KEYS:
            if allow_unknown:
                ignored.append(k)
                continue
            raise AssetError("账号模型 override 不允许的键: %s（允许: %s）"
                             % (k, ", ".join(OVERRIDE_KEYS)))
        if value is None:
            continue
        if k in ("active_provider", "active_model", "reasoning_effort"):
            if not isinstance(value, str):
                raise AssetError("%s 必须是字符串，收到 %s" % (k, type(value).__name__))
            clean[k] = value.strip()
        elif k == "temperature":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise AssetError("temperature 必须是数字，收到 %s" % type(value).__name__)
            f = float(value)
            if not math.isfinite(f):
                raise AssetError("temperature 必须是有限数字")
            if not (TEMPERATURE_MIN <= f <= TEMPERATURE_MAX):
                raise AssetError("temperature 超出范围 [%g, %g]: %r"
                                 % (TEMPERATURE_MIN, TEMPERATURE_MAX, value))
            clean[k] = f
        elif k == "max_tokens":
            if isinstance(value, bool) or not isinstance(value, int):
                raise AssetError("max_tokens 必须是整数，收到 %s" % type(value).__name__)
            if not (MAX_TOKENS_MIN <= value <= MAX_TOKENS_MAX):
                raise AssetError("max_tokens 超出范围 [%d, %d]: %r"
                                 % (MAX_TOKENS_MIN, MAX_TOKENS_MAX, value))
            clean[k] = int(value)
    return clean, ignored


def _validate_sticker_selection(data) -> dict:
    if not isinstance(data, dict):
        raise AssetError("表情选择必须是 JSON 对象，收到 %s" % type(data).__name__)
    allowed = set(DEFAULT_STICKER_SELECTION)
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise AssetError("表情选择不允许的键: %s（允许: %s）"
                         % (", ".join(unknown), ", ".join(sorted(allowed))))
    out = copy.deepcopy(DEFAULT_STICKER_SELECTION)
    if "schema" in data:
        if not isinstance(data["schema"], str) or not data["schema"].strip():
            raise AssetError("表情选择 schema 必须是非空字符串")
        out["schema"] = data["schema"].strip()
    if "enabled" in data:
        if not isinstance(data["enabled"], bool):
            raise AssetError("表情选择 enabled 必须是 bool")
        out["enabled"] = data["enabled"]
    for key in ("ids", "tags", "blacklist"):
        if key not in data:
            continue
        value = data[key]
        if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
            raise AssetError("表情选择 %s 必须是字符串列表" % key)
        out[key] = list(value)
    return out


def _normalize_groups(data) -> list:
    """groups.yaml 归一化：支持 [..] 或 {schema, groups:[..]}；条目可为 str 或对象。

    对象里接受 id 作为 group_id 的别名（兼容 accounts.json 的 groups[].id），
    归一化后**只保留 group_id**，避免两个键各说一套。
    """
    if data is None:
        return []
    if isinstance(data, dict):
        if "groups" in data:
            data = data["groups"]
        elif "group_id" in data or "id" in data:
            data = [data]
        else:
            raise AssetError("groups.yaml 顶层必须是列表，或 {schema, groups: [...]}")
    if not isinstance(data, list):
        raise AssetError("groups.yaml 的 groups 必须是列表，收到 %s" % type(data).__name__)

    out = []
    seen = set()
    for idx, item in enumerate(data):
        if isinstance(item, str):
            gid = item.strip()
            if not gid:
                raise AssetError("groups.yaml 第 %d 项群 id 为空" % (idx + 1))
            entry = {"group_id": gid}
        elif isinstance(item, dict):
            entry = dict(item)
            gid = entry.get("group_id")
            alias = entry.get("id")
            if gid is not None and alias is not None \
                    and str(gid).strip() != str(alias).strip():
                raise AssetError("groups.yaml 第 %d 项的 group_id 与 id 不一致" % (idx + 1))
            if gid is None:
                gid = alias
            entry.pop("id", None)                              # 归一化后只保留 group_id
            if not isinstance(gid, str) or not gid.strip():
                raise AssetError("groups.yaml 第 %d 项缺少非空 group_id" % (idx + 1))
            gid = gid.strip()
            entry["group_id"] = gid
            if "alias" in entry and not isinstance(entry["alias"], str):
                raise AssetError("groups.yaml 第 %d 项 alias 必须是字符串" % (idx + 1))
            for bkey in ("enabled", "sandbox"):
                if bkey in entry and not isinstance(entry[bkey], bool):
                    raise AssetError("groups.yaml 第 %d 项 %s 必须是 bool" % (idx + 1, bkey))
        else:
            raise AssetError("groups.yaml 第 %d 项必须是字符串或对象" % (idx + 1))
        if gid in seen:
            raise AssetError("groups.yaml 群重复: %s" % gid)
        seen.add(gid)
        out.append(entry)
    return out


# ====================================================================== 资产入口
class AccountAssets:
    """一个账号的私有资产读写入口。

    用法::

        a = AccountAssets("wxid_demo005")
        a.ensure()                       # 首次初始化（persona/override/stickers/groups）
        a.read_persona()                 # {"text","source","legacy","configured",...}
        a.write_persona("...")           # 原子写
        a.read_groups() / a.write_groups([...])
        a.read_stickers() / a.write_stickers({...})
        a.read_ai_override() / a.write_ai_override({...})
        a.memory_db_path()               # 只给路径；本阶段不建库

    所有路径由 accounts.paths.private_paths() 产出；本类不自己拼目录。
    """

    def __init__(self, account_id: str, base_dir=None, *, template_path=None):
        # base_dir 只是 **legacy 只读根**（旧项目根 / 迁移期目录）——私有层路径固定走 data root。
        self.base_dir = _as_base_dir(base_dir)
        try:
            self.account_id = str(account_id if account_id is not None else "").strip()
            self._paths = private_paths(self.account_id)
        except ValueError as e:
            raise AssetError(str(e)) from e
        self.template_path = Path(template_path) if template_path else None

    # ---------- 路径 ----------
    @property
    def dir(self) -> Path:
        return self._paths["private_persona"].parent

    def path(self, kind: str) -> Path:
        if kind not in PRIVATE_KINDS:
            raise ValueError("未知私有资产类型: %s（可选: %s）" % (kind, ",".join(PRIVATE_KINDS)))
        return self._paths[kind]

    def exists(self) -> bool:
        return self.dir.is_dir()

    # ---------- 初始化 ----------
    def _template(self, template_path=None):
        if template_path is not None:
            p = Path(template_path)
            if not p.is_file():
                raise AssetError("人设模板不存在: %s" % p)
            return _normalize_text(_read_text(p, "人设模板")), str(p)
        shared = shared_paths()["persona_templates"] / "default.md"
        if shared.is_file():
            return _normalize_text(_read_text(shared, "人设模板")), str(shared)
        return DEFAULT_PERSONA_TEMPLATE, ""

    def ensure(self, *, template_path=None, overwrite: bool = False) -> dict:
        """首次初始化（幂等）。已存在的资产默认不覆盖（overwrite=True 才重写）。

        创建：账号目录、stickers/ 目录、persona.md（模板快照）、ai_settings.override.json（{}）、
        stickers/selection.json（空选择）、groups.yaml（空列表）。
        **不创建 memory.db**（可选资产，本阶段不建库）。
        """
        text, template_source = self._template(template_path if template_path is not None
                                               else self.template_path)
        _ensure_dir(self.dir)                                  # 写守卫 + mkdir
        _ensure_dir(self.path("private_stickers"))

        created = []
        kept = []

        def _write_if_needed(kind: str, payload: str, label: str) -> None:
            p = self.path(kind)
            if p.exists() and not p.is_file():
                raise AssetError("私有资产路径被非文件占用: %s" % p)
            if p.is_file() and not overwrite:
                kept.append(label)
                return
            _atomic_write_text(p, payload)
            created.append(label)

        _write_if_needed("private_persona", text, "persona")
        _write_if_needed("private_ai_override", "{}\n", "ai_override")
        _write_if_needed("private_stickers_selection",
                         _dump_json(copy.deepcopy(DEFAULT_STICKER_SELECTION)), "stickers")
        _write_if_needed("private_groups",
                         _dump_yaml({"schema": GROUPS_SCHEMA, "groups": []}), "groups")
        return {
            "account_id": self.account_id,
            "dir": str(self.dir),
            "data_root": str(data_root()),
            "base_dir": str(self.base_dir),
            "created": created,
            "kept": kept,
            "overwrite": bool(overwrite),
            "template": template_source,
            "paths": {k: str(v) for k, v in self._paths.items()},
        }

    # ---------- 人设 ----------
    def read_persona(self, *, allow_legacy: bool = True) -> dict:
        """读人设。优先级：私有层 > 旧按号文件 > 旧公共文件 > 模板（未配置）。

        source 取值：
          private        私有层（唯一权威）
          legacy_account 迁移期旧按号文件 data/persona.<id>.md
          legacy_public  迁移期旧公共文件 data/persona.md（**不是别的账号的私有文件**）
          template       都没有 -> 返回模板文本，configured=False（明确「未配置」）
        """
        private = self.path("private_persona")
        if private.exists() and not private.is_file():
            raise AssetError("人设路径被非文件占用: %s" % private)
        if private.is_file():
            return {"text": _read_text(private, "人设"), "path": str(private),
                    "source": "private", "legacy": False, "exists": True,
                    "configured": True, "needs_setup": False}
        if allow_legacy:
            r = resolve(self.account_id, "persona", base_dir=self.base_dir)
            legacy_path = Path(r["path"])
            if legacy_path.is_file():
                # 路径统一（任务 A）：resolve 现在会显式给出 source（private/legacy_account/
                # legacy_public/default）；旧版只能靠 legacy 布尔推断，遇到「旧按号文件」
                # 会误判成 legacy_public。优先用 source，缺失时才回退老推断（兼容旧调用）。
                source = str(r.get("source") or "")
                if source not in ("private", "legacy_account", "legacy_public"):
                    source = "legacy_public" if r["legacy"] else "legacy_account"
                log.info("账号 %s 人设回落旧文件（%s）: %s", self.account_id, source, legacy_path)
                return {"text": _read_text(legacy_path, "人设"), "path": str(legacy_path),
                        "source": source, "legacy": True, "exists": True,
                        "configured": True, "needs_setup": False}
        text, template_source = self._template(self.template_path)
        return {"text": text, "path": str(private), "source": "template",
                "legacy": False, "exists": False, "configured": False,
                "needs_setup": True, "template": template_source}

    def write_persona(self, text: str) -> Path:
        return _atomic_write_text(self.path("private_persona"), _normalize_text(text))

    # ---------- 模型 override ----------
    def read_ai_override(self) -> dict:
        """读账号 override 的原始对象（不校验未知键；坏 JSON 抛 AssetError）。"""
        return _read_json(self.path("private_ai_override"), "账号模型 override")

    def write_ai_override(self, data: dict, *, allow_unknown: bool = False) -> dict:
        """写 override（严格模式：未知键报错；None 视为删除）。返回写入后的 clean 对象。"""
        clean, ignored = _validate_ai_override(data, allow_unknown=allow_unknown)
        if ignored:
            log.warning("忽略账号 %s override 的未知键: %s", self.account_id, ignored)
        _atomic_write_text(self.path("private_ai_override"), _dump_json(clean))
        return clean

    def update_ai_override(self, patch: dict) -> dict:
        """增量改 override（patch 里值为 None 表示删掉该键）。保留文件里的未知键。"""
        if not isinstance(patch, dict):
            raise AssetError("override 补丁必须是 dict")
        current = self.read_ai_override()
        for key, value in patch.items():
            if key not in OVERRIDE_KEYS:
                raise AssetError("账号模型 override 不允许的键: %s（允许: %s）"
                                 % (key, ", ".join(OVERRIDE_KEYS)))
            if value is None:
                current.pop(key, None)
                continue
            clean, _ = _validate_ai_override({key: value})
            current[key] = clean[key]
        _atomic_write_text(self.path("private_ai_override"), _dump_json(current))
        return current

    def clear_ai_override(self) -> Path:
        return _atomic_write_text(self.path("private_ai_override"), "{}\n")

    # ---------- 表情选择 ----------
    def read_stickers(self) -> dict:
        p = self.path("private_stickers_selection")
        if not p.is_file():
            return copy.deepcopy(DEFAULT_STICKER_SELECTION)
        return _validate_sticker_selection(_read_json(p, "表情选择"))

    def write_stickers(self, selection: dict) -> dict:
        clean = _validate_sticker_selection(selection)
        _atomic_write_text(self.path("private_stickers_selection"), _dump_json(clean))
        return clean

    # ---------- 群列表 ----------
    def read_groups(self) -> list:
        p = self.path("private_groups")
        if not p.is_file():
            return []
        try:
            raw = yaml.safe_load(_read_text(p, "群列表"))
        except yaml.YAMLError as e:
            raise AssetError("groups.yaml 不是合法 YAML: %s (%s)" % (p, e)) from e
        return _normalize_groups(raw)

    def write_groups(self, groups) -> list:
        clean = _normalize_groups(groups)
        _atomic_write_text(self.path("private_groups"),
                           _dump_yaml({"schema": GROUPS_SCHEMA, "groups": clean}))
        return clean

    # ---------- 私有记忆（只给路径） ----------
    def memory_db_path(self, *, create_parent: bool = False) -> Path:
        p = self.path("private_memory")
        if create_parent:
            _ensure_dir(p.parent)
        return p

    # ---------- 概览（给 UI/诊断用） ----------
    def snapshot(self) -> dict:
        persona = self.read_persona()
        override = self.read_ai_override()
        stickers = self.read_stickers()
        groups = self.read_groups()
        return {
            "account_id": self.account_id,
            "dir": str(self.dir),
            "exists": self.exists(),
            "assets": {
                "persona": {
                    "path": persona["path"], "exists": persona["exists"],
                    "source": persona["source"], "legacy": persona["legacy"],
                    "configured": persona["configured"],
                },
                "ai_override": {
                    "path": str(self.path("private_ai_override")),
                    "exists": self.path("private_ai_override").is_file(),
                    "keys": sorted(override),
                },
                "stickers": {
                    "path": str(self.path("private_stickers_selection")),
                    "exists": self.path("private_stickers_selection").is_file(),
                    "enabled": stickers["enabled"], "count": len(stickers["ids"]),
                },
                "groups": {
                    "path": str(self.path("private_groups")),
                    "exists": self.path("private_groups").is_file(),
                    "count": len(groups),
                },
                "memory_db": {
                    "path": str(self.path("private_memory")),
                    "exists": self.path("private_memory").is_file(),
                },
            },
        }


def ensure_account_layout(account_id: str, *, base_dir=None, template_path=None,
                          overwrite: bool = False) -> dict:
    """AccountAssets(...).ensure() 的函数式便捷入口。"""
    return AccountAssets(account_id, base_dir, template_path=template_path).ensure(
        overwrite=overwrite)


# ====================================================================== 共享模型池
def _shared_target_is_explicit(global_path=None) -> bool:
    """目标是不是调用方**显式指定**的（--global-path / WXBOT_SHARED_AI_SETTINGS）。

    显式目标允许在 data root 之外（运维自己的文件），但仍过写守卫：旧项目根与
    legacy `data/ai_settings.json` 永远只读（阶段 3 审计 R2）。
    """
    if global_path is not None and str(global_path).strip():
        return True
    return bool((os.environ.get(SHARED_AI_SETTINGS_ENV) or "").strip())


def shared_ai_settings_path(base_dir=None, global_path=None) -> Path:
    """全局层（共享模型池）路径：显式参数 > 环境变量 > `<data root>/shared/ai_settings.json`。

    · 相对路径按 **data root** 解析（不再按 base_dir / 当前工作目录）；
    · `base_dir` 仅为兼容旧调用保留，不参与（写层与 legacy 读根解耦，审计 P1）。
    """
    root = data_root()
    if global_path is not None and str(global_path).strip():
        p = Path(str(global_path).strip()).expanduser()
        return p if p.is_absolute() else root / p
    env = (os.environ.get(SHARED_AI_SETTINGS_ENV) or "").strip()
    if env:
        p = Path(env).expanduser()
        return p if p.is_absolute() else root / p
    return shared_paths()["ai_settings"]


def legacy_ai_settings_path(base_dir=None) -> Path:
    """迁移前全局文件 data/ai_settings.json（只读兜底；本模块永不写它）。"""
    return legacy_public_paths(_as_base_dir(base_dir))["ai_settings"]


def read_ai_settings_file(path) -> dict:
    """读任意 ai_settings JSON（文件不存在 -> {}；坏文件抛 AssetError）。"""
    return _read_json(Path(path), "模型设置")


def load_global_ai_settings(*, base_dir=None, global_path=None,
                            allow_legacy: bool = True) -> dict:
    """读全局层，返回 {data, path, source, legacy, exists}。

    source:
      shared   读到 data/shared/ai_settings.json
      legacy   共享池不存在、回落旧 data/ai_settings.json（legacy=True）
      builtin  两层都没有 -> data={}
    显式传 global_path 时**不**回落旧文件（调用方自己指定了源）。
    """
    base = _as_base_dir(base_dir)
    explicit = global_path is not None and str(global_path).strip() != ""
    path = shared_ai_settings_path(base, global_path)
    if path.is_file():
        return {"data": read_ai_settings_file(path), "path": str(path),
                "source": "shared", "legacy": False, "exists": True}
    if allow_legacy and not explicit:
        legacy = legacy_ai_settings_path(base)
        if legacy.is_file():
            return {"data": read_ai_settings_file(legacy), "path": str(legacy),
                    "source": "legacy", "legacy": True, "exists": True}
    return {"data": {}, "path": str(path), "source": "builtin",
            "legacy": False, "exists": False}


def resolve_ai_settings(account_id: str, *, base_dir=None, global_path=None,
                        override_path=None, allow_legacy: bool = True) -> dict:
    """合并出账号的完整模型配置：账号 override > 全局层 > 内置默认（附录 E Q3）。

    返回完整配置 dict，另带一个 _resolve 元信息键（不影响现有配置键）：
      inherited        是否完全跟随全局（没有任何生效的 override）
      sources          {键: override|global|builtin}
      override_keys    实际生效的覆盖键
      ignored_override_keys  文件里存在但不在白名单的键（不静默：列出来）
      override_path / global{path,source,legacy,exists}
    """
    assets = AccountAssets(account_id, base_dir)
    base = assets.base_dir
    g = load_global_ai_settings(base_dir=base, global_path=global_path,
                                allow_legacy=allow_legacy)
    if override_path is not None:
        raw_override = _read_json(Path(override_path), "账号模型 override")
        override_file = Path(override_path)
    else:
        raw_override = assets.read_ai_override()
        override_file = assets.path("private_ai_override")
    clean, ignored = _validate_ai_override(raw_override, allow_unknown=True)

    global_data = {k: copy.deepcopy(v) for k, v in g["data"].items()
                   if not str(k).startswith("_")}
    merged = copy.deepcopy(BUILTIN_AI_SETTINGS)
    merged.update(global_data)
    for key, value in clean.items():
        merged[key] = copy.deepcopy(value)

    sources = {}
    for key in merged:
        if key in clean:
            sources[key] = "override"
        elif key in global_data:
            sources[key] = "global"
        else:
            sources[key] = "builtin"
    merged["_resolve"] = {
        "account_id": assets.account_id,
        "inherited": not bool(clean),
        "sources": sources,
        "override_keys": sorted(clean),
        "ignored_override_keys": sorted(ignored),
        "override_path": str(override_file),
        "global": {
            "path": g["path"], "source": g["source"],
            "legacy": g["legacy"], "exists": g["exists"],
        },
    }
    return merged


# ====================================================================== 一键共享
def account_ids(base_dir=None, registry_path=None) -> list:

    out = []
    rp = Path(registry_path) if registry_path is not None else accounts_registry_path()
    if rp.is_file():
        try:
            for aid in Registry(rp).ids():
                s = str(aid or "").strip()
                if s and s not in out:
                    out.append(s)
        except Exception as e:                                  # noqa: BLE001
            raise AssetError("读账号注册表失败: %s (%s)" % (rp, e)) from e
    root = accounts_root()
    #: 迁移备份（_migrated_old）与点目录不是账号；旧短名目录若已被迁移清单映射走，也不再算账号。
    legacy_aliases = set()
    try:
        from .aliases import migrated_aliases
        legacy_aliases = {str(k).lower() for k in migrated_aliases(rp)}
    except Exception:                                        # noqa: BLE001 - 清单可选
        legacy_aliases = set()
    if root.is_dir():
        try:
            children = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError as e:
            raise AssetError("遍历账号目录失败: %s (%s)" % (root, e)) from e
        for p in children:
            if not p.is_dir() or p.name.startswith((".", "_")):
                continue
            if p.name not in out and p.name.lower() not in legacy_aliases:
                out.append(p.name)
    return out


def push_ai_settings_to_all(account_id: str, *, base_dir=None, registry_path=None,
                            global_path=None, clear_overrides: bool = False,
                            dry_run: bool = False, only: Optional[Iterable[str]] = None,
                            allow_legacy: bool = True) -> dict:

    base = _as_base_dir(base_dir)
    resolved = resolve_ai_settings(account_id, base_dir=base, global_path=global_path,
                                   allow_legacy=allow_legacy)
    target = shared_ai_settings_path(base, global_path)
    explicit = _shared_target_is_explicit(global_path)
    assert_writable(target, explicit=explicit)                 # ① 写守卫（任何写之前）
    if target.is_file():
        base_data = read_ai_settings_file(target)
        base_source = "shared"
    elif allow_legacy and not explicit and legacy_ai_settings_path(base).is_file():
        base_data = read_ai_settings_file(legacy_ai_settings_path(base))
        base_source = "legacy"
    else:
        base_data = {}
        base_source = "new"

    # 全局文件里不该出现 _resolve（那是合并结果的元信息），读进来时先剥掉，防止越滚越大。
    base_data = {k: v for k, v in base_data.items() if not str(k).startswith("_")}
    new_global = copy.deepcopy(base_data)
    pushed = {}
    for key in PUSH_KEYS:
        if key in resolved:
            new_global[key] = copy.deepcopy(resolved[key])
            pushed[key] = copy.deepcopy(resolved[key])

    # ② 枚举 + 全量校验（坏 id 不写、不静默：进 invalid_ids）
    ids = account_ids(base, registry_path)
    if only is not None:
        keep = {str(x) for x in only}
        ids = [aid for aid in ids if aid in keep]
    targets, invalid = {}, []
    for aid in ids:
        if not is_valid_account_id(aid):
            invalid.append(aid)
            continue
        try:
            op = AccountAssets(aid).path("private_ai_override")
            assert_writable(op)
        except AssetError:
            invalid.append(aid)
            continue
        targets[aid] = op
    valid_ids = [aid for aid in ids if aid in targets]

    # ③ 所有目标都校验通过后才开始写
    if not dry_run:
        _atomic_write_text(target, _dump_json(new_global), explicit=explicit)

    cleared, missing, kept = [], [], []
    for aid in valid_ids:
        op = targets[aid]
        if not clear_overrides:
            kept.append(aid)
            continue
        if op.is_file():
            if not dry_run:
                _atomic_write_text(op, "{}\n")
            cleared.append(aid)
        else:
            missing.append(aid)
    return {
        "account_id": str(account_id),
        "global": {"path": str(target), "base_source": base_source,
                   "written": not dry_run, "explicit": explicit,
                   "data_root": str(data_root())},
        "pushed": pushed,
        "accounts": ids,
        "valid_ids": valid_ids,
        "invalid_ids": invalid,
        "cleared": cleared,
        "missing_overrides": missing,
        "kept": kept,
        "dry_run": bool(dry_run),
    }


# ====================================================================== CLI
def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m accounts.private",
                                 description="账号私有层 / 共享模型池（阶段 3 数据层）")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--base-dir", default=None,
                        help="legacy 只读根（旧项目根 / 迁移期目录；默认 v2 根）。"
                             "写操作永远不落这里")
    common.add_argument("--data-root", default=None,
                        help="写根（默认 WXBOT_DATA_ROOT 或 <v2>/data）；私有层/共享层只写这里")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", parents=[common], help="首次初始化账号私有目录（幂等）")
    p.add_argument("--account", required=True)
    p.add_argument("--template", default=None, help="人设模板路径（默认 shared/templates/persona/default.md）")
    p.add_argument("--force", action="store_true", help="覆盖已存在的私有资产（危险）")

    p = sub.add_parser("show", parents=[common], help="打印合并后的完整模型配置（默认脱敏）")
    p.add_argument("--account", required=True)
    p.add_argument("--global-path", default=None)
    p.add_argument("--no-legacy", action="store_true", help="不回落旧 data/ai_settings.json")
    p.add_argument("--show-secret", action="store_true",
                   help="输出明文密钥（默认掩码；危险：会进终端历史/日志）")

    p = sub.add_parser("push", parents=[common], help="一键全部账号共享（当前号 -> 全局层）")
    p.add_argument("--account", required=True)
    p.add_argument("--registry", default=None,
                   help="accounts.json 路径（默认 <data root>/accounts.json）")
    p.add_argument("--global-path", default=None)
    p.add_argument("--clear-overrides", action="store_true", help="清空所有账号的 override")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-legacy", action="store_true")

    p = sub.add_parser("accounts", parents=[common], help="列出账号 id（注册表 + 私有目录）")
    p.add_argument("--registry", default=None)
    return ap


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if getattr(args, "data_root", None):
            os.environ[DATA_ROOT_ENV] = str(args.data_root)
        # --base-dir 只是 legacy 读根：写命令显式给了它 -> 提醒写不会落那里（审计 P1）
        if args.cmd in ("init", "push") and args.base_dir:
            print("[WARN] --base-dir 只用于读取 legacy；写操作固定到 data root: %s"
                  % data_root(), file=sys.stderr)
        if args.cmd == "init":
            report = ensure_account_layout(args.account, base_dir=args.base_dir,
                                           template_path=args.template,
                                           overwrite=args.force)
        elif args.cmd == "show":
            report = resolve_ai_settings(args.account, base_dir=args.base_dir,
                                         global_path=args.global_path,
                                         allow_legacy=not args.no_legacy)
            if args.show_secret:
                # 警告先于输出（审计 P2）：默认掩码，只有显式 --show-secret 才明文
                print("[WARN] --show-secret：以下输出包含明文密钥（api_key 等），"
                      "请勿粘贴到工单/日志/截图。", file=sys.stderr)
            else:
                report, redacted = redact_secrets(report)
                report.setdefault("_resolve", {})["redacted"] = redacted
        elif args.cmd == "push":
            report = push_ai_settings_to_all(
                args.account, base_dir=args.base_dir, registry_path=args.registry,
                global_path=args.global_path, clear_overrides=args.clear_overrides,
                dry_run=args.dry_run, allow_legacy=not args.no_legacy)
        elif args.cmd == "accounts":
            report = {"base_dir": str(_as_base_dir(args.base_dir)),
                      "data_root": str(data_root()),
                      "accounts": account_ids(args.base_dir, args.registry)}
        else:                                                   # pragma: no cover
            raise AssetError("未知命令: %s" % args.cmd)
    except (AssetError, ValueError, OSError) as e:
        print("[ERROR] " + str(e), file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":                                       # pragma: no cover
    raise SystemExit(main())
