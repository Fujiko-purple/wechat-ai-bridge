# -*- coding: utf-8 -*-
"""pool/identity.py —— 公共池的消息身份（message_uid）规则。

设计依据
========
docs/00_契约/10_群级公共池读权限方案.md §4.3（身份/唯一键/去重）、§4.3.2（绝对禁止表）、
§4.3.3（无 server_id 的软匹配）；docs/工程结构.md §2；
docs/工程结构.md §6.4/§6.7（server_id 才跨账号稳定）。

规则（优先级从高到低）
=====================
1) server_id 可解析为正整数  ->  "svr:<十进制>"（basis=server_id）
2) server_id 缺失 / 0 / 负数，但群、发送者/时间、正文至少有一样能取到
                              ->  "h:<sha256>"（basis=content_hash）
3) 连群都取不到，且发送者/时间/正文全空 -> None：不参与去重（写入方跳过并计数）
4) 无 server_id 的行若在「同群 + 同发送者 + 同类型 + ±1s + 同正文哈希」里唯一命中
   一条已有消息 -> 复用它的 uid（basis=soft_match，见设计 §4.3.3）；
   命中两条 -> 不猜，按哈希建新行并由写入方记 ambiguous_match 缺口。

**绝对禁止**（写进评审清单，代码里也不提供开关）：
- local_id 进 uid（账号库内行号，跨号必撞）；
- account_id 进 uid（同一消息会因账号不同而分裂）；
- platform_message_id 顶替 server_id；
- (ms, local_id) 当全局键；
- 用 "msg-<sha256>"（Alpha 的读取身份）当世界身份。

与 access/reader.message_identity 的关系
========================================
access/reader.message_identity() 是**进程内去重**用的键：server_id 优先，回退
(conversation_id, local_id)。池是**存储层**身份，回退键绝不能用 local_id，
所以两者只在 server_id 这一档完全相同 —— 本模块在取 server_id 时**直接复用**
access.reader 的解析（含 _alpha.raw 优先级），保证同一份 payload 在两处
得到同一个 server_id（测试 pool/tests_pool.py 有专项断言）。
"""
from __future__ import annotations

import hashlib
import json
from collections import namedtuple

#: h: 哈希的域前缀。**改它等于给所有无 server_id 的消息重新发身份**，
#: 线上池里已有行会变成孤儿 —— 只在明确要整体重算时改版本号。
UID_HASH_DOMAIN = "wxbot.pool.uid.v1"
#: uid 前缀（设计 §4.2/§4.3）
UID_PREFIX_SERVER = "svr:"
UID_PREFIX_HASH = "h:"
#: 同秒内多条消息的排序键；sort_seq 是毫秒（设计 §4.5.1）
HASH_VERSION = 1
#: 软匹配的时间窗（±1s，设计 §4.3.3）
SOFT_MATCH_WINDOW_MS = 1000

#: basis 取值（写进日志/测试/缺口 note，别改字符串）
BASIS_SERVER = "server_id"
BASIS_HASH = "content_hash"
BASIS_SOFT = "soft_match"

MessageUid = namedtuple(
    "MessageUid",
    "uid basis server_id group_id content_hash sort_seq local_id create_time")


def _text(value) -> str:
    """None/"None"/"null" 一律当空串（与 access/reader._id_text 同口径）。"""
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in ("none", "null"):
        return ""
    return text


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def normalize_server_id(value) -> str:
    """server_id 规范化：空 / 0 / 负数都视为「没有」。

    微信 server_id 是正整数；字符串数字统一成十进制字符串，非数字的非空值
    原样保留（不同 Alpha 版本可能给字符串 ID）。与
    access/reader._server_id_text 逐条一致（测试有对照）。
    """
    text = _text(value)
    if not text:
        return ""
    try:
        number = int(text)
    except (TypeError, ValueError):
        return text
    return str(number) if number > 0 else ""


def normalize_text(text) -> str:
    """正文归一：去首尾空白 + 连续空白压成一个空格；**不做大小写折叠**。

    中文无大小写语义，英文保持原样（设计 §4.3.1）。
    """
    if text is None:
        return ""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", "replace")
    return " ".join(str(text).split())


def text_hash(text) -> str:
    """正文哈希（messages.content_hash 用；软匹配的比较列）。"""
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def content_fingerprint(group_id, sender_id, create_time, source_type, text) -> str:
    """h:<sha256> 的摘要部分。

    用 JSON 数组而不是「竖线」拼接：字段值里出现分隔符也不会造成歧义
    （设计 §4.3.1 只规定了参与字段，没规定拼接方式）。
    """
    payload = [
        UID_HASH_DOMAIN,
        _text(group_id),
        _text(sender_id),
        _int(create_time),
        _int(source_type),
        normalize_text(text),
    ]
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                      sort_keys=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 取字段
def _pick(msg: dict, *keys):
    """按 keys 顺序从消息字典取第一个非空值；取不到时再翻 _alpha.raw。"""
    if not isinstance(msg, dict):
        return None
    for key in keys:
        value = msg.get(key)
        if value not in (None, ""):
            return value
    alpha = msg.get("_alpha")
    if isinstance(alpha, dict):
        raw = alpha.get("raw")
        if isinstance(raw, dict):
            for key in keys:
                value = raw.get(key)
                if value not in (None, ""):
                    return value
    return None


def conversation_id_of(msg: dict) -> str:
    """群/会话 ID：conversation_id > conversationId > talker > sessionId > group_id。"""
    return _text(_pick(msg, "conversation_id", "conversationId", "talker",
                       "sessionId", "session_id", "group_id"))


