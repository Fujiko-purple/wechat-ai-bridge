# -*- coding: utf-8 -*-

from __future__ import annotations

import logging
from pathlib import Path

from accounts import Registry, detect_logged_in, match, refresh

log = logging.getLogger("bot.readonly")

#: v2 项目根（本文件在 app/ 下）
V2_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY_PATH = V2_ROOT / "data" / "accounts.json"

#: readonly_reason 的稳定取值（前端只认这几个；新增必须同步文档）
REASON_NO_ACCOUNTS = "no_accounts"
REASON_NOT_LOGGED_IN = "not_logged_in"
REASON_NO_MATCHING_ACCOUNT = "no_matching_account"
REASON_ACCOUNT_MISSING = "account_missing"
REASON_ACCOUNT_MISMATCH = "account_mismatch"
REASON_ACCOUNT_NOT_READY = "account_not_ready"


def _first_available(reg: Registry):
    """只读模式下"当前账号"的兜底：selected -> 第一个 enabled -> 第一个。"""
    selected = reg.selected()
    if selected is not None:
        return selected
    accounts = reg.list()
    for acct in accounts:
        if acct.enabled:
            return acct
    return accounts[0] if accounts else None


def _empty_status(logged_in: str, reason: str, account: str = "") -> dict:
    return {
        "login_state": "not_logged_in" if not logged_in else "locked",
        "readonly": True,
        "readonly_reason": reason,
        "account": account,
        "account_state": "",
        "account_error": reason,
        "logged_in": logged_in,
        "login_account": "",
        "selected": "",
        "accounts_count": 0,
    }


def evaluate(registry_path=None, *, logged_in=None, expected_account: str = "",
             strict_expected: bool = False) -> dict:

    path = Path(registry_path) if registry_path else DEFAULT_REGISTRY_PATH
    login = (detect_logged_in() if logged_in is None else str(logged_in or "")).strip()
    reg = Registry(path)
    accounts = reg.list()
    selected = reg.selected_id() or ""

    if not accounts:
        st = _empty_status(login, REASON_NO_ACCOUNTS)
        st["selected"] = selected
        return st

    # 用 accounts.state.refresh 现算所有账号 state（只改内存，不 save —— 启动/状态查询都不应写用户文件）
    summary = refresh(reg, login)
    states = summary.get("accounts") or {}
    matched = match(login, reg)
    expected = str(expected_account or "").strip()
    expected_acct = reg.get(expected) if expected else None

    if expected:
        process_account = expected_acct if expected_acct is not None else None
    else:
        ready = None
        if matched is not None and (states.get(matched.id) or {}).get("state") == "ready":
            ready = matched
        process_account = ready or _first_available(reg)
    account_id = (process_account.id if process_account is not None else expected)
    account_state = str((states.get(account_id) or {}).get("state") or "")
    account_error = str((states.get(account_id) or {}).get("error_code") or "")

    matched_state = str((states.get(matched.id) or {}).get("state") or "") if matched else ""

    # ---- 判定顺序 = 排障顺序：先看有没有账号，再看有没有登录，再看匹不匹配 ----
    if strict_expected and not expected:
        reason = REASON_NO_ACCOUNTS
    elif not login:
        reason = REASON_NOT_LOGGED_IN
    elif matched is None:
        reason = REASON_NO_MATCHING_ACCOUNT
    elif expected and expected_acct is None:
        reason = REASON_ACCOUNT_MISSING
    elif expected and matched.id != expected:
        reason = REASON_ACCOUNT_MISMATCH
    elif matched_state != "ready":
        reason = REASON_ACCOUNT_NOT_READY
    else:
        reason = ""
    readonly = bool(reason)

    return {
        "login_state": ("ready" if not readonly
                        else ("not_logged_in" if not login else "locked")),
        "readonly": readonly,
        "readonly_reason": reason,
        "account": account_id or "",
        "account_state": account_state,
        "account_error": account_error,
        "logged_in": login,
        "login_account": matched.id if matched is not None else "",
        "selected": selected,
        "accounts_count": len(accounts),
    }


def describe(status: dict) -> str:
    """把状态码翻成一句人话（日志/前端提示共用，避免两边各写一份）。"""
    reason = str((status or {}).get("readonly_reason") or "")
    return {
        REASON_NO_ACCOUNTS: "accounts.json 里没有任何账号",
        REASON_NOT_LOGGED_IN: "未探测到微信登录",
        REASON_NO_MATCHING_ACCOUNT: "微信登录的号不在 accounts.json 里",
        REASON_ACCOUNT_MISSING: "启动时绑定的账号已不在 accounts.json 里",
        REASON_ACCOUNT_MISMATCH: "微信当前登录的是另一个账号（与进程绑定的不一致）",
        REASON_ACCOUNT_NOT_READY: "账号数据源不可用/已停用（state 不是 ready）",
    }.get(reason, reason or "账号可收发")


