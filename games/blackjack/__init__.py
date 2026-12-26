# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import time
from typing import Any, Optional

from games.contract import Reply
from games.blackjack import commands

# ================================================================ 参数（默认值，改这里就够）
DAILY_GAMES = 0              # 每人每天局数上限：**0 / 负数 = 不限**（2026-10-04 用户要求默认不限）
#   🔴 可配置：config.yaml -> features.blackjack.daily_games（解析见 daily_games_of）；
#      ⚠️ 这里的常量是**读不到配置时的兜底**，也必须是"不限" —— 别只改 config.yaml。
DAILY_GAMES_CFG = ("blackjack", "daily_games")
OPEN_CD_PERSON = 30.0        # 同一人开局冷却 30s
OPEN_CD_GROUP = 10.0         # 同群连开 10s
TIMEOUT = 600.0              # 局中 600s 无动作 -> **自动停牌并结算**（不是作废）
HIT_LIMIT = 8                # 每人每局要牌上限 8 次
HIST_KEEP = 20               # 历史保留 20 局
ADVICE_PER_GAME = 3          # v2 出主意 3 次/人/局
ADVICE_PER_DAY_GROUP = 30    # v2 出主意 30 次/群/天
OVER_TTL = 300.0             # 结束后的状态再留 300s（够回"这局结束了"），之后当没牌局

K_G = "bj:g:%s"
K_D = "bj:d:%s"
K_H = "bj:hist:%s"
K_W = "bj:w:%s"


def daily_games_of(cfg: Any) -> int:
    """每人每天局数上限：**0 / 负数 = 不限**。

    配置位置：config.yaml -> features.blackjack.daily_games。
    ctx.cfg 就是 features 那一段（features/host.py::run 与 bot.py::_features_ctx 两处都这么传），
    这里顺手也认"整份 CFG"（有 features 子段就往下走一层），两种传法都不会读漏。

    ⚠️ 读不到 / 结构不对 / 坏值 -> **DAILY_GAMES（默认 0 = 不限）**：fail-open，跟接缝别处一致；
       而且"不限"本来就是要的默认值，坏配置不该把功能锁死。想设限就写 5 这种正整数。
    """
    cur: Any = cfg
    if isinstance(cur, dict) and isinstance(cur.get("features"), dict):
        cur = cur.get("features")                              # 容忍传整份 CFG
    for k in DAILY_GAMES_CFG:
        if not isinstance(cur, dict) or k not in cur:
            return DAILY_GAMES
        cur = cur[k]
    try:
        return int(cur)
    except (TypeError, ValueError):
        return DAILY_GAMES


# ================================================================ kv 适配（同步，绝不 await）

class _JSONKV:
    """把 kv 包一层 JSON —— **状态一律以 JSON 字符串落盘**（重启/重放不变）。

    同时容忍两种接缝实现：字符串 kv（store.kv_get/kv_set）与已经是 JSON 感知的 kv，
    两种都能原样往返（见 tests/test_features_blackjack.py 的 JSON 往返用例）。
    """

    def __init__(self, raw: Any) -> None:
        self._raw = raw

    def get(self, key, default=None):
        v = self._raw.get(key, default)
        if isinstance(v, str):
            if v == "" or v == "None":                         # empty / degraded "None" -> treat as missing
                return default
            try:
                return json.loads(v)
            except Exception:                                  # noqa: BLE001
                return default
        return default if v is None else v

    def set(self, key, value) -> None:
        self._raw.set(key, json.dumps(value, ensure_ascii=False))


class _StoreKV:
    """兜底：ctx.kv 还没落地时直接用 store.kv_get / kv_set（同样是字符串 kv）。

    ⚠️ **绝不把 None 当默认值传给 store.kv_get** —— 它内部是 str(default)（store.py:1767），
       None 会被写成**字符串 "None"** 返回给调用方；非字符串默认值在这里统一折成 ""（= 没有这个键）。
    """

    def __init__(self, store: Any) -> None:
        self._s = store

    def get(self, key, default=None):
        return self._s.kv_get(key, default if isinstance(default, str) else "")

    def set(self, key, value) -> None:
        self._s.kv_set(key, value)


