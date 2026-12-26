# -*- coding: utf-8 -*-

import logging
import re
import socket
import threading
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger("bot.launcher.http")

#: 逐跳头（RFC 7230 6.1）：代理不能透传
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
}


LOOPBACK_NAMES = {"127.0.0.1", "localhost", "::1", "[::1]"}

#: 端口探测超时（状态接口用；别让页面轮询卡住）
PORT_PROBE_TIMEOUT = 0.25


def _host_name(raw: str) -> str:
    """从 Host 头取出主机名（去端口；IPv6 保留方括号形态）。"""
    h = (raw or "").strip().lower()
    if not h:
        return ""
    if h.startswith("["):
        end = h.find("]")
        return h[:end + 1] if end >= 0 else h
    if ":" in h:
        return h.rsplit(":", 1)[0]
    return h


def _host_ok(raw: str) -> bool:
    return _host_name(raw) in LOOPBACK_NAMES


def _origin_ok(origin: str, port: int) -> bool:

    o = (origin or "").strip().rstrip("/")
    if not o:
        return True                          # 非浏览器（curl/测试）没有 Origin：放行
    allowed = {
        "http://127.0.0.1:%d" % port,
        "http://localhost:%d" % port,
        "http://[::1]:%d" % port,
    }
    return o.lower() in allowed


