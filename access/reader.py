
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time
from collections import OrderedDict, namedtuple
from pathlib import Path
from typing import AsyncIterator, Optional

import httpx

from accounts import resolve

log = logging.getLogger("access.reader")

TYPE_TEXT = 1
# 微信 @ 人后面跟的是 U+2005（四点空格），不是普通空格 U+0020
MENTION_SEPS = ("\u2005", " ", "\u00a0", "\t")
# Alpha 的 refs 拿不到时，从 rawContent 的 XML 兜底解析被引用者
REFERMSG_FROMUSR_RE = re.compile(r"<refermsg>.*?<fromusr>(.*?)</fromusr>", re.S)
# 2026-10-18：微信 4.x 的 refermsg 里 **fromusr 是会话 id（群 id）**，被引用消息的

REFERMSG_CHATUSR_RE = re.compile(r"<refermsg>.*?<chatusr>(.*?)</chatusr>", re.S)

DEFAULT_BASE_URL = "http://127.0.0.1:5031"
DEFAULT_TIMEOUT = 20.0
DEFAULT_POLL_INTERVAL = 2.0
READER_KINDS = ("alpha", "weflow", "local")
#: Alpha 失败后的降级目标："" = 关闭（默认，保持纯 alpha）；"local" = 切本地只读
READER_FALLBACKS = ("", "local")
#: 本地只读的 key 缓存目录（%LOCALAPPDATA% 下；与 access/local_reader.py 同一份）
DEFAULT_LOCAL_KEYS_FOLDER = "wxbot-local-reader"


MAX_MESSAGES = 10000        # /api/v1/messages limit 上限（10001 -> 400）
MAX_SESSIONS = 1000         # sessions 分页保护上限（>100 会话必须循环拉全）
SESSIONS_PAGE_SIZE = 200
MESSAGES_DEFAULT_LIMIT = 50 # 对外默认值保持不变
SSE_PATH = "/api/v1/push/messages"
ACCOUNTS_PATH = "/api/v1/accounts"   # accountId(UUID) 的唯一权威来源
SSE_READ_TIMEOUT = 60.0     # 心跳 10s 一行；留 6 个心跳的余量（报告 §5.8 #4）
# 账号列表缓存时长：SSE 重连不重复打 Alpha；过期后重连会刷新一次，
# 账号被重新登记（UUID 变了）最多 60s 自动跟上。
SSE_ACCOUNT_CACHE_TTL = 60.0

DEFAULT_SSE = True
DEFAULT_SSE_MAX_FAILURES = 3
DEFAULT_SSE_BACKOFF_BASE = 1.0
DEFAULT_SSE_BACKOFF_CAP = 30.0

# 群级去重表：每个 conversation 只保留最近 N 条键（内存有界）。
# N 不是「每轮保留消息数」，只是去重键的滑动窗口；太小会在长静默后重放旧消息。
DEFAULT_DEDUPE_MAX_PER_CONVERSATION = 2000

_SHA256_RE = re.compile(r"([0-9a-fA-F]{64})")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
# Alpha 的 subject_id 是微信数据目录名（wxid_xxx_<4位hex>），
# accounts.Account.subject_id 是登录 wxid（不带后缀）。比较前归一化。
_WXID_DIR_SUFFIX_RE = re.compile(r"^(wxid_[0-9A-Za-z]+)_[0-9a-fA-F]{4}$")


def _wxid_key(value) -> str:
    """wxid 归一化：去掉 Alpha 数据目录的 4 位 hex 后缀，统一小写。"""
    text = str(value or "").strip()
    match = _WXID_DIR_SUFFIX_RE.match(text)
    return (match.group(1) if match else text).lower()

# 全机只有 8 个 SSE 订阅位（第 9 条 429 push.subscriber_limit）。
# 单进程只允许 1 条：多个 AlphaReader（切号/演练）共用这一个槽，
# 拿不到就回退轮询，绝不去抢第 2 个位。
_SSE_SLOT = {"owner": None}


class _SseFatal(Exception):
    """重试也没用的 SSE 错误（401/403/404/409/路由不存在）。"""


class _SseTransient(Exception):
    """可重试的 SSE 错误（5xx / 连接断开 / 429 订阅位满 / stream.error）。"""


def _sse_http_error(status: int, body: str = "", content_type: str = ""):
    """按状态码决定「立刻回退」还是「退避重连」。"""
    snippet = (body or "").replace("\n", " ")[:160]
    text = "HTTP %s%s%s" % (status, (" " + snippet) if snippet else "",
                            (" [" + content_type + "]") if content_type else "")
    if status in (400, 401, 403, 404, 405, 409, 422):
        return _SseFatal(text)
    return _SseTransient(text)


def _as_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "y"):
        return True
    if text in ("0", "false", "no", "off", "n"):
        return False
    return default


def _as_positive_float(value, default: float, minimum: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number < minimum:
        return default
    return number


# ============================================================
# 本地只读（kind=local / reader.fallback=local）的默认路径
# ============================================================
def _default_local_keys_path(wxid: str) -> str:
    """key 缓存默认路径：%LOCALAPPDATA%/wxbot-local-reader/<wxid>.json。

    与 access/local_reader.py 的 _default_keys_path **同一口径**，但这里只算路径、
    不建目录（未配置本地通道时不留任何副作用）。
    """
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    safe = re.sub(r"[^0-9A-Za-z_.-]+", "_", str(wxid or "default"))
    return os.path.join(base, DEFAULT_LOCAL_KEYS_FOLDER, safe + ".json")


def _db_storage_dir(location) -> str:
    """从「库路径」定位 db_storage 目录（location 是目录 / 文件 / 子路径都认）。"""
    text = str(location or "").strip()
    if not text:
        return ""
    try:
        path = Path(os.path.abspath(text))
    except (OSError, ValueError):
        return ""
    cur = path
    for _ in range(5):
        if cur.name.lower() == "db_storage":
            return str(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    # 兜底：目录里直接有 session/ 或 message/ 子目录也算数据根
    try:
        if path.is_dir() and ((path / "session").is_dir() or (path / "message").is_dir()):
            return str(path)
    except OSError:
        pass
    return ""


def _guess_local_data_dir(wxid: str) -> str:
    """按微信 4.x 默认布局猜数据目录：%USERPROFILE%/xwechat_files/<wxid>*_xxxx/db_storage。

    只读目录、不创建；找不到返回 ""（由 LocalReader 自己报明确的错）。
    """
    wxid = str(wxid or "").strip()
    if not wxid:
        return ""
    root = Path(os.environ.get("USERPROFILE") or os.path.expanduser("~")) / "xwechat_files"
    try:
        names = os.listdir(root)
    except OSError:
        return ""
    cands = []
    for name in names:
        if not str(name).startswith(wxid):
            continue
        path = root / name / "db_storage"
        try:
            if path.is_dir():
                cands.append(path)
        except OSError:
            continue
    if not cands:
        return ""
    try:
        return str(max(cands, key=lambda p: p.stat().st_mtime))
    except OSError:
        return str(cands[0])


def _resolve_local_data_dir(explicit, source_location, wxid) -> str:
    """data_dir 优先级：显式参数/配置 > 账号数据源/配置里的 source_database > 默认布局。"""
    if explicit:
        found = _db_storage_dir(explicit)
        return found or os.path.abspath(str(explicit))
    found = _db_storage_dir(source_location)
    if found:
        return found
    return _guess_local_data_dir(wxid)


_IMAGE_MAGICS = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
)


def _sniff_image_mime(data: bytes, fallback: str = "image/jpeg") -> str:
    """按魔数判图片 mime（Alpha 的 media_bytes 只回裸字节，没有 mime）。"""
    head = bytes(data or b"")[:16]
    for magic, mime in _IMAGE_MAGICS:
        if head.startswith(magic):
            return mime
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:4] == b"wxgf":
        return "image/wxgf"
    return fallback


def _as_media(value):
    """把「裸 bytes」或「(bytes, mime)」统一成 (bytes, mime)。"""
    if isinstance(value, tuple) and len(value) == 2 and isinstance(
            value[0], (bytes, bytearray)):
        return bytes(value[0]), str(value[1] or "application/octet-stream")
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        return raw, _sniff_image_mime(raw)
    raise TypeError("media_bytes 返回类型非法：%r" % (type(value).__name__,))


def _local_data_dir_of(settings, account) -> str:
    """settings/账号数据源 -> db_storage 目录；拿不到返回 ""。

    与 LocalReader 的推导规则一致（location 可能是 db_storage，也可能是
    session/session.db 这类文件路径）。
    """
    loc = str((settings or {}).get("data_dir") or "")
    if not loc and account is not None and hasattr(account, "source"):
        try:
            src = account.source("session")
        except Exception:                   # noqa: BLE001 - 账号没有数据源就当没有
            src = None
        loc = str(getattr(src, "location", "") or "")
    if not loc:
        return ""
    loc = os.path.abspath(loc)
    base = os.path.basename(loc.rstrip("\\/")).lower()
    if (base == "db_storage"
            or os.path.isdir(os.path.join(loc, "session"))
            or os.path.isdir(os.path.join(loc, "message"))):
        return loc
    return os.path.dirname(os.path.dirname(loc))


def _short_reason(value, limit: int = 300) -> str:
    """把异常/多行错误压成单行短串（日志与 /api/status 都别被换行拆散）。"""
    return " ".join(str(value or "").split())[:limit]


def _normalize_fallback(value) -> str:
    """reader.fallback 归一：只认 local；其它值一律按关闭（不改变默认行为）。"""
    text = str(value or "").strip().lower()
    if text in ("", "off", "none", "false", "0", "no"):
        return ""
    if text == "local":
        return "local"
    log.warning("未知 reader.fallback=%r（只支持 local），按关闭处理", value)
    return ""

# 环境变量兜底（按顺序取第一个非空）
_SECRET_ENV_KEYS = ("ALPHA_TOKEN", "WECHAT_AI_ALPHA_TOKEN")


