
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, Protocol, Union

import httpx

from accounts import detect_logged_in
from net import egress as _egress

log = logging.getLogger("access.sender")

# ---------- 硬校验错误码（对外契约，不要随意改名） ----------
ERR_NOT_LOGGED_IN = "not_logged_in"
ERR_ACCOUNT_NOT_READY = "account_not_ready"
# ---------- 通道层错误码（非安全语义，便于排障） ----------
ERR_EMPTY_TEXT = "empty_text"
ERR_IMAGE_NOT_FOUND = "image_not_found"
ERR_HOOK_REJECTED = "hook_rejected"
ERR_SEND_FAILED = "send_failed"
ERR_BAD_RESPONSE = "bad_response"

SEND_ERROR_CODES = {
    ERR_NOT_LOGGED_IN: "当前登录号与账号 subject_id 不一致，或未探测到登录",
    ERR_ACCOUNT_NOT_READY: "账号 state 不是 ready（未登录/停用/数据源缺失）",
    ERR_EMPTY_TEXT: "文本为空（只有空白字符）",
    ERR_IMAGE_NOT_FOUND: "图片文件不存在",
    ERR_HOOK_REJECTED: "hook 返回 ret != 0",
    ERR_SEND_FAILED: "HTTP 失败或异常",
    ERR_BAD_RESPONSE: "响应不是预期 JSON",
}

LoginProbe = Union[str, Callable[[], str], None]


@dataclass(frozen=True)
class SendResult:
    """一次发送的结果。ok=True 只代表通道接受，不承诺微信端一定可见。"""
    ok: bool
    error_code: str = ""
    detail: str = ""
    account_id: str = ""
    group_id: str = ""
    raw: dict = field(default_factory=dict)

    def __bool__(self) -> bool:
        return self.ok

    @property
    def transport_ok(self) -> bool:
        return self.ok

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "error_code": self.error_code,
            "detail": self.detail,
            "account_id": self.account_id,
            "group_id": self.group_id,
        }


class SenderLike(Protocol):
    async def send_text(self, group_id: str, text: str) -> SendResult: ...
    async def send_image(self, group_id: str, path: str) -> SendResult: ...


class BaseSender:
    """所有发送通道的基类：集中放安全闸 + 统一返回值。

    子类只实现 _send_text / _send_image，**不要**绕过 send_text/send_image：
    安全校验只写在一处，才不会有「某个通道忘了检查」的漏洞。
    """

    mode = "base"

    def __init__(self, account, *, bot_name: str = "", logged_in: LoginProbe = None):
        if account is None:
            raise TypeError("发送通道需要 accounts.Account（账号身份不能缺省）")
        self.account = account
        self.account_id = getattr(account, "id", "")
        self.bot_name = str(bot_name or getattr(account, "display_name", "") or "").strip()
        # logged_in 只是测试注入点：None = 用 accounts.state.detect_logged_in()
        self._logged_in = logged_in

    # ---------------- 安全闸 ----------------
    def _current_login(self) -> str:
        probe = self._logged_in
        try:
            if callable(probe):
                value = probe()
            elif probe is None:
                value = detect_logged_in()
            else:
                value = probe
        except Exception as exc:  # noqa: BLE001
            # 探测失败 = 无法证明身份 -> 按未登录处理（fail closed），绝不侥幸放行
            log.error("探测登录账号失败（按未登录处理）：%s", exc)
            return ""
        return str(value or "").strip()

    def check_send_allowed(self) -> Optional[SendResult]:
        """发送前硬校验。返回 None = 允许；返回 SendResult = 拒绝（含错误码）。

        为什么先查 state 再查登录号：state 是账号自己的事实（ready/locked/...），
        登录号是进程环境的事实；两者都过才允许。任何一项失败都 fail closed。
        """
        account = self.account
        state = str(getattr(account, "state", "") or "")
        if not getattr(account, "enabled", True) or state != "ready":
            return self._fail(ERR_ACCOUNT_NOT_READY,
                              "账号 state=%s（必须 ready 才能发送）" % (state or "?"))
        subject = str(getattr(account, "subject_id", "") or "").strip()
        if not subject:
            # 没有 wxid 就无法证明「发的是这个号」，宁可拒绝
            return self._fail(ERR_ACCOUNT_NOT_READY, "账号缺 subject_id，无法确认发件身份")
        logged_in = self._current_login()
        if not logged_in:
            return self._fail(ERR_NOT_LOGGED_IN, "未探测到已登录的微信账号")
        if logged_in != subject:
            return self._fail(ERR_NOT_LOGGED_IN,
                              "当前登录 %s 与账号 %s 不一致（拒绝串号发送）" % (logged_in, subject))
        return None

    # ---------------- 对外发送 ----------------
    async def send_text(self, group_id: str, text: str) -> SendResult:
        gid = str(group_id or "").strip()
        body = "" if text is None else str(text)
        denied = self.check_send_allowed()
        if denied is not None:
            return self._fail(denied.error_code, denied.detail, gid)
        if not body.strip():
            return self._fail(ERR_EMPTY_TEXT, "文本为空，拒绝发送", gid)
        try:
            return await self._send_text(gid, body)
        except Exception as exc:  # noqa: BLE001
            log.error("发送异常（%s）：%s", type(exc).__name__, exc)
            return self._fail(ERR_SEND_FAILED, "%s: %s" % (type(exc).__name__, exc), gid)

    async def send_image(self, group_id: str, path: str) -> SendResult:
        gid = str(group_id or "").strip()
        raw_path = str(path or "").strip()
        denied = self.check_send_allowed()
        if denied is not None:
            return self._fail(denied.error_code, denied.detail, gid)
        if not raw_path:
            return self._fail(ERR_IMAGE_NOT_FOUND, "图片路径为空", gid)
        image = Path(raw_path)
        if not image.is_file():
            return self._fail(ERR_IMAGE_NOT_FOUND, "图片不存在: " + raw_path, gid)
        try:
            return await self._send_image(gid, str(image))
        except Exception as exc:  # noqa: BLE001
            log.error("发图异常（%s）：%s", type(exc).__name__, exc)
            return self._fail(ERR_SEND_FAILED, "%s: %s" % (type(exc).__name__, exc), gid)

    # ---------------- 子类实现 ----------------
    async def _send_text(self, group_id: str, text: str) -> SendResult:
        raise NotImplementedError

    async def _send_image(self, group_id: str, path: str) -> SendResult:
        raise NotImplementedError

    # ---------------- 结果构造 ----------------
    def _ok(self, group_id: str, raw: Optional[dict] = None) -> SendResult:
        return SendResult(True, "", "", self.account_id, group_id, raw or {})

    def _fail(self, code: str, detail: str, group_id: str = "",
              raw: Optional[dict] = None) -> SendResult:
        log.warning("发送被拒/失败[%s] account=%s group=%s：%s",
                    code, self.account_id, group_id or "-", detail)
        return SendResult(False, code, detail, self.account_id, group_id, raw or {})


