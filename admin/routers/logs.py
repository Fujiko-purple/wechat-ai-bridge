# -*- coding: utf-8 -*-
"""routers/logs.py —— logs 域（P4-A：模块级路由 + Depends 依赖包）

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


NL2 = chr(10) + chr(10)

@router.get("/api/logs")
def api_logs(limit: int = Query(_shared.LOG_TAIL_DEFAULT), level: str = Query(""), q: str = Query(""), _dep=Depends(_shared.deps)):
    buf = _dep.get_log_buffer()
    items = buf.tail(_dep._as_int(limit, _shared.LOG_TAIL_DEFAULT, 1, 5000), _dep._level_num(level, 0), q)
    return {"items": items, "count": len(items), "capacity": buf.capacity,
            "total": buf.seq, "level": _dep._s(level).upper(), "q": q}

@router.get("/api/logs/stream")
async def api_logs_stream(request: Request, level: str = Query(""), q: str = Query(""), _dep=Depends(_shared.deps)):
    """SSE：只推 seq 之后的新日志；空闲时发注释行保活。"""
    buf = _dep.get_log_buffer()
    min_level = _dep._level_num(level, 0)
    keyword = _dep._s(q)

    async def gen():
        cursor = buf.seq
        last_ping = time.time()
        try:
            yield "retry: 2000" + NL2
            while True:
                if await request.is_disconnected():
                    break
                rows = buf.since(cursor, min_level, keyword)
                if rows:
                    cursor = rows[-1]["seq"]
                    yield "data: " + json.dumps({"items": rows}, ensure_ascii=False) + NL2
                    last_ping = time.time()
                elif time.time() - last_ping >= _dep.SSE_PING_SEC:
                    yield ": ping" + NL2      # 注释行：保持连接，不产生消息
                    last_ping = time.time()
                await asyncio.sleep(_dep.SSE_POLL_SEC)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - 页面关掉/断网是常态，别刷一屏 traceback
            _dep.log.debug("日志 SSE 连接结束：%s", e)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    })
