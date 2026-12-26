# -*- coding: utf-8 -*-
"""一轮回复发送后的收尾（chat/turn_finish.py）。

从 app/bot.py::_send 搬出：表情包、跨重启标记、历史、回复入库、滚动摘要。
发送文本本身仍在 turn_send.py；本模块只处理“已经发出去之后”的副作用。
"""
from __future__ import annotations

from chat.history_store import save as save_history
from chat.protocol_clean import clean_model_reply

import asyncio
import logging
import random
from dataclasses import dataclass
from typing import Any, Awaitable, Callable


@dataclass(frozen=True)
class TurnFinishDeps:
    stickers: Any
    sender: Any
    store: Any
    bot_name: str
    self_wxid: str
    prompt_log: Any
    next_reply_seq: Callable[[], int]
    mark_sent: Callable[[str, Any], None]
    maybe_roll_summary: Callable[[Any], Awaitable[None]]
    mark_replied: Callable[[Any, str, str], None]
    log: logging.Logger
    #: 第 4 轮记忆收尾（memory.worker.MemoryWorker）；None = 不做收尾（默认，行为不变）
    memory_worker: Any = None
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    rng: Any = random
    clock: Callable[[], float] = __import__("time").time


def _submit_memory_close(deps: TurnFinishDeps, *, st, speaker: str, reply: str,
                         question: str, uid: str) -> None:
    """把这一轮交给记忆收尾 —— **只建后台任务、立刻返回**。

    ⚠️ 位置固定：sent_ok 检查通过之后（没发出去的回复不该被"记住"）。
    ⚠️ 任何异常只 warning：收尾永远不能影响发送/历史/摘要。
    """
    worker = getattr(deps, "memory_worker", None)
    if worker is None:
        return
    try:
        request_id = ""
        try:
            request_id = str(deps.prompt_log.current_request_id() or "")
        except Exception:                                    # noqa: BLE001
            request_id = ""
        worker.submit(group_id=st.gid, speaker=speaker, question=question,
                      reply=reply, uid=uid, request_id=request_id)
    except Exception as e:                                   # noqa: BLE001
        deps.log.warning(f"[{getattr(st, 'label', '?')}] 记忆收尾提交失败（不影响回复）：{e}")


