# -*- coding: utf-8 -*-
"""滚动摘要压缩（2026-10-25 从 app/bot.py 下沉）。

职责：触发判断 / per-群并发锁 / 历史窗口自动扩容 / 调用 Brain 压缩 / 摘要分段落库 / 弹出早期消息。
依赖全部显式传入（store / brain / cfg / log），不 import app.bot —— 避免循环，也方便单测。
"""
import asyncio
import collections
import json
import time

from chat import history_store
from memory.summary_window import summary_window

# per-群压缩锁（模块级 · 按 gid 一把 · 有界：群数量级是常量 · 刻意不清理）
_ROLL_LOCKS: dict = {}


def _roll_lock(gid: str):
    """按群返回一把 asyncio.Lock（并发压缩护栏）。

    不用 store._lock：那是全项目唯一的 RLock，webapp 与 bot 共用 -> 会卡网页。
    不用 GroupState 属性：状态对象可能被重建 -> 各拿一把锁 = 等于没锁。
    """
    lk = _ROLL_LOCKS.get(gid)
    if lk is None:
        lk = _ROLL_LOCKS[gid] = asyncio.Lock()
    return lk


def ensure_history_capacity(st, trig: int, log) -> None:

    try:
        ml = getattr(st.history, "maxlen", None)
        if ml is None:
            return
        old = list(st.history)
        st.history = collections.deque(old)          # maxlen=None = 不设上限
        log.info(f"[{st.label}] 历史窗口改为无上限（原 maxlen={ml}，压缩水位 {trig}；"
                 f"已保留 {len(old)} 条）")
    except Exception as e:                    # noqa: BLE001 - 扩容失败不能影响回复
        log.warning(f"[{getattr(st, 'label', '?')}] 历史窗口去掉上限失败：{e}")


#: 兼容老名字（tests_summary_roll / 外部脚本按 _ensure_history_capacity 调用）
_ensure_history_capacity = ensure_history_capacity


async def maybe_roll_summary(st, *, store, brain, cfg, log) -> None:
    """压缩入口（带 per-群并发护栏）。

    锁放在 trigger 检查之后 -> 常见的「不够长」路径零开销、不建锁对象。
    """
    trig, keep = summary_window(cfg, store)
    ensure_history_capacity(st, trig, log)
    if len(st.history) < trig:
        return
    # 🔴 2026-12-08：历史无上限之后，"压缩一直失败 -> 越积越多"必须看得见。
    #    每 60 秒最多一条 WARN（每轮都打会刷屏），明说"继续保留、绝不丢"。
    _excess = len(st.history) - trig
    if _excess > 8:
        _now = time.time()
        _last = float(getattr(st, "_backlog_warned_at", 0.0) or 0.0)
        if _now - _last >= 60.0:
            try:
                st._backlog_warned_at = _now
            except Exception:                                # noqa: BLE001
                pass
            log.warning(f"[{st.label}] ⏳ 压缩积压：历史 {len(st.history)} 条"
                        f"（水位 {trig}，keep {keep}，超 {_excess} 条）—— 老消息继续保留、绝不丢；本轮重试压缩")
    async with _roll_lock(st.gid):
        await _roll_summary_locked(st, store=store, brain=brain, cfg=cfg, log=log)


async def _roll_summary_locked(st, *, store, brain, cfg, log) -> None:
    """对话变长时，把滑出窗口的早期部分压成备忘。

    两个好处：聊多久都不会忘掉前面聊过什么；prompt 不会随对话变长而膨胀。
    """
    trig, keep = summary_window(cfg, store)
    if len(st.history) < trig:
        return
    early = list(st.history)[: len(st.history) - keep]
    if not early:
        return
    # task-87 分段保留：最多 2 段；只把最老那段和新滑出的对话合并，最近那段原样保留。
    segs = [str(s).strip() for s in (getattr(st, "summary_segs", None) or [])
            if str(s or "").strip()]
    if not segs and str(getattr(st, "summary", "") or "").strip():
        segs = [str(st.summary).strip()]        # 兼容老的单段摘要
    new_seg = await brain.summarize_conversation(segs[0] if segs else "", early, group_id=st.gid)
    if not new_seg:
        return
    if len(segs) >= 2:
        segs = [new_seg, segs[1]]               # 最老那段 -> 新段；最近那段原样保留
    elif len(segs) == 1:
        segs = [segs[0], new_seg]               # 只有一段：老段留作更老的一段，新段补上
    else:
        segs = [new_seg]
    st.summary_segs = segs
    st.summary = "\n".join(segs)
    if store is not None:
        try:
            store.kv_set(f"conv_summary:{st.gid}", st.summary)
            store.kv_set(f"conv_summary_segs:{st.gid}", json.dumps(segs, ensure_ascii=False))
        except Exception:
            pass
    # 只弹「确实进过 early 的那些对象」（身份判定，不用数量）。
    _ids = {id(x) for x in early}
    _popped = 0
    while st.history and id(st.history[0]) in _ids:
        try:
            st.history.popleft()
        except IndexError:
            break
        _popped += 1
    if _popped != len(early):
        log.warning(f"[{st.label}] 压缩弹窗数与预期不符：弹了 {_popped} / early {len(early)}")
    # 🔴 2026-12-08：弹出之后把"新的历史"落库 —— 重启直接回放这份，不再猜配对。
    #    （弹出是唯一允许减少上下文的路径；这里写的就是弹出后的状态。）
    history_store.save(store, st.gid, st.history)
    log.info(f"[{st.label}] 🗜️ 对话已压缩成备忘（{len(st.summary)} 字，{len(segs)} 段），"
             f"保留最近 {len(st.history)} 条（{len(st.history) // 2} 轮）")