def _reader_server_id(msg: dict) -> str:
    """复用 access.reader 的 server_id 解析（含 _alpha.raw.server_id 优先）。"""
    try:
        from access.reader import message_identity as _reader_identity
    except Exception:  # pragma: no cover - access 不可用时退回本地兜底
        _reader_identity = None
    if _reader_identity is not None:
        try:
            identity = _reader_identity(msg)
        except Exception:
            identity = None
        if identity is not None and getattr(identity, "basis", "") == "server_id":
            return normalize_server_id(identity.server_id)
    return ""


def server_id_of(msg: dict) -> str:
    """server_id 规范化后的字符串（取不到为 ""）。"""
    if not isinstance(msg, dict):
        return ""
    from_reader = _reader_server_id(msg)
    if from_reader:
        return from_reader
    # reader 不可用 / 它判定没有 server_id 时才走本地兜底；
    # 注意：平台 ID（platform_message_id）**不**顶包（设计 §4.3.2）。
    alpha = msg.get("_alpha") if isinstance(msg.get("_alpha"), dict) else None
    if alpha and isinstance(alpha.get("raw"), dict):
        src = alpha["raw"]
        for key in ("server_id", "serverId", "svrId", "msgSvrId"):
            value = normalize_server_id(src.get(key))
            if value:
                return value
        return ""
    return normalize_server_id(_pick(msg, "server_id", "serverId"))


def sender_id_of(msg: dict) -> str:
    return _text(_pick(msg, "sender_id", "senderUsername", "sender", "sender_wxid"))


def sort_seq_of(msg: dict) -> int:
    """毫秒排序键 sort_seq：sortSeq > sort_seq > sent_at_unix_ms。"""
    value = _pick(msg, "sortSeq", "sort_seq", "sent_at_unix_ms", "sentAtMs")
    if value is not None:
        return _int(value)
    return 0


def create_time_of(msg: dict) -> int:
    """秒级时间 create_time：createTime > create_time > sortSeq//1000。"""
    value = _pick(msg, "createTime", "create_time", "sent_at_unix")
    if value is not None:
        return _int(value)
    seq = sort_seq_of(msg)
    return seq // 1000 if seq > 0 else 0


def source_type_of(msg: dict) -> int:
    return _int(_pick(msg, "source_type", "localType", "local_type", "sourceType"))


def message_text_of(msg: dict) -> str:
    value = _pick(msg, "text", "content", "rawContent", "parsedContent")
    if value is None:
        return ""
    return normalize_text(value)


# ---------------------------------------------------------------- 生成
def build_uid(group_id, server_id="", sender_id="", create_time=0,
              source_type=0, text=""):
    """按规则生成身份（纯函数，不含账号/毫秒游标）。

    返回 MessageUid 或 None（None = 没有安全身份）。
    """
    group = _text(group_id)
    sid = normalize_server_id(server_id)
    if sid:
        return MessageUid(UID_PREFIX_SERVER + sid, BASIS_SERVER, sid, group,
                          "", 0, 0, 0)
    if not group:
        return None
    create_time = _int(create_time)
    sender = _text(sender_id)
    body = normalize_text(text)
    if not (sender or create_time > 0 or body):
        # 只剩一个群 id：所有这类行会算出同一个 uid -> 宁可跳过，绝不误合并
        return None
    digest = content_fingerprint(group, sender, create_time, source_type, body)
    return MessageUid(UID_PREFIX_HASH + digest, BASIS_HASH, "", group,
                      text_hash(body), 0, 0, create_time)


def message_uid(msg: dict, *, group_id=None):
    """从消息字典算身份（吃 local_reader / Alpha / WeFlow 三种形状）。

    - group_id 参数优先（调用方明确知道是哪个群时传它）；否则从消息里取；
    - 返回 None 表示「没有安全身份」：写入方必须跳过并计数，不能瞎编一个。
    """
    if not isinstance(msg, dict):
        return None
    group = _text(group_id) or conversation_id_of(msg)
    identity = build_uid(
        group_id=group,
        server_id=server_id_of(msg),
        sender_id=sender_id_of(msg),
        create_time=create_time_of(msg),
        source_type=source_type_of(msg),
        text=message_text_of(msg),
    )
    if identity is None:
        return None
    return identity._replace(sort_seq=sort_seq_of(msg),
                             local_id=_int(_pick(msg, "localId", "local_id")))


#: 别名：调用方按「从消息取 uid」的语义命名时更顺
uid_from_message = message_uid


def is_server_uid(uid) -> bool:
    return str(uid or "").startswith(UID_PREFIX_SERVER)


def is_hash_uid(uid) -> bool:
    return str(uid or "").startswith(UID_PREFIX_HASH)


__all__ = [
    "UID_HASH_DOMAIN", "UID_PREFIX_SERVER", "UID_PREFIX_HASH", "HASH_VERSION",
    "SOFT_MATCH_WINDOW_MS", "BASIS_SERVER", "BASIS_HASH", "BASIS_SOFT",
    "MessageUid", "normalize_server_id", "normalize_text", "text_hash",
    "content_fingerprint", "conversation_id_of", "server_id_of", "sender_id_of",
    "sort_seq_of", "create_time_of", "source_type_of", "message_text_of",
    "build_uid", "message_uid", "uid_from_message", "is_server_uid", "is_hash_uid",
]
