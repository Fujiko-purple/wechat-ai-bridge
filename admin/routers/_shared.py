# -*- coding: utf-8 -*-
"""routers/_shared.py —— 跨域共享的 3 个小 helper（原来在 create_app 的闭包里）

按 routers/__init__.py 的搬运纪律：闭包变量变成**显式传参**。
⚠️ bot_group_id 要调 webapp 的 _main_group_id —— 用**函数内 import**（避免 webapp <-> routers 循环）。
"""

from typing import Any

from fastapi import HTTPException, Request


def fn(store: Any, name: str):
    """取冻结接口；store 还没落地时给前端一个明确的 501 而不是 AttributeError。"""
    f = getattr(store, name, None)
    if f is None:
        raise HTTPException(501, "store 还没有 " + name + "()（等 store 落地后再联调）")
    return f


def has(store: Any, name: str) -> bool:
    return callable(getattr(store, name, None))


def bot_group_id(cfg: Any) -> str:
    import admin.webapp as _w


    return _w._main_gid(cfg)

# ==========================================================================================
# P4-A（技术债清理）：让路由成为**模块级函数**的依赖包
# ------------------------------------------------------------------------------------------
# 问题：routers/*.py 里的路由原来嵌在 build() 里（靠闭包拿 _s/_call/_fn），于是 build() 成了
# 158~565 行的"搬运容器"（超 150 行，棘轮只能豁免）。
# 解决：依赖装进一个**每 app 一份**的命名空间，挂在 app.state.router_deps 上；
# 路由搬到模块级，用 FastAPI 的 Depends 在每个请求里取回来：
#
#     @router.get("/api/kb")
#     def api_kb_list(q: str = Query(""), d=Depends(_shared.deps)):
#         rows = d._call(d._fn("kb_list"), ...)
#
# ⚠️ 绝不能改成全局单例：测试里 create_app() 有 34 处 / 14 个文件（一个文件能建 11 个 app），
#    全局会被后建的覆盖 -> 测试互相串味。所以按 app 存。
# ⚠️ 被 monkeypatch 的名字（_save_stickers / _ai_settings_path）**不进依赖包快照** ——
#    快照是 build 时取的、补丁是之后打的；那两个走下面的 save_stickers()/ai_settings_path()（调用时取）。
# ==========================================================================================

#: 有两个常量会被当成**路由签名的默认值**（import 期就要求值，那时还没有 app/依赖包），
#: 所以它们必须在**本模块**里就有 —— webapp.py 反过来从这里 import 它们（单一来源，不会漂移）。
MSG_DEFAULT_LIMIT = 50
LOG_TAIL_DEFAULT = 200

#: 依赖包从 webapp 里"抄"过来的名字（只抄**模块级**的；路由文件自己 import 的不用抄）
_ALIASES = (
    "_s", "_call", "_as_int", "_as_float", "_cfg_get", "_level_num", "_msg_row", "_slug_id",
    "_dur_text", "_health", "_main_gid", "_group_name", "_group_scope", "_bot_groups", "_known_groups", "_resp_cache_get",
    "_resp_cache_put", "_today_start_ts", "get_log_buffer",
    "KB_LIMIT", "MEMBER_CATEGORY", "_kb_all", "_kb_row", "_kb_tags", "_kb_categories",
    "_kb_scope", "_kb_row_allowed",
    "_kb_bulk_notes", "_kb_bulk_note",
    "_usage_stats", "_usage_kind_row", "_usage_row_view", "_fill_days",
    "_SUMMARY_MAX", "MSG_MAX_LIMIT", "MSG_DEFAULT_LIMIT", "LOG_TAIL_DEFAULT", "SSE_POLL_SEC",
    "MEMORY_CRITERIA_FILE", "_MEMORY_CRITERIA_MAX",
    "SSE_PING_SEC", "PERSONA_TEMPLATE", "BASE_DIR",
    "FETCH_TIMEOUT_SEC", "TEST_TIMEOUT_SEC", "AI_MODELS_TTL_SEC", "REASONING_EFFORTS",
    "_AI_MODELS_CACHE", "_AI_MODELS_LOCK", "_active_provider", "_ai_settings_view",
    "_ai_models_catalog_path", "_ai_models_catalog_state", "_split_provider_models",
    "_save_ai_models_catalog",
    "_first_model_id", "_load_ai_settings", "_save_ai_settings", "_mask_key", "_norm_aux",
    "_norm_model", "_norm_provider", "_norm_search",
    "STICKER_BLOCKS", "STICKER_TAGS", "STICKER_IMAGE_EXT", "STICKER_MAX_BYTES", "STICKER_TRASH",
    "_load_stickers", "_sticker_row", "_sticker_file_ok", "_stickers_dir", "_sticker_scope",
    "_invalidate_stickers", "_reload_active_stickers",
    "STATUS_TTL_SEC", "GROUPS_TTL_SEC", "_START_TS", "_ai_effective",
)


def make_deps(*, store, cfg, log, wd=None, app=None):
    """给**这一个 app** 造依赖包（create_app 里调一次，挂到 app.state.router_deps）。"""
    import admin.webapp as _w
    from types import SimpleNamespace
    ns = SimpleNamespace(store=store, cfg=cfg, log=log, wd=wd, app=app)
    # ⚠️ 名字写错要**当场炸**：以前用 hasattr 静默跳过，塞个不存在的假名字没有任何测试能发现

    missing = [n for n in _ALIASES if not hasattr(_w, n)]
    if missing:
        raise RuntimeError("_shared._ALIASES 里有 webapp 里不存在的名字（改名了要同步）：%s" % missing)
    for name in _ALIASES:
        setattr(ns, name, getattr(_w, name))
    # 🔴 响应缓存按 app 分键（_RESP_CACHE 是进程全局，见 ck() 的说明）
    if app is not None:
        ns._resp_cache_get = lambda key, ttl, force=False: _w._resp_cache_get(ck(app, key), ttl, force=force)
        ns._resp_cache_put = lambda key, payload: _w._resp_cache_put(ck(app, key), payload)
    ns._fn = lambda name: fn(store, name)
    ns._has = lambda name: has(store, name)
    ns._bot_group_id = lambda: bot_group_id(cfg)
    return ns


def deps(request: Request):

    return request.app.state.router_deps


def save_stickers(cfg, items):
    """调用时取属性：test_webapp_integration 会给 webapp._save_stickers 打写护栏补丁，
    提前取快照会让补丁失效（测试可能写坏真 stickers/）。"""
    import admin.webapp as _w
    return _w._save_stickers(cfg, items)


def cache_scope(app) -> str:

    state = getattr(app, "state", None)
    acct = str(getattr(state, "account_id", "") or "")
    gen = getattr(state, "account_generation", "")
    return "app%d|acct=%s|gen=%s" % (id(app), acct, gen)


def cache_prefix(app) -> str:
    """这个 app 的**全部**缓存键前缀（invalidate 按前缀清，不依赖当前账号/代数）。"""
    return "app%d|" % id(app)


def ck(app, key: str) -> str:
    """缓存键 = 作用域（app+账号+generation）+ 业务键。"""
    return "%s:%s" % (cache_scope(app), key)


def ai_settings_path(cfg):
    """调用时取属性：test_settings_passthrough / test_aux_* 会给 webapp._ai_settings_path 打隔离补丁。"""
    import admin.webapp as _w
    return _w._ai_settings_path(cfg)
