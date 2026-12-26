# -*- coding: utf-8 -*-
"""统一出站 HTTP 工厂测试；不发网络。"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from net import egress  # noqa: E402


async def main():
    assert egress.is_local_url("http://127.0.0.1:30001")
    assert egress.is_local_url("http://localhost:8788/v1")
    assert egress.is_local_url("http://[::1]:8788/v1")
    assert egress.is_local_url("http://127.9.9.9:8788")
    assert not egress.is_local_url("https://api.example.com/v1")
    assert not egress.is_local_url("http://10.0.0.5:8788")
    print("[OK] local/external 分类")

    c_local = egress.sync_client("http://127.0.0.1:30001", timeout=1)
    c_ext = egress.sync_client("https://api.example.com", timeout=1)
    try:
        assert c_local.trust_env is False
        assert c_ext.trust_env is True
    finally:
        c_local.close()
        c_ext.close()
    print("[OK] sync 本地直连/外部代理")

    a_local = egress.async_client("http://127.0.0.1:30001", timeout=1)
    a_ext = egress.async_client("https://api.example.com", timeout=1)
    try:
        assert a_local.trust_env is False
        assert a_ext.trust_env is True
    finally:
        await a_local.aclose()
        await a_ext.aclose()
    print("[OK] async 本地直连/外部代理")

    transport = __import__("httpx").MockTransport(lambda request: __import__("httpx").Response(200))
    c_transport = egress.async_client("http://127.0.0.1:30001", timeout=1, transport=transport)
    try:
        assert c_transport.trust_env is False
    finally:
        await c_transport.aclose()
    print("[OK] transport 注入保留")

    print("[OK] 共 4 项检查通过")


if __name__ == "__main__":
    asyncio.run(main())
