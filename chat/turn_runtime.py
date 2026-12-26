# -*- coding: utf-8 -*-
"""handle() 编排的运行上下文（chat/turn_runtime.py）。

字段是显式契约：流水线只能读这里列出的依赖，避免把整个 bot 模块塞进背包。
"""
from __future__ import annotations

TURN_RUNTIME_FIELDS = frozenset({
    "CFG", "GROUP_NAMES", "IMG_BACKFILL", "IMG_MODE", "NAMES", "_START_GRACE",
    "_appmsg_text", "_build_turn_context", "_cue_hit", "_features_ctx",
    "_fetch_turn_images", "_gate_turn", "_last_fail_notice", "_msg_id", "_send",
    "asyncio", "brain", "build_reply_question", "catchup", "describe_image_sources",
    "display_name", "forge_kb", "get_self_wxid", "get_start_ts", "get_states",
    "images_from_weflow_history", "is_image", "json", "log", "looks_triggering",
    "msg_fingerprint", "normalize", "note_recent_image", "parse_command",
    "pick_images_for_turn", "prompt_log", "quote_fill", "quoted_context",
    "quoted_image", "recent_image_from_weflow", "recent_image_if_asked", "remember",
    "run_summarize", "selfmsg", "sender", "store", "time", "wf",
})


class TurnRuntime:
    __slots__ = ("_data",)
    FIELDS = TURN_RUNTIME_FIELDS

    def __init__(self, **kwargs):
        unknown = set(kwargs) - TURN_RUNTIME_FIELDS
        if unknown:
            raise TypeError("TurnRuntime 未知字段: %s" % ", ".join(sorted(unknown)))
        object.__setattr__(self, "_data", {k: kwargs[k] for k in TURN_RUNTIME_FIELDS if k in kwargs})

    def __getattr__(self, name):
        try:
            return self._data[name]
        except KeyError:
            raise AttributeError(name) from None

    def __setattr__(self, name, value):
        if name in TURN_RUNTIME_FIELDS:
            self._data[name] = value
        else:
            raise AttributeError(name)
