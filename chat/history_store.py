# -*- coding: utf-8 -*-
"""chat/history_store.py —— 每群对话历史（st.history）的落库与回放。

为什么单独一个模块（2026-12-08 用户拍板：**压缩之外任何路径都不许丢老消息**）
==========================================================================
原来重启后靠「猜配对」从 messages 表反推问答：把机器人那条回复的**前一条**别人的
消息当成「问题」。群里回复要 30~120 秒，中间只要有人插一句话，恢复出来的问题就换成
了那句插话（真问题丢了）；机器人没回的消息也会整段消失。

现在改成**写时落库、读时回放**：
  · chat/turn_finish.py 每次往 st.history 追加问答后写一份；
  · app/summary_roll.py 压缩成功、弹出老消息之后再写一份（弹出是唯一允许减少上下文的路径）；
  · app/bot.py::restore_history 优先回放这份；没有（老数据/首次升级）才退回旧的猜配对逻辑。

键：`history:<群id>`；值：JSON 数组，每项只保留契约里的 {role, content, ts}。

纪律：**绝不截断内容**（宁可 kv 变大也不丢）；任何异常都不抛 —— 落库失败顶多退回
旧的恢复逻辑，绝不能影响回复/压缩本身。
"""
from __future__ import annotations

import json
import logging

log = logging.getLogger("history_store")

#: kv 键前缀（每群一份）
KEY_PREFIX = "history:"

#: 写失败只告警一次（每轮都告警会刷屏；但静默失败就是这次的病的根源，不能不报）
_WARNED = {"save": False, "load": False}


def key(gid) -> str:
    return KEY_PREFIX + str(gid or "")


def _entry(item) -> dict | None:
    """一条 history 记录 -> 落库形状；形状不对返回 None（跳过，不塞垃圾）。"""
    if not isinstance(item, dict):
        return None
    role = str(item.get("role") or "")
    if role not in ("user", "assistant"):
        return None
    content = item.get("content")
    if content is None:
        return None
    try:
        ts = int(item.get("ts") or 0)
    except (TypeError, ValueError):
        ts = 0
    return {"role": role, "content": str(content), "ts": ts}


def save(store, gid, entries) -> bool:
    """把整份历史写进 kv；成功 True。**绝不抛**（失败只意味着退回旧恢复逻辑）。"""
    if store is None or not str(gid or ""):
        return False
    try:
        rows = [r for r in (_entry(x) for x in (entries or [])) if r is not None]
        store.kv_set(key(gid), json.dumps(rows, ensure_ascii=False))
        return True
    except Exception as exc:                                     # noqa: BLE001
        if not _WARNED["save"]:
            _WARNED["save"] = True
            log.warning("历史落库失败（本轮起退回旧的恢复逻辑，回复不受影响）：%s: %s",
                        type(exc).__name__, exc)
        return False


def load(store, gid) -> list:
    """读回整份历史；没有/坏了都返回 []（**绝不抛**，调用方据此退回旧恢复逻辑）。"""
    if store is None or not str(gid or ""):
        return []
    try:
        raw = store.kv_get(key(gid), "")
    except Exception as exc:                                     # noqa: BLE001
        if not _WARNED["load"]:
            _WARNED["load"] = True
            log.warning("历史读取失败（退回旧的恢复逻辑）：%s: %s", type(exc).__name__, exc)
        return []
    if not raw:
        return []
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [r for r in (_entry(x) for x in data) if r is not None]


__all__ = ["KEY_PREFIX", "key", "save", "load"]