def _port_open(port: int, host: str = "127.0.0.1",
               timeout: float = PORT_PROBE_TIMEOUT) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def create_app(control, *, web_dir, external_port: int, internal_port: int):
    """建启动器的 FastAPI app。

    control 需要提供：status_snapshot() / request_start(reason) /
    request_stop_bot(reason) / request_restart_bot(reason)。
    """
    import httpx
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                                   StreamingResponse)

    web_dir = Path(web_dir)

    app = FastAPI(title="微信群 AI 机器人 · 启动器", docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.control = control
    app.state.external_port = int(external_port)
    app.state.internal_port = int(internal_port)
    app.state.http = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=1.0, read=None, write=60.0, pool=5.0),
        follow_redirects=False,

        trust_env=False,
        limits=httpx.Limits(max_connections=64, max_keepalive_connections=16),
    )

    @app.on_event("shutdown")
    async def _close_client() -> None:
        try:
            await app.state.http.aclose()
        except Exception:                                      # noqa: BLE001
            pass

    # ---------------------------------------------------------- 安全门（Host）
    @app.middleware("http")
    async def _host_guard(request, call_next):
        if not _host_ok(request.headers.get("host", "")):
            return JSONResponse({"ok": False, "error": "invalid_host",
                                 "message": "只允许通过 127.0.0.1 / localhost 访问"},
                                status_code=400,
                                headers={"Cache-Control": "no-store"})
        return await call_next(request)

    # ---------------------------------------------------------- 静态页
    def _static(filename: str, media_type: str):
        path = web_dir / filename
        if not path.is_file():
            return JSONResponse({"ok": False, "error": "missing_static",
                                 "message": "找不到 %s" % path},
                                status_code=500,
                                headers={"Cache-Control": "no-store"})
        return FileResponse(path, media_type=media_type,
                            headers={"Cache-Control": "no-cache, must-revalidate"})

    def _index():
        """直出 index.html，并注入资产版本（?v= + meta）。

        2026-10-19 审计 LOW-2：launcher 是用户默认入口（8789），以前它直出原始 index.html，
        webapp 里的 ?v= 注入对用户不可达（死代码感/口径不一致）。现在两边共用
        admin.web_assets.versioned_html()；注入失败也只回退原文，绝不让页面打不开。
        """
        path = web_dir / "index.html"
        if not path.is_file():
            return JSONResponse({"ok": False, "error": "missing_static",
                                 "message": "找不到 %s" % path},
                                status_code=500,
                                headers={"Cache-Control": "no-store"})
        html = path.read_text(encoding="utf-8")
        try:
            from admin.web_assets import versioned_html
            html = versioned_html(html)
        except Exception as exc:                               # noqa: BLE001
            log.warning("index.html 注入资产版本失败（回退原文，不影响打开）：%s", exc)
        return HTMLResponse(html, media_type="text/html; charset=utf-8",
                            headers={"Cache-Control": "no-cache, must-revalidate"})

    @app.get("/", include_in_schema=False)
    def index():
        return _index()

    @app.get("/index.html", include_in_schema=False)
    def index_html():
        return _index()

    # 🔴 2026-10-19（结构重构）：前端拆成 /js/**、/css/**，index.html 按序引用。
    #    启动器必须**自己**也能直出这些文件 —— 否则「机器人未运行」时页面拿不到 JS/CSS，
    #    连「后端未运行」遮罩都出不来（fe-js 审计抓到的回归）。路由必须注册在 catch-all 反代之前。
    _ASSET_TYPES = {
        ".js": "application/javascript; charset=utf-8",
        ".mjs": "application/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".map": "application/json; charset=utf-8",
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".webp": "image/webp", ".gif": "image/gif", ".svg": "image/svg+xml",
        ".ico": "image/x-icon", ".woff": "font/woff", ".woff2": "font/woff2",
        ".ttf": "font/ttf",
    }

    def _bad_asset(code: str, msg: str = ""):
        return JSONResponse({"ok": False, "error": code, "message": msg or code},
                            status_code=404, headers={"Cache-Control": "no-store"})

    def _asset(sub: str):
        """安全直出 admin/web/ 下的静态资源（限 web_dir 内，防目录穿越）。"""
        rel = (sub or "").replace("\\", "/").lstrip("/")
        if not rel or any(seg in ("", ".", "..") for seg in rel.split("/")):
            return _bad_asset("bad_path")
        root = web_dir.resolve()
        path = (root / rel).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            return _bad_asset("bad_path")
        if not path.is_file():
            return _bad_asset("missing_static", "找不到 %s" % path)
        return FileResponse(
            path,
            media_type=_ASSET_TYPES.get(path.suffix.lower(), "application/octet-stream"),
            headers={"Cache-Control": "no-cache, must-revalidate"})

    @app.get("/js/{path:path}", include_in_schema=False)
    def js_asset(path: str):
        return _asset("js/" + path)

    @app.get("/css/{path:path}", include_in_schema=False)
    def css_asset(path: str):
        return _asset("css/" + path)

    # ---------------------------------------------------------- launcher API
    def _json(payload, status_code: int = 200):
        return JSONResponse(payload, status_code=status_code,
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/launcher/status")
    def launcher_status():
        snap = control.status_snapshot()
        snap["http_port"] = int(external_port)
        return _json(snap)

    def _guard_post(request: Request) -> None:
        origin = request.headers.get("origin", "")
        if not _origin_ok(origin, int(external_port)):
            raise HTTPException(403, "跨站请求被拒绝（Origin=%s）" % origin)
        site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if site and site not in ("same-origin", "none"):
            raise HTTPException(403, "跨站请求被拒绝（Sec-Fetch-Site=%s）" % site)

    @app.post("/api/launcher/start")
    def launcher_start(request: Request):
        _guard_post(request)
        result = control.request_start("http-start") or {}
        body = {"ok": True, "action": "start"}
        body.update(result)
        body["status"] = control.status_snapshot()
        return _json(body)

    @app.post("/api/launcher/stop")
    def launcher_stop(request: Request):
        _guard_post(request)
        result = control.request_stop_bot("http-stop") or {}
        body = {"ok": True, "action": "stop"}
        body.update(result)
        body["status"] = control.status_snapshot()
        return _json(body)

    @app.post("/api/launcher/restart")
    def launcher_restart(request: Request):
        _guard_post(request)
        result = control.request_restart_bot("http-restart") or {}
        body = {"ok": True, "action": "restart"}
        body.update(result)
        body["status"] = control.status_snapshot()
        return _json(body)

    # ---------------------------------------------------------- 反向代理
    def _backend_down():
        return _json({"ok": False, "error": "backend_down",
                      "message": "机器人未运行（内部端口 %d 无人监听）" % int(internal_port),
                      "launcher": control.status_snapshot()},
                     status_code=503)

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH",
                                            "DELETE", "HEAD", "OPTIONS"])
    async def proxy(path: str, request: Request):
        # 未匹配到的 launcher 子路径不转发（避免把控制面请求误送给 bot）
        if path.startswith("api/launcher"):
            return _json({"ok": False, "error": "not_found",
                          "message": "没有这个 launcher 接口"}, status_code=404)

        url = "http://127.0.0.1:%d/%s" % (int(internal_port), path)
        if request.url.query:
            url += "?" + request.url.query

        headers = []
        for key, value in request.headers.items():
            lk = key.lower()
            if lk in HOP_BY_HOP or lk in ("host", "content-length"):
                continue
            headers.append((key, value))
        headers.append(("host", "127.0.0.1:%d" % int(internal_port)))

        content = None
        raw_len = request.headers.get("content-length")
        if request.method not in ("GET", "HEAD") and (
                (raw_len not in (None, "", "0")) or request.headers.get("transfer-encoding")):
            # 本地管理页的请求体都很小（最大约 8MB 的表情上传）；整段读入可避免
            # httpx 把已知 Content-Length 的请求改成 chunked（部分后端/测试夹具不认）。
            # 响应侧（SSE / 大列表）仍然逐块流式转发。
            content = await request.body()

        client: httpx.AsyncClient = request.app.state.http
        req = client.build_request(request.method, url, headers=headers, content=content)
        try:
            resp = await client.send(req, stream=True)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            log.info("反向代理：bot 端口 %d 不可达（%s: %s）", int(internal_port),
                     type(exc).__name__, exc)
            return _backend_down()
        except httpx.HTTPError as exc:
            log.warning("反向代理失败（%s %s）：%s: %s", request.method, path,
                        type(exc).__name__, exc)
            return _json({"ok": False, "error": "proxy_error",
                          "message": "%s: %s" % (type(exc).__name__, exc)},
                         status_code=502)

        out_headers = {}
        for key, value in resp.headers.items():
            lk = key.lower()
            if lk in HOP_BY_HOP or lk in ("content-length", "date", "server"):
                continue
            out_headers[key] = value
        if resp.headers.get("content-type", "").startswith("text/event-stream"):
            out_headers["cache-control"] = "no-cache"
            out_headers["x-accel-buffering"] = "no"

        async def _body():
            try:
                async for chunk in resp.aiter_raw():
                    yield chunk
            finally:
                try:
                    await resp.aclose()
                except Exception:                              # noqa: BLE001
                    pass

        return StreamingResponse(_body(), status_code=resp.status_code,
                                 headers=out_headers)

    return app


