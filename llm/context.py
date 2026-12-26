# -*- coding: utf-8 -*-
"""Brain 的上下文选择纯函数（llm/context.py）。

从 llm/brain.py 的人物画像/动态选择逻辑抽出：输入是已经取好的
profile/digest/alias 映射，不读 store，也不持有缓存。
"""
from __future__ import annotations

import re
from typing import Callable


#: 注入 prompt 的「人物画像」段标题。

#:    作息、常聊话题、口头禅这些会变的交给「群成员动态」+ 知识库检索 —— 所以这里**不能再要求**
#:    模型「按他们的性格和说话习惯来互动」：画像是身份卡，不是人设卡。
#:    ⚠️ 前缀「【人物画像」不许改：上下文弹窗按它分节（admin/web/js/modals/10-v2.js）。
PROFILE_HEADER = ("【人物画像 · 这些人固定不变的身份与经历"
                  "（近况、说话习惯看下面的群成员动态）】\n")


_WXID_LINE_RE = re.compile(r"^[ \t]*-[ \t]*wxid[：:][^\n]*\n?", re.M)


def strip_wxid_lines(text: str) -> str:

    return _WXID_LINE_RE.sub("", str(text or "")).strip()


def public_profile_rows(rows: list[dict]) -> list[dict]:
    """画像行的「给模型看」版本：剥掉 wxid 行。**不改原 dict，也不改库。**"""
    out: list[dict] = []
    for r in (rows or []):
        if not isinstance(r, dict):
            continue
        out.append({**r, "content": strip_wxid_lines(r.get("content") or "")})
    return out


def history_for_turn(history, keep: int, full: bool = True) -> list:

    h = list(history or [])
    if full:
        return h
    try:
        k = int(keep or 0)
    except (TypeError, ValueError):
        k = 0
    return h[-k:] if k > 0 else h


def select_focus_rows(prof: dict, digests: dict, names: list) -> tuple[list[dict], list[dict]]:
    """按名字取（画像行, 动态行）。

    动态不再只取当月：同一个成员保留最近两个月的「成员 · YYYY-MM」
    （通常就是当月 + 上月）。月初只有几天时，上个月的摘要仍然能提供
    稳定的背景，不至于只靠几条新发言判断一个人。
    """
    prof_rows: list[dict] = []
    dig_rows: list[dict] = []
    taken: set[str] = set()          # 已取的画像 title / 动态 title
    people: set[str] = set()         # 已取画像的人（最多 2 人）
    for raw in names:
        n = str(raw or "").strip()
        if not n:
            continue
        row = prof.get(n)
        if row is None:
            # 别名兜底：条目正文/标签里提到这个名字也算
            for title, r in prof.items():
                if title in taken:
                    continue
                blob = f"{r.get('content') or ''} {r.get('tags') or ''}"
                if n in blob:
                    row = r
                    break
        if row is not None:
            title = str(row.get("title") or "")
            if title and title not in people:
                people.add(title)
                taken.add(title)
                prof_rows.append(row)
                # 同一成员：最近两个月的动态（当月 + 上月，或最近两期）
                keys = []
                if title in digests:
                    keys.append(title)
                for t2 in digests:
                    if t2 != title and (t2.startswith(title + " ") or t2.startswith(title + " · ")):
                        keys.append(t2)
                for key in sorted(set(keys))[-2:]:
                    if key in taken:
                        continue
                    taken.add(key)
                    dig_rows.append(digests[key])
        # 最多 2 个人（每个人 画像 + 最多 2 个月动态）
        if len(people) >= 2:
            break
    return prof_rows, dig_rows


def render_profiles(prof_rows: list[dict], dig_rows: list[dict],
                    render_kb: Callable[..., str], max_chars: int = 1400) -> str:
    """把画像/动态行渲染成 prompt 文本；空列表 -> 空串。"""
    picked = list(prof_rows) + list(dig_rows)
    if not picked:
        return ""
    return render_kb(picked, max_chars=max_chars)


def mentioned_names(text: str, prof: dict, alias_map: dict) -> list[str]:
    """问题里点到的群成员（整串包含，避免单字名被 2-gram 切没）。"""
    if not prof or not text:
        return []
    hits = [t for t in prof if t and t in text]
    for alias, title in alias_map.items():
        if alias and alias in text and title not in hits:
            hits.append(title)
    return hits
