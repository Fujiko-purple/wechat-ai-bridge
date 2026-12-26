# -*- coding: utf-8 -*-

from __future__ import annotations

import random
import re
from datetime import datetime

# ================================================================ 牌 / 点数

SUITS = ("S", "H", "D", "C")                     # 黑桃 红心 方块 梅花
RANKS = ("A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K")
_SUIT_GLYPH = {"S": "♠", "H": "♥", "D": "♦", "C": "♣"}
_TEN_RANKS = ("10", "J", "Q", "K")
ACT = "@我 要牌 / @我 停牌"                       # 每条局中回复都要带这一句
TAIL_OVER = "（本局结束：%s 这次不生效，想再开一局就说 @我 来局21点）" % ACT


def new_deck() -> list:
    """1 副 52 张，形如 "SA" / "H10" / "DK"。"""
    return [s + r for s in SUITS for r in RANKS]


def shuffled(rng=None) -> list:
    """洗一副新牌返回（**结果**进状态，seed 不进）。"""
    d = new_deck()
    (rng or random).shuffle(d)
    return d


def draw_many(deck, pos, n, rng=None) -> tuple:
    """从 deck[pos:] 拿 n 张。**牌堆见底自动重洗**（绝不 IndexError）。

    返回 (cards, deck, pos)：重洗过的话 deck 是新的一副、pos 从 0 重新走。
    """
    deck = list(deck or [])
    pos = int(pos or 0)
    out = []
    for _ in range(max(0, int(n))):
        if pos >= len(deck):
            deck = shuffled(rng)
            pos = 0
        out.append(deck[pos])
        pos += 1
    return out, deck, pos


def card_value(card) -> tuple:
    """返回 (点数, 是不是 A)。J/Q/K/10 都算 10，A 先算 11。"""
    rank = str(card)[1:]
    if rank == "A":
        return 11, True
    if rank in _TEN_RANKS:
        return 10, False
    try:
        return int(rank), False
    except (TypeError, ValueError):
        return 0, False


def hand_value(cards) -> tuple:

    total = 0
    aces = 0
    for c in (cards or []):
        v, is_ace = card_value(c)
        if is_ace:
            total += 1                               # A 先一律算 1
            aces += 1
        else:
            total += v
    soft = False
    while aces > 0 and total + 10 <= 21:             # 每张 A 最多升一次；能升就升（升到升不动）
        total += 10
        aces -= 1
        soft = True
    return total, soft


def is_blackjack(cards) -> bool:
    """**恰好两张**且 A+10（不依赖 hand_value —— 三张凑到 21 不算）。"""
    cs = list(cards or [])
    if len(cs) != 2:
        return False
    has_ace = any(card_value(c)[1] for c in cs)
    has_ten = any((not card_value(c)[1]) and card_value(c)[0] == 10 for c in cs)
    return has_ace and has_ten


def dealer_should_hit(cards) -> bool:
    """庄家唯一的一处要牌判据：**≤16 补、≥17 停**（软 17 也停，S17）。"""
    return hand_value(cards)[0] <= 16


def card_glyph(card) -> str:
    c = str(card)
    return _SUIT_GLYPH.get(c[:1], "?") + c[1:]


def fmt_hand(cards) -> str:
    cs = list(cards or [])
    return " ".join(card_glyph(c) for c in cs) if cs else "（空手）"


def hand_label(cards) -> str:
    """牌面 + 点数，例：`♠A ♥9 = 20 点（软）`。"""
    v, soft = hand_value(cards)
    if v > 21:
        tag = "（爆）"
    elif soft:
        tag = "（软）"
    else:
        tag = ""
    return "%s = %d 点%s" % (fmt_hand(cards), v, tag)


def day_str(ts) -> str:
    """本地时区的 `YYYY-MM-DD`（照 fun._day_str 的口径，但自己实现，不 import 项目模块）。"""
    return datetime.fromtimestamp(float(ts)).date().isoformat()


def week_str(ts) -> str:
    """本地时区的 ISO 周，例 `2026-W40`（战绩按周滚动）。"""
    y, w, _ = datetime.fromtimestamp(float(ts)).isocalendar()
    return "%04d-W%02d" % (int(y), int(w))


# ================================================================ 文案（随机变体）

def fill(rng, variants, **kw) -> str:
    """从同义变体里随机挑一条填好 —— **填完才返回，不留占位符**。"""
    return (rng or random).choice(variants) % kw


