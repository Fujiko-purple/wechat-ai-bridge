# -*- coding: utf-8 -*-
"""llm/providers.py 的链构建测试（全 fake 设置）。"""
import logging
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from llm.providers import ProviderChainDeps, build_provider_chain

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


def deps(settings, *, cfg=None, allow=lambda b: True, breaker=lambda p: False,
         use_breaker=False, strict=False):
    return ProviderChainDeps(
        cfg=cfg or {"name": "cfg", "base_url": "http://cfg", "api_key": "k", "model": "cm"},
        chain_strict=strict, use_breaker=use_breaker, breaker_skip=True, ttfb_timeout=20,
        apply_settings=lambda: None, read_settings=lambda: settings,
        breaker_open=breaker, test_allows_base=allow, note_test_blocked=lambda n, b: None,
        logger=logging.getLogger("test"),
    )


def main():
    p1 = {"id": "p1", "name": "P1", "base_url": "http://p1", "api_key": "k1",
          "models": [{"id": "m1", "enabled": True}]}
    p2 = {"id": "p2", "name": "P2", "base_url": "http://p2", "api_key": "k2",
          "models": [{"id": "m2", "enabled": True}]}
    settings = {"providers": [p1, p2], "active_provider": "p1", "active_model": "m1"}
    chain = build_provider_chain(deps(settings))
    check([x["model"] for x in chain] == ["m1", "m2"], "active 第一，备用在后面")
    check(chain[0]["ttfb_timeout"] == 20, "ttfb 回退")
    check(build_provider_chain(deps({"providers": [p1]}, allow=lambda b: False)) == [], "闸门过滤")
    check(build_provider_chain(deps({}))[0]["name"] == "cfg", "无配置回落 config")
    check([x["model"] for x in build_provider_chain(deps(settings, use_breaker=True, breaker=lambda p: p["model"] == "m1"))] == ["m2"],
          "熔断项被跳过")
    check(len(build_provider_chain(deps(settings, use_breaker=True, breaker=lambda p: p["model"] == "m1"), include_tripped=True)) == 2,
          "include_tripped 保留熔断项")
    chain = build_provider_chain(deps(settings, strict=True))
    check([x["model"] for x in chain] == ["m1", "m2"], "严格模式链顺序")
    settings2 = {"providers": [p1], "active_provider": "p1", "active_model": "m1",
                 "failover": {"chain": [{"provider": "p1", "model": "m1"}]}}
    check(len(build_provider_chain(deps(settings2))) == 1, "显式链去重")
    if BAD:
        print("[FAIL] %d/%d" % (len(BAD), len(OK) + len(BAD)))
        for n in BAD: print(" -", n)
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
