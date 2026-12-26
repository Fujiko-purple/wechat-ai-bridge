# -*- coding: utf-8 -*-
r"""fun.py —— 群内娱乐功能：塔罗抽签 + 每日运势/签到。

⚠️ **本模块绝不调 LLM**（连 openai/httpx 都不 import）。
   它只负责四件事：识别命令 / 抽牌 / 查每日限额 / 记签到。
   真正的「话术」由 bot.py 拿这里拼好的场景说明去交给 brain 生成 ——
   所以它能脱离网络独立单测，一个 token 都不花。

对应两个用户批准的功能：
    · 塔罗 / 抽签   —— 一个人就能玩，纯文本
    · 每日运势/签到 —— 同上，还能顺便养成习惯

为什么不做 21点/好感度：微信**没有按钮组件**（不像 Discord），
且 5 人小群很难凑齐同时在线，多人实时玩法不现实（Lead 的调研结论）。

存储：一律用 store 的 **kv 表**，不新建表。
    fun:<kind>:<群ID>:<人>      = 'YYYY-MM-DD'   今天的名额用掉了没
    fun:streak:<群ID>:<人>      = 整数            连续签到天数
    fun:lastcheckin:<群ID>:<人> = 'YYYY-MM-DD'    上次签到日期
"""

from __future__ import annotations

import logging
import random
import re
from datetime import date, datetime, time as dtime, timedelta
from typing import Any, Optional

log = logging.getLogger("fun")

__all__ = ["parse_fun_command", "draw_tarot", "tarot_prompt", "daily_guard",
           "checkin_streak", "fun_context", "KINDS", "CARDS", "MAJOR_ARCANA"]

KINDS = ("tarot", "fortune", "checkin")

_KIND_LABEL = {"tarot": "抽塔罗", "fortune": "看运势", "checkin": "签到"}

