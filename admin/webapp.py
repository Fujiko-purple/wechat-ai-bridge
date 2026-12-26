# -*- coding: utf-8 -*-
# TODO(迁移-未拆分): 原 2256 行管理台（create_app 仍很大）。
#   后续按域继续搬 admin/routers/，本文件只留装配；第 1 步只搬不改逻辑（2026-10-17）。
"""本地 Web 管理台（FastAPI + uvicorn）—— 管理 / 日志 / 用量 / 状态。

页面（12 个 tab）：仪表盘 · 知识库 · 收录日志 · 上下文 · 人设 · 群成员 · 最近消息 · 运行日志 ·
用量统计 · 模型 · 表情 · 设置

设计约束（task-5 已冻结，别自作主张改）
----------------------------------------
* **零构建**：前端 = web/index.html + js/** + css/**（经典 script 按序加载），原生 JS，不依赖任何 CDN，
  断网也能开。没有 npm / node / 打包步骤。
* **同进程同一个事件循环**：bot.py 用 asyncio.create_task() 拉起，不另起服务、不占额外端口管理。
* **数据只走 store.py 的冻结接口**：这里不写 SQL、不建表、不 import sqlite3。

bot.py 需要这样调
-----------------
    import logging
    from webapp import create_app, start_webapp, attach_log_buffer, set_shutdown_callback

    logging.basicConfig(...)
    attach_log_buffer()                       # ① 日志进网页控制台（幂等，建议尽早调）
    set_shutdown_callback(my_graceful_stop)   # ② 可选：覆盖"关页面=停服"的默认关闭动作
    #   注：2026-10-18 起「关页面=停服」**永远关闭**（页面关闭不再停机器人）；
    #   config.yaml 里的 web.stop_on_close 仍可读但已弃用（只记录 requested）。
    #   页面心跳失联只会记警告；真正停止只走 POST /api/control/stop 或启动器 stop。
    store, brain = ...                        # 你自己的
    asyncio.create_task(start_webapp(store, brain, CFG))   # ③ 默认 127.0.0.1:8787

⚠️ 所有数据路由都写成同步 def：sqlite 是阻塞调用，交给 Starlette 线程池执行，
   绝不阻塞 bot.py 的事件循环（否则群消息回复会被网页拖慢）。
"""

from __future__ import annotations
from llm.aux_chain import chain_tmo, chain_desc, save_log_line, aux_eff_defaults  # 「链项自带超时」的统一读取口（与 brain 共用同一个实现）
import asyncio
import hashlib
import inspect
import ipaddress
import json
import logging
import os
import re
import socket
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from legacy_paths import LEGACY_ROOT, DEFAULTS_DIR, ADMIN_WEB_DIR
# 🔴 多账号（第 3 步）：管理台读/写人设、表情、模型设置时统一走这个解析入口
#    （内部 accounts.paths.resolve）——否则面板和 bot 会各拼一套路径（切号只换一半）。
from app import account_paths as _account_paths
# 测试/线上隔离：stop_on_close 语义、测试模式判定都从这里读（无业务依赖，不会成环）
from app import live_instance as _live_instance

from app import group_names as _group_names

import httpx
import uvicorn
from fastapi import Body, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from admin.web_assets import asset_version, versioned_html  # 前端版本号 + 注入（只此一份实现）
from starlette.middleware.trustedhost import TrustedHostMiddleware

# 🔴 2026-10-01 起：管理台后端按域拆分（P4 渐进搬运）——见 routers/__init__.py 的四条搬运纪律。
#    这里只 import 包（routers.* 在模块级不 import webapp，所以没有循环）。
from admin.routers import control as _router_control
from admin.routers import _shared
# 🔴 这两个常量住在 routers/_shared.py：**路由签名的默认值必须在 import 期可求值**（那时还没有
#    app/依赖包），放那边才是单一来源；这里引回来 -> webapp.MSG_DEFAULT_LIMIT 照旧可用、不会漂移。
from admin.routers._shared import MSG_DEFAULT_LIMIT, LOG_TAIL_DEFAULT  # noqa: E402
from admin.routers import stickers as _router_stickers, game as _router_game
# 多账号（2026-10-17 第 2 步）：GET /api/accounts + POST /api/account/switch（routers/accounts.py）
from admin.routers import accounts as _router_accounts
from admin.routers import ai as _router_ai
from admin.routers import kb as _router_kb
from admin.routers import prompts as _router_prompts
from admin.routers import status as _router_status
from admin.routers import usage as _router_usage
# P4 搬运（2026-10-01）：按域逐个搬出 create_app —— 每个域的 include 都留在原位置保注册顺序。
from admin.routers import persona as _router_persona
from admin.routers import memory as _router_memory
from admin.routers import summary as _router_summary
from admin.routers import messages as _router_messages
from admin.routers import logs as _router_logs
from admin.routers import groups as _router_groups
from admin.routers import forge as _router_forge
# 「最近消息里的图片能看」：GET /api/media?ref=<md5>（routers/media.py）
from admin.routers import media as _router_media
# 仪表盘总览（2026-12-07）：GET /api/dash/overview 一条攒齐首页那一屏（routers/dash.py）
from admin.routers import dash as _router_dash

log = logging.getLogger("webapp")

BASE_DIR = LEGACY_ROOT
WEB_DIR = ADMIN_WEB_DIR
PERSONA_TEMPLATE = DEFAULTS_DIR / "persona.md"   # 只是**首次安装模板**；活的在 data/persona.md
# 🔴 task-138：「该记标准」同款 —— 出厂默认文件 + 运行时 kv['memory_criteria']
MEMORY_CRITERIA_FILE = DEFAULTS_DIR / "memory_criteria.md"
_MEMORY_CRITERIA_MAX = 8000    # 只用于给前端「太长了」的提示，**不硬截断**（用户想写多少都行）

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787

KB_LIMIT = 500
MSG_MAX_LIMIT = 200
MEMBER_CATEGORY = "群成员"

# 日志环形缓冲 / 控制台
LOG_CAPACITY = 2000
SSE_POLL_SEC = 0.4
SSE_PING_SEC = 15.0

# "关掉网页 = 停止机器人"（默认关闭：关闭网页不停止机器人，用户可在设置页/配置里开）
HEARTBEAT_DEFAULT_TIMEOUT = 75.0
HEARTBEAT_GRACE_SEC = 10.0      # 关机宽限期：进入"待关机"后这段时间内收到心跳就取消
WATCHDOG_TICK_SEC = 2.0

# 服务健康探测缓存（秒）——别每刷一次页面就打一圈端口
HEALTH_TTL_SEC = 10.0
# /api/status 与 /api/groups 的整体响应缓存（task-79c）：
#   · 前端每 5 秒轮询一次 /api/status，而它一次要做 ~8 个库查询
#     （count(*) 过 6 万条消息 + _kb_all 为"数个数"把 815 条知识全捞一遍 + 两次 usage 统计）
#     -> 忙时几秒；缓存后大部分请求直接命中。
#   · 用户点【刷新】/ 写操作后**必须绕过缓存**（?fresh=1），否则"点了刷新还是旧的"。
#   · **失败也缓存**：服务挂了不能让每个请求都等到超时。
STATUS_TTL_SEC = 5.0
GROUPS_TTL_SEC = 10.0
_CACHE_LOCK = threading.Lock()
_RESP_CACHE: dict = {}


def _resp_cache_get(key: str, ttl: float, force: bool = False):
    """返回 (命中?, 值)。force=True 时必定不命中（但会把新值写进去）。"""
    now = time.time()
    with _CACHE_LOCK:
        hit = _RESP_CACHE.get(key)
        if not force and hit and (now - hit[0]) < ttl:
            return True, hit[1]
    return False, None


def _resp_cache_put(key: str, value) -> None:
    with _CACHE_LOCK:
        _RESP_CACHE[key] = (time.time(), value)


#: 当前由 start_webapp 真正跑起来的 app（默认启动路径不会预建 app，bot 热切激活要能找到它）
_ACTIVE_APP = None


def current_app():
    """当前运行的 FastAPI app（没起/已停 -> None）；热切重绑 webapp.state 用。"""
    return _ACTIVE_APP


def invalidate_response_cache(app=None) -> int:

    removed = 0
    with _CACHE_LOCK:
        if app is None:
            removed = len(_RESP_CACHE)
            _RESP_CACHE.clear()
            return removed
        try:
            from admin.routers import _shared
            prefix = _shared.cache_prefix(app)
        except Exception:                                    # noqa: BLE001 - 兼容独立台
            prefix = "app%d|" % id(app)
        doomed = [k for k in _RESP_CACHE if str(k).startswith(prefix)]
        for key in doomed:
            _RESP_CACHE.pop(key, None)
            removed += 1
        legacy = ["status", "groups",
                  "app%d:status" % id(app), "app%d:groups" % id(app)]
        for key in legacy:
            if _RESP_CACHE.pop(key, None) is not None:
                removed += 1
    return removed


def rebind_account_state(app, *, cfg=None, brain=None, store=None,
                         account_id=None, generation=None, runtime=None,
                         reader=None) -> dict:

    if app is None:
        return {"ok": False, "reason": "no_app"}
    changed = []
    deps = getattr(app.state, "router_deps", None)
    if isinstance(cfg, dict) and cfg:
        app.state.cfg = cfg
        if deps is not None:
            deps.cfg = cfg
            try:
                # make_deps 里的 lambda 捕获的是旧 cfg；换号必须换掉这个闭包。
                deps._bot_group_id = lambda: _shared.bot_group_id(cfg)
            except Exception:                                # noqa: BLE001
                pass
        changed.append("cfg")
    if brain is not None:
        app.state.brain = brain
        changed.append("brain")
    if store is not None:
        app.state.store = store
        if deps is not None:
            deps.store = store
            try:
                # make_deps 的 _fn/_has 也捕获了旧 store；换 store 时一起换（当前热切不换 store）
                deps._fn = lambda name: _shared.fn(store, name)
                deps._has = lambda name: _shared.has(store, name)
            except Exception:                                # noqa: BLE001
                pass
        changed.append("store")
    if runtime is not None:
        app.state.runtime = runtime
        changed.append("runtime")
        if account_id is None:
            account_id = str(getattr(runtime, "account_id", "") or "")
    if reader is not None:
        app.state.reader = reader
        changed.append("reader")
    if account_id is not None:
        app.state.account_id = str(account_id or "")
        changed.append("account_id")
    if generation is not None:
        try:
            app.state.account_generation = int(generation)
            changed.append("generation")
        except (TypeError, ValueError):
            pass
    removed = invalidate_response_cache(app)
    return {"ok": True, "changed": changed, "cache_cleared": removed}


HEALTH_TIMEOUT_SEC = 0.45

# 模型设置：拉模型列表 / 测试连接的 HTTP 超时
FETCH_TIMEOUT_SEC = 20.0
TEST_TIMEOUT_SEC = 40.0
# 服务商模型清单缓存：用户反复开弹窗不该每次都打接口
AI_MODELS_TTL_SEC = 600.0
# cache_key(服务商id|base_url|打码key) -> {"ts":..., "models":[...]}
_AI_MODELS_CACHE: dict = {}
_AI_MODELS_LOCK = threading.Lock()
# 远端模型目录**落盘**缓存：路径 -> (mtime_ns, {provider_id: {base_url, ts, models:[id]}})
# 用途：进程重启后仍知道「厂商上次返回过哪些模型」，下拉才能过滤掉已下架的老模型。
_AI_MODELS_CATALOG_CACHE: dict = {}
_AI_MIGRATION_LOGGED: set = set()      # 旧格式迁移提示只打一次

_START_TS = time.time()
_LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "WARN": 30,
           "ERROR": 40, "CRITICAL": 50, "FATAL": 50}


# ================================================================= 通用小工具
def _cfg_get(cfg, *keys, default=None):
    """cfg 是 yaml.safe_load 出来的 dict；任何一层缺失都返回 default。"""
    cur = cfg or {}
    for k in keys:
        if not isinstance(cur, dict) or k not in cur:
            return default
        cur = cur[k]
    return cur if cur is not None else default


def _as_int(v, default: int, lo: int | None = None, hi: int | None = None) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        n = default
    if lo is not None and n < lo:
        n = lo
    if hi is not None and n > hi:
        n = hi
    return n


def _as_float(v, default: float, lo: float | None = None) -> float:
    try:
        n = float(v)
    except (TypeError, ValueError):
        n = default
    if lo is not None and n < lo:
        n = lo
    return n


def _s(v) -> str:
    return "" if v is None else str(v)


def _level_num(name, default: int = 0) -> int:
    if isinstance(name, bool):
        return default
    if isinstance(name, int):
        return name
    return _LEVELS.get(_s(name).strip().upper(), default)


def _today_start_ts() -> int:
    now = datetime.now()
    return int(time.mktime(datetime(now.year, now.month, now.day).timetuple()))


def _ascii(s) -> str:
    """Windows 控制台是 GBK，日志里别让中文把 handler 炸了。"""
    try:
        return str(s)
    except Exception:  # noqa: BLE001
        return "<unprintable>"


def _call(fn, *args, **kwargs):
    """调 store 接口并把它抛出的异常变成一句人话，别让页面只看到 500。"""
    try:
        return fn(*args, **kwargs)
    except HTTPException:
        raise
    except NotImplementedError as e:
        raise HTTPException(501, "store 接口还没实现：" + (str(e) or getattr(fn, "__name__", "")))
    except Exception as e:  # noqa: BLE001 - 本地管理页，错误细节给出来更好排查
        log.warning("store.%s 调用失败：%s", getattr(fn, "__name__", fn), e)
        raise HTTPException(500, (type(e).__name__ + ": " + str(e))[:300])


def _parse_target(url, default_port: int = 0):
    """'http://127.0.0.1:5031' -> ('127.0.0.1', 5031)。没写端口时：default_port，或 0 时按 scheme 取 443/80。"""
    s = _s(url).strip()
    if not s:
        return None, 0
    s = re.sub(r"^[A-Za-z][A-Za-z0-9+.\-]*://", "", s)
    s = s.split("/")[0].strip()
    if not s:
        return None, 0
    host, _, port = s.partition(":")
    port = _as_int(port, default_port, 0, 65535) if port else (default_port or (443 if _s(url).strip().lower().startswith("https") else 80))
    return (host or None), port


