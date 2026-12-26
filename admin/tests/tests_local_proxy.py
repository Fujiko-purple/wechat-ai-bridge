# -*- coding: utf-8 -*-
"""本地服务 URL 的代理绕过判定（不发网络）。"""
from __future__ import annotations

import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from admin.routers.ai import _is_loopback_url  # noqa: E402


def main():
    assert _is_loopback_url("http://127.0.0.1:8788/v1/models")
    assert _is_loopback_url("http://localhost:8788/v1/models")
    assert _is_loopback_url("http://[::1]:8788/v1/models")
    assert _is_loopback_url("http://127.9.9.9:8788/v1/models")
    assert not _is_loopback_url("https://api.example.com/v1/models")
    assert not _is_loopback_url("http://10.0.0.5:8788/v1/models")
    print("[OK] 本地 URL 判定：127/localhost/::1 绕过代理")
    print("[OK] 共 1 项检查通过")


if __name__ == "__main__":
    main()
