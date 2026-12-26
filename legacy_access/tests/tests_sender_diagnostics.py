# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import sys

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import httpx  # noqa: E402
from legacy_access import sender as sender_mod  # noqa: E402


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def build_sender(response: httpx.Response):
    transport = httpx.MockTransport(lambda request: response)
    client = httpx.AsyncClient(transport=transport)
    s = sender_mod.HookSender("http://hook.test")
    s._client = lambda timeout: client
    return s, client


async def main():
    old = sender_mod.is_test_process
    sender_mod.is_test_process = lambda: False
    cap = Capture()
    lg = logging.getLogger("sender")
    lg.addHandler(cap)
    lg.setLevel(logging.DEBUG)
    try:
        s0 = sender_mod.HookSender("http://127.0.0.1:30001")
        c0 = s0._client(3)
        assert c0.trust_env is False, "Hook 是本机地址，必须绕过系统代理"
        await c0.aclose()
        print("[OK] Hook client 关闭 trust_env，绕过 127.0.0.1 系统代理")

        s, client = build_sender(httpx.Response(200, content=b""))
        ok = await s.send_text("g", "hello")
        await client.aclose()
        assert ok is False
        assert any("HTTP 200" in x and "body_len=0" in x for x in cap.lines), cap.lines
        print("[OK] 空 body 记录 HTTP 状态与长度")

        cap.lines.clear()
        s, client = build_sender(httpx.Response(200, text="not-json"))
        ok = await s.send_text("g", "hello")
        await client.aclose()
        assert ok is False
        assert any("not-json" in x for x in cap.lines), cap.lines
        print("[OK] 非 JSON body 记录原始响应")

        cap.lines.clear()
        s, client = build_sender(httpx.Response(200, json={"ret": -1, "msg": "fail"}))
        ok = await s.send_text("g", "hello")
        await client.aclose()
        assert ok is False
        assert any("ret" in x and "fail" in x for x in cap.lines), cap.lines
        print("[OK] ret != 0 记录 HTTP 状态与 body")

        cap.lines.clear()
        s, client = build_sender(httpx.Response(200, json={"ret": 0, "msg": "ok"}))
        ok = await s.send_text("g", "hello")
        await client.aclose()
        assert ok is True
        assert any("发送成功" in x for x in cap.lines), cap.lines
        print("[OK] 成功路径不误报")

        print("[OK] 共 5 项检查通过")
    finally:
        sender_mod.is_test_process = old
        lg.removeHandler(cap)


if __name__ == "__main__":
    asyncio.run(main())
