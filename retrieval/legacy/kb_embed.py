# -*- coding: utf-8 -*-
r"""知识库向量**编码文本**的唯一出处（2026-10-03）。

🔴 为什么单独一个模块：**拼法必须只有一处**（"两个源"是本项目最恨的坑）。
   · 批量建索引：`build_index.py --kind knowledge` -> `store.index_candidates`
   · 增量补编码：`bot.py` 的 `loop_index` -> `store.index_candidates`
   两条路本来就共用 `index_candidates`；但"content 截前多少字"原来**写死在 store.py 里
   （content[:200]）**。抽到这里之后：长度只有一个来源（config.yaml），两条路自动一致。

⚠️ 只作用于 kind='knowledge'。message / block 的编码文本一个字都不动
   （message = speaker + '：' + content，block = 整块 text，都定义在 store.py 里）。

历史 —— 为什么从 200 提到 900：
   知识库单条正文动辄 1000+ 字（《云帆纪行》分块后每片 ~1200 字），只编码前 200 字 ->
   用户问的内容落在**后 800 字**、又是**换了说法**的时候，语义腿根本没看到那段文本，
   召不回（字面腿还能救，但要词一样）。900 与分块粒度对齐。

⚠️ 配置是**启动时读一次**（和 config.yaml 其它配置一致）—— 改了 `kb_embed_chars`
   要**重启机器人**增量编码才用新值；存量向量还得重算一次（tools/reembed_kb.py）。
"""
from __future__ import annotations

import logging
from pathlib import Path
from legacy_paths import CONFIG_PATH as _CONFIG_PATH

log = logging.getLogger("kb_embed")

DEFAULT_CHARS = 900                      # config.yaml 缺 retrieve.kb_embed_chars 时的代码兜底
CONFIG_PATH = _CONFIG_PATH

_cache: list = []                        # [从 config 读到的值]（读一次）
_override: list = []                     # [显式 set 的值]（测试 / 一次性脚本用）


def kb_embed_chars() -> int:
    """编码长度（字）。优先级：set_kb_embed_chars() > config.yaml > DEFAULT_CHARS。

    读不到 / 读坏了 **一律回落 DEFAULT_CHARS**（绝不因为配置缺失就让编码变成 0 字 ——
    那等于把语义腿整个关掉，而且是静默的）。非正整数的配置值会打 WARNING。
    """
    if _override:
        return _override[0]
    if _cache:
        return _cache[0]
    n = DEFAULT_CHARS
    try:
        import yaml
        if CONFIG_PATH.is_file():
            cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
            raw = (cfg.get("retrieve") or {}).get("kb_embed_chars")
            if raw is not None:
                try:
                    iv = int(raw)
                except (TypeError, ValueError):
                    iv = -1
                if iv > 0:
                    n = iv
                else:
                    log.warning("retrieve.kb_embed_chars=%r 不是正整数，回落到默认 %d", raw, n)
    except Exception as e:                                   # noqa: BLE001 - 配置坏了不能炸编码
        log.warning("读 retrieve.kb_embed_chars 失败，用默认 %d：%s", n, e)
    _cache[:] = [n]
    return n


def set_kb_embed_chars(n) -> int:
    """显式钉住长度（测试 / 一次性脚本用）。传 None 清掉覆盖 -> 重新读 config。"""
    _override.clear()
    _cache.clear()
    if n is not None:
        v = int(n)
        if v <= 0:
            raise ValueError("kb_embed_chars 必须是正整数，收到 %r" % (n,))
        _override[:] = [v]
    return kb_embed_chars()


def encode_text(category, title, content) -> str:
    """知识库条目的编码文本 = **要送去编码的那条文本本身**（category + title + content 的前 N 字）。

    🔴 `.strip()` 必须在**这里**：store.index_candidates 交出去的本来就带 strip
       （`"text": text.strip()`），脚本/工具自己拼的时候漏掉 strip 就会编出**另一套向量**
       （category 为空时开头多一个空格、正文末尾的换行没去掉）—— 那正是「两个源」。
       把唯一拼法连同 strip 一起放在这个函数里，调用方拿到什么就编什么。
    ⚠️ category 前缀是**既有行为**（一直如此），本次**只改截断长度**、不动字段顺序 ——
       缩小影响面；title 仍然在 content 之前（章节名 / 作品名是语义腿的强锚点）。
    """
    return ("%s %s %s" % (category or "", title or "",
                          (content or "")[:kb_embed_chars()])).strip()


if __name__ == "__main__":   # 手动看一眼：python kb_embed.py
    print("config :", CONFIG_PATH)
    print("chars  :", kb_embed_chars())
    print("示例   :", repr(encode_text("云帆纪行", "第 14 章", "字" * 1200)[-40:]))
