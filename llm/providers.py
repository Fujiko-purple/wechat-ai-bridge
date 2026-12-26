# -*- coding: utf-8 -*-
"""服务商链构建（llm/providers.py）。

从 Brain._provider_chain 搬出：只负责「有哪些可用的 厂商+模型、按什么顺序试」；
真正的请求/重试/故障转移仍在 Brain._chat。依赖全部由 ProviderChainDeps 注入。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from llm.aux_chain import fo_ttfb_map, ttfb_of


@dataclass
class ProviderChainDeps:
    cfg: dict
    chain_strict: bool
    use_breaker: bool
    breaker_skip: bool
    ttfb_timeout: float
    apply_settings: Callable[[], None]
    read_settings: Callable[[], dict]
    breaker_open: Callable[[dict], bool]
    test_allows_base: Callable[[str], bool]
    note_test_blocked: Callable[[str, str], None]
    logger: Any
    last_sig: Any = None


def build_provider_chain(deps, include_tripped: bool = False) -> list[dict]:

    deps.apply_settings()          # mtime 门控：网页改完立刻生效
    data = deps.read_settings()
    chain: list[dict] = []
    seen: set = set()

    def _ttfb_of(model: str, base: str) -> float:
        """首字节超时**四级回退**：链项级（网页故障转移逐行配的）> 模型级 > 服务商级 > 全局。
        实现搬到 aux_chain.ttfb_of / fo_ttfb_map（brain 的 _provider_chain 有体积上限，
        加在这里会超）。provs 是晚绑定的 —— 调用发生在 add() 里，那时早已赋值。"""
        return ttfb_of(model, base, provs, fo_ttfb_map(data, provs), deps.ttfb_timeout)

    def add(name, base, key, model, allow_dup=False):
        base = str(base or "").strip()
        model = str(model or "").strip()
        if not base or not model:
            return
        # ⚙️ 闸门（默认关）：打开时只放行白名单三家（过滤 + 明确日志）
        if not deps.test_allows_base(base):
            deps.note_test_blocked(str(name or ""), base)
            return
        sig = (base, model)          # ⚠️ 去重按「厂商+模型」——同家不同模型要能同时上链
        if not allow_dup:
            if sig in seen:
                return
            seen.add(sig)
        chain.append({
            "name": str(name or base).strip(),
            "base_url": base,
            "api_key": str(key or "").strip(),
            "model": model,
            # task-126：**这一次尝试**该用多久首字节预算（三级回退的结果，随链一起传下去）
            "ttfb_timeout": _ttfb_of(model, base),
        })

    provs = data.get("providers")
    if isinstance(provs, list) and provs:
        active_id = str(data.get("active_provider") or "").strip()
        active_model = str(data.get("active_model") or "").strip()
        usable = [p for p in provs if isinstance(p, dict) and p.get("enabled", True)]
        active = next((p for p in usable if str(p.get("id") or "") == active_id), None)
        if active is None and usable:
            active = usable[0]              # active 指丢了 -> 第一个启用的顶上
        def net_key(p):
            # active 那家没写 key 时回落到 config.yaml 的 key（= 老行为，别把人搞挂）
            return p.get("api_key") or (deps.cfg.get("api_key", "") if p is active else "")

        def first_model(p):
            ms = [m for m in (p.get("models") or [])
                  if isinstance(m, dict) and m.get("enabled", True)]
            return str(ms[0].get("id") or "") if ms else ""

        by_id = {str(p.get("id") or ""): p for p in usable}
        fo = data.get("failover")
        explicit = fo.get("chain") if isinstance(fo, dict) and isinstance(fo.get("chain"), list) else None

        # active 永远排第一（它才是"当前服务商"）；显式链只决定**备用顺序 + 备用模型**
        if active is not None and not (deps.chain_strict and explicit):
            mid = active_model or first_model(active)
            if mid:
                add(active.get("name") or active.get("id") or active.get("base_url"),
                    active.get("base_url"), net_key(active), mid)

        if explicit:
            # 网页「故障转移」块写的显式顺序：failover.chain = [{"provider": id, "model": id}, ...]
            for e in explicit:
                if not isinstance(e, dict):
                    continue
                pid = str(e.get("provider") or e.get("provider_id") or "").strip()
                p = by_id.get(pid)
                if p is None:
                    if pid:
                        deps.logger.warning(f"⚠️ failover.chain 里的服务商「{pid}」不存在或已停用，跳过")
                    continue
                # ⚠️ 这里**不能**因为"是我的 active 那家"就跳过 ——
                #    同一家的**另一个模型**是完全合法的备用（模型级故障：空响应/不支持 tools/被下线）。
                #    active 那条已经排在最前了，重复的组合由 add() 按 (base_url, model) 自己去重。
                mid = str(e.get("model") or "").strip()
                known = {str(m.get("id") or "") for m in (p.get("models") or [])
                         if isinstance(m, dict)}
                if mid and known and mid not in known:
                    # 写了这家没有的模型名（多半是手改过列表/打字错）-> 回落，别让它一直 400
                    deps.logger.warning(f"⚠️ failover.chain 里的模型「{mid}」不在服务商「{p.get('name') or pid}」"
                                f"的模型列表里，回落到第一个可用模型")
                    mid = ""
                if not mid:
                    mid = first_model(p)
                if not mid:
                    deps.logger.warning(f"⚠️ failover.chain 里的「{pid}」没有可用模型，跳过")
                    continue
                add(p.get("name") or pid, p.get("base_url"), net_key(p), mid,
                    allow_dup=deps.chain_strict)
        else:
            # 没有显式链 -> 老规则：其他 enabled 按文件顺序，各取第一个 enabled 模型
            for p in usable:
                if p is active:
                    continue
                mid = first_model(p)
                if not mid:
                    continue                # 这家一个可用模型都没有 -> 跳过
                add(p.get("name") or p.get("id") or p.get("base_url"),
                    p.get("base_url"), net_key(p), mid)

    if not chain:                           # 老格式 / 没文件 -> config.yaml
        add(deps.cfg.get("name") or "config.yaml",
            deps.cfg.get("base_url"), deps.cfg.get("api_key"), deps.cfg.get("model"))
    # ---- 熔断期内直接跳过（零延迟）----
    if deps.use_breaker and deps.breaker_skip and chain and not include_tripped:
        alive = [p for p in chain if not deps.breaker_open(p)]
        if not alive:
            # ⚠️ 别把唯一一家熔断死：全在冷却期就强制放行，宁可慢也别让机器人彻底不能用
            deps.logger.warning("⚠️ 所有服务商都在熔断冷却期 —— 强制放行（宁可慢，也别让机器人不能用）")
        elif len(alive) < len(chain):
            for p in chain:
                if p not in alive:
                    deps.logger.info(f"⚡ 跳过「{p['name']}」/ {p['model']}（熔断冷却中，零延迟换下一家）")
            chain = alive

    # 链变了就打一行 —— 用户要看得见"现在有哪几家、先试谁"（不许静默）
    sig = tuple((p["base_url"], p["model"]) for p in chain)
    if sig != getattr(deps, "last_sig", None):
        deps.last_sig = sig
        deps.logger.info("🔀 故障转移链：" + " → ".join(f"{p['name']}/{p['model']}" for p in chain))
    return chain
