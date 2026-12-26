# -*- coding: utf-8 -*-
"""Brain 的文本工具协议解析（llm/tool_protocol.py）。

只负责解析 [tool] / [记住] 标记；执行仍由 Brain 完成。
"""
from __future__ import annotations

import json
import logging
import re

log = logging.getLogger("bot")

_TOOL_RE = re.compile(r"\[tool\]\s*(\{[^\n]*\})")
_MEM_RE = re.compile(r"\[记住\]\s*(\{.*?\})\s*(?:$|\n)", re.S | re.M)


def extract_text_tools(text: str, logger: logging.Logger = log) -> tuple:
    """从回复里抽出 [tool] {json} -> (清理后文本, 调用列表)。"""
    calls: list = []

    def _repl(m):
        raw = m.group(1).strip()
        try:
            obj = json.loads(raw)
        except Exception:
            logger.warning("文本工具: JSON 解析失败, 已忽略: %s", raw[:120])
            return ""
        if isinstance(obj, dict) and obj.get("name"):
            calls.append(obj)
        return ""

    clean = _TOOL_RE.sub(_repl, text)
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    return clean, calls


def parse_memory_marker(text: str, logger: logging.Logger = log) -> tuple:
    """解析 [记住] {json} -> (清理后文本, payload 或 None)。

    JSON 非法时与原逻辑一致：剥掉标记、warning、返回 None。
    """
    m = _MEM_RE.search(text)
    if not m:
        return text, None
    payload = m.group(1).strip()
    clean = (text[:m.start()] + text[m.end():]).strip()
    try:
        json.loads(payload)
    except Exception:
        logger.warning("文本记忆: JSON 解析失败, 已忽略: %s", payload[:120])
        return clean, None
    return clean, payload