# ================================================================ 塔罗：22 张大阿卡纳
# 牌义自己写的，一句话；关键词 2-4 个。顺序沿用标准大阿卡纳 0-21。
# (中文名, 英文名, 正位关键词, 正位解读, 逆位关键词, 逆位解读)
_TAROT_TABLE: tuple[tuple[str, str, tuple[str, ...], str, tuple[str, ...], str], ...] = (
    ("愚者", "The Fool", ("开始", "冒险", "自由"),
     "全新的开始，别怕，跳下去再说。", ("鲁莽", "没准备好"), "勇气可嘉但没做准备，先看清脚下。"),
    ("魔术师", "The Magician", ("行动力", "资源", "创造"),
     "你手上的牌够用了，动手就能成。", ("空谈", "拖延"), "想法一堆没落地，先做一件算一件。"),
    ("女祭司", "The High Priestess", ("直觉", "秘密", "观察"),
     "别急着表态，你心里其实知道答案。", ("忽视直觉", "自欺"), "直觉在报警，你却硬要装没听见。"),
    ("皇后", "The Empress", ("丰盛", "滋养", "享受"),
     "这段时间不缺东西，放松点。", ("过度付出", "停滞"), "照顾别人之前，先照顾自己。"),
    ("皇帝", "The Emperor", ("秩序", "掌控", "规则"),
     "立规矩、定计划，稳住就赢。", ("固执", "死板"), "抓得太紧反而失控，松一手。"),
    ("教皇", "The Hierophant", ("传统", "请教", "规矩"),
     "按老办法来，或者找个懂的人问问。", ("教条", "唱反调"), "规矩不一定对，但先想清楚再反。"),
    ("恋人", "The Lovers", ("默契", "选择", "关系"),
     "有人跟你合得来，或者该做个选择了。", ("分歧", "犹豫"), "两边都想要，最后两边都留不住。"),
    ("战车", "The Chariot", ("前进", "意志", "胜利"),
     "冲就完了，方向别乱。", ("失控", "内耗"), "用力过猛容易翻车，先稳住方向盘。"),
    ("力量", "Strength", ("耐心", "温柔", "克制"),
     "不用硬刚，慢慢磨反而赢。", ("逞强", "自我怀疑"), "别硬撑，承认累不丢人。"),
    ("隐士", "The Hermit", ("独处", "自省", "沉淀"),
     "一个人待会儿，答案在里面。", ("封闭", "逃避"), "躲太久了，该出来见见人。"),
    ("命运之轮", "Wheel of Fortune", ("转机", "时机", "变化"),
     "风向在变，这次可能转好了。", ("卡壳", "重复踩坑"), "同样的坑又踩一次，该换个走法。"),
    ("正义", "Justice", ("公平", "因果", "权衡"),
     "该讲道理讲道理，账总要算。", ("偏袒", "逃避"), "别绕了，该认的认。"),
    ("倒吊人", "The Hanged Man", ("停滞", "换个角度", "等待"),
     "卡住不一定是坏事，换个方向看。", ("白等", "钻牛角尖"), "等太久了，再等也等不来。"),
    ("死神", "Death", ("结束", "断舍离", "转变"),
     "有件事该结束了，结束才有新的。", ("拖延", "放不下"), "早该翻篇的事，还攥着不放。"),
    ("节制", "Temperance", ("平衡", "调和", "慢慢来"),
     "别极端，中间那条路最稳。", ("失衡", "过头"), "忽冷忽热，节奏得调回来。"),
    ("恶魔", "The Devil", ("诱惑", "执念", "上瘾"),
     "有东西在绑着你，多半是你自己绑的。", ("挣脱", "看清"), "你已经看清了，可以走了。"),
    ("塔", "The Tower", ("突变", "崩塌", "真相"),
     "要出事了，但塌完才好重建。", ("侥幸", "延迟爆发"), "问题压着没炸，别当没事。"),
    ("星星", "The Star", ("希望", "疗愈", "灵感"),
     "慢慢会好的，先给自己喘口气。", ("失望", "没信心"), "别急着否定自己，光还在。"),
    ("月亮", "The Moon", ("迷惘", "不安", "看不清"),
     "现在看不清很正常，别急着下结论。", ("迷雾散去", "真相"), "想不通的事快有答案了。"),
    ("太阳", "The Sun", ("顺利", "开心", "被看见"),
     "好事来了，大方高兴。", ("暂时阴云", "过度乐观"), "还行，但别高兴太早。"),
    ("审判", "Judgement", ("觉醒", "复盘", "召唤"),
     "该复盘了，你会想明白一件事。", ("逃避", "自我怀疑"), "别躲着不面对，躲不过的。"),
    ("世界", "The World", ("完成", "圆满", "收尾"),
     "一个阶段要收尾了，做得不错。", ("差一步", "未竟"), "就差最后一把，别松。"),
)

MAJOR_ARCANA = len(_TAROT_TABLE)      # 22

CARDS: tuple[dict, ...] = tuple(
    {"id": i, "name": name, "en": en,
     "up": {"keywords": list(up_kw), "meaning": up_meaning},
     "rev": {"keywords": list(rev_kw), "meaning": rev_meaning}}
    for i, (name, en, up_kw, up_meaning, rev_kw, rev_meaning) in enumerate(_TAROT_TABLE)
)

_CARD_BY_NAME = {c["name"]: c for c in CARDS}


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


def parse_fun_command(text: str) -> Optional[tuple[str, dict]]:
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


# ================================================================ 抽牌

def draw_tarot(seed: int | None = None) -> dict:
    """抽一张塔罗（22 张大阿卡纳，正位或逆位）。

    返回 {'name','en','reversed','keywords','meaning'}

    seed 给了就用 random.Random(seed)（测试可复现），不给就用真随机。
    正逆位各 50%（数字塔罗的通行做法）。
    """
    rng = random.Random(seed) if seed is not None else random
    card = rng.choice(CARDS)
    reversed_ = rng.random() < 0.5
    face = card["rev"] if reversed_ else card["up"]
    return {
        "name": card["name"],
        "en": card["en"],
        "reversed": bool(reversed_),
        "keywords": list(face["keywords"]),
        "meaning": face["meaning"],
    }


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


# ================================================================ 日期工具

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


def _day_str(today: str = "") -> str:
    """今天的日期字符串。today 传了就用传的（测试注入跨天），否则用本地时区。"""
    d = _parse_day(today)
    return (d or datetime.now().date()).isoformat()


