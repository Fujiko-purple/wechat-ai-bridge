# -*- coding: utf-8 -*-
"""记忆作用域（v2/accounts/memory_scope.py）—— 阶段 3：只定接口与存储骨架。

设计依据
========
- docs/00_契约/10_群级公共池读权限方案.md §3.5（作用域键）、§5.9（记忆三档 scope）、
  附录 E Q1（用户拍板：**群共享 + 账号隔离**）
- §3.2 第 9/20/21 行：群记忆 data/groups/<gid>/memory.db、账号记忆
  data/accounts/<acct>/memory.db、群级记忆是群资产

本阶段做什么
============
只定义：scope 常量、MemoryScope、文本 key（group:/account:/account_group:/global:）、
稳定哈希 scope_key、以及「这个 scope 应该落哪个库」的路由。
**不建库、不迁数据、不改任何现有记忆代码**（阶段 4/5 再动）。

记忆到底放哪（设计已定的部分 + 【推断】）
========================================
    scope          落点                                     依据
    ------------------------------------------------------------------------------
    group          data/groups/<gid>/memory.db               §5.9 / §3.2 第 9 行
    account        data/accounts/<acct>/memory.db            §5.9 / §3.2 第 20 行
    account_group  账号库内 scope_value=<acct>/<gid>         §5.9（跟号走，不单独建库）
    global         data/shared/memory.db                     【推断】

**不是 pool.db**：设计 §4 的池只存消息事实/来源/游标/缺口；记忆是派生资产，且要能按
scope 单独清理（§5.9 的清理门禁）。混进池会让「清一个群的记忆」碰到消息库，也违背
§3.2 第 9/20/21 行「群记忆/账号记忆各有独立库」的分工。

global 档设计没写落点：本模块建议 data/shared/memory.db（公共只读依据 + 跨号共享），
标【推断】；若将来定为 data/shared/knowledge/ 或并入某库，只改 db_path() 一处。

为什么还要 scope_key（哈希）
============================
文本 key（group:<gid>）可读，用于日志/UI；scope_key 是定长 sha256，用于缓存键、
唯一约束与未来索引（设计 §3.5 给了公式）. 两者一一对应，改任一输入都会换 key，
所以 PROFILE / 字段顺序在本模块固定，非整体重算不要动。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Optional

from .paths import group_paths, resolve, shared_paths

#: scope_key 的命名空间（设计 §3.5 原文：{"profile": "wxbot.v1", **scope}）。
#: 改它 = 给所有记忆换 key，非整体迁移不要动。
PROFILE = "wxbot.v1"

KIND_GLOBAL = "global"
KIND_GROUP = "group"
KIND_ACCOUNT = "account"
KIND_ACCOUNT_GROUP = "account_group"
SCOPE_KINDS = (KIND_GLOBAL, KIND_GROUP, KIND_ACCOUNT, KIND_ACCOUNT_GROUP)

#: 物理库类型（不是 scope 类型）。
STORE_SHARED = "shared"
STORE_GROUP = "group"
STORE_ACCOUNT = "account"
STORE_KINDS = (STORE_SHARED, STORE_GROUP, STORE_ACCOUNT)

#: 文档/UI 用的落点表（相对项目根；actual path 走 db_path()）。
STORAGE_PLAN = {
    KIND_GLOBAL: {"store": STORE_SHARED, "path": "data/shared/memory.db"},
    KIND_GROUP: {"store": STORE_GROUP, "path": "data/groups/<group_id>/memory.db"},
    KIND_ACCOUNT: {"store": STORE_ACCOUNT, "path": "data/accounts/<account_id>/memory.db"},
    KIND_ACCOUNT_GROUP: {"store": STORE_ACCOUNT,
                         "path": "data/accounts/<account_id>/memory.db"},
}

#: 写入记忆表时必须带的三个作用域列（骨架；完整表结构等阶段 4/5 按 Alpha 三表落地）。
#: 只固定作用域语义，不在这里臆造 Alpha 的完整 DDL。
SCOPE_COLUMNS = ("scope_kind", "scope_value", "scope_key")


def _check_part(value, label: str) -> str:
    s = str(value or "").strip()
    if not s:
        raise ValueError("%s 不能为空" % label)
    if s in (".", "..") or "/" in s or "\\" in s or "\x00" in s:
        raise ValueError("%s 非法（不能含路径分隔符/..）: %r" % (label, value))
    return s


def _validate(kind: str, value: str) -> None:
    if kind not in SCOPE_KINDS:
        raise ValueError("未知 scope 类型: %r（可选: %s）" % (kind, ", ".join(SCOPE_KINDS)))
    if kind == KIND_GLOBAL:
        if value:
            raise ValueError("global scope 不能带 value: %r" % value)
        return
    if kind in (KIND_GROUP, KIND_ACCOUNT):
        _check_part(value, "群 id" if kind == KIND_GROUP else "账号 id")
        return
    if value.count("/") != 1:
        raise ValueError("account_group 必须是 <账号id>/<群id>: %r" % value)
    acct, gid = value.split("/", 1)
    _check_part(acct, "账号 id")
    _check_part(gid, "群 id")


@dataclass(frozen=True)
class MemoryScope:
    """一个不可变的作用域：kind + value。构造时校验，不合法直接 ValueError。"""

    kind: str
    value: str = ""

    def __post_init__(self):
        kind = str(self.kind or "").strip()
        value = str(self.value or "").strip()
        _validate(kind, value)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "value", value)

    # ---------- 序列化 ----------
    def as_dict(self) -> dict:
        return {"kind": self.kind, "value": self.value}

    def memory_key(self) -> str:
        """可读的文本 key：group:<gid> / account:<id> / account_group:<acct>/<gid> / global:。"""
        if self.kind == KIND_GLOBAL:
            return "global:"
        return self.kind + ":" + self.value

    def scope_key(self) -> str:
        """稳定哈希 key（sha256 hex）。公式见设计 §3.5，输入固定为 PROFILE+kind+value。"""
        payload = {"profile": PROFILE, "kind": self.kind, "value": self.value}
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=True,
                         separators=(", ", ": "))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    # ---------- 组成 ----------
    @property
    def account_id(self) -> str:
        if self.kind == KIND_ACCOUNT:
            return self.value
        if self.kind == KIND_ACCOUNT_GROUP:
            return self.value.split("/", 1)[0]
        return ""

    @property
    def group_id(self) -> str:
        if self.kind == KIND_GROUP:
            return self.value
        if self.kind == KIND_ACCOUNT_GROUP:
            return self.value.split("/", 1)[1]
        return ""

    # ---------- 存储路由 ----------
    def db_kind(self) -> str:
        if self.kind in (KIND_ACCOUNT, KIND_ACCOUNT_GROUP):
            return STORE_ACCOUNT
        if self.kind == KIND_GROUP:
            return STORE_GROUP
        return STORE_SHARED

    def db_relative(self) -> str:
        """相对项目根的库路径（不判断存在性）。"""
        if self.kind == KIND_GROUP:
            return "data/groups/%s/memory.db" % self.group_id
        if self.kind in (KIND_ACCOUNT, KIND_ACCOUNT_GROUP):
            return "data/accounts/%s/memory.db" % self.account_id
        return "data/shared/memory.db"

    def db_path(self, base_dir="."):
        """实际 Path（不建文件；路径来源统一走 accounts.paths）。"""
        if self.kind == KIND_GROUP:
            return group_paths(self.group_id, base_dir)["memory"]
        if self.kind in (KIND_ACCOUNT, KIND_ACCOUNT_GROUP):
            return resolve(self.account_id, "private_memory", base_dir=base_dir)["path"]
        return shared_paths(base_dir)["memory"]

    def scope_columns(self) -> dict:
        """写记忆表时的三列（骨架）。表结构阶段 4/5 再定，列语义现在锁死。"""
        return {"scope_kind": self.kind, "scope_value": self.value,
                "scope_key": self.scope_key()}

    def __str__(self) -> str:
        return self.memory_key()


def make_scope(kind: str, value: str = "") -> MemoryScope:
    return MemoryScope(kind, value)


def global_scope() -> MemoryScope:
    return MemoryScope(KIND_GLOBAL, "")


def group_scope(group_id: str) -> MemoryScope:
    return MemoryScope(KIND_GROUP, _check_part(group_id, "群 id"))


def account_scope(account_id: str) -> MemoryScope:
    return MemoryScope(KIND_ACCOUNT, _check_part(account_id, "账号 id"))


def account_group_scope(account_id: str, group_id: str) -> MemoryScope:
    acct = _check_part(account_id, "账号 id")
    gid = _check_part(group_id, "群 id")
    return MemoryScope(KIND_ACCOUNT_GROUP, acct + "/" + gid)


def parse_memory_key(key: str) -> MemoryScope:
    """解析 memory_key() 的逆操作：group:<gid> / account:<id> / account_group:<a>/<g> / global:。"""
    if not isinstance(key, str) or not key.strip():
        raise ValueError("memory key 必须是非空字符串")
    raw = key.strip()
    if ":" not in raw:
        raise ValueError("memory key 缺少前缀（应为 group:/account:/account_group:/global:）: %r" % key)
    prefix, value = raw.split(":", 1)
    if prefix not in SCOPE_KINDS:
        raise ValueError("未知 scope 前缀: %r（可选: %s）" % (prefix, ", ".join(SCOPE_KINDS)))
    return MemoryScope(prefix, value.strip())
