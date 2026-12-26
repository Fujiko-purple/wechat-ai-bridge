# -*- coding: utf-8 -*-
r"""塔罗 / 运势 / 签到：命令识别（**整串锚定**）+ 场景说明文案 —— 纯函数（2026-10-02 从 fun.py 搬迁）。

· 只 import 标准库（features/** 的边界守卫会扫 AST）；
· 「整串锚定 + 客套前缀」的老规矩原样保留 —— 这正是「运气真好」「塔罗牌多少钱一副」
  不会被当成命令的原因（回归：tests/test_features_tarot.py）；
· ⚠️ 正则与文案**照抄 fun.py**，别"顺手优化" —— 改一个字就可能多/少命中一种说法。
"""
from __future__ import annotations

import re
from datetime import date, datetime, time as dtime, timedelta
from typing import Any, Optional

KINDS = ("tarot", "fortune", "checkin")

KIND_LABEL = {"tarot": "抽塔罗", "fortune": "看运势", "checkin": "签到"}


# ================================================================ 命令识别

_TRAIL = r"(?:吧|呀|啊|哦|噢|呗|嘛|了|啦|~|～|！|!|。|\.|，|,)*"
# 命令前的客气话/动词（可叠加几个）。
# 注意：「看看/查查/算算」这类动词也要认，否则「看看我今天的运势」这种最自然的说法会漏。
# 放宽前缀是安全的 —— 真正把关的是后面**整串锚定**的核心词（运势/运程/塔罗/签/签到），
# 「帮我看看这段代码」放宽后依然不命中。
_POLITE = (r"(?:帮我|给我|麻烦|请|我想|我要|我来|让我|"
           r"看看|查查|测测|算算|来|求|想|要|看|查|测|算)*?")

_CHECKIN_RE = re.compile(
    r"^" + _POLITE + r"(?:每日|今日|今天|每天的)*" +
    r"(?:签到|打卡|签个到|打个卡)" + _TRAIL + r"$"
)

# 塔罗：动词可选 + 对象必须是「塔罗(牌)」或「签」。
# 「这塔罗牌挺好看」「塔罗牌多少钱一副」「抽奖结果出来了吗」都因为**整串锚定**而不会命中。
_TAROT_RE = re.compile(
    r"^" + _POLITE +
    r"(?:抽|抽个|抽张|抽一张|抽一个|来|来个|来张|来一张|求个|看|看看)?" +
    r"(?:塔罗牌|塔罗|签)" +
    r"(?:一下|一把|一张|一个)?" + _TRAIL + r"$"
)

# 运势：核心只能是「运势/运程」；「今天怎么样」这类必须**带日期前缀**才认，
# 免得群里单说一句「怎么样」就被当成算命。
_FORTUNE_RE = re.compile(
    r"^" + _POLITE +
    r"(?:我的|我)?" +
    r"(?:(?:今天|今日|今天的|今日的|本日)(?:的)?(?:运气)?(?:运势|运程|怎么样|咋样|如何|怎样)" +
    r"|(?:运势|运程))" + _TRAIL + r"$"
)

_STRIP_RE = re.compile(r"[\s\u2005\u00a0]+")


def parse(text: str) -> Optional[tuple[str, dict]]:
    """识别娱乐命令，返回 (kind, params) 或 None。

    kind 只有三种：
        'tarot'   塔罗 / 抽塔罗 / 抽张塔罗 / 抽签 / 抽个签 / 来张塔罗 / 来一张塔罗牌
        'fortune' 运势 / 今日运势 / 今天运势 / 今天怎么样 / 今天运气怎么样
        'checkin' 签到 / 打卡 / 每日签到 / 签个到

    ⚠️ 整串锚定匹配，**不能误判普通聊天**：
       「运气真好」「这塔罗牌挺好看」「今天运气不错」「打卡机坏了」「签到表在哪」
       「抽奖结果出来了吗」「签合同要注意什么」全部返回 None。
    ⚠️ 与 tools_extra.parse_command（总结命令）互不干扰：两边各认各的，认不出就返回 None。
    """
    if not text:
        return None
    compact = _STRIP_RE.sub("", str(text))
    if not compact:
        return None
    # 签到先判：「签到」里也含「签」，先让更具体的规则吃掉
    if _CHECKIN_RE.match(compact):
        return ("checkin", {})
    if _TAROT_RE.match(compact):
        return ("tarot", {})
    if _FORTUNE_RE.match(compact):
        return ("fortune", {})
    return None


# ================================================================ 文案（给 brain 用）

def _card_line(card: dict) -> str:
    pos = "逆位" if card.get("reversed") else "正位"
    kws = "、".join(card.get("keywords") or [])
    return f"{card.get('name', '?')}（{card.get('en', '')}·{pos}）：{kws} —— {card.get('meaning', '')}"


