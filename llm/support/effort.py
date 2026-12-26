# -*- coding: utf-8 -*-
"""reasoning_effort 挡位兼容（按模型族归一 + 记住被拒过的组合）。

从 llm/brain.py 原样搬出（2026-10-19 后端结构拆分）。整块搬的原因：
  · _EFFORT_UNSUPPORTED / _EFFORT_NOTED 是**本功能私有**的进程内记忆，
    跟着函数一起搬才只有一个事实源（brain.py 里是 re-export 的同一个对象）。
  · effort_for_model / _effort_reject_reason 被 brain 的调用链与 admin /api 使用；
    brain.py 保留同名 re-export，外部 import 路径不变。

⚠️ 唯一的「状态」是这两张**模块私有**表；它们不被其它模块直接改写（只经
   mark_effort_unsupported / reset_effort_memory）—— 不构成「状态两个源」。
"""
import time

from llm.support.errors import _brief_err, _http_status
from llm.support.caps import _TOOLS_REJECT_STATUS


# ============================================================

# ============================================================

#:   · ais-*   -> 不认 "max"：400 INVALID_ARGUMENT「Invalid reasoning_effort: max.
#:                Valid values are: high, low, medium, minimal, none」；认 "high"

#: 所以挡位要按「模型族」归一，而不是逼用户在全局挡位里二选一（pg 要 max、ais 只有 high，
#: 改全局就会让另一边吃亏）。映射只做**等价语义**（max 在 ais 那边最接近的合法值就是 high）。
_EFFORT_MAX_ALIAS = {"ais-": "high"}


_EFFORT_UNSUPPORTED: dict = {}
#: 只提示一次（避免每轮请求都刷一行日志）
_EFFORT_NOTED: set = set()


def _effort_key(base_url: str, model: str) -> tuple:
    return (str(base_url or "").strip().rstrip("/"), str(model or "").strip())


def effort_for_model(base_url: str, model: str, effort: str) -> str:
    """按「模型族」把挡位改成目标模型能接受的值；返回 "" = 这次请求**不发**该参数。"""
    eff = str(effort or "").strip()
    if not eff:
        return ""
    if _effort_key(base_url, model) in _EFFORT_UNSUPPORTED:
        return ""
    mid = str(model or "").strip()
    if eff.lower() == "max":
        for prefix, alias in _EFFORT_MAX_ALIAS.items():
            if mid.startswith(prefix):
                return alias
    return eff


def _strip_effort(kw: dict) -> dict:
    """去掉 reasoning_effort（**不原地改**）。"""
    return {k: v for k, v in (kw or {}).items() if k != "reasoning_effort"}


def mark_effort_unsupported(base_url: str, model: str, *, reason: str = "") -> dict:
    """记「这个地址+模型不认当前挡位」-> 后续请求不再声明 reasoning_effort。"""
    ent = {"since": time.time(), "reason": str(reason or "")[:300]}
    _EFFORT_UNSUPPORTED[_effort_key(base_url, model)] = ent
    return ent


def effort_unsupported(base_url: str, model: str) -> dict | None:
    """取这个「地址+模型」的挡位旁路（没有返回 None）—— 给网页/排查看。"""
    return _EFFORT_UNSUPPORTED.get(_effort_key(base_url, model))


def reset_effort_memory() -> None:
    """清空挡位内存表 —— **只给测试用**（生产进程没有调用方）。"""
    _EFFORT_UNSUPPORTED.clear()
    _EFFORT_NOTED.clear()


def _effort_reject_reason(e: BaseException) -> str:

    if _http_status(e) not in _TOOLS_REJECT_STATUS:
        return ""
    txt = _brief_err(e)
    low = txt.lower()
    if "reasoning_effort" in low or "reasoning effort" in low or "reasoning-effort" in low:
        return txt
    return ""
