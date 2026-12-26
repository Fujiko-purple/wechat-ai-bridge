# -*- coding: utf-8 -*-


from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
from pathlib import Path
from legacy_paths import CONFIG_PATH
from typing import Optional
from urllib.parse import urlsplit

try:
    import httpx
except Exception:                                    # pragma: no cover
    httpx = None

log = logging.getLogger("tools_extra")

# ---------------------------------------------------------------- 日志降噪（性能审计【中3】）
# httpx / httpcore 默认 INFO —— **每发一个请求打一行**。生产轮询是 2 秒 × 2 个群，

# ≈ 77MB/天，无轮转；data/ 已 7.89GB）。抬到 WARNING：**失败 / 重试照样看得见**，
# 成功的每条请求不再刷屏。
# ⚠️ 为什么放在这个模块：bot.py:40 是**第一个** import 它的地方，早于 bot.py:78 的
#    logging.basicConfig —— 而 basicConfig 只动 root logger，**不会覆盖子 logger 的级别**，
#    所以这里设了就一直生效，不需要去动 bot.py（那文件正被另一个代理改）。
# ⚠️ 若 Lead 以后在 bot.py 的 basicConfig 旁边统一加同样两行，这里可以删（重复无害）。
# ⚠️ 想临时看每条请求：在 bot.py 里再 setLevel(logging.DEBUG)（后设的赢）。
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

__all__ = [
    "parse_command",
    "fetch_image",
    "image_md5_of",
    "run_summarize",
    "DEFAULT_SUMMARY_INSTRUCTION",
    "MAX_SUMMARIZE_N",
]

# ---------------------------------------------------------------- 常量

MAX_SUMMARIZE_N = 500          # 契约：n 上限 500
DEFAULT_SUMMARIZE_N = 100      # 契约：不写数量时默认 100

DEFAULT_SUMMARY_INSTRUCTION = (
    "请总结这段群聊记录：主要聊了什么话题、有没有结论或决定、有什么梗。"
    "只依据记录内容，不要编造。用中文，分点，简短。"
)

TYPE_IMAGE = 3                 # 微信 localType：图片
IMAGE_CONTENT_MARK = "[图片]"

# 只导出图片，别顺带解密语音/视频（省时间）
_MEDIA_ONLY_IMAGE = {"media": "1", "image": "1", "voice": "0", "video": "0", "emoji": "0"}

_MIME_BY_EXT = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".heic": "image/heic", ".tif": "image/tiff", ".tiff": "image/tiff",
}
_MIME_BY_MAGIC = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
)


def _sniff_mime(data: bytes, fallback: str = "image/jpeg") -> str:
    for magic, mime in _MIME_BY_MAGIC:
        if data.startswith(magic):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return fallback


