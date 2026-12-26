# -*- coding: utf-8 -*-
"""回复分段 / 发送节奏纯函数（无状态）。

从 app/bot.py 原样搬出（2026-10-19 后端结构拆分）：
  · merge_parts_evenly —— 把 N 段均匀并成 max_n 条（不制造超长巨块）
  · split_reply_parts —— 按空行拆段 + reply_max_parts 安全阀（2026-10-19 第二阶段）
  · send_delays —— 「读消息+想一下 + 打字耗时」的等待序列（显式传参，可注入 rng）
  · with_mention —— 第一条是否加 @（纯字符串）
"""
import random
import re

_AT_PREFIX = "@"
_EMO_PREFIX_RE = re.compile(r"^\s*\[表情:[^\]]+\]\s*")

def _part_key(text: str) -> str:
    """发送前去重用的规范化段落 key。

    去掉段落开头的 [表情:...]（模型复读时经常只给第二份加这个前缀），
    再压平空白；正文本身不用于展示，只用于判断是否为同一段。
    """
    s = _EMO_PREFIX_RE.sub("", str(text or ""))
    return re.sub(r"\s+", " ", s).strip()


def dedupe_reply_parts(parts: list, *, min_chars: int = 20) -> list:
    """删除重复的段落块（保持第一次出现）。

    这不是针对某一句固定文案，而是通用的发送层防线：
      · A B A B -> A B
      · A B C A B C -> A B C
      · 足够长的 A A -> A
    短句（如“哈哈哈”）不按这个规则删，避免误伤正常重复语气。
    """
    vals = list(parts or [])
    if len(vals) < 2:
        return vals
    keys = [_part_key(v) for v in vals]
    out: list = []
    for i, raw in enumerate(vals):
        key = keys[i]
        if not key:
            out.append(raw)
            continue
        # 先找“从这里开始、和前面某处完全相同的连续块”。
        skip = False
        max_len = (len(vals) - i) // 2
        for n in range(max_len, 1, -1):
            block = keys[i:i + n]
            if any(block == keys[j:j + n] for j in range(0, i)):
                skip = True
                break
        if skip:
            continue
        # 单个长段落重复（只剩 A A 的情况）。
        if len(raw.strip()) >= int(min_chars) and key in keys[:i]:
            continue
        out.append(raw)
    return out


def merge_parts_evenly(parts: list, max_n: int) -> list:

    n = len(parts or [])
    if max_n is None or int(max_n) <= 0 or n <= int(max_n):
        return list(parts or [])
    k = int(max_n)
    out: list = []
    for i in range(k):
        lo = i * n // k                     # 余数摊到前面几组，长度最多差 1 段
        hi = (i + 1) * n // k
        out.append("\n\n".join(parts[lo:hi]))
    return out


def split_reply_parts(reply: str, max_parts=20) -> tuple:

    parts = [p.strip() for p in re.split(r"\n\s*\n", reply or "") if p.strip()] if reply else []
    parts = dedupe_reply_parts(parts)
    try:
        cap = int(max_parts)
    except (TypeError, ValueError):
        cap = 20
    before = len(parts)
    if cap > 0 and before > cap:
        parts = merge_parts_evenly(parts, cap)
    return parts, before


def send_delays(parts: list, *, delay_min: float, delay_max: float,
                cps: float = 9.0, cap: float = 6.0,
                burst_total_cap: float = 15.0, rng=None) -> tuple:
    """算每条发送前的等待秒数（防「秒回」特征 + 撑住总时长预算）。

    · 第一条 = 「读消息+想一下」随机 + 打字耗时，上限 cap（这是防秒回的关键）；
    · 第二条起 = 打字 + 一点停顿（0.8~2.0s，上限 3s 打字部分）；
    · 段数多时按比例压缩**后面**的间隔，第一条保持原样；每条至少 0.3s。

    返回 (delays, squeezed)：squeezed=True 表示触发了总预算压缩（调用方打日志用）。
    显式传参 + 可注入 rng（测试用固定序列）；不读任何全局配置。
    """
    rng = rng or random
    cps = max(1.0, float(cps))
    cap = float(cap)
    delays: list = []
    for i, part in enumerate(parts or []):
        think = rng.uniform(float(delay_min), float(delay_max))
        if i == 0:
            delays.append(min(think + len(part) / cps, cap))
        else:
            # 连发第二条起：像人接着补一句 —— 不再"读消息"，只算打字 + 一点停顿
            delays.append(min(len(part) / cps, 3.0) + rng.uniform(0.8, 2.0))
    budget = float(burst_total_cap)
    squeezed = False
    _rest = sum(delays[1:])
    if len(delays) > 1 and budget > 0 and delays[0] + _rest > budget and _rest > 0:
        _k = max(0.0, budget - delays[0]) / _rest
        delays = [delays[0]] + [max(0.3, d * _k) for d in delays[1:]]
        squeezed = True
    return delays, squeezed


def with_mention(part: str, speaker: str, reply_with_at: bool) -> str:
    """第一条回复加 @提问人（配置 reply_with_at 关掉就不加；已带 @ 不重复加）。"""
    if reply_with_at and speaker and not str(part or "").startswith(_AT_PREFIX):
        return "@%s %s" % (speaker, part)
    return part
