# -*- coding: utf-8 -*-
"""掷骰子：文本 -> 命令的**纯函数**（无 IO、无网络、无随机、不 import 任何项目模块）。

锚定写法照抄 fun.py 的老规矩：**整串锚定** + 允许客套前缀/语气后缀。
这样"骰子多少钱一副""我昨天掷骰子输了"都不会命中。
"""
from __future__ import annotations

import re
from typing import Optional

_TRAIL = r"(?:吧|呀|啊|哦|噢|呗|嘛|了|啦|~|～|！|!|。|\.|，|,)*"
_POLITE = r"(?:帮我|给我|麻烦|请|我想|我要|我来|让我|来|求)*?"
_VERB = r"(?:掷|摇|丢|投|roll|r)?"
_MENTION = re.compile(r"^@\S+[\s,，:：]*")

# d20 / 掷d20 / 3d6 / 2d10
_NDM = re.compile(r"^" + _POLITE + _VERB + r"\s*(\d{1,2})?\s*[dD]\s*(\d{1,3})" + _TRAIL + r"$")
# 骰子 / 掷骰子 / 来个骰子 / 摇颗色子 / dice
_WORD = re.compile(r"^" + _POLITE + _VERB + r"\s*(?:一|1)?\s*(?:个|颗|次)?" +
                   r"(?:骰子|色子|dice)" + _TRAIL + r"$", re.I)

MAX_N = 10          # 一次最多几个骰子
MAX_FACES = 1000    # 最多几面


def clean(text: str) -> str:
    """去掉开头的 @某人（引用触发时 question 带 @）与首尾空白。"""
    return _MENTION.sub("", (text or "").strip()).strip()


def parse(text: str) -> Optional[dict]:
    """返回 {"n": 个数, "faces": 面数, "raw": 原始文本} 或 None。"""
    s = clean(text)
    if not s or len(s) > 24:            # 太长肯定不是命令
        return None
    m = _NDM.match(s)
    if m:
        n = int(m.group(1) or 1)
        faces = int(m.group(2))
        if 1 <= n <= MAX_N and 2 <= faces <= MAX_FACES:
            return {"n": n, "faces": faces, "raw": s}
        return None
    if _WORD.match(s):
        return {"n": 1, "faces": 6, "raw": s}
    return None