def _flatten(text: str) -> str:
    """去换行/多余空白（总结时一条消息拍成一行）"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\t\u2005\u00a0 ]+", " ", text)
    text = re.sub(r"\s*\n+\s*", " ", text)
    return text.strip()


# ================================================================ 1. 命令

# 把「总结最近100条」这类说法整体匹配掉；不整体匹配就不认，防止闲聊被误判成命令
_CMD_RE = re.compile(
    r"^(?P<verb>总结|汇总|小结|概括|整理|统计)"
    r"(?P<soft>一下|一下子|下|一哈|下子)?"
    r"(?P<recent>最近|近|最新)?"
    r"(?P<num>\d+|[零一二三四五六七八九十百千万两]+)?"
    r"(?P<unit>条|句|个|段|楼)?"
    r"(?P<tail>消息|记录|聊天|聊天记录|发言|对话|内容)?$"
)

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000}


def _cn_to_int(text: str) -> Optional[int]:
    """中文数字 → int。支持 一百 / 一百二十 / 二十五 / 两百 / 一千 等"""
    if not text:
        return None
    if text.isdigit():
        return int(text)
    total, section, number = 0, 0, 0
    for ch in text:
        if ch in _CN_DIGITS:
            number = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if unit == 10000:
                section = (section + (number or 1)) * unit
                total += section
                section = number = 0
                continue
            if number == 0:
                number = 1                       # 「十五」= 15
            section += number * unit
            number = 0
        else:
            return None
    return total + section + number


def parse_command(text: str) -> Optional[tuple[str, dict]]:
    """识别命令。@ 之后的正文进来，返回 (命令名, 参数) 或 None。

    例：
        "总结最近100条" / "总结一下最近一百条" / "汇总最近50条消息"
            → ("summarize", {"n": 100}) / ({"n": 50})
        "总结" / "总结一下"                → ("summarize", {"n": 100})
        "今天总结得不错"                    → None（闲聊，不能当命令）
    n 上限 500，超出截断到 500；下界 1。
    """
    if not text:
        return None
    raw = str(text)
    # 全角数字 → 半角；去掉所有空白（"总结 最近 100 条" 也认）
    raw = raw.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    compact = re.sub(r"\s+", "", raw)
    if not compact:
        return None

    m = _CMD_RE.match(compact)
    if not m:
        return None

    num_text = m.group("num") or ""
    n = DEFAULT_SUMMARIZE_N
    if num_text:
        parsed = _cn_to_int(num_text)
        if parsed is None:                       # 数字认不出来 → 当没写
            n = DEFAULT_SUMMARIZE_N
        else:
            n = parsed
    # 上限 500（契约）；下限 1，避免 0 条/负数进到 store
    if n > MAX_SUMMARIZE_N:
        n = MAX_SUMMARIZE_N
    if n < 1:
        n = 1
    return ("summarize", {"n": n})


# ================================================================ 2. 图片

def _is_image_msg(msg: dict) -> bool:
    if not isinstance(msg, dict):
        return False
    if str(msg.get("mediaType") or "").lower() == "image":
        return True
    try:
        if int(msg.get("localType") or 0) == TYPE_IMAGE:
            return True
    except (TypeError, ValueError):
        pass
    if str(msg.get("content") or "").strip() == IMAGE_CONTENT_MARK:
        return True
    # 本地只读通道的图片消息：正文是 <img md5="…"> XML（zstd 解压后）
    return bool(_IMG_MD5_RE.search(str(msg.get("content") or "")))


_IMG_MD5_RE = re.compile(r'<img\b[^>]*\bmd5="([0-9a-fA-F]{32})"')
_MD5_ONLY_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_MD5_FIELDS = ("md5", "imgMd5", "imageMd5", "mediaMd5", "img_md5")
_TEXT_FIELDS = ("content", "rawContent", "parsedContent", "text", "xml")


def image_md5_of(msg: dict) -> str:
    """从一条消息里取图片 md5；没有返回空串。

    来源优先级：
      1. 显式字段（md5 / imgMd5 / …，某些适配层会直接带）；
      2. 正文 XML 的 <img md5="…">（本地只读通道的形态）；
      3. Alpha 原始消息 _alpha.raw 里的字符串字段（字段未定型时兜底）。
    """
    if not isinstance(msg, dict):
        return ""
    for key in _MD5_FIELDS:
        value = msg.get(key)
        if isinstance(value, str) and _MD5_ONLY_RE.match(value.strip()):
            return value.strip().lower()
    for key in _TEXT_FIELDS:
        value = msg.get(key)
        if isinstance(value, str):
            match = _IMG_MD5_RE.search(value)
            if match:
                return match.group(1).lower()
    alpha = msg.get("_alpha")
    raw = alpha.get("raw") if isinstance(alpha, dict) else None
    if isinstance(raw, dict):
        for value in raw.values():
            if isinstance(value, str):
                match = _IMG_MD5_RE.search(value)
                if match:
                    return match.group(1).lower()
    return ""


_IMG_SIZE_FIELDS = ("hevc_mid_size", "hevc_size")
_IMG_SIZE_RE = re.compile(r'hevc_mid_size="(\d+)"')


def image_size_hints(msg: dict) -> list:

    out = []
    if not isinstance(msg, dict):
        return out
    for key in _IMG_SIZE_FIELDS:
        try:
            value = int(msg.get(key) or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            out.append(value)
    for key in _TEXT_FIELDS:
        value = msg.get(key)
        if isinstance(value, str):
            for match in _IMG_SIZE_RE.finditer(value):
                try:
                    size = int(match.group(1))
                except ValueError:
                    continue
                if size > 0 and size not in out:
                    out.append(size)
    return out


async def _local_image_by_size(source, msg: dict):
    """md5 没命中时的兜底：按 wxgf 容器尺寸找最近的 .dat。"""
    finder = getattr(source, "find_recent_dat_by_size", None) if source is not None else None
    if not callable(finder):
        return None
    hints = image_size_hints(msg)
    if not hints:
        # 2026-12-06：没有尺寸提示时这条兜底**静默跳过**，线上排障时看不到任何线索。
        # 记一条 info（不是错误）：说明"这张图既没有 hardlink 索引、也没有 hevc_mid_size"，
        # 下一步该去补索引/补 XML 字段，而不是再猜。
        log.info("wxgf 尺寸兜底跳过：消息里没有 hevc_mid_size/hevc_size 提示（md5=%s）",
                 (image_md5_of(msg) or '')[:12])
        return None
    for size in hints:
        try:
            path = await asyncio.to_thread(finder, size)
            if not path:
                continue
            got = await asyncio.to_thread(source.media_bytes, path)
        except Exception as exc:                     # noqa: BLE001 - 兜底失败继续退 Alpha
            log.info("wxgf 尺寸兜底失败（size=%s）：%s", size, str(exc)[:120])
            continue
        if isinstance(got, tuple) and len(got) == 2:
            data, mime = got
        else:
            data, mime = got, ""
        if data:
            log.info("本地取图：md5 未命中，按 wxgf 尺寸 %s 命中最近 .dat（%d 字节）",
                     size, len(data))
            return bytes(data), (mime or _sniff_mime(bytes(data)))
    return None


async def _local_image(wf, msg: dict) -> Optional[tuple[bytes, str]]:
    """本地优先取图：md5 -> reader.local_media()/media_bytes -> (bytes, mime)。

    失败（没 key / 索引无此 md5 / 文件不在 / 解密失败 / wxgf 转码失败）返回 None，
    由调用方继续走 Alpha —— 本地失败**不**吞掉 Alpha 的既有能力。
    """
    md5 = image_md5_of(msg)
    if not md5:
        log.debug("本地取图跳过：消息里没有图片 md5")
        return None
    source = None
    try:
        getter = getattr(wf, "local_media", None)
        if callable(getter):
            source = getter()
        if source is not None:
            got = await asyncio.to_thread(source.media_bytes, md5)
        elif getattr(wf, "kind", "") == "local":
            got = wf.media_bytes(md5)
            if inspect.isawaitable(got):
                got = await got
        else:
            return None
    except Exception as exc:                             # noqa: BLE001 - 本地失败要能退 Alpha
        reason = getattr(exc, "reason", "") or type(exc).__name__
        log.info("本地取图失败（md5=%s，reason=%s：%s），先试 wxgf 尺寸兜底",
                 md5[:12], reason, str(exc)[:160])
        got = await _local_image_by_size(source, msg)
        if got is None:
            return None
    if isinstance(got, tuple) and len(got) == 2:
        data, mime = got
    else:
        data, mime = got, ""
    if not data:
        return None
    return bytes(data), (mime or _sniff_mime(bytes(data)))


def _wf_base(wf) -> str:
    return (getattr(wf, "base", "") or getattr(wf, "base_url", "") or "").rstrip("/")


def _wf_headers(wf) -> dict:
    h = getattr(wf, "headers", None)
    return dict(h) if isinstance(h, dict) else {}


# ---------------------------------------------------------------- 🔴 信任边界（安全审计 M2 / M3）

#   · mediaUrl 来自 WeFlow 响应（外部输入），原来对**任意 URL** 都带上 WeFlow 的
#     Authorization: Bearer <token> -> 把真 token 送到攻击者的服务器；再叠加
#     follow_redirects=True（302 一跳照送）和 `base + "/api/v1/" + tail[1]` 拼回受信 base
#     的兜底（混淆代理），一共三个放大点。
#   · mediaLocalPath 同样来自响应，原来直接 open(路径) -> "任意本地文件读"原语

# 纪律：**只能更严，不能更松**；拿不到判断依据时一律拒绝（fail-closed）+ warning，
#       正常取图由 mediaUrl 下载兜底，不会把日常用坏。

def _url_parts(url: str):
    """URL -> (scheme, host, port)；不是 http(s) 或解析不出来返回 None。"""
    try:
        u = urlsplit(str(url or "").strip())
        host = (u.hostname or "").lower()
    except ValueError:
        return None
    scheme = (u.scheme or "").lower()
    if scheme not in ("http", "https") or not host:
        return None
    try:
        port = u.port
    except ValueError:
        return None
    if port is None:                       # 默认端口也要算成同一个 origin（http=80 / https=443）
        port = 443 if scheme == "https" else 80
    return scheme, host, port


def _same_origin(a: str, b: str) -> bool:
    pa, pb = _url_parts(a), _url_parts(b)
    return bool(pa and pb and pa == pb)


def _wf_url_ok(wf, url: str) -> tuple:
    """这个 URL 是不是 **WeFlow 自己**的地址（同 scheme/host/port）。"""
    base = _wf_base(wf)
    if not base:
        return False, "wf 没有 base（不知道该信任谁）"
    if not _same_origin(url, base):
        return False, "%r 与 WeFlow 地址 %r 不同源" % (str(url)[:120], base)
    return True, ""


_MEDIA_ROOT_CACHE: dict = {"mtime": -1.0, "root": ""}


def _cfg_media_root() -> str:
    """config.yaml 的 weflow.media_root（用户挪了 WeFlow 缓存时用；读不到返回空串）。"""
    try:
        p = CONFIG_PATH
        mt = os.path.getmtime(p)
        if _MEDIA_ROOT_CACHE["mtime"] != mt:
            import yaml
            with open(p, encoding="utf-8") as fh:
                sect = (yaml.safe_load(fh) or {}).get("weflow") or {}
            _MEDIA_ROOT_CACHE["root"] = str((sect or {}).get("media_root") or "")
            _MEDIA_ROOT_CACHE["mtime"] = mt
        return str(_MEDIA_ROOT_CACHE["root"] or "")
    except Exception as e:                                      # noqa: BLE001
        log.debug("读 weflow.media_root 失败（忽略）：%s", e)
        return ""


def media_roots(wf=None) -> list:

    cands = [getattr(wf, "media_root", ""),
             os.environ.get("WXBOT_WEFLOW_MEDIA_ROOT"),
             _cfg_media_root()]
    appdata = os.environ.get("APPDATA")
    if appdata:
        cands.append(str(Path(appdata) / "weflow" / "cache" / "api-media"))
    out: list = []
    for c in cands:
        c = str(c or "").strip()
        if not c:
            continue
        try:
            rp = Path(c).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if rp not in out:
            out.append(rp)
    return out


def _local_media_ok(wf, path: str) -> tuple:
    """mediaLocalPath 必须是 **WeFlow 媒体缓存根目录内的**普通路径。

    🔴 审计 M2（上轮报了没修）：原来 `open(路径)` 零校验 —— 响应给什么就读什么。
    这里：① 拒 UNC / 设备路径（\\\\server\\share、\\\\?\\、\\\\.\\ —— 会触发 SMB 认证或读设备）；
          ② resolve() 后必须落在 media_roots() 里（防 ..\\ 穿越）；
          ③ **根目录拿不到 -> 拒绝**（fail-closed）+ warning，让上层退到 mediaUrl 下载。
    """
    p = str(path or "").strip()
    if not p:
        return False, "空路径"
    _bs = chr(92)                          # 反斜杠：写成 chr() 免得转义规则把"两个"吃成一个
    if p.replace("/", _bs).startswith(_bs + _bs):
        return False, "UNC/设备路径（拒绝）"
    roots = media_roots(wf)
    if not roots:
        return False, "拿不到 WeFlow 媒体根目录（config.yaml 的 weflow.media_root 没配）"
    try:
        rp = Path(p).resolve()
    except (OSError, RuntimeError, ValueError) as e:
        return False, "路径解析失败（%s）" % type(e).__name__
    for root in roots:
        try:
            if rp.is_relative_to(root):
                return True, ""
        except ValueError:
            continue
    return False, "不在媒体缓存根目录内"


# ---------------------------------------------------------------- HTTP 连接复用


#    Windows 证书库本身就 67ms，还要建 transport），而**复用**时同一个请求 7.6ms
#    —— 差 **330 倍**。这两个函数都在**回复链路上**：
#      · _http_get_bytes -> fetch_image 的 ①-b 分支（WeFlow 没导出本地路径的图，每张一次）
#      · _wf_get_json    -> _refetch_with_media / _guess_talker_by_local_id（回查 mediaUrl）
#    照 weflow_client._client() 抄：懒加载 + 按**事件循环**缓存（bot.py 是单循环；
#    测试脚本会反复 asyncio.run，换了循环必须换 client，否则 "Event loop is closed"）。
# ⚠️ **不许统一 timeout**：原来两处不一样（下载默认 60s / 回查默认 120s，调用点还会传 30），
#    所以按 (timeout, follow_redirects) 分槽，每槽一个 client —— 行为与改前逐字一致。
_CLIENTS: dict = {}                 # (timeout, follow_redirects) -> (事件循环 id, client)


def _http_client(timeout: float = 60.0, follow_redirects: bool = True):
    """拿一个**复用**的 AsyncClient（按 timeout / follow_redirects / 事件循环分槽）。"""
    if httpx is None:
        raise RuntimeError("httpx 未安装")
    loop_key = id(asyncio.get_running_loop())
    key = (round(float(timeout), 3), bool(follow_redirects))
    got = _CLIENTS.get(key)
    if got is not None:
        old_loop, old_client = got
        if old_loop == loop_key and not old_client.is_closed:
            return old_client
        # 换了事件循环 / 已被关掉 -> 丢掉旧的（**不** await aclose：它可能绑在已关闭的循环上）
    c = httpx.AsyncClient(timeout=timeout, follow_redirects=follow_redirects)
    _CLIENTS[key] = (loop_key, c)
    log.debug(f"新建复用的 HTTP client（timeout={timeout} redirects={follow_redirects}）")
    return c


async def aclose_clients() -> None:
    """关掉所有复用 client（测试 / 优雅退出用）。不调也没关系：进程退出自然回收。"""
    for key, (_lk, c) in list(_CLIENTS.items()):
        _CLIENTS.pop(key, None)
        if c is not None and not c.is_closed:
            try:
                await c.aclose()
            except Exception as e:                               # noqa: BLE001
                log.debug(f"关闭 HTTP client 出错（忽略）：{e}")


async def _http_get_bytes(wf, url: str, timeout: float = 60.0) -> bytes:
    """下载一个 URL —— **只允许 WeFlow 自己的地址**，且只对它带 wf 的鉴权头。

    🔴 安全审计 M3（上轮报了没修，本次修）：原来这里对 msg.mediaUrl 来的**任意 URL**
       都带上 WeFlow 的 `Authorization: Bearer <token>`；还开了 follow_redirects
       （合法地址一跳 302 就能把 token 带到攻击者主机）；失败时还有一条
       `wf.base + "/api/v1/" + tail[1]` 的兜底（把攻击者给的路径拼回受信 base = 混淆代理）。
       三条一起收紧：① 同源校验（scheme/host/port 与 wf.base 一致，默认端口已归一）；
       ② follow_redirects=False；③ 删掉 tail 回退分支。
       校验不过 -> ValueError（调用方 catch 后**跳过**，不炸主链路）。
    """
    if httpx is None:
        raise RuntimeError("httpx 未安装")
    ok, why = _wf_url_ok(wf, url)
    if not ok:
        log.warning("⛔ 拒绝请求非 WeFlow 地址（mediaUrl 白名单）：%s", why)
        raise ValueError("mediaUrl 不在 WeFlow 域内：%s" % why)
    c = _http_client(timeout, False)          # 🔴 不跟随跳转（原来 True）
    r = await c.get(url, headers=_wf_headers(wf))
    if 300 <= r.status_code < 400:
        # 跟随跳转 = 把 Bearer token 送给重定向目标；直接当失败（WeFlow 自己不该跳）
        raise RuntimeError("WeFlow 媒体接口返回 %d 跳转，按失败处理（不跟随）" % r.status_code)
    r.raise_for_status()
    return r.content


async def _wf_get_json(wf, path: str, params: dict, timeout: float = 120.0) -> dict:
    if httpx is None:
        raise RuntimeError("httpx 未安装")
    base = _wf_base(wf)
    if not base:
        raise RuntimeError("wf 没有 base/base_url，无法请求 WeFlow")
    c = _http_client(timeout, False)         # 原来：timeout=timeout（**没**开 follow_redirects）
    r = await c.get(base + path, params=params, headers=_wf_headers(wf))
    r.raise_for_status()
    return r.json()


def _extract_talker(msg: dict) -> str:
    """从消息里推断群 ID（talker）。取不到返回空串。"""
    if not isinstance(msg, dict):
        return ""
    for key in ("talker", "sessionId", "session_id", "groupId", "group_id", "chatroomId"):
        v = msg.get(key)
        if isinstance(v, str) and v:
            return v
    raw = msg.get("_raw") if isinstance(msg.get("_raw"), dict) else None
    if raw:
        got = _extract_talker(raw)
        if got:
            return got
    rc = str(msg.get("rawContent") or "")
    for pat in (r'<fromusr>([^<]+@chatroom)</fromusr>',
                r'tousername="([^"]+@chatroom)"',
                r'<tousername>([^<]+@chatroom)</tousername>'):
        m = re.search(pat, rc)
        if m:
            return m.group(1).strip()
    return ""


def _media_url_of(msg: dict) -> str:
    if not isinstance(msg, dict):
        return ""
    url = str(msg.get("mediaUrl") or "").strip()
    if url and (str(msg.get("mediaType") or "").lower() == "image"
                or _looks_like_image_url(url)):
        return url
    return ""


def _looks_like_image_url(url: str) -> bool:
    low = url.lower().split("?")[0]
    return any(low.endswith(ext) for ext in _MIME_BY_EXT)


def _mime_of(msg: dict, url: str, default: str = "image/jpeg") -> str:
    name = str(msg.get("mediaFileName") or "") or url
    low = name.lower().split("?")[0]
    for ext, mime in _MIME_BY_EXT.items():
        if low.endswith(ext):
            return mime
    return default


_TALKER_CACHE_ATTR = "_tools_extra_talker_by_localid"


async def _refetch_with_media(wf, talker: str, local_id: int, window: int = 8) -> Optional[dict]:
    """带 media=1 重新请求，找到 localId 对应的那条消息（含 mediaUrl）"""
    if not talker or not local_id:
        return None
    # 先探一下这个会话最新 localId，估算 offset（WeFlow 按 localId 倒序返回）
    offset = 0
    try:
        newest = await _wf_get_json(wf, "/api/v1/messages",
                                    {"talker": talker, "limit": 1, "offset": 0}, timeout=30)
        msgs = newest.get("messages") or []
        if msgs:
            top = int(msgs[0].get("localId") or 0)
            if top >= local_id:
                offset = max(0, top - local_id - window // 2)
    except Exception as e:
        log.warning(f"探测会话最新 localId 失败：{e}")

    for off in (offset, max(0, offset - window)):
        params = {"talker": talker, "limit": window * 2, "offset": off}
        params.update(_MEDIA_ONLY_IMAGE)
        try:
            data = await _wf_get_json(wf, "/api/v1/messages", params)
        except Exception as e:
            log.warning(f"带 media=1 重新请求失败：{e}")
            return None
        for m in (data.get("messages") or []):
            if int(m.get("localId") or 0) == int(local_id):
                return m
    return None


async def _guess_talker_by_local_id(wf, local_id: int) -> str:
    """兜底：不知道群 ID 时，扫描会话列表按 localId 猜出所属会话。

    ⚠️ 只能认「这条 localId 在**这个群里确实是图片**」的会话 ——
       localId 是每个会话各自从 1 开始编的，不同群很容易撞号。
    """
    cache = getattr(wf, _TALKER_CACHE_ATTR, None)
    if not isinstance(cache, dict):
        cache = {}
        try:
            setattr(wf, _TALKER_CACHE_ATTR, cache)
        except Exception:
            pass
    if local_id in cache:
        return cache[local_id]

    sessions = getattr(wf, "sessions", None)
    if sessions is None:
        return ""
    try:
        items = sessions()
        if inspect.isawaitable(items):
            items = await items
    except Exception as e:
        log.warning(f"扫描会话列表失败：{e}")
        return ""

    cands = []
    for s in (items or []):
        if s.get("sessionType") != "group":
            continue
        talker = s.get("username") or ""
        if not talker:
            continue
        try:
            data = await _wf_get_json(wf, "/api/v1/messages",
                                      {"talker": talker, "limit": 1, "offset": 0}, timeout=30)
            msgs = data.get("messages") or []
            top = int(msgs[0].get("localId") or 0) if msgs else 0
        except Exception:
            continue
        if top >= local_id:
            cands.append((top - local_id, talker))
        if len(cands) >= 6:
            break

    cands.sort()
    for _gap, talker in cands[:3]:
        msg = await _refetch_with_media(wf, talker, local_id)
        if msg and _is_image_msg(msg):
            cache[local_id] = talker
            log.info(f"按 localId={local_id} 猜出会话 {talker}")
            return talker
    return ""


async def fetch_image(wf, msg: dict, talker: str = "") -> Optional[tuple[bytes, str]]:
    """从一条消息里取出图片字节 → (bytes, mime)；取不到返回 None。

    2026-10-18 起**本地优先、Alpha 兜底**：

      ⓪ 本地：消息里的 <img md5="…"> → reader.local_media()（或 kind=local 的
         reader.media_bytes）→ hardlink 索引 → .dat → 解密 → wxgf 转 PNG；
         本地失败（没 key / 索引无此 md5 / 文件不在 / 解密失败）**不抛**，继续 ①；
      ① 消息上已经有 mediaUrl / mediaLocalPath（该消息是带 media=1 请求来的）
      ② 知道群 ID（msg.talker / msg.sessionId / 参数 talker）→ 带 media=1 重新请求那条消息
      ③ 群 ID 不明 → 扫描会话列表按 localId 猜（有缓存）

    全部失败就老实返回 None，绝不伪造（task-121：8 字节假图就是这么混进来的）。
    talker 是可选的第 3 个参数，不传也兼容契约里的 fetch_image(wf, msg) 调用方式。
    """
    if not isinstance(msg, dict) or not _is_image_msg(msg):
        return None
    got = await _local_image(wf, msg)
    if got:
        log.info("🖼️ 本地取图成功：%d 字节 / %s", len(got[0]), got[1])
        return got
    return await _fetch_image(wf, msg, talker, 0)


async def _fetch_image(wf, msg: dict, talker: str, depth: int) -> Optional[tuple[bytes, str]]:
    if not isinstance(msg, dict) or not _is_image_msg(msg):
        return None
    if depth > 2:                            # 防死循环：回查最多两轮
        return None

    # ①-a 本地路径直读（WeFlow 已经把图解密导出到磁盘了）
    # 🔴 安全审计 M2（上轮报了没修，本次修）：路径来自响应，必须先过白名单 ——
    #    只允许 WeFlow 媒体缓存根目录内的普通文件；UNC/设备路径、根目录外、拿不到根目录
    #    一律**拒绝**（fail-closed）+ warning，然后退到 ①-b 用 mediaUrl 下载（正常取图不受影响）。
    local_path = str(msg.get("mediaLocalPath") or "").strip()
    if local_path:
        _ok, _why = _local_media_ok(wf, local_path)
        if not _ok:
            log.warning("⛔ 拒绝读取 mediaLocalPath=%r：%s（改用 mediaUrl）",
                        local_path[:120], _why)
        else:
            try:
                with open(local_path, "rb") as f:
                    data = f.read()
                if data:
                    return data, _sniff_mime(data, _mime_of(msg, local_path))
            except OSError as e:
                log.warning(f"mediaLocalPath 读不到（{e}），改用 mediaUrl")

    # ①-b 直接下载（只在 mediaUrl 属于 WeFlow 自己时才发请求 / 才带鉴权头）
    url = _media_url_of(msg)
    if url:
        _ok, _why = _wf_url_ok(wf, url)
        if not _ok:
            log.warning("⛔ 跳过 mediaUrl（%s）：%s", _why, str(url)[:120])
        else:
            try:
                data = await _http_get_bytes(wf, url)
                if data:
                    return data, _sniff_mime(data, _mime_of(msg, url))
            except Exception as e:
                log.warning(f"下载 mediaUrl 失败：{e}")

    # ②/③ 没有 mediaUrl → 带 media=1 重新请求（仅旧 WeFlow/Alpha 通道）。
    # 本地只读通道没有 REST base，不能让这条遗留分支去猜 localId；
    # 本地 .dat 取不到就是取不到，交给上层如实告诉模型/用户。
    if getattr(wf, "kind", "") == "local":
        log.debug("本地只读通道：跳过 WeFlow media=1 旧兜底")
        return None
    try:
        local_id = int(msg.get("localId") or 0)
    except (TypeError, ValueError):
        local_id = 0
    if not local_id:
        log.info("这条图片消息没有 localId，无法回查 mediaUrl")
        return None

    tk = talker or _extract_talker(msg)
    if not tk:
        tk = await _guess_talker_by_local_id(wf, local_id)
    if not tk:
        log.info(f"猜不出 localId={local_id} 属于哪个会话，取不到图片")
        return None

    found = await _refetch_with_media(wf, tk, local_id)
    if not found:
        log.info(f"带 media=1 回查 localId={local_id} 没拿到媒体信息")
        return None
    if not (found.get("mediaUrl") or found.get("mediaLocalPath")):
        log.info(f"回查到的 localId={local_id} 没有 mediaUrl（可能本地没这张图）")
        return None
    return await _fetch_image(wf, found, tk, depth + 1)


# ================================================================ 3. 总结

async def _call_maybe_async(fn, *args, **kwargs):
    """store.recent() 可能是同步的也可能是异步的 —— 两种都兼容"""
    out = fn(*args, **kwargs)
    if inspect.isawaitable(out):
        out = await out
    return out


def _line_of(item: dict, max_len: int = 200) -> str:
    name = str(item.get("speaker") or item.get("sender") or "未知").strip() or "未知"
    text = _flatten(str(item.get("content") or ""))
    if not text:
        return ""
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
    return f"{name}：{text}"


async def run_summarize(store, group_id: str, n: int, brain,
                        instruction: str = "") -> str:
    """取最近 n 条消息 → 拼成 transcript → 让 brain 总结，返回总结文本。

    - store.recent(group_id, n) 返回 [{"uid","ts","sender","speaker","content","is_own"}, ...] 按 ts 升序
    - store 返回不够 n 条就按实际条数来
    - 空列表返回友好提示，不抛异常
    """
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = DEFAULT_SUMMARIZE_N
    if n > MAX_SUMMARIZE_N:
        n = MAX_SUMMARIZE_N                  # 契约：上限 500
    if n < 1:
        n = 1

    try:
        recent = getattr(store, "recent")
    except AttributeError:
        return "（记忆还没接上：store 不能读消息，总结用不了）"

    try:
        items = await _call_maybe_async(recent, group_id, n)
    except Exception as e:
        log.error(f"读取最近消息失败：{e}", exc_info=True)
        return "（读聊天记录失败了，等下再试）"

    items = list(items or [])
    lines = []
    for it in items:
        if not isinstance(it, dict):
            continue
        line = _line_of(it)
        if line:
            lines.append(line)

    if not lines:
        return "（群里最近没有可总结的消息，我这儿一条都没存到）"

    transcript = "\n".join(lines)
    if len(transcript) > 12000:              # 别把关口撑爆
        transcript = transcript[-12000:]

    log.info(f"总结：{len(lines)} 条消息 / {len(transcript)} 字符 → {getattr(brain, 'model', '?')}")
    summary = await _call_maybe_async(
        brain.summarize, transcript, instruction or DEFAULT_SUMMARY_INSTRUCTION
    )
    summary = (summary or "").strip()
    if not summary:
        return "（总结不出来，模型没返回内容）"
    return summary