def _kb_snippet(content: str, query: str, width: int = 70) -> str:
    """搜索命中片段：在正文里找查询词，取它前后各 width/2 个字符。

    摘要模式下**不返回全文**（一次 596 KB -> 几十 KB），但搜索时用户要知道"命中在哪"，
    所以给一小段上下文。找不到词就取开头一段。
    """
    text = _s(content)
    if not text:
        return ""
    q = _s(query).strip()
    pos = -1
    if q:
        pos = text.find(q)
        if pos < 0:                      # 试试按空格/标点拆词
            for term in re.split(r"[\s,，、；;]+", q):
                if len(term) >= 2:
                    pos = text.find(term)
                    if pos >= 0:
                        break
    if pos < 0:
        return text[:width * 2] + ("…" if len(text) > width * 2 else "")
    start = max(0, pos - width // 2)
    end = min(len(text), pos + len(q or "") + width // 2)
    return ("…" if start > 0 else "") + text[start:end] + ("…" if end < len(text) else "")


def _kb_excerpt(content: str, limit: int = 80) -> str:
    """列表用的一小段正文：去行尾空白、压缩空行，截到 limit 字 + 省略号。

    **保留换行**（正文常是「- 含义：…」换行「- 状态：…」这种结构，前两行最说明问题）。
    """
    text = _s(content).replace(chr(13), "")
    lines = [ln.rstrip() for ln in text.split(chr(10))]
    out: list[str] = []
    for ln in lines:
        if not ln and (not out or not out[-1]):
            continue
        out.append(ln)
    joined = chr(10).join(out).strip()
    if len(joined) <= limit:
        return joined
    return joined[:limit] + "…"


def _kb_row(row, *, full: bool = True, query: str = "") -> dict:

    d = dict(row or {})
    content = _s(d.get("content"))
    out = {
        "id": d.get("id"),
        "group_id": _s(d.get("group_id")),
        "category": _s(d.get("category")),
        "title": _s(d.get("title")),
        "tags": _s(d.get("tags")),
        "source": _s(d.get("source")),
        "enabled": bool(d.get("enabled", 1)),
        "created_at": d.get("created_at") or 0,
        "updated_at": d.get("updated_at") or 0,
        "content_len": len(content),
    }
    if full:
        out["content"] = content
    elif query:
        out["snippet"] = _kb_snippet(content, query)     # 搜索：命中片段优先
    else:

        # ⚠️ 只截 80 字：800 条 ≈ 65 KB（比只回 content_len 时的 154 KB 还小），纯字符串操作零成本；
        #    **绝不把全文塞回来**（那是 544 KB）。
        out["summary"] = _kb_excerpt(content, 80)
    return out


def _msg_row(row) -> dict:
    d = dict(row or {})
    return {
        "uid": _s(d.get("uid")),
        "ts": _as_int(d.get("ts"), 0),
        "sender": _s(d.get("sender")),
        "speaker": _s(d.get("speaker")) or _s(d.get("sender")),
        "content": _s(d.get("content")),
        "is_own": bool(d.get("is_own")),
    }


# ================================================================= 日志环形缓冲
_METRIC_MAX_KEYS = 6      # 一行最多挂几个指标（多了一屏也读不过来）
_METRIC_MAX_LEN = 28      # 单个指标值的字符上限（别让一条路径把指标栏撑爆）


def _coerce_metrics(raw) -> dict:
    """把调用方 extra={"metrics": {...}} 归一成 {短键: 短值}，顺序保持调用方给的顺序。

    只做形状约束，不认识任何具体键 —— 加新指标不用改这里（前端按顺序画药丸）。
    空/不是 dict/全是 None -> {}（前端就不画指标栏）。
    """
    if not isinstance(raw, dict) or not raw:
        return {}
    out = {}
    for k, v in list(raw.items()):
        if len(out) >= _METRIC_MAX_KEYS:
            break
        if v is None or v == "":
            continue
        txt = str(v)
        if len(txt) > _METRIC_MAX_LEN:
            txt = txt[:_METRIC_MAX_LEN - 1] + "…"
        out[str(k)[:12]] = txt
    return out


class LogBuffer(logging.Handler):
    """把 logging 输出存进环形缓冲，供 /api/logs 和 SSE 控制台取用。

    只读内存、只加锁不做 IO，emit 不会被日志拖慢；满了从头部丢。
    """

    def __init__(self, capacity: int = LOG_CAPACITY, level: int = logging.NOTSET) -> None:
        super().__init__(level=level)
        self._lock = threading.Lock()
        self._items: list[dict] = []
        self._seq = 0
        self._capacity = max(50, _as_int(capacity, LOG_CAPACITY, 50))

    # ---- logging.Handler
    def emit(self, record: logging.LogRecord) -> None:  # noqa: D102
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            msg = _s(record.msg)
        if record.exc_info:
            try:
                msg = msg + "\n" + "".join(traceback.format_exception(*record.exc_info))
            except Exception:  # noqa: BLE001
                pass
        if len(msg) > 20000:      # 单条巨型日志别把内存吃了
            msg = msg[:20000] + "\n…（已截断）"
        when = datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S")
        # 2026-12-06（用户：「每一段发给 ai 的字数是多少 / ai 发回的字数是多少 / 耗时」）：
        # 打日志的地方可以带 extra={"metrics": {...}}，这里只做**一次**形状归一（键短、值短、
        # 最多 6 个），前端拿它渲染右侧指标栏。没有 metrics 的行照旧（指标栏空着），
        # 所以「加指标」= 在打日志那行多传一个 dict，不用改渲染、不用改协议。
        metrics = _coerce_metrics(getattr(record, "metrics", None))
        with self._lock:
            self._seq += 1
            self._items.append({
                "seq": self._seq,
                "ts": round(float(record.created), 3),
                "time": when,
                "level": record.levelname,
                "logger": record.name,
                "metrics": metrics,
                "msg": msg,
                "text": "%s [%s] %s: %s" % (when, record.levelname.ljust(5), record.name, msg),
            })
            extra = len(self._items) - self._capacity
            if extra > 0:
                del self._items[:extra]

    # ---- 查询
    @property
    def capacity(self) -> int:
        return self._capacity

    def set_capacity(self, capacity: int) -> None:
        with self._lock:
            self._capacity = max(50, _as_int(capacity, self._capacity, 50))
            extra = len(self._items) - self._capacity
            if extra > 0:
                del self._items[:extra]

    @property
    def seq(self) -> int:
        with self._lock:
            return self._seq

    def tail(self, limit: int = LOG_TAIL_DEFAULT, level: int = 0, q: str = "") -> list[dict]:
        """最近 limit 条（时间升序），可按最低级别和关键字过滤。"""
        limit = _as_int(limit, LOG_TAIL_DEFAULT, 1, 5000)
        q = _s(q).strip().lower()
        with self._lock:
            items = list(self._items)
        if level:
            items = [i for i in items if _level_num(i["level"]) >= level]
        if q:
            items = [i for i in items if q in i["text"].lower()]
        return items[-limit:]

    def since(self, seq: int, level: int = 0, q: str = "") -> list[dict]:
        """seq 之后的增量（时间升序），SSE 用。"""
        q = _s(q).strip().lower()
        with self._lock:
            items = [i for i in self._items if i["seq"] > seq]
        if level:
            items = [i for i in items if _level_num(i["level"]) >= level]
        if q:
            items = [i for i in items if q in i["text"].lower()]
        return items

    def stats(self) -> dict:
        with self._lock:
            return {"capacity": self._capacity, "count": len(self._items), "seq": self._seq}

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


_LOG_BUFFER: LogBuffer | None = None
_LOG_BUFFER_LOCK = threading.Lock()


def get_log_buffer() -> LogBuffer:
    """取（必要时创建）全局日志缓冲。没有 bot.py 参与也能用。"""
    global _LOG_BUFFER
    if _LOG_BUFFER is None:
        with _LOG_BUFFER_LOCK:
            if _LOG_BUFFER is None:
                _LOG_BUFFER = LogBuffer()
    return _LOG_BUFFER


def attach_log_buffer(level: int = logging.INFO, capacity: int = LOG_CAPACITY) -> LogBuffer:
    """把日志环形缓冲挂到 **root logger**，网页控制台就能实时看到。

    bot.py 里在 logging.basicConfig(...) 之后调一次即可（幂等，重复调只改参数）::

        from webapp import attach_log_buffer
        attach_log_buffer()                              # level=logging.INFO, capacity=2000
        attach_log_buffer(level=logging.DEBUG, capacity=5000)   # 想看更多日志

    参数
    ----
    level    : 进缓冲的最低级别（默认 INFO，DEBUG 要显式打开）
    capacity : 环形缓冲最多保留多少条（默认 2000，最小 50）

    不会影响你原来的 StreamHandler，两者互不干扰。
    """
    buf = get_log_buffer()
    wanted = _as_int(level, logging.INFO, 0)
    buf.setLevel(wanted)
    buf.set_capacity(capacity)
    root = logging.getLogger()
    # root logger 的级别比想要的还高时，INFO 日志在到达 handler 之前就被丢了
    # （logging 是先按 logger 级别过滤、再交给 handler），所以这里只"压低"不"抬高"。
    if wanted and (root.level == logging.NOTSET or root.level > wanted):
        root.setLevel(wanted)
        log.info("已把 root logger 级别调到 %s，日志才能进网页控制台",
                 logging.getLevelName(wanted))
    if buf not in root.handlers:
        root.addHandler(buf)
        log.info("日志控制台已接入（保留最近 %d 条，级别 %s）",
                 buf.capacity, logging.getLevelName(buf.level))
    else:
        log.info("日志控制台参数已更新（保留最近 %d 条，级别 %s）",
                 buf.capacity, logging.getLevelName(buf.level))
    return buf


# ================================================================= 关闭编排
_shutdown_cb = None
_SERVER = None
_SHUTDOWN_LOCK = threading.Lock()


def set_shutdown_callback(fn) -> None:
    """覆盖"关页面=停服"时的关闭动作。

    fn 可以是普通函数或协程函数，不带参数。默认动作（不设回调时）见 _default_shutdown()：
    先让 uvicorn 退出，再 cancel 当前事件循环里其它 task，bot.py 的 asyncio.run(main())
    随之自然结束（不是 taskkill、不是 os._exit）。
    """
    global _shutdown_cb
    with _SHUTDOWN_LOCK:
        _shutdown_cb = fn
    log.info("已注册自定义关闭回调：%s", getattr(fn, "__name__", fn))


async def _default_shutdown() -> None:
    """默认关闭：uvicorn 停 + 取消其它 task，让 bot.py 的 asyncio.run 正常收尾。"""
    if _SERVER is not None:
        try:
            _SERVER.should_exit = True
        except Exception:  # noqa: BLE001
            pass
    await asyncio.sleep(0.2)   # 让 HTTP 响应/日志先落地
    loop = asyncio.get_running_loop()
    cur = asyncio.current_task()
    victims = [t for t in asyncio.all_tasks(loop) if t is not cur and not t.done()]
    log.warning("正在取消 %d 个后台任务（bot.py 主协程会随之结束）", len(victims))
    for t in victims:
        t.cancel()


async def _do_shutdown(reason: str) -> None:
    log.warning("=" * 64)
    log.warning("🛑 停止机器人：%s", reason)
    log.warning("   这是**正常退出**（等于在黑窗口按 Ctrl+C）。")
    log.warning("   下面如果出现 CancelledError 堆栈，那是 asyncio 取消协程的固定表现，可以忽略；")
    log.warning("   想要完全干净地退出（退出码 0、无堆栈），交给 bot.py 的 set_shutdown_callback 处理。")
    log.warning("=" * 64)
    with _SHUTDOWN_LOCK:
        cb = _shutdown_cb
    try:
        if cb is not None:
            res = cb()
            if asyncio.iscoroutine(res):
                await res
        else:
            await _default_shutdown()
    except Exception as e:  # noqa: BLE001
        log.error("关闭过程出错（继续退出）：%s", e)


# ================================================================= 看门狗
class Watchdog:


    def __init__(self, timeout: float = HEARTBEAT_DEFAULT_TIMEOUT,
                 stop_on_close: bool = False,
                 grace: float = HEARTBEAT_GRACE_SEC) -> None:
        self.timeout = _as_float(timeout, HEARTBEAT_DEFAULT_TIMEOUT, 3.0)
        self.grace = _as_float(grace, HEARTBEAT_GRACE_SEC, 0.0)
        #: 用户**请求**过「关页面即停」（config web.stop_on_close / 页面开关）
        self.requested_stop_on_close = bool(stop_on_close)
        #: 该配置已弃用（页面关闭不再停），保留只是为了状态展示/兼容旧前端
        self.stop_on_close_deprecated = bool(stop_on_close)
        #: 测试模式（WXBOT_TEST=1）：状态里明确标出来，便于排障
        self.test_mode = False
        self.armed = False
        self.trigged = False
        self.pending_at: float | None = None   # 进入"页面失联"提示的时刻
        self.started = time.time()
        self.last_beat = time.time()
        self.beats = 0
        self._lock = threading.Lock()

    @property
    def stop_on_close(self) -> bool:
        """有效值：页面关闭**永不**停机器人。

        保留 property 是为了兼容旧调用方（routers/control.py 的开关、旧测试）；
        写入只记录「用户请求过」，不会改变有效值。
        """
        return False

    @stop_on_close.setter
    def stop_on_close(self, value) -> None:
        want = bool(value)
        self.requested_stop_on_close = want
        if want:
            self.stop_on_close_deprecated = True
            log.info("web.stop_on_close=true 已弃用：页面关闭不再停机器人"
                        "（要停请点页面「立即停止」或由启动器 stop）")

    def arm(self, why: str = "") -> None:
        with self._lock:
            if not self.armed:
                self.armed = True
                self.last_beat = time.time()
                log.warning("看门狗已武装（%s）：只观测页面心跳，页面关闭不再停机器人",
                            why or "页面已加载")

    def beat(self) -> None:
        with self._lock:
            self.armed = True
            self.last_beat = time.time()
            self.beats += 1

    def idle(self) -> float:
        with self._lock:
            return time.time() - self.last_beat

    def status(self) -> dict:
        with self._lock:
            idle = time.time() - self.last_beat
            pending = self.pending_at is not None
            grace_left = None
            if pending and self.pending_at is not None:
                grace_left = round(max(0.0, self.grace - (time.time() - self.pending_at)), 1)
            return {
                "stop_on_close": False,             # 有效值恒 False（页面关闭不停）
                "stop_on_close_requested": self.requested_stop_on_close,
                "stop_on_close_deprecated": self.stop_on_close_deprecated,
                "page_close_stops_bot": False,
                "test_mode": self.test_mode,
                "armed": self.armed,
                "trigged": self.trigged,
                "pending": pending,                 # True = 页面心跳失联（仅提示，不停服）
                "grace": round(self.grace, 1),
                "grace_left_sec": grace_left,
                "timeout": round(self.timeout, 1),
                "idle_sec": round(idle, 1),
                "left_sec": None,                   # 兼容旧前端：不再有"倒计时关机"
                "beats": self.beats,
            }


_WATCHDOG = Watchdog()


def watchdog_decision(wd: Watchdog, now: float | None = None) -> str:
    """看门狗判定（纯函数，便于测试）。返回 ``none / lost / back``，**永不返回 stop**。

    2026-10-18：页面关闭不再停机器人 —— 这里只标记"页面失联 / 恢复"，供状态和日志用。
    """
    if wd.trigged or not wd.armed:
        return "none"
    now = time.time() if now is None else float(now)
    with wd._lock:                       # noqa: SLF001 - 同类内部状态，短临界区
        pending_at, last_beat = wd.pending_at, wd.last_beat
    if pending_at is not None:
        if last_beat > pending_at:       # 又收到心跳（刷新 / 切回 / 网络恢复）
            with wd._lock:
                wd.pending_at = None
            return "back"
        return "none"
    if now - last_beat >= wd.timeout:
        with wd._lock:
            wd.pending_at = now
        return "lost"
    return "none"


async def _watchdog_loop(wd: Watchdog) -> None:
    log.info("心跳看门狗已启动：页面每 3 秒发一次心跳；失联 %.0f 秒只记日志，"
             "页面关闭不再停机器人（stop_on_close 已弃用；要停请点「立即停止」）", wd.timeout)
    while True:
        await asyncio.sleep(WATCHDOG_TICK_SEC)
        action = watchdog_decision(wd)
        if action == "back":
            log.info("✅ 页面心跳恢复，机器人继续运行")
        elif action == "lost":
            log.info("ℹ️ 管理页面心跳中断 %.0f 秒：机器人继续运行"
                     "（页面可能只是后台标签被节流；要停请点「立即停止」）", wd.idle())


def apply_watchdog_config(wd: Watchdog, cfg, *, test_mode: bool | None = None) -> Watchdog:
    """把 config.yaml 的 web.* 看门狗配置应用到 wd（create_app 与测试共用）。

    关键：``web.stop_on_close`` 只记录为 requested，**有效值恒 False**。
    """
    wd.timeout = _as_float(_cfg_get(cfg, "web", "heartbeat_timeout",
                                    default=HEARTBEAT_DEFAULT_TIMEOUT),
                           HEARTBEAT_DEFAULT_TIMEOUT, 3.0)
    wd.grace = _as_float(_cfg_get(cfg, "web", "heartbeat_grace",
                                 default=HEARTBEAT_GRACE_SEC), HEARTBEAT_GRACE_SEC, 0.0)
    requested = bool(_cfg_get(cfg, "web", "stop_on_close", default=False))
    wd.requested_stop_on_close = requested
    wd.stop_on_close_deprecated = requested
    if test_mode is None:
        test_mode = _live_instance.is_test_mode()
    wd.test_mode = bool(test_mode)
    if requested:
        log.warning("⚠️ web.stop_on_close=true 已弃用：页面关闭不再停止机器人"
                    "（2026-10-18 测试隔离；要停请点页面「立即停止」或由启动器 stop）")
    return wd


# ================================================================= 服务健康
# 依赖表 #22：缓存按**探测目标**分键 —— 切号后 cfg 里的 weflow/hook 地址可能不同，

_HEALTH_CACHE: dict = {"ts": 0.0, "data": [], "key": None}
_HEALTH_LOCK = threading.Lock()


def _tcp_ok(host: str, port: int, timeout: float = HEALTH_TIMEOUT_SEC):
    t0 = time.time()
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        return True, round((time.time() - t0) * 1000)
    except OSError:
        return False, None
    finally:
        try:
            s.close()
        except OSError:
            pass


def _reader_label(cfg) -> str:
    """读通道展示名（2026-10-17：已换 Alpha，健康卡不该还写「WeFlow 读取」）。"""
    try:
        kind = str(
            _cfg_get(cfg, "reader", "kind", default="")
            or _cfg_get(cfg, "weflow", "kind", default="")
            or "weflow"
        ).lower()
    except Exception:
        kind = "weflow"
    return {"alpha": "Alpha 读取", "local": "本地只读"}.get(kind, "WeFlow 读取")


def _reader_kind(cfg) -> str:
    """当前读通道类型（reader.kind > weflow.kind > weflow）。"""
    try:
        return str(
            _cfg_get(cfg, "reader", "kind", default="")
            or _cfg_get(cfg, "weflow", "kind", default="")
            or "weflow"
        ).lower()
    except Exception:
        return "weflow"


def _reader_local_dir(cfg) -> str:
    """本地直读的库目录（reader.source_database > weflow.source_database）。"""
    try:
        return str(
            _cfg_get(cfg, "reader", "source_database", default="")
            or _cfg_get(cfg, "weflow", "source_database", default="")
            or ""
        ).strip()
    except Exception:
        return ""


def _health_targets(cfg) -> list[tuple[str, str, int]]:
    # 故意不探 AI 服务商（用户要求）。
    # 2026-10-18：reader.kind=local 时读通道是本地库目录，不能再探 Alpha 的 5031
    # （原来显示「本地只读 127.0.0.1:5031 连不上」，会误导成读通道坏了）。dport=0 表示本地目录检查。
    if _reader_kind(cfg) == "local":
        return [
            (_reader_label(cfg), _reader_local_dir(cfg), 0),
            ("WeChat-Hook 发送", _s(_cfg_get(cfg, "sender", "hook_base_url", default="")), 30001),
        ]
    return [
        (_reader_label(cfg), _s(_cfg_get(cfg, "weflow", "base_url", default="")), 5031),
        ("WeChat-Hook 发送", _s(_cfg_get(cfg, "sender", "hook_base_url", default="")), 30001),
    ]


def _health(cfg) -> list[dict]:
    now = time.time()
    targets = _health_targets(cfg)
    key = tuple(targets)
    with _HEALTH_LOCK:
        if (now - _HEALTH_CACHE["ts"] < HEALTH_TTL_SEC and _HEALTH_CACHE["data"]
                and _HEALTH_CACHE.get("key") == key):
            return _HEALTH_CACHE["data"]
    out = []
    for name, url, dport in targets:
        if not dport:
            # 本地目录读通道：不探端口，检查目录存在且可读
            p = str(url or "")
            ok = bool(p) and os.path.isdir(p) and os.access(p, os.R_OK)
            out.append({"name": name, "target": p, "host": "", "port": 0,
                        "ok": ok, "ms": None,
                        "note": ("正常" if ok else ("目录不可读" if p else "未配置"))})
            continue
        host, port = _parse_target(url, dport)
        if not host:
            out.append({"name": name, "target": url, "host": "", "port": 0,
                        "ok": None, "ms": None, "note": "未配置"})
            continue
        ok, ms = _tcp_ok(host, port)
        out.append({"name": name, "target": "%s:%d" % (host, port), "host": host,
                    "port": port, "ok": ok, "ms": ms,
                    "note": "正常" if ok else "连不上"})
    with _HEALTH_LOCK:
        _HEALTH_CACHE["ts"] = now
        _HEALTH_CACHE["data"] = out
        _HEALTH_CACHE["key"] = key
    return out


# ================================================================= 表情库
# 表情库有**两块**（都是 JSON 索引，webapp 直接读写）：
#   stickers/whale.json   小助手**自设**（source=whale，图在 stickers/whale/ 子目录）

# 字段：md5/file/count/tags/desc，写入时额外加 enabled（没有就按 true）；
# ⚠️ **写操作必须写回它原来那份文件**（别把 whale 的条目写进 index.json）。
# ⚠️ **其他不认识的字段必须原样保留**。
# task-96：静态资源"每次校验 + 版本号"（见 create_app 里 index 路由的说明）
NO_CACHE = "no-cache, must-revalidate"


def _asset_version() -> str:
    """见 web_assets.asset_version —— 版本号算法只有一份（注入 ?v= 与 /api/asset_version 共用）。"""
    return asset_version()


STICKER_BLOCKS = (
    ("whale.json", "whale", "whale"),     # (索引文件, source 名, 图片所在子目录)
    ("index.json", "group", "group"),
)
STICKER_TAGS = ("开心", "大笑", "得意", "无语", "嫌弃", "嘲讽", "生气", "委屈", "震惊",
                "疑问", "害羞", "卖萌", "加油", "安慰", "拒绝", "打招呼", "吃瓜", "其他")
STICKER_IMAGE_EXT = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                     ".gif": "image/gif", ".webp": "image/webp"}
STICKER_MAX_BYTES = 8 * 1024 * 1024          # 导入单张上限 8MB
STICKER_TRASH = "_deleted"                   # 删除的表情移到这里（不真删，能捞回来）
# task-140B：上次读这两份索引时它们的 mtime（用来发现"加载后被外部改动过"）
_STICKER_MTIME: dict = {}

def _app_owns_cfg(app, cfg) -> bool:
    """cfg 是不是这个 app 的配置（app.state.cfg / router_deps.cfg）。

    ⚠️ 同进程测试会建很多 app；不能因为 _ACTIVE_APP 恰好是另一个 app，就把它的账号
       套到「一份看不出属于谁」的 cfg 上（那是串号）。
    """
    if app is None or cfg is None:
        return False
    try:
        if getattr(app.state, "cfg", None) is cfg:
            return True
        deps = getattr(app.state, "router_deps", None)
        return deps is not None and getattr(deps, "cfg", None) is cfg
    except Exception:                                          # noqa: BLE001
        return False


def _account_context(cfg=None, *, runtime=None, account_id=None):
    """解析「这段代码该读哪个账号」：显式 runtime > 当前 app.state.runtime > 显式 id。

    返回 (runtime_or_None, account_id)。**都没有时 account_id 为空** —— 调用方必须继续
    走原来的 account_paths（它只认 BOT_ACCOUNT 环境变量），默认启动路径才逐字节不变。
    """
    rt = runtime
    acct = str(account_id or "").strip()
    if rt is not None:
        if not acct:
            acct = str(getattr(rt, "account_id", "") or "").strip()
        return rt, acct
    app = _ACTIVE_APP
    if app is not None and _app_owns_cfg(app, cfg):
        state = getattr(app, "state", None)
        if not acct:
            acct = str(getattr(state, "account_id", "") or "").strip()
        rt = getattr(state, "runtime", None)
        if rt is not None and not acct:
            acct = str(getattr(rt, "account_id", "") or "").strip()
        return rt, acct
    return None, acct


def _account_display_name(acct, cfg=None) -> str:

    try:
        from accounts import resolve_display_name
        return resolve_display_name(acct, cfg)
    except Exception:                                            # noqa: BLE001 - 页面不能被改名拖垮
        return str(acct or "")


def _stickers_dir(cfg, runtime=None, account_id=None) -> Path:

    custom = _s(_cfg_get(cfg, "web", "stickers_dir", default=""))
    if custom:
        return Path(custom)
    rt, acct = _account_context(cfg, runtime=runtime, account_id=account_id)
    if rt is not None:
        try:
            folder = getattr(rt, "stickers_dir", None)
            if folder:
                return Path(folder)
        except Exception as exc:                               # noqa: BLE001 - 页面不能因路径失败 500
            log.debug("账号运行时表情库路径不可用（回落账号解析）：%s: %s",
                      type(exc).__name__, exc)
    flag = _account_paths.sticker_legacy_fallback(cfg, acct or None)
    if acct:
        return Path(_account_paths.read_path("stickers", base_dir=BASE_DIR, acct_id=acct,
                                             legacy_fallback=flag))
    # 没有 app.state 账号时 read_path 自己认 BOT_ACCOUNT 环境；开关要一起带过去
    return Path(_account_paths.read_path("stickers", base_dir=BASE_DIR,
                                         legacy_fallback=flag))


def _sticker_scope(cfg) -> dict:

    from accounts import sticker_library
    _rt, acct = _account_context(cfg)
    if not acct:
        acct = _account_paths.current_account_id()
    # 热切后 runtime.cfg 才是目标号的配置；没有 runtime 时用 app 的 cfg。
    cfg_eff = getattr(_rt, "cfg", None) if _rt is not None else None
    if not isinstance(cfg_eff, dict):
        cfg_eff = cfg
    folder = _stickers_dir(cfg_eff, runtime=_rt)
    info = sticker_library.describe(
        acct, base_dir=BASE_DIR, folder=folder,
        legacy_fallback=_account_paths.sticker_legacy_fallback(cfg_eff, acct or None))
    # 🔴 任务 B：这里以前只读 accounts.json 的 display_name（config 回退进不来、改名后
    #    表情库归属行和页头各显示各的）。现在统一走 _account_display_name。
    info["display_name"] = _account_display_name(acct, cfg_eff) if acct else ""
    src = _s(info.get("source"))
    if not acct:
        label = "共享表情库（无账号上下文）"
    elif src in ("private", "bootstrapped"):
        if info.get("legacy_imported"):
            n = info.get("legacy_imported_files")
            if n is None:
                n = info.get("imported_files")
            if n is None:
                n = info.get("image_files")
            label = "本号专属表情库（已从旧库导入 %s 张）" % (n if n is not None else "?")
        else:
            label = "本号专属表情库"
    elif src == "legacy_account":
        label = "本号旧目录（迁移期，只读来源）"
    elif src == "shared":
        label = "读的是旧项目共享库（建议导入）"
    else:
        label = "自定义表情目录"
    info["label"] = label

    info["needs_bootstrap"] = bool(
        acct and src == "private" and not info.get("has_manifest")
        and bool(info.get("can_bootstrap")))
    return info


def _sticker_file_ok(name) -> str:
    """只允许**纯文件名**（防目录穿越）：不许有 / \\ .. ，不许以点开头，扩展名要在白名单里。

    合法返回规范化后的文件名，不合法返回 ""。
    """
    n = _s(name).strip().replace(chr(92), "/")
    if not n or "/" in n or ".." in n or n.startswith("."):
        return ""
    p = Path(n)
    if p.name != n or p.suffix.lower() not in STICKER_IMAGE_EXT:
        return ""
    return n


def _load_stickers(cfg):
    """读**两块**索引（whale.json + index.json）并合并，返回 (items, 提示)。

    · 每条带上 `source`（whale / group）和 `_base`（图在哪个目录，写回时要靠它）
    · **容忍**单个文件不存在 / 正在被写入 / 格式坏 —— 一块坏了不影响另一块，更不能 500
    """
    folder = _stickers_dir(cfg)
    out: list[dict] = []
    notes: list[str] = []
    for fname, source, sub in STICKER_BLOCKS:
        path = folder / fname
        if not path.is_file():
            if source == "group":
                notes.append("还没有 stickers/%s（表情库可能正在构建）" % fname)
            continue
        # 🔴 中6（性能审计）：/api/stickers p50 176ms —— 每次都重读 255KB JSON。
        #    ⭐ 按文件 mtime 缓存解析结果（文件没变就不重读）。⚠️ 不改返回结构。
        try:
            _mt = path.stat().st_mtime
            # 🔴 2026-10-01（偶发红深挖）：缓存键必须用**完整路径** —— 原来用裸文件名，

            _ck = str(path)
            _c = _STICKER_JSON_CACHE.get(_ck)
            if _c and abs(_c[0] - _mt) < 0.001:
                raw = _c[1]
            else:
                raw = json.loads(path.read_text(encoding="utf-8"))
                _STICKER_JSON_CACHE[_ck] = (_mt, raw)
        except Exception as e:  # noqa: BLE001
            log.warning("读 %s 失败（可能正在被写入，忽略本次）：%s", path, e)
            notes.append("%s 暂时读不了（可能正在被写入，刷新一下试试）" % fname)
            continue
        if isinstance(raw, dict):             # 容忍 {"items": [...]} 这类包装
            raw = raw.get("items") or raw.get("data") or []
        if not isinstance(raw, list):
            notes.append("%s 顶层不是数组，看不懂" % fname)
            continue
        try:
            _STICKER_MTIME[str(path)] = path.stat().st_mtime      # 键同上：用完整路径
        except OSError:
            pass
        base = folder / sub if sub else folder
        for it in raw:
            if not isinstance(it, dict) or not _s(it.get("md5")).strip():
                continue
            it = dict(it)
            it["source"] = source
            it["_base"] = str(base)
            # 🔴 2026-10-06（迁移 group/ 后抽查撞上）：**合法纯文件名但图不在盘上**的死条目
            #    不再显示（历史上「只删了文件没删条目」的旧账 —— 条目挂着、点图片必 404）。
            #    ⚠️ 只滤这一种：非法路径（../ / 子目录）的**防穿越坏条目照旧列出**
            #    （has_image=false 的展示语义 + 防穿越测试钉着）；索引文件保持原样。
            _f = _s(it.get("file"))
            if _f and "/" not in _f and "\\" not in _f and ".." not in _f \
                    and not (base / _f).is_file():
                continue
            out.append(it)
    return out, "；".join(notes)


def _stickers_changed_since_load(cfg) -> list[str]:
    """这两份索引里，**在我们上次加载之后被别人改过**的那些文件名。

    task-140B：这两份 json 是"按内存里的列表整体重写"的 —— 万一同一个窗口里
    还有别人（另一个 agent / 手工迁移 / 另一路请求）在写，这一次保存就会覆盖掉他的改动。
    这里把"改过没有"做成**可单测的纯判断**（不然它只是个打不出来的警告 = 假守卫：
    每个请求开头都会重新加载，快照总是新鲜的，只有"加载 -> 保存"之间被改才为真）。
    ⚠️ 更彻底的做法是收敛成**单一写入口**（task-125 那次的做法），超出本次范围；
       在那之前配套规矩：**任何对 stickers/*.json 的外部改动，改完必须用接口复核总数**。
    """
    folder = _stickers_dir(cfg)
    out: list[str] = []
    for fname, _src, _sub in STICKER_BLOCKS:
        p = folder / fname
        try:
            was = _STICKER_MTIME.get(str(p))          # 键 = 完整路径（跟写入侧一致）
            if was is not None and p.is_file() and abs(p.stat().st_mtime - was) > 0.001:
                out.append(fname)
        except OSError:
            continue
    return out


def _save_stickers(cfg, items) -> Path:
    """**按 source 分组、各写回自己的文件**（whale -> whale.json，其余 -> index.json）。

    调用方只改 tags/desc/enabled，**其余字段（含 url 这种不认识的）原样带出去**；
    内部用的 `_base` / `source` 不写进文件（那是读的时候算出来的）。
    """
    folder = _stickers_dir(cfg)
    folder.mkdir(parents=True, exist_ok=True)
    # 🔴 task-140B：**写前比对 mtime** —— 这两份 json 是"按内存里的列表整体重写"的，

    #    这次保存就会把那些改动覆盖掉。检测到就大声警告（不改行为，至少可见）。
    #    ⚠️ 更彻底的做法是收敛成**单一写入口**（task-125 那次的做法）—— 那超出本次范围，
    #       所以配套规矩：**任何对 stickers/*.json 的外部改动，改完必须用接口复核总数**。
    for _fname in _stickers_changed_since_load(cfg):
        log.warning("⚠️ %s 在本次加载之后被外部改过 —— 保存会以当前内存里的列表为准；"
                    "确认无误后请用接口复核总数", _fname)
    buckets: dict = {}
    for it in items:
        src = _s(it.get("source")) or "group"
        buckets.setdefault(src, []).append(it)
    last = folder / "index.json"
    for fname, source, _sub in STICKER_BLOCKS:
        group = buckets.get(source)
        if group is None:
            # ⚠️ 这块现在一条都没有：**如果它的文件本来就存在，要写回空数组**
            #    （否则"删掉最后一张"之后旧文件还在，列表看着没删掉 —— 回归抓到过）
            if not (folder / fname).is_file():
                continue
            group = []
        clean = []
        for it in group:
            d = {k: v for k, v in it.items() if k not in ("_base", "source")}
            clean.append(d)
        path = folder / fname
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
        os.replace(str(tmp), str(path))
        # 🔴 2026-10-01（偶发红深挖）：**写盘后必须主动失效缓存**。原来只靠 mtime 判断"文件没变"，


        #    「停用后全部 false」读到 [True,True,False,...]、「删掉后列表变 0 条」读到总数 1）。
        #    ⚠️ 把 <0.001 改精确**救不了**（mtime 是真的完全相等），只能写后失效。
        _STICKER_JSON_CACHE.pop(str(path), None)
        log.info("表情索引已保存：%s（%d 条）", path, len(clean))
        last = path
    return last


def _invalidate_stickers(cfg) -> None:
    """清掉这两份索引的解析缓存（导入/清空/重建后必须调，否则同 tick 的 GET 会读旧数据）。

    与 `_save_stickers` 的写后失效同一套键（完整路径）；不碰文件、不建目录。
    """
    try:
        folder = _stickers_dir(cfg)
    except Exception:                                         # noqa: BLE001 - 缓存失效不能拖垮接口
        return
    for fname, _src, _sub in STICKER_BLOCKS:
        key = str(folder / fname)
        _STICKER_JSON_CACHE.pop(key, None)
        _STICKER_MTIME.pop(key, None)


def _reload_active_stickers(cfg) -> bool:
    """导入/清空/建空库后，让当前账号运行时的 StickerBook 立即指向新目录。

    为什么需要：迁移期开关 true 时，运行时可能还指着旧共享目录；导入了本号私有库后，
    页面（_stickers_dir 读 runtime.stickers_dir）必须看到新目录，不能继续显示共享库。
    默认 false 时运行时本来就指本号目录 —— reload 是幂等的（同一个目录、mtime 热加载）。

    只调用 AccountRuntime 已有的 reload_stickers()（不改热切顺序/语义）；若 app.bot 已加载
    且它的 STICKERS 还是旧对象，顺手同步全局引用（否则机器人发送仍读旧目录）。
    """
    try:
        rt, _acct = _account_context(cfg)
    except Exception:                                         # noqa: BLE001
        return False
    if rt is None:
        return False
    old = getattr(rt, "stickers", None)
    reload_fn = getattr(rt, "reload_stickers", None)
    if not callable(reload_fn):
        return False
    try:
        new = reload_fn()
    except Exception as exc:                                  # noqa: BLE001 - 页面不能因重载失败 500
        log.warning("表情库热重载失败（下次请求/重启会重新解析）：%s: %s",
                    type(exc).__name__, exc)
        return False
    try:
        import sys as _sys
        _bot = _sys.modules.get("app.bot")
        if _bot is not None and old is not None and getattr(_bot, "STICKERS", None) is old:
            _bot.STICKERS = new
    except Exception as exc:                                  # noqa: BLE001
        log.debug("同步 bot.STICKERS 失败（不影响页面）：%s: %s", type(exc).__name__, exc)
    return True


def _sticker_row(it: dict, folder: Path) -> dict:
    tags = it.get("tags")
    tags = [_s(t).strip() for t in tags if _s(t).strip()] if isinstance(tags, list) else []
    fname = _sticker_file_ok(it.get("file"))
    md5 = _s(it.get("md5"))
    # ⚠️ 自设的图在 stickers/whale/ 子目录 —— has_image 必须按**它自己那份**的目录查
    base = Path(it.get("_base") or folder)
    return {
        "md5": md5,
        "source": _s(it.get("source")) or "group",
        "file": fname or _s(it.get("file")),
        "count": _as_int(it.get("count"), 0),
        "tags": tags,
        "desc": _s(it.get("desc")),
        "enabled": bool(it.get("enabled", True)),
        # 小助手**自己**发过几次（只有 whale.json 有这字段；agent-c-tools 写的，只透传不改）
        "sent_count": _as_int(it.get("sent_count"), 0),
        "has_image": bool(fname) and (base / fname).is_file(),
        "url": "/api/stickers/" + md5 + "/image",
    }


# ================================================================= AI 模型设置
# 网页里改的模型配置写 data/ai_settings.json（**不写 config.yaml** —— 那文件全是
# 解释性注释，YAML 回写会把注释全丢掉）。bot.py 读它，优先级高于 config.yaml。
AI_SETTINGS_REL = "data/ai_settings.json"   # 兼容常量；实际路径见 _ai_settings_path（走账号解析）
REASONING_EFFORTS = ("", "low", "medium", "high", "max")   # "" = 不声明该参数


def _ai_settings_path(cfg, runtime=None, account_id=None) -> Path:
    """设置文件路径；测试/多实例可用 config 的 web.ai_settings_file 覆盖。

    🔴 多账号（4b 第 4a 步 · #12）：有账号运行时就用它解析的 ai_settings_path（与 Brain
       的 _settings_path **同一个值**）；没有时退回 accounts.paths.resolve：
       有 data/ai_settings.<账号id>.json 就读它，否则回落 data/ai_settings.json（迁移前路径）。
    ⚠️ 没有任何账号上下文时**原样**走旧解析（默认启动路径逐字节不变）。
    """
    custom = _s(_cfg_get(cfg, "web", "ai_settings_file", default=""))
    if custom:
        return Path(custom)
    rt, acct = _account_context(cfg, runtime=runtime, account_id=account_id)
    if rt is not None:
        try:
            path = getattr(rt, "ai_settings_path", None)
            if path:
                return Path(path)
        except Exception as exc:                               # noqa: BLE001 - 页面不能因路径失败 500
            log.debug("账号运行时模型设置路径不可用（回落账号解析）：%s: %s",
                      type(exc).__name__, exc)
    if acct:
        return Path(_account_paths.read_path("ai_settings", base_dir=BASE_DIR, acct_id=acct))
    return Path(_account_paths.read_path("ai_settings", base_dir=BASE_DIR))


# ---------------------------------------------------------------- 远端模型目录（落盘）
# 为什么要落盘：_AI_MODELS_CACHE 只在内存里活 10 分钟，进程一重启就没了。没有这份
# 「厂商上次返回过哪些模型」的快照，下拉就无法判断某个已启用模型是不是已经下架。
# 这里只存 id/base_url/时间戳，不存 api_key，也不参与运行时的模型选择，纯展示过滤依据。
AI_MODELS_CATALOG_FILE = "ai_models_catalog.json"
AI_MODELS_CATALOG_MAX = 5000


def _ai_models_catalog_path(cfg) -> Path:
    """模型目录缓存路径：默认跟 ai_settings 同目录、同账号后缀。"""
    custom = _s(_cfg_get(cfg, "web", "ai_models_catalog_file", default=""))
    if custom:
        return Path(custom)
    p = _ai_settings_path(cfg)
    name = p.name
    if name.startswith("ai_settings"):
        return p.with_name("ai_models_catalog" + name[len("ai_settings"):])
    return p.with_name(AI_MODELS_CATALOG_FILE)


def _read_ai_models_catalog(cfg) -> dict:
    """读远端模型目录（坏文件/不存在都返回空字典，绝不抛）。"""
    path = _ai_models_catalog_path(cfg)
    try:
        st = path.stat()
    except Exception:
        return {}
    key = str(path)
    try:
        hit = _AI_MODELS_CATALOG_CACHE.get(key)
        if hit and hit[0] == st.st_mtime_ns:
            return hit[1]
        raw = json.loads(path.read_text(encoding="utf-8"))
        src = raw.get("providers") if isinstance(raw, dict) else None
        out = {}
        if isinstance(src, dict):
            for pid, rec in src.items():
                if not isinstance(rec, dict):
                    continue
                ids = []
                for x in (rec.get("models") or []):
                    s = _s(x).strip()
                    if s and s not in ids:
                        ids.append(s)
                out[_s(pid)] = {"base_url": _s(rec.get("base_url")).strip(),
                                "ts": _as_int(rec.get("ts"), 0),
                                "models": ids[:AI_MODELS_CATALOG_MAX]}
        _AI_MODELS_CATALOG_CACHE[key] = (st.st_mtime_ns, out)
        return out
    except Exception as e:
        log.warning("读模型目录缓存 %s 失败（按没有处理）：%s", path, e)
        return {}


def _save_ai_models_catalog(cfg, provider: dict, model_ids) -> Path | None:
    """把一次成功拉取的模型 id 落盘（原子写）。失败只记日志，不影响拉取结果。"""
    pid = _s((provider or {}).get("id")).strip()
    if not pid:
        return None
    ids = []
    for x in (model_ids or []):
        s = _s(x).strip()
        if s and s not in ids:
            ids.append(s)
        if len(ids) >= AI_MODELS_CATALOG_MAX:
            break
    path = _ai_models_catalog_path(cfg)
    try:
        cur = dict(_read_ai_models_catalog(cfg))
        cur[pid] = {"base_url": _s((provider or {}).get("base_url")).strip(),
                    "ts": int(time.time()), "models": ids}
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps({"version": 1, "providers": cur},
                                  ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
        os.replace(str(tmp), str(path))
        _AI_MODELS_CATALOG_CACHE.pop(str(path), None)
        return path
    except Exception as e:
        log.warning("写模型目录缓存 %s 失败（本次仍按内存结果返回）：%s", path, e)
        return None


def _ai_models_catalog_state(cfg, provider: dict) -> dict:
    """某家服务商的远端目录状态；known=False 表示没拉过/端点换了/目录为空。"""
    pid = _s((provider or {}).get("id")).strip()
    base = _s((provider or {}).get("base_url")).strip().rstrip("/")
    rec = _read_ai_models_catalog(cfg).get(pid) if pid else None
    if not isinstance(rec, dict):
        return {"known": False, "ids": set(), "count": 0, "fetched_at": 0, "age_sec": None}
    rec_base = _s(rec.get("base_url")).strip().rstrip("/")
    if (base or rec_base) and base != rec_base:
        return {"known": False, "ids": set(), "count": 0, "fetched_at": 0, "age_sec": None}
    ids = {_s(x) for x in (rec.get("models") or []) if _s(x)}
    if not ids:
        return {"known": False, "ids": set(), "count": 0, "fetched_at": 0, "age_sec": None}
    ts = _as_int(rec.get("ts"), 0)
    age = max(0, int(time.time() - ts)) if ts else None
    return {"known": True, "ids": ids, "count": len(ids), "fetched_at": ts, "age_sec": age}


def _split_provider_models(cfg, provider: dict) -> dict:
    """把已启用列表拆成可显示/已失效两份；这是前端所有模型下拉的唯一数据源。"""
    raw = [m for m in ((provider or {}).get("models") or [])
           if isinstance(m, dict) and _s(m.get("id")).strip()]
    st = _ai_models_catalog_state(cfg, provider)
    if not st["known"]:
        return {"models": [dict(m, available=True) for m in raw],
                "missing_models": [],
                "catalog_known": False, "catalog_count": 0,
                "catalog_fetched_at": 0, "catalog_age_sec": None}
    ids = st["ids"]
    visible, missing = [], []
    for m in raw:
        mid = _s(m.get("id"))
        if mid in ids:
            visible.append(dict(m, available=True))
        else:
            missing.append(dict(m, available=False,
                                missing_reason="已从厂商模型列表消失"))
    return {"models": visible, "missing_models": missing,
            "catalog_known": True, "catalog_count": st["count"],
            "catalog_fetched_at": st["fetched_at"], "catalog_age_sec": st["age_sec"]}


def _default_ai_settings(cfg) -> dict:
    """文件不存在时的默认值 —— 从 config.yaml 造出**一个**服务商。"""
    return {
        "providers": [{
            "id": "default",
            "name": _s(_cfg_get(cfg, "ai", "provider_name", default="")) or "wb 反代",
            "base_url": _s(_cfg_get(cfg, "ai", "base_url", default="")),
            "api_key": _s(_cfg_get(cfg, "ai", "api_key", default="")),
            "protocol": _s(_cfg_get(cfg, "ai", "protocol", default="")) or "openai-completions",
            "enabled": True,
            "models": [],
        }],
        "active_provider": "default",
        "active_model": _s(_cfg_get(cfg, "ai", "model", default="")),
        "reasoning_effort": _s(_cfg_get(cfg, "ai", "reasoning_effort", default="")),
        "temperature": _as_float(_cfg_get(cfg, "ai", "temperature", default=0.9), 0.9, 0.0),
        # 🔴 2026-12-06：0 = 自动（跟随厂商 / 不发该参数）；这里 lo=0，别把 0 夹成 1
        "max_tokens": _as_int(_cfg_get(cfg, "ai", "max_tokens", default=0), 0, 0),
        "image_temperature": 0.2,
        "image_max_tokens": 800,
        # 联网搜索：网页上可改（存进本文件），读的时候**本文件优先、回落 config.yaml**
        # provider="" 表示"自动"：优先用主服务商的搜索，不支持再回落下面这家。
        "search": {
            "enabled": bool(_cfg_get(cfg, "ai", "search_enabled", default=True)),
            "provider": "",
            "model": _s(_cfg_get(cfg, "ai", "search_model", default="")) or "Qwen3.8-Flash",
            "base_url": _s(_cfg_get(cfg, "ai", "search_base_url", default="")),
            "timeout": _as_int(_cfg_get(cfg, "ai", "search_timeout", default=45), 45, 5, 300),
        },
    }


CAPS_KEYS = ("vision", "tool_calls", "reasoning")
CAPS_ALIASES = {
    "vision": ("vision", "supports_vision", "supports_images", "supports_image"),
    "tool_calls": ("tool_calls", "supports_tool_calls", "supports_tools", "tools"),
    "reasoning": ("reasoning", "supports_reasoning", "supports_thinking"),
}


def _builtin_caps(model_id: str) -> dict:
    """查 brain 的内置能力表（task-95）。取不到就 {} —— **绝不抛**。"""
    try:
        import llm.brain as _b
        return _b.builtin_caps(model_id)
    except Exception:  # noqa: BLE001
        return {}


def _model_caps(d: dict, prev: dict | None = None) -> dict:

    caps = d.get("capabilities") if isinstance(d.get("capabilities"), dict) else {}
    prev = prev or {}
    out: dict = {}
    known: dict = {}
    for key in CAPS_KEYS:
        val = None
        if caps.get(key) is not None:
            val = bool(caps[key])
        else:
            for a in CAPS_ALIASES[key]:
                if d.get(a) is not None:
                    val = bool(d[a])
                    break
        if val is None:

            b = _builtin_caps(_s(d.get("id") or d.get("model")))
            if b.get(key) is not None:
                known[key] = True
                out[key] = bool(b[key])
                continue
            known[key] = False
            out[key] = prev.get(key)              # 可能是 None（未知）或旧的真值
        else:
            known[key] = True
            out[key] = val
    out["caps_known"] = known
    return out


def _norm_model(m: dict, prev: dict | None = None) -> dict:
    """把 /v1/models 的一条 或 本地文件里的一条，规整成统一形状。

    prev = 本地这条模型原有的配置 —— 端点没给能力信息时**保留它**（见 _model_caps）。
    """
    d = dict(m or {})
    mid = _s(d.get("id") or d.get("model")).strip()
    mods = d.get("input_modalities")
    c = _model_caps(d, prev)
    vision = c["vision"]
    out = {
        "id": mid,
        "name": _s(d.get("name")).strip() or mid,
        "description": _s(d.get("description")).strip()[:300],
        "vision": vision,
        "tool_calls": c["tool_calls"],
        "reasoning": c["reasoning"],
        "caps_known": c["caps_known"],
        # 视觉未知（None）时按「可能支持」给模态，别替用户把图关掉
        "input_modalities": ([str(x) for x in mods] if isinstance(mods, list) and mods
                             else (["text"] if vision is False else ["text", "image"])),
        # enabled 以**传进来的这一份**为准：PUT 保存时用户点的开关必须生效。
        # （task-19 的批量停用暴露出来的 bug：以前这里在 prev 存在时用旧值覆盖，
        #   导致"停用了但下次读回来还是启用"，单行开关同样静默失效。）
        # 「获取模型」是纯预览、不落盘，所以不存在被服务商结果覆盖的问题。
        "enabled": bool(d.get("enabled", True)),
    }
    # task-136: 保留未知键 —— 模型级的 ttfb_timeout 以前会被网页保存抹掉。
    #   只补固定键集会让任何自定义字段在下次 _save_ai_settings 重建文件时消失。
    for _k, _v in d.items():
        if _k not in out:
            out[_k] = _v
    return out


def _first_model_id(provider: dict) -> str:
    """换服务商时挑一个模型：优先启用中的，其次第一个，没有就空串。

    不这么做就会出现"当前服务商 A + 当前模型属于 B"的错配 ——
    机器人会拿 A 的地址去发 B 的模型名。
    """
    ms = [m for m in (provider.get("models") or []) if m.get("enabled", True)] \
        or (provider.get("models") or [])
    return _s(ms[0].get("id")) if ms else ""


def _slug_id(name: str, taken) -> str:
    """从名字生成稳定的 id：同一个名字永远得到同一个 id，重名自动加后缀。

    ⚠️ 中文名（"国家超算"）会被 slug 规则清成空串 —— 早期版本这里兜底成字面量 "provider"，
       结果所有中文服务商都叫 provider / provider-2，界面上看着像坏了。
       现在兜底用**名字的短哈希**：稳定、唯一、不会退化。
    """
    base = re.sub(r"[^a-z0-9]+", "-", _s(name).strip().lower()).strip("-")
    if not base:
        base = "p" + hashlib.md5(_s(name).encode("utf-8")).hexdigest()[:6]
    pid, i = base, 2
    while pid in taken:
        pid = "%s-%d" % (base, i)
        i += 1
    return pid


def _norm_provider(p: dict) -> dict:
    """规整一个服务商（含它自己的模型列表）。"""
    d = dict(p or {})
    models = []
    for m in (d.get("models") or []):
        if isinstance(m, dict) and _s(m.get("id")).strip():
            nm = _norm_model(m)
            nm["added"] = bool(m.get("added", True))      # 出现在列表里 = 已添加
            models.append(nm)
    out = {
        "id": _s(d.get("id")).strip(),
        "name": _s(d.get("name")).strip() or _s(d.get("id")).strip() or "未命名服务商",
        "base_url": _s(d.get("base_url")).strip(),
        "api_key": _s(d.get("api_key")),
        "protocol": _s(d.get("protocol")).strip() or "openai-completions",
        "enabled": bool(d.get("enabled", True)),
        "models": models,
    }
    # task-136: 保留未知键 —— 以前这里返回固定键集，而 _save_ai_settings 用它
    #   重建整个 ai_settings.json -> 任何自定义字段（如 ttfb_timeout）在任何一次网页
    #   写操作（切主家/开关服务商/加模型/存故障转移）后都会静默消失，
    #   用户会看到「我配了 45，过一会儿又变 15」。以后加新字段也不会再被抹。
    for _k, _v in d.items():
        if _k not in out:
            out[_k] = _v
    return out


def _active_provider(cfg, data: dict | None = None) -> dict:
    """当前选中的服务商（找不到就退回第一个）。"""
    d = data if data is not None else _load_ai_settings(cfg)
    ap = _s(d.get("active_provider"))
    provs = d.get("providers") or []
    for p in provs:
        if p.get("id") == ap:
            return p
    return provs[0] if provs else {}


# 🔴 task-144：透传未知键时的**唯一例外** —— 旧格式（单服务商）的这两个顶层键，
#    读取时会被 _load 迁移成 providers[]，保存时**必须不再写回**（否则迁移永远完不成）。
_LEGACY_TOP_KEYS = ("provider", "models")


def _load_ai_settings(cfg) -> dict:
    """读 data/ai_settings.json；没有/坏了就退回 config.yaml 的默认值（不写盘）。

    ⚠️ **向后兼容**：老版本存的是单服务商格式（顶层 provider 对象 + 顶层 models 数组）。
    这里把它就地包成 providers:[provider]，并**保留老用户的模型列表**，
    下次保存时自动写成新格式。用户升级后配置不能丢。
    """
    base = _default_ai_settings(cfg)
    path = _ai_settings_path(cfg)
    if not path.is_file():
        return base
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("顶层不是对象")
    except Exception as e:  # noqa: BLE001
        log.warning("读 AI 设置 %s 失败，用 config.yaml 默认值：%s", path, e)
        return base

    out = dict(base)
    provs = []
    renamed: dict = {}          # 旧 id -> 新 id（迁移时用来同步 active_provider 的引用）
    if isinstance(raw.get("providers"), list) and raw["providers"]:
        for p in raw["providers"]:
            if isinstance(p, dict):
                provs.append(_norm_provider(p))
    if not provs and isinstance(raw.get("provider"), dict):
        # ---- 旧格式（单服务商）迁移 ----
        old = _norm_provider(raw["provider"])
        if not old["id"]:
            old["id"] = "default"
        om = raw.get("models")
        if isinstance(om, list):
            old["models"] = []
            for m in om:
                if isinstance(m, dict) and _s(m.get("id")).strip():
                    nm = _norm_model(m)
                    nm["added"] = True
                    old["models"].append(nm)
        provs = [old]
        # 只在第一次读到旧格式时提示一次（_load 是热路径，每次 GET 都打日志会刷屏）
        key = str(path)
        if key not in _AI_MIGRATION_LOGGED:
            _AI_MIGRATION_LOGGED.add(key)
            log.warning("AI 设置：检测到旧版单服务商格式（%s），已按新格式读入 —— 保存一次即落盘为新格式",
                        path.name)
    if provs:
        # id 兜底 + **迁移**：早期 _slug_id 对中文名会退化成字面量 "provider"/"provider-2"，
        # 那种 id 毫无意义（用户界面上看着像坏了），而且再建第二家还会撞车。
        # 这里按新规则重生成，并记下映射，供下面修 active_provider 的引用。
        taken: set = set()
        for p in provs:
            old = p["id"]
            if not old or old in taken or re.fullmatch(r"provider(-\d+)?", old):
                new = _slug_id(p["name"], taken)
                p["id"] = new
                if old and old != new and old not in renamed:
                    renamed[old] = new
            taken.add(p["id"])
        out["providers"] = provs
        if renamed:
            log.warning("AI 设置：迁移了服务商 id（%s）—— 早期中文名会退化成字面量 provider",
                        ", ".join("%s→%s" % (k, v) for k, v in renamed.items()))

    ids = [p["id"] for p in out["providers"]]
    ap = _s(raw.get("active_provider"))
    if not ap and isinstance(raw.get("provider"), dict):
        ap = _s(raw["provider"].get("id")) or "default"
    ap = renamed.get(ap, ap)        # 迁移过的 id：引用跟着改，否则"当前服务商"会指向不存在的 id
    if ap not in ids:
        ap = next((p["id"] for p in out["providers"] if p["enabled"]), ids[0] if ids else "")
    out["active_provider"] = ap
    for k in ("active_model", "reasoning_effort"):
        if raw.get(k) is not None:
            out[k] = _s(raw[k])
    for k in ("temperature", "image_temperature"):
        if raw.get(k) is not None:
            out[k] = _as_float(raw[k], out[k], 0.0)
    # 🔴 2026-12-06：max_tokens 允许 0（= 自动：跟随厂商，厂商没声明就不发该参数）；
    #    别把 0 夹成 1 —— 那等于替厂商把上限拍成 1 个 token。
    if raw.get("max_tokens") is not None:
        out["max_tokens"] = _as_int(raw["max_tokens"], out["max_tokens"], 0)
    if raw.get("image_max_tokens") is not None:
        out["image_max_tokens"] = _as_int(raw["image_max_tokens"], out["image_max_tokens"], 1)
    out["search"] = _norm_search(raw.get("search"), out.get("search") or {})
    # 🔴 task-143：**aux（辅助任务用哪家）必须从文件带出来** ——
    #    这个函数的返回是**固定键集**，我第一版没加这行 -> 文件里配了 aux 也读不回来
    #    （测试当场抓到：GET 永远显示默认「跟主家」）。跟 task-136 是同一族：
    #    "加字段别忘了这条读取路径"。
    out["aux"] = _norm_aux(raw.get("aux"), out)[0]

    #    这个函数原来是**固定键集** —— 上面每个 _norm_* 只管自己那一段，
    #    **凡是不在清单里的顶层键，读的时候就被丢掉**，再经 _save 写盘 = **永久消失**。

    #    -> 16:13:42 文件里 failover 就变 null 了。
    #    ⭐ 结构性修法（我 task-135 时定的触发条件：「第四次就动结构」）：
    #    **未知键一律原样透传** —— 已知键仍用上面 _norm_* 规整后的值，未知键**不许覆盖**已知键。
    #    以后再加顶层字段，这条路径**永远不用改**。
    #    ⚠️ failover 属「半已知」：由专门的 /api/ai/failover 端点写、形状在那边校验，
    #       所以这里**不 _norm、原样透传**（_failover_view 也是从原始文件读，两边一致）。
    #    ⚠️ **例外**：旧格式那两个键（provider / models）是 _load **主动迁移掉**的
    #       （"保存一次即完成迁移"）-> 它们**不能透传**，否则每次保存都会把旧字段写回去
    #       （test_webapp_integration 的「迁移后落盘只有新格式」当场抓到了这个）。
    for _k, _v in (raw or {}).items():
        if _k not in out and _k not in _LEGACY_TOP_KEYS:
            out[_k] = _v
    return out


# ⚠️ **已知边界（task-144 标，未修）**：这一层只挑**已知子键**写进去（d = dict(prev) + 几个 known），
#    所以 `search` 里**以后新增的子键**，如果只由脚本写进文件、没经过 prev，会被丢掉。
#    影响：**现在没有**（子键就那几个，前端也只发已知的；prev 里的未知子键是保留的）。
#    真要补，就是上面那套透传的同一行：`d.update({k: v for k, v in s.items() if k not in d})`。
#    📌 之所以只标不修：`search` 是**嵌套段**，透传要考虑"前端只发部分子键"的语义（部分更新），
#       要连带断言一起加，不适合顺手改（task-144 的范围是顶层键那条）。
def _norm_search(s, prev: dict) -> dict:
    """规整「联网搜索」设置段。

    · enabled  开/关
    · provider 用哪家服务商的搜索；"" = 自动（优先主服务商，不支持再回落）
    · model    搜索模型名（服务商下拉定了地址和密钥，模型名单独填）
    """
    d = dict(prev or {})
    if not isinstance(s, dict):
        return d
    if "enabled" in s:
        v = s["enabled"]
        d["enabled"] = (v if isinstance(v, bool)
                        else _s(v).strip().lower() not in ("", "0", "false", "no", "off"))
    for k in ("provider", "model", "base_url"):
        if k in s:
            d[k] = _s(s[k]).strip()
    if "timeout" in s:
        d["timeout"] = _as_int(s["timeout"], d.get("timeout", 45), 5, 300)
    # 备选链是新增子键，必须显式透传（本函数是白名单，不写就会在读路径被滤掉 -> 界面永远显示不出来）
    if isinstance(s.get("chain"), list):
        d["chain"] = [x for x in s["chain"] if isinstance(x, dict)][:8]
    return d


def _save_ai_settings(cfg, data: dict, changed_aux=None, only_ttfb=False) -> Path:
    """原子写（先写 .tmp 再 replace），避免 bot.py 正好读到半截文件。

    **一律写新格式**（providers 列表）——旧格式读进来就已经在内存里迁移好了，
    保存一次即完成迁移。
    """
    path = _ai_settings_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    provs = [_norm_provider(p) for p in (data.get("providers") or []) if isinstance(p, dict)]
    provs = [p for p in provs if p["id"] or p["base_url"] or p["models"]]
    clean = {
        "providers": provs,
        "active_provider": _s(data.get("active_provider")),
        "active_model": _s(data.get("active_model")),
        "reasoning_effort": _s(data.get("reasoning_effort")),
        "temperature": _as_float(data.get("temperature"), 0.9, 0.0),
        "max_tokens": _as_int(data.get("max_tokens"), 0, 0),
        "image_temperature": _as_float(data.get("image_temperature"), 0.2, 0.0),
        "image_max_tokens": _as_int(data.get("image_max_tokens"), 800, 1),
        "search": _norm_search(data.get("search"), {}),
        # 🔴 task-143：**这个 clean 是固定键集** —— 加字段别忘了它（我就是漏了两处：
        #    读的 _load_ai_settings 和这里，两处都漏 -> 文件里配了 aux 也读不回、存不下）。
        #    跟 task-136 同一个坑：Save 用固定键集重建整个文件 -> 新字段静默消失。
        "aux": _norm_aux(data.get("aux"), data)[0],
    }
    # 🔴 task-144：写盘也**不能只写这十个键** —— 否则"读回来了、写盘又丢"。
    #    data 里出现的其它顶层键（含 failover、以及以后任何新字段）原样带上；
    #    已知键仍以上面 clean 里的规整值为准（不被覆盖）。
    for _k, _v in (data or {}).items():
        if _k not in clean and _k not in _LEGACY_TOP_KEYS:
            clean[_k] = _v
    # 只写新格式。brain.py 已支持 providers[] + active_provider（Lead 2026-09-20 确认），
    # 过渡期的旧字段镜像（provider/models）已按 Lead 要求删除。
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
    os.replace(str(tmp), str(path))
    # 文案在 aux_chain.save_log_line（changed_aux 非空 -> 只报那一个功能，见该函数注释）
    log.info("%s", save_log_line(path, len(provs), clean["active_provider"], clean["active_model"],
                                 clean["reasoning_effort"] or "不声明", clean, changed_aux, only_ttfb=only_ttfb))
    return path


# 🔴 中6（性能审计）：/api/stickers p50 176ms —— 每次重读 255KB JSON。
#    这个缓存按**文件 mtime** 命中（文件没变就不重读）；⚠️ 只缓存解析结果，不改返回结构。
_STICKER_JSON_CACHE: dict = {}     # fname -> (mtime, 解析后的对象)


def _mask_key(key: str) -> str:
    """api_key 只回打码串，绝不把明文吐回前端。"""
    key = _s(key)
    if not key:
        return ""
    return "****" + key[-4:] if len(key) >= 4 else "****"


def _ai_effective(cfg) -> tuple:
    """当前**生效**的 (model, base_url, source, reasoning_effort)。

    网页里保存过就用 data/ai_settings.json 的值（bot.py 也优先读它），
    否则回落 config.yaml —— 避免"网页换了模型、仪表盘还显示旧名字"。
    """
    cur = _load_ai_settings(cfg)
    file_exists = _ai_settings_path(cfg).is_file()
    p = _active_provider(cfg, cur)
    model = _s(cur.get("active_model")) or _s(_cfg_get(cfg, "ai", "model", default=""))
    base = _s(p.get("base_url")) or _s(_cfg_get(cfg, "ai", "base_url", default=""))
    src = "data/ai_settings.json" if (file_exists and _s(cur.get("active_model"))) else "config.yaml"
    return model, base, src, _s(cur.get("reasoning_effort"))


def _provider_view(p: dict, cfg=None) -> dict:
    """给前端的服务商视图 —— api_key 一律打码，并附模型能力摘要。

    · models      = 已启用列表**原样**（弹窗勾选状态 / 保存要用，不能在这里删）
    · usable_models = 已启用 **且** 远端仍返回的模型（前端所有模型下拉只认这个）
    · missing_models = 已启用但厂商列表里已经没有的（前端标红提示用）
    """
    models = [m for m in (p.get("models") or []) if m.get("added", True)]
    split = (_split_provider_models(cfg, p) if cfg is not None
             else {"models": models, "missing_models": [], "catalog_known": False,
                   "catalog_count": 0, "catalog_fetched_at": 0, "catalog_age_sec": None})
    usable = split["models"]
    key = _s(p.get("api_key"))
    return {
        "id": _s(p.get("id")),
        "name": _s(p.get("name")),
        "base_url": _s(p.get("base_url")),
        "protocol": _s(p.get("protocol")),
        "enabled": bool(p.get("enabled", True)),
        "api_key_configured": bool(key),
        "api_key_masked": _mask_key(key),          # "****abcd"，永远不是明文
        "model_count": len(models), "ttfb_timeout": p.get("ttfb_timeout"),   # 服务商级首字节超时（前端显示实际值要用）
        "enabled_model_count": sum(1 for m in models if m.get("enabled", True)),
        "usable_model_count": len(usable),
        "missing_model_count": len(split["missing_models"]),
        "catalog_known": split["catalog_known"],
        "catalog_count": split["catalog_count"],
        "catalog_fetched_at": split["catalog_fetched_at"],
        "catalog_age_sec": split["catalog_age_sec"],
        "usable_models": usable,
        "missing_models": split["missing_models"],
        "capabilities": {
            "vision": any(m.get("vision") for m in models),
            "tool_calls": any(m.get("tool_calls") for m in models),
            "reasoning": any(m.get("reasoning") for m in models),
        },
        "models": models,
    }


PROBE_KV_KEY = "search_probe_cache"


def _probe_cache_read(cfg) -> dict:
    """读探测缓存（存在 store 的 kv 表里，web_tools 写的）。读不到就 {}。"""
    try:
        db = _s(_cfg_get(cfg, "store", "db_path", default="")) or str(BASE_DIR / "data" / "bot.db")
        from storage.store import Store
        with Store(db) as s:
            raw = s.kv_get(PROBE_KV_KEY, "") or ""
        d = json.loads(raw) if raw.strip().startswith("{") else {}
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _search_support(cache: dict, opts: list) -> dict:
    """按服务商汇总探测结果 —— **不硬编码任何一家行不行**。

    探测记录是按 (base_url, model) 存的（同一家不同模型结论可能不同），
    所以判定规则是：这家**有没有过任意一次成功**。
        · 有成功            -> supported=True  （支持）
        · 有记录但全失败    -> supported=False （下拉里标「不支持搜索」）
        · 没有任何记录      -> supported=None  （**不表态**，不能因为没探过就说人家不行）
    """
    by_url: dict = {}
    for k, v in (cache or {}).items():
        if not isinstance(v, dict):
            continue
        url, _, model = str(k).partition("|")
        rec = by_url.setdefault(url.rstrip("/"),
                                {"has_record": False, "any_ok": False,
                                 "tested_at": 0, "ok_models": []})
        rec["has_record"] = True
        rec["tested_at"] = max(rec["tested_at"], int(v.get("ts") or 0))
        if v.get("ok"):
            rec["any_ok"] = True
            if model and model not in rec["ok_models"]:
                rec["ok_models"].append(model)
    out = {}
    for o in opts:
        rec = by_url.get(str(o.get("base_url") or "").rstrip("/"), {})
        has = bool(rec.get("has_record"))
        ts = int(rec.get("tested_at") or 0)
        out[o["id"]] = {
            "has_record": has,
            "any_ok": bool(rec.get("any_ok")),
            "supported": (None if not has else bool(rec.get("any_ok"))),
            "tested_at": ts,
            "tested_at_text": (time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else ""),
            "ok_models": list(rec.get("ok_models") or []),
        }
    return out


TAG_SEP = re.compile(r"[/,，、;；|｜\s]+")


def _kb_tags(row) -> list:
    """一条知识的 tags 拆成多个「大块」名。

    tags 里可能有 甲/乙 这种斜杠分隔的多值（一个条目跨两块，是正常的），
    所以按常见分隔符拆开去重 —— 前端按块筛选才能匹配到跨块的条目。
    """
    raw = _s((row or {}).get("tags"))
    if not raw:
        return []
    out: list = []
    for t in TAG_SEP.split(raw):
        t = t.strip()
        if t and t not in out:
            out.append(t)
    return out


def _search_view(cur: dict, views: list, cfg) -> dict:
    """给前端「搜索」块用的数据：当前设置 + 可选服务商 + 实际会走谁 + 各家搜索支持情况。"""
    s = dict(cur.get("search") or {})
    # 搜索模型下拉也只认「已启用且厂商仍返回」的 usable_models（与主表格下拉同一口径）
    opts = [{"id": v["id"], "name": v["name"], "base_url": v["base_url"],
             "models": [m["id"] for m in (v.get("usable_models") or [])
                        if m.get("enabled", True)]}
            for v in views]
    # 🔴 2026-09-30 性能修复（审计 data/tmp/audit2/perf.md 低 3）：这两句原来写在 for 里 ——
    #    _probe_cache_read 每次都会 with Store(db) 新建一个连接（一次完整 _init_schema，

    #    探测缓存和"这家支不支持搜索"跟具体哪一家无关，提到循环外只做一次，结果完全一样。
    _sup = _search_support(_probe_cache_read(cfg), opts)
    for o in opts:
        o.update(_sup.get(o["id"]) or {})
    by_id = {o["id"]: o for o in opts}
    ap = _s(cur.get("active_provider"))
    pid = _s(s.get("provider"))
    chosen = by_id.get(pid) or {}
    main = by_id.get(ap) or {}
    return {
        "enabled": bool(s.get("enabled", True)),
        "provider": pid,                       # "" = 自动
        "unsupported_count": sum(1 for o in opts if o.get("supported") is False),
        "model": _s(s.get("model")),
        "base_url": chosen.get("base_url") or _s(s.get("base_url")) or main.get("base_url") or "",
        "timeout": _as_int(s.get("timeout", 45), 45, 5, 300),
        "options": opts,                       # 下拉选项（含"自动"由前端加）
        # 供界面显示"实际会走谁"：自动 = 优先主服务商，探测不支持才回落
        "auto_main_provider": main.get("name") or "",
        "auto_main_model": _s(cur.get("active_model")),
        "effective_hint": (
            "自动：优先用主服务商（%s / %s）的搜索，探测不支持时回落到「%s / %s」"
            % (main.get("name") or "—", _s(cur.get("active_model")) or "—",
               chosen.get("name") or _s(s.get("base_url")) or "未指定",
               _s(s.get("model")) or "—")
            if not pid else
            "固定用「%s / %s」" % (chosen.get("name") or pid, _s(s.get("model")) or "—")
        ),
        # 🔴 2026-10-06（过期文案修复，用户点名）：以前写「已开启 enable_thinking=false 省一半」——
        #    默认策略现在是 **native（不发任何平台参数、模型自带联网）**，那句话对 native 是错的。
        "cost_hint": ("一次搜索约 2000~6900 tokens（比普通回复贵 4~12 倍）；"
                      "native 策略不发平台参数（模型自带联网）；"
                      "只有回落到 enable_search 那家才会带 enable_thinking=false"),
    }


def _norm_aux(raw, data: dict, *, validate: bool = False) -> tuple:
    """把 aux 归一成契约形状（task-143）：{summary:{provider,model,fallback_to_main}, digest:{...}}。

    · provider 空串 = 跟主家（默认）· model 空 = 用那家第一个模型
    · validate=True（PUT 时）：provider 必须是 providers 里**存在且启用**的，否则报错（返回 err）
    返回 (归一后的 dict, 错误说明 or "")
    """
    provs = {str(p.get("id")): p for p in (data.get("providers") or [])
             if isinstance(p, dict)}
    src = raw if isinstance(raw, dict) else {}
    out = {}
    for k in ("summary", "digest", "plan", "toolplan", "memory"):
        c = src.get(k)
        c = c if isinstance(c, dict) else {}
        pid = _s(c.get("provider")).strip()
        _cleared = False       # 这一项因为"服务商已停用/不存在"被清空 -> 连 chain/model 一起清
        if validate and pid:
            p = provs.get(pid)
            # 🔴 2026-11-19（用户）：**停用/找不到的服务商不该让整张卡保存失败** ——

            #    「定时」卡怎么存都失败）。现在：静默清空 = 跟主家，并记一条 warning。
            if p is None:
                log.warning("aux.%s.provider=%r 不在列表里 -> 清空（跟主家）", k, pid)
                pid, _cleared = "", True
            elif p.get("enabled") is False:
                log.warning("aux.%s.provider=%r 已停用 -> 清空（跟主家）", k, pid)
                pid, _cleared = "", True
        # 🔴 task-145：第三种模式 —— mode="chain" = **跟故障转移顺序**（一开始就按链轮询）
        mode = _s(c.get("mode")).strip().lower()
        if validate and mode and mode != "chain":
            return {}, "aux.%s.mode=%r 不认识（只支持 空 或 chain）" % (k, mode)
        # 🔴 2026-10-09：**自定义链**（这个任务按哪几家依次试）—— 原样保留 + 校验。
        #    以前这里只留 4 个固定键 -> 任何新键（比如 chain）都会被网页保存悄悄抹掉。
        chain = []
        _drop = []          # 被剔除的链成员（停用/找不到）：只 warning，不 400
        _cin = c.get("chain")
        if isinstance(_cin, list):
            # P4/#2（mutation 审计）：**先剔空项再截断** —— 原来 [:8] 先切，8 个空占位行
            # 会把用户真正填的那家在**保存时**就丢掉（落盘前没了，brain 侧修好也看不到）。
            _cin = [x for x in _cin
                    if (isinstance(x, str) and x.strip())
                    or (isinstance(x, dict) and str(x.get("provider") or "").strip())]
            for _it in _cin[:8]:
                if isinstance(_it, str):                       # 兼容简写 "服务商/模型"
                    _pid2, _, _mid2 = _it.partition("/")
                elif isinstance(_it, dict):
                    _pid2, _mid2 = _s(_it.get("provider")), _s(_it.get("model"))
                else:
                    continue
                _pid2, _mid2 = _pid2.strip(), (_mid2 or "").strip()
                if not _pid2:
                    continue
                # 2026-10-09（第二轮交叉验证·阻塞）：原来只按 id 查，而手配/脚本写入的 chain
                #   常用服务商名字（wb 反代）-> 网页上任何一次带 aux 的保存都 400，
                #   连 temperature/max_tokens 一起丢，用户还无法自救。
                #   现在：按 id 或 name 解析、归一成 id 落盘（与 kb_plan._find_provider 同口径）；
                #   找不到 / 已停用的**剔除**，不再 400 卡死整个保存。
                _p2 = None
                for _cand in (data.get("providers") or []):
                    if isinstance(_cand, dict) and _pid2 in (str(_cand.get("id") or ""),
                                                            str(_cand.get("name") or "")):
                        _p2 = _cand
                        break
                if _p2 is None:
                    _drop.append("%s（不在服务商列表里）" % _pid2)
                    continue
                if _p2.get("enabled") is False:
                    _drop.append("%s（已停用）" % _pid2)
                    continue
                chain.append({"provider": str(_p2.get("id") or _pid2), "model": _mid2, **({"timeout": chain_tmo(_it)} if chain_tmo(_it) else {})})
        if _drop:
            try:
                log.warning("aux.%s.chain 剔除 %d 项（停用/找不到，保存不再 400）：%s",
                                 k, len(_drop), "、".join(_drop))
            except Exception:                                      # noqa: BLE001
                pass
        if _cleared:

            chain = []
        out[k] = {"provider": pid,
                  "model": "" if _cleared else _s(c.get("model")).strip(),
                  "mode": "chain" if mode == "chain" else "",
                  "fallback_to_main": bool(c.get("fallback_to_main", True)),
                  "chain": chain, "default_timeout": min(_as_float(c.get("default_timeout"), 0.0, 0.0), 300.0)}
    return out, ""


# 🔴 task-154：手改摘要的长度上限（和知识库那条的量级一致；别让它撑爆 prompt）
_SUMMARY_MAX = 8000


def _aux_resolved(cfg, cur: dict) -> dict:

    out: dict = {}
    try:
        import llm.brain as _brain  # 复用同一个解析（别在前端/后端各写一遍）
        provs = cur.get("providers") or []
        ai = (cfg or {}).get("ai") or {}
        for key in ("summary", "digest", "plan", "toolplan", "memory"):
            legacy_url = _s(ai.get("summary_base_url")) or _s(ai.get("base_url"))
            legacy_key = _s(ai.get("summary_api_key")) or _s(ai.get("api_key"))
            legacy_model = _s(ai.get("summary_model")) or _s(ai.get("model"))
            a = _brain.resolve_aux(cur, key, base_url=legacy_url,
                                   api_key=legacy_key, model=legacy_model)
            url = _s(a.get("base_url")).rstrip("/")
            hit = next((p for p in provs if isinstance(p, dict)
                        and _s(p.get("base_url")).rstrip("/") == url), None)
            if a.get("mode") == "chain":
                # 🔴 task-145：mode=chain -> 界面显示「跟故障转移顺序」，并给**链头**
                #    （用户问"第一个模型是什么意思"就靠它解释：链头用哪家哪个模型）。
                _act = _s(cur.get("active_provider"))
                _hp = next((p for p in provs if isinstance(p, dict)
                            and _s(p.get("id")) == _act), None)
                _hm = _s(cur.get("active_model"))
                if not _hm and _hp:
                    _hm = _s((((_hp.get("models") or [{}])[0]) or {}).get("id"))
                out[key] = {"provider_id": _s((_hp or {}).get("id")),
                            "provider_name": "跟故障转移顺序",
                            "model": "（按链轮询，各家用自己的模型）",
                            "base_url": "",
                            "source": "chain",
                            "chain_head": {"provider_name": _s((_hp or {}).get("name")),
                                           "model": _hm},
                            "fallback_to_main": False}
                continue
            out[key] = {"provider_id": _s((hit or {}).get("id")),
                        "provider_name": (_s((hit or {}).get("name"))
                                          or _s(a.get("label")).split("｜")[0]),
                        "model": _s(a.get("model")),
                        "base_url": _s(a.get("base_url")),
                        "source": "aux" if a.get("configured") else "config",
                        "fallback_to_main": bool(a.get("fallback_to_main", True))}
    except Exception as e:                                     # noqa: BLE001
        log.warning("算 aux_resolved 失败（前端退回显示未配置）：%s", e)
    return out


def _ai_settings_view(cfg) -> dict:
    """新格式（providers 列表）+ 两个兼容字段（provider/models = 当前服务商）。"""
    cur = _load_ai_settings(cfg)
    path = _ai_settings_path(cfg)
    provs = cur.get("providers") or []
    ap = _s(cur.get("active_provider"))
    active = _s(cur.get("active_model"))
    views = [_provider_view(p, cfg) for p in provs]
    cur_view = next((v for v in views if v["id"] == ap), views[0] if views else None)
    # 当前模型可能不属于当前服务商（切了服务商没切模型）—— 也找一下，别显示成"未知"
    info = next((dict(m, provider_id=v["id"], provider_name=v["name"])
                 for v in views for m in v["models"] if m.get("id") == active), None)
    return {
        "providers": views,
        "active_provider": ap,
        "active_provider_info": cur_view,
        "active_model": active,
        "active_model_info": info,
        "reasoning_effort": _s(cur.get("reasoning_effort")), "ttfb_timeout": _as_float(cur.get("ttfb_timeout"), 0.0, 0.0), "ttfb_timeout_effective": _as_float(_cfg_get(cfg, "ai", "ttfb_timeout", default=0.0), 0.0, 0.0), "aux_effective_defaults": aux_eff_defaults(cur, cfg),
        "reasoning_efforts": list(REASONING_EFFORTS),
        "temperature": cur["temperature"],
        "max_tokens": cur["max_tokens"],
        "image_temperature": cur["image_temperature"],
        "image_max_tokens": cur["image_max_tokens"],
        "search": _search_view(cur, views, cfg),
        # 🔴 task-143：辅助任务（滚动摘要 / 群成员动态）各自用哪家 —— 前端要能读能改
        "aux": _norm_aux(cur.get("aux"), cur)[0],
        # 🔴 d-web 要的契约：界面要能写「跟配置（wb 反代 / deepseek-v4.1-flash）」
        "aux_resolved": _aux_resolved(cfg, cur),
        "settings_file": str(path),
        "settings_file_exists": path.is_file(),
        # ---- 兼容旧前端/旧断言 ----
        "provider": cur_view,
        "models": (cur_view or {}).get("models", []),
    }


# ================================================================= 群与知识条目汇总
def _main_gid(cfg, fallback: str = "") -> str:

    for g in _bot_groups(cfg):
        if not g.get("sandbox"):
            return g["id"]
    return fallback


def _group_name(gid, alias: str = "") -> str:

    gid = _s(gid).strip()
    if not gid:
        return _s(alias)
    try:
        return _group_names.resolve(gid, fallback=alias)
    except Exception as exc:                              # noqa: BLE001 - 页面不能被群名拖垮
        log.warning("解析群名失败（回退 alias/ID）：%s: %s", type(exc).__name__, exc)
        return _s(alias) or gid


def _group_scope(cfg) -> dict:
    """**当前账号的群**唯一权威视图（2026-10-17 群列表串号修复）。

    优先级：accounts.json 的 account.groups > config.<alias>.yaml 的 bot.groups >
    config.yaml 的 bot.groups；没有账号上下文 -> 回落旧行为（scoped=False）。
    实现与说明见 accounts/group_authority.py；这里只做「绝不拖垮页面」的兜底。
    """
    from accounts import group_authority
    try:
        return group_authority.resolve(cfg)
    except Exception as e:                                     # noqa: BLE001 - 页面不能因为群范围 500
        log.warning("解析当前账号群范围失败（回落旧行为）：%s: %s", type(e).__name__, e)
        try:
            groups = group_authority.legacy_groups(cfg)
        except Exception:                                      # noqa: BLE001
            groups = []
        return {"account_id": "", "scoped": False, "source": "global",
                "groups": groups, "ids": [g["id"] for g in groups]}


def _bot_groups(cfg) -> list[dict]:

    scope = _group_scope(cfg)
    out: list[dict] = []
    for g in scope.get("groups") or []:
        gid = _s(g.get("id")).strip()
        if not gid or any(x["id"] == gid for x in out):
            continue
        alias = _s(g.get("label")).strip()
        out.append({"id": gid, "label": _group_name(gid, alias), "alias": alias,
                    "sandbox": bool(g.get("sandbox"))})
    return out


def _main_group_id(cfg) -> str:
    """主群 = 配置里的第一个群（bot.py 也按这个顺序取默认群）。"""
    gs = _bot_groups(cfg)
    return gs[0]["id"] if gs else ""


def _known_groups(store, cfg) -> list[str]:
    """当前账号已知的群 ID：账号群范围 + store.groups()（**按账号范围过滤**）。

    冻结接口里没有"列出所有群"的方法，所以只能靠配置 + 加法接口来补。
    🔴 2026-10-17：有账号上下文时，store.groups() 里当前账号不在的群**一律丢弃** ——
       管理台任何群列表（groups/summary/kb/status）都从本函数拿 ID，这里是统一闸口。
    没有账号上下文 -> 旧行为（store.groups() 原样并入）。
    """
    scope = _group_scope(cfg)
    ids: list[str] = []
    for g in _bot_groups(cfg):
        if g["id"] not in ids:
            ids.append(g["id"])
    scoped = bool(scope.get("scoped"))
    allowed = set(ids)
    extra = getattr(store, "groups", None)
    if callable(extra):
        try:
            for g in extra() or []:
                g = _s(g.get("group_id") if isinstance(g, dict) else g)
                if not g or g in ids:
                    continue
                if scoped and g not in allowed:      # 不在当前账号的群里 -> 隐藏
                    continue
                ids.append(g)
        except Exception as e:  # noqa: BLE001
            log.warning("store.groups() 调用失败（忽略）：%s", e)
    return ids


def _kb_categories(store, cfg) -> list[str]:

    fn = getattr(store, "kb_categories", None)
    if callable(fn):
        try:
            got = fn([""] + _known_groups(store, cfg))
            if got is not None:
                return [c for c in (_s(x) for x in got) if c]
        except Exception as e:  # noqa: BLE001 - 分类名不值得让整个列表接口 500
            log.warning("store.kb_categories 失败，退回 _kb_all：%s", e)
    out: list[str] = []
    for r in _kb_all(store, cfg):
        c = _s(r.get("category"))
        if c and c not in out:
            out.append(c)
    return out


def _kb_scope(cfg) -> dict:
    """**当前账号的知识库范围**（2026-10-17 Bug B：知识库不能显示账号没加入的群）。

    数据源和群列表同一个权威：accounts.group_authority（accounts.json > 账号配置 >
    全局配置）；没有账号上下文时 scoped=False = 旧行为（全部群）。
    返回：account_id / display_name / scoped / source / groups / ids / sandbox_ids。
    """
    scope = _group_scope(cfg)
    acct = _s(scope.get("account_id"))
    # 🔴 任务 B：显示名统一走 accounts.resolve_display_name（display_name > config > id）
    display = _account_display_name(acct, cfg) if acct else ""
    groups = []
    for g in scope.get("groups") or []:
        gid = _s(g.get("id"))
        if not gid or any(x["id"] == gid for x in groups):
            continue

        #    这里以前直接用配置 label —— 群改名后「知识库」页仍显示旧别名。
        groups.append({"id": gid, "label": _group_name(gid, _s(g.get("label"))),
                       "sandbox": bool(g.get("sandbox"))})
    return {
        "account_id": acct,
        "display_name": display or acct,
        "scoped": bool(scope.get("scoped")),
        "source": _s(scope.get("source")) or "global",
        "groups": groups,
        "ids": [g["id"] for g in groups],
        "sandbox_ids": [g["id"] for g in groups if g["sandbox"]],
    }


def _kb_row_allowed(row, scope) -> bool:
    """一条知识是否在账号范围内：全局条目永远可见；群专属条目只在该账号的群里可见。

    scope 为空 / scoped=False -> 旧行为（全部可见）。这是**统一闸口**：列表、分层、
    单条详情、批量操作都过它，避免只在某个视图漏过滤（两套读者 = 状态两个源）。
    """
    if not isinstance(row, dict):
        return False
    if not isinstance(scope, dict) or not scope.get("scoped"):
        return True
    gid = _s(row.get("group_id"))
    return (not gid) or gid in set(scope.get("ids") or ())


def _kb_all(store, cfg) -> list[dict]:

    fn = getattr(store, "kb_list", None)
    if not callable(fn):
        return []
    scope = _kb_scope(cfg)
    seen, out = set(), []
    for gid in [""] + _known_groups(store, cfg):
        try:
            rows = fn(gid, None, False) or []
        except Exception as e:  # noqa: BLE001
            log.warning("kb_list(%s) 失败（忽略）：%s", gid or "全局", e)
            continue
        for r in rows:
            if not _kb_row_allowed(r, scope):
                continue
            key = r.get("id")
            if key is None:
                key = (r.get("group_id"), r.get("category"), r.get("title"))
            if key in seen:
                continue
            seen.add(key)
            out.append(r)
    return out


# 批量操作文案：**只在这里定义一处** —— GET /api/kb 会把它回传给前端，
# 前端确认框直接显示这段字，避免"前端自己编一套、跟后端不一致"。
KB_BULK_ACTIONS = ("delete", "enable", "disable")


def _kb_bulk_note(action: str) -> str:
    return {
        "delete": "删除不可逆；而且下次重跑 build_kb.py 会把 extracted 的条目重新挖出来 —— 拿不准就用停用",
        "enable": "已启用（重新参与检索）",
        "disable": "已停用（不参与检索，随时可以再启用）",
    }.get(_s(action), "")


def _kb_bulk_notes() -> dict:
    return {a: _kb_bulk_note(a) for a in KB_BULK_ACTIONS}


# ================================================================= 人设播种
def _seed_persona(store, cfg) -> None:

    try:
        from prompts import persona_store
        persona_store.bootstrap(kv_get=getattr(store, "kv_get", None),
                                kv_set=getattr(store, "kv_set", None), logger=log)
    except Exception as e:                                     # noqa: BLE001
        log.warning("人设引导失败（不影响机器人）：%s: %s", type(e).__name__, e)


# （2026-10-06：原 _seed_memory_criteria 已删 —— 记忆标准不再走 kv，
#    自定义=data/memory_criteria.txt、出厂基线=defaults/memory_criteria.md，均由 learn 现读。）


# ============================================================ Host 白名单（DNS rebinding 防线）
# 🔴 安全审计 S1（严重）：管理台只绑 127.0.0.1 **挡不住 DNS rebinding** ——

#    JS 可以直接 GET /api/messages 读光群聊、PUT /api/ai/settings 改 base_url、POST /api/control/stop。

#    服务端把攻击者的域名当合法 Host 照常服务，这是那条链成立的关键。
#    => 这里用 starlette 自带的 TrustedHostMiddleware：**非白名单 Host 一律 400**。
#
# ⚠️ 白名单必须给 Tailscale 留位置（用户从手机访问：README「远程访问」= http://100.64.1.25:8787），
#    而且 Tailscale 网卡可能是在机器人启动**之后**才上线 —— 所以放行的是 **100.64.0.0/10 整段**，
#    不是某个写死的 IP（写死会"今天能用、明天 400"）。
# ⚠️ 不开放任何域名通配（`*.ts.net` 也不行）：攻击者自己起一个 tailnet 域名就能再来一次 rebinding。
_HOST_GUARD_NETS = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "::1/128",                 # 回环
    "100.64.0.0/10",                          # CGNAT == Tailscale 的地址段
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",   # 局域网
    "169.254.0.0/16", "fe80::/10",            # 链路本地
    "fc00::/7",                               # ULA
))


