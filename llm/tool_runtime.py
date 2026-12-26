# -*- coding: utf-8 -*-
"""Brain 的文本工具执行（llm/tool_runtime.py）。

与 tool_protocol.py 分工：那里只解析标记，这里执行工具。
依赖通过 TextToolDeps 注入；不 import Brain。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class TextToolDeps:
    registry: Any
    account_id: str
    web_tools: Any
    learn: Any
    store: Any
    memory_target: Callable[[str], str]
    request_id: Callable[[], str]
    model: str
    logger: logging.Logger = logging.getLogger("bot")


def _mark_main_reply_wrote(deps: TextToolDeps) -> None:
    """主回复已经写过记忆（native/文本协议都算）-> 发送后的 Memory Worker 跳过（防双写）。

    失败只 debug：标记不上最多多跑一次收尾，而 learn.execute 自身还会去重。
    """
    try:
        from memory import worker as _memory_worker
        _memory_worker.mark_main_reply_wrote(deps.request_id())
    except Exception:                                        # noqa: BLE001
        deps.logger.debug("标记主回复已写记忆失败（忽略）", exc_info=True)


async def run_text_tools(calls: list, *, group_id: str = "", speaker: str,
                         deps: TextToolDeps) -> str:
    """执行文本协议里的工具调用 -> 喂回模型的文本（每个结果截断 4000 字）。"""
    parts = []
    for c in (calls or [])[:2]:
        name = str((c or {}).get("name") or "").strip()
        args = (c or {}).get("args") or {}
        if not isinstance(args, dict):
            args = {}
        try:
            if name in ("kb", "search", "summary"):
                result = await deps.registry.call_tool(
                    name, args, deps.account_id or "", group_id=group_id or "")
            elif name == "web_search":
                if hasattr(deps.web_tools, "set_context"):
                    deps.web_tools.set_context(group_id)
                result = await deps.web_tools.execute(
                    "web_search", json.dumps(args, ensure_ascii=False))
            elif name == "save_memory":
                result = await deps.learn.execute(
                    deps.store, deps.memory_target(group_id), speaker,
                    json.dumps(args, ensure_ascii=False),
                    request_id=deps.request_id(), model=deps.model)
                _mark_main_reply_wrote(deps)
            else:
                result = {"ok": False, "error": "未知工具: %s" % name}
        except Exception as e:                                    # noqa: BLE001
            deps.logger.warning("文本工具 %s 执行失败: %s", name, e)
            result = {"ok": False, "error": str(e)[:200]}
        try:
            txt = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        except Exception:                                        # noqa: BLE001
            txt = str(result)
        deps.logger.info("🧰 文本工具 %s 执行完成 -> %d 字结果", name, len(txt))
        parts.append("工具 %s 结果:\n%s" % (name, txt[:4000]))
    return "\n\n".join(parts) or "(没有结果)"


async def apply_text_memory(text: str, *, group_id: str, speaker: str,
                            payload: str | None, deps: TextToolDeps) -> str:
    """执行 [记住] payload；失败只 warning，返回清理后的文本。"""
    if payload is None:
        return text
    try:
        result = await deps.learn.execute(
            deps.store, deps.memory_target(group_id), speaker, payload,
            request_id=deps.request_id(), model=deps.model)
        _mark_main_reply_wrote(deps)
        deps.logger.info("自动记忆[文本协议] [%s] %s -- %s",
                         result.get("action"), result.get("title"), result.get("message"))
    except Exception as e:                                        # noqa: BLE001
        deps.logger.warning("文本记忆执行失败: %s", e)
    return text
