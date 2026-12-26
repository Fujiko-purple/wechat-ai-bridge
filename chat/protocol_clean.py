# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import re
from typing import Any

_CALL_RE = re.compile(r"call:[A-Za-z0-9_.-]+:emit_answer\s*\{content:", re.I)
_FENCE_RE = re.compile(r"```(?:function_call|json)?\s*", re.I)
_NAME_RE = re.compile(r'"name"\s*:\s*"emit_answer"', re.I)


#   **Analyzing the Context** / **Interpreting the Intent** / **Crafting the Dialogue**


_CITE_RE = re.compile(r"[\[【]\s*(?:cite|citation)\s*[:：][^\]】]{0,60}?[\]】]", re.I)


_REASON_HEAD_RE = re.compile(
    r"(?im)^\s*\*\*(?:analyzing|interpreting|refining|adjusting|crafting|"
    r"planning|thinking|reasoning|drafting|evaluating|checking|finalizing)\b[^*\n]*\*\*\s*$")
_CJK_RE = re.compile(r"[\u3400-\u9fff]")


def _body_from_json(value: Any) -> str:
    """从 emit_answer 的 args 里取正文；兼容 content / text / answer。"""
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ""
    for key in ("content", "text", "answer", "message"):
        v = value.get(key)
        if isinstance(v, str) and v.strip():
            return v
    args = value.get("args")
    if isinstance(args, (dict, str)):
        return _body_from_json(args)
    return ""


def _balanced_content(text: str, open_at: int) -> tuple[str, int]:
    """从 '{content:' 后面取到配对的 '}'（支持正文里出现成对花括号）。"""
    depth = 1
    i = open_at
    while i < len(text):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_at:i], i + 1
        i += 1
    return text[open_at:], len(text)


def _strip_quotes(s: str) -> str:
    s = str(s or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        try:
            return str(json.loads(s)) if s[0] == '"' else s[1:-1]
        except Exception:
            return s[1:-1]
    return s


def _clean_call_blocks(text: str) -> str | None:
    """提取所有 call:...:emit_answer{content:...}，返回拼接正文；没有则 None。"""
    matches = list(_CALL_RE.finditer(text))
    if not matches:
        return None
    out: list[str] = []
    for m in matches:
        body, _end = _balanced_content(text, m.end())
        body = _strip_quotes(body)
        if "\\n" in body:
            try:
                body = bytes(body, "utf-8").decode("unicode_escape")
            except Exception:
                pass
        if body.strip():
            out.append(body.strip())
    return "\n\n".join(out) if out else ""


def _json_at(text: str, start: int) -> tuple[str, int]:
    """从 start 处的 '{' 开始取完整 JSON 对象（含花括号）。"""
    depth = 0
    i = start
    while i < len(text):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1], i + 1
        i += 1
    return text[start:], len(text)


def _clean_json_blobs(text: str) -> str | None:
    """处理 function_call 代码块 / 裸 emit_answer JSON。"""
    if not _NAME_RE.search(text) and not _FENCE_RE.search(text):
        return None
    candidates: list[str] = []
    for m in _FENCE_RE.finditer(text):
        start = m.end()
        if start >= len(text):
            continue
        body, _end = _json_at(text, start) if text[start] == "{" else (text[start:], len(text))
        if body.strip():
            candidates.append(body.strip())
    s = text.strip()
    if s.startswith("{") and s.endswith("}"):
        candidates.append(s)
    for raw in candidates:
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        if not isinstance(obj, (dict, list)):
            continue
        items = obj if isinstance(obj, list) else [obj]
        got: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").lower()
            args = item.get("args")
            if name == "emit_answer" or (not name and args):
                b = _body_from_json(args)
                if b.strip():
                    got.append(b.strip())
        if got:
            return "\n\n".join(got)
    return None


def strip_embedded_protocol(text: Any) -> str:
    """把大段上下文里的 emit_answer 包装**就地替换成正文**，保留周围内容。

    与 clean_model_reply 的区别：后者用于“整条模型回复”，只返回正文；
    本函数用于 R3 的完整上下文，绝不能把其它历史整段丢掉。
    """
    s = str(text or "")
    if not s or "emit_answer" not in s:
        return s
    out: list[str] = []
    pos = 0
    for m in _CALL_RE.finditer(s):
        body, end = _balanced_content(s, m.end())
        out.append(s[pos:m.start()])
        out.append(_strip_quotes(body))
        pos = end
    if pos == 0:
        return s
    out.append(s[pos:])
    return "".join(out)