def _is_private_ip_host(host: str) -> bool:
    """Host 是不是「私网/回环 IP 字面量」（100.x 的 Tailscale、192.168.x、127.0.0.1…）。

    安全说明：放行私网 IP **不给 DNS rebinding 开口子** —— 攻击者没法让浏览器把
    Host 写成与页面域名不同的其它 IP（Host 由浏览器按用户访问的地址填，跨域改不了）。
    """
    h = str(host or "").strip().strip("[]")
    if not h:
        return False
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    return any(ip in net for net in _HOST_GUARD_NETS)


def _strict_host_name(raw: str) -> str:
    """Host 头 -> 主机名（**严格**：端口必须是纯数字才切）。

    ⚠️ starlette 自带的是 `host.split(":")[0]` —— 对 `127.0.0.1:8787.evil.com` 会取出
       `127.0.0.1` 从而**放行**（本文件回归里抓到过）。这里只在端口全为数字时切端口，
       否则整串当域名（那种串永远不会命中白名单）。
    """
    h = str(raw or "").strip().lower()
    if not h:
        return ""
    if h.startswith("["):                       # IPv6 字面量 [::1]:8787
        end = h.find("]")
        return h[1:end] if end > 0 else h
    if ":" in h:
        name, _sep, port = h.rpartition(":")
        return name if port.isdigit() else h
    return h