_V_DEAL = (
    "%(who)s，牌发好了：%(hand)s。庄家亮着 %(up)s。现在轮到 %(who)s 说话：%(act)s",
    "开局！%(who)s 摸到 %(hand)s，对家明牌 %(up)s。该 %(who)s 出牌了：%(act)s",
    "%(who)s 起手就是 %(hand)s，庄家的明牌是 %(up)s。要还是不要？%(act)s",
    "洗好牌了 —— %(who)s 手上 %(hand)s，庄家 %(up)s 亮着。轮到 %(who)s：%(act)s",
)
_V_HIT = (
    "%(who)s 摸到 %(card)s —— 现在是 %(hand)s。还要不要？%(act)s",
    "又给 %(who)s 发了一张 %(card)s：%(hand)s。继续还是收手？%(act)s",
    "%(card)s 到手，%(who)s 现在 %(hand)s。轮到 %(who)s 定：%(act)s",
)
_V_BUST = (
    "%(who)s 摸到 %(card)s —— %(hand)s，爆了。庄家不用补牌，%(who)s 这局输。\n%(tail)s",
    "这张 %(card)s 要命：%(who)s 变成 %(hand)s，爆。本局到此为止，%(who)s 输。\n%(tail)s",
    "%(who)s 硬要，结果 %(card)s 一来就 %(hand)s —— 爆牌即止，庄家一张都不用翻。\n%(tail)s",
)
_V_STAND = (
    "%(who)s 停牌，手牌 %(hand)s。庄家摊开：%(dealer)s —— %(res)s\n%(tail)s",
    "%(who)s 不要了，停在 %(hand)s。庄家翻暗牌：%(dealer)s。%(res)s\n%(tail)s",
    "%(who)s 收手：%(hand)s。庄家那边 %(dealer)s，%(res)s\n%(tail)s",
)
_V_BJ_PLAYER = (
    "黑杰克！%(who)s 开局就是 %(hand)s，庄家只有 %(dealer)s —— 直接拿下这局。\n%(tail)s",
    "%(who)s 两张就 %(hand)s，黑杰克，庄家 %(dealer)s 追不上。\n%(tail)s",
    "开局两张就是 %(hand)s —— %(who)s 这手黑杰克，庄家的 %(dealer)s 追不上。\n%(tail)s",
)
_V_BJ_DEALER = (
    "庄家第一手就是黑杰克（%(dealer)s）。%(who)s 的 %(hand)s 没得打，这局直接输。\n%(tail)s",
    "庄家亮出黑杰克 %(dealer)s —— 按规矩 %(who)s 不能再要牌了，%(hand)s 输在这。\n%(tail)s",
    "%(who)s 还没出手，庄家第一手就是黑杰克 %(dealer)s，这局直接算输。\n%(tail)s",
)
_V_BJ_BOTH = (
    "两边都是黑杰克：%(who)s %(hand)s，庄家 %(dealer)s —— 平局，谁也没赚。\n%(tail)s",
    "难得：%(who)s 和庄家一人一个黑杰克（%(hand)s 对 %(dealer)s），这局算平。\n%(tail)s",
    "两边都黑杰克：%(who)s %(hand)s，庄家 %(dealer)s，谁也不赔谁。\n%(tail)s",
)
_V_TIMEOUT = (
    "%(who)s 这局晾了十分钟没动静，我替他停牌收尾了：手牌 %(hand)s，庄家 %(dealer)s —— %(res)s\n%(tail)s",
    "十分钟没人出牌，作自动停牌处理 —— %(who)s %(hand)s，庄家 %(dealer)s。%(res)s\n%(tail)s",
    "%(who)s 挂机了十分钟，这局我替他按下停牌：%(hand)s 对 %(dealer)s。%(res)s\n%(tail)s",
)
_V_WAIT = (
    "%(who)s，现在轮到 %(turn)s，别抢人家的牌。牌桌：%(hand)s，庄家明牌 %(up)s。%(act)s",
    "%(who)s 稍等，这局是 %(turn)s 在打：%(hand)s，庄家 %(up)s 亮着。%(act)s",
    "急什么，现在是 %(turn)s 的局（%(hand)s，庄家明牌 %(up)s），%(who)s 先围观。%(act)s",
)
_V_OVER = (
    "%(who)s，这局已经结束了（%(res)s），不能再来一张。想重开就说 @我 来局21点。",
    "牌都收了 —— %(who)s，上一局 %(res)s。想再来一局：@我 来局21点。",
    "%(who)s，这局翻篇了（%(res)s）。@我 来局21点 可以立刻开新的。",
)
_V_OVER_BUST = (
    "%(who)s，你已经爆了，这局结束了。想重开就说 @我 来局21点。",
    "别要了 —— %(who)s 那手牌早就爆了。@我 来局21点 可以再来一把。",
    "%(who)s 那手牌早就爆了，这局翻篇。想重开：@我 来局21点。",
)
_V_NOGAME = (
    "%(who)s，现在没有进行中的牌局。想玩就说「@我 来局21点」。",
    "这里没有牌桌在等人 —— %(who)s 想开一局就说「@我 来局21点」。",
    "%(who)s 来得正好，牌桌是空的。要玩就「@我 来局21点」。",
)
_V_BUSY = (
    "%(who)s，这局还没打完 —— %(turn)s 手牌 %(hand)s，庄家明牌 %(up)s。等这局结束再开。",
    "一次只能开一桌：%(turn)s 还在打（%(hand)s，庄家 %(up)s），%(who)s 先排队。",
    "%(who)s 稍等，%(turn)s 这局还没收（%(hand)s 对 %(up)s），每群同时只开一局。",
)
_V_LIMIT = (
    "%(who)s 这局已经要了 %(n)s 张牌，牌堆说不能再要了。手牌 %(hand)s，庄家明牌 %(up)s。%(act)s",
    "打住了 —— %(who)s 这局要牌已经 %(n)s 次（上限）。现在 %(hand)s，庄家 %(up)s。%(act)s",
    "%(who)s 别贪，这局要牌次数到 %(n)s 就封顶了：%(hand)s，庄家 %(up)s。%(act)s",
)
_V_ACT_HELP = (
    "%(who)s，你要牌还是停牌？牌桌上只认 %(act)s 这两种说法，别的我怕看错牌。",
    "%(who)s 这一手我拿不准 —— 你要牌还是停牌？只说 %(act)s 就行，我不替你定。",
    "这句我不敢当动作认（看错一步牌就废了）：%(who)s 你要牌还是停牌？说 %(act)s。",
)
_V_DAILY = (
    "%(who)s 今天已经开满 %(n)s 局了，明天再来。",
    "今天第 %(n)s 局了 —— %(who)s 的额度用完，明天请早。",
    "%(who)s 今天 %(n)s 局的份额已经花光，牌桌明天再摆。",
)
_V_COOLDOWN = (
    "%(who)s 刚开过一局，等 %(sec)s 秒再来。",
    "别急，%(who)s 上一局才开没多久，%(sec)s 秒后再来。",
    "%(who)s 的冷却还剩 %(sec)s 秒（刚开过），等一会儿再开。",
)
_V_STATS = (
    "%(who)s 本周：%(w)s 胜 %(l)s 负 %(p)s 平，当前连胜 %(streak)s（本周最长 %(best)s）。",
    "%(who)s 这周打了胜 %(w)s / 负 %(l)s / 平 %(p)s，现在 %(streak)s 连胜，最长 %(best)s 连。",
    "本周战绩（%(who)s）：%(w)s 胜 %(l)s 负 %(p)s 平；连胜 %(streak)s，最佳 %(best)s。",
)
_V_STATS_EMPTY = (
    "%(who)s 这周还没打完一局呢。先去「@我 来局21点」开一把。",
    "%(who)s 本周战绩是空的 —— 一局都还没结算，开一局就有了。",
    "本周 %(who)s 一场都还没打完，@我 来局21点 开张吧。",
)
_V_LAST_NONE = (
    "还没有打完的牌局记录，先开一局吧。",
    "上一局？这周都没结算过，牌桌还没热。",
    "还没有能对质的牌局 —— 打完一局再来问我「看上一局」。",
)
_V_LAST = (
    "上一局：%(p)s %(seat)s，庄家 %(dealer)s —— %(res)s。发牌顺序：%(seq)s",
    "上一把对质：%(p)s 拿 %(seat)s，庄家 %(dealer)s。%(res)s。发出的牌依次是：%(seq)s",
    "刚结束那局：%(p)s %(seat)s 对庄家 %(dealer)s。%(res)s 发牌顺序：%(seq)s",
)
_V_RES = {
    "win": ("%(who)s 赢了这局。", "%(who)s 把庄家比下去了。", "这局归 %(who)s。"),
    "lose": ("庄家赢了，%(who)s 这局没了。", "差一点，%(who)s 输了。", "这局庄家收，%(who)s 再来。"),
    "push": ("平局，谁也没赢。", "打平了，退回原样。", "一样大，这局算平。"),
    "bust": ("%(who)s 爆了。", "%(who)s 爆牌出局。", "%(who)s 这手牌过了 21 点。"),
}