class _MemKV:
    """最后的兜底：连 store 都没有时用内存字典（单测/灰度），生产永远走 ctx.kv。

    ⚠️ _d 必须是**实例级**的：曾经写成类级共享的 _d: dict = {} —— 那是**一个进程一张表**，
       所有群共用（跨群串味），而且永远清不掉。
    """

    __slots__ = ("_d",)

    def __init__(self) -> None:
        self._d: dict = {}

    def get(self, key, default=None):
        return self._d.get(key, default)

    def set(self, key, value) -> None:
        self._d[key] = value


_MEM_KV: dict = {}       # gid -> _MemKV：降级路径**按群各一份**（跨群不串味，同群还能接着打）


def _kv_of(ctx: Any) -> _JSONKV:
    raw = getattr(ctx, "kv", None)
    if raw is None:
        st = getattr(ctx, "store", None)
        if st is not None and hasattr(st, "kv_get"):
            raw = _StoreKV(st)
        else:                                              # 连 store 都没有（单测/灰度）
            gid = str(getattr(ctx, "gid", "") or "")
            raw = _MEM_KV.get(gid)
            if raw is None:
                raw = _MEM_KV[gid] = _MemKV()
    return raw if isinstance(raw, _JSONKV) else _JSONKV(raw)


def _commit(kv, key, data, expect_seq) -> bool:
    """写回前比对 seq：**变了就丢弃本次**（幂等；绝不二次结算）。expect_seq=None = 不比对。"""
    if expect_seq is not None:
        cur = kv.get(key, None)
        cur = cur if isinstance(cur, dict) else {}
        if int(cur.get("seq") or 0) != int(expect_seq):
            return False
    kv.set(key, data)
    return True


def _week_bump(kv, gid, who, result, now) -> None:
    """本周战绩（B 积分）：胜/负/平 + 当前连胜 + 本周最长连胜。平局不动连胜。

    **累计战绩（2026-10-02 加）**放在同一个键的 "t" 里 —— 总轮次/总胜/总败/历史最长连胜：
      · 仍然是**每群 4 个 kv 键**（kv 没有删除接口，绝不按人铺键）；
      · 跨周滚动时 "t" **原样带走**（它记的是从头到现在，不跟本周一起清零）。
    """
    wk = commands.week_str(now)
    w = _as_dict(kv.get(K_W % gid, None))
    if str(w.get("week") or "") != wk:
        w = {"week": wk, "n": {}, "t": dict(w.get("t") or {})}   # 跨周：只清本周，累计带走
    n = dict(w.get("n") or {})
    t = dict(w.get("t") or {})
    rec = dict(n.get(who) or {})
    tot = dict(t.get(who) or {})
    tot["g"] = int(tot.get("g") or 0) + 1                        # 总轮次（每结算一局 +1）
    if result == "win":
        rec["w"] = int(rec.get("w") or 0) + 1
        rec["streak"] = int(rec.get("streak") or 0) + 1
        rec["best"] = max(int(rec.get("best") or 0), rec["streak"])
        tot["w"] = int(tot.get("w") or 0) + 1
        tot["streak"] = int(tot.get("streak") or 0) + 1
        tot["best"] = max(int(tot.get("best") or 0), tot["streak"])   # 历史最长连胜
    elif result in ("lose", "bust"):
        rec["l"] = int(rec.get("l") or 0) + 1
        rec["streak"] = 0
        tot["l"] = int(tot.get("l") or 0) + 1
        tot["streak"] = 0
    else:
        rec["p"] = int(rec.get("p") or 0) + 1
        tot["p"] = int(tot.get("p") or 0) + 1
    n[who] = rec
    t[who] = tot
    w["n"] = n
    w["t"] = t
    kv.set(K_W % gid, w)


def _hist_add(kv, gid, st, now) -> None:
    """最近 20 局单行摘要：含**暗牌**与**发牌顺序**（供"看上一局"对质）。"""
    h = kv.get(K_H % gid, None)
    h = h if isinstance(h, list) else []
    h.append({"t": int(now), "p": str(st.get("player") or ""), "seat": list(st.get("seat") or []),
              "dealer": list(st.get("dealer") or []), "d": " ".join(st.get("deck") or []),
              "pos": int(st.get("pos") or 0), "r": str(st.get("result") or "")})
    kv.set(K_H % gid, h[-HIST_KEEP:])