# ================================================================ 提示词（给 brain 用）

_TAROT_STYLE = (
    "用你自己的口吻（人设已经在 system 里给你了）来解读，"
    "结合群里平时聊的东西和梗，别写成塔罗教科书，别把牌义原样念一遍。"
    "两三句话，别太长。逆位就按逆位的含义说，别反了。"
)


def tarot_prompt(card: dict, speaker: str, question: str = "") -> str:
    """拼一段给模型的提示片段：把抽到的牌告诉它，要求用本人设口吻解读。

    ⚠️ 这里**不写死机器人的名字**（比如把另一个项目的 bot 名写进来）——
       人设由 brain 的 system prompt 提供，换个名字/换套人设都不用改这里。
    """
    card = card or {}
    who = str(speaker or "这位群友").strip() or "这位群友"
    lines = [
        f"【塔罗牌】{who} 抽到了一张：{_card_line(card)}",
    ]
    q = str(question or "").strip()
    if q:
        lines.append(f"他/她的问题是：{q}")
    lines.append(_TAROT_STYLE)
    return "\n".join(lines)


# ================================================================ 日期工具（纯函数；跨天靠注入 now 测）

def _parse_day(text: str) -> Optional[date]:
    t = str(text or "").strip()
    if not t:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            continue
    return None


def _day_str(today: str = "", now: float = 0.0) -> str:
    """今天的日期字符串（**本地时区口径**，和 fun.py 一致）。

    · today 传了（'YYYY-MM-DD'）就用它 —— 老口径，测试注入跨天用；
    · now 传了（>0 的秒级时间戳）就用它那一刻的本地日期 —— 接缝口径（ctx.now）；
    · 都没传 -> 本地时区的此刻（生产口径）。
    """
    d = _parse_day(today)
    if d:
        return d.isoformat()
    if now and now > 0:
        return datetime.fromtimestamp(float(now)).date().isoformat()
    return datetime.now().date().isoformat()


def _shift_day(day: str, days: int) -> str:
    d = _parse_day(day)
    return (d + timedelta(days=days)).isoformat() if d else ""


def _seconds_to_midnight(day: str, now: float = 0.0) -> int:
    """距离下一个零点还有多少秒。注入日期时按整天算，避免出现负数。"""
    d = _parse_day(day)
    if not d:
        return 86400
    nxt = datetime.combine(d + timedelta(days=1), dtime.min)
    base = datetime.fromtimestamp(float(now)) if now and now > 0 else datetime.now()
    delta = int((nxt - base).total_seconds())
    return delta if 0 < delta <= 86400 else 86400


# ================================================================ 场景说明（给 brain）

def fun_context(kind: str, payload: dict, speaker: str, streak: int = 0) -> str:
    """给模型的一段中文说明（塞进 user 消息前面）：这是什么场景、要它做什么。

    三种 kind 都能生成非空文本：
        tarot   —— 抽到的牌 + 正逆位 + 牌义，要求用本人设口吻解读
        fortune —— 今天的日期，要求给一句当天的运势（结合牌面/心情，别装神弄鬼过头）
        checkin —— 连续签到天数，要求夸一句/损一句，别写成打卡机的播报
    """
    payload = payload if isinstance(payload, dict) else {}
    who = str(speaker or "这位群友").strip() or "这位群友"
    day = str(payload.get("date") or _day_str())

    if kind == "tarot":
        card = payload.get("card") if isinstance(payload.get("card"), dict) else payload
        if not isinstance(card, dict) or not card.get("name"):
            return f"【塔罗】{who} 想抽一张塔罗，但这次没抽到牌。随便说句好话圆过去，别穿帮。"
        q = str(payload.get("question") or "").strip()
        head = f"【塔罗】{who} 抽到了一张：{_card_line(card)}"
        if q:
            head += f"\n他/她的问题是：{q}"
        return head + "\n" + _TAROT_STYLE

    if kind == "fortune":
        extra = ""
        if payload.get("card") and isinstance(payload.get("card"), dict):
            extra = f"今天顺手抽到的牌是：{_card_line(payload['card'])}\n"
        return (f"【今日运势】今天是 {day}，{who} 想看今天的运势。\n{extra}"
                f"用你自己的口吻给一句今天的运势，具体一点（宜做什么、注意什么），"
                f"可以结合群里的梗，别写成星座网站那种套话，两三句话。")

    if kind == "checkin":
        streak = int(streak or 0) or int(payload.get("streak") or 0)
        tail = (f"已经连续签到 {streak} 天了，夸他/她一句（或者傲娇地损一句）。"
                if streak > 1 else "这是第一天签到（或者断了重来）。提一句就行，别太热情。")
        return (f"【签到】今天是 {day}，{who} 刚签了个到，{tail}\n"
                f"用你自己的口吻回一句，别写成打卡机的播报，也别报时。")