def result_text(who, result, rng=None) -> str:
    return fill(rng, _V_RES.get(result) or _V_RES["push"], who=who)


def start_text(who, seat, up, rng=None) -> str:
    return fill(rng, _V_DEAL, who=who, hand=hand_label(seat), up=card_glyph(up), act=ACT)


def hit_text(who, card, seat, rng=None) -> str:
    return fill(rng, _V_HIT, who=who, card=card_glyph(card), hand=hand_label(seat), act=ACT)


def bust_text(who, card, seat, rng=None) -> str:
    return fill(rng, _V_BUST, who=who, card=card_glyph(card), hand=hand_label(seat), tail=TAIL_OVER)


def stand_text(who, seat, dealer, result, rng=None) -> str:
    return fill(rng, _V_STAND, who=who, hand=hand_label(seat), dealer=hand_label(dealer),
                res=result_text(who, result, rng), tail=TAIL_OVER)


def timeout_text(who, seat, dealer, result, rng=None) -> str:
    return fill(rng, _V_TIMEOUT, who=who, hand=hand_label(seat), dealer=hand_label(dealer),
                res=result_text(who, result, rng), tail=TAIL_OVER)


def bj_text(who, seat, dealer, p_bj, d_bj, rng=None) -> str:
    v = _V_BJ_BOTH if (p_bj and d_bj) else (_V_BJ_PLAYER if p_bj else _V_BJ_DEALER)
    return fill(rng, v, who=who, hand=hand_label(seat), dealer=hand_label(dealer), tail=TAIL_OVER)


