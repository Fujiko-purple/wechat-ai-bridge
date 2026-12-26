# -*- coding: utf-8 -*-
"""accounts.tests_alpha_probe —— Alpha 只读账号探针（MockTransport，不连真 Alpha）

跑法：python -m accounts.tests_alpha_probe
覆盖：
  1. GET /api/v1/accounts 的 Bearer 头 + 数字枚举归一化
  2. selected_account_id / selected 行 / by_wxid 匹配（去掉 _e407 后缀）
  3. locked / waiting_for_key -> key_missing
  4. 401 -> alpha_unauthorized；连接失败 -> alpha_unreachable（不抛）
  5. 短 TTL 缓存（同 key 第二次 cached=true；force 强制刷新）
"""
import httpx

from accounts import Account, alpha_probe

RESULTS = {"pass": 0, "fail": 0}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


PAYLOAD = {
    "accounts": [
        {"id": "uuid-brother", "subject_id": "wxid_brother_e407",
         "display_name": "账号甲", "state": 2, "handle_state": 4, "selected": True,
         "enabled": True, "usable": True, "ready": True, "verified": True,
         "last_error_code": "", "handle_error_code": ""},
        {"id": "uuid-qiu", "subject_id": "wxid_qiu_0ef6",
         "display_name": "助手乙", "state": 2, "handle_state": 1, "selected": False,
         "enabled": True, "usable": True, "ready": True, "verified": True,
         "last_error_code": "", "handle_error_code": ""},
    ],
    "count": 2,
    "selected_account_id": "uuid-brother",
    "source": "engine",
    "status": "ok",
}


def main():
    print("\n1) 归一化 + 鉴权头 + 选中行")
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        seen["path"] = request.url.path
        return httpx.Response(200, json=PAYLOAD)

    snap = alpha_probe.probe_alpha(
        {"weflow": {"base_url": "http://alpha.test", "token": "tok"}},
        transport=httpx.MockTransport(handler), force=True, ttl=0)
    ok(snap["ok"] is True and snap["count"] == 2, "ok=true + count=2")
    ok(seen["auth"] == "Bearer tok" and seen["path"] == "/api/v1/accounts",
       "Bearer token + /api/v1/accounts")
    row = snap["by_wxid"]["wxid_brother"]
    ok(row["state"] == "ready" and row["handle_state"] == "open",
       "state 2 -> ready / handle_state 4 -> open")
    ok(snap["selected_account_id"] == "uuid-brother"
       and snap["selected"]["display_name"] == "账号甲",
       "selected_account_id / selected 行")
    acct = Account(id="wxid_qiu", subject_id="wxid_qiu")
    matched = alpha_probe.match_account(snap, acct)
    ok(matched and matched["id"] == "uuid-qiu",
       "wxid_qiu 匹配 subject_id=wxid_qiu_0ef6（去后缀）")

    print("\n2) key_missing")
    ok(alpha_probe.key_missing({"state": "locked", "handle_state": "inactive"}) is True,
       "state=locked -> key_missing")
    ok(alpha_probe.key_missing({"state": "ready", "handle_state": "waiting_for_key"}) is True,
       "handle_state=waiting_for_key -> key_missing")
    ok(alpha_probe.key_missing({"state": "ready", "handle_state": "open",
                                "last_error_code": "ACCOUNT_DATABASE_KEY_REQUIRED"}) is True,
       "last_error_code 含 KEY_REQUIRED -> key_missing")
    ok(alpha_probe.key_missing({"state": "ready", "handle_state": "open"}) is False,
       "正常 ready/open -> 不缺 key")

    print("\n3) 401 / 连接失败（不抛）")
    def unauthorized(request):
        return httpx.Response(401, json={"error": {"code": "HTTP_API_UNAUTHORIZED"}})

    snap = alpha_probe.probe_alpha(
        {"weflow": {"base_url": "http://alpha.test", "token": "bad"}},
        transport=httpx.MockTransport(unauthorized), force=True, ttl=0)
    ok(snap["ok"] is False and snap["error_code"] == "alpha_unauthorized",
       "401 -> alpha_unauthorized")

    def boom(request):
        raise httpx.ConnectError("refused", request=request)

    snap = alpha_probe.probe_alpha(
        {"weflow": {"base_url": "http://alpha.test", "token": "tok2"}},
        transport=httpx.MockTransport(boom), force=True, ttl=0)
    ok(snap["ok"] is False and snap["error_code"] == "alpha_unreachable",
       "连接失败 -> alpha_unreachable（不抛）")

    print("\n4) TTL 缓存 / force")
    calls = {"n": 0}

    def counting(request):
        calls["n"] += 1
        return httpx.Response(200, json=PAYLOAD)

    cfg = {"weflow": {"base_url": "http://alpha.cache", "token": "cache-token"}}
    transport = httpx.MockTransport(counting)
    first = alpha_probe.probe_alpha(cfg, transport=transport, ttl=60, force=True)
    second = alpha_probe.probe_alpha(cfg, transport=transport, ttl=60, force=False)
    third = alpha_probe.probe_alpha(cfg, transport=transport, ttl=60, force=True)
    ok(calls["n"] == 2, "TTL 内第二次走缓存（只请求 2 次：first + force）")
    ok(first["cached"] is False and second["cached"] is True,
       "cached 标记：first=false / second=true")
    ok(third["cached"] is False, "force=True 强制刷新")

    print("\n5) 未配置 token -> configured=false")
    ok(alpha_probe.configured({"weflow": {"base_url": "http://alpha.test"}}) is False,
       "只有 base_url 不算已配置")
    ok(alpha_probe.configured({"weflow": {"base_url": "http://alpha.test",
                                          "token": "t"}}) is True,
       "base_url + token -> 已配置")

    print("")
    print("[%s] 共 %d 项检查通过，%d 项失败"
          % ("OK" if RESULTS["fail"] == 0 else "FAIL",
             RESULTS["pass"], RESULTS["fail"]))
    return 0 if RESULTS["fail"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