# ============================================================
# 配置解析
# ============================================================
def _resolve_secret(value) -> str:
    """把 secret 引用解析成明文。只支持 env:NAME（vault 由上层密钥库实现）。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if raw.startswith("env:"):
        return os.environ.get(raw[4:].strip(), "").strip()
    if raw.startswith("vault://"):
        log.warning("vault:// 密钥引用尚未接入（%s），本轮 token 为空", raw)
        return ""
    return raw


def _flatten_reader_config(config: Optional[dict]) -> dict:
    """兼容两种传法：完整 cfg（含 reader/weflow）或已经切好的 reader 段。

    旧 bot.py 的合并语义：reader.* 覆盖 weflow.*，且空值不覆盖。
    这里保留同样的语义，保证同一份 config.yaml 在 v2 里读出来一致。
    """
    if not isinstance(config, dict):
        return {}
    if "reader" in config or "weflow" in config:
        raw = {}
        wf = config.get("weflow") or {}
        if isinstance(wf, dict):
            raw.update(wf)
        rd = config.get("reader") or {}
        if isinstance(rd, dict):
            raw.update({k: v for k, v in rd.items() if v not in (None, "")})
        return raw
    return dict(config)


def _account_access_override(account, base_dir=".") -> dict:
    """读取每号可选覆盖文件：data/accounts/<id>/access.json。

    为什么走 resolve 而不是自己拼路径：路径铁律（切号只换一半的坑）。
    读不到 / 格式坏 -> 忽略：读通道不应因为一个调试文件起不来。
    """
    try:
        base = resolve(account.id, "data_dir", base_dir=base_dir)["path"]
        path = Path(base) / "access.json"
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:  # noqa: BLE001
        log.warning("读取账号通道配置失败（忽略）：%s", exc)
        return {}


def _dedupe(items) -> list:
    out = []
    seen = set()
    for item in items:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _collect_aliases(account, config) -> list:

    items = []
    if isinstance(config, dict):
        bot = config.get("bot") or {}
        if isinstance(bot, dict):
            aliases = bot.get("name_aliases") or []
            if isinstance(aliases, str):
                aliases = [aliases]
            items.extend(aliases)
    items.append(getattr(account, "display_name", "") or "")
    return _dedupe(items)


def reader_settings(account, config=None, *, base_dir=".", kind=None, base_url=None,
                    token=None, timeout=None, poll_interval=None,
                    source_database=None, dedupe_max_per_conversation=None,
                    fallback=None, data_dir=None, keys_json=None, wxid=None) -> dict:
    """解析读通道配置（默认 -> config -> 每号 access.json -> 显式传参）。

    返回 dict：kind / base_url / token / timeout / poll_interval /
              source_database / name_aliases /
              sse / sse_max_failures / sse_backoff_base / sse_backoff_cap /
              dedupe_max_per_conversation /
              fallback / wxid / data_dir / keys_json（后三项是本地只读用的）。

    本地只读参数（kind=local 或 fallback=local 时才解析）：
      · wxid      —— 账号 subject_id 为权威；缺省才用配置/传参；
      · data_dir  —— 显式参数 > source_database/账号数据源 > 微信默认布局；
      · keys_json —— 显式参数/配置 > %LOCALAPPDATA%/wxbot-local-reader/<wxid>.json。
    未配置本地通道时这三个键保持空串/原值，Alpha 路径一个字节都不变。

    为什么把顺序写死：切号时最容易出的错是「参数来自两处、各说各话」。
    顺序固定 + 每号文件兜底，才能保证「同一账号在测试与生产读到同一套参数」。
    """
    if account is None:
        raise TypeError("reader_settings 需要 accounts.Account（账号身份不能缺省）")
    cfg = _flatten_reader_config(config)
    env_token = next((os.environ.get(k, "") for k in _SECRET_ENV_KEYS if os.environ.get(k)), "")
    settings = {
        "kind": "alpha",
        "base_url": os.environ.get("ALPHA_BASE_URL") or DEFAULT_BASE_URL,
        "token": env_token,
        "timeout": DEFAULT_TIMEOUT,
        "poll_interval": DEFAULT_POLL_INTERVAL,
        "source_database": "",
        "name_aliases": [],
        "sse": DEFAULT_SSE,
        "sse_max_failures": DEFAULT_SSE_MAX_FAILURES,
        "sse_backoff_base": DEFAULT_SSE_BACKOFF_BASE,
        "sse_backoff_cap": DEFAULT_SSE_BACKOFF_CAP,
        "dedupe_max_per_conversation": DEFAULT_DEDUPE_MAX_PER_CONVERSATION,
        # 本地只读 / 降级参数（默认关闭；alpha 路径不会读它们）
        "fallback": "",
        "wxid": "",
        "data_dir": "",
        "keys_json": "",
    }
    for key in ("kind", "base_url", "token", "timeout", "poll_interval",
                "source_database", "name_aliases",
                "sse", "sse_max_failures", "sse_backoff_base", "sse_backoff_cap",
                "dedupe_max_per_conversation",
                "fallback", "wxid", "data_dir", "keys_json"):
        value = cfg.get(key)
        if value not in (None, ""):
            settings[key] = value
    settings.update(_account_access_override(account, base_dir))
    for key, value in (("kind", kind), ("base_url", base_url), ("token", token),
                       ("timeout", timeout), ("poll_interval", poll_interval),
                       ("source_database", source_database),
                       ("fallback", fallback), ("wxid", wxid),
                       ("data_dir", data_dir), ("keys_json", keys_json),
                       ("dedupe_max_per_conversation",
                        dedupe_max_per_conversation)):
        if value is not None and value != "":
            settings[key] = value

    settings["kind"] = str(settings.get("kind") or "alpha").strip().lower()
    if settings["kind"] not in READER_KINDS:
        log.warning("未知 reader.kind=%r，按 alpha 处理", settings["kind"])
        settings["kind"] = "alpha"
    settings["base_url"] = str(settings.get("base_url") or DEFAULT_BASE_URL).strip().rstrip("/")
    settings["token"] = _resolve_secret(settings.get("token"))
    try:
        settings["timeout"] = float(settings.get("timeout") or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        log.warning("reader.timeout 非法（%r），用默认 %s", settings.get("timeout"), DEFAULT_TIMEOUT)
        settings["timeout"] = DEFAULT_TIMEOUT
    try:
        settings["poll_interval"] = max(0.05, float(settings.get("poll_interval") or DEFAULT_POLL_INTERVAL))
    except (TypeError, ValueError):
        settings["poll_interval"] = DEFAULT_POLL_INTERVAL
    # SSE 配置：布尔/次数/退避底与上限。非法值一律回默认，绝不让一个手滑的
    # access.json 把读通道搞得连不上 Alpha。
    settings["sse"] = _as_bool(settings.get("sse"), DEFAULT_SSE)
    try:
        settings["sse_max_failures"] = max(1, int(settings.get("sse_max_failures")
                                                or DEFAULT_SSE_MAX_FAILURES))
    except (TypeError, ValueError):
        settings["sse_max_failures"] = DEFAULT_SSE_MAX_FAILURES
    settings["sse_backoff_base"] = _as_positive_float(
        settings.get("sse_backoff_base"), DEFAULT_SSE_BACKOFF_BASE, minimum=0.0)
    settings["sse_backoff_cap"] = _as_positive_float(
        settings.get("sse_backoff_cap"), DEFAULT_SSE_BACKOFF_CAP,
        minimum=settings["sse_backoff_base"])
    # 去重表容量：非法/0/负数一律回默认，绝不让手滑配置把去重关掉。
    try:
        dedupe_max = int(settings.get("dedupe_max_per_conversation")
                         or DEFAULT_DEDUPE_MAX_PER_CONVERSATION)
    except (TypeError, ValueError):
        dedupe_max = 0
    if dedupe_max < 1:
        log.warning("reader.dedupe_max_per_conversation=%r 非法，用默认 %s",
                    settings.get("dedupe_max_per_conversation"),
                    DEFAULT_DEDUPE_MAX_PER_CONVERSATION)
        dedupe_max = DEFAULT_DEDUPE_MAX_PER_CONVERSATION
    settings["dedupe_max_per_conversation"] = dedupe_max
    # 数据源以账号绑定为权威；配置里的 source_database 只在账号缺源时兜底
    source = account.source("session")
    source_location = getattr(source, "location", "") if source else ""
    settings["source_database"] = str(source_location or settings.get("source_database") or "")
    aliases = settings.get("name_aliases") or []
    if isinstance(aliases, str):
        aliases = [aliases]
    settings["name_aliases"] = _dedupe(list(aliases) + _collect_aliases(account, config))

    # ---- 本地只读 / 降级参数（只在 kind=local 或 fallback=local 时解析路径）----
    settings["fallback"] = _normalize_fallback(settings.get("fallback"))
    account_wxid = str(getattr(account, "subject_id", "") or "").strip()
    settings["wxid"] = account_wxid or str(settings.get("wxid") or "").strip()
    local_enabled = settings["kind"] == "local" or settings["fallback"] == "local"
    if local_enabled:
        settings["data_dir"] = _resolve_local_data_dir(
            settings.get("data_dir"), settings["source_database"], settings["wxid"])
        settings["keys_json"] = (str(settings.get("keys_json") or "").strip()
                                 or (_default_local_keys_path(settings["wxid"])
                                     if settings["wxid"] else ""))
    else:
        settings["data_dir"] = str(settings.get("data_dir") or "")
        settings["keys_json"] = str(settings.get("keys_json") or "")
    return settings


# ============================================================
# 消息工具（与旧 WeFlowClient 同名同义）
# ============================================================
def appmsg_type(msg: dict) -> int:
    """复合消息类型：localType 的高 32 位。"""
    return int(msg.get("localType") or 0) >> 32


def is_text(msg: dict) -> bool:
    """是否可当文本处理。

    注意：Alpha 把非文本 kind 的 localType 记 0，appmsg_type 也是 0，
    所以这里会对非文本消息返回 True —— 旧实现原样行为，迁入期保持一致。
    """
    local_type = int(msg.get("localType") or 0)
    if local_type == TYPE_TEXT:
        return True
    return appmsg_type(msg) in (0,)


def is_own(msg: dict) -> bool:
    """isSend=1 是机器人自己发的 —— 必须跳过，否则自己回自己。"""
    return int(msg.get("isSend") or 0) == 1


def quoted_sender(msg: dict) -> Optional[str]:
    """引用消息的**被引用者 wxid**：优先 Alpha refs，其次 rawContent/content XML。

    2026-10-18 修：微信 4.x refermsg 的 <fromusr> 是**会话 id（群 id）**，不是发送者；
    被引用消息的真正发送者在 <chatusr>。两处来源都要**先找 chatusr** ——
    之前 rawContent 优先且老格式只有 fromusr，把 content 里的 chatusr 挡住了：
    引用机器人自己的消息被判成「引用的别人」，不触发回复。
    """
    refs = (msg.get("_alpha") or {}).get("refs") or []
    for ref in refs:
        sid = str((ref or {}).get("sender_id") or "").strip() if isinstance(ref, dict) else ""
        # 2026-10-18：refs.sender_id 对引用消息可能是**群 id**（@chatroom）——
        # 那不是发送者，交给下面的 XML（chatusr）判断。
        if sid and not sid.endswith("@chatroom"):
            return sid
    sources = (msg.get("content"), msg.get("rawContent"),
               (msg.get("_raw") or {}).get("content"),
               (msg.get("_raw") or {}).get("rawContent"))
    texts = [str(s) for s in sources if s]
    for raw in texts:                            # 4.x：chatusr 才是发送者（优先）
        m = REFERMSG_CHATUSR_RE.search(raw)
        if m:
            return m.group(1).strip()
    for raw in texts:                            # 旧格式：fromusr 才是发送者
        m = REFERMSG_FROMUSR_RE.search(raw)
        if m:
            return m.group(1).strip()
    return None


def parse_mention_text(content: str, names=None) -> Optional[str]:

    if not content:
        return None
    candidates = []
    for name in (names or []):
        text = str(name or "").strip()
        if text:
            candidates.append(text)
    seen = set()
    hit = False
    text = content
    for name in candidates:
        if name in seen:
            continue
        seen.add(name)

        #    U+2005 是「@成员丙」的结束符，后面紧跟的「小助手」只是正文；
        #    旧 pattern 里的 "\u2005" + name 会把别人 @ 后面的机器人名字误判成 @机器人。
        #    微信 @ 必然带 @，所以只认 @name / @name+U+2005 两种，不再认裸 U+2005+name。
        for pattern in ("@" + name + "\u2005", "@" + name):
            if pattern in text:
                hit = True
                text = text.replace(pattern, "")
    if not hit:
        return None
    # 收尾：去掉微信 @ 残留的不可见字符与多余空白
    for ch in ("\u2005", "\u200b", "\u2060"):
        text = text.replace(ch, " ")
    return " ".join(text.split()).strip()


def _cursor(msg: dict) -> tuple:
    """轮询游标：(毫秒时间戳, localId)。

    注意：这是「同一账号、同一会话内读到哪了」的游标，**不是去重键**。
    跨账号身份见 message_identity() / MessageDeduper —— 绝不能把本函数返回值
    当公共键：localId 只是账号库内的行号（报告 §6.4），不同账号会碰撞。
    """
    try:
        seq = int(msg.get("sortSeq") or 0)
    except (TypeError, ValueError):
        seq = 0
    try:
        lid = int(msg.get("localId") or 0)
    except (TypeError, ValueError):
        lid = 0
    return (seq, lid)


# ============================================================
# 消息身份 / 群级去重（跨账号公共消息池的地基）
# ============================================================
class MessageIdentity(namedtuple(
        "MessageIdentity", "key conversation_id server_id local_id basis")):
    """一条消息的稳定身份。

    key            去重键（server_id 优先；回退键含 conversation_id）
    conversation_id 群/会话 ID（跨账号相同，也是去重表的分区键）
    server_id      微信服务器消息 ID（跨账号同一条消息相同；缺失为空串）
    local_id       账号库内行号（**只在同一账号内唯一**，不能单独当公共键）
    basis          "server_id" / "conversation_local"（键的来源，便于排查）
    """
    __slots__ = ()


def _alpha_raw_message(msg: dict) -> Optional[dict]:
    """取 _alpha.raw（有就优先用它判断 server_id，避免 platform 兜底串味）。"""
    alpha = msg.get("_alpha")
    if isinstance(alpha, dict):
        raw = alpha.get("raw")
        if isinstance(raw, dict):
            return raw
    return None


def _id_text(value) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in ("none", "null"):
        return ""
    return text


def _server_id_text(value) -> str:
    """server_id 规范化：空 / 0 / 负数都视为「没有」。

    微信 server_id 是正整数（报告 §6.4）；字符串数字统一成十进制字符串，
    非数字的非空值原样保留（不同 Alpha 版本可能给字符串 ID）。
    """
    text = _id_text(value)
    if not text:
        return ""
    try:
        number = int(text)
    except (TypeError, ValueError):
        return text
    return str(number) if number > 0 else ""


def _message_conversation_id(msg: dict) -> str:
    for key in ("conversation_id", "conversationId"):
        text = _id_text(msg.get(key))
        if text:
            return text
    raw = _alpha_raw_message(msg)
    if raw is not None:
        text = _id_text(raw.get("conversation_id") or raw.get("conversationId"))
        if text:
            return text
    # stream 里还会补 talker / sessionId（SSE 事件外壳的会话字段）
    for key in ("talker", "sessionId", "session_id"):
        text = _id_text(msg.get(key))
        if text:
            return text
    return ""


def _message_server_id(msg: dict) -> str:
    """取真正的 server_id。

    有 _alpha.raw 时只看 raw.server_id —— 顶层 serverId 在 _to_weflow 里是
    「server_id or platform_message_id」的兼容映射，platform_message_id 不是
    报告认定的跨账号键，不能拿来顶包（否则又可能误删）。
    """
    raw = _alpha_raw_message(msg)
    if raw is not None:
        value = raw.get("server_id")
        if value in (None, ""):
            # message.new 的字段名尚未定型：原始 payload 也可能用 camelCase。
            for key in ("serverId", "svrId", "msgSvrId"):
                value = raw.get(key)
                if value not in (None, ""):
                    break
        return _server_id_text(value)
    return _server_id_text(msg.get("server_id") or msg.get("serverId"))


def _message_local_id(msg: dict) -> str:
    text = _id_text(msg.get("localId"))
    if text:
        return text
    raw = _alpha_raw_message(msg)
    if raw is not None:
        text = _id_text(raw.get("local_id") or raw.get("localId"))
        if text:
            return text
    return _id_text(msg.get("local_id"))


def message_identity(msg: dict) -> Optional[MessageIdentity]:

    if not isinstance(msg, dict):
        return None
    conversation_id = _message_conversation_id(msg)
    server_id = _message_server_id(msg)
    local_id = _message_local_id(msg)
    if server_id:
        return MessageIdentity(("server_id", server_id), conversation_id,
                               server_id, local_id, "server_id")
    if conversation_id and local_id:
        return MessageIdentity(
            ("conversation_local", conversation_id, local_id),
            conversation_id, "", local_id, "conversation_local")
    return None


class MessageDeduper:


    def __init__(self, max_per_conversation=DEFAULT_DEDUPE_MAX_PER_CONVERSATION):
        try:
            limit = int(max_per_conversation)
        except (TypeError, ValueError):
            limit = 0
        if limit < 1:
            limit = DEFAULT_DEDUPE_MAX_PER_CONVERSATION
        self.max_per_conversation = limit
        self._buckets = {}          # conversation_id -> OrderedDict[key, None]
        self.accepted = 0
        self.duplicates = 0
        self.evicted = 0

    def identity(self, msg: dict) -> Optional[MessageIdentity]:
        return message_identity(msg)

    def is_duplicate(self, msg: dict) -> bool:
        """只查不记（排查/测试用）。"""
        identity = message_identity(msg)
        if identity is None:
            return False
        bucket = self._buckets.get(identity.conversation_id)
        return bool(bucket) and identity.key in bucket

    def remember(self, msg: dict) -> bool:
        """记一条消息；返回 True=新消息，False=重复。

        返回 True 的另一种情况：消息没有安全键（identity is None）——
        此时不拦，保证「宁可重复，绝不误删」。
        """
        return self.remember_identity(message_identity(msg))

    def remember_identity(self, identity: Optional[MessageIdentity]) -> bool:
        if identity is None:
            return True
        bucket = self._buckets.get(identity.conversation_id)
        if bucket is None:
            bucket = OrderedDict()
            self._buckets[identity.conversation_id] = bucket
        if identity.key in bucket:
            self.duplicates += 1
            return False
        bucket[identity.key] = None
        self.accepted += 1
        # 每群只留最近 N 条键；超了从最旧开始淘汰（不 move_to_end，
        # 这样「最旧」= 最早记入，边界可预测，测试也稳定）。
        while len(bucket) > self.max_per_conversation:
            bucket.popitem(last=False)
            self.evicted += 1
        return True

    def clear(self) -> None:
        self._buckets.clear()

    def stats(self) -> dict:
        return {
            "max_per_conversation": self.max_per_conversation,
            "conversations": len(self._buckets),
            "keys": sum(len(bucket) for bucket in self._buckets.values()),
            "accepted": self.accepted,
            "duplicates": self.duplicates,
            "evicted": self.evicted,
        }


# ============================================================
# Alpha 读通道
# ============================================================
class AlphaReader:


    kind = "alpha"

    def __init__(self, account, config=None, *, base_dir=".", transport=None,
                 base_url=None, token=None, timeout=None, poll_interval=None,
                 self_wxid=None, name_aliases=None, sse=None,
                 sse_max_failures=None, sse_backoff_base=None,
                 sse_backoff_cap=None,
                 dedupe_max_per_conversation=None, deduper=None):
        if account is None:
            raise TypeError("AlphaReader 需要 accounts.Account（账号身份不能缺省）")
        self.account = account
        self.account_id = getattr(account, "id", "")
        self.settings = reader_settings(
            account, config, base_dir=base_dir, base_url=base_url, token=token,
            timeout=timeout, poll_interval=poll_interval,
            dedupe_max_per_conversation=dedupe_max_per_conversation,
        )
        self.base = self.settings["base_url"]
        self.token = self.settings["token"]
        self.headers = {"Authorization": "Bearer " + self.token} if self.token else {}
        self.timeout = self.settings["timeout"]
        self.poll_interval = self.settings["poll_interval"]
        self.source = account.source("session")
        self.source_location = self.settings["source_database"]
        # wxid 以账号为权威；只有账号没填时才用传入值（测试/临时演练）
        self.self_wxid = str(getattr(account, "subject_id", "") or self_wxid or "").strip()
        self._transport = transport
        self._c: Optional[httpx.AsyncClient] = None
        self._http_loop_key = 0
        self._last = {}            # talker -> 已推送的最大 (sortSeq, localId)
        self._member_cache = {}    # talker -> {wxid: 显示名}
        self._self_name = ""
        # ---- SSE（2026-10-17 接入；轮询保留为兜底）----
        self.sse_enabled = _as_bool(
            self.settings["sse"] if sse is None else sse, DEFAULT_SSE)
        try:
            self.sse_max_failures = max(1, int(
                self.settings["sse_max_failures"]
                if sse_max_failures is None else sse_max_failures))
        except (TypeError, ValueError):
            self.sse_max_failures = DEFAULT_SSE_MAX_FAILURES
        self.sse_backoff_base = _as_positive_float(
            self.settings["sse_backoff_base"] if sse_backoff_base is None
            else sse_backoff_base, DEFAULT_SSE_BACKOFF_BASE)
        self.sse_backoff_cap = _as_positive_float(
            self.settings["sse_backoff_cap"] if sse_backoff_cap is None
            else sse_backoff_cap, DEFAULT_SSE_BACKOFF_CAP,
            minimum=self.sse_backoff_base)
        self._sleep = asyncio.sleep   # 测试可替换（同步记录退避，不真等）
        self.sse_connected = False
        self.sse_fallback = False
        self.sse_last_error = ""
        self.sse_attempts = 0
        # ---- SSE 的 accountId（2026-10-18：多账号后必须显式指定）----
        # 权威来源是 GET /api/v1/accounts：按 wxid 把 Alpha 的 account UUID 映射出来。
        # 不能用 /api/v1/sessions 的 account_id 代替 —— 它只代表 Alpha **当前选中**

        self._alpha_account_id = ""
        self._alpha_account_id_at = 0.0   # monotonic；0 = 未解析/已失效
        self._alpha_account_id_verified = False  # True=由 /api/v1/accounts 按 wxid 命中
        self._alpha_accounts = []         # 最近一次 /api/v1/accounts 的条目
        self._alpha_accounts_at = 0.0     # monotonic；0 = 从未成功拉取
        self._alpha_accounts_seen = False # 成功拉到过账号列表（禁止再退回盲信 sessions）
        self._alpha_accounts_error = ""   # 拉取/映射失败原因（降级日志用）
        self._watermark_ms = 0        # stream.ready 的订阅起点水位
        # 消息级去重表：server_id 优先，按 conversation_id 分区、每群有界。
        # 默认本实例独占；做「群级公共消息池」时可把同一个 deduper 传给
        # 多个账号的 AlphaReader（跨账号同一条消息只 yield 一次）。
        if deduper is None:
            self.deduper = MessageDeduper(
                self.settings["dedupe_max_per_conversation"])
        else:
            self.deduper = deduper
            log.debug("AlphaReader 复用外部去重表（account=%s）", self.account_id)
        self._self_aliases = _dedupe(
            list(name_aliases or []) + list(self.settings.get("name_aliases") or [])
        )
        # 本地取图源（懒建；只碰 hardlink.db + msg/attach，不复制 db_storage）
        self._local_media = None
        if self.settings["kind"] != "alpha":
            log.warning("AlphaReader 收到 kind=%r，仍按 alpha 工作", self.settings["kind"])

    # ---------------- HTTP 连接复用 ----------------
    def _client(self) -> httpx.AsyncClient:

        loop = asyncio.get_running_loop()
        key = id(loop)
        if self._c is None or self._http_loop_key != key or self._c.is_closed:
            kwargs = {"timeout": self.timeout}
            if self._transport is not None:
                kwargs["transport"] = self._transport
            self._c = httpx.AsyncClient(**kwargs)
            self._http_loop_key = key
        return self._c

    async def aclose(self) -> None:
        """关掉复用的 client（测试 / 优雅退出用）。不调也没关系。"""
        client, self._c = self._c, None
        self._http_loop_key = 0
        if client is not None and not client.is_closed:
            try:
                await client.aclose()
            except Exception as exc:  # noqa: BLE001
                log.debug("关闭 HTTP client 出错（忽略）：%s", exc)

    # ---------------- 健康 ----------------
    async def health(self) -> dict:
        resp = await self._client().get(self.base + "/health", headers=self.headers)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            data = {"raw": data}
        ok = (data.get("status") == "ok") and (data.get("engine") == "responding")
        return {"success": ok, **data}

    # ---------------- 会话 ----------------
    async def sessions(self, limit: int = SESSIONS_PAGE_SIZE, offset: int = 0,
                       *, max_items: int = MAX_SESSIONS) -> list:
        """循环分页拉全会话（报告 §7.4：默认只回 100 条，>100 个群会静默丢群）。

        limit 是**每页**大小（不是总数），offset 是起始位置；内部按
        hasMore/nextOffset 一直翻到末页或 max_items（保护上限，防服务端
        永远回 hasMore=true 时把进程卡死在循环里）。
        """
        try:
            page_size = max(1, min(int(limit or SESSIONS_PAGE_SIZE), MAX_SESSIONS))
        except (TypeError, ValueError):
            page_size = SESSIONS_PAGE_SIZE
        try:
            cursor = max(0, int(offset or 0))
        except (TypeError, ValueError):
            cursor = 0
        try:
            max_items = max(1, int(max_items or MAX_SESSIONS))
        except (TypeError, ValueError):
            max_items = MAX_SESSIONS

        out = []
        seen = set()
        pages = 0
        while len(out) < max_items:
            resp = await self._client().get(
                self.base + "/api/v1/sessions",
                params={"limit": page_size, "offset": cursor},
                headers=self.headers,
            )
            resp.raise_for_status()
            data = resp.json()
            self._note_account_id(data)
            items = (data.get("items") if isinstance(data, dict) else None) or []
            added = 0
            for item in items:
                if not isinstance(item, dict):
                    continue
                key = item.get("id")
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                name = item.get("display_name") or item.get("id")
                try:
                    is_group = int(item.get("kind") or 0) == 2
                except (TypeError, ValueError):
                    is_group = str(item.get("kind") or "").lower() == "group"
                out.append({**item, "talker": item.get("id"), "name": name,
                            "nickname": name, "is_group": is_group})
                added += 1
                if len(out) >= max_items:
                    break
            if not items or not added:
                break
            has_more = data.get("hasMore") if isinstance(data, dict) else None
            if has_more is False:
                break
            if has_more is None and len(items) < page_size:
                # 老服务端/假 HTTP 不给 hasMore：短页视为末页
                break
            next_offset = data.get("nextOffset") if isinstance(data, dict) else None
            try:
                nxt = int(next_offset) if next_offset is not None else cursor + len(items)
            except (TypeError, ValueError):
                nxt = cursor + len(items)
            if nxt <= cursor:      # 服务端游标不前进 -> 立刻收手，绝不空转
                break
            cursor = nxt
            pages += 1
            if pages >= 100:
                log.warning("sessions 分页超过 100 页，提前停止（已取 %d 条）", len(out))
                break
        if len(out) >= max_items:
            log.warning("sessions 达到保护上限 %d 条，可能还有会话未取到", max_items)
        return out

    def _row_matches_self(self, row) -> bool:
        """Alpha 账号条目是否就是本 Reader 的号（wxid 归一化后比较）。"""
        target = _wxid_key(self.self_wxid)
        if not target or not isinstance(row, dict):
            return False
        return any(_wxid_key(row.get(key)) == target
                   for key in ("subject_id", "id", "display_name"))

    def _remember_account_id(self, value, source="", *, verified=True) -> None:
        """记下 account UUID；变化时 INFO 一次，便于对账。

        verified=False 表示只是 sessions 的提示值（可能是别的号），
        `_resolve_account_uuid` 连 SSE 前仍会用 /api/v1/accounts 复核。
        """
        text = str(value or "").strip()
        if not text or not _UUID_RE.match(text):
            return
        if text != self._alpha_account_id or verified != self._alpha_account_id_verified:
            log.info("Alpha SSE accountId=%s（来源=%s；wxid=%s；%s）",
                     text, source or "-", self.self_wxid or "-",
                     "已校验" if verified else "待校验")
        self._alpha_account_id = text
        self._alpha_account_id_at = time.monotonic()
        self._alpha_account_id_verified = bool(verified)
        self._alpha_accounts_error = ""

    def _note_accounts(self, payload) -> None:
        """从 GET /api/v1/accounts 更新 wxid -> UUID 映射（唯一权威来源）。

        两个号时 sessions.account_id 只代表 Alpha 当前选中的号，不能当本号的
        身份；这里坚持「按 wxid 命中」，命中不了就明确报错，绝不拿别的号顶替。
        """
        if isinstance(payload, dict):
            items = payload.get("accounts")
            if not isinstance(items, list):
                return
            rows = [dict(item) for item in items if isinstance(item, dict)]
            selected = str(payload.get("selected_account_id") or "").strip()
        elif isinstance(payload, list):
            rows = [dict(item) for item in payload if isinstance(item, dict)]
            selected = ""
        else:
            return
        self._alpha_accounts = rows
        self._alpha_accounts_at = time.monotonic()
        self._alpha_accounts_seen = True

        target = _wxid_key(self.self_wxid)
        if target:
            for row in rows:
                if self._row_matches_self(row):
                    self._remember_account_id(row.get("id"), "accounts")
                    return
            # 列表刷新后旧 UUID 可能已被重新登记：先清掉，下一次解析重新取。
            # 未校验的 sessions 提示值（可能是别的号）也一律清掉，绝不串号。
            if self._alpha_account_id:
                self._alpha_account_id = ""
                self._alpha_account_id_at = 0.0
                self._alpha_account_id_verified = False
            names = ", ".join(
                "%s(%s)" % (row.get("id") or "?", row.get("subject_id") or "?")
                for row in rows) or "空"
            self._alpha_accounts_error = (
                "Alpha 账号列表里没有 wxid=%s（现有 %d 个：%s）"
                % (self.self_wxid, len(rows), names))
            return

        # 没有账号身份（极端：只拿 base_url/token 构造）才允许用 selected 兜底
        if selected:
            self._remember_account_id(selected, "accounts.selected")
            return
        for row in rows:
            if row.get("selected"):
                self._remember_account_id(row.get("id"), "accounts.selected")
                return
        self._alpha_accounts_error = "Alpha 账号列表为空"

    def _note_account_id(self, payload) -> None:
        """从 sessions 响应里读 account_id —— 只当提示，绝不盲信。

        多账号后 sessions.account_id 是「Alpha 当前选中的号」，不是「本 Reader
        的号」。这里先记成「待校验」；`_resolve_account_uuid` 连 SSE 前会用
        /api/v1/accounts 按 wxid 复核，命中后才升级为「已校验」。
        """
        if not isinstance(payload, dict):
            return
        candidates = []
        for key in ("account_id", "accountId"):
            if payload.get(key):
                candidates.append(str(payload[key]))
        for item in payload.get("items") or []:
            if not isinstance(item, dict):
                continue
            for key in ("account_id", "accountId"):
                if item.get(key):
                    candidates.append(str(item[key]))
                    break
        for candidate in candidates:
            row = next((item for item in self._alpha_accounts
                        if str(item.get("id") or "") == candidate), None)
            if row is not None:
                if not _wxid_key(self.self_wxid) or self._row_matches_self(row):
                    self._remember_account_id(candidate, "sessions")
                else:
                    log.debug("sessions account_id=%s 属于别的号（wxid=%s），忽略",
                              candidate, self.self_wxid)
                return
            if not self._alpha_accounts:
                # 没有账号列表可校验（旧版 Alpha / 测试桩）：先记「待校验」，
                # 连 SSE 前仍会尝试 /api/v1/accounts 复核。
                self._remember_account_id(candidate, "sessions(待校验)", verified=False)
                return
            log.debug("sessions account_id=%s 无法校验归属，等待 /api/v1/accounts",
                      candidate)
            return

    async def find_group(self, keyword: str) -> Optional[dict]:
        for session in await self.sessions():
            if keyword and (keyword in str(session.get("name") or "")
                            or keyword in str(session.get("talker") or "")):
                return session
        return None

    # ---------------- 消息（核心） ----------------
    async def messages(self, talker: str, limit: int = MESSAGES_DEFAULT_LIMIT,
                       offset: int = 0, order: Optional[str] = None) -> dict:

        limit = max(1, min(int(limit), MAX_MESSAGES))
        offset = max(0, int(offset))
        order = str(order).strip().lower() if order else ""
        params = {"session_id": talker, "limit": limit}
        if offset:
            params["offset"] = offset
        if order in ("asc", "desc"):
            params["order"] = order
        resp = await self._client().get(
            self.base + "/api/v1/messages",
            params=params,
            headers=self.headers,
        )
        resp.raise_for_status()
        data = resp.json()
        raw = (data.get("messages") if isinstance(data, dict) else None) or []
        msgs = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            message = self._to_weflow(item)
            # 会话身份是 messages() 的入参，Alpha 没回填时用 talker 兜底：
            # 上层（公共消息池/跨群合并）必须能拿到 conversation_id。
            if talker and not message.get("conversation_id"):
                message["conversation_id"] = talker
            msgs.append(message)
        return {
            "success": True,
            "talker": talker,
            "count": len(msgs),
            "hasMore": bool(data.get("hasMore")) if isinstance(data, dict) else False,
            "nextOffset": data.get("nextOffset") if isinstance(data, dict) else None,
            "messages": msgs,
        }

    @staticmethod
    def _to_weflow(msg: dict) -> dict:
        """Alpha 原始消息 -> WeFlow 同形字段（上层不用区分数据源）。"""
        kind = str(msg.get("kind") or "text")
        try:
            ts_ms = int(msg.get("sent_at_unix_ms") or 0)
        except (TypeError, ValueError):
            ts_ms = 0
        text = msg.get("text") or ""
        local_type = TYPE_TEXT if kind == "text" else 0
        try:
            direction = int(msg.get("direction") or 0)
        except (TypeError, ValueError):
            direction = 0
        return {
            "localId": msg.get("local_id"),
            "serverId": msg.get("server_id") or msg.get("platform_message_id"),
            "localType": local_type,
            "createTime": ts_ms // 1000,
            "sortSeq": ts_ms,
            "isSend": 1 if direction == 2 else 0,
            "senderUsername": msg.get("sender_id") or "",
            "content": text,
            "rawContent": text,
            "parsedContent": text,
            # 报告 §8.1：这 4 个字段以前直接丢掉 -> 跨账号合并/媒体类型/去重都没依据
            "conversation_id": msg.get("conversation_id") or "",
            "source_id": msg.get("source_id") or "",
            "source_type": msg.get("source_type") or 0,
            "platform_message_id": msg.get("platform_message_id") or "",
            "_alpha": {
                "kind": kind,
                "id": msg.get("id"),
                "refs": msg.get("refs") or [],
                "sender_name": msg.get("sender_name") or "",
                "raw": msg,          # 原始消息一字段不丢（message.new 字段未定型时靠它校准）
            },
        }

    # ---------------- 群成员 / 显示名 ----------------
    async def group_members(self, talker: str) -> list:

        try:
            resp = await self._client().get(
                self.base + "/api/v1/group-members",
                params={"chatroomId": talker},
                headers=self.headers,
            )
            resp.raise_for_status()
            data = resp.json()
            members = (data.get("members") if isinstance(data, dict) else None) or []
            out = []
            for member in members:
                if not isinstance(member, dict):
                    continue
                wxid = member.get("wxid") or member.get("username") or ""
                if not wxid:
                    continue
                display = (member.get("displayName") or member.get("nickname")
                           or member.get("remark") or wxid)
                group_nick = member.get("groupNickname") or display
                out.append({**member, "wxid": wxid,
                            "displayName": display, "groupNickname": group_nick})
            if out:
                log.debug("group-members 真接口：%d 人（%s）", len(out), talker)
                return out
            log.warning("group-members(%s) 返回空成员，回退消息反推", talker)
        except Exception as exc:  # noqa: BLE001
            log.warning("group-members(%s) 真接口失败（%s），回退消息反推", talker, exc)
        return await self._group_members_from_messages(talker)

    async def _group_members_from_messages(self, talker: str) -> list:
        """兜底：用最近消息的 sender_id/sender_name 反推（旧实现原样保留）。"""
        try:
            data = await self.messages(talker, limit=200)
        except Exception as exc:  # noqa: BLE001
            log.warning("group_members(%s) 兜底失败：%s", talker, exc)
            return []
        seen = {}
        for msg in data.get("messages") or []:
            wxid = msg.get("senderUsername") or ""
            name = (msg.get("_alpha") or {}).get("sender_name") or ""
            if wxid and name and wxid not in seen:
                seen[wxid] = name
        return [{"wxid": k, "displayName": v, "groupNickname": v} for k, v in seen.items()]

    # ---------------- 媒体 ----------------
    @staticmethod
    def ref_sha256(uri_or_ref) -> str:
        """从 refs[] 元素 / alpha-media://sha256/<id> / 64 位 hex 里取出 sha256。"""
        candidates = []
        if isinstance(uri_or_ref, dict):
            candidates.extend([uri_or_ref.get("id"), uri_or_ref.get("uri"),
                               uri_or_ref.get("sha256")])
        else:
            candidates.append(uri_or_ref)
        for value in candidates:
            text = str(value or "").strip()
            if not text:
                continue
            match = _SHA256_RE.search(text)
            if match:
                return match.group(1).lower()
        return ""

    async def media_bytes(self, uri_or_ref) -> bytes:
        """refs[].id（sha256）-> GET /api/v1/media/{sha256} -> 原始字节。

        报告 §7.2：uri 的 alpha-media://sha256/<id> 只是 id 的 URI 形态；
        两种形态都接受，拿不到合法 sha256 直接 ValueError（不猜、不吞）。
        """
        sha256 = self.ref_sha256(uri_or_ref)
        if not sha256:
            raise ValueError("media_bytes 需要 64 位 sha256（refs[].id / uri）")
        resp = await self._client().get(
            self.base + "/api/v1/media/" + sha256, headers=self.headers)
        resp.raise_for_status()
        return resp.content

    # ---------------- 本地取图（本地优先，不依赖 Alpha） ----------------
    def local_media(self):
        """本地取图源（md5 -> hardlink 索引 -> .dat）；拿不到数据目录返回 None。

        懒建、轻量：只读 hardlink.db + msg/attach，**不**复制整个 db_storage，
        所以 Alpha 模式也能「本地优先、Alpha 兜底」取图。
        """
        if self._local_media is not None:
            return self._local_media
        data_dir = _local_data_dir_of(self.settings, self.account)
        if not data_dir:
            return None
        keys_json = str(self.settings.get("keys_json") or "")
        if not keys_json and self.self_wxid:
            try:
                from .hardlink_index import default_keys_path
            except ImportError:             # pragma: no cover
                from hardlink_index import default_keys_path  # type: ignore
            keys_json = default_keys_path(self.self_wxid)
        try:
            try:
                from .local_media import LocalMedia
            except ImportError:             # pragma: no cover
                from local_media import LocalMedia  # type: ignore
            self._local_media = LocalMedia(data_dir, keys_json=keys_json or None)
        except Exception as exc:            # noqa: BLE001 - 本地取图不可用不该拖垮 Alpha
            log.debug("本地取图源初始化失败（忽略）：%s", exc)
            return None
        return self._local_media

    async def name_map(self, talker: str, refresh: bool = False) -> dict:
        if not refresh and talker in self._member_cache:
            return self._member_cache[talker]
        mapping = {}
        for member in await self.group_members(talker):
            wxid = member.get("wxid") or ""
            if wxid:
                mapping[wxid] = (member.get("groupNickname")
                                 or member.get("displayName") or wxid).strip()
        self._member_cache[talker] = mapping
        log.info("群成员映射已加载：%d 人（talker=%s）", len(mapping), talker)
        return mapping

    # ---------------- 实时：SSE（轮询保留为兜底） ----------------
    def _claim_sse_slot(self) -> bool:
        """抢本进程唯一的 SSE 订阅位（全机 8 位，绝不抢第 2 个）。"""
        owner = _SSE_SLOT.get("owner")
        if owner is not None and owner is not self:
            return False
        _SSE_SLOT["owner"] = self
        return True

    def _release_sse_slot(self) -> None:
        if _SSE_SLOT.get("owner") is self:
            _SSE_SLOT["owner"] = None

    async def stream(self) -> AsyncIterator[dict]:
        """实时消息流：优先 SSE，失败自动回退轮询（对外 yield 契约不变）。

        SSE（报告 §5.1 / §5.7）：
          GET /api/v1/push/messages?accountId=<uuid>
          首帧 stream.ready{watermarkUnixMs,replay:false}；之后 message.new；
          每 10s 一行 ":" 心跳；*不支持* Last-Event-ID（409）。

        yield 的 dict 同时满足三类读者：
          1. WeFlow 同形字段（localId/.../_alpha）+ talker —— access 既有契约；
          2. event=message.new + sessionId/sourceName/timestamp/rawid/content
             —— app/bot.py normalize() 对 SSE 副本的分支（零改动可接）；
          3. _raw + _alpha.raw —— message.new 字段未定型，原样保留供校准。
        """
        if not self.sse_enabled:
            log.info("reader.sse=false -> 直接轮询（account=%s）", self.account_id)
            self.sse_fallback = True
            self.sse_last_error = "sse_disabled"
            async for event in self._stream_poll():
                yield event
            return
        if not self._claim_sse_slot():
            log.warning("本进程已有 SSE 连接占用唯一订阅位 -> 本实例回退轮询"
                        "（全机 8 位，单进程只开 1 条）")
            self.sse_fallback = True
            self.sse_last_error = "sse_slot_busy"
            async for event in self._stream_poll():
                yield event
            return
        try:
            async for event in self._stream_sse():
                yield event
        finally:
            self._release_sse_slot()
        log.warning("SSE 已放弃（%s）-> 后续使用轮询兜底", self.sse_last_error or "unknown")
        self.sse_fallback = True
        async for event in self._stream_poll():
            yield event

    async def _stream_sse(self) -> AsyncIterator[dict]:
        """SSE 主循环：退避重连，连续失败超过 N 次就返回（由 stream 切轮询）。"""
        failures = 0
        refreshed = False       # accountId 失效 -> 刷新账号列表并重试一次
        while True:
            state = {"ready": False}
            self.sse_attempts += 1
            try:
                async for raw_event in self._sse_events(state):
                    failures = 0
                    for event in self._sse_event_messages(raw_event):
                        yield event
            except asyncio.CancelledError:
                raise
            except _SseFatal as exc:
                self.sse_last_error = str(exc)
                if not refreshed and self._is_account_id_error(exc):
                    # 账号被重新登记 / 列表刚变化：清缓存，按 wxid 重新解析一次。
                    # 只重试一次；再失败就回退轮询，绝不每 5 秒撞同一个 400。
                    refreshed = True
                    self._alpha_account_id = ""
                    self._alpha_account_id_at = 0.0
                    self._alpha_accounts_at = 0.0
                    log.warning("SSE handshake 提示 accountId 失效（%s）"
                                "-> 刷新 /api/v1/accounts 后重试一次", exc)
                    continue
                log.warning("SSE 不可恢复（%s）-> 回退轮询", exc)
                return
            except _SseTransient as exc:
                self.sse_last_error = str(exc)
                log.warning("SSE 断开/失败：%s", exc)
            except Exception as exc:  # noqa: BLE001
                self.sse_last_error = "%s: %s" % (type(exc).__name__, exc)
                log.warning("SSE 异常（%s）", self.sse_last_error)
            if state["ready"]:
                # 连上过（收到 stream.ready）不算「连续失败」：断线就重连
                failures = 0
                refreshed = False
                delay = self._sse_delay(1)
            else:
                failures += 1
                if failures >= self.sse_max_failures:
                    log.warning("SSE 连续失败 %d 次 -> 切换到轮询", failures)
                    return
                delay = self._sse_delay(failures)
            log.info("SSE %.2f 秒后重连（连续失败 %d 次）", delay,
                     1 if state["ready"] else failures)
            await self._sleep(delay)

    def _sse_delay(self, failures: int) -> float:
        """指数退避：1/2/4/8/16/30…（cap 由 sse_backoff_cap 控制，默认 30）。"""
        try:
            number = max(1, int(failures))
        except (TypeError, ValueError):
            number = 1
        return min(self.sse_backoff_cap,
                   self.sse_backoff_base * (2 ** (number - 1)))

    async def _fetch_accounts(self, force: bool = False) -> bool:
        """拉 GET /api/v1/accounts 并更新映射；True=响应可用（含空列表）。

        缓存 SSE_ACCOUNT_CACHE_TTL 秒：SSE 重连不重复打 Alpha；过期后刷新，
        账号被重新登记（UUID 变了）最多一个 TTL 自动跟上。
        """
        now = time.monotonic()
        if (not force and self._alpha_accounts_at
                and (now - self._alpha_accounts_at) < SSE_ACCOUNT_CACHE_TTL):
            return True
        try:
            resp = await self._client().get(
                self.base + ACCOUNTS_PATH, headers=self.headers)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            self._alpha_accounts_error = "读取 %s 失败：%s: %s" % (
                ACCOUNTS_PATH, type(exc).__name__, exc)
            log.debug("SSE 解析 accountId（accounts）：%s", self._alpha_accounts_error)
            return False
        self._note_accounts(data)
        return True

    @staticmethod
    def _is_account_id_error(text) -> bool:
        """握手错误是否在说「accountId 缺失/失效」（可刷新账号列表后重试一次）。"""
        lowered = str(text or "").lower()
        return ("http_api_push_account_required" in lowered
                or "push.account_unavailable" in lowered)

    async def _resolve_account_uuid(self, force: bool = False) -> str:
        """按 wxid 从 /api/v1/accounts 解析 SSE 的 accountId（UUID），带缓存。

        返回值可能是空串（账号列表里没有本号 / Alpha 不可用），调用方应
        **降级轮询**而不是拿别的号顶替。
        """
        now = time.monotonic()
        if (not force and self._alpha_account_id and self._alpha_account_id_verified
                and self._alpha_account_id_at
                and (now - self._alpha_account_id_at) < SSE_ACCOUNT_CACHE_TTL):
            return self._alpha_account_id
        accounts_ok = await self._fetch_accounts(force=force)
        if self._alpha_account_id:
            return self._alpha_account_id
        if accounts_ok:
            # 账号列表可用，但里面没有本号：绝不拿当前 selected 的号顶替
            return ""
        if self._alpha_accounts_seen:
            # 曾经成功拿到过权威列表，这次只是网络失败：宁可降级轮询，
            # 也不退回「盲信 sessions」——那会拿当前 selected 的号串号。
            return ""
        # 旧版 Alpha / 测试桩没有 /api/v1/accounts：退回 sessions 的提示值
        # （只作待校验提示；生产多账号有 accounts 接口时不会走到这里）
        try:
            resp = await self._client().get(
                self.base + "/api/v1/sessions",
                params={"limit": 1, "offset": 0},
                headers=self.headers,
            )
            resp.raise_for_status()
            self._note_account_id(resp.json())
        except Exception as exc:  # noqa: BLE001
            self._alpha_accounts_error = "读取 /api/v1/sessions 失败：%s: %s" % (
                type(exc).__name__, exc)
        if self._alpha_account_id:
            return self._alpha_account_id
        candidate = str(getattr(self.account, "id", "") or "")
        if _UUID_RE.match(candidate):
            self._remember_account_id(candidate, "account.id", verified=False)
            return candidate
        return ""

    async def _sse_events(self, state: dict) -> AsyncIterator[dict]:
        """连 SSE 并按帧解析（报告 §5.7 客户端 + 本项目的错误分类/状态记录）。"""
        account_id = await self._resolve_account_uuid()
        if not account_id:
            detail = self._alpha_accounts_error or "accounts/sessions 均未给出本号映射"
            raise _SseFatal("无法解析 accountId（%s）" % detail)
        headers = dict(self.headers)
        headers["Accept"] = "text/event-stream"
        # 心跳每 10s 一行；read 超时留 6 倍余量（报告 §5.8 #4：≥30s）。
        # 不用 None：连接被"半死"挂着时，读超时是唯一能触发重连的信号。
        timeout = httpx.Timeout(connect=5.0, read=SSE_READ_TIMEOUT,
                                write=5.0, pool=5.0)
        try:
            async with self._client().stream(
                    "GET", self.base + SSE_PATH,
                    params={"accountId": account_id},
                    headers=headers, timeout=timeout) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode("utf-8", "replace")
                    raise _sse_http_error(resp.status_code, body,
                                          resp.headers.get("content-type", ""))
                content_type = resp.headers.get("content-type", "")
                if content_type and "text/event-stream" not in content_type.lower():
                    raise _SseFatal("响应不是 SSE（content-type=%s）" % content_type)
                self.sse_connected = True
                event = None
                data_lines = []
                async for line in resp.aiter_lines():
                    if line == "":
                        if data_lines:
                            item = self._sse_build_event(event, data_lines, state)
                            if item is not None:
                                yield item
                        event, data_lines = None, []
                    elif line.startswith(":"):
                        continue                      # 心跳注释行
                    elif line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
                    # id: / retry: / 未知字段一律忽略
                if data_lines:                        # 末帧没有空行收尾
                    item = self._sse_build_event(event, data_lines, state)
                    if item is not None:
                        yield item
        except httpx.HTTPError as exc:
            raise _SseTransient("HTTP 错误：%s" % exc) from exc

    def _sse_build_event(self, event, data_lines, state) -> Optional[dict]:
        raw = "\n".join(data_lines)
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            data = raw
        name = (event or "message").strip()
        if name == "stream.ready":
            state["ready"] = True
            self.sse_connected = True
            watermark = 0
            if isinstance(data, dict):
                try:
                    watermark = int(data.get("watermarkUnixMs") or 0)
                except (TypeError, ValueError):
                    watermark = 0
            if watermark:
                # 重连时服务端会给新水位；取最大，绝不把已看过的区间再放一遍
                self._watermark_ms = max(self._watermark_ms, watermark)
            log.info("SSE 已连接（stream.ready）：watermarkUnixMs=%s replay=%s",
                     watermark or "-",
                     data.get("replay") if isinstance(data, dict) else "-")
            return None
        if name == "stream.error":
            code = data.get("code") if isinstance(data, dict) else data
            raise _SseTransient("stream.error: %s" % code)
        payload = data if isinstance(data, dict) else {}
        talker = (payload.get("conversation_id") or payload.get("sessionId")
                  or payload.get("session_id") or payload.get("talker")
                  or payload.get("chatroomId") or "")
        return {"event": name, "_event": name, "data": data, "_raw": data,
                "raw": raw, "talker": str(talker or ""),
                # 所有 SSE 事件（含 revoke/未知事件）都带会话身份；
                # message.new 的 _to_weflow 会给出同值或更准确的字段。
                "conversation_id": str(talker or "")}

    def _sse_event_messages(self, raw_event: dict) -> list:
        """一个 SSE 事件 -> 零/一个/多个可 yield 对象。"""
        name = raw_event.get("event")
        data = raw_event.get("data")
        if name == "message.new":
            out = []
            event_talker = str(raw_event.get("talker") or "").strip()
            for payload in self._sse_payloads(data):
                message = self._sse_to_message(payload)
                if message is None:
                    continue
                # 事件外壳知道会话、消息体没带时补齐：stream() 的每条消息
                # 都必须有 conversation_id（公共消息池的分区键）。
                if event_talker:
                    if not message.get("conversation_id"):
                        message["conversation_id"] = event_talker
                    if not message.get("talker"):
                        message["talker"] = event_talker
                    if not message.get("sessionId"):
                        message["sessionId"] = event_talker
                if self._sse_before_watermark(message):
                    log.debug("SSE 跳过 watermark 之前的历史消息")
                    continue
                # 去重日志在 _is_duplicate_message() 里统一打（含三个身份字段）
                if self._is_duplicate_message(message):
                    continue
                out.append(message)
            return out
        if name == "message.revoke":
            return [raw_event]
        log.debug("SSE 未识别事件 %s -> 原样 yield", name)
        return [raw_event]

    @staticmethod
    def _sse_payloads(data) -> list:
        """message.new 的 data 可能是单条 / {message:…} / {messages:[…]}。"""
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        if not isinstance(data, dict):
            return []
        for key in ("messages", "items"):
            if isinstance(data.get(key), list):
                return [item for item in data[key] if isinstance(item, dict)]
        inner = data.get("message")
        if isinstance(inner, dict):
            return [{**data, **inner}]
        if isinstance(data.get("data"), dict) and "event" in data:
            return [data["data"]]
        return [data]

    def _as_alpha_payload(self, data) -> Optional[dict]:
        """把未定型的 message.new data 尽力补成 Alpha 消息形状（绝不假设字段名）。"""
        if not isinstance(data, dict):
            return None
        msg = dict(data)

        def pick(*keys):
            for key in keys:
                value = msg.get(key)
                if value not in (None, ""):
                    return value
            return None

        if msg.get("local_id") in (None, ""):
            local_id = pick("localId", "localid")
            if local_id is not None:
                msg["local_id"] = local_id
        if msg.get("sent_at_unix_ms") in (None, ""):
            raw_ts = pick("timestamp", "createTime", "sent_at", "ts", "sentAtUnixMs")
            if raw_ts is not None:
                try:
                    number = float(raw_ts)
                    msg["sent_at_unix_ms"] = (int(number * 1000)
                                              if abs(number) < 1e12 else int(number))
                except (TypeError, ValueError):
                    pass
        if msg.get("text") in (None, ""):
            text = pick("content", "text", "body")
            if text is not None:
                msg["text"] = text
        if msg.get("sender_id") in (None, ""):
            sender = pick("sender", "senderUsername", "from", "wxid")
            if sender is not None:
                msg["sender_id"] = sender
        if msg.get("sender_name") in (None, ""):
            name = pick("sourceName", "accountName", "sender_name")
            if name is not None:
                msg["sender_name"] = name
        if msg.get("conversation_id") in (None, ""):
            talker = pick("sessionId", "session_id", "talker", "chatroomId",
                          "groupId", "conversationId", "conversation_id")
            if talker is not None:
                msg["conversation_id"] = talker
        if msg.get("id") in (None, ""):
            mid = pick("rawid", "messageId", "msgId")
            if mid is not None:
                msg["id"] = mid
        if msg.get("platform_message_id") in (None, ""):
            pid = pick("platformMessageId", "rawid")
            if pid is not None:
                msg["platform_message_id"] = pid
        if msg.get("server_id") in (None, ""):
            sid = pick("serverId", "svrId", "msgSvrId")
            if sid is not None:
                msg["server_id"] = sid
        if msg.get("kind") in (None, ""):
            msg["kind"] = "text"
        if msg.get("direction") in (None, ""):
            try:
                msg["direction"] = 2 if int(msg.get("isSend") or 0) == 1 else 0
            except (TypeError, ValueError):
                msg["direction"] = 0
        if msg.get("source_type") in (None, ""):
            msg["source_type"] = 1 if msg.get("kind") == "text" else 0
        if not isinstance(msg.get("refs"), list):
            msg["refs"] = []
        if not any(msg.get(key) not in (None, "") for key in
                   ("id", "local_id", "platform_message_id", "text",
                    "sent_at_unix_ms")):
            return None
        return msg

    def _sse_to_message(self, payload) -> Optional[dict]:
        alpha = self._as_alpha_payload(payload)
        if alpha is None:
            return None
        message = self._to_weflow(alpha)
        talker = str(alpha.get("conversation_id") or "")
        message["talker"] = talker
        message["sessionId"] = talker
        message["event"] = "message.new"
        message["_event"] = "message.new"
        message["data"] = payload          # 原始 data（字段未定型，先原样带上）
        message["_raw"] = payload
        message["_alpha"]["raw"] = payload
        message["sourceName"] = alpha.get("sender_name") or ""
        message["timestamp"] = int(message.get("createTime") or 0)
        message["rawid"] = str(alpha.get("id")
                               or alpha.get("platform_message_id") or "")
        message["sessionType"] = 2 if talker.endswith("@chatroom") else 1
        if isinstance(payload, dict) and payload.get("groupName"):
            message["groupName"] = payload["groupName"]
        return message

    def _sse_before_watermark(self, message: dict) -> bool:
        """首帧 watermark 之前的历史一律不重放（replay=false）。"""
        try:
            ts_ms = int(message.get("sortSeq") or 0)
        except (TypeError, ValueError):
            ts_ms = 0
        return bool(ts_ms and self._watermark_ms and ts_ms < self._watermark_ms)

    def _is_duplicate_message(self, message: dict) -> bool:
        """SSE 与轮询共用的消息级去重（server_id 优先，群内 bounded）。

        - server_id 非空 -> 唯一键（同一条消息从两个账号读到只算一次）；
        - 否则回退 (conversation_id, local_id)；
        - 没有安全键 -> 不拦（宁可重复，绝不误删）；
        - 重复时打 DEBUG 日志，带 server_id / local_id / conversation_id，
          以后排查「消息为什么少了」不必再猜。
        """
        identity = message_identity(message)
        if identity is None:
            return False
        if self.deduper.remember_identity(identity):
            return False
        log.debug(
            "stream 去重跳过：conversation_id=%s server_id=%s local_id=%s "
            "basis=%s account=%s",
            identity.conversation_id or "-",
            identity.server_id or "-",
            identity.local_id or "-",
            identity.basis or "-",
            self.account_id or "-",
        )
        return True

    def _sse_is_duplicate(self, message: dict) -> bool:
        """旧名保留：SSE/轮询现在共用同一张消息级去重表。"""
        return self._is_duplicate_message(message)

    # ---------------- 轮询兜底（旧实现原样保留） ----------------
    async def _stream_poll(self) -> AsyncIterator[dict]:
        """轮询兜底：与 SSE 同语义（只推新消息，不重放历史）。

        SSE 不可用 / 连续失败 / 订阅位被占时走这里。首次只定位各群游标；
        之后每 poll_interval 秒增量推送。N 个群 = N 次 messages()（每群
        1.8–2.3s），所以它只是保底，不再是主路径。
        """
        first = True
        while True:
            try:
                groups = [s for s in await self.sessions() if s.get("is_group")]
            except Exception as exc:  # noqa: BLE001
                log.warning("alpha sessions 失败：%s", exc)
                await self._sleep(self.poll_interval)
                continue
            for session in groups:
                talker = session.get("talker")
                if not talker:
                    continue
                try:
                    data = await self.messages(talker, limit=30)
                except Exception as exc:  # noqa: BLE001
                    log.warning("alpha messages(%s) 失败：%s", talker, exc)
                    continue
                msgs = data.get("messages") or []
                if not msgs:
                    continue
                key = _cursor(msgs[0])
                last = self._last.get(talker)
                if first or last is None:
                    self._last[talker] = key
                    continue
                fresh = []
                for msg in reversed(msgs):
                    if _cursor(msg) > last:
                        fresh.append(msg)
                if fresh:
                    self._last[talker] = key
                    for msg in fresh:
                        msg["talker"] = talker
                        # messages() 已用 talker 兜底 conversation_id；这里再兜一次，
                        # 防未来 messages() 改动或测试注入的裸消息缺字段。
                        if not msg.get("conversation_id"):
                            msg["conversation_id"] = talker
                        # 轮询与 SSE 共用去重表：SSE 已 yield 过的消息在回退轮询
                        # 时不会再推一遍（跨通道去重），跨账号共享 deduper 时
                        # 同 server_id 也只推一次。
                        if self._is_duplicate_message(msg):
                            continue
                        yield msg
            first = False
            await self._sleep(self.poll_interval)


    async def resolve_self_name(self) -> str:

        if not self.self_wxid:
            return ""
        try:
            for session in await self.sessions():
                if not session.get("talker"):
                    continue
                try:
                    data = await self.messages(session["talker"], limit=100)
                except Exception:  # noqa: BLE001
                    continue
                for msg in (data.get("messages") or []):
                    if msg.get("senderUsername") == self.self_wxid:
                        name = ((msg.get("_alpha") or {}).get("sender_name") or "").strip()
                        if name:
                            self._self_name = name
                            log.info("已解析自己当前昵称：%s（wxid=%s）", name, self.self_wxid)
                            return name
        except Exception as exc:  # noqa: BLE001
            log.warning("解析自己昵称失败：%s", exc)
        return self._self_name

    def set_self_aliases(self, aliases) -> None:
        self._self_aliases = _dedupe(list(aliases or []))

    # ---------------- 工具 ----------------
    @staticmethod
    def appmsg_type(msg: dict) -> int:
        return appmsg_type(msg)

    @staticmethod
    def is_text(msg: dict) -> bool:
        return is_text(msg)

    @staticmethod
    def quoted_sender(msg: dict) -> Optional[str]:
        return quoted_sender(msg)

    @staticmethod
    def is_own(msg: dict) -> bool:
        return is_own(msg)

    def parse_mention(self, content: str, names=None) -> Optional[str]:
        candidates = []
        if self._self_name:
            candidates.append(self._self_name)
        candidates.extend(self._self_aliases)
        candidates.extend([str(x).strip() for x in (names or []) if str(x).strip()])
        return parse_mention_text(content, candidates)

    def describe(self) -> dict:
        """可观测快照（管理台/日志用；token 打码）。"""
        return {
            "kind": "alpha",
            "account_id": self.account_id,
            "base_url": self.base,
            "source_database": self.source_location,
            "self_wxid": self.self_wxid,
            "token": "***" if self.token else "",
            "poll_interval": self.poll_interval,
            "sse": bool(self.sse_enabled),
            "sse_connected": self.sse_connected,
            "sse_fallback": self.sse_fallback,
            "sse_last_error": self.sse_last_error,
            "sse_attempts": self.sse_attempts,
            "watermark_ms": self._watermark_ms,
            "dedupe": self.deduper.stats(),
        }

    def __repr__(self) -> str:
        return "<AlphaReader account=%s base=%s>" % (self.account_id, self.base)


