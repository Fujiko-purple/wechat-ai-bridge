# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
from web_bundle import web_js_text, web_css_text, web_js_files, node_check_all  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

import admin.webapp as _webapp                               # noqa: E402

RESULTS = {"pass": 0, "fail": 0}
WEB = BASE / "admin" / "web"
EXA_KEY = "00000000-0000-4000-8000-000000000001"
PARALLEL_KEY = ("test-" + "x" * 35)


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


class FakeStore:
    """/api/status / failover 等会读 kv；测试给空值即可。"""

    def kv_get(self, key, default=""):
        return default


def _settings_payload():
    return {
        "providers": [{
            "id": "p1", "name": "主服务商", "enabled": True,
            "base_url": "https://p1.test/v1", "api_key": "sk-p1",
            "models": [{"id": "m1"}, {"id": "m2"}],
        }],
        "active_provider": "p1", "active_model": "m1",
        "search": {
            "enabled": True, "provider": "p1", "model": "m1",
            "chain": [{"provider": "p1", "model": "m1"},
                      {"provider": "p1", "model": "m2"}],
        },
    }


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
    return app, TestClient(app, base_url="http://127.0.0.1")


def _search(settings):
    try:
        return (json.loads(settings.read_text(encoding="utf-8")).get("search") or {})
    except Exception:                                        # noqa: BLE001
        return {}


def _chain(view):
    return [x.get("type") for x in (view.get("search_chain") or [])]


def static_checks():
    print("\n9) 静态前端契约：链式 UI / 三家 Key / node --check")
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = web_js_text(WEB)
    css = web_css_text(WEB)
    ok('id="seaProvChainRows"' in html and 'id="seaChainAdd"' in html,
       "人设页有「搜索供应商链」容器 + 「+ 加一家」")
    ok('data-seakey="tavily"' in html and 'data-seakey="exa"' in html
       and 'data-seakey="parallel"' in html,
       "三家 Key 面板（Tavily / Exa / Parallel）都在")
    ok('id="seaTavilyKey"' in html and 'id="seaExaKey"' in html
       and 'id="seaParallelKey"' in html,
       "三家各有一个 Key 输入框")
    ok(html.count('type="password"') >= 3, "三个 Key 输入框都是 password")
    ok('id="seaModeNative"' not in html and 'id="seaModeTavily"' not in html,
       "旧的「二选一」单选已移除（升级成链）")
    ok("search_chain" in js and "has_exa_key" in js and "has_parallel_key" in js,
       "前端走 search_chain / has_exa_key / has_parallel_key")
    ok("exa_api_key" in js and "parallel_api_key" in js and "tavily_api_key" in js,
       "前端按字段保存三家 Key")
    ok("function saveSeaChain" in js and "function addSeaChainRow" in js
       and "SEA_CHAIN_MAX" in js,
       "链的保存 / 加一家 / 上限逻辑在前端")
    ok("send('PUT', '/api/search/settings', { search_chain: chain })" in js,
       "改链只 PUT search_chain（不覆盖模型链数据）")
    ok(".sea-chain-row" in css and ".sea-keybox" in css,
       "链行 / Key 面板有样式")
    ok("provider_mode" not in js, "前端不再依赖 provider_mode（路由只认链）")
    _st, _bad = node_check_all(WEB)
    if _st is None:
        print("  [SKIP] 没装 node，跳过 js 语法校验")
        return
    ok(_st, "node --check 全部 %d 个 js 通过" % len(web_js_files(WEB)))


