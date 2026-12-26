# -*- coding: utf-8 -*-

from __future__ import annotations

from urllib.parse import urlsplit

import httpx


def is_local_url(url: str) -> bool:

    host = (urlsplit(str(url or "")).hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1"} or host.startswith("127.")


def sync_client(url: str, *, timeout: float | httpx.Timeout, transport=None,
                **kwargs) -> httpx.Client:
    """同步客户端：本地直连，外部走系统代理。"""
    options = dict(kwargs)
    options.setdefault("trust_env", not is_local_url(url))
    if transport is not None:
        options["transport"] = transport
    return httpx.Client(timeout=timeout, **options)


def async_client(url: str, *, timeout: float | httpx.Timeout, transport=None,
                 **kwargs) -> httpx.AsyncClient:
    """异步客户端：本地直连，外部走系统代理。"""
    options = dict(kwargs)
    options.setdefault("trust_env", not is_local_url(url))
    if transport is not None:
        options["transport"] = transport
    return httpx.AsyncClient(timeout=timeout, **options)