# ============================================================
# Alpha -> 本地只读自动降级（reader.fallback=local）
# ============================================================
class LocalFallbackUnavailable(RuntimeError):
    """Alpha 失败且本地只读降级不可用（无 keys / 无数据目录 / 依赖缺失）。

    这是**显式失败**：绝不在降级失败时静默返回空消息 —— 那会让上层以为
    「群里没人说话」，比报错更难排查。
    """


class FallbackReader:
    """Alpha 主通道 + 本地只读兜底（只在 reader.fallback=local 时构造）。

    触发：Alpha 健康检查失败（success=false / 抛异常）或任一读方法抛异常。
    策略：**降级后保持到进程重启**，不回切 —— Alpha 恢复后继续读本地，
          避免「Alpha 抖一下 -> 切本地 -> 又切回 Alpha」导致游标/去重反复跳。
    失败：降级时先做本地 health（含 keys 数检查）；不可用则抛
          LocalFallbackUnavailable（日志 ERROR），不静默。

    接口与 AlphaReader 同形：health / sessions / find_group / messages /
    group_members / name_map / resolve_self_name / stream / set_self_aliases /
    parse_mention / describe / aclose。
    """

    kind = "alpha"

    def __init__(self, primary, account, config=None, *, base_dir=".",
                 local_reader=None, local_factory=None, settings=None):
        if primary is None:
            raise TypeError("FallbackReader 需要 primary（Alpha 读通道）")
        self._primary = primary
        self.account = account
        self.account_id = str(getattr(account, "id", "")
                              or getattr(primary, "account_id", ""))
        self.config = config
        self.base_dir = base_dir
        self.settings = settings or reader_settings(account, config, base_dir=base_dir)
        self._local = local_reader
        self._local_factory = local_factory
        self.degraded = False
        self.degrade_reason = ""
        self.degraded_at = 0.0
        self.fallback_error = ""
        self._lock = asyncio.Lock()
        self._self_aliases = list(self.settings.get("name_aliases") or [])
        # 本地取图源（与降级状态无关：Alpha 可用时也允许本地优先取图）
        self._local_media = None

    # ---------------- 状态 ----------------
    @property
    def backend(self) -> str:
        return "degraded" if self.degraded else "alpha"

    @property
    def local_reader(self):
        return self._local if self.degraded else None

    def backend_status(self) -> dict:
        return {
            "backend": self.backend,
            "kind": "alpha",
            "degraded": bool(self.degraded),
            "note": ("已降级本地只读" if self.degraded
                     else "Alpha（本地只读降级待命）"),
            "reason": self.degrade_reason,
            "degraded_at": self.degraded_at,
            "fallback": "local",
            "fallback_error": self.fallback_error,
            "data_dir": str(self.settings.get("data_dir") or ""),
            "keys_json": str(self.settings.get("keys_json") or ""),
        }

    # ---------------- 构造本地通道 ----------------
    def _make_local(self):
        if self._local is not None:
            return self._local
        if self._local_factory is not None:
            self._local = self._local_factory(self.account, self.config, self.settings)
            return self._local
        from .local_reader import LocalReader      # lazy：alpha 路径零 import 成本
        self._local = LocalReader(
            self.account, self.config, base_dir=self.base_dir,
            data_dir=self.settings.get("data_dir") or None,
            keys_json=self.settings.get("keys_json") or None,
            name_aliases=self._self_aliases,
            poll_interval=self.settings.get("poll_interval"),
        )
        return self._local

    @staticmethod
    def _local_health_problem(health) -> str:
        if not isinstance(health, dict):
            return "本地只读 health 返回非对象"
        if not health.get("success"):
            return str(health.get("error") or health.get("status")
                       or "health.success=false")
        keys = health.get("keys")
        if keys is not None:
            try:
                if int(keys) < 1:
                    return "本地 keys 缓存为空（keys=0）"
            except (TypeError, ValueError):
                pass
        return ""

    async def _degrade(self, reason: str, source: str = "") -> bool:
        """切本地只读；成功 True（保持到重启），失败 False（错误已落日志）。"""
        async with self._lock:
            if self.degraded:
                return True
            created = self._local is None and self._local_factory is None
            local = self._make_local()
            try:
                health = await local.health()
            except Exception as exc:                            # noqa: BLE001
                health = {"success": False,
                          "error": "%s: %s" % (type(exc).__name__, exc)}
            problem = self._local_health_problem(health)
            if problem:
                self.fallback_error = problem
                log.error(
                    "Alpha 已失败（%s），但**本地只读降级不可用**：%s；"
                    "data_dir=%s keys=%s（已显式报错，不静默返回空消息）",
                    reason, problem, self.settings.get("data_dir") or "-",
                    self.settings.get("keys_json") or "-")
                if created:
                    self._local = None
                    closer = getattr(local, "aclose", None)
                    if callable(closer):
                        try:
                            await closer()
                        except Exception:                        # noqa: BLE001
                            pass
                return False
            self.degraded = True
            self.degrade_reason = reason
            self.degraded_at = time.time()
            self.fallback_error = ""
            log.warning(
                "Alpha 已失败（%s）→ **已降级本地只读**（data_dir=%s keys=%s；"
                "保持降级到进程重启，避免来回抖动）%s",
                reason, self.settings.get("data_dir") or "-",
                self.settings.get("keys_json") or "-",
                ("；来源=" + source) if source else "")
            return True

    async def _local_call(self, name, *args, **kwargs):
        fn = getattr(self._local, name, None)
        if not callable(fn):
            raise LocalFallbackUnavailable(
                "已降级本地只读，但本地通道不提供 %s（data_dir=%s）"
                % (name, self.settings.get("data_dir") or "-"))
        return await fn(*args, **kwargs)

    async def _call(self, name, *args, **kwargs):
        if self.degraded:
            return await self._local_call(name, *args, **kwargs)
        try:
            return await getattr(self._primary, name)(*args, **kwargs)
        except Exception as exc:                                # noqa: BLE001
            reason = _short_reason("%s: %s" % (type(exc).__name__, exc))
            if not await self._degrade(reason, source=name):
                raise LocalFallbackUnavailable(
                    "Alpha 读取失败（%s），且本地只读降级不可用：%s"
                    % (reason, self.fallback_error)) from exc
            return await self._local_call(name, *args, **kwargs)

    # ---------------- 读接口（逐个显式声明，方便 IDE/契约检查） ----------------
    async def health(self) -> dict:
        if self.degraded:
            try:
                data = await self._local.health()
            except Exception as exc:                            # noqa: BLE001
                data = {"success": False,
                        "error": "%s: %s" % (type(exc).__name__, exc)}
            return self._with_backend(data)
        try:
            health = await self._primary.health()
        except Exception as exc:                                # noqa: BLE001
            reason = _short_reason("%s: %s" % (type(exc).__name__, exc))
            if await self._degrade(reason, source="health"):
                try:
                    data = await self._local.health()
                except Exception as local_exc:                  # noqa: BLE001
                    data = {"success": False,
                            "error": "%s: %s" % (type(local_exc).__name__, local_exc)}
                return self._with_backend(data)
            return self._with_backend({
                "success": False, "status": "error", "engine": "alpha",
                "error": reason, "fallback_error": self.fallback_error,
            })
        if not isinstance(health, dict) or not health.get("success"):
            reason = "health.success=false"
            if isinstance(health, dict):
                reason += "（%s）" % (health.get("error")
                                      or health.get("status") or "unknown")
            if await self._degrade(reason, source="health"):
                try:
                    data = await self._local.health()
                except Exception as local_exc:                  # noqa: BLE001
                    data = {"success": False,
                            "error": "%s: %s" % (type(local_exc).__name__, local_exc)}
                return self._with_backend(data)
            out = dict(health) if isinstance(health, dict) else {}
            out.update({"success": False, "fallback_error": self.fallback_error})
            return self._with_backend(out)
        return self._with_backend(health)

    def _with_backend(self, data) -> dict:
        out = dict(data) if isinstance(data, dict) else {"raw": data}
        out["backend"] = self.backend
        out["degraded"] = bool(self.degraded)
        out["fallback"] = "local"
        if self.degraded:
            out["degraded_reason"] = self.degrade_reason
            out["degraded_at"] = self.degraded_at
        if self.fallback_error:
            out["fallback_error"] = self.fallback_error
        return out

    async def sessions(self, *args, **kwargs):
        return await self._call("sessions", *args, **kwargs)

    async def find_group(self, *args, **kwargs):
        return await self._call("find_group", *args, **kwargs)

    async def messages(self, *args, **kwargs):
        return await self._call("messages", *args, **kwargs)

    async def group_members(self, *args, **kwargs):
        return await self._call("group_members", *args, **kwargs)

    async def name_map(self, *args, **kwargs):
        return await self._call("name_map", *args, **kwargs)

    async def resolve_self_name(self, *args, **kwargs):
        return await self._call("resolve_self_name", *args, **kwargs)

    async def media_bytes(self, *args, **kwargs):
        """图片字节：Alpha 优先；降级/失败后**转发给本地实现**（不再硬拒）。

        返回统一成 (bytes, mime)：本地实现本来就给 mime；Alpha 只回裸 bytes，
        这里按魔数补 mime。降级且本地也不可用时才抛 LocalFallbackUnavailable。
        """
        if self.degraded:
            return _as_media(await self._local_call("media_bytes", *args, **kwargs))
        try:
            return _as_media(await getattr(self._primary, "media_bytes")(*args, **kwargs))
        except Exception as exc:                                # noqa: BLE001
            reason = _short_reason("%s: %s" % (type(exc).__name__, exc))
            if not await self._degrade(reason, source="media_bytes"):
                raise LocalFallbackUnavailable(
                    "Alpha 取图失败（%s），且本地只读降级不可用：%s"
                    % (reason, self.fallback_error)) from exc
            return _as_media(await self._local_call("media_bytes", *args, **kwargs))

    def local_media(self):
        """本地取图源（给 fetch_image 的「本地优先」分支用；同步、轻量）。"""
        if self._local_media is not None:
            return self._local_media
        data_dir = _local_data_dir_of(self.settings, self.account)
        if not data_dir:
            return None
        keys_json = str(self.settings.get("keys_json") or "")
        wxid = str(getattr(self.account, "subject_id", "") or "")
        if not keys_json and wxid:
            try:
                from .hardlink_index import default_keys_path
            except ImportError:             # pragma: no cover
                from hardlink_index import default_keys_path  # type: ignore
            keys_json = default_keys_path(wxid)
        try:
            try:
                from .local_media import LocalMedia
            except ImportError:             # pragma: no cover
                from local_media import LocalMedia  # type: ignore
            self._local_media = LocalMedia(data_dir, keys_json=keys_json or None)
        except Exception as exc:            # noqa: BLE001
            log.debug("本地取图源初始化失败（忽略）：%s", exc)
            return None
        return self._local_media

    async def stream(self):
        if self.degraded:
            async for event in self._local.stream():
                yield event
            return
        try:
            async for event in self._primary.stream():
                yield event
        except Exception as exc:                                # noqa: BLE001
            reason = _short_reason("%s: %s" % (type(exc).__name__, exc))
            if not await self._degrade(reason, source="stream"):
                raise LocalFallbackUnavailable(
                    "Alpha 读取失败（%s），且本地只读降级不可用：%s"
                    % (reason, self.fallback_error)) from exc
            async for event in self._local.stream():
                yield event

    # ---------------- 工具 / 收尾 ----------------
    def set_self_aliases(self, aliases) -> None:
        self._self_aliases = list(aliases or [])
        for target in (self._primary, self._local):
            setter = getattr(target, "set_self_aliases", None)
            if callable(setter):
                try:
                    setter(self._self_aliases)
                except Exception:                               # noqa: BLE001
                    pass

    def parse_mention(self, content: str, names=None):
        target = self._local if self.degraded else self._primary
        return target.parse_mention(content, names)

    async def aclose(self) -> None:
        errors = []
        for label, target in (("primary", self._primary), ("local", self._local)):
            closer = getattr(target, "aclose", None) if target is not None else None
            if not callable(closer):
                continue
            try:
                await closer()
            except Exception as exc:                            # noqa: BLE001
                errors.append("%s: %s" % (label, exc))
        if self._local_media is not None:
            try:
                self._local_media.close()
            except Exception:                                   # noqa: BLE001
                pass
            self._local_media = None
        if errors:
            log.debug("关闭 FallbackReader 通道出错（忽略）：%s", "; ".join(errors))

    def describe(self) -> dict:
        try:
            out = dict(self._primary.describe())
        except Exception:                                       # noqa: BLE001
            out = {"kind": "alpha"}
        out.update(self.backend_status())
        if self._local is not None:
            try:
                out["local"] = dict(self._local.describe())
            except Exception:                                   # noqa: BLE001
                out["local"] = {"kind": "local"}
        return out

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        target = (self.__dict__.get("_local") if self.__dict__.get("degraded")
                  else self.__dict__.get("_primary"))
        if target is None:
            raise AttributeError(name)
        return getattr(target, name)

    def __repr__(self) -> str:
        return "<FallbackReader account=%s backend=%s>" % (
            self.account_id, self.backend)


