# -*- coding: utf-8 -*-

from __future__ import annotations

import itertools
import re
import sys
import time
from pathlib import Path

#: 账本：本进程**发出去过**的正文（只用来否认"这是我的消息"）
SENT_TTL = 300.0          # 只认最近 5 分钟（WeFlow 回读是秒级，5 分钟足够宽）
SENT_MAX = 60             # 每群最多留 60 条（有界：群数量级是常量）
_MIN_LEDGER_CHARS = 4     # 太短不记（见模块头「宁可漏拦，不可误吞」）
_WS_RE = re.compile(r"\s+")
_SEQ = itertools.count()

_SENT: dict = {}          # gid -> [(ts, 归一化正文), ...]（新→旧）


def norm(text: str) -> str:

    return _WS_RE.sub("", str(text or ""))


def forget() -> None:
    """清空账本（测试用；正式路径靠 TTL 自然过期）。"""
    _SENT.clear()


def note_sent(gid: str, text: str, now: float = 0.0) -> bool:
    """记一条"我发出去的话"。太短 / 空 -> 不记（返回 False）。"""
    g = str(gid or "")
    body = norm(text)
    if not g or len(body) < _MIN_LEDGER_CHARS:
        return False
    t = float(now or time.time())
    lst = _SENT.setdefault(g, [])
    lst.insert(0, (t, body))
    del lst[SENT_MAX:]
    if len(_SENT) > 32:                       # 顺手清过期项（多群 / 测试会造很多 gid）
        for k in [k for k, v in _SENT.items() if not v or t - v[0][0] > SENT_TTL]:
            _SENT.pop(k, None)
    return True


def sent_recently(gid: str, text: str, now: float = 0.0) -> bool:
    """这句话是不是我刚发出去的（TTL 内）。空 / 太短 -> False。"""
    body = norm(text)
    if len(body) < _MIN_LEDGER_CHARS:
        return False
    t = float(now or time.time())
    for ts, body0 in _SENT.get(str(gid or ""), ()):
        if body0 == body:
            return t - ts <= SENT_TTL
        if t - ts > SENT_TTL:
            break                             # 新→旧，后面的都过期了
    return False


async def send_and_note(tx, gid: str, text: str) -> bool:
    """**发送 + 记账本**（bot._send 的两处发送都走它）。tx 就是 sender.send_text。

    ⚠️ 只有**发成功**才记账（失败的那次群里没有，回读也不可能拿到）。
    ⚠️ 记账失败绝不许影响发送：整个记账包一层 try（账本只是"多一道拦"，不是主链路）。
    """
    ok = await tx(gid, text)
    if ok:
        try:
            note_sent(gid, text)
        except Exception:                     # noqa: BLE001
            pass
    return ok


def _bot():
    """拿 bot 的全局（**不 import bot**：它可能正在 import 本模块 -> 会成环）。

    bot 没加载（单测直调本模块）-> 返回 None，此时只按 msg 自带的字段判。
    """
    return sys.modules.get("app.bot")


def is_own(msg: dict, gid: str = "") -> bool:

    verdict = _judge(msg, gid)
    if verdict:
        try:
            msg["is_own"] = True
        except Exception:                     # noqa: BLE001
            pass                              # 只读对象 / 非 dict -> 回写失败无所谓，返回值才是准的
    return verdict


def _judge(msg: dict, gid: str = "") -> bool:
    """四个判据本体（见 is_own 的文档）；**不回写** —— 回写只发生在 is_own 里。"""
    if msg.get("is_own"):
        return True
    who = str(msg.get("sender") or "").strip()
    spk = str(msg.get("speaker") or "").strip()
    m = _bot()
    if m is not None:
        self_wxid = str(getattr(m, "SELF_WXID", "") or "").strip()
        try:
            expect = str((getattr(m, "BOT", None) or {}).get("expected_wxid") or "").strip()
        except Exception:                     # noqa: BLE001
            expect = ""
        if self_wxid and who and who == self_wxid:
            return True
        if expect and who and who == expect:
            return True
        names = getattr(m, "_SELF_NAMES", None) or ()
        if who and who in names:
            return True
        if spk and spk in names:
            return True
    else:
        if who and who == str(msg.get("self_wxid") or ""):
            return True
    return sent_recently(gid or str(msg.get("sessionId") or ""), msg.get("content") or "")


def record_image(store, gid: str, path, note: str = "", *, ts: int = 0,
                 logger=None) -> bool:
    """发图**成功之后**往 messages 插一条 is_own=1（格式见模块头）。**永不抛**。

    返回是否真写了。store=None / 桩 store（没有 add_message）/ 开关关掉 -> False。
    """
    try:
        if store is None or not gid or not path:
            return False
        if not image_history_on():
            return False
        add = getattr(store, "add_message", None)
        if not callable(add):
            return False                      # 桩 store（测试）没有这个方法 -> 静默跳过
        m = _bot()
        bot_name = "小助手"
        self_wxid = ""
        if m is not None:
            try:
                bot_name = str((getattr(m, "BOT", None) or {}).get("name") or bot_name)
            except Exception:                 # noqa: BLE001
                pass
            self_wxid = str(getattr(m, "SELF_WXID", "") or "")
        req = ""
        try:
            from prompts import prompt_log
            req = prompt_log.current_request_id()
        except Exception:                     # noqa: BLE001
            req = ""
        body = str(note or "").strip()
        name = Path(str(path)).name
        uid = "botimg:%s:%d:%d" % (gid, int((ts or time.time()) * 1000), next(_SEQ))
        ok = add(gid, {
            "uid": uid, "localType": 3, "textlike": False,
            "content": ("[图片:%s] %s" % (body, name)) if body else ("[图片] %s" % name),
            "sender": self_wxid or bot_name, "speaker": bot_name,
            "is_own": True, "ts": int(ts or time.time()), "request_id": req,
        })
        if not ok and logger is not None:
            # ⚠️ add_message 撞 uid 返回 False 而不抛（INSERT OR IGNORE）—— 不检查就是静默丢一条
            logger.warning("发图记历史没写进去（uid 撞了或写失败）：%s", uid)
        return bool(ok)
    except Exception as e:                    # noqa: BLE001
        if logger is not None:
            logger.warning("发图记历史失败（不影响发送）：%s: %s", type(e).__name__, e)
        return False


def image_sent(store, st):
    """给 features/host 的回调工厂：`on_image(gid, path, note)` -> 落库。

    ⚠️ 接缝在 features/ 下**不许 import 本模块**（边界守卫），所以由 bot.py 注入。
    ⚠️ 回调必须是**同步**的（host 发完图直接调它）且**永不抛**（落库失败绝不能把已发的图弄成异常）。
    """
    gid0 = str(getattr(st, "gid", "") or "")

    def _cb(gid, path, note="") -> None:
        record_image(store, gid or gid0, path, note)

    return _cb


def image_history_on() -> bool:
    """features.image_history（默认 true）。读不到 / 坏配置 -> true（按"该记"处理）。"""
    m = _bot()
    if m is None:
        return True
    try:
        sec = (getattr(m, "CFG", None) or {}).get("features") or {}
        if not isinstance(sec, dict) or "image_history" not in sec:
            return True
        v = sec.get("image_history")
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() not in ("0", "false", "no", "off", "none", "")
    except Exception:                         # noqa: BLE001
        return True