def _shift_day(day: str, days: int) -> str:
    d = _parse_day(day)
    return (d + timedelta(days=days)).isoformat() if d else ""


def _seconds_to_midnight(day: str) -> int:
    """距离下一个零点还有多少秒。注入日期时按整天算，避免出现负数。"""
    d = _parse_day(day)
    if not d:
        return 86400
    nxt = datetime.combine(d + timedelta(days=1), dtime.min)
    delta = int((nxt - datetime.now()).total_seconds())
    return delta if 0 < delta <= 86400 else 86400


# ================================================================ 每日限额

def daily_guard(store, group_id: str, speaker: str, kind: str, *,
                today: str = "") -> tuple[bool, dict]:
    """每人每天每类只能一次（用户明确担心被刷）。

    kv: fun:<kind>:<群ID>:<人> = 'YYYY-MM-DD'

    ⚠️ **允许时会立刻把今天的名额占掉**（写入 kv）—— 接口里没有第二个「记账」函数，
       所以「检查 + 占用」必须在这一次调用里完成。每次触发只调一次。

    返回 (allowed, info)。info 固定含 {'date','last','kind','allowed'}；
    不允许时额外带 'next_date'（下次可用的日期）和 'wait_seconds'（还有多久）以及 'message'。

    没有 store / 群为空 / 人为空 → 一律放行（娱乐功能不能把回复卡死）。
    today 是测试用的注入参数；生产不传，用本地日期。
    """
    day = _day_str(today)
    info: dict[str, Any] = {"date": day, "last": "", "kind": kind, "allowed": False}

    if store is None or not group_id or not speaker:
        info["allowed"] = True
        info["note"] = "没有 store / 群或人为空，未做限额"
        return True, info

    key = f"fun:{kind}:{group_id}:{speaker}"
    try:
        last = str(store.kv_get(key, "") or "").strip()
    except Exception as e:
        log.warning(f"读限额失败（本次放行）：{e}")
        info["allowed"] = True
        info["note"] = f"读限额失败：{e}"
        return True, info

    info["last"] = last
    if last == day:
        info["next_date"] = _shift_day(day, 1)
        info["wait_seconds"] = _seconds_to_midnight(day)
        info["message"] = f"今天已经{_KIND_LABEL.get(kind, kind)}过了，明天再来"
        return False, info

    try:
        store.kv_set(key, day)
    except Exception as e:
        log.warning(f"写限额失败：{e}")
    info["allowed"] = True
    return True, info


# ================================================================ 签到

def checkin_streak(store, group_id: str, speaker: str, *, today: str = "") -> int:
    """连续签到天数（今天签到时调用；断一天就重置为 1）。

    kv: fun:streak:<群ID>:<人>      = 整数
        fun:lastcheckin:<群ID>:<人> = 'YYYY-MM-DD'

    · 昨天签过 -> 天数 + 1
    · 其它情况（第一次签 / 断了）-> 重置为 1
    · **同一天重复调用是幂等的**（返回原值，不会加倍）—— 免得 Lead 多调一次就变 2 天

    today 是测试用的注入参数；生产不传。
    """
    day = _day_str(today)
    if store is None or not group_id or not speaker:
        return 1

    k_streak = f"fun:streak:{group_id}:{speaker}"
    k_last = f"fun:lastcheckin:{group_id}:{speaker}"
    try:
        last = str(store.kv_get(k_last, "") or "").strip()
        try:
            streak = int(str(store.kv_get(k_streak, "0") or "0").strip() or 0)
        except (TypeError, ValueError):
            streak = 0
    except Exception as e:
        log.warning(f"读签到失败：{e}")
        return 1

    if last == day:                       # 今天已经签过 -> 幂等
        return max(1, streak)

    streak = streak + 1 if last == _shift_day(day, -1) else 1
    try:
        store.kv_set(k_streak, str(streak))
        store.kv_set(k_last, day)
    except Exception as e:
        log.warning(f"写签到失败：{e}")
    return streak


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

    return f"【{kind}】{who} 触发了一个娱乐功能（{day}）。用你自己的口吻回一句。"
