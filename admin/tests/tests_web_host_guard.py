# -*- coding: utf-8 -*-

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

os.environ.setdefault("WXBOT_TEST", "1")
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

from fastapi.testclient import TestClient                   # noqa: E402
import admin.webapp as W                                    # noqa: E402

RESULTS = {"pass": 0, "fail": 0}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


class FakeStore:


    def kv_get(self, key, default=None):
        return default

    def kv_set(self, key, value):
        return True

    def count(self, group_id=None):
        return 0

    def kb_list(self, *a, **kw):
        return []


def main() -> int:
    print("=" * 72)
    print("admin/tests_web_host_guard.py —— Host 白名单（DNS rebinding 防线）")
    print("=" * 72)

    tmp = Path(tempfile.mkdtemp(prefix="host-guard-"))
    cfg = {"bot": {"name": "守卫测试"}, "web": {"host": "127.0.0.1", "port": 8787},
           "paths": {"data": str(tmp / "data")}}
    (tmp / "data").mkdir(parents=True, exist_ok=True)
    app = W.create_app(FakeStore(), None, cfg)
    client = TestClient(app, base_url="http://127.0.0.1")

    def status_with(host: str, path: str = "/api/status", method: str = "GET"):
        headers = {"Host": host}
        if method == "GET":
            return client.get(path, headers=headers)
        return client.request(method, path, headers=headers, json={})

    print("\n1) Host 判定矩阵")
    for good in ("127.0.0.1", "localhost", "127.0.0.1:8787", "[::1]:8787"):
        r = status_with(good)
        ok(r.status_code == 200, "正常 Host %-20s -> %d" % (good, r.status_code))
    for bad in ("evil.attacker.com", "evil.attacker.com:8787", "attacker.example"):
        r = status_with(bad)
        ok(r.status_code == 400, "🔴 伪造 Host %-22s -> %d（必须 400）" % (bad, r.status_code))
    for ts in ("100.64.1.25", "100.64.0.1:8787"):
        r = status_with(ts)
        ok(r.status_code == 200, "⭐ Tailscale Host %-18s -> %d（必须留位置）" % (ts, r.status_code))
    for lan in ("192.168.1.20", "10.0.0.5", "172.16.0.9"):
        r = status_with(lan)
        ok(r.status_code == 200, "局域网 Host %-20s -> %d" % (lan, r.status_code))

    print("\n2) 危险端点在伪造 Host 下一律 400")
    evil = "evil.attacker.com"
    for method, path, label in (
        ("GET", "/api/messages", "读不到群聊"),
        ("PUT", "/api/ai/settings", "改不了 base_url"),
        ("POST", "/api/control/stop", "停不了机"),
        ("POST", "/api/heartbeat", "打不进心跳"),
        ("GET", "/api/persona", "读不到人设"),
        ("GET", "/api/usage", "读不到用量"),
    ):
        r = status_with(evil, path, method)
        ok(r.status_code == 400, "🔴 %s %-22s（伪造 Host）-> %d（%s）"
           % (method, path, r.status_code, label))

    print("\n3) 白名单本身")
    th = W._trusted_hosts(cfg)
    ok("*" not in th, "白名单里没有 '*'（通配等于没拦）：%s" % th)
    ok("127.0.0.1" in th and "localhost" in th, "白名单含 127.0.0.1 / localhost")
    # 🔴 2026-12-05 查到的真问题（**本套不改 webapp.py，只钉住现状 + 留记录**）：
    #    _in_test_process() 认的前缀是 test_/check_/dbg/debug/probe_/tmp/try_，而 v3 的测试
    #    全部叫 tests_*.py（复数）-> 这条放行对**每一个 v3 测试都不生效**（testserver 进不了白名单）。
    #    方向是**安全的那一边**（宁可 400 也不放行），所以不是漏洞，但它是死代码 + 未来的坑：
    #    以后谁写 `TestClient(create_app(...))` 不带 base_url，会拿到一片莫名其妙的 400。
    #    v3 现有 16 套带 create_app 的测试都传了 base_url=http://127.0.0.1，所以现在没人踩到。
    ok("testserver" not in th,
       "testserver 不在白名单（v3 的 tests_* 命名下 _in_test_process 不生效 —— 死代码，见注释）")
    saved_argv0 = sys.argv[0]
    try:
        sys.argv[0] = "bot.py"
        ok("testserver" not in W._trusted_hosts(cfg),
           "🔴 生产进程（argv0=bot.py）绝不放行 testserver")
        sys.argv[0] = "app/launcher.py"
        ok("testserver" not in W._trusted_hosts(cfg),
           "🔴 启动器进程（argv0=app/launcher.py）绝不放行 testserver")
    finally:
        sys.argv[0] = saved_argv0
    cfg2 = dict(cfg)
    cfg2["web"] = {"host": "0.0.0.0", "port": 8787}
    ok("0.0.0.0" not in W._trusted_hosts(cfg2), "web.host=0.0.0.0 不会进白名单")
    cfg3 = dict(cfg)
    cfg3["web"] = {"host": "127.0.0.1", "port": 8787, "trusted_hosts": ["nas.local"]}
    ok("nas.local" in W._trusted_hosts(cfg3), "web.trusted_hosts 里的额外名字进白名单")
    # ⚠️ 白名单是**建 app 时**算好的 -> 要验「配置里的名字真的放行」必须另起一个 app。
    app3 = W.create_app(FakeStore(), None, cfg3)
    client3 = TestClient(app3, base_url="http://127.0.0.1")
    ok(client3.get("/api/status", headers={"Host": "nas.local"}).status_code == 200,
       "配置里的名字真的放行（200）")
    ok(client3.get("/api/status", headers={"Host": "other.local"}).status_code == 400,
       "不在配置里的名字仍 400")

    print("\n4) 端口里藏域名（starlette 原版会放行的坑）")
    for tricky in ("127.0.0.1:8787.evil.com", "localhost.evil.com", "127.0.0.1.evil.com"):
        r = status_with(tricky)
        ok(r.status_code == 400,
           "🔴 %-28s -> %d（必须 400）" % (tricky, r.status_code))
    ok(W._strict_host_name("127.0.0.1:8787") == "127.0.0.1",
       "_strict_host_name 正常切端口")
    ok(W._strict_host_name("127.0.0.1:8787.evil.com") == "127.0.0.1:8787.evil.com",
       "_strict_host_name 端口不是纯数字就不切（整串当域名）")
    ok(W._strict_host_name("[::1]:8787") == "::1", "_strict_host_name 认 IPv6 字面量")

    print("\n5) 私网 IP 段判定")
    ok(W._is_private_ip_host("127.0.0.1") and W._is_private_ip_host("100.64.1.25"),
       "回环 + Tailscale 段算私网")
    ok(not W._is_private_ip_host("8.8.8.8"), "公网 IP 不算私网")
    ok(not W._is_private_ip_host("evil.attacker.com"), "域名不算私网 IP")
    ok(not W._is_private_ip_host(""), "空串不算私网 IP")

    print("")
    print("[%s] 共 %d 项检查通过，%d 项失败"
          % ("OK" if RESULTS["fail"] == 0 else "FAIL", RESULTS["pass"], RESULTS["fail"]))
    return 0 if RESULTS["fail"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