def wait_text(who, turn, seat, up, rng=None) -> str:
    return fill(rng, _V_WAIT, who=who, turn=turn, hand=hand_label(seat), up=card_glyph(up), act=ACT)


def over_text(who, result, rng=None) -> str:
    if str(result) == "bust":
        return fill(rng, _V_OVER_BUST, who=who)
    return fill(rng, _V_OVER, who=who, res=result_text(who, result or "push", rng))


def no_game_text(who, rng=None) -> str:
    return fill(rng, _V_NOGAME, who=who)


def busy_text(who, turn, seat, up, rng=None) -> str:
    return fill(rng, _V_BUSY, who=who, turn=turn, hand=hand_label(seat), up=card_glyph(up), act=ACT)


def limit_text(who, n, seat, up, rng=None) -> str:
    return fill(rng, _V_LIMIT, who=who, n=n, hand=hand_label(seat), up=card_glyph(up), act=ACT)


def act_help_text(who, rng=None) -> str:
    """局中"像动作但没认出来" -> 回一句人话（**绝不返回 None 落回 AI 编牌**）。"""
    return fill(rng, _V_ACT_HELP, who=who, act=ACT)


def daily_text(who, n, rng=None) -> str:
    return fill(rng, _V_DAILY, who=who, n=n)


def cooldown_text(who, seconds, rng=None) -> str:
    return fill(rng, _V_COOLDOWN, who=who, sec=int(max(1, round(float(seconds)))))


def stats_text(who, rec, rng=None) -> str:
    if not rec or not any(int(rec.get(k) or 0) for k in ("w", "l", "p")):
        return fill(rng, _V_STATS_EMPTY, who=who)
    return fill(rng, _V_STATS, who=who, w=int(rec.get("w") or 0), l=int(rec.get("l") or 0),
                p=int(rec.get("p") or 0), streak=int(rec.get("streak") or 0),
                best=int(rec.get("best") or 0))


def last_text(entry, rng=None) -> str:
    """`看上一局` —— 用 hist 里的**单行摘要**对质（含暗牌与发牌顺序）。"""
    e = entry if isinstance(entry, dict) else {}
    deck = [c for c in str(e.get("d") or "").split(" ") if c]
    pos = int(e.get("pos") or 0)
    dealt = deck[:pos] if 0 < pos <= len(deck) else deck
    seq = " ".join(card_glyph(c) for c in dealt) or "（没发牌）"
    return fill(rng, _V_LAST, p=e.get("p") or "?", seat=hand_label(e.get("seat")),
                dealer=hand_label(e.get("dealer")), res=result_text(e.get("p") or "?", e.get("r"), rng),
                seq=seq)


def last_none_text(rng=None) -> str:
    return fill(rng, _V_LAST_NONE)


# ================================================================ v2：只读建议（交给 AI 说）

_RULE_BRIEF = (
    "A 先算 1，再在不超 21 的前提下尽可能按 11 算（每张 A 最多一次，所以 A+A+A 是 13）；"
    "J/Q/K 和 10 都算 10 点；"
    "庄家 16 点及以下必须补牌、17 点就停（软 17 也停）；"
    "爆牌直接输，不给庄家补牌；开局恰好两张 A+10 是黑杰克；双方一样大算平局。"
    "（讲这些的时候**只回一句话，不要分段**。）"
)