def reader_backend_status(reader) -> dict:
    """可 JSON 化的通道状态（/api/status 用；任何实现都能吃）。

    返回 backend = alpha | local | degraded：
      · local     —— 显式配置 reader.kind=local；
      · degraded  —— Alpha 失败、已切本地只读（重启前保持）；
      · alpha     —— 默认（纯 Alpha 或 Alpha 尚正常）。
    """
    empty = {"backend": "alpha", "kind": "", "degraded": False,
             "note": "Alpha", "reason": "", "degraded_at": 0.0,
             "fallback_error": "", "data_dir": "", "keys_json": ""}
    if reader is None:
        return empty
    fn = getattr(reader, "backend_status", None)
    if callable(fn):
        try:
            data = fn()
            if isinstance(data, dict):
                out = dict(empty)
                out.update(data)
                if out.get("backend") not in ("alpha", "local", "degraded"):
                    out["backend"] = "alpha"
                out["degraded"] = out.get("backend") == "degraded"
                if not out.get("note"):
                    out["note"] = {"local": "本地只读",
                                   "degraded": "已降级本地只读"}.get(
                                       out["backend"], "Alpha")
                return out
        except Exception:                                       # noqa: BLE001
            pass
    kind = str(getattr(reader, "kind", "") or "")
    out = dict(empty)
    out["kind"] = kind
    if kind == "local":
        out.update({"backend": "local", "note": "本地只读"})
        try:
            desc = reader.describe()
            if isinstance(desc, dict):
                out["data_dir"] = str(desc.get("data_dir") or "")
                out["keys_json"] = str(desc.get("keys_json") or "")
        except Exception:                                       # noqa: BLE001
            pass
    return out


