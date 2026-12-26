# -*- coding: utf-8 -*-
"""图片 / 表情 / 引用解析纯函数（无状态）。

从 app/bot.py 原样搬出（2026-10-19 后端结构拆分）：
  · is_image              —— 普通图(3) + 表情包(47) 都算"能看的图"
  · _plausible_image      —— 真图判定（长度 + 文件头，防 8 字节 PNG 头幻觉）
  · _MEDIA_WORDS / is_media_placeholder —— 媒体占位符（形状 + 媒体词）
  · _appmsg_text          —— 引用消息 XML -> 用户实际打的字
  · quoted_context        —— 引用文字时把引文带给模型
  · build_reply_question  —— 把「图是谁发的」拼进只送模型的那份 question

⚠️ 只读入参、返回新对象；不依赖 bot 的模块级可变全局。
⚠️ _QUOTE_IMG_MD5_RE 仍留在 bot.py（只有停在那边的 async quoted_image 用它）。
"""
import re

from chat.names import display_name


def is_image(msg: dict) -> bool:

    return int(msg.get("localType") or 0) in (3, 47)


def is_sticker(msg: dict) -> bool:
    """是不是表情包（localType=47）。

    表情包默认**不参与自动选图**；只有当前消息/引用图这类 explicit 路径，
    或用户明确问“这个表情”时才允许带上。
    """
    return int(msg.get("localType") or 0) == 47


def _plausible_image(data: bytes) -> bool:

    if not data or len(data) < 32:
        return False
    head = bytes(data[:12])
    if head.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"BM")):
        return True
    return head[:4] == b"RIFF" and head[8:12] == b"WEBP"


#    -> 于是"引用的是图"被当成"引用的是文字" -> 机器人只看到「[动画表情]」四个字 -> 说「光艾特我不说话」。
#    （这是今天第二次栽在"白名单不全"上，上次是 task-121 的 _plausible_image。）


#      · 有媒体词但不是"整条就一个方括号" -> 也当文字（比如「[图片]这个好看」是人在说话）
_MEDIA_WORDS = ("图片", "表情", "动图", "动画表情", "视频", "语音", "文件", "位置", "名片",
                "链接", "音乐", "小程序", "转账", "红包", "接龙", "聊天记录", "引用",
                "gif", "sticker", "emoji", "image", "video")


def is_media_placeholder(text) -> bool:
    """这段内容是"一个媒体占位符"（不是人打的字）吗？

    形状：整条就是一方括号包裹的短词（无换行、里面没有嵌套方括号）
    内容：含媒体词（图片 / 表情 / 动画表情 / 视频 / …）
    """
    c = str(text or "").strip()
    if not (3 <= len(c) <= 24) or "\n" in c:
        return False
    if not (c.startswith("[") and c.endswith("]")):
        return False
    inner = c[1:-1].strip()
    if not inner or "[" in inner or "]" in inner:
        return False
    low = inner.lower()
    return any(w in low for w in _MEDIA_WORDS)


#: 模型读历史时照抄这个形态，把文件名当正文发了出来。历史里只保留标记、去掉文件名。
_EMO_FILE_RE = re.compile(r"(\[\s*表情\s*[:：][^\]】]{1,12}?\s*[\]】])\s*"
                          r"[0-9a-fA-F]{16,}\.(?:webp|png|jpe?g|gif)\b")


#: XML 声明不是说话人前缀（2026-12-08 用户：历史里混进「<?xml version="1.0"?>：正文」）
_XML_DECL_RE = re.compile(r"^\s*<\?xml[^>]*\?>\s*", re.IGNORECASE)