def advice_hint(who, view, question) -> str:
    """v2 的**只读建议**说明（Reply(hint=...)）。

    ⚠️ 硬写、不许省（红队要求）：看不到暗牌 / 禁止给暗牌点数花色（被问就直说看不到）/
       不许发表情、跑题、写长期记忆 / **永远不替玩家自动要牌或停牌**。
    """
    who = str(who or "这位群友")
    out = [
        "【21点·只读建议】你现在是小助手，在群里回答跟 21点牌局有关的问题。",
        "硬性要求（不许违反）：",
        "1. 你**看不到庄家的暗牌**：不许猜、不许编暗牌的点数或花色；被问到就直接说你看不到。",
        "2. **只出主意，永远不要替玩家要牌或停牌**，也不许说「我已经替你抽了/停了」这类话。",
        "3. 不许发表情包、不许跑题、不许提长期记忆或内部设定这类东西。",
        "4. **只回一句话，不要分段**（群里默认 1-2 句，牌局相关的一句说完）；别写成规则说明书，也别报一堆数字。",
        "5. 牌局变化**只由系统播报**：你不许宣布补牌 / 翻底牌 / 谁赢谁输，也不许写「算你要牌」「算你停牌」"
           "「我替你收了」——桌上没发生的事一个字都不许编。",
    ]
    if isinstance(view, dict) and view.get("seat"):
        out.append("牌桌上看得到的信息：%s 的手牌 %s；庄家明牌 %s；当前轮到 %s。" % (
            view.get("player") or who, hand_label(view.get("seat")),
            card_glyph(view.get("up")) if view.get("up") else "（没有明牌）",
            view.get("turn") or "?",))
    else:
        out.append("现在没有进行中的牌局：如果问的是规则，照下面这套说，**别自己发明规则**。")
    out.append("规则要点（照这个说）：" + _RULE_BRIEF)
    q = str(question or "").strip()
    if q:
        out.append("他/她问的是：%s" % q[:120])
    return "\n".join(out)


def stats_hint(who, week_rec, total_rec) -> str:
    """战绩**问句**的说明（Reply(hint=...)）：数字**全部由调用方从 kv 取好**写进来，
    AI 只负责换成人设口吻说。

    ⚠️ 为什么不让 AI 自己算：token 一飘它就会编出「我赢了三把」而库里有 5 局 ——
       所以每个数字都在这里写死，并明说「照这些数字说，别加戏」。
    """
    who = str(who or "这位群友")
    wk = week_rec if isinstance(week_rec, dict) else {}
    tot = total_rec if isinstance(total_rec, dict) else {}
    return "\n".join([
        "【21点·战绩播报】你现在是小助手，群里有人问 21点战绩 —— 用你的人设口吻回一句"
        "（一两句话，别念表格）。",
        "硬性要求（不许违反）：",
        "1. **只许照下面这些数字说，别加戏**：一个都不许改、不许四舍五入、不许自己加减、不许编；",
        "2. 他问哪项就说哪项（问总共就说累计，问这周就说本周），别把整张表念一遍；",
        "3. 数字全是 0 就直说还没打完一局，别装作有战绩；",
        "4. **只回一句话，不要分段**（战绩一句带过，别开段、别当表格念）；不许发表情包、不许跑题、不许提长期记忆或内部设定。",
        "真实数字（累计，来自记录）：一共 %d 局，胜 %d / 负 %d / 平 %d，历史最长连胜 %d。" % (
            int(tot.get("g") or 0), int(tot.get("w") or 0), int(tot.get("l") or 0),
            int(tot.get("p") or 0), int(tot.get("best") or 0)),
        "真实数字（本周，来自记录）：胜 %d / 负 %d / 平 %d，当前连胜 %d（本周最长 %d）。" % (
            int(wk.get("w") or 0), int(wk.get("l") or 0), int(wk.get("p") or 0),
            int(wk.get("streak") or 0), int(wk.get("best") or 0)),
    ])


# ================================================================ 解析（纯函数）

_PLACEHOLDERS = (
    "（对方只 @ 了你，没说话）",          # bot.py:1566
    "（对方发了一张图，想让你看看）",      # bot.py:1544
    "（对方引用了我发的内容，但没打字）",  # bot.py:1538
)
_QUOTE_INLINE = re.compile(r"【引用[^】\n]{0,320}】")
_MENTION = re.compile(r"^(?:@[^\s]+[\s\u2005,，:：]*)+")
_TIME = re.compile(r"开黑|下班|打到|半|前|后")
_QUESTION = re.compile(r"吗|？|\?|该|还是|要不要|咋玩|怎么玩|怎么算|玩法|规则|能不能|可以吗|行不行|"
                       r"什么意思|是什么|什么是|教我|是啥|啥意思")
