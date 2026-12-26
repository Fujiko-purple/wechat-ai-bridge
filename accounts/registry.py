"""账号注册表（v2/accounts/registry.py）

Alpha 0.2.0 实证（2026-10-17）：**账号 = 数据源绑定 + 密钥引用，不是登录态**。
所以账号本体独立于登录存在：state=locked 时仍可读历史/导出，只是不能发。

存储：data/accounts.json（单文件，前端可直接读；active 天然单例）
并发：每次切换 handle_generation += 1（Alpha 的乐观并发做法：旧句柄自动失效）
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Optional

SCHEMA = "accounts.v1"

# state 机（照抄 Alpha）
#   discovered = 刚发现，未验证
#   ready      = 密钥可用，可收发
#   locked     = 库存在但无密钥（未登录）→ 只能读历史/导出
#   degraded   = 部分能力不可用（如读取失败）
#   disabled   = 人为停用
STATES = ("discovered", "ready", "locked", "degraded", "disabled")


@dataclass
class Source:
    """账号绑定的数据源（微信库路径）。"""
    id: str
    role: str = "session"
    location: str = ""             # 如 .../xwechat_files/<wxid>_xxxx/db_storage
    read_mode: str = "live-ro"     # live-ro | snapshot-ro
    fingerprint: str = ""


@dataclass
class SecretRef:
    """密钥引用（不存明文！明文只允许在系统密钥库/环境变量里）。"""
    kind: str = "wechat.database-key"
    source_id: str = ""
    ref: str = ""                  # 如 vault://wechat/<id> 或 env:ALPHA_KEY_<ID>
    version: int = 1


@dataclass
class Account:
    id: str
    subject_id: str = ""           # wxid（不变身份）
    display_name: str = ""         # 群里的显示名（可变）
    source_profile: str = "wechat-4"
    state: str = "discovered"
    handle_generation: int = 1
    last_error_code: str = ""
    avatar: str = ""
    enabled: bool = True
    groups: list = field(default_factory=list)
    sources: list = field(default_factory=list)
    secrets: list = field(default_factory=list)
    #: 历史配置短名（brother / new）—— **只做兼容解析**，不再是目录名/主键
    alias: str = ""

    @property
    def can_send(self) -> bool:
        """能否发消息：必须 ready（且启用）。"""
        return self.enabled and self.state == "ready"

    @property
    def can_read(self) -> bool:
        """能否读历史：只要不是 disabled 且有数据源即可（未登录也行）。"""
        return self.enabled and bool(self.sources) and self.state != "disabled"

    def source(self, role: str = "session") -> Optional[Source]:
        for s in self.sources:
            if s.role == role:
                return s
        return None


class Registry:
    """账号注册表：加载/保存/选择/增删 + 句柄代数。"""

    def __init__(self, path) -> None:
        self.path = Path(path)
        self._data = {"schema": SCHEMA, "selected": None, "accounts": {}}
        self.load()

    # ---------- 持久化 ----------
    def load(self) -> dict:
        if self.path.is_file():
            try:
                d = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    self._data = d
            except Exception:
                pass
        self._data.setdefault("schema", SCHEMA)
        self._data.setdefault("selected", None)
        self._data.setdefault("accounts", {})
        return self._data

    def save(self) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(self._data, ensure_ascii=False, indent=2)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".accounts-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(raw)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return self.path

    # ---------- 查询 ----------
    def ids(self) -> list:
        return list(self._data["accounts"].keys())

    def canonical_id(self, acct_id) -> str:
        """任意账号标识 -> 注册表主键（wxid）。

        先查内存（精确命中优先，测试/临时注册表语义不变），未命中再走
        accounts.aliases.resolve_id（alias / subject_id / 迁移清单）。绝不抛。
        """
        key = str(acct_id or "").strip()
        if not key or key in self._data["accounts"]:
            return key
        try:
            from .aliases import resolve_id
            return resolve_id(key, registry_path=self.path) or key
        except Exception:                                    # noqa: BLE001
            return key

    def get(self, acct_id: str) -> Optional[Account]:
        acct_id = self.canonical_id(acct_id)
        raw = self._data["accounts"].get(acct_id)
        if not raw:
            return None
        return self._from_raw(acct_id, raw)

    def list(self) -> list:
        return [self._from_raw(i, r) for i, r in self._data["accounts"].items()]

    def selected_id(self) -> Optional[str]:
        return self._data.get("selected")

    def selected(self) -> Optional[Account]:
        sid = self.selected_id()
        return self.get(sid) if sid else None

    # ---------- 变更 ----------
    def upsert(self, acct: Account) -> Account:
        # 新账号的 id 规范为 wxid（alias 只做兼容）：若传入旧短名且能映射到已有账号，
        # 合并到那个账号，而不是在注册表里多出一个 brother 主键。
        canonical = self.canonical_id(acct.id)
        if canonical and canonical != acct.id:
            acct.id = canonical
            if not acct.subject_id:
                acct.subject_id = canonical
        old = self.get(acct.id)
        if old:
            acct.handle_generation = old.handle_generation
            if not acct.alias:
                acct.alias = old.alias
        self._data["accounts"][acct.id] = asdict(acct)
        return acct

    def remove(self, acct_id: str) -> bool:
        acct_id = self.canonical_id(acct_id)
        if acct_id not in self._data["accounts"]:
            return False
        del self._data["accounts"][acct_id]
        if self._data.get("selected") == acct_id:
            self._data["selected"] = None
        return True

    def select(self, acct_id: str) -> int:
        """选中账号（单例）。返回新的 handle_generation（Alpha 的乐观并发做法）。"""
        acct_id = self.canonical_id(acct_id)
        if acct_id not in self._data["accounts"]:
            raise KeyError("账号不存在: " + acct_id)
        self._data["selected"] = acct_id
        raw = self._data["accounts"][acct_id]
        raw["handle_generation"] = int(raw.get("handle_generation") or 0) + 1
        return raw["handle_generation"]

    def restore(self, selected_id, generations=None) -> None:
        """回滚选择：恢复 selected 与指定账号的 handle_generation（不 +1）。

        为什么单独一个方法：`select()` 的语义是「真的切了一次」（generation +1），
        回滚不是切换，不能再用 select 把代数推高；否则「回滚后 generation 又变了」
        会让回读对账误判，也让下一次正常切换的代数不可复现。
        只改内存；落盘/回读由调用方（access.switch._rollback_selection）负责。
        """
        target = None
        if selected_id not in (None, ""):
            target = self.canonical_id(selected_id)
            if target not in self._data["accounts"]:
                raise KeyError("回滚目标账号不存在: " + str(selected_id))
        self._data["selected"] = target
        for acct_id, generation in (generations or {}).items():
            key = self.canonical_id(acct_id)
            raw = self._data["accounts"].get(key)
            if raw is None:
                continue
            try:
                raw["handle_generation"] = int(generation)
            except (TypeError, ValueError):
                continue

    def set_state(self, acct_id: str, state: str, error_code: str = "") -> None:
        if state not in STATES:
            raise ValueError("非法 state: " + str(state))
        acct_id = self.canonical_id(acct_id)
        raw = self._data["accounts"].get(acct_id)
        if raw is None:
            raise KeyError("账号不存在: " + acct_id)
        raw["state"] = state
        raw["last_error_code"] = error_code or ""

    def set_display_name(self, acct_id: str, name: str) -> str:
        """改显示名（**唯一写者**：accounts.register_identity 只写这一个字段）。

        返回改之前的 display_name。只改内存；落盘由调用方 save()（原子替换）。
        额外记 display_name_updated_at（排障：确认「改名到底写没写进去」）。
        """
        acct_id = self.canonical_id(acct_id)
        raw = self._data["accounts"].get(acct_id)
        if raw is None:
            raise KeyError("账号不存在: " + acct_id)
        previous = str(raw.get("display_name") or "")
        raw["display_name"] = str(name or "")
        raw["display_name_updated_at"] = int(time.time())
        return previous

    # ---------- 内部 ----------
    @staticmethod
    def _from_raw(acct_id: str, raw: dict) -> Account:
        srcs = [Source(**s) if isinstance(s, dict) else s for s in (raw.get("sources") or [])]
        secs = [SecretRef(**s) if isinstance(s, dict) else s for s in (raw.get("secrets") or [])]
        return Account(
            id=acct_id,
            subject_id=raw.get("subject_id") or "",
            display_name=raw.get("display_name") or "",
            source_profile=raw.get("source_profile") or "wechat-4",
            state=raw.get("state") or "discovered",
            handle_generation=int(raw.get("handle_generation") or 1),
            last_error_code=raw.get("last_error_code") or "",
            avatar=raw.get("avatar") or "",
            enabled=bool(raw.get("enabled", True)),
            groups=raw.get("groups") or [],
            sources=srcs,
            secrets=secs,
            alias=str(raw.get("alias") or ""),
        )
