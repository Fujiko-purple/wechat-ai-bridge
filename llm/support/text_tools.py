# -*- coding: utf-8 -*-
"""文本 / prompt 组装纯函数：行为提醒 / 字符数 / 上下文弹窗载荷（无状态）。

从 llm/brain.py 原样搬出（2026-10-19 后端结构拆分）：
  · with_tail_reminder   —— 【行为提醒】追加到最后一条 user 消息（返回新列表）
  · _msgs_chars          —— prompt 字符数（热路径，不 json.dumps）
  · _kb_inject_payload   —— 「照旧注入」的人物画像/群成员动态 -> 弹窗记录字段
  · _KB_INJECT_TEXT_MAX  —— 弹窗里注入条目的正文上限

⚠️ 纯计算：不读写模块级可变全局；brain.py 保留同名 re-export。
"""


def with_tail_reminder(msgs: list[dict], text: str) -> list[dict]:
    r"""把【行为提醒】追加到**最后一条 user 消息**的末尾（纯函数，好单测）。

    · 支持两种 content：字符串（普通消息）/ 列表（带图的多模态消息 -> 追加一个 text 片段）
    · 没有 user 消息 / text 为空 -> 原样返回（绝不硬塞一条新消息）
    · 返回**新的列表**（不原地改调用方的列表），消息本身也复制一份再改
    """
    if not msgs or not str(text or "").strip():
        return msgs
    idx = None
    for i in range(len(msgs) - 1, -1, -1):
        if (msgs[i] or {}).get("role") == "user":
            idx = i
            break
    if idx is None:
        return msgs
    out = list(msgs)
    m = dict(out[idx])
    c = m.get("content")
    if isinstance(c, list):
        m["content"] = list(c) + [{"type": "text", "text": str(text)}]
    else:
        m["content"] = ((c or "") + "\n\n" + str(text)).strip()
    out[idx] = m
    return out


def _msgs_chars(messages: list) -> int:
    """prompt 的字符数（不 json.dumps 整个 messages —— 那在热路径上太浪费）。"""
    n = 0
    for m in (messages or []):
        c = (m or {}).get("content")
        if isinstance(c, str):
            n += len(c)
        elif isinstance(c, list):
            for part in c:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    n += len(part["text"])
                elif isinstance(part, dict):
                    n += 80            # 图片 base64 之类：只记一个粗略量，别把体积算爆
        n += 20                     # role/分隔的固定开销
    return n


#: 弹窗里「照旧注入」条目的正文上限（别把记录文件撑大；点条目预览时现拉全文）
_KB_INJECT_TEXT_MAX = 3000


def _kb_inject_payload(prof_rows, dig_rows, kb_chars: int = 0) -> dict:
    """把「照旧注入」的人物画像/群成员动态转成 prompt 记录字段（上下文弹窗②渲染用）。

    为什么要有（2026-10-19 用户要求）：这两类**不依赖检索**（每轮按说话人/被提到的人注入），
    以前弹窗只写一句「见①完整的上下文」，用户看不到注入了谁、内容是什么，也没法发现
    「画像写错了」。这里存 条目元数据（id/分类/标题/字数）+ 正文（截 _KB_INJECT_TEXT_MAX 字），
    前端用与命中**共用的一套行**渲染：点条目 = 只读预览；要改去知识库对应分类。
    """
    def _item(_r):
        _r = _r or {}
        _c = str(_r.get("content") or "")
        return {"id": _r.get("id"),
                "category": str(_r.get("category") or ""),
                "title": str(_r.get("title") or ""),
                "chars": len(_c),
                "text": _c[:_KB_INJECT_TEXT_MAX]}

    return {"profiles": [_item(_r) for _r in (prof_rows or [])],
            "digests": [_item(_r) for _r in (dig_rows or [])],
            "kb_chars": int(kb_chars or 0)}
