# -*- coding: utf-8 -*-


import asyncio
import json
import logging
import re
from typing import AsyncIterator, Optional

import httpx

log = logging.getLogger("weflow")

# 微信 @ 后面跟的是 U+2005（四点空格），不是普通空格 U+0020
MENTION_SEPS = ("\u2005", " ", "\u00a0", "\t")

# 消息类型
TYPE_TEXT = 1
TYPE_SYSTEM = 10000

# appmsg（复合消息）类型。WeFlow 的 localType 对这类消息是 (appmsg_type << 32) | 低位
APPMSG_QUOTE = 57          # 引用回复
TEXT_BEARING_APPMSG = (APPMSG_QUOTE,)   # 这些类型也带可读文本

REFERMSG_RE = re.compile(r"<refermsg>.*?<chatusr>(.*?)</chatusr>", re.S)


class WeFlowClient:
    def __init__(self, base_url: str, token: str, timeout: float = 20.0):
        self.base = base_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.timeout = timeout
        self._member_cache: dict[str, dict[str, str]] = {}
        # 复用的 HTTP client（性能关键，见 _client 的说明）
        self._http: Optional[httpx.AsyncClient] = None
        self._http_loop_key: int = 0

    # ---------- HTTP 连接复用（性能关键）----------
    def _client(self) -> httpx.AsyncClient:

        loop = asyncio.get_running_loop()
        key = id(loop)
        if self._http is None or self._http_loop_key != key or self._http.is_closed:
            self._http = httpx.AsyncClient(timeout=self.timeout)
            self._http_loop_key = key
            log.debug(f"新建复用的 HTTP client（循环 {key}）")
        return self._http

    async def aclose(self) -> None:
        """关掉复用的 client（测试 / 优雅退出用）。不调也没关系：进程退出自然回收。"""
        c, self._http = self._http, None
        self._http_loop_key = 0
        if c is not None and not c.is_closed:
            try:
                await c.aclose()
            except Exception as e:                               # noqa: BLE001
                log.debug(f"关闭 HTTP client 出错（忽略）：{e}")

    # ---------- 基础 ----------
    async def health(self) -> dict:
        r = await self._client().get(f"{self.base}/api/v1/health", headers=self.headers)
        r.raise_for_status()
        return r.json()

    # ---------- 会话 ----------
    async def sessions(self) -> list[dict]:
        r = await self._client().get(f"{self.base}/api/v1/sessions", headers=self.headers)
        r.raise_for_status()
        return r.json().get("sessions", [])

    async def find_group(self, keyword: str) -> Optional[dict]:
        """按群名或群 ID 找群"""
        for s in await self.sessions():
            if s.get("sessionType") != "group":
                continue
            if keyword in (s.get("username") or "") or keyword in (s.get("displayName") or ""):
                return s
        return None

    # ---------- 消息 ----------
    async def messages(self, talker: str, limit: int = 50, offset: int = 0) -> dict:
        """取消息。参数名必须是 talker。

        返回 {success, talker, count, hasMore, messages: [...]}
        消息字段：localId, serverId, localType, createTime, sortSeq,
                 isSend, senderUsername, content, rawContent, parsedContent
        """
        r = await self._client().get(
            f"{self.base}/api/v1/messages",
            params={"talker": talker, "limit": limit, "offset": offset},
            headers=self.headers,
        )
        r.raise_for_status()
        return r.json()

    # ---------- 群成员 ----------
    async def group_members(self, talker: str) -> list[dict]:
        r = await self._client().get(
            f"{self.base}/api/v1/group-members",
            params={"talker": talker},
            headers=self.headers,
        )
        r.raise_for_status()
        return r.json().get("members", [])

    async def name_map(self, talker: str, refresh: bool = False) -> dict[str, str]:

        if not refresh and talker in self._member_cache:
            return self._member_cache[talker]
        m: dict[str, str] = {}
        for mem in await self.group_members(talker):
            wxid = mem.get("wxid") or ""
            if not wxid:
                continue
            name = (
                (mem.get("groupNickname") or "").strip()
                or (mem.get("remark") or "").strip()
                or (mem.get("displayName") or "").strip()
                or (mem.get("nickname") or "").strip()
                or wxid
            )
            m[wxid] = name
        self._member_cache[talker] = m
        log.info(f"群成员映射已加载：{len(m)} 人")
        return m

    # ---------- SSE 实时推送 ----------
    async def stream(self) -> AsyncIterator[dict]:
        """订阅 SSE。WeFlow 会先发一个 event: ready，之后推送新消息。"""
        url = f"{self.base}/api/v1/push/messages"
        hdrs = dict(self.headers)
        hdrs["Accept"] = "text/event-stream"
        # SSE 要长连接：**同一个复用 client**，只是这次请求把超时关掉（httpx 支持按请求覆盖）
        c = self._client()
        async with c.stream("GET", url, headers=hdrs, timeout=None) as resp:
                if resp.status_code != 200:
                    body = await resp.aread()
                    raise RuntimeError(f"SSE 失败 {resp.status_code}: {body[:200]!r}")
                async for line in resp.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if not payload:
                        continue
                    try:
                        evt = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    if evt.get("success") and "stream" in evt:
                        log.info("SSE 已就绪")
                        continue
                    yield evt

    # ---------- 工具 ----------
    @staticmethod
    def appmsg_type(msg: dict) -> int:
        """复合消息的类型（localType 的高 32 位）"""
        return int(msg.get("localType") or 0) >> 32

    @classmethod
    def is_text(cls, msg: dict) -> bool:
        """纯文本 或 带文本的复合消息（如引用回复）"""
        lt = int(msg.get("localType") or 0)
        if lt == TYPE_TEXT:
            return True
        return cls.appmsg_type(msg) in TEXT_BEARING_APPMSG

    @staticmethod
    def quoted_sender(msg: dict) -> Optional[str]:
        """如果是引用消息，返回被引用消息的发送者 wxid"""
        m = REFERMSG_RE.search(msg.get("rawContent") or "")
        return m.group(1).strip() if m else None

    @staticmethod
    def is_own(msg: dict) -> bool:
        """isSend=1 是机器人自己发的 —— 必须跳过，否则自己回自己"""
        return int(msg.get("isSend") or 0) == 1

    @staticmethod
    def parse_mention(content: str, names: list[str]) -> Optional[str]:

        seps = "".join(MENTION_SEPS)
        for name in names:
            marker = "@" + name
            idx = content.find(marker)
            if idx == -1:
                continue
            after = content[idx + len(marker):]
            # 后面紧跟的必须是个分隔符（否则 "@助手甲" 会被误判成 @助手）
            if after and after[0] not in MENTION_SEPS:
                continue
            before = content[:idx]
            after = after.lstrip(seps)
            # 前后拼起来，中间补一个空格（原来是紧贴着的）
            cleaned = (before.rstrip() + " " + after).strip()
            return cleaned.strip(seps).strip()
        return None
