# -*- coding: utf-8 -*-
r"""feature：塔罗 / 每日运势 / 签到（2026-10-02 —— 从 bot.py 的 3a 段 + fun.py 等价搬迁）。

行为**一模一样**（不许变），只是换了住处：
    · parse（整串锚定）在 commands.py；22 张牌义在 cards.py（照搬，一个字节没改）
    · 命中 -> **Reply(hint=场景说明, image=牌面图)** —— 交给 brain 用小助手的人设生成话术
      （旧代码是把 fun.fun_context() 的结果当 fun_hint 传进 brain.reply，同一条路）
      ⚠️ 牌面图是 2026-10-04 加的：**先发图、再发解读**（照类脑娘的做法）。
         图是构建期预生成的（assets/tarot/，正位/逆位各一份文件）——feature 里**不许 import PIL**
         （边界守卫），所以**不做运行时旋转**。缺图 -> image="" -> 只发文字，绝不丢解读。
    · 被每日限额拦住 -> **Reply(text=人话)** —— 直接发一条、不再调 AI（旧的短路行为）

⚠️ kv 键**沿用旧键**（换键 = 用户连续签到天数清零）：
    fun:<kind>:<群ID>:<人>      = 'YYYY-MM-DD'   今天的名额用掉了没
                                     （塔罗：抽完覆写成 JSON {date,name,en,reversed}——网页「今天抽到的牌」要用）
    fun:streak:<群ID>:<人>      = 整数            连续签到天数
    fun:lastcheckin:<群ID>:<人> = 'YYYY-MM-DD'   上次签到日期
⚠️ 限额/签到是「读-判断-写」：**中间不许 await**（asyncio 单线程 -> 这一串天然原子），
   详见 features/contract.py 的 FeatureCtx.kv。这里**不用** ctx.lock（没必要，用了反而要 await）。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from games.contract import Reply
from games.tarot import assets, cards, commands

log = logging.getLogger("fun")          # ⚠️ 沿用旧 logger 名（fun），日志别串味


# ================================================================ 每日限额

def _date_of(raw: str) -> str:
    """kv 值 -> 日期。老格式 'YYYY-MM-DD'；塔罗抽完会覆写成 JSON {"date": ...}（网页牌面表格用）。"""
    s = str(raw or '').strip()
    if s.startswith('{'):
        try:
            d = json.loads(s)
            if isinstance(d, dict) and d.get('date'):
                return str(d['date'])
        except Exception:                                      # noqa: BLE001
            pass
    return s


def daily_guard(kv: Any, group_id: str, speaker: str, kind: str, *,
                today: str = "", now: float = 0.0) -> tuple:
    """每人每天每类只能一次（照 fun.daily_guard 等价搬迁）。

    kv: fun:<kind>:<群ID>:<人> = 'YYYY-MM-DD'

    ⚠️ **允许时会立刻把今天的名额占掉**（写入 kv）—— 接口里没有第二个「记账」函数，
       所以「检查 + 占用」必须在这一次调用里完成。每次触发只调一次。

    返回 (allowed, info)。info 固定含 {'date','last','kind','allowed'}；
    不允许时额外带 'next_date' / 'wait_seconds' / 'message'。

    没有 kv（store=None）/ 群为空 / 人为空 -> 一律放行（娱乐功能不能把回复卡死）。
    today / now 是注入参数（测试跨天用）；生产只给 now=time.time()。
    """
    day = commands._day_str(today, now)
    info: dict = {"date": day, "last": "", "kind": kind, "allowed": False}

    if kv is None or not group_id or not speaker:
        info["allowed"] = True
        info["note"] = "没有 store / 群或人为空，未做限额"
        return True, info

    key = f"fun:{kind}:{group_id}:{speaker}"
    try:
        last = _date_of(str(kv.get(key, "") or "").strip())
    except Exception as e:                                     # noqa: BLE001
        log.warning(f"读限额失败（本次放行）：{e}")
        info["allowed"] = True
        info["note"] = f"读限额失败：{e}"
        return True, info

    info["last"] = last
    if last == day:
        info["next_date"] = commands._shift_day(day, 1)
        info["wait_seconds"] = commands._seconds_to_midnight(day, now)
        info["message"] = f"今天已经{commands.KIND_LABEL.get(kind, kind)}过了，明天再来"
        return False, info

    try:
        kv.set(key, day)
    except Exception as e:                                     # noqa: BLE001
        log.warning(f"写限额失败：{e}")
    info["allowed"] = True
    return True, info


# ================================================================ 签到

def checkin_streak(kv: Any, group_id: str, speaker: str, *,
                   today: str = "", now: float = 0.0) -> int:
    """连续签到天数（今天签到时调用；断一天就重置为 1）。照 fun.checkin_streak 等价搬迁。

    kv: fun:streak:<群ID>:<人>      = 整数
        fun:lastcheckin:<群ID>:<人> = 'YYYY-MM-DD'

    · 昨天签过 -> 天数 + 1
    · 其它情况（第一次签 / 断了）-> 重置为 1
    · **同一天重复调用是幂等的**（返回原值，不会加倍）
    """
    day = commands._day_str(today, now)
    if kv is None or not group_id or not speaker:
        return 1

    k_streak = f"fun:streak:{group_id}:{speaker}"
    k_last = f"fun:lastcheckin:{group_id}:{speaker}"
    try:
        last = str(kv.get(k_last, "") or "").strip()
        try:
            streak = int(str(kv.get(k_streak, "0") or "0").strip() or 0)
        except (TypeError, ValueError):
            streak = 0
    except Exception as e:                                     # noqa: BLE001
        log.warning(f"读签到失败：{e}")
        return 1

    if last == day:                       # 今天已经签过 -> 幂等
        return max(1, streak)

    streak = streak + 1 if last == commands._shift_day(day, -1) else 1
    try:
        kv.set(k_streak, str(streak))
        kv.set(k_last, day)
    except Exception as e:                                     # noqa: BLE001
        log.warning(f"写签到失败：{e}")
    return streak


# ================================================================ feature 出口

class TarotFeature:
    """塔罗 / 运势 / 签到（命令词表各认各的，命中就短路）。"""

    name = "tarot"

    def parse(self, text: str) -> Optional[tuple]:
        return commands.parse(text)

    async def handle(self, ctx: Any, cmd: Any) -> Optional[Reply]:
        kind = "tarot"
        if isinstance(cmd, (tuple, list)) and cmd:
            kind = str(cmd[0] or "tarot")
        elif isinstance(cmd, dict):
            kind = str(cmd.get("kind") or "tarot")
        gid = str(getattr(ctx, "gid", "") or "")
        speaker = str(getattr(ctx, "speaker", "") or "")
        kv = getattr(ctx, "kv", None)
        now = float(getattr(ctx, "now", 0.0) or 0.0)

        # 🔴 限额是「读-判断-写」：从这一行到 return 之间**不许 await**（天然原子）。
        allowed, info = daily_guard(kv, gid, speaker, kind, now=now)
        if not allowed:
            text = (info or {}).get("message") or "今天已经用过了，明天再来"
            ctx.log.info("[%s] 娱乐命令 %s 被每日限额拦住", ctx.label, kind)
            return Reply(text=text)

        payload: dict = {}
        streak = 0
        if kind == "tarot":
            payload = cards.draw_tarot()
            ctx.log.info("[%s] 🎴 塔罗：%s%s", ctx.label, payload.get("name"),
                         "（逆位）" if payload.get("reversed") else "（正位）")
            # 🔴 牌面落盘（2026-10-04）：同一个 kv 键覆写成 JSON（date/name/en/reversed）——
            #    网页「今天抽到的牌」表格才能列出「抽到哪张 + 正逆位 + 牌面图」
            #    （routers/game.py 的 _fun_card 向前兼容、前端渲染都早写好了，就差这一下写）。
            #    覆写失败只少一行明细，绝不影响本轮回复（名额已在 daily_guard 占掉）。
            try:
                kv.set(f"fun:{kind}:{gid}:{speaker}",
                       json.dumps({"date": info.get("date") or "",
                                   "name": str(payload.get("name") or ""),
                                   "en": str(payload.get("en") or ""),
                                   "reversed": bool(payload.get("reversed"))},
                                  ensure_ascii=False))
            except Exception as e:                             # noqa: BLE001
                ctx.log.warning("牌面落盘失败（不影响回复）：%s", e)
        elif kind == "checkin":
            # 🔴 同样：两读两写之间不许 await（旧的 fun.checkin_streak 就是一串同步 kv 调用）。
            streak = checkin_streak(kv, gid, speaker, now=now)
            ctx.log.info("[%s] ✅ 签到：%s 连续 %d 天", ctx.label, speaker, streak)
        else:
            ctx.log.info("[%s] 🔮 运势：%s", ctx.label, speaker)

        try:
            hint = commands.fun_context(kind, payload, speaker, streak)
        except Exception as e:                                 # noqa: BLE001
            ctx.log.warning("生成娱乐场景说明失败：%s", e)
            hint = ""
        if not hint:
            # ⚠️ 没生成出场景说明 -> 返回 None 落回正常回复。
            #    不能返回 Reply(hint="")：host 里 Reply 恒为真值，bot 会拿 text="" 发一条空消息
            #    然后 return（旧代码这里是 fun_hint=""，继续走 AI 回复）。
            return None
        # 牌面图（只有塔罗有）：正位/逆位各一份预生成文件；文件不在 -> ""（只发文字）。
        # ⚠️ 纯同步调用（image_for 只做路径判断），不破坏上面「限额读-写之间不许 await」的纪律。
        if kind == "tarot":
            # image_note -> 发图成功后写进 messages 的那条 is_own=1 历史（见 cards.card_note）
            return Reply(hint=hint, image=assets.image_for(payload),
                         image_note=cards.card_note(payload))
        return Reply(hint=hint)


FEATURE = TarotFeature()