class ControlServer:
    """把启动器控制台跑在**后台线程**里（主线程仍跑进程守护循环）。"""

    def __init__(self, control, *, web_dir, external_port: int, internal_port: int,
                 host: str = "127.0.0.1", logger: Optional[logging.Logger] = None):
        self.control = control
        self.web_dir = Path(web_dir)
        self.host = host
        self.external_port = int(external_port)
        self.internal_port = int(internal_port)
        self.log = logger or log
        self._server = None
        self._thread: Optional[threading.Thread] = None
        self._app = None

    @property
    def url(self) -> str:
        return "http://%s:%d/" % (self.host, self.external_port)

    @property
    def running(self) -> bool:
        return bool(self._server is not None and getattr(self._server, "started", False)
                    and self._thread is not None and self._thread.is_alive())

    def start(self, timeout: float = 10.0) -> bool:
        if self._thread is not None:
            return self.running
        try:
            import uvicorn
            self._app = create_app(self.control, web_dir=self.web_dir,
                                   external_port=self.external_port,
                                   internal_port=self.internal_port)
            config = uvicorn.Config(
                self._app, host=self.host, port=self.external_port,
                log_level="warning", access_log=False,
                log_config=None, lifespan="on",
            )
            server = uvicorn.Server(config)
            # 主线程要留信号处理给启动器；这里不装信号处理器（后台线程装不了）
            server.install_signal_handlers = lambda: None
            thread = threading.Thread(target=server.run, name="launcher-http",
                                      daemon=True)
            thread.start()
        except Exception as exc:                               # noqa: BLE001
            self.log.critical("启动器控制台启动失败：%s: %s", type(exc).__name__, exc)
            return False
        self._server, self._thread = server, thread
        deadline = time.time() + max(1.0, float(timeout))
        while time.time() < deadline:
            if getattr(server, "started", False):
                self.log.info("启动器控制台已监听：%s（转发到 127.0.0.1:%d）",
                              self.url, self.internal_port)
                return True
            if not thread.is_alive():
                self.log.critical("启动器控制台线程已退出（端口 %d 可能被占用）",
                                  self.external_port)
                return False
            time.sleep(0.05)
        self.log.critical("启动器控制台 %.1f 秒内未就绪（端口 %d）",
                          timeout, self.external_port)
        return False

    def stop(self, timeout: float = 5.0) -> None:
        server, thread = self._server, self._thread
        if server is not None:
            try:
                server.should_exit = True
            except Exception:                                  # noqa: BLE001
                pass
        if thread is not None:
            thread.join(timeout)
        self._server = None
        self._thread = None


__all__ = ["ControlServer", "create_app", "HOP_BY_HOP", "LOOPBACK_NAMES",
           "_host_name", "_host_ok", "_origin_ok", "_port_open"]