def _in_test_process() -> bool:
    """当前是不是测试进程（判据与 prompt_log 同一套：pytest / test_*.py 这类 argv0）。

    只用来决定**要不要放行 TestClient 的默认 Host「testserver」** —— 生产进程（argv0=bot.py）
    永远拿不到这一条。
    """
    if "pytest" in sys.modules:
        return True
    argv0 = str((sys.argv or [""])[0] or "").replace(chr(92), "/")
    name = argv0.rsplit("/", 1)[-1].lower()
    return name.startswith(("test_", "check_", "dbg", "debug", "probe_", "tmp", "try_"))


def _trusted_hosts(cfg) -> list:

    out = ["127.0.0.1", "localhost", "::1", "[::1]"]
    host_cfg = str(_cfg_get(cfg, "web", "host", default="") or "").strip()
    if host_cfg and host_cfg not in ("0.0.0.0", "::", "[::]", "*"):
        out.append(host_cfg)
    try:
        hn = socket.gethostname()          # 用计算机名访问（http://我的电脑:8787）也要能用
    except OSError:
        hn = ""
    if hn:
        out.append(hn)
    extra = _cfg_get(cfg, "web", "trusted_hosts", default=None)
    if isinstance(extra, (list, tuple)):
        out.extend(str(x).strip() for x in extra if str(x).strip())
    elif isinstance(extra, str) and extra.strip():
        out.extend(x.strip() for x in extra.split(",") if x.strip())
    if _in_test_process():
        out.append("testserver")           # TestClient 的默认 Host（只在测试进程放行）
    seen, uniq = set(), []
    for h in out:
        h = str(h).strip().lower()
        if h and h not in seen:
            seen.add(h)
            uniq.append(h)
    return uniq