def wrap_local_fallback(primary, account, config=None, *, base_dir=".",
                        local_reader=None, local_factory=None, settings=None):
    """给**已有**读通道套本地降级（启动期 legacy AlphaClient 用；默认返回原对象）。

    未配置 reader.fallback=local 时**原样返回 primary**（零行为变化）。
    """
    settings = settings or reader_settings(
        account, config, base_dir=base_dir, kind="alpha")
    if settings.get("fallback") != "local":
        return primary
    return FallbackReader(primary, account, config, base_dir=base_dir,
                          local_reader=local_reader, local_factory=local_factory,
                          settings=settings)


# ============================================================
# 工厂
# ============================================================
def _build_local_reader(account, config, settings, base_dir, kwargs, local_reader=None):
    """按解析好的 settings 造 LocalReader（lazy import，alpha 路径不加载它）。"""
    if local_reader is not None:
        return local_reader
    from .local_reader import LocalReader
    allowed = ("self_wxid", "name_aliases", "poll_interval", "timeout",
               "refresh_keys", "verbose")
    params = {key: kwargs[key] for key in kwargs if key in allowed}
    params.setdefault("poll_interval", settings.get("poll_interval"))
    params.setdefault("timeout", settings.get("timeout"))
    params.setdefault("name_aliases", settings.get("name_aliases") or [])
    if settings.get("data_dir"):
        params["data_dir"] = settings["data_dir"]
    if settings.get("keys_json"):
        params["keys_json"] = settings["keys_json"]
    return LocalReader(account, config, base_dir=base_dir, **params)