def main():
    old_root = os.environ.get("WXBOT_DATA_ROOT")
    tmp = tempfile.mkdtemp(prefix="wxb-tavily-api-")
    os.environ["WXBOT_DATA_ROOT"] = str(Path(tmp) / "data")
    settings = Path(tmp) / "ai_settings.json"
    try:
        settings.write_text(json.dumps(_settings_payload(), ensure_ascii=False, indent=2),
                            encoding="utf-8")
        app, client = _make_app(tmp, settings)

        # ============ 1. 初始 GET ============
        print("\n1) 初始 GET：老配置合成 [model] / 无 Key / 不回明文")
        r = client.get("/api/search/settings")
        ok(r.status_code == 200, "GET 200")
        d = r.json()
        ok(_chain(d) == ["model"], "没有 search_chain 时按 provider_mode 合成 [model]")
        ok(d["search_chain"][0].get("configured") is True, "model 项 configured=true")
        ok(d.get("provider_mode") == "native", "provider_mode=native（兼容字段）")
        ok(d.get("has_tavily_key") is False and d.get("has_exa_key") is False
           and d.get("has_parallel_key") is False, "三家 Key 都是 false")
        ok("tavily_api_key" not in d and "exa_api_key" not in d
           and "parallel_api_key" not in d, "响应里没有 *_api_key 字段")
        ok("tvly-" not in r.text, "响应里没有任何 Key 片段")

        # ============ 2. 坏 Tavily Key ============
        print("\n2) PUT 坏 Tavily Key：400，且不落盘")
        for bad in ("abc", "tvly-", "tvly abc123"):
            r = client.put("/api/search/settings", json={"tavily_api_key": bad})
            ok(r.status_code == 400, "坏 Key %r -> 400" % bad)
            ok("tvly-" in r.text and "格式" in r.text, "400 文案说明应以 tvly- 开头")
        ok("tavily_api_key" not in _search(settings), "坏 Key 没有写进 ai_settings.json")

        # ============ 3. 好 Tavily Key ============
        print("\n3) PUT 好 Key -> 200；GET 脱敏（只有 has_tavily_key）")
        key = ("tvly-" + "abc" + "1" * 5)
        r = client.put("/api/search/settings",
                       json={"provider_mode": "tavily", "tavily_api_key": key})
        ok(r.status_code == 200, "PUT 200")
        body = r.json()
        ok(body.get("has_tavily_key") is True and _chain(body) == ["tavily", "model"],
           "PUT 响应 has_tavily_key=true / 链=[tavily, model]（provider_mode 兼容换算）")
        ok(key not in r.text, "PUT 响应不回明文 Key")
        sec = _search(settings)
        ok(sec.get("tavily_api_key") == key and sec.get("provider_mode") == "tavily",
           "文件 search 段已落盘 Key + provider_mode")
        ok(sec.get("search_chain") == [{"type": "tavily"}, {"type": "model"}],
           "只传 provider_mode=tavily -> 合成链 [tavily, model]")
        ok(sec.get("provider") == "p1" and sec.get("model") == "m1"
           and len(sec.get("chain") or []) == 2,
           "模型链 provider/model/chain 原样保留（切搜索链不清数据）")
        d = client.get("/api/search/settings").json()
        ok(d.get("has_tavily_key") is True and _chain(d) == ["tavily", "model"],
           "GET 立即反映（下一轮搜索生效，不用重启）")
        ok("tavily_api_key" not in d and key not in json.dumps(d, ensure_ascii=False),
           "GET 不回明文 Key")

        # ============ 4. 保存其它设置不丢 ============
        print("\n4) 改模型/服务商后 Key 与链不丢（webapp._norm_search 白名单的保活层）")
        r = client.put("/api/ai/settings", json={"active_model": "m1"})
        ok(r.status_code == 200, "PUT /api/ai/settings 200")
        ok(_search(settings).get("tavily_api_key") == key, "普通 AI 设置保存后 Key 仍在文件里")
        ok(_search(settings).get("search_chain") == [{"type": "tavily"}, {"type": "model"}],
           "search_chain 也保活（白名单外子键不会被丢）")
        d = client.get("/api/search/settings").json()
        ok(d.get("has_tavily_key") is True and _chain(d) == ["tavily", "model"],
           "GET 仍显示已配置 Tavily + 链")
        r = client.put("/api/ai/providers/p1", json={"enabled": True})
        ok(r.status_code == 200 and _search(settings).get("tavily_api_key") == key,
           "改服务商（另一条保存路径）后 Key 也不丢")

        # ============ 5. provider_mode 兼容 ============
        print("\n5) provider_mode 兼容换算；切链不清 Key")
        r = client.put("/api/search/settings", json={"provider_mode": "native"})
        ok(r.status_code == 200, "PUT native 200")
        sec = _search(settings)
        ok(sec.get("tavily_api_key") == key, "Key 保留（切模型链不清 Key，下次切回不用重填）")
        ok(sec.get("search_chain") == [{"type": "model"}], "native -> 链=[model]")
        ok(_chain(client.get("/api/search/settings").json()) == ["model"], "GET 链=[model]")
        r = client.put("/api/search/settings", json={"provider": "tavily"})
        ok(r.status_code == 200, "provider=tavily 不走服务商列表校验（200）")
        ok(_chain(client.get("/api/search/settings").json()) == ["tavily", "model"],
           "provider=tavily -> 兼容链 [tavily, model]")
        r = client.put("/api/search/settings", json={"provider_mode": "bogus"})
        ok(r.status_code == 400, "非法 provider_mode -> 400")
        r = client.put("/api/search/settings", json={"tavily_api_key": ""})
        ok(r.status_code == 200 and r.json().get("has_tavily_key") is False,
           "空串 = 清除 Key")
        ok(_search(settings).get("search_chain") == [{"type": "tavily"}, {"type": "model"}],
           "清除 Key 不改链（只清凭证，下一轮这家会被跳过）")

        # ============ 6. 链校验 ============
        print("\n6) search_chain：白名单 / 去重 / 最多 4 项 / 空链 / 非数组")
        r = client.put("/api/search/settings",
                       json={"search_chain": [{"type": "exa"}, {"type": "exa"},
                                              {"type": "model"}]})
        ok(r.status_code == 200, "合法链 PUT 200")
        ok(_search(settings).get("search_chain") == [{"type": "exa"}, {"type": "model"}],
           "重复 type 去重（保留第一次出现的位置）")
        r = client.put("/api/search/settings", json={"search_chain": [{"type": "bing"}]})
        ok(r.status_code == 400 and "不支持" in r.text, "未知 type -> 400（不静默丢）")
        r = client.put("/api/search/settings",
                       json={"search_chain": [{"type": "tavily"}, {"type": "exa"},
                                              {"type": "parallel"}, {"type": "model"},
                                              {"type": "model"}]})
        ok(r.status_code == 400 and "最多" in r.text, "超过 4 项 -> 400")
        r = client.put("/api/search/settings", json={"search_chain": []})
        ok(r.status_code == 400 and "至少" in r.text, "空链 -> 400")
        r = client.put("/api/search/settings", json={"search_chain": "tavily"})
        ok(r.status_code == 400, "非数组 -> 400")
        ok(_search(settings).get("search_chain") == [{"type": "exa"}, {"type": "model"}],
           "坏请求不落盘（链仍是上一次的合法值）")
        r = client.put("/api/search/settings",
                       json={"search_chain": [{"type": "parallel"}, {"type": "tavily"},
                                              {"type": "exa"}, {"type": "model"}]})
        ok(r.status_code == 200, "四家全上 -> 200")
        d = r.json()
        ok(_chain(d) == ["parallel", "tavily", "exa", "model"], "顺序即优先级，原样回显")
        ok(all(set(x.keys()) == {"type", "configured"} for x in d["search_chain"]),
           "GET/PUT 的链项是脱敏视图（只有 type + configured）")

        # ============ 7. Exa / Parallel Key ============
        print("\n7) Exa / Parallel Key 校验与脱敏")
        for bad_exa in ("abc", EXA_KEY[:-1], "f" * 36):
            r = client.put("/api/search/settings", json={"exa_api_key": bad_exa})
            ok(r.status_code == 400 and "Exa" in r.text, "坏 Exa Key %r -> 400" % bad_exa[:18])
        ok("exa_api_key" not in _search(settings), "坏 Exa Key 不落盘")
        r = client.put("/api/search/settings", json={"exa_api_key": EXA_KEY})
        ok(r.status_code == 200 and r.json().get("has_exa_key") is True, "好 Exa Key -> 200")
        ok(EXA_KEY not in r.text, "Exa 明文不回传")
        r = client.put("/api/search/settings", json={"exa_api_key": " " + EXA_KEY + " "})
        ok(r.status_code == 200 and _search(settings).get("exa_api_key") == EXA_KEY,
           "Exa Key 前后空格会被 strip")
        for bad_par in ("short", "x" * 39, "a" * 39 + "!", "a" * 20 + " " + "b" * 20):
            r = client.put("/api/search/settings", json={"parallel_api_key": bad_par})
            ok(r.status_code == 400 and "Parallel" in r.text,
               "坏 Parallel Key（%d 字符）-> 400" % len(bad_par))
        r = client.put("/api/search/settings", json={"parallel_api_key": PARALLEL_KEY})
        ok(r.status_code == 200 and r.json().get("has_parallel_key") is True,
           "好 Parallel Key（40+，含 -）-> 200（真实 Key 带连字符）")
        ok(PARALLEL_KEY not in r.text, "Parallel 明文不回传")
        r = client.put("/api/search/settings", json={"tavily_api_key": key})
        d = client.get("/api/search/settings").json()
        ok(d.get("has_tavily_key") and d.get("has_exa_key") and d.get("has_parallel_key"),
           "三家都配好后 GET 三个 has_* 全 true")
        body = json.dumps(d, ensure_ascii=False)
        ok(key not in body and EXA_KEY not in body and PARALLEL_KEY not in body,
           "GET 响应里没有任何一家的明文 Key")
        flags = {x["type"]: x["configured"] for x in d["search_chain"]}
        ok(flags.get("tavily") is True and flags.get("exa") is True
           and flags.get("parallel") is True and flags.get("model") is True,
           "链里每家的 configured 与 Key 状态一致")

        # ============ 8. 只发链不覆盖模型链 ============
        print("\n8) 只发 search_chain 时，模型链 provider/model/chain 不被覆盖")
        before = _search(settings)
        r = client.put("/api/search/settings",
                       json={"search_chain": [{"type": "exa"}, {"type": "model"}]})
        after = _search(settings)
        ok(r.status_code == 200, "PUT 200")
        ok(after.get("provider") == before.get("provider")
           and after.get("model") == before.get("model")
           and after.get("chain") == before.get("chain"),
           "provider/model/chain 原样保留")
        ok(after.get("tavily_api_key") == key and after.get("exa_api_key") == EXA_KEY,
           "三家 Key 也原样保留")
        ok(_chain(client.get("/api/search/settings").json()) == ["exa", "model"],
           "GET 链=[exa, model]（改完下一轮搜索生效）")

        # ============ 9. 前端静态契约 ============
        static_checks()

    finally:
        if old_root is None:
            os.environ.pop("WXBOT_DATA_ROOT", None)
        else:
            os.environ["WXBOT_DATA_ROOT"] = old_root
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败"
              % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