class HostGuardMiddleware(TrustedHostMiddleware):


    def __init__(self, app, allowed_hosts=None, private_ip_ok: bool = True, **kw):
        super().__init__(app, allowed_hosts=allowed_hosts, **kw)
        self.private_ip_ok = bool(private_ip_ok)

    async def __call__(self, scope, receive, send):
        if self.allow_any or scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        # ⚠️ 这里**自己判**、不转发给 super()：super 用 `host.split(":")[0]`，

        name = _strict_host_name(Headers(scope=scope).get("host", ""))
        ok = False
        if name:
            if self.private_ip_ok and _is_private_ip_host(name):
                ok = True
            else:
                for pattern in self.allowed_hosts:
                    if name == pattern or (pattern.startswith("*") and name.endswith(pattern[1:])):
                        ok = True
                        break
        if ok:
            await self.app(scope, receive, send)
            return
        await PlainTextResponse("Invalid host header", status_code=400)(scope, receive, send)


# ================================================================= 应用
def create_app(store, brain, cfg, reader=None) -> FastAPI:
    """建 FastAPI 应用。store/brain/cfg 由 bot.py 传进来，这里不自己 new。

    reader：当前读通道（可选；/api/status 的 reader_backend 从这里取）。
            默认 None = 独立测试台/没有机器人进程时按 alpha 展示。
    """
    app = FastAPI(
        title="微信群 AI 机器人 · 管理台",
        description="知识库 / 人设 / 群成员 / 最近消息 / 运行日志 / 用量（只监听 127.0.0.1）",
        version="1.1",
    )


    #    （散在根目录的旧图挪进 group/；索引 index.json 的 file 是纯文件名，不用改）。
    try:
        from expression.stickers import migrate_group_images as _migrate_group_images
        _migrate_group_images(_stickers_dir(cfg))
    except Exception as _e:                                     # noqa: BLE001
        log.warning("群友表情归档失败（不影响启动）：%s", _e)

    # ⚠️ 任何**写成功**的请求都要让 /api/status 与 /api/groups 的缓存失效 ——
    #    否则用户改完知识/表情，仪表盘还会显示旧数字（回归里就抓到过这种"读到陈旧值"）。
    #    放在中间件里统一处理，比在每个写端点里手动调一遍可靠。
    @app.middleware("http")
    async def _invalidate_resp_cache(request, call_next):
        resp = await call_next(request)
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and resp.status_code < 400:
            with _CACHE_LOCK:
                # P4-A（2026-10-01）：路由那边用的是**带 app 身份**的缓存键（routers/_shared.ck）——
                # 两边都要清，否则写成功之后仪表盘还是旧数字。旧的裸键也留着（向后兼容）。
                for _k in ("status", "groups"):
                    _RESP_CACHE.pop(_k, None)
                    _RESP_CACHE.pop(_shared.ck(request.app, _k), None)

        #    浏览器走"启发式缓存" -> 点【刷新】时请求**根本没发出去**（读的是缓存里的旧数据），
        #    用户以为刷新没用。这里对所有 /api/ 统一回 no-cache
        #    （= 每次都带 ETag/Last-Modified 校验，没变就 304，开销极小）。
        # ⚠️ 三个例外：
        #   ① /api/stickers/<md5>/image —— 内容**按 md5 寻址、永不改变**，缓存它是对的
        #      （否则一屏 60 张表情每次都要回源）。
        #   ② /api/media?ref=<md5> —— 同理（2026-12-07）：图片按 md5 寻址、永不改变；
        #      不豁免的话浏览器每次刷新/切标签都会重发请求，后端就要**重新解密一遍**

        #   ③ 静态资源（/js/**、/css/**）不在 /api/ 下，走 task-96 的版本号机制，这里不碰。
        path = request.url.path
        if path.startswith("/api/") and "/image" not in path and not path.startswith("/api/media"):
            resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        return resp

    # 🔴 安全审计 S1：Host 白名单 —— 非白名单 Host 一律 400（DNS rebinding 主链就断在这）。
    #    ⚠️ 顺序：add_middleware 是**插到最外层**（最后加的跑得最早），所以必须放在上面那个
    #       @app.middleware("http") 之后 —— Host 不合法时连缓存中间件都不进。
    #    ⚠️ 这不是鉴权层：用户的使用方式一个字都没变（浏览器访问 127.0.0.1/localhost/
    #       Tailscale IP 照常），只是把"顶别人的域名"这条路堵死。
    app.add_middleware(HostGuardMiddleware, allowed_hosts=_trusted_hosts(cfg),
                       www_redirect=False)

    app.state.store = store
    app.state.brain = brain
    app.state.cfg = cfg or {}
    app.state.reader = reader          # 读通道（可观测：/api/status reader_backend）
    app.state.host = _s(_cfg_get(cfg, "web", "host", default=DEFAULT_HOST))
    app.state.port = _as_int(_cfg_get(cfg, "web", "port", default=DEFAULT_PORT), DEFAULT_PORT)

    # ---- 公共工具后端接线（阶段 7）----
    # 独立起管理台时没有 bot 的启动链路，这里补一次（幂等）。只有 store 时 kb/summary
    # 会绑定；search 需要 brain，保持 fail-closed。异常不拖垮页面。
    try:
        from app import tool_backends as _tool_backends
        _tb = _tool_backends.bind_default_backends(store=store, brain=brain, cfg=cfg)
        if _tb.get("bound") or _tb.get("rebound"):
            log.info("🧰 公共工具后端（webapp）：%s", _tb.get("summary"))
    except Exception as e:                                         # noqa: BLE001
        log.warning("公共工具后端接线失败（不影响管理台）：%s: %s", type(e).__name__, e)

    # 看门狗配置：web.stop_on_close 已弃用（页面关闭不再停；有效值恒 False），
    # 只记录 requested 供状态展示。WXBOT_TEST=1 会在状态里标 test_mode。
    wd = apply_watchdog_config(_WATCHDOG, cfg)

    _seed_persona(store, cfg)

    # 🔴 P4-A（2026-10-01）：各域路由的依赖包，**每个 app 一份** —— 测试一个进程里会建十几个 app
    #    （create_app 在 tests 里出现 34 处），用全局单例会互相串味。routers/*.py 的路由已经是
    #    模块级函数，靠 FastAPI 的 Depends(_shared.deps) 在每个请求里把它取回来。
    #    ⚠️ 必须放在 wd 之后（依赖包里要带 wd）。
    app.state.router_deps = _shared.make_deps(store=store, cfg=cfg, log=log, wd=wd, app=app)

    def _fn(name: str):
        """取冻结接口；store 还没落地时给前端一个明确的 501 而不是 AttributeError。"""
        fn = getattr(store, name, None)
        if fn is None:
            raise HTTPException(501, "store 还没有 " + name + "()（等 store 落地后再联调）")
        return fn

    def _has(name: str) -> bool:
        return callable(getattr(store, name, None))

    def _bot_group_id() -> str:
        return _main_group_id(cfg)

    # P4 2026-10-01：搬到 routers/status.py（include 留在原位置，注册顺序不变）
    app.include_router(_router_status.router)

    # P4 2026-10-01：搬到 routers/groups.py（include 留在原位置）
    app.include_router(_router_groups.router)

    # -------------------------------------------------------------- 知识库
    # P4 2026-10-01：搬到 routers/forge.py（include 留在原位置）
    app.include_router(_router_forge.router)

    # P4 2026-10-01：搬到 routers/kb.py（include 留在原位置，注册顺序不变）
    app.include_router(_router_kb.router)
    # P4 2026-10-01：搬到 routers/ai.py（include 留在原位置，注册顺序不变）
    app.include_router(_router_ai.router)
    # P4 2026-10-01：这一段已并入 routers/kb.py（include 在最上面那处；
    #   域间注册顺序无约束，kb 域内部的顺序在 router 里原样保留）
    # P4 2026-10-01：搬到 routers/prompts.py（include 留在原位置，注册顺序不变）
    app.include_router(_router_prompts.router)
    # P4 2026-10-01：这一段已并入 routers/kb.py（include 在最上面那处；
    #   域间注册顺序无约束，kb 域内部的顺序在 router 里原样保留）
    # -------------------------------------------------------------- 人设
    # P4 2026-10-01：搬到 routers/persona.py
    app.include_router(_router_persona.router)

    # ------------------------------------------------- 「该记标准」（task-138）
    # P4 2026-10-01：搬到 routers/memory.py
    app.include_router(_router_memory.router)

    # ------------------------------------------------- 滚动摘要（只读，task-146）
    # P4 2026-10-01：搬到 routers/summary.py
    app.include_router(_router_summary.router)

    # -------------------------------------------------------------- 最近消息
    # P4 2026-10-01：搬到 routers/messages.py
    app.include_router(_router_messages.router)
    # 图片消息的字节：GET /api/media?ref=<md5>（routers/media.py，只收 md5、不收路径）
    app.include_router(_router_media.router)

    # -------------------------------------------------------------- 运行日志
    # P4 2026-10-01：搬到 routers/logs.py（include 留在原位置，注册顺序不变）
    app.include_router(_router_logs.router)

    # P4 2026-10-01：搬到 routers/usage.py（include 留在原位置，注册顺序不变）
    app.include_router(_router_usage.router)

    # -------------------------------------------------------------- 仪表盘总览
    # 只读聚合（routers/dash.py）：首页一条 /api/dash/overview 拿齐，前端 60 秒节流。
    app.include_router(_router_dash.router)

    # -------------------------------------------------------------- 心跳 / 控制
    # 🔴 2026-10-01（P4 第一刀）：3 条路由已搬到 routers/control.py，**include 留在原位置**
    #    -> 注册顺序逐字节不变。闭包只有 wd（可变单例，传引用）。
    app.include_router(_router_control.router)

    # P4 2026-10-01：这一段已并入 routers/ai.py（include 在最上面那处；域间注册顺序无约束）
    app.include_router(_router_game.router)      # 新增域：21点面板（routers/game.py）
    # P4 2026-10-01：搬到 routers/stickers.py（include 留在原位置，注册顺序不变）
    app.include_router(_router_stickers.router)

    # -------------------------------------------------------------- 多账号（2026-10-17）
    # GET /api/accounts（页头切换器渲染）+ POST /api/account/switch（先停后切）。
    # ⚠️ 必须在静态目录 mount 之前注册，否则 /api/* 会被 "/" 的 StaticFiles 抢走。
    app.include_router(_router_accounts.router)
    # -------------------------------------------------------------- 静态前端
    if WEB_DIR.is_dir():
        @app.get("/", include_in_schema=False)
        def index():

            log.info("管理页面被打开：http://%s:%d", app.state.host, app.state.port)
            try:
                html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
            except OSError as e:
                return JSONResponse({"ok": False, "error": "读不到 index.html：%s" % e},
                                    status_code=500)
            # 2026-10-19（结构重构）：引用数量可变 -> 统一走 web_assets.versioned_html()
            # （launcher 直出 index.html 时也调同一个函数，算法只有一份）。
            html = versioned_html(html, _asset_version())
            return HTMLResponse(html, media_type="text/html",
                                headers={"Cache-Control": NO_CACHE})

        # 其余静态文件挂在 /（API 路由先注册，优先匹配）
        # 自定义一层：让静态资源也走"每次校验"（不然浏览器会启发式缓存，用户看不到新前端）
        class _NoCacheStatic(StaticFiles):
            async def get_response(self, path, scope):
                resp = await super().get_response(path, scope)
                resp.headers["Cache-Control"] = NO_CACHE
                return resp

        app.mount("/", _NoCacheStatic(directory=str(WEB_DIR), html=True), name="web")
    else:
        log.error("找不到前端目录 %s，页面打不开（API 仍可用）", WEB_DIR)

        @app.get("/", include_in_schema=False)
        def _no_ui():
            return JSONResponse({"error": "web/ 目录不存在：" + str(WEB_DIR)}, status_code=500)

    log.info("Web 管理台已装配：%d 个路由 + 静态目录 %s", len(app.routes), WEB_DIR)
    return app