_RULES_Q = re.compile(r"怎么玩|咋玩|玩法|怎么算|怎么打|怎么开|规则|是什么|什么意思|教我|能不能教|会不会玩|是啥")
_STRONG = re.compile(r"21|二十一点|要牌|停牌|爆牌|黑杰克|blackjack|庄家|点数|牌局|发牌|牌面|bj", re.I)
_T21 = re.compile(r"21|二十一点|廿一点")
_OPEN = re.compile(
    r"(?:来|开|玩|整|搞|撸)(?:一|两|1|2)?(?:把|局|盘|次|轮)"                      # 来局 / 开一把 / 玩两盘
    r"|(?:玩|来|整|搞)\s*(?:一|两|1|2)?\s*(?:把|局|盘|次|轮)?\s*(?:21|二十一点|廿一点)"   # 玩21点 / 来一局21
    r"|(?:我要|我想要|想玩|要玩|来玩|想|要)\s*(?:一|两)?\s*(?:把|局|盘|次)?\s*(?:21|二十一点|廿一点)"

    #   ⚠️ 这几条**必须与「21」同现**才算开局（"再来一局王者" 不能认）；
    #      词本身无歧义的（黑杰克/二十一点/blackjack）走下面的 _BARE_OPEN，不必带 21。
    r"|再(?:来|开|玩|整|搞|续)\s*(?:一|两|1|2)?\s*(?:把|局|盘|次|轮)"            # 再来一局 / 再开一局
    r"|下一(?:把|局|盘|轮)"                                                     # 下一把 / 下一局
    r"|继续|接着来|接着玩|接一局"                                               # 继续 / 接着来
    r"|开局"                                                                   # 开局21点
)
# ---- 无歧义开局词：**词本身**只可能指 21点 -> 不必与「21」同现（红线不变）----
#   ⚠️ 故意**不收** "21点"（群里"21点"多半指时间）和 "bj"（两字母太泛，可能是北京）——
#      这两种仍然必须带开局词（_OPEN）或交给 AI 兜底（BJ_MARK）。
_BARE_FILL = (r"(?:来|开|玩|整|搞|撸|想|要|我|咱|再|继续|接着|下一|一|两|1|2|个|把|局|盘|次|轮|"
              r"呗|吧|呀|啊|哦|噢|嘛|了|啦|滴|吗|呢|么|~|～|！|!|。|\.|，|,|\s)*")
_BARE_OPEN = re.compile(
    r"^" + _BARE_FILL + r"(?:黑杰克|blackjack|二十一点|廿一点)" + _BARE_FILL + r"$", re.I)
_TAIL = r"(?:吧|呀|啊|哦|噢|呗|嘛|了|啦|呐|~|～|！|!|。|\.|，|,)*"
_PRE = r"^(?:帮我|给我|请|麻烦|我|再|来|继续)*"
_HIT = re.compile(_PRE + r"\s*(?:要牌|要一张|再来一张|再要一张|给我一张|发一张|抽一张|再抽一张|"
                          r"继续要牌|抽牌|发牌|hit|h)" + _TAIL + r"$", re.I)
_STAND = re.compile(_PRE + r"\s*(?:停牌|不要了|不抽了|不来了|过了|够了|收手|停手|就这样|stand|停)"
                    + _TAIL + r"$", re.I)
# ---- 局中放宽的动作判定（2026-10-02 对抗验证：局中动作带多余字 = 完全没反应）----
# 为什么另起一套：parse() **必须整串锚定**（局外一个字都不能多认、不能抢话），
# 可牌局活跃时"要牌，最后一张" / "我先要牌" 这种明明在打牌的话不能当没看见。
_ACT_Q = re.compile(r"吗|？|\?|该|还是|要不要|怎么|如何|能不能|可以吗|行不行")
_ACT_KW_HIT = r"要牌|要一张|再来一张|再要一张|给我一张|发一张|抽一张|再抽一张|继续要牌|抽牌|发牌|hit"
_ACT_KW_STAND = r"停牌|不要了|不抽了|不来了|过了|够了|收手|停手|收|就这样|stand|停"
_ACT_FILL = r"我|先|再|就|那|这|来|继续|想|要|帮我|给我|请|麻烦|然后|接着|快点|赶紧|马上|现在|直接|一下"
_ACT_SUFFIX = (r"最后一张|最后一把|这一张|这张|下一张|后面交给你|交给你|就行了|就行|算了|谢谢|拜托|"
               r"一下|一次|先|吧|呀|啊|哦|呗|嘛|啦|呐|了|滴|哇")
_ACT_PUNCT = r"[\s，,。.!！~～、;；:：]"
_ACT_LOOSE_HIT = re.compile(
    r"^(?:" + _ACT_FILL + r"|" + _ACT_PUNCT + r")*(?:" + _ACT_KW_HIT + r")"
    r"(?:" + _ACT_SUFFIX + r"|" + _ACT_PUNCT + r")*$", re.I)
_ACT_LOOSE_STAND = re.compile(
    r"^(?:" + _ACT_FILL + r"|" + _ACT_PUNCT + r")*(?:" + _ACT_KW_STAND + r")"
    r"(?:" + _ACT_SUFFIX + r"|" + _ACT_PUNCT + r")*$", re.I)
_LOOK_HEAD = re.compile(r"^(?:" + _ACT_FILL + r"|" + _ACT_PUNCT + r")+")
_LOOK_TAIL = re.compile(r"(?:" + _ACT_SUFFIX + r"|" + _ACT_PUNCT + r")+$")