# ================================================================ 小工具

def _as_dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _gid(ctx) -> str:
    return str(getattr(ctx, "gid", "") or "")


def _who(ctx) -> str:
    return str(getattr(ctx, "speaker", "") or "这位群友")


def _now(ctx) -> float:
    n = getattr(ctx, "now", None)
    try:
        return float(n) if n is not None else time.time()
    except (TypeError, ValueError):
        return time.time()


def _up(g) -> str:
    dealer = list((g or {}).get("dealer") or [])
    return dealer[0] if dealer else "??"


def _active(g) -> bool:
    """真有活跃牌局（turn 是行动人名字；"over"=已结束）。"""
    if not isinstance(g, dict) or not g.get("v"):
        return False
    return str(g.get("turn") or "") not in ("", "over")


def _day_of(kv, gid, day) -> dict:

    d = _as_dict(kv.get(K_D % gid, None))
    if str(d.get("date") or "") != day:
        return {"date": day, "n": {}, "t": {}, "gt": 0.0, "a": {}, "asum": 0}
    return d


def _view(g) -> dict:
    """只读视图 —— **只有庄家明牌**，绝不带暗牌（v2 红线）。"""
    dealer = list((g or {}).get("dealer") or [])
    return {"player": str((g or {}).get("player") or ""), "seat": list((g or {}).get("seat") or []),
            "up": dealer[0] if dealer else "", "turn": str((g or {}).get("turn") or ""),
            "hits": int((g or {}).get("hits") or 0)}


async def _locked(ctx, fn, *a, **kw):
    """把「kv.get -> 判断 -> kv.set」整段关进**每群 asyncio.Lock**（中间不许 await）。"""
    lock = getattr(ctx, "lock", None)
    if lock is None:
        return fn(*a, **kw)
    async with lock:
        return fn(*a, **kw)


# ================================================================ feature