class ManualSender(BaseSender):
    """零风险通道：只打印，不联网、不调 hook、不写剪贴板。

    用途：本地演练、切换后验证「拒绝路径」、测试。
    刻意去掉旧实现的 pyperclip 自动复制 —— 测试进程不该有系统副作用。
    """

    mode = "manual"

    async def _send_text(self, group_id: str, text: str) -> SendResult:
        print("")
        print("=" * 60)
        print("  [待发送] %s -> %s" % (self.bot_name or "(未命名)", group_id))
        print(text)
        print("=" * 60)
        print("")
        return self._ok(group_id, {"mode": "manual", "chars": len(text)})

    async def _send_image(self, group_id: str, path: str) -> SendResult:
        print("  [待发送图片] %s -> %s（请人工发送）" % (path, group_id))
        return self._ok(group_id, {"mode": "manual", "path": path})


def stage_ascii_path(path, stage_dir=None) -> Optional[str]:
    """把非 ASCII 图片路径暂存到纯 ASCII 目录；本来就是 ASCII 时返回 None。

    为什么需要：hook 的 SendImgMsg 路径含中文 -> HTTP 500（UTF-16 长度写错）。
    文件名也一并 ASCII 化（内容不变、扩展名保留），否则只修好目录名字仍会踩坑。
    暂存目录本身若不是 ASCII（极少见），返回 None，让调用方直接用原路径并接受风险。
    """
    source = Path(path)
    if source.as_posix().isascii():
        return None
    base = Path(stage_dir
                or os.environ.get("WB_STICKER_STAGE")
                or (Path(tempfile.gettempdir()) / "wb-sticker-stage"))
    base.mkdir(parents=True, exist_ok=True)
    name = source.name
    if not name.isascii():
        name = hashlib.md5(name.encode("utf-8")).hexdigest() + source.suffix
    target = base / name
    if not target.exists() or target.stat().st_size != source.stat().st_size:
        shutil.copy2(source, target)
    return str(target) if target.as_posix().isascii() else None


