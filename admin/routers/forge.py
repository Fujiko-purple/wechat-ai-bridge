# -*- coding: utf-8 -*-
"""routers/forge.py —— forge 域（P4-A：模块级路由 + Depends 依赖包）

路由是**模块级函数**，依赖由 _dep=Depends(_shared.deps) 注入（**每个 app 一份**，见 routers/_shared.py）。
⚠️ deps() 的 request 参数必须有 : Request 注解，否则 FastAPI 当查询参数用（422）。
⚠️ 注入参数名用 _dep：正文里叫 d 的局部变量很常见，会撞名。
"""

import asyncio
import inspect
import json
import os
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from admin.routers import _shared

router = APIRouter()


@router.get("/api/forge")
def api_forge(_dep=Depends(_shared.deps)):
    """💓 炼库（forge_kb）心跳状态 —— 知识库页那个角标的数据源。

    🔴 为什么有：forge 上线以来「没触发」和「已经死了」在日志和数据上长得一模一样
       （跳过只打 _dep.log.debug，生产日志是 INFO 级 -> 一行都看不到）。心跳把那件事变成
       一行 INFO；这个接口把那行**搬到网页上**，省得每次翻日志。

    ⚠️ 不新造状态源：窗口计数**只有一个来源** = forge_kb 的模块内存 —— 管理台和机器人
       跑在**同一个进程**，直接读即可，所以连 kv 都不用写、不会有第二份真相；
       累计成败是 forge 自己写的 kv（forge:stat:ok/err）。这里只转发，不缓存。
    """
    out: dict = {"heartbeat": {}, "stat": {}}
    try:
        import kb.forge_kb as _fk
        out["heartbeat"] = _fk.snapshot() or {}
    except Exception as e:                                 # noqa: BLE001
        _dep.log.warning("读炼库心跳快照失败：%s: %s", type(e).__name__, e)
        out["heartbeat_error"] = "%s: %s" % (type(e).__name__, e)
    try:
        _st = _dep.app.state.store
        for _k in ("ok", "err"):
            out["stat"][_k] = int(_st.kv_get("forge:stat:" + _k) or 0)
    except Exception as e:                                 # noqa: BLE001
        out["stat_error"] = "%s: %s" % (type(e).__name__, e)
    return out