class BlackjackFeature:
    """21点：1 副牌 / 每群同时 1 局 / 无筹码 / 本周战绩 / v2 只读建议。"""

    name = "blackjack"  # x

    # ------------------------------------------------------------ 接缝三件套
    def parse(self, text: str) -> Optional[dict]:
        return commands.parse(text)

    async def ongoing(self, ctx: Any, question: str) -> Optional[Reply]:

        gid = _gid(ctx)
        if not gid:
            return None
        return await _locked(ctx, self._ongoing_locked, ctx, gid, str(question or ""))

    async def handle(self, ctx: Any, cmd: dict) -> Optional[Reply]:
        kind = str((cmd or {}).get("kind") or "")
        if kind == "advice":
            return await self._advice(ctx, cmd)
        gid = _gid(ctx)
        if not gid:
            return None
        if kind == "start":
            return await _locked(ctx, self._start_locked, ctx, gid)
        if kind in ("hit", "stand"):
            return await _locked(ctx, self._act_locked, ctx, gid, kind)
        if kind == "stats":
            return self._stats(ctx)
        if kind == "stats_ask":
            return self._stats_ask(ctx)
        if kind == "last":
            return self._last(ctx)
        return None

    # ------------------------------------------------------------ 开局
    def _start_locked(self, ctx, gid) -> Optional[Reply]:
        who = _who(ctx)
        now = _now(ctx)
        rng = getattr(ctx, "rng", None)
        kv = _kv_of(ctx)
        d = _day_of(kv, gid, commands.day_str(now))
        g = _as_dict(kv.get(K_G % gid, None))
        if _active(g):                                         # 每群同时 1 局
            return Reply(text=commands.busy_text(
                who, str(g.get("turn") or g.get("player") or "?"),
                g.get("seat") or [], _up(g), rng))
        # ⚠️ limit <= 0 = **不限局数**（默认）—— 所以判定必须先看 limit > 0，别直接比大小
        limit = daily_games_of(getattr(ctx, "cfg", None))
        used = int((d.get("n") or {}).get(who) or 0)
        if limit > 0 and used >= limit:
            return Reply(text=commands.daily_text(who, limit, rng))
        t = dict(d.get("t") or {})
        last = float(t.get(who) or 0)
        if last and now - last < OPEN_CD_PERSON:
            return Reply(text=commands.cooldown_text(who, OPEN_CD_PERSON - (now - last), rng))
        gt = float(d.get("gt") or 0)
        if gt and now - gt < OPEN_CD_GROUP:
            return Reply(text=commands.cooldown_text(who, OPEN_CD_GROUP - (now - gt), rng))

        # ---- 真开一局：洗一次，**存牌序 + 指针**（存结果不存 seed）----
        deck = commands.shuffled(rng)
        seat, deck, pos = commands.draw_many(deck, 0, 2, rng)
        dealer, deck, pos = commands.draw_many(deck, pos, 2, rng)
        st = {"v": 1, "player": who, "seat": seat, "dealer": dealer, "turn": who,
              "epoch": now, "ts": now, "seq": 1, "deck": deck, "pos": pos,
              "hits": 0, "adv": 0, "result": "",
              # TODO(v3 双人对战)：本版庄家恒定由代码担任（dealer_owner=None）。
              #   将来加双人：开局把 dealer_owner 设成某个玩家名即可 —— 轮到他时 turn=他的名字，
              #   _act_locked 的 turn 判定（非行动人一律被挡）原样复用；他"要不要补牌"改成
              #   等他一条消息，而 _finish 里的 while dealer_should_hit(...) 换成由他决定。
              #   开牌/结算/战绩/超时都不用动。本版**不实现**，只留这个结构。
              "dealer_owner": None}
        d["n"] = dict(d.get("n") or {})
        d["n"][who] = used + 1
        t[who] = now
        d["t"] = t
        d["gt"] = now
        p_bj = commands.is_blackjack(seat)
        d_bj = commands.is_blackjack(dealer)
        if p_bj or d_bj:                                       # 黑杰克：判定在降 A 之前，直接结算
            st = self._finish(ctx, kv, gid, st, now)
            kv.set(K_D % gid, d)
            if st is None:
                return None
            return Reply(text=commands.bj_text(who, st["seat"], st["dealer"], p_bj, d_bj, rng))
        kv.set(K_G % gid, st)
        kv.set(K_D % gid, d)
        lg = getattr(ctx, "log", None)                         # 日志不能把这条回复吞掉（先写盘再打）
        if lg is not None:
            try:
                lg.info("[%s] 🃏 %s 开局 pos=%s", getattr(ctx, "label", ""), who, pos)
            except Exception:                                  # noqa: BLE001
                pass
        return Reply(text=commands.start_text(who, seat, dealer[0], rng))

    # ------------------------------------------------------------ 局中动作
    def _ongoing_locked(self, ctx, gid, question) -> Optional[Reply]:
        kv = _kv_of(ctx)
        g = _as_dict(kv.get(K_G % gid, None))
        if not _active(g):
            return None                                        # 没有活跃牌局 -> 绝不抢话
        who = _who(ctx)
        now = _now(ctx)
        rng = getattr(ctx, "rng", None)
        if now - float(g.get("ts") or now) > TIMEOUT:           # ① 超时：自动停牌并结算
            if not g.get("seat"):
                kv.set(K_G % gid, {})                           # 一张牌都没发出去的空局 -> 作废
                return None
            st = self._finish(ctx, kv, gid, g, now, expect_seq=int(g.get("seq") or 0))
            if st is None:
                return None

            #   别人（非本局玩家）触发 -> **静默把局收掉**（记账 + 写 hist 刚刚已经落盘），
            #   这里返回 None 让这条消息正常走 AI 聊天。
            #   旧行为的症状：成员丁问一句「帅不帅」，却被 @ 上一条
            #   成员丙的十分钟超时结算文案（题不对马嘴）。结算文案里 @ 的人**永远是本局玩家**。
            player = str((st or {}).get("player") or "")
            if who != player:
                return None
            tail = commands.timeout_text(player, st["seat"], st["dealer"], st["result"], rng)
            return self._after_settle(ctx, gid, question, tail)   # 收尾了也**不吞**本条
        pkind = str((commands.parse(question) or {}).get("kind") or "")
        kind = pkind
        if kind not in ("hit", "stand"):                        # ② 动作放宽：短前后缀都认
            kind = commands.act_kind(question)                  #    （前提：必须含明确动作词）
        if kind in ("hit", "stand"):
            return self._act_locked(ctx, gid, kind)
        turn = str(g.get("turn") or g.get("player") or "")
        if not (who and who == turn):                            # 非本局玩家：绝不抢话
            return None
        # ---- 本局玩家、局中：三类话各有各的去处（2026-10-02）----
        #   ③ 拿不准（"我要" / "那我输了怪你"）-> **回一句问话**，绝不替玩家决定；
        #   ④ 牌局问句（"要还是不要？"）-> 红线 hint 交给 AI 出主意；
        #   剩下的闲聊 -> None 落回 AI。

        #   （"行，算你停牌！庄家翻开底牌 ♦6…成员丙 17 点躺赢"）而桌上一个字都没变。
        if commands.ask_needed(question):
            return Reply(text=commands.act_help_text(who, rng))
        if not pkind and commands.game_question(question):    # parse 认得的路（开局/战绩/advice）优先
            return self._advice_locked(ctx, gid, question)
        return None                                             # 闲聊 -> 落回 AI，绝不认领

    def _after_settle(self, ctx, gid, question, tail) -> Reply:
        """上一局**收尾之后继续处理本条**（同一口气），别把触发超时的那句话吞掉。

        只拼**静默收尾型**的命令：start/stats/last。advice 是 Reply(hint=)（交给 AI 生成话术，
        和 text 拼在一起会被丢弃，见 features/contract.py）—— 那种情况只回结算文案。
        """
        kind = str((commands.parse(question) or {}).get("kind") or "")
        rep = None
        if kind == "start":
            rep = self._start_locked(ctx, gid)                   # 已经收尾 -> 这里能开出新局
        elif kind == "stats":
            rep = self._stats(ctx)
        elif kind == "last":
            rep = self._last(ctx)
        body = str(getattr(rep, "text", "") or "")
        return Reply(text=(tail + "\n" + body) if body else tail)

    def _act_locked(self, ctx, gid, kind) -> Optional[Reply]:
        who = _who(ctx)
        now = _now(ctx)
        rng = getattr(ctx, "rng", None)
        kv = _kv_of(ctx)
        g = _as_dict(kv.get(K_G % gid, None))
        if not g or not g.get("v"):
            return Reply(text=commands.no_game_text(who, rng))
        if not _active(g):                                      # 已结束：绝不二次结算
            if now - float(g.get("ts") or 0) > OVER_TTL:
                return Reply(text=commands.no_game_text(who, rng))
            return Reply(text=commands.over_text(who, str(g.get("result") or ""), rng))
        seq0 = int(g.get("seq") or 0)
        if now - float(g.get("ts") or now) > TIMEOUT:            # 兜底：卡住的局先收尾
            if not g.get("seat"):
                kv.set(K_G % gid, {})
                return None
            st = self._finish(ctx, kv, gid, g, now, expect_seq=seq0)
            if st is None:
                return None
            # 同 _ongoing_locked：只有**本局玩家**触发才播报（文案里 @ 的人也只能是他），
            # 别人触发 -> 静默收局（记账 + hist 已落盘）。
            player = str((st or {}).get("player") or "")
            if who != player:
                return None
            return Reply(text=commands.timeout_text(player, st["seat"], st["dealer"], st["result"], rng))
        turn = str(g.get("turn") or g.get("player") or "")
        if turn and turn != who:                                # 非行动人："等 XX，别抢"
            return Reply(text=commands.wait_text(who, turn, g.get("seat") or [], _up(g), rng))
        if kind == "hit":
            if int(g.get("hits") or 0) >= HIT_LIMIT:
                return Reply(text=commands.limit_text(who, HIT_LIMIT, g.get("seat") or [], _up(g), rng))
            cards, g["deck"], g["pos"] = commands.draw_many(g.get("deck"), g.get("pos"), 1, rng)
            g["seat"] = list(g.get("seat") or []) + cards
            g["hits"] = int(g.get("hits") or 0) + 1
            g["ts"] = now
            if commands.hand_value(g["seat"])[0] > 21:          # 爆牌即止（不给庄家补牌）
                st = self._finish(ctx, kv, gid, g, now, expect_seq=seq0)
                if st is None:
                    return None
                return Reply(text=commands.bust_text(who, cards[0], st["seat"], rng))
            g["seq"] = seq0 + 1
            if not _commit(kv, K_G % gid, g, seq0):
                return None
            return Reply(text=commands.hit_text(who, cards[0], g["seat"], rng))
        st = self._finish(ctx, kv, gid, g, now, expect_seq=seq0)   # 停牌 -> 庄家补牌 -> 结算
        if st is None:
            return None
        return Reply(text=commands.stand_text(who, st["seat"], st["dealer"], st["result"], rng))

    # ------------------------------------------------------------ 结算（唯一一处）
    def _finish(self, ctx, kv, gid, st, now, *, expect_seq=None) -> Optional[dict]:
        """结算：黑杰克 / 爆牌即止 / 庄家 ≤16 补 ≥17 停（S17）-> 记战绩 + 历史。

        ⚠️ 返回 None = **这次写回被丢弃**（seq 变了 / 已结算过），调用方要么别说话、
           要么原样返回 None 落回 AI —— 绝不二次结算。
        """
        rng = getattr(ctx, "rng", None)
        who = str(st.get("player") or "")
        seat = list(st.get("seat") or [])
        dealer = list(st.get("dealer") or [])
        p_val = commands.hand_value(seat)[0]
        p_bj = commands.is_blackjack(seat)
        d_bj = commands.is_blackjack(dealer)
        if p_val > 21:
            result = "bust"                                     # 爆牌即止
        elif p_bj and d_bj:
            result = "push"
        elif p_bj:
            result = "win"
        elif d_bj:
            result = "lose"
        else:
            while commands.dealer_should_hit(dealer):           # 唯一一处要牌判据
                cards, st["deck"], st["pos"] = commands.draw_many(
                    st.get("deck"), st.get("pos"), 1, rng)
                dealer = dealer + cards
            d_val = commands.hand_value(dealer)[0]
            if d_val > 21 or p_val > d_val:
                result = "win"
            elif p_val < d_val:
                result = "lose"
            else:
                result = "push"
        st["seat"] = seat
        st["dealer"] = dealer
        st["turn"] = "over"
        st["result"] = result
        st["ts"] = float(now)
        st["seq"] = int(st.get("seq") or 0) + 1
        if not _commit(kv, K_G % gid, st, expect_seq):
            return None
        _week_bump(kv, gid, who, result, now)
        _hist_add(kv, gid, st, now)
        return st

    # ------------------------------------------------------------ v2 只读建议（走 AI）
    async def _advice(self, ctx, cmd) -> Optional[Reply]:
        gid = _gid(ctx)
        if not gid:
            return None
        return await _locked(ctx, self._advice_locked, ctx, gid, str((cmd or {}).get("raw") or ""))

    def _advice_locked(self, ctx, gid, question) -> Optional[Reply]:
        who = _who(ctx)
        now = _now(ctx)
        kv = _kv_of(ctx)
        d = _day_of(kv, gid, commands.day_str(now))
        g = _as_dict(kv.get(K_G % gid, None))
        active = _active(g)
        if active and int(g.get("adv") or 0) >= ADVICE_PER_GAME:
            return None                                         # 本局出主意到顶 -> 不注入，落回原链路
        if int(d.get("asum") or 0) >= ADVICE_PER_DAY_GROUP:
            return None
        d["asum"] = int(d.get("asum") or 0) + 1
        a = dict(d.get("a") or {})
        a[who] = int(a.get(who) or 0) + 1
        d["a"] = a
        if active:
            g["adv"] = int(g.get("adv") or 0) + 1
            kv.set(K_G % gid, g)
        kv.set(K_D % gid, d)
        return Reply(hint=commands.advice_hint(who, _view(g) if active else None, question))

    # ------------------------------------------------------------ 战绩（仅本人可查）/ 上一局
    def _stats(self, ctx) -> Optional[Reply]:
        gid = _gid(ctx)
        if not gid:
            return None
        w = _as_dict(_kv_of(ctx).get(K_W % gid, None))
        if str(w.get("week") or "") != commands.week_str(_now(ctx)):
            rec = {}                                            # 跨周 -> 空战绩（下周重新开始）
        else:
            rec = _as_dict((w.get("n") or {}).get(_who(ctx)))
        return Reply(text=commands.stats_text(_who(ctx), rec, getattr(ctx, "rng", None)))

    def _stats_ask(self, ctx) -> Optional[Reply]:
        """战绩**问句**（"我赢了几把" / "我胜率多少" / "打了几局" / "我的记录"）-> Reply(hint=)。

        ⚠️ 数字全在这里从 kv 取好写进 hint（commands.stats_hint）—— AI 只换口吻，
           绝不让它自己算（token 一飘就会编出跟库里对不上的战绩）。
        """
        gid = _gid(ctx)
        if not gid:
            return None
        who = _who(ctx)
        w = _as_dict(_kv_of(ctx).get(K_W % gid, None))
        week_ok = str(w.get("week") or "") == commands.week_str(_now(ctx))
        weeks = _as_dict((w.get("n") or {}).get(who)) if week_ok else {}
        totals = _as_dict((w.get("t") or {}).get(who))
        return Reply(hint=commands.stats_hint(who, weeks, totals))

    def _last(self, ctx) -> Optional[Reply]:
        gid = _gid(ctx)
        if not gid:
            return None
        h = _kv_of(ctx).get(K_H % gid, None)
        if not isinstance(h, list) or not h:
            return Reply(text=commands.last_none_text(getattr(ctx, "rng", None)))
        return Reply(text=commands.last_text(h[-1], getattr(ctx, "rng", None)))


