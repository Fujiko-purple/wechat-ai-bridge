# -*- coding: utf-8 -*-

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET

#: 展示层允许的 kind（与 docs/工程结构.md 的映射表一致）
KINDS = (
    "text", "image", "emoji", "voice", "video", "file",
    "link", "card", "quote", "system", "other",
)

#: 每种 kind 的兜底文案（拿不到任何细节时用）
PLACEHOLDERS = {
    "text": "",
    "image": "[图片]",
    "emoji": "[表情]",
    "voice": "[语音]",
    "video": "[视频]",
    "file": "[文件]",
    "link": "[链接]",
    "card": "[卡片]",
    "quote": "[引用]",
    "system": "[系统消息]",
    "other": "[其他消息]",
}

#: 解析失败（不是「不支持的类型」，而是真的读不出结构）
UNKNOWN_TEXT = "[未知消息]"
#: 完全没有正文（池里偶尔有空行）
EMPTY_TEXT = "[空消息]"

#: 单条展示文本上限（raw 不受影响；防止一条巨型文本把页面撑爆）
MAX_TEXT_CHARS = 4000
#: 引用预览上限
MAX_QUOTE_CHARS = 120
#: 最多解析几层「引用里套引用」
MAX_QUOTE_DEPTH = 3
#: 超过这个长度的正文不再尝试整段 ElementTree（仍会走正则兜底）
MAX_PARSE_CHARS = 512 * 1024

#: 微信 XML 声明
_XML_DECL_RE = re.compile(r"^\s*<\?xml[^>]*\?>\s*", re.IGNORECASE | re.DOTALL)
#: 同步器已经剥过发送者前缀，这里再兜一次（手工拷/旧库可能有）
_SENDER_PREFIX_RE = re.compile(
    r"^(?:wxid_[0-9A-Za-z_-]+|[0-9]+@chatroom|gh_[0-9A-Za-z_-]+):\r?\n")
#: XML 1.0 不允许的控制字符（微信字段里偶尔混进来）
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
#: 没有转义的 &（ElementTree 会直接报错）
_BARE_AMP_RE = re.compile(
    r"&(?!#[0-9]+;|#x[0-9a-fA-F]+;|[A-Za-z][A-Za-z0-9_.:-]*;)")
#: 拆出 CDATA，修 & 时不要碰里面的原文
_CDATA_SPLIT_RE = re.compile(r"(<!\[CDATA\[.*?\]\]>)", re.DOTALL)
#: 解析失败后的结构兜底
_ROOT_CHILD_RE = re.compile(
    r"<\s*msg\b[^>]*>\s*(?:<!--.*?-->\s*)*<\s*([A-Za-z0-9_]+)", re.DOTALL)
_SYSMSG_TYPE_RE = re.compile(r"<\s*sysmsg\b[^>]*\btype\s*=\s*[\"']([^\"']+)")
_APPMSG_TYPE_RE = re.compile(
    r"<\s*appmsg\b[^>]*>.*?<\s*type\s*>\s*(\d+)\s*<\s*/\s*type\s*>",
    re.DOTALL)


