"""access/weflow_compat.py —— WeFlow 兼容读通道（应急开关，默认不用）。

为什么还留着它
==============
WeFlow 已失效（2026-10-17 Alpha 替代），但切换期需要「一键退回」：
把 reader.kind 改成 weflow 即可，上层 read/parse 代码完全不用动。
这就是迁移原则里的「可回滚」——不是情怀，是停机时的退路。

设计边界
========
- 只保读（health / sessions / messages / name_map / stream），写仍走 sender；
- 默认不参与 import：build_reader 里 lazy import，Alpha 路径零成本；
- 字段不重新映射：WeFlow 的消息字段本来就是本项目的「标准形状」。
- 老解析行为里跟 Alpha 不一致的部分（@ 分隔符判定）统一用
  reader.parse_mention_text，避免两套 @ 规则；WeFlow 已经不在主路径，
  这里的一致性比历史怪癖更重要。

已知限制
========
- WeFlow 的 health 没有统一字段 -> 只要 HTTP 200 且没显式 success/ok=False，
  就认为可用（调用方仍要自己看 success）；
- WeFlow 的 SSE 是长连接，断了不会自动重连（旧实现也这样），
  上层的重连逻辑要自己兜住。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import AsyncIterator, Optional

import httpx

from .reader import (
    _dedupe,
    appmsg_type,
    is_own,
    parse_mention_text,
    reader_settings,
)

log = logging.getLogger("access.reader.weflow")

TYPE_TEXT = 1
TYPE_SYSTEM = 10000
APPMSG_QUOTE = 57
TEXT_BEARING_APPMSG = (APPMSG_QUOTE,)

# WeFlow 的引用消息用的是 chatusr（Alpha 用 fromusr），不要混用
REFERMSG_CHATUSR_RE = re.compile(r"<refermsg>.*?<chatusr>(.*?)</chatusr>", re.S)


class WeFlowReader:
    """WeFlow 本地 API 的兼容读通道（应急）。

    与 AlphaReader 同接口：health / sessions / messages / name_map / stream /
    工具方法。构造参数也保持一致，切 kind 时只换类，不换调用方式。
    """

    kind = "weflow"

    def __init__(self, account, config=None, *, base_dir=".", transport=None,
                 base_url=None, token=None, timeout=None, poll_interval=None,
                 self_wxid=None, name_aliases=None):
        if account is None:
            raise TypeError("WeFlowReader 需要 accounts.Account（账号身份不能缺省）")
        self.account = account
        self.account_id = getattr(account, "id", "")
        self.settings = reader_settings(
            account, config, base_dir=base_dir, kind="weflow",
            base_url=base_url, token=token, timeout=timeout,
            poll_interval=poll_interval,
        )
        self.base = self.settings["base_url"]
        self.token = self.settings["token"]
        self.headers = {"Authorization": "Bearer " + self.token} if self.token else {}
        self.timeout = self.settings["timeout"]
        self.poll_interval = self.settings["poll_interval"]
        self.source = account.source("session")
        self.source_location = self.settings["source_database"]
        self.self_wxid = str(getattr(account, "subject_id", "") or self_wxid or "").strip()
        self._transport = transport
        self._c: Optional[httpx.AsyncClient] = None
        self._http_loop_key = 0
        self._member_cache = {}
        self._self_name = ""
        self._self_aliases = _dedupe(
            list(name_aliases or []) + list(self.settings.get("name_aliases") or [])
        )

    # ---------------- HTTP ----------------
    def _client(self) -> httpx.AsyncClient:
        """复用 AsyncClient（理由同 AlphaReader：每次 new 都要建 SSL 上下文）。"""
        loop = asyncio.get_running_loop()
        key = id(loop)
        if self._c is None or self._http_loop_key != key or self._c.is_closed:
            kwargs = {"timeout": self.timeout}
            if self._transport is not None:
                kwargs["transport"] = self._transport
            self._c = httpx.AsyncClient(**kwargs)
            self._http_loop_key = key
        return self._c

    async def aclose(self) -> None:
        client, self._c = self._c, None
        self._http_loop_key = 0
        if client is not None and not client.is_closed:
            try:
                await client.aclose()
            except Exception as exc:  # noqa: BLE001
                log.debug("关闭 HTTP client 出错（忽略）：%s", exc)

    # ---------------- 健康 ----------------
    async def health(self) -> dict:
        resp = await self._client().get(self.base + "/api/v1/health", headers=self.headers)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            data = {"raw": data}
        ok = bool(data.get("success", data.get("ok", True)))
        return {**data, "success": ok}

    # ---------------- 会话 ----------------
    async def sessions(self) -> list:
        resp = await self._client().get(self.base + "/api/v1/sessions", headers=self.headers)
        resp.raise_for_status()
        data = resp.json()
        items = (data.get("sessions") if isinstance(data, dict) else None) or []
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            name = item.get("displayName") or item.get("username") or item.get("talker")
            is_group = str(item.get("sessionType") or "").lower() == "group"
            if not is_group:
                try:
                    is_group = int(item.get("isGroup") or 0) == 2
                except (TypeError, ValueError):
                    is_group = False
            out.append({**item, "talker": item.get("username") or item.get("talker"),
                        "name": name, "nickname": name, "is_group": is_group})
        return out

    async def find_group(self, keyword: str) -> Optional[dict]:
        for session in await self.sessions():
            if not session.get("is_group"):
                continue
            if keyword in str(session.get("talker") or "") or \
               keyword in str(session.get("name") or ""):
                return session
        return None

    # ---------------- 消息 ----------------
    async def messages(self, talker: str, limit: int = 50, offset: int = 0) -> dict:
        """取消息。WeFlow 的参数名必须是 talker（不是 sessionId）。"""
        resp = await self._client().get(
            self.base + "/api/v1/messages",
            params={"talker": talker, "limit": max(1, int(limit)), "offset": max(0, int(offset))},
            headers=self.headers,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            data = {}
        msgs = data.get("messages") or []
        return {"success": bool(data.get("success", True)), "talker": talker,
                "count": len(msgs), "hasMore": bool(data.get("hasMore")),
                "messages": msgs}

    # ---------------- 群成员 ----------------
    async def group_members(self, talker: str) -> list:
        resp = await self._client().get(
            self.base + "/api/v1/group-members",
            params={"talker": talker},
            headers=self.headers,
        )
        resp.raise_for_status()
        data = resp.json()
        members = (data.get("members") if isinstance(data, dict) else None) or []
        return [dict(m) for m in members if isinstance(m, dict)]

    async def name_map(self, talker: str, refresh: bool = False) -> dict:

        if not refresh and talker in self._member_cache:
            return self._member_cache[talker]
        mapping = {}
        for member in await self.group_members(talker):
            wxid = member.get("wxid") or ""
            if not wxid:
                continue
            name = ((member.get("groupNickname") or "").strip()
                    or (member.get("remark") or "").strip()
                    or (member.get("displayName") or "").strip()
                    or (member.get("nickname") or "").strip()
                    or wxid)
            mapping[wxid] = name
        self._member_cache[talker] = mapping
        log.info("群成员映射已加载：%d 人（talker=%s）", len(mapping), talker)
        return mapping

    # ---------------- SSE ----------------
    async def stream(self) -> AsyncIterator[dict]:
        """订阅 SSE。WeFlow 会先发一个 event: ready，之后推送新消息。"""
        url = self.base + "/api/v1/push/messages"
        headers = dict(self.headers)
        headers["Accept"] = "text/event-stream"
        client = self._client()
        async with client.stream("GET", url, headers=headers, timeout=None) as resp:
            if resp.status_code != 200:
                body = await resp.aread()
                raise RuntimeError("SSE 失败 %s: %r" % (resp.status_code, body[:200]))
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if not payload:
                    continue
                try:
                    event = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if event.get("success") and "stream" in event:
                    log.info("SSE 已就绪")
                    continue
                yield event

    # ---------------- 工具 ----------------
    @staticmethod
    def appmsg_type(msg: dict) -> int:
        return appmsg_type(msg)

    @classmethod
    def is_text(cls, msg: dict) -> bool:
        local_type = int(msg.get("localType") or 0)
        if local_type == TYPE_TEXT:
            return True
        return cls.appmsg_type(msg) in TEXT_BEARING_APPMSG

    @staticmethod
    def is_own(msg: dict) -> bool:
        return is_own(msg)

    @staticmethod
    def quoted_sender(msg: dict) -> Optional[str]:
        match = REFERMSG_CHATUSR_RE.search(msg.get("rawContent") or "")
        return match.group(1).strip() if match else None

    def parse_mention(self, content: str, names=None) -> Optional[str]:
        candidates = [self._self_name] + list(self._self_aliases)
        candidates.extend([str(x).strip() for x in (names or []) if str(x).strip()])
        return parse_mention_text(content, candidates)

    def set_self_aliases(self, aliases) -> None:
        self._self_aliases = _dedupe(list(aliases or []))

    def describe(self) -> dict:
        return {
            "kind": "weflow",
            "account_id": self.account_id,
            "base_url": self.base,
            "source_database": self.source_location,
            "self_wxid": self.self_wxid,
            "token": "***" if self.token else "",
        }

    def __repr__(self) -> str:
        return "<WeFlowReader account=%s base=%s>" % (self.account_id, self.base)
