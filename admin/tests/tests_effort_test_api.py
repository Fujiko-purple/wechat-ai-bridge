# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

import admin.webapp as _webapp                               # noqa: E402
import admin.routers.ai as _ai                               # noqa: E402

RESULTS = {"pass": 0, "fail": 0}
CAPTURED = []


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


class FakeStore:
    def kv_get(self, key, default=""):
        return default


class _FakeResp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload or {}
        self.text = text or json.dumps(self._payload, ensure_ascii=False)

    def json(self):
        return self._payload


class _FakeClient:
    """替身 httpx.Client：只记下 POST 的 body（不联网）。"""

    script = []

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def post(self, url, json=None, headers=None):
        CAPTURED.append({"url": url, "json": dict(json or {}), "headers": dict(headers or {})})
        if _FakeClient.script:
            return _FakeClient.script.pop(0)
        return _FakeResp(200, {"choices": [{"message": {"content": "收到"}}], "usage": {}})


def _make_app(tmp, settings):
    cfg = {
        "web": {
            "host": "127.0.0.1", "port": 8787,
            "stickers_dir": str(Path(tmp) / "stickers_empty"),
            "ai_settings_file": str(settings),
            "ai_models_catalog_file": str(Path(tmp) / "ai_models_catalog.json"),
        },
        "bot": {"name": "测试机器人", "groups": []},
        "ai": {},
        "accounts": {"registry_path": str(Path(tmp) / "accounts.json")},
    }
    old_seed = _webapp._seed_persona
    _webapp._seed_persona = lambda *a, **k: None
    try:
        app = _webapp.create_app(FakeStore(), None, cfg)
    finally:
        _webapp._seed_persona = old_seed
    return TestClient(app, base_url="http://127.0.0.1")


def _write_settings(path):
    data = {
        "providers": [{
            "id": "p1", "name": "主服务商", "enabled": True,
            "base_url": "https://p1.test/v1", "api_key": "sk-p1",
            "models": [{"id": "m1"}],
        }],
        "active_provider": "p1", "active_model": "m1",
        "reasoning_effort": "max", "temperature": 0.9,
    }
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _post(cli, body):
    CAPTURED.clear()
    r = cli.post("/api/ai/test", json=body)
    return r.status_code, r.json()


def main():
    tmp = Path(tempfile.mkdtemp(prefix="wxb-effort-api-"))
    sp = tmp / "ai_settings.json"
    _write_settings(sp)
    cli = _make_app(tmp, sp)

    print("\n1) ais-* + max -> 实际发 high（网页测试不再 400）")
    with mock.patch.object(_ai.httpx, "Client", _FakeClient):
        code, data = _post(cli, {"model": "ais-gemini-3.8-flash", "reasoning_effort": "max"})
    ok(code == 200 and data.get("ok") is True, "1 请求成功（ok=True）")
    ok(bool(CAPTURED) and CAPTURED[0]["json"].get("reasoning_effort") == "high",
       "1 发出的 body 是 reasoning_effort=high")
    ok(CAPTURED[0]["json"].get("max_tokens", 0) >= 512,
       "1 预算 512（思考型模型说一句「收到」也要 ~119 token，128 是险过）")
    ok(data.get("reasoning_effort") == "high", "1 响应报告实际发出 high")
    ok(data.get("reasoning_effort_requested") == "max", "1 响应保留用户请求的 max（能看出被改过）")

    print("\n2) payload 挡位优先于全局（显式 high 就发 high）")
    with mock.patch.object(_ai.httpx, "Client", _FakeClient):
        code, data = _post(cli, {"model": "ais-gemini-3.8-flash", "reasoning_effort": "high"})
    ok(data.get("ok") is True and CAPTURED[0]["json"].get("reasoning_effort") == "high",
       "2 显式 high 原样发出")

    print("\n3) payload 不传挡位 -> 用全局 max 并归一")
    with mock.patch.object(_ai.httpx, "Client", _FakeClient):
        code, data = _post(cli, {"model": "ais-gemini-3.8-flash"})
    ok(CAPTURED[0]["json"].get("reasoning_effort") == "high",
       "3 默认路径也归一（全局 max -> high）")
    ok(data.get("reasoning_effort_requested") == "max", "3 requested 记的是全局值")

    print("\n4) pg-* + max -> 原样（回归）")
    with mock.patch.object(_ai.httpx, "Client", _FakeClient):
        code, data = _post(cli, {"model": "pg-gemini-3.8-flash", "reasoning_effort": "max"})
    ok(CAPTURED[0]["json"].get("reasoning_effort") == "max", "4 pg 的 max 原样发出")
    ok(data.get("reasoning_effort") == "max", "4 响应也是 max")

    print("\n5) ais-* + low -> low（合法值不乱改）")
    with mock.patch.object(_ai.httpx, "Client", _FakeClient):
        code, data = _post(cli, {"model": "ais-gemini-3.8-flash", "reasoning_effort": "low"})
    ok(CAPTURED[0]["json"].get("reasoning_effort") == "low", "5 low 原样发出")

    print("\n6) 服务端 400 -> ok=False，但仍回报实际发出的挡位")
    _FakeClient.script = [_FakeResp(400, {"error": "boom"}, text=json.dumps({"error": "boom"}))]
    with mock.patch.object(_ai.httpx, "Client", _FakeClient):
        code, data = _post(cli, {"model": "ais-gemini-3.8-flash", "reasoning_effort": "max"})
    ok(data.get("ok") is False, "6 400 如实返回失败")
    ok(data.get("reasoning_effort") == "high", "6 仍报告实际发出的 high")
    ok(data.get("reasoning_effort_requested") == "max", "6 仍保留 requested=max")

    print("\n[%s] 共 %d 项检查通过，%d 项失败" % (
        "OK" if not RESULTS["fail"] else "FAIL", RESULTS["pass"], RESULTS["fail"]))
    return 1 if RESULTS["fail"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