async def finish_turn(*, st, speaker: str, reply: str, question: str, uid: str,
                      parts: list, sent_ok: bool, sent_ts: int, emo_tag: str,
                      question_ts: float | int | None = None,
                      history_question: str | None = None,
                      deps: TurnFinishDeps) -> None:
    """发送成功后的完整收尾；失败只记日志，不抛。"""
    if not sent_ok:
        deps.log.error(f"[{st.label}] 发送失败")
        return

    # 双保险：调用方发送前也会清一次；这里再清一次，避免协议文本进历史/库。
    reply = clean_model_reply(reply)

    # 2026-12-06（用户：「像上下文里面就有详细的记录 运行日志这里我认为也是需要有的」）：
    #   **在摘要 / 记忆这些后置调用之前**快照本轮累计 —— 否则「总耗时」会把它们也算进来
    #   （那是「这一轮之后」的活，不是这次回复的成本）。汇总只是进程内计数，不读库。
    _usage = {}
    try:
        _usage = deps.prompt_log.current_usage() or {}
    except Exception:                                      # noqa: BLE001 - 汇总失败不影响收尾
        _usage = {}

    if parts and uid:
        deps.mark_replied(deps.store, st.gid, uid)

    # ---- 第 4 轮：记忆收尾（发送**成功之后**才跑；异步、幂等、失败不影响回复，契约 §7）----
    _submit_memory_close(deps, st=st, speaker=speaker, reply=reply, question=question, uid=uid)

    if emo_tag:
        try:
            path = deps.stickers.pick(emo_tag)
            if path:
                await deps.sleep(deps.rng.uniform(0.5, 1.5))
                sent = await deps.sender.send_image(st.gid, str(path))
                note = ""
                item = next((i for i in deps.stickers.items() if i.get("file") == path.name), None)
                if sent:
                    n = deps.stickers.bump(path.name)
                    if n >= 0:
                        note = f"{deps.bot_name}发过 {n} 次"
                    if deps.store is not None:
                        try:
                            _emo_ts = max(int(deps.clock()), int(sent_ts) + 1)
                            _emo_uid = "bot:%s:%d:%d" % (st.gid, int(deps.clock() * 1000),
                                                         deps.next_reply_seq())
                            _emo_ok = deps.store.add_message(st.gid, {
                                "uid": _emo_uid, "localType": 3, "textlike": False,
                                "content": f"[表情:{emo_tag}] {path.name}",
                                "sender": deps.self_wxid or deps.bot_name,
                                "speaker": deps.bot_name, "is_own": True,
                                "ts": _emo_ts,
                                "request_id": deps.prompt_log.current_request_id(),
                            })
                            if not _emo_ok:
                                deps.log.warning(f"[{st.label}] ⚠️ 表情没入库（uid 撞了或写失败）：{_emo_uid}")
                        except Exception as e:                 # noqa: BLE001
                            deps.log.warning(f"[{st.label}] 表情入库失败（不影响发送）：{e}")
                if not note and isinstance(item, dict):
                    if item.get("source") == "whale":
                        note = f"{deps.bot_name}发过 {item.get('sent_count') or 0} 次"
                    elif item.get("count"):
                        note = f"群里发过 {item['count']} 次"
                deps.log.info(f"[{st.label}] {'✅' if sent else '❌'} 发表情 [{emo_tag}] "
                              f"{path.name}" + (f"（{note}）" if note else ""))
            else:
                deps.log.warning(f"表情库里找不到 [{emo_tag}] 这一类")
        except Exception as e:
            deps.log.warning(f"发表情失败（不影响文字）：{e}")

    deps.mark_sent(speaker, st)
    _qts = int(question_ts or sent_ts)
    _hq = question if history_question is None else history_question
    if _hq:
        st.history.append({"role": "user", "content": f"{speaker}：{_hq}", "ts": _qts})
    st.history.append({"role": "assistant", "content": reply, "ts": int(sent_ts)})
    # 🔴 2026-12-08：历史**写时落库**。重启直接回放它，不再从消息表"猜配对"
    #    （猜配对会在有人插话时把问题认错；压缩失败涨出来的历史也恢复不回来）。
    #    save() 绝不抛：落库失败只 warning，回复/摘要都不受影响。
    save_history(deps.store, getattr(st, "gid", ""), st.history)

    if deps.store is not None:
        try:
            _uid = "bot:%s:%d:%d" % (st.gid, int(deps.clock() * 1000), deps.next_reply_seq())
            _ok = deps.store.add_message(st.gid, {
                "uid": _uid, "localType": 1, "textlike": True, "content": reply,
                "sender": deps.self_wxid or deps.bot_name,
                "speaker": deps.bot_name, "is_own": True, "ts": int(sent_ts),
                "request_id": deps.prompt_log.current_request_id(),
            })
            if not _ok:
                deps.log.warning(f"[{st.label}] ⚠️ 回复没入库（uid 撞了或写失败）：{_uid}")
        except Exception as e:
            deps.log.warning(f"[{st.label}] 回复入库失败（不影响回复本身）：{e}")

    try:
        await deps.maybe_roll_summary(st)
    except Exception as e:
        deps.log.warning(f"滚动摘要出错（忽略）：{e}")

    #   截断在**源头** —— 这里原来只打前 60 字，日志里根本没有全文，前端展开当然看不到。
    #   LogBuffer 单条上限 20000 字，前端默认 2 行折叠、点开看全，所以这里直接打全文；
    #   另把「回复字数」挂成指标（运行日志右侧药丸），便于一眼对比入/出量。
    _mt = {}
    if _usage.get("calls"):
        _mt["调用"] = "%d 次" % int(_usage["calls"])
        if _usage.get("in"):
            _mt["入"] = "{:,} tok".format(int(_usage["in"]))
        if _usage.get("out"):
            _mt["出"] = "{:,} tok".format(int(_usage["out"]))
        if _usage.get("sec"):
            _mt["耗时"] = "%.1fs" % float(_usage["sec"])
    _mt["字数"] = "%d 字" % len(reply or "")
    deps.log.info(f"[{st.label}] 已回复：{reply}", extra={"metrics": _mt})