def _appmsg_text(content: str) -> str:
    """把消息 content 里的微信 XML 压成可读短文本。

    覆盖引用 appmsg/title、图片/表情/语音等媒体 XML，以及历史里的
    「说话人：<msg>…」前缀；目标是不把 md5/cdnurl/fromusername 带进 prompt。

    ⚠️ 只产出**文本**，从不取图：图片走 turn_images/raw XML（见 chat/media 里的
    quoted_image 与 fetch_turn_images），所以这里剥离 XML 声明不会影响识图。
    """
    if not content:
        return content
    # 先抹掉「[表情:X] <md5>.webp」里的文件名（任何分支都要生效）
    content = _EMO_FILE_RE.sub(r"\1", str(content))
    # 2026-10-31：历史记录里可能是「说话人：<msg><emoji ...>/<img ...>」，
    # 不只是整条 XML；统一压成 [表情]/[图片]，别把 md5/cdnurl 带进模型。
    _raw = str(content)
    _xml_at = _raw.lower().find("<msg")
    _prefix = _raw[:_xml_at].rstrip() if _xml_at > 0 else ""
    # 🔴 2026-12-08：`<?xml version="1.0"?>` 是**文件头**，不是说话人 —— 以前被当成前缀
    #    拼进正文（历史里就成了「成员丙：<?xml version="1.0"?>：哇 是示例图！」），白吃 token。
    if _prefix:
        _prefix = _XML_DECL_RE.sub("", _prefix)
    _body = _raw[_xml_at:] if _xml_at >= 0 else _raw
    if _body.lstrip().startswith("<") and "<appmsg" not in _body.lower():
        try:
            from retrieval.legacy.retrieve import _xml_msg_label
            _label = _xml_msg_label(_body)
        except Exception:                                # noqa: BLE001
            _label = ""
        if _label:
            return ((_prefix + "：") if _prefix and not _prefix.endswith(("：", ":")) else _prefix) + _label
    if not _body.lstrip().startswith("<"):
        return content
    import html as _html
    m = re.search(r"<title>(.*?)</title>", _body, re.S)
    if m:
        t = _html.unescape(m.group(1)).strip()
        if t:
            return ((_prefix + "：") if _prefix and not _prefix.endswith(("：", ":")) else _prefix) + t
    m = re.search(r"<refermsg>.*?<content>(.*?)</content>", _body, re.S)
    if m:
        t = _html.unescape(m.group(1)).strip()
        if t:
            return ((_prefix + "：") if _prefix and not _prefix.endswith(("：", ":")) else _prefix) + t
    return content


def quote_from_appmsg(content: str) -> dict | None:

    import html as _html
    raw = str(content or "")
    if "<refermsg" not in raw and "&lt;refermsg" not in raw:
        return None
    text = _html.unescape(raw)
    ref = re.search(r"<refermsg>(.*?)</refermsg>", text, re.S)
    if not ref:
        return None
    block = ref.group(1)

    def _tag(name: str) -> str:
        m = re.search(r"<%s(?:\s[^>]*)?>(.*?)</%s>" % (name, name), block, re.S)
        return _html.unescape(m.group(1)).strip() if m else ""

    qcontent = _tag("content")
    if not qcontent:
        return None
    typ = _tag("type")
    out = {
        "platformMessageId": _tag("svrid"),
        "sender": _tag("chatusr") or _tag("fromusr"),
        "accountName": _tag("displayname"),
        "content": qcontent,
    }
    if typ:
        out["type"] = typ
    return out


def quoted_context(raw_msg: dict, names: dict | None = None) -> str:

    q = raw_msg.get("quote") or {}
    if not isinstance(q, dict) or not q:
        q = quote_from_appmsg(raw_msg.get("content") or "")
    if not isinstance(q, dict):
        return ""
    c = str(q.get("content") or "").strip()
    # 2026-10-18：图片/表情的引用 content 可能是**整段 XML**（<msg><img aeskey=...>）——

    if c.lstrip().startswith("<") or c.lstrip().startswith("&lt;"):
        return ""
    if not c or is_media_placeholder(c):
        # 🔴 task-139：判据从"白名单"改成"形状+媒体词"（[动画表情] 这类变体不再漏）
        return ""                      # 引用的是图/表情/视频 -> 交给 quoted_image 处理
    who = ""
    if names:
        who = display_name(str(q.get("sender") or ""), names)
    who = who or str(q.get("accountName") or "").strip()
    c = c.replace(chr(10), " ")[:300]
    return f"【引用 {who} 的话：{c}】" if who else f"【引用：{c}】"


def build_reply_question(question: str, image_note: str) -> str:
    """把「图是谁发的」拼进**只送给模型的那一份** question。

    ⚠️ 只在最后一步拼：检索（build_context）、命令识别（塔罗/签到/总结）、记忆
       （remember/save_memory）**全都继续用原来那份干净的 question**。
       直接改 question 会把说明文字喂进检索词和命令匹配里 —— 那会把命令识别搞坏。
    """
    note = str(image_note or "").strip()
    return f"{question}{chr(10)}{note}" if note else question
