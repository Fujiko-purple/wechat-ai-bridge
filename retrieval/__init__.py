# -*- coding: utf-8 -*-
"""v2 检索层 —— 契约 + 工厂（retrieval/__init__.py）。

目录分工：

    contract.py         **唯一接口**：RetrieveRequest / RetrieveResult / Retriever
    legacy_adapter.py   旧 Python 检索（retrieval/legacy）的适配器（默认实现）
    __init__.py         本文件：build_retriever 工厂 + 配置解析
    legacy/             迁移自旧项目的检索代码（kb_plan / retrieve / kb_rerank / embed…）
    retrieve_core.mjs   v2 原型（Node / node:sqlite，**只做离线评测，没接生产**）
    retrieve.mjs        v2 原型的评测入口（35 题）

工厂（调用方唯一入口）：

    retriever = build_retriever(brain=brain)          # 知识库检索（默认 legacy）
    res = await retriever.retrieve(RetrieveRequest(query=..., group_id=..., speaker=...))

    retriever = build_retriever(scope="context", store=store, ...)   # bot.py 的消息上下文检索
    res = await retriever.retrieve(RetrieveRequest(query=..., group_id=...))

实现选择（优先级从高到低）：

    1. 显式 kind="legacy" / "v2"
    2. 配置 config.yaml（旧项目那份，legacy_paths.CONFIG_PATH）：
         retrieval.impl          知识库检索（默认 legacy）
         retrieval.context_impl  消息上下文检索（默认 legacy）
    3. 兜底 "legacy"

v2 现在**是占位**：原型在 Node 里（retrieval/retrieve_core.mjs），
要接生产必须先按 contract.Retriever 实现 Python 版（产出同一形状的 text/items/plan）；
在它实现之前 kind="v2" 一律抛 NotImplementedError（**显式失败**，不悄悄回落）。

⚠️ 配置读一次就缓存（与 bot.py 启动时读 CFG 同口径）：改 retrieval.impl 要重启。
   测试可传 cfg={...} 绕过文件，或调 reset_config_cache()。
"""
from __future__ import annotations

import logging
from typing import Any

from retrieval.contract import SCOPE_CONTEXT, SCOPE_KB, SCOPES

log = logging.getLogger("retrieval")

__all__ = [
    "KINDS", "build_retriever", "resolve_kind", "reset_config_cache",
]

#: 已注册的检索实现（工厂只认这些；v2 = 占位）
KINDS = ("legacy", "v2")

#: 配置读一次的缓存（None = 还没读）
_CFG_CACHE: dict | None = None


def reset_config_cache() -> None:
    """清掉 config.yaml 的缓存（测试用；生产改配置要重启）。"""
    global _CFG_CACHE
    _CFG_CACHE = None


def _read_cfg(cfg: dict | None = None) -> dict:
    """读配置：显式传入优先，否则读旧项目 config.yaml（**只读，不复制**）。"""
    global _CFG_CACHE
    if isinstance(cfg, dict):
        return cfg
    if _CFG_CACHE is not None:
        return _CFG_CACHE
    data: dict = {}
    try:
        import yaml
        from legacy_paths import CONFIG_PATH
        if CONFIG_PATH.is_file():
            loaded = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
            data = loaded if isinstance(loaded, dict) else {}
    except Exception as e:                                     # noqa: BLE001
        log.warning("读 config.yaml 的 retrieval 段失败（按 legacy 兜底）：%s", e)
        data = {}
    _CFG_CACHE = data
    return data


def _norm_scope(scope: str | None) -> str:
    s = str(scope or SCOPE_KB).strip().lower()
    if s not in SCOPES:
        raise ValueError("scope 只支持 %r，收到 %r" % (SCOPES, scope))
    return s


def _cfg_impl(cfg: dict, scope: str) -> str:
    """从配置取实现名（retrieval.impl / retrieval.context_impl）。"""
    sec = cfg.get("retrieval") if isinstance(cfg, dict) else None
    if not isinstance(sec, dict):
        sec = {}
    key = "impl" if scope == SCOPE_KB else "context_impl"
    val = sec.get(key)
    # 兼容平铺写法（retrieval_impl / retrieval_context_impl）
    if not str(val or "").strip():
        val = cfg.get("retrieval_impl" if key == "impl" else "retrieval_context_impl")
    return str(val or "").strip().lower()


def resolve_kind(kind: str | None = None, *, scope: str = SCOPE_KB,
                 cfg: dict | None = None) -> str:
    """解析实现名（显式 kind > 配置 > legacy）。非法值抛 ValueError。"""
    scope = _norm_scope(scope)
    k = str(kind or "").strip().lower()
    if not k:
        k = _cfg_impl(_read_cfg(cfg), scope) or "legacy"
    if k not in KINDS:
        raise ValueError(
            "未知检索实现 %r（支持：%s；配置项 retrieval.impl / retrieval.context_impl）"
            % (k, ", ".join(KINDS)))
    return k


def _v2_not_implemented(scope: str) -> NotImplementedError:
    return NotImplementedError(
        "v2 检索实现尚未接入（scope=%r）：retrieval/retrieve_core.mjs 是 Node 原型，"
        "只做离线评测（node retrieval/retrieve.mjs --eval），没有 Python 生产实现。"
        "接入方式：按 retrieval/contract.py 的 Retriever 协议实现 "
        "async retrieve(RetrieveRequest) -> RetrieveResult（产出同样的 text/items/plan）；"
        "在此之前请把 retrieval.%s 留空或设为 legacy。"
        % (scope, "impl" if scope == SCOPE_KB else "context_impl"))


def build_retriever(kind: str | None = None, *, scope: str = SCOPE_KB,
                    cfg: dict | None = None, **kw: Any):
    """构造检索实现（**调用方唯一入口**）。

    参数
        kind    "legacy"（默认）| "v2"（占位，抛 NotImplementedError）
        scope   "kb"（知识库检索，默认）| "context"（消息上下文检索）
        cfg     可选的配置 dict（不给就读 config.yaml；测试用）
        **kw    透传给实现构造器（legacy 知识库检索需要 brain=；上下文检索需要 store= 等）

    返回实现了 contract.Retriever（async retrieve）的对象。
    """
    scope = _norm_scope(scope)
    k = resolve_kind(kind, scope=scope, cfg=cfg)
    if k == "v2":
        raise _v2_not_implemented(scope)
    # 懒 import：包初始化保持轻量（legacy_adapter 会拉起旧检索整条依赖链）
    if scope == SCOPE_CONTEXT:
        from retrieval.legacy_adapter import LegacyContextRetriever
        return LegacyContextRetriever(**kw)
    from retrieval.legacy_adapter import LegacyRetriever
    return LegacyRetriever(**kw)
