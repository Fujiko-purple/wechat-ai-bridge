# -*- coding: utf-8 -*-
"""迁移期兼容层（legacy_access/alpha_client.py）—— 旧签名 → v2 新读通道。

为什么需要这层（2026-10-17 接线）：
  · 生产 `app/bot.py:362` 仍按旧签名构造 AlphaClient(base_url, token, timeout, poll_interval, self_wxid)；
  · v2 的新读通道（SSE 推送 / 真分页 / group-members / media_bytes / 补齐字段）在 `access/reader.py` 的 AlphaReader；
  · 这层做「旧签名 → 新实现」的委托，让 bot.py **一行不改**就吃到新能力
    （SSE 实时；性能从 ~10 秒/轮 的轮询 → 实时推送）。

回滚：`git checkout <本次提交之前> -- legacy_access/alpha_client.py` 即可恢复旧实现。
"""
from __future__ import annotations

import logging

from access.reader import AlphaReader

log = logging.getLogger("legacy_access.alpha_client")


class _AccountShim:


    enabled = True
    state = "ready"
    display_name = ""
    groups = ()
    avatar = ""
    source_profile = "wechat-4"
    handle_generation = 1
    last_error_code = ""

    def __init__(self, self_wxid: str):
        self.id = "legacy"
        self.subject_id = str(self_wxid or "")
        self.sources = ()
        self.secrets = ()

    def source(self, role="session"):
        for s in self.sources:
            if getattr(s, "role", "") == role:
                return s
        return None


class AlphaClient:
    """旧接口名，内部委托给 v2 的 `access.reader.AlphaReader`（含 SSE）。"""

    def __init__(self, base_url: str, token: str, timeout: float = 20.0,
                 poll_interval: float = 2.0, self_wxid: str = ""):
        self._reader = AlphaReader(
            _AccountShim(self_wxid), {},
            base_url=base_url, token=token, timeout=timeout,
            poll_interval=poll_interval, self_wxid=self_wxid,
        )
        log.info("读通道已接线：legacy AlphaClient -> v2 AlphaReader（SSE/真分页/媒体）")

    def __getattr__(self, name):
        # 只有 __init__ 里设了 _reader；其余全部委托（health/sessions/messages/
        # stream/group_members/name_map/resolve_self_name/set_self_aliases/parse_mention/...）
        return getattr(self._reader, name)
