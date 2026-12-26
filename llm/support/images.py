# -*- coding: utf-8 -*-
"""图片相关纯函数：带图消息拼接 / 图片数据有效性（无状态）。

从 llm/brain.py 原样搬出（2026-10-19 后端结构拆分）：
  · _attach_images    —— 把图（或"看不到图"的说明）拼到最后一条 user 消息
  · _plausible_image  —— 真图判定（长度 + 文件头）

⚠️ 只读入参、返回新对象；日志 logger 名字沿用 "brain"（与搬出前同一条日志）。
"""
import base64
import logging

log = logging.getLogger("brain")


def _attach_images(messages: list, pics: list, note: str = "") -> list:
    r"""把图片（或"看不到图"的文字说明）拼到**最后一条 user 消息**上（task-130①）。

    · pics 非空 -> 那条 user 的 content 变成 [文本, 图片…]（**文本原样保留**，含【行为提醒】）
    · pics 为空但给了 note -> 在文本后面接一句"对方发了图但我看不到"
    · 都不给 -> 原样返回

    纯函数、返回新列表，方便单测；**不改调用方的 messages**（换家时每家各自拼）。
    """
    if not messages:
        return list(messages or [])
    if not pics and not str(note or "").strip():
        return list(messages)
    out = list(messages)
    idx = None
    for i in range(len(out) - 1, -1, -1):
        if (out[i] or {}).get("role") == "user":
            idx = i
            break
    if idx is None:
        # 🔴 task-135（审计）：这里以前**静默**返回 —— 图/说明就这么没了（skill 点名的静默失败形态）。
        log.warning("🖼️ _attach_images：消息里最后一条不是 user（roles=%s）-> "
                    "**这一轮的图/说明没能拼进去**（请查调用方）",
                    [str((m or {}).get("role")) for m in out][-4:])
        return out
    m = dict(out[idx])
    base = m.get("content")
    if isinstance(base, list):                       # 理论上不会走到这儿
        base = "".join(p.get("text", "") for p in base if isinstance(p, dict))
    base = str(base or "")
    if pics:
        content: list = [{"type": "text", "text": base}]
        for b, mm in pics:
            content.append({"type": "image_url",
                            "image_url": {"url": f"data:{mm or 'image/jpeg'};base64,"
                                                 f"{base64.b64encode(b).decode()}"}})
        m["content"] = content
    else:
        m["content"] = base + "\n" + str(note).strip()
    out[idx] = m
    return out


def _plausible_image(data) -> bool:

    if not data or len(data) < 32:
        return False
    try:
        head = bytes(data[:12])
    except Exception:                                        # noqa: BLE001
        return False
    if head.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"BM")):
        return True
    return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