# ---------------------------------------------------------------- 基础工具
def _as_text(value) -> str:
    """bytes / None / 任意对象 -> str（坏字节也绝不抛）。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        for enc in ("utf-8", "gb18030", "utf-16"):
            try:
                return raw.decode(enc)
            except (UnicodeDecodeError, LookupError):
                continue
        return raw.decode("utf-8", "replace")
    try:
        return str(value)
    except Exception:                        # noqa: BLE001 - 展示层不因怪对象崩
        return ""


def strip_envelope(content) -> str:
    """去掉 BOM / XML 声明 / 发送者前缀，得到用于判型的正文。"""
    text = _CTRL_RE.sub("", _as_text(content)).lstrip("\ufeff")
    text = _SENDER_PREFIX_RE.sub("", text, count=1)
    text = _XML_DECL_RE.sub("", text, count=1)
    return text


def looks_like_xml(content) -> bool:
    """只认微信的三种根：<msg> / <sysmsg> / <appmsg>。

    用户发的普通文本哪怕以 <b> 开头也**不能**当 XML（否则会被吃掉）。
    """
    text = strip_envelope(content).lstrip()
    if not text.startswith("<"):
        return False
    return bool(re.match(r"<\s*(?:msg|sysmsg|appmsg)\b", text, re.IGNORECASE))


def _clip(text: str, limit: int = MAX_TEXT_CHARS) -> str:
    text = _as_text(text)
    if limit > 0 and len(text) > limit:
        return text[: max(0, limit - 1)] + "…"
    return text


def _clean_text(text) -> str:
    """提取出来的字段做轻量清洗：去控制字符、统一换行、去行尾空白、去首尾空行。"""
    text = _CTRL_RE.sub("", _as_text(text))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return text.strip()


def _first_line(text, limit: int = 120) -> str:
    line = _clean_text(text).split("\n", 1)[0].strip()
    return _clip(line, limit)


def _result(kind: str, text, raw, **extra) -> dict:
    kind = kind if kind in KINDS else "other"
    value = _as_text(text)
    value = value if kind == "text" else _clean_text(value)
    if not value:
        value = PLACEHOLDERS.get(kind, "") or UNKNOWN_TEXT
    out = {"kind": kind, "text": _clip(value), "content_raw": _as_text(raw)}
    for key, val in extra.items():
        if val:
            out[key] = val
    return out


# ---------------------------------------------------------------- XML 解析
def _repair_xml(text: str) -> str:
    """尽量把微信写坏的 XML 修到能 parse：控制字符 + 裸 &（CDATA 内不动）。"""
    text = _CTRL_RE.sub("", text)
    parts = _CDATA_SPLIT_RE.split(text)
    for i in range(0, len(parts), 2):        # 偶数下标 = CDATA 之外
        parts[i] = _BARE_AMP_RE.sub("&amp;", parts[i])
    return "".join(parts)


def parse_xml(content):
    """返回 ElementTree 根节点；解析不了返回 None（绝不抛）。"""
    text = strip_envelope(content)
    if not text or len(text) > MAX_PARSE_CHARS:
        return None
    try:
        return ET.fromstring(text)
    except Exception:                        # noqa: BLE001 - 微信 XML 经常不合法
        pass
    try:
        return ET.fromstring(_repair_xml(text))
    except Exception:                        # noqa: BLE001
        return None


def _local(tag) -> str:
    tag = _as_text(tag)
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _child(elem, *names):
    if elem is None:
        return None
    wanted = {n.lower() for n in names}
    for node in list(elem):
        if _local(node.tag).lower() in wanted:
            return node
    return None


def _find(elem, *names):
    """递归找第一个匹配标签（找不到返回 None）。"""
    if elem is None:
        return None
    wanted = {n.lower() for n in names}
    for node in elem.iter():
        if _local(node.tag).lower() in wanted:
            return node
    return None


def _elem_text(elem) -> str:
    if elem is None:
        return ""
    try:
        return _clean_text("".join(elem.itertext()))
    except Exception:                        # noqa: BLE001
        return _clean_text(elem.text or "")


def _attr(elem, name: str, default: str = "") -> str:
    if elem is None:
        return default
    try:
        return _as_text(elem.attrib.get(name, default))
    except Exception:                        # noqa: BLE001
        return default


def _int(value, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _tag_text(text: str, tag: str) -> str:
    """正则版取标签文本（解析失败兜底用）：解实体、去 CDATA。"""
    pattern = re.compile(
        r"<\s*%s\b[^>]*>(.*?)<\s*/\s*%s\s*>" % (re.escape(tag), re.escape(tag)),
        re.DOTALL | re.IGNORECASE)
    match = pattern.search(text or "")
    if not match:
        return ""
    value = match.group(1)
    value = re.sub(r"^\s*<!\[CDATA\[(.*?)\]\]>\s*$", r"\1", value, flags=re.DOTALL)
    return _clean_text(html.unescape(value))


# ---------------------------------------------------------------- 各类型渲染
def _media_result(kind: str, detail: str, raw, **extra) -> dict:
    base = PLACEHOLDERS.get(kind, "")
    text = base + (" " + detail.strip() if detail and detail.strip() else "")
    return _result(kind, text, raw, **extra)


def _voice_detail(elem) -> str:
    ms = _int(_attr(elem, "voicelength"), 0)
    if ms <= 0:
        return ""
    return "%d秒" % max(1, int(round(ms / 1000.0)))


def _video_detail(elem) -> str:
    seconds = _int(_attr(elem, "playlength"), 0)
    if seconds <= 0:
        ms = _int(_attr(elem, "playlength_ms"), 0)
        seconds = max(0, int(round(ms / 1000.0)))
    return "%d秒" % seconds if seconds > 0 else ""


def _quote_preview(content, ref_type: int, depth: int) -> tuple:
    """引用消息里的 content -> (kind, 展示文本)。会递归解析（有层数上限）。"""
    if depth >= MAX_QUOTE_DEPTH:
        return "quote", "[引用]"
    inner = render_message(content, source_type=ref_type,
                           kind_hint="", _depth=depth + 1)
    kind = inner.get("kind") or "other"
    text = inner.get("text") or ""
    if kind == "quote":
        # 引用的引用：只留第一行，避免页面里无限套娃
        text = text.split("\n", 1)[0]
    text = _clip(re.sub(r"\s+", " ", _clean_text(text)), MAX_QUOTE_CHARS)
    return kind, text


def _render_quote(reply_title: str, refer, raw, depth: int) -> dict:
    reply = _clean_text(reply_title)
    quoted_kind = "other"
    quoted_name = ""
    quoted_text = ""
    if refer is not None:
        quoted_name = _elem_text(_child(refer, "displayname")) or \
            _elem_text(_child(refer, "chatusr"))
        ref_type = _int(_elem_text(_child(refer, "type")), 0)
        quoted_raw = _elem_text(_child(refer, "content"))
        if quoted_raw:
            quoted_kind, quoted_text = _quote_preview(quoted_raw, ref_type, depth)

    lines = ["[引用]" + (" " + reply if reply else "")]
    if quoted_text:
        who = (quoted_name + "：") if quoted_name else ""
        lines.append("↳ " + who + quoted_text)
    extra = {}
    if quoted_text:
        extra["quote"] = {"sender": quoted_name, "text": quoted_text,
                          "kind": quoted_kind}
    return _result("quote", "\n".join(lines), raw, **extra)


def _appmsg_result(app_type: int, title: str, des: str, url: str,
                   fileext: str, filename: str, refer, raw, depth: int) -> dict:
    """appmsg 的公共判定（Element 路径和正则兜底共用）。"""
    title = _clean_text(title)
    des = _clean_text(des)
    url = _clean_text(url)
    fileext = _clean_text(fileext).lstrip(".")

    if app_type == 57 or refer is not None:
        return _render_quote(title, refer, raw, depth)

    if app_type == 6:
        name = title or _clean_text(filename)
        if not name and fileext:
            name = "." + fileext
        return _media_result("file", name, raw)

    if app_type in (33, 36):
        return _result("card", "[小程序]" + (" " + title if title else ""), raw)
    if app_type == 19:
        return _result("card", "[聊天记录]" + (" " + title if title else ""), raw)
    if app_type == 24:
        name = title or _clip(re.sub(r"\s+", " ", des), 80)
        return _result("card", "[笔记]" + (" " + name if name else ""), raw)
    if app_type == 51:
        return _result("card", "[卡片]" + (" " + title if title else ""), raw)
    if app_type == 62:
        return _result("system", title or "[拍一拍]", raw)
    if app_type == 2000:
        name = title or _first_line(des)
        return _result("card", "[转账]" + (" " + name if name else ""), raw)
    if app_type == 2001:
        name = title or _first_line(des)
        return _result("card", "[红包]" + (" " + name if name else ""), raw)
    if app_type == 63:
        return _result("card", "[直播]" + (" " + title if title else ""), raw)

    if app_type in (3, 4, 5, 49):
        label = "[音乐]" if app_type == 3 else "[链接]"
        name = title or _first_line(des)
        return _result("link", label + (" " + name if name else ""), raw)

    # 未知 appmsg：有标题就尽量展示，别把 XML 丢给用户
    if title:
        kind = "link" if url else "card"
        label = "[链接]" if kind == "link" else "[卡片]"
        return _result(kind, label + " " + title, raw)
    if des:
        return _result("card", "[卡片] " + _first_line(des), raw)
    return _result("other", PLACEHOLDERS["other"], raw)


def _refer_from_elem(elem):
    return _child(elem, "refermsg")


def _refer_from_regex(text: str):
    """兜底：从原始字符串里抠 refermsg 的字段（没有则 None）。"""
    match = re.search(r"<\s*refermsg\b[^>]*>(.*?)<\s*/\s*refermsg\s*>",
                      text or "", re.DOTALL | re.IGNORECASE)
    if not match:
        return None
    body = match.group(1)
    return {
        "displayname": _tag_text(body, "displayname"),
        "chatusr": _tag_text(body, "chatusr"),
        "type": _tag_text(body, "type"),
        "content": _tag_text(body, "content"),
    }


def _appmsg_from_elem(elem, raw, depth: int) -> dict:
    title = _elem_text(_child(elem, "title"))
    des = _elem_text(_child(elem, "des"))
    url = _elem_text(_child(elem, "url"))
    attach = _child(elem, "appattach")
    fileext = _elem_text(_child(attach, "fileext")) if attach is not None else ""
    filename = _elem_text(_child(attach, "filename")) if attach is not None else ""
    app_type = _int(_elem_text(_child(elem, "type")), 0)
    refer = _refer_from_elem(elem)
    return _appmsg_result(app_type, title, des, url, fileext, filename,
                          refer, raw, depth)


def _render_sysmsg(root, raw) -> dict:
    revoke = _find(root, "revokemsg")
    if revoke is not None:
        content = _elem_text(_child(revoke, "content"))
        return _result("system", content or "有人撤回了一条消息", raw)

    template = _find(root, "sysmsgtemplate")
    if template is not None:
        plain = _elem_text(_child(template, "plain"))
        if plain:
            return _result("system", plain, raw)
        content_template = _child(template, "content_template")
        text = _elem_text(_child(content_template, "template"))
        link_list = _child(content_template, "link_list")
        if link_list is not None:
            for link in list(link_list):
                if _local(link.tag).lower() != "link":
                    continue
                name = _attr(link, "name").strip()
                if not name:
                    continue
                names = []
                member_list = _child(link, "memberlist")
                if member_list is not None:
                    for member in list(member_list):
                        if _local(member.tag).lower() != "member":
                            continue
                        nick = _elem_text(_child(member, "nickname"))
                        if nick:
                            names.append(nick)
                sep = _elem_text(_child(link, "separator")) or "、"
                value = sep.join(names)
                if not value and names:
                    value = names[0]
                text = text.replace("$" + name + "$", value)
                text = text.replace(" + name + ", value)
        text = _clean_text(text)
        if text:
            return _result("system", text, raw)

    for node in root.iter():
        if _local(node.tag).lower() in ("content", "plain", "text"):
            value = _elem_text(node)
            if value:
                return _result("system", value, raw)
    sys_type = _attr(root, "type").strip()
    return _result("system", "[系统消息]" + (" " + sys_type if sys_type else ""), raw)


def _render_msg(root, raw, depth: int) -> dict:
    for node in list(root):
        name = _local(node.tag).lower()
        if name == "emoji":
            # emoji type 1/2/3 都是表情；不动 XML 属性
            return _media_result("emoji", "", raw)
        if name == "img":
            return _media_result("image", "", raw)
        if name == "voicemsg":
            return _media_result("voice", _voice_detail(node), raw)
        if name == "videomsg":
            return _media_result("video", _video_detail(node), raw)
        if name == "appmsg":
            return _appmsg_from_elem(node, raw, depth)
        if name == "location":
            label = _attr(node, "poiname") or _attr(node, "label")
            return _result("other", "[位置]" + (" " + label if label else ""), raw)
        if name in ("voipmsg", "voipnotify", "voipinvitemsg"):
            return _result("system", "[语音通话]", raw)
        if name == "sysmsg":
            return _render_sysmsg(node, raw)
        # 未知子标签：如果里面有可读文本，就展示它
        value = _elem_text(node)
        if value and not value.startswith("<"):
            return _result("other", "[其他消息] " + _first_line(value), raw)
    return _result("other", PLACEHOLDERS["other"], raw)


def _kind_from_source_type(source_type: int) -> str:
    value = _int(source_type, 0)
    mapping = {1: "text", 3: "image", 34: "voice", 43: "video", 47: "emoji",
               48: "other", 49: "link", 10000: "system"}
    if value in mapping:
        return mapping[value]
    # appmsg 的 source_type 高 32 位是子类型（57<<32+49 等）：正文空时也能给对占位
    app_type = value >> 32
    if app_type == 6:
        return "file"
    if app_type == 57:
        return "quote"
    if app_type == 62:
        return "system"
    if app_type in (19, 24, 33, 36, 51, 63, 2000, 2001):
        return "card"
    if app_type in (3, 4, 5, 49):
        return "link"
    return ""


def _tolerant_render(text: str, raw, source_type: int, depth: int) -> dict:
    """ElementTree 失败后的兜底：用正则认识结构，认不出才 [未知消息]。"""
    body = text.lstrip()
    if re.match(r"<\s*sysmsg\b", body, re.IGNORECASE):
        sys_type = _SYSMSG_TYPE_RE.search(body)
        if sys_type and sys_type.group(1).lower() == "revokemsg":
            content = _tag_text(body, "content")
            return _result("system", content or "有人撤回了一条消息", raw)
        template = _tag_text(body, "template")
        if template:
            return _result("system", template, raw)
        content = _tag_text(body, "content")
        if content:
            return _result("system", content, raw)

    child_match = _ROOT_CHILD_RE.search(body)
    child = child_match.group(1).lower() if child_match else ""
    if child in ("emoji", "img", "voicemsg", "videomsg"):
        detail = ""
        if child == "voicemsg":
            match = re.search(r"\bvoicelength\s*=\s*[\"'](\d+)", body)
            if match:
                detail = "%d秒" % max(1, int(round(int(match.group(1)) / 1000.0)))
        elif child == "videomsg":
            match = re.search(r"\bplaylength\s*=\s*[\"'](\d+)", body)
            if match:
                detail = "%d秒" % int(match.group(1))
        kind = {"emoji": "emoji", "img": "image", "voicemsg": "voice",
                "videomsg": "video"}[child]
        return _media_result(kind, detail, raw)
    if child == "appmsg":
        type_match = _APPMSG_TYPE_RE.search(body)
        app_type = _int(type_match.group(1) if type_match else 0, 0)
        return _appmsg_result(app_type, _tag_text(body, "title"),
                              _tag_text(body, "des"), _tag_text(body, "url"),
                              _tag_text(body, "fileext"),
                              _tag_text(body, "filename"),
                              _refer_from_regex(body), raw, depth)
    if child == "location":
        label = ""
        match = re.search(r"\b(?:poiname|label)\s*=\s*[\"']([^\"']*)", body)
        if match:
            label = match.group(1)
        return _result("other", "[位置]" + (" " + label if label else ""), raw)

    return _result("other", UNKNOWN_TEXT, raw)


def _render(content, source_type: int, kind_hint: str, depth: int) -> dict:
    raw = _as_text(content)
    text = strip_envelope(raw)
    hint = _as_text(kind_hint).strip().lower()
    if not text.strip():
        kind = _kind_from_source_type(source_type)
        if not kind and hint in KINDS:
            kind = hint
        fallback = PLACEHOLDERS.get(kind or "", "") if kind else EMPTY_TEXT
        return _result(kind or "other", fallback, raw)

    if not looks_like_xml(raw):
        # 普通文本：原文照旧；系统类纯文本（入群提示等）标 system
        if hint == "system" or _int(source_type, 0) == 10000:
            return _result("system", raw, raw)
        return _result("text", raw, raw)

    root = parse_xml(raw)
    if root is None:
        return _tolerant_render(text, raw, source_type, depth)

    name = _local(root.tag).lower()
    if name == "sysmsg":
        return _render_sysmsg(root, raw)
    if name == "msg":
        return _render_msg(root, raw, depth)
    if name == "appmsg":
        return _appmsg_from_elem(root, raw, depth)
    return _result("other", "[其他消息]", raw)


def render_message(content, *, source_type: int = 0, kind_hint: str = "",
                   _depth: int = 0) -> dict:
    """把一条微信 content 归一化成 {kind, text, content_raw}（绝不抛）。

    source_type / kind_hint 来自池里的列，只在「正文空 / 纯文本系统消息」时用作提示，
    不会覆盖 XML 自己声明的内容。
    """
    try:
        return _render(content, _int(source_type, 0), kind_hint, _int(_depth, 0))
    except Exception:                        # noqa: BLE001 - 最后一道保险
        raw = _as_text(content)
        return _result("other", UNKNOWN_TEXT, raw)


__all__ = ["KINDS", "PLACEHOLDERS", "UNKNOWN_TEXT", "EMPTY_TEXT", "render_message",
           "looks_like_xml", "parse_xml", "strip_envelope"]
