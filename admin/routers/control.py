# -*- coding: utf-8 -*-
"""routers/control.py —— control 域（P4-A：模块级路由 + Depends 依赖包）

路由是**模块级函数**，依赖由 _dep=Depends(_shared.deps) 注入（**每个 app 一份**，见 routers/_shared.py）。
⚠️ deps() 的 request 参数必须有 : Request 注解，否则 FastAPI 当查询参数用（422）。
⚠️ 注入参数名用 _dep：正文里叫 d 的局部变量很常见，会撞名。
"""

import asyncio

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from admin.routers import _shared

router = APIRouter()


@router.post("/api/heartbeat")
def api_heartbeat(_dep=Depends(_shared.deps)):
    _dep.wd.beat()
    return {"ok": True, "watchdog": _dep.wd.status()}

# 🔴 2026-12-06（用户：「这个改为：关闭页面即停止好像有点问题」）：
#   这个接口**本来就已经被产品决定废掉了** —— 「关页面即停」会误杀正在用的机器人
#   （AGENTS 里那条血泪教训：Playwright 开合页面把用户的机器人停了）。webapp 那边早已改成
#   「页面关闭一律不停，stop_on_close 只记录 requested」。
#   但前端还留着入口，于是点一次 = 一次 400ms 的空转 + 两条 WARN（开关死、日志炸）。
#   ⭐ 整个接口与前端入口一起删掉；要停机器人只有两个正当出口：页面「立即停止」/ 启动器 stop。

@router.post("/api/control/stop")
async def api_control_stop(request: Request, _dep=Depends(_shared.deps)):
    """立即停止机器人（页面上那个红色按钮）。先回响应，再关。

    🔴 2026-10-19：加**来源留痕** —— 线下排查发现 Bot 会在没人点按钮时被停，
    而日志只有「管理页面点了…」看不出是谁调的。现在记录 client/UA/referer，
    下次再出现能直接定位（纯日志，行为不变）。
    """
    try:
        _dep.log.warning(
            "停止请求来源：client=%s ua=%s referer=%s",
            getattr(request.client, "host", "?"),
            (request.headers.get("user-agent") or "")[:120],
            (request.headers.get("referer") or "")[:200])
    except Exception:                                          # noqa: BLE001
        pass
    import admin.webapp as _w  # 懒导入：① 避免 webapp<->routers 循环 ② 保住 monkeypatch 语义
    _dep.wd.trigged = True
    asyncio.get_running_loop().create_task(_w._do_shutdown("管理页面点了「立即停止机器人」"))
    return {"ok": True, "message": "正在停止机器人…"}