FEATURE = BlackjackFeature()


# ================================================================ AI 兜底开局（2026-10-02）

BJ_MARK = "[[开局21点]]"
pass


async def ai_start(ctx: Any) -> Reply:
    """按**开关局的同一套逻辑**替 AI 开一局（复用 handle 的加锁 + kv，不另写一套）。

    返回值**永远是人话的 Reply(text=...)**：
      · 开成了 -> 开局播报（手牌 / 庄家明牌 / 行动提示）；
      · 已有活跃局 / 今日额度用完 / 冷却中 -> 同一套挡下来的文案（busy / daily / cooldown）；
      · 拿不到群 ID，或碰巧拿到空回复 -> no_game_text。
    ⚠️ **绝不给 None** —— 否则 AI 那句带标记的回复被掏空之后，群里就什么都不剩了。
    """
    who = _who(ctx)
    rng = getattr(ctx, "rng", None)
    gid = _gid(ctx)
    if not gid:
        return Reply(text=commands.no_game_text(who, rng))
    kv = _kv_of(ctx)
    was_active = _active(_as_dict(kv.get(K_G % gid, None)))      # 开局前：桌上有没有活跃局
    rep = await FEATURE.handle(ctx, {"kind": "start", "raw": ""})
    text = str(getattr(rep, "text", "") or "")
    # 🔴 2026-10-04 补漏计：**AI 兜底开局不经过 features/host.run**（bot.py 第 6b 段直接调本函数），
    #    所以这里得自己补一次计数 —— 否则群里真开了一局，面板「使用次数」一次都不涨。
    #    口径：**只算真开出新局那一次**（被档（已有局 / 冷却）时不记：那条消息本来就要回，没真用掉一局）；
    #    实现仍然只有 features/host.py::bump_usage 一处（这里只是第二个调用点，不另写一套）。
    if not was_active and _active(_as_dict(kv.get(K_G % gid, None))):
        try:
            from games import host as _host  # 懒加载：这里才用到，且避免 import 环
            _host.bump_usage(getattr(ctx, "store", None), gid, "blackjack", "start",
                             _now(ctx), getattr(ctx, "log", None))
        except Exception:                              # noqa: BLE001
            pass                                       # 计数失败绝不影响回复
    if text.strip():
        return Reply(text=text)
    return Reply(text=commands.no_game_text(who, rng))