# ---- 🔴 动作词**唯一一处**白名单（2026-10-02）：放宽前后缀的前提必须"真的含动作词" ----
#   用户点名的那几个：要牌 / 再来一张 / 给我一张 / 发牌 / 停牌 / 不要了 / 过了 / 够了 / 收。
#   ⚠️ "收"单独一个字也算停牌（群里就是这么说的）；"收快递"这类整串不算 —— act_kind 要求整串只剩
#   前缀 + 动作词 + 后缀（_ACT_LOOSE_* 是锚定的）。
_ACT_WORDS = (r"要牌|要一张|再来一张|再要一张|给我一张|发一张|抽一张|再抽一张|继续要牌|抽牌|发牌|"
              r"停牌|不要了|不抽了|不来了|过了|够了|收手|停手|就这样|收|stand|hit")
_ACT_WORD_RE = re.compile(_ACT_WORDS, re.I)  # probe


def has_action_word(text) -> bool:

    return bool(_ACT_WORD_RE.search(clean(text)))


def act_kind(text) -> str:

    s = clean(text)
    if not s or len(s) > 30 or _ACT_Q.search(s):
        return ""
    if not has_action_word(s):                                  # ② 没动作词 -> 免谈
        return ""
    if _ACT_LOOSE_HIT.match(s):
        return "hit"
    if _ACT_LOOSE_STAND.match(s):
        return "stand"
    return ""


def looks_like_action(text) -> str:
    """局中兜底：这句**像**在要牌/停牌，但词表没认出来吗？（只决定要不要提示一句）

    返回 "" / "要" / "停"。认「要牌 / 停牌 / 要一张 …」字样，或**去掉前后缀后**只剩一个「要/停」。
    ⚠️ 问句一律 ""（红线：问句只给建议、绝不动牌）；
    ⚠️ 普通闲聊不认（"我要去吃饭了" / "重要的事" / "会开完了" -> ""），
       活跃局里见到"要/停"就抢话会把闲聊全吃掉。
    """
    s = clean(text)
    if not s or len(s) > 30 or _ACT_Q.search(s):
        return ""
    if re.search(r"要牌|要一张|再来一张|再要一张|给我一张|发一张|抽一张|抽牌|发牌", s, re.I):
        return "要"
    if re.search(r"停牌|不要了|不抽了|不来了|收手|停手|stand", s, re.I):
        return "停"
    # "我要" / "要" / "我先要" 这种**整串就是前后缀**的也要认出来（去头或去尾两种都试）
    for core in (_LOOK_TAIL.sub("", s), _LOOK_HEAD.sub("", s)):
        if 0 < len(core) <= 6 and core[-1] in "要停":
            return "要" if "要" in core else "停"
    return ""


# ---- 局中「拿不准」/「牌局问句」分流（2026-10-02）-------------------------

#   然后 AI 自己演了一整局（"行，算你停牌！庄家翻开底牌 ♦6…成员丙 17 点躺赢"），
#   而桌上一个字都没变（库里那局是十分钟后超时才收的）。所以局中本局玩家的话要有明确去处：
#     · 明确动作词 -> act_kind -> 真动牌（代码，0 token）
#     · 牌局问句   -> game_question -> Reply(hint=) 交给 AI 出主意（hint 里写死红线）
#     · 拿不准     -> ask_needed    -> 回一句问话（「你要牌还是停牌？」），绝不替玩家决定
#   剩下的（跟牌局无关的闲聊）才落回 AI。
_TABLE_CUE = re.compile(r"牌|庄家|点数|手牌|底牌|明牌|暗牌|爆|输|赢|赌|手气")
_ADVICE_CUE = re.compile(r"牌|庄家|点数|手牌|底牌|明牌|暗牌|爆|黑杰克|21点|二十一点"
                         r"|该不该|要还是不要|还要不要|要不要再|怎么打|怎么出")


def ask_needed(text) -> bool:
    """局中**拿不准**：像动作（"我要"）或者提到牌桌/输赢（"那我输了怪你"），但不是明确动作吗？

    True = 该回一句「你要牌还是停牌？」，**绝不替玩家决定**。
    ⚠️ 问句一律 False（问句走 game_question / parse 的 advice 路，别拿问话去憨问句）。
    ⚠️ 跟牌局无关的闲聊一律 False（"我要去吃饭了" / "重要的事情说三遍" / "今天天气不错"
       —— 活跃局里不能见字就抢话，回归 B20c 盯着）。
    """
    s = clean(text)
    if not s or len(s) > 30 or _ACT_Q.search(s):
        return False
    if looks_like_action(s):
        return True
    return bool(_TABLE_CUE.search(s))


