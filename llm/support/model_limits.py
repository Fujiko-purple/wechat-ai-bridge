# -*- coding: utf-8 -*-
"""按「这家服务商 × 这个模型」取**厂商自己声明的输出上限**（llm/support/model_limits.py）。

为什么（2026-11-30 用户定，B 方案）
==================================
`max_tokens` 是**输出上限**（思考 + 正文共用这一个数）。以前我们本地写死 32000，
而 ais2api 的 `/v1/models` 里明写 `gemini-4-hydrogen` 的 `output_token_limit = 65536` ——
用户要的是「**厂商允许多少就用多少，本地只做兜底**」。

做法
====
GET `{base_url}/models`（OpenAI 兼容），按 (base_url, model) 缓存：
  · 读到数字      -> 缓存 10 分钟
  · 读不到/失败   -> 缓存 60 秒，返回 None
**绝不抛、绝不猜**：拿不到就返回 None，调用方保留本地预算，行为跟以前完全一样。

字段兼容（不同网关叫法不一样）：output_token_limit / max_output_tokens /
max_completion_tokens / output_tokens —— 取第一个正整数。
"""
from __future__ import annotations

import time
from typing import Any, Optional

from net import egress as _egress

#: 成功结果缓存多久（秒）
CACHE_TTL = 600.0
#: 失败结果缓存多久（秒）——短一点，别让一次抖动锁死十分钟
FAIL_TTL = 60.0
#: 单次查询超时（秒）——只是读模型列表，不该拖慢回复
DEFAULT_TIMEOUT = 5.0
#: 各个网关对「输出上限」的字段叫法
_LIMIT_FIELDS = ("output_token_limit", "max_output_tokens",
                 "max_completion_tokens", "output_tokens")

#: (base_url, model) -> (过期时刻, 上限或 None)
_cache: dict[tuple[str, str], tuple[float, Optional[int]]] = {}


def clear_cache() -> None:
    """清空缓存（测试/换配置后用）。"""
    _cache.clear()


def _as_positive_int(v: Any) -> Optional[int]:
    """数字 / 数字字符串 -> 正整数；其它（bool、0、负数、乱码）-> None。"""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        n = int(v)
        return n if n > 0 else None
    if isinstance(v, str):
        s = v.strip()
        if s.isdigit():
            n = int(s)
            return n if n > 0 else None
    return None


def _pick_limit(entry: dict) -> Optional[int]:
    for name in _LIMIT_FIELDS:
        n = _as_positive_int(entry.get(name))
        if n:
            return n
    return None


def _find_model(payload: Any, model: str) -> Optional[dict]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return None
    for item in data:
        if isinstance(item, dict) and str(item.get("id") or "") == model:
            return item
    return None


def _models_url(base_url: str) -> str:
    return str(base_url or "").strip().rstrip("/") + "/models"


async def fetch_limits(base_url: str, api_key: str, model: str, *,
                       timeout: float = DEFAULT_TIMEOUT, transport=None) -> Optional[int]:
    """真去查一次（不走缓存）；任何失败返回 None，绝不抛。"""
    url = _models_url(base_url)
    if not str(base_url or "").strip() or not str(model or "").strip():
        return None
    headers = {"Authorization": "Bearer " + api_key} if api_key else {}
    try:
        client = _egress.async_client(url, timeout=float(timeout), transport=transport)
        try:
            resp = await client.get(url, headers=headers)
        finally:
            await client.aclose()
        if resp.status_code != 200:
            return None
        payload = resp.json()
        entry = _find_model(payload, str(model))
        if not entry:
            return None
        return _pick_limit(entry)
    except Exception:                                     # noqa: BLE001 - 查不到就用本地预算
        return None


async def output_limit(base_url: str, api_key: str, model: str, *,
                       timeout: float = DEFAULT_TIMEOUT, transport=None,
                       ttl: float = CACHE_TTL, fail_ttl: float = FAIL_TTL,
                       now=None) -> Optional[int]:
    """厂商声明的输出上限；读不到返回 None（调用方回落本地预算）。

    🔴 缓存键是 (base_url, model) —— 不同模型上限不同（4-hydrogen 65536 / 4-carbon 32768 /
       TTS 16384），绝不能用「这家服务商一个数」糊过去。
    """
    key = (str(base_url or "").strip(), str(model or "").strip())
    if not key[0] or not key[1]:
        return None
    now = time.time() if now is None else float(now)
    hit = _cache.get(key)
    if hit and hit[0] > now:
        return hit[1]
    value = await fetch_limits(base_url, api_key, model, timeout=timeout, transport=transport)
    _cache[key] = (now + (ttl if value else fail_ttl), value)
    return value


__all__ = ["CACHE_TTL", "FAIL_TTL", "DEFAULT_TIMEOUT", "clear_cache",
           "fetch_limits", "output_limit"]