class HookSender(BaseSender):


    mode = "hook"

    def __init__(self, account, hook_base_url: str = "http://127.0.0.1:30001", *,
                 bot_name: str = "", timeout: float = 30.0, transport=None,
                 stage_dir=None, logged_in: LoginProbe = None):
        super().__init__(account, bot_name=bot_name, logged_in=logged_in)
        self.base = str(hook_base_url or "").strip().rstrip("/")
        if not self.base:
            raise ValueError("HookSender 需要 hook_base_url")
        self.timeout = float(timeout)
        self._transport = transport
        self._c: Optional[httpx.AsyncClient] = None
        self._http_loop_key = 0
        self.stage_dir = stage_dir

    def _client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        key = id(loop)
        if self._c is None or self._http_loop_key != key or self._c.is_closed:
            self._c = _egress.async_client(
                self.base, timeout=self.timeout, transport=self._transport)
            self._http_loop_key = key
        return self._c

    async def aclose(self) -> None:
        client, self._c = self._c, None
        self._http_loop_key = 0
        if client is not None and not client.is_closed:
            try:
                await client.aclose()
            except Exception as exc:  # noqa: BLE001
                log.debug("关闭 hook client 出错（忽略）：%s", exc)

    async def _post(self, path: str, payload: dict, timeout: float):
        """返回 (HTTP 状态码, 解析后的 dict, 是否 JSON)。"""
        resp = await self._client().post(self.base + path, json=payload, timeout=timeout)
        status = resp.status_code
        parsed = True
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            parsed = False
            data = {"_raw": (resp.text or "")[:300]}
        if not isinstance(data, dict):
            data = {"raw": data}
        return status, data, parsed

    async def _send_text(self, group_id: str, text: str) -> SendResult:
        payload = {"wxidorgid": group_id, "msg": text, "bot_name": self.bot_name}
        status, data, parsed = await self._post("/SendTextMsg", payload, self.timeout)
        return self._judge("文本", group_id, status, data, parsed)

    async def _send_image(self, group_id: str, path: str) -> SendResult:
        send_path = path
        try:
            staged = stage_ascii_path(path, self.stage_dir)
            if staged:
                send_path = staged
        except Exception as exc:  # noqa: BLE001
            log.warning("暂存 ASCII 路径失败（直接用原路径）：%s", exc)
        payload = {"wxidorgid": group_id, "path": send_path, "bot_name": self.bot_name}
        status, data, parsed = await self._post("/SendImgMsg", payload, max(self.timeout, 60.0))
        return self._judge("图片", group_id, status, data, parsed)

    def _judge(self, kind: str, group_id: str, status: int, data: dict,
               parsed: bool = True) -> SendResult:
        if status >= 400:
            return self._fail(ERR_SEND_FAILED,
                              "hook %s HTTP %s: %s" % (kind, status, str(data)[:200]),
                              group_id, {"status": status, **data})
        if not parsed:
            return self._fail(ERR_BAD_RESPONSE,
                              "hook %s 返回非 JSON: %s" % (kind, str(data)[:200]),
                              group_id, {"status": status, **data})
        ret = data.get("ret")
        if ret != 0:
            return self._fail(ERR_HOOK_REJECTED, "hook %s 返回 ret=%r" % (kind, ret),
                              group_id, data)
        log.info("hook 发送%s成功：account=%s group=%s", kind, self.account_id, group_id)
        return self._ok(group_id, data)


# ============================================================
# 工厂
# ============================================================
def _flatten_sender_config(config) -> dict:
    """兼容完整 cfg（含 sender/bot）或已切好的 sender 段。"""
    if not isinstance(config, dict):
        return {}
    if "sender" in config:
        out = dict(config.get("sender") or {})
        bot = config.get("bot") or {}
        if isinstance(bot, dict) and bot.get("name"):
            out.setdefault("bot_name", bot.get("name"))
        return out
    return dict(config)


def build_sender(account, config=None, *, mode=None, bot_name=None,
                 hook_base_url=None, transport=None, logged_in: LoginProbe = None,
                 stage_dir=None, timeout=None) -> BaseSender:
    """按配置造发送通道。默认 manual（安全默认：宁可少发，不可错发）。"""
    cfg = _flatten_sender_config(config)
    selected = str(mode or cfg.get("mode") or "manual").strip().lower()
    name = bot_name or cfg.get("bot_name") or getattr(account, "display_name", "") or ""
    if selected == "manual":
        return ManualSender(account, bot_name=name, logged_in=logged_in)
    if selected == "hook":
        hook_timeout = timeout if timeout is not None else (cfg.get("timeout") or 30.0)
        return HookSender(
            account,
            hook_base_url or cfg.get("hook_base_url") or "http://127.0.0.1:30001",
            bot_name=name,
            timeout=float(hook_timeout),
            transport=transport,
            stage_dir=stage_dir,
            logged_in=logged_in,
        )
    raise ValueError("未知 sender.mode: %r（只支持 manual | hook）" % selected)


__all__ = [
    "SendResult", "BaseSender", "ManualSender", "HookSender", "SenderLike",
    "build_sender", "stage_ascii_path",
    "ERR_NOT_LOGGED_IN", "ERR_ACCOUNT_NOT_READY", "ERR_EMPTY_TEXT",
    "ERR_IMAGE_NOT_FOUND", "ERR_HOOK_REJECTED", "ERR_SEND_FAILED",
    "ERR_BAD_RESPONSE", "SEND_ERROR_CODES",
]