# ================================================================= 用量小工具
def _dur_text(sec: float) -> str:
    sec = int(sec or 0)
    if sec < 60:
        return "%d 秒" % sec
    if sec < 3600:
        return "%d 分 %d 秒" % (sec // 60, sec % 60)
    if sec < 86400:
        return "%d 小时 %d 分" % (sec // 3600, (sec % 3600) // 60)
    return "%d 天 %d 小时" % (sec // 86400, (sec % 86400) // 3600)


def _usage_row_view(r: dict) -> dict:
    """用量明细一行的规范化（task-70）。

    「这次是不是失败的」字段名可能叫 ok / status / success —— 这里统一成 ok(bool) + error(str)，
    前端只认这两个。**老记录没有这些字段 -> 按成功算**（老代码只在成功时记账，语义正确）。
    """
    out = dict(r or {})
    raw_ok = None
    for k in ("ok", "status", "success", "succeeded"):
        if k in r and r[k] is not None:
            raw_ok = r[k]
            break
    if raw_ok is None:
        out["ok"] = True
        out["ok_known"] = False
    elif isinstance(raw_ok, str):
        out["ok"] = raw_ok.strip().lower() not in ("0", "false", "no", "fail", "failed", "error", "")
        out["ok_known"] = True
    else:
        out["ok"] = bool(raw_ok)
        out["ok_known"] = True
    err = ""
    for k in ("error", "fail_reason", "reason", "diag", "message"):
        if _s(r.get(k)).strip():
            err = _s(r[k]).strip()
            break
    out["error"] = err
    if not out["ok"] and not out["error"]:
        out["error"] = "（失败原因未记录）"
    # tokens_known（a-store 加的）：false = 这次没有 resp，**用了多少 token 无从得知**
    # （超时/连不上/400）。前端要显示「未知」而不是 0 —— 0 会让人以为真没花钱。
    tk = r.get("tokens_known")
    if tk is None:
        out["tokens_known"] = True          # 老记录：以前只记成功 -> 语义上就是"知道"
    elif isinstance(tk, str):
        out["tokens_known"] = tk.strip().lower() not in ("0", "false", "no", "")
    else:
        out["tokens_known"] = bool(tk)
    return out


def _usage_stats(store, since_ts):
    """store.usage_stats(since_ts) -> 规整后的 dict；没有该方法返回 None。"""
    fn = getattr(store, "usage_stats", None)
    if not callable(fn):
        return None
    try:
        raw = fn(since_ts) or {}
        d = dict(raw) if isinstance(raw, dict) else {}
    except Exception as e:  # noqa: BLE001
        log.warning("usage_stats 调用失败：%s", e)
        return None
    out = {
        "requests": _as_int(d.get("requests"), 0),
        "prompt_tokens": _as_int(d.get("prompt_tokens"), 0),
        "completion_tokens": _as_int(d.get("completion_tokens"), 0),
        "total_tokens": _as_int(d.get("total_tokens"), 0),
        # 这三个 store 只保证前三个字段，有就带上（字段名对齐 WorkBuddy 的 USAGE_FIELDS）
        "reasoning_tokens": _as_int(d.get("reasoning_tokens"), 0),
        "cached_tokens": _as_int(d.get("cached_tokens"), 0),
        "credit": d.get("credit") or 0,
    }
    if not out["total_tokens"]:
        out["total_tokens"] = out["prompt_tokens"] + out["completion_tokens"]
    return out


def _usage_kind_row(row) -> dict:
    d = dict(row or {})
    return {"kind": _s(d.get("kind")) or "unknown",
            "requests": _as_int(d.get("requests"), 0),
            "total_tokens": _as_int(d.get("total_tokens"), 0)}


def _fill_days(rows, n_days: int) -> list[dict]:
    """把 usage_daily 的结果补成连续日期序列，前端画图不用再补洞。"""
    by_date = {}
    for r in rows or []:
        d = dict(r or {})
        date = _s(d.get("date"))
        if not date:
            continue
        by_date[date] = {
            "date": date,
            "requests": _as_int(d.get("requests"), 0),
            "prompt_tokens": _as_int(d.get("prompt_tokens"), 0),
            "completion_tokens": _as_int(d.get("completion_tokens"), 0),
            "total_tokens": _as_int(d.get("total_tokens"), 0),
            "reasoning_tokens": _as_int(d.get("reasoning_tokens"), 0),
            "cached_tokens": _as_int(d.get("cached_tokens"), 0),
        }
    if n_days <= 0:                      # 全部：按已有日期排序返回
        return [by_date[k] for k in sorted(by_date)]
    today = datetime.now().date()
    out = []
    for i in range(n_days - 1, -1, -1):
        date = (today - timedelta(days=i)).strftime("%Y-%m-%d")
        out.append(by_date.get(date) or {"date": date, "requests": 0, "prompt_tokens": 0,
                                         "completion_tokens": 0, "total_tokens": 0,
                                         "reasoning_tokens": 0, "cached_tokens": 0})
    return out


# ================================================================= 启动
async def start_webapp(store, brain, cfg, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                       app=None, reader=None) -> None:
    """在**当前事件循环**里跑 uvicorn；bot.py 直接 asyncio.create_task 它。

    优先用 config.yaml 的 web.host / web.port（传参只是默认值）。
    起不来（端口被占等）只记日志，不影响机器人本体。

    app 参数：只给「BOT_USE_SELECTED=1 的只读启动」用 —— bot.py 先 create_app 拿到
    app.state 写只读状态，再交给这里跑；None（默认）= 和迁移前一样在这里建。
    """
    global _SERVER, _ACTIVE_APP
    host = _s(_cfg_get(cfg, "web", "host", default=host)) or host
    port = _as_int(_cfg_get(cfg, "web", "port", default=port), port)

    app = app or create_app(store, brain, cfg, reader=reader)
    _ACTIVE_APP = app
    if reader is not None:
        app.state.reader = reader
    app.state.host, app.state.port = host, port
    config = uvicorn.Config(
        app, host=host, port=port,
        log_level=_s(_cfg_get(cfg, "web", "log_level", default="warning")),
        access_log=False,      # 页面轮询很频繁，别刷屏
        lifespan="off",
    )
    server = uvicorn.Server(config)
    # 别让 uvicorn 抢走 bot.py 的 Ctrl+C：信号交给 bot.py 自己处理
    server.install_signal_handlers = lambda: None
    _SERVER = server

    log.info("🌐 Web 管理台：http://%s:%d", host, port)
    watchdog_task = asyncio.create_task(_watchdog_loop(_WATCHDOG), name="webapp-watchdog")
    try:
        await server.serve()
    except SystemExit:
        log.error("Web 管理台启动失败：端口 %d 可能被占用（机器人照常运行）", port)
    except OSError as e:
        log.error("Web 管理台启动失败（%s），机器人照常运行", e)
    finally:
        if not watchdog_task.done():
            watchdog_task.cancel()
        _SERVER = None
        if _ACTIVE_APP is app:
            _ACTIVE_APP = None