def game_question(text) -> bool:
    """局中**牌局问句**（"要还是不要？" / "这手牌我该怎么打" / "我该要牌吗"）
    -> 该走 Reply(hint=) 让 AI 出主意（牌桌信息与红线全在 hint 里）。

    ⚠️ 明确动作词在场的问句一律 False ——「要牌还是停牌」是既有的 advice 路（parse 处理，
       回归 B19d 盯着 ongoing 必须返回 None），别抢。
    """
    s = clean(text)
    if not s or len(s) > 40 or has_action_word(s):
        return False
    if not _QUESTION.search(s):
        return False
    return bool(_ADVICE_CUE.search(s))

_STATS = re.compile(r"^(?:我的|我|本群)?(?:本周|这周|这个?星期)?(?:战绩|战报|胜率|成绩)"
                    r"(?:怎么样|如何|呢|是多少|多少)?[？?！!。\.]*$")
_LAST = re.compile(r"^(?:看|看看|查|回顾|说)?\s*(?:上一局|上局|上一把|上把|刚才那局|刚才那把|复盘)"
                   r"(?:的?(?:牌|记录|结果|复盘))?[？?！!。\.]*$")
# ---- 战绩**问句**（2026-10-02 加）：自然说法走 Reply(hint=) 让 AI 用人设口吻说 ----
#   ⚠️ 只认"问句形状"（赢了几把 / 胜率多少 / 打了几局 / 我的记录），**不抢**下面是 _STATS 的
#      那几个命令词（战绩 / 战报 / 成绩 / 胜率）—— 那两个是代码直发的模板，0 token。
_ASK = re.compile(
    r"^(?:(?:帮我|给我|说说|讲讲|我想知道|我想看看|我想|看看|看|查查|查|问一下|问|来)\s*)?"
    r"(?:(?:我|咱|咱们|本人)\s*(?:一共|总共|累计|历史|总的?)?\s*的?\s*)?"
    r"(?:(?:一共|总共|累计|历史|总的?)\s*)?"
    r"(?:(?:赢|输|打|玩|开)(?:了|过)?(?:几|多少)(?:把|局|次|盘|轮)"          # 我赢了几把 / 打了几局
    r"|胜率(?:是多少|多少|怎么样|如何|呢|咋样|怎样)"                         # 我胜率多少
    r"|(?:总|累计|历史的?)?记录(?:是多少|有多少|怎么样|如何|呢)?"              # 我的记录
    r"|(?:总|历史|累计)(?:战绩|胜负|胜场|败场|局数|盘数)"                     # 我的总战绩
    r")[？?！!。\.~～、，,\s]*$")


def clean(text) -> str:
    """剥前缀：`【引用 …】` 行 / 三个占位串 / **连续前导 @某人** / 首尾空白。"""
    s = str(text or "")
    lines = s.split("\n")
    if lines and lines[0].lstrip().startswith("【引用"):
        lines = lines[1:]                        # 引用前缀**整行**剥掉（引文里可能有】）
    s = "\n".join(lines)
    s = _QUOTE_INLINE.sub(" ", s)                 # 同一行内联的【引用 …】
    for ph in _PLACEHOLDERS:
        s = s.replace(ph, " ")
    s = _MENTION.sub("", s.strip())               # 连续前导 @某人（多个）
    s = re.sub(r"[\s\u2005]+", " ", s).strip()
    return s


def parse(text):
    """返回 {"kind": ..., "raw": ...} 或 None。

    kind ∈ {start, hit, stand, advice, stats, stats_ask, last}；顺序见模块 docstring（别乱动）。
    """
    s = clean(text)
    if not s or len(s) > 60:
        return None
    if _ASK.match(s):                             # 战绩问句 -> 交给 AI 说（数字由 hint 带过去）
        return {"kind": "stats_ask", "raw": s}
    if _STATS.match(s):                           # 战绩：仅本人可查（说话人由 host 传）
        return {"kind": "stats", "raw": s}
    if _LAST.match(s):
        return {"kind": "last", "raw": s}
    if _TIME.search(s):                           # ② 时间语境 -> 静默
        return None
    asked = bool(_QUESTION.search(s)) and bool(_STRONG.search(s))
    if asked and _RULES_Q.search(s):               # ③a **明确问规则** -> 留给 AI 讲规则
        return {"kind": "advice", "raw": s}
    if len(s) <= 40 and ((_T21.search(s) and _OPEN.search(s)) or _BARE_OPEN.match(s)):
        return {"kind": "start", "raw": s}         # ④ 开局词与「21」同现 / 无歧义词 -> 开局（**问句也算**）
    if asked:                                      # ③b 其他牌局问句 -> 只读建议，绝不当动作
        return {"kind": "advice", "raw": s}
    if _HIT.match(s):                             # ⑤ 动作白名单整串锚定
        return {"kind": "hit", "raw": s}
    if _STAND.match(s):
        return {"kind": "stand", "raw": s}
    return None                                   # ⑥ 落回 AI