def build_reader(account, config=None, *, kind=None, base_dir=".", fallback=None,
                 data_dir=None, keys_json=None, local_reader=None,
                 local_factory=None, **kwargs):
    """按 kind 造读通道：alpha（默认）/ weflow（应急兼容）/ local（本地只读）。

    - alpha：默认；reader.fallback=local 时返回 FallbackReader（Alpha 失败自动切本地）；
    - weflow：应急兼容层，行为不变；
    - local：LocalReader（lazy import），完全不走 Alpha HTTP。
    为什么不在这里做「自动探测」：数据源必须显式，猜错会读错号的库。
    local_reader / local_factory 只用于演练与测试注入（生产不传）。
    """
    settings = reader_settings(
        account, config, base_dir=base_dir, kind=kind, fallback=fallback,
        data_dir=data_dir, keys_json=keys_json,
        base_url=kwargs.get("base_url"), token=kwargs.get("token"),
        timeout=kwargs.get("timeout"), poll_interval=kwargs.get("poll_interval"),
        source_database=kwargs.get("source_database"),
    )
    if settings["kind"] == "local":
        return _build_local_reader(account, config, settings, base_dir, kwargs,
                                   local_reader=local_reader)
    if settings["kind"] == "weflow":
        from .weflow_compat import WeFlowReader
        return WeFlowReader(account, config, base_dir=base_dir, **kwargs)
    primary = AlphaReader(account, config, base_dir=base_dir, **kwargs)
    if settings.get("fallback") == "local":
        return FallbackReader(primary, account, config, base_dir=base_dir,
                              local_reader=local_reader,
                              local_factory=local_factory, settings=settings)
    return primary


__all__ = [
    "AlphaReader", "FallbackReader", "LocalFallbackUnavailable",
    "build_reader", "wrap_local_fallback", "reader_backend_status",
    "reader_settings",
    "MessageDeduper", "MessageIdentity", "message_identity",
    "TYPE_TEXT", "MENTION_SEPS", "parse_mention_text", "quoted_sender",
    "is_text", "is_own", "appmsg_type", "DEFAULT_BASE_URL",
    "MAX_MESSAGES", "MAX_SESSIONS", "SSE_PATH", "SSE_READ_TIMEOUT",
    "DEFAULT_DEDUPE_MAX_PER_CONVERSATION",
]
