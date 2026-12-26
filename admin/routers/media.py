# -*- coding: utf-8 -*-

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response

from admin.routers import _shared

router = APIRouter()

#: ref 的唯一合法形状：32 位十六进制（大小写都收，出口统一小写）
REF_MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")

#: 单张上限（超过直接 413；16MB 足够 cover 微信原图）
MEDIA_MAX_BYTES = 16 * 1024 * 1024

#: 成功响应头：内容按 md5 寻址、永不变 -> 允许浏览器私有缓存一天（private：别进 CDN/代理）
CACHE_CONTROL_OK = "private, max-age=86400"


def normalize_ref(ref) -> str:
    """ref -> 规范化的 md5；不合法返回空串（**唯一**的入参校验口，测试钉在这里）。

    只认 32 位十六进制：'..\\..\\x' / 'C:/x' / 'alpha-media://x' / '' 全部返回空串，
    绝不把调用方给的字符串当路径用。
    """
    text = str(ref or "").strip()
    if not text or not REF_MD5_RE.match(text):
        return ""
    return text.lower()


def _fail(status_code: int, reason: str, message: str) -> JSONResponse:
    """统一失败结构（页面只认 ok/reason/message；reason 是机器可读的那半）。"""
    return JSONResponse(status_code=status_code,
                        content={"ok": False, "reason": reason, "message": message})


def _reader(_dep):
    """当前进程的读通道（app.state.reader）；没有 -> None。

    ⚠️ 用 getattr 链而不是 _dep.app.state.reader：独立起管理台 / 老测试里可能没有 reader，
       这时应当给 404 no_reader，不是 500 AttributeError。
    """
    state = getattr(getattr(_dep, "app", None), "state", None)
    return getattr(state, "reader", None) if state is not None else None


def resolve_local_media(_dep):
    """拿「本地取图」对象 -> (obj, 失败 reason)。

    优先复用**机器人自己的读通道**：reader.local_media()（LocalReader 有，见
    access/local_reader.py 的 local_media）—— 索引/密钥缓存和 llm 取图是同一份，
    不会各建一套、各扫一遍盘。
    读通道没有 local_media() 时退回 access.local_media.LocalMedia(reader.data_dir,
    keys_json=reader.keys_json)：同一实现、同一口径，只是自己持有实例。
    连 data_dir 都拿不到 -> (None, 'no_reader')。
    """
    reader = _reader(_dep)
    if reader is None:
        return None, "no_reader"
    factory = getattr(reader, "local_media", None)
    if callable(factory):
        try:
            obj = factory()
            if obj is not None:
                return obj, ""
        except Exception as exc:                          # noqa: BLE001 - 退到下面的直造路径
            _log_warn(_dep, "reader.local_media() 不可用，改用 data_dir 直造：%s: %s"
                      % (type(exc).__name__, exc))
    data_dir = str(getattr(reader, "data_dir", "") or "").strip()
    if not data_dir:
        return None, "no_reader"
    try:
        from access.local_media import LocalMedia
        return LocalMedia(data_dir, keys_json=getattr(reader, "keys_json", "") or None), ""
    except Exception as exc:                              # noqa: BLE001
        _log_warn(_dep, "构造 LocalMedia 失败：%s: %s" % (type(exc).__name__, exc))
        return None, "no_reader"


def _log_warn(_dep, msg: str) -> None:
    """依赖包里的 log 可能不存在（老 app / 单测）。日志失败绝不影响取图。"""
    try:
        _dep.log.warning(msg)
    except Exception:                                     # noqa: BLE001
        pass


def _etag_hit(request: Request, md5: str) -> bool:
    """If-None-Match 是否命中本张图（只做「带引号/不带引号」两种相等比较）。"""
    raw = ""
    try:
        raw = str(request.headers.get("if-none-match") or "")
    except Exception:                                     # noqa: BLE001
        return False
    if not raw:
        return False
    for part in raw.split(","):
        token = part.strip()
        if token in ('"%s"' % md5, md5, "W/\"%s\"" % md5):
            return True
    return False


@router.get("/api/media")
def api_media(request: Request, ref: str = Query(""), _dep=Depends(_shared.deps)):
    """图片消息的 md5 -> 本地解密的图片字节（见模块头：只收 md5，不收路径）。"""
    md5 = normalize_ref(ref)
    if not md5:
        return _fail(400, "bad_ref",
                     "ref 必须是 32 位十六进制图片 md5（管理台不接受路径/URI 引用）")
    headers = {"ETag": '"%s"' % md5, "Cache-Control": CACHE_CONTROL_OK,
               "X-Media-Reason": "ok"}
    # 内容按 md5 寻址 -> 同一个 ETag 的字节永远一样，命中就不必再解密一遍
    # （页面刷新/来回切标签会重复请求同一张图，而一次解密要读盘 + AES）。
    if _etag_hit(request, md5):
        return Response(status_code=304, headers=headers)
    source, why = resolve_local_media(_dep)
    if source is None:
        return _fail(404, why or "no_reader",
                     "当前进程没有本地读通道（reader.local_media / reader.data_dir 都不可用），"
                     "本机取不到图片")
    from access.local_media import LocalMediaError
    try:
        data, mime = source.media_bytes(md5)
    except LocalMediaError as exc:

        reason = str(getattr(exc, "reason", "") or "local_media_error")
        return _fail(404, reason, str(exc)[:300])
    except Exception as exc:                              # noqa: BLE001 - 不让页面只看到纯文本 500
        _log_warn(_dep, "取图异常（md5=%s）：%s: %s" % (md5, type(exc).__name__, exc))
        return _fail(500, "media_error", (type(exc).__name__ + ": " + str(exc))[:300])
    if not data:
        return _fail(404, "empty", "本地解出来是空字节（md5=%s）" % md5)
    if len(data) > MEDIA_MAX_BYTES:
        return _fail(413, "too_large", "图片 %d 字节，超过上限 %d 字节"
                     % (len(data), MEDIA_MAX_BYTES))
    return Response(content=data, media_type=mime or "application/octet-stream",
                    headers=headers)
