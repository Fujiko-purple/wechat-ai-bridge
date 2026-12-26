# -*- coding: utf-8 -*-
"""原始消息 id / 跨通道内容指纹（纯函数）。

从 app/bot.py 原样搬出（2026-10-19 后端结构拆分）：
  · msg_fingerprint —— 群+秒+说话人+内容哈希 -> SSE / 轮询两个通道算出同一个 uid
  · _msg_id         —— 一条原始消息的稳定 id（serverId 优先，退回 localId）
"""
import hashlib
import re


def msg_fingerprint(gid: str, ts: int, sender_key: str, content: str) -> str:

    norm = re.sub(r"\s+", " ", str(content or "").strip())
    h = hashlib.sha1(norm.encode("utf-8", "ignore")).hexdigest()[:12]
    who = re.sub(r"[\s:|]+", "_", str(sender_key or ""))[:24]
    return f"m:{gid}:{int(ts or 0)}:{who}:{h}"


def _msg_id(raw: dict) -> str:
    """一条原始消息的稳定 id（serverId 优先，退回 localId）。用来认"这张是不是被引用的那张"。"""
    return str((raw or {}).get("serverId") or (raw or {}).get("localId") or "")