def _dedupe_repeated_tail(text: str) -> str:

    s = str(text or "")
    paras = re.split(r"\n\s*\n", s)
    if len(paras) < 4:
        return s
    # 模型常在重复块的第二份开头加一个 [表情:...]（例如“害羞”），
    # 直接比较原文会漏掉整块；比较时剥掉这个前缀，但保留一份标记供表情发送。
    _EMO_PREFIX_RE = re.compile(r"^\s*(\[表情:[^\]]+\])\s*")
    norm, prefixes = [], []
    for p in paras:
        m = _EMO_PREFIX_RE.match(p)
        prefixes.append(m.group(1) if m else "")
        norm.append(p[m.end():].strip() if m else p.strip())
    # 句尾单独一行 [表情:...] 不参与正文比较，最后再保留一份。
    tail_marker = ""
    if norm and not norm[-1] and prefixes[-1]:
        tail_marker = prefixes[-1]
        paras, prefixes, norm = paras[:-1], prefixes[:-1], norm[:-1]
    if len(norm) < 4:
        return s
    # 尾部 k 段 == 紧邻前面的 k 段；k>=2，且重复内容够长才清理。
    for k in range(len(norm) // 2, 1, -1):
        if norm[-k:] == norm[-2 * k:-k]:
            if sum(len(x) for x in norm[-k:]) >= 60:
                keep = paras[:-k]
                marker = next((x for x in prefixes[-k:] if x), "") or tail_marker
                if marker and not any(marker in p for p in keep):
                    keep[-1] = keep[-1].rstrip() + " " + marker
                out = "\n\n".join(keep).rstrip()
                return out + (("\n\n" + tail_marker) if tail_marker and marker != tail_marker else "")
    return s


def _strip_reasoning_leak(text: str) -> str:
    """剥掉模型自问自答式英文思维链，返回最后的正文。

    只认成组的英文分析标题（至少两个），避免把普通聊天里单个 **Analyzing** 误伤。
    典型形态：
      **Analyzing the Context**\n...\n**Crafting the Dialogue**\n...\n最终中文正文
    最终正文取最后一个标题之后、第一个含中文的连续段落块。
    """
    s = str(text or "")
    heads = list(_REASON_HEAD_RE.finditer(s))
    if len(heads) < 2:
        return s
    tail = s[heads[-1].end():].strip()
    paras = re.split(r"\n\s*\n", tail)
    for i, p in enumerate(paras):
        if _CJK_RE.search(p):
            return "\n\n".join(paras[i:]).strip()
    # 没有中文正文时宁可退回标题前的内容，也不把整段英文分析发出去。
    return s[:heads[0].start()].strip()


def _strip_cite_markers(text: str) -> str:
    """去掉 `[cite: 3, 4]` 这类接地标记，并收拾它留下的多余空格。"""
    s = str(text or "")
    if not _CITE_RE.search(s):
        return s
    s = _CITE_RE.sub("", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    # 标记夹在中文之间时，别留下一个空格（中文不用空格分词）
    s = re.sub(r"(?<=[\u3400-\u9fff])[ \t]+(?=[\u3400-\u9fff])", "", s)
    s = re.sub(r"[ \t]+(?=[，。！？；：、）】」』])", "", s)
    s = re.sub(r"[ \t]+\n", "\n", s)
    return s.strip()


def clean_model_reply(text: Any) -> str:
    """清理模型协议泄漏 + 重复尾段；无协议/无重复时**原样返回**。"""
    s = _strip_cite_markers(_strip_reasoning_leak(str(text or "")))
    if not s.strip():
        return s
    got = _clean_call_blocks(s) if ("emit_answer" in s or "function_call" in s) else None
    if got is not None:
        return _dedupe_repeated_tail(got)
    got = _clean_json_blobs(s) if ("emit_answer" in s or "function_call" in s) else None
    if got is not None:
        return _dedupe_repeated_tail(got)
    return _dedupe_repeated_tail(s)