class ReadonlyGate:
    """发送闸的状态源：每次发送前现算，不缓存。

    expected_account 是**当前进程账号**：
      · 阶段 4b 第 5 步（#14）起，闸可以绑定一个 AccountRuntime（runtime=...）——
        expected 每次现读 runtime.account_id，**热切后自动跟着目标账号走**，
        不再钉死进程启动时那个 id；
      · 没绑 runtime 时退回显式 expected_account（启动期 / 测试 / 独立台），语义与迁移前一致；
      · 空串表示没有账号，此时永远拒绝（strict_expected），不能因为后来注册表里多出账号就放行。

    login_getter 只给测试/独立台用（默认 None = accounts.detect_logged_in()）。
    """

    def __init__(self, registry_path=None, expected_account: str = "",
                 *, runtime=None, login_getter=None):
        self.registry_path = Path(registry_path) if registry_path else DEFAULT_REGISTRY_PATH
        self._expected = str(expected_account or "").strip()
        self._runtime = runtime
        self._login_getter = login_getter

    # ---------- 绑定（热切激活 / attach 时调用） ----------
    @property
    def runtime(self):
        """绑定的账号运行时（None = 按显式 expected_account 判定）。"""
        return self._runtime

    def bind_runtime(self, runtime):
        """把闸绑到当前账号运行时（None = 解绑，退回显式 expected_account）。

        返回 self，方便链式写法；**只换绑定，不缓存任何登录态**（仍是每发一次现算）。
        """
        self._runtime = runtime
        return self

    @property
    def expected_account(self) -> str:
        """当前期望账号：runtime 现读 > 显式值（热切后不需要重建 gate）。"""
        if self._runtime is not None:
            try:
                return str(getattr(self._runtime, "account_id", "") or "").strip()
            except Exception:                                    # noqa: BLE001 - 判定源绝不抛
                return self._expected
        return self._expected

    def status(self) -> dict:
        logged_in = None
        if self._login_getter is not None:
            try:
                logged_in = self._login_getter()
            except Exception:                                    # noqa: BLE001 - 探测失败按未登录
                logged_in = ""
        return evaluate(self.registry_path,
                        logged_in=logged_in,
                        expected_account=self.expected_account,
                        strict_expected=True)

    def allows_send(self) -> tuple:
        """返回 (允许?, 现算状态)。拒绝时 status.readonly_reason 就是原因。"""
        st = self.status()
        return (not st["readonly"]), st


class ReadonlySender:
    """发送通道的只读包装：只在 BOT_USE_SELECTED=1 时包在 bot 的旧 sender 外面。

    为什么包而不改 legacy_access/sender.py：那个文件是旧项目的原样搬运，默认路径还要靠它；
    在这里包一层，默认启动（不设开关）连这个类都不会被创建，行为零变化。

    返回值保持旧接口的 bool（不是 access.sender 的 SendResult）—— bot.py 的上层
    （selfmsg / 功能接缝）都按 bool 判断，这里不能换契约。
    """

    def __init__(self, inner, gate: ReadonlyGate):
        self.inner = inner
        self.gate = gate

    def __getattr__(self, name):
        # aclose / bot_name / 任何未来属性都透传，避免包装层缺方法导致 stop 失败
        return getattr(self.inner, name)

    # ---------- 阶段 4b 第 5 步（#14）：热切后包装层跟着换通道 ----------
    @property
    def mode(self) -> str:
        """旧发送通道的 mode（动态读 inner，热切换通道后不会停在旧值）。"""
        return str(getattr(self.inner, "mode", "readonly") or "readonly")

    @property
    def account_id(self) -> str:

        return str(getattr(self.inner, "account_id", "") or "")

    def rebind(self, inner=None, gate=None):

        if inner is not None:
            self.inner = inner
        if gate is not None:
            self.gate = gate
        return self

    def _deny(self, kind: str, group_id: str, status: dict) -> bool:
        log.warning("只读模式拒绝发%s：reason=%s account=%s login=%s group=%s",
                    kind, status.get("readonly_reason") or "-",
                    status.get("account") or "-", status.get("logged_in") or "-",
                    group_id or "-")
        return False

    async def send_text(self, group_id: str, text: str) -> bool:
        allowed, status = self.gate.allows_send()
        if not allowed:
            return self._deny("文本", str(group_id or ""), status)
        return await self.inner.send_text(group_id, text)

    async def send_image(self, group_id: str, path: str) -> bool:
        allowed, status = self.gate.allows_send()
        if not allowed:
            return self._deny("图片", str(group_id or ""), status)
        return await self.inner.send_image(group_id, path)


__all__ = [
    "DEFAULT_REGISTRY_PATH",
    "REASON_NO_ACCOUNTS", "REASON_NOT_LOGGED_IN", "REASON_NO_MATCHING_ACCOUNT",
    "REASON_ACCOUNT_MISSING", "REASON_ACCOUNT_MISMATCH", "REASON_ACCOUNT_NOT_READY",
    "ReadonlyGate", "ReadonlySender", "describe", "evaluate",
]
