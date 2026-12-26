# -*- coding: utf-8 -*-
"""LLM 工具的**说明覆盖层**（2026-10-05 用户要求：所有工具调用提示词可在网页改）。

🔴 **唯一接入点 = `web_tools()` 的出口**（tools/web_tools.py 末尾那段循环）——
   将来任何**绕过**它自己拼 tool schema 的地方都**不受覆盖层管**（`save_memory` 就是活例子：
   它的可改部分是「记忆标准」）。新工具请一律走 web_tools() 出口。

设计要点（刻意**不做**的事，避免变成负债）：
  · **只管「说明」**：不动参数 schema（那是协议契约，改坏了工具直接调用失败）✗；
  · **不统一执行**：执行留在各自模块（learn 写库有幂等语义 / web_tools 只读联网）——
    硬塞一个 dispatcher 会破坏分层；
  · **默认文案不搬到这里**：各工具把自己的默认传进来 `desc_for(name, default)` ——
    这样默认值只有一个源（谁的工具谁写），注册表只负责「文件覆盖 > 默认」这一层 ✓。

文件：data/tool_desc.json（{"web_search": "…", …}）
  · 缺键 / 文件不存在 -> 用默认（**行为与加这个功能之前逐字一致** ✓）；
  · 值为空串 -> 视为「删掉这个覆盖」= 回默认（清空保存的语义 ✓）；
  · 坏 JSON -> 只 warning，全按默认（记账式旁路，绝不影响回复 ✗）。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from legacy_paths import DATA_DIR

log = logging.getLogger("bot")

DESC_PATH = DATA_DIR / "tool_desc.json"      # wechat-ai-bot/data/tool_desc.json

#: 哪些工具**允许**用户在网页改说明。save_memory 不在这里 —— 它的可改部分是「记忆标准」（人设页第二张卡），
#: 已经有一个源了，再来一个就是两个源（会漂移）。
#: 🔴 中-4（2026-10-05 复审）：这份名单和 web_tools() 的出口是**两个源**，会静默漂移
#:    （新工具忘加白名单 -> 卡片静默少一个框）。裁决权归测试：
#:    tests/pipeline/test_tool_desc.py 硬断言 set(EDITABLE) == {web_tools() 出口里的工具名}，
#:    **唯一的豁免 = CONDITIONAL 里写明的条件工具**（理由见下），别再加没写理由的例外。
#: 🔴 2026-10-06（用户要求：只留 web_search 一个联网工具）：天气 / 热搜的**工具定义已从
#:    tools/web_tools.py 的 build_tools() 里摘掉**，这两个名字**必须同时从这里删掉** ——
#:    否则 ① ⑦ 那条「两个源不许漂移」立刻红；② /api/tool_desc 会把它们当「可改但没挂上」
#:    报给前端（not_mounted 假提示，用户会以为还有这两个工具）。
EDITABLE = ("web_search",)

#: EDITABLE 里**允许当前不出现在 web_tools() 返回里**的：条件挂载工具。
#: 理由：web_search 只在 ai.search.enabled=true 时才挂（见 web_tools.py 出口的那个 if）——
#:   关着时 /api/tool_desc 的 items 里没有它，但说明**仍可改**（改的是文件覆盖，等它挂回来就生效）；
#:   接口会在 not_mounted / mounted=false 里注明，所以不算「静默漂移」。
CONDITIONAL = ("web_search",)


def _load() -> dict:
    """读覆盖表；读不到 / 坏 JSON -> {}（全用默认，不抛）。**每轮现读**（保存即生效）。"""
    try:
        data = json.loads(DESC_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as e:                                    # noqa: BLE001
        log.warning("读 %s 失败（全用默认说明）：%s", DESC_PATH.name, e)
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str) and v.strip()}


def desc_for(name: str, default: str) -> str:
    """生效说明 = json 覆盖(data/tool_desc.json) > 出厂基线(defaults/tool_desc/<name>.md) > 代码默认。

    🔴 2026-10-06：中间多一层「出厂基线」——【同步到出厂】（用户设计）要能把当前认可版写为
       新基线；写 .py 代码 = 让管理台改代码，不允许，所以基线必须是文件。首次由代码默认自动播种。
       每轮现读：保存/同步下一次请求即生效。
    """
    ov = _load().get(str(name))
    if ov:
        return ov
    from prompts import prompt_files
    return prompt_files.read_baseline("tool_desc/" + str(name) + ".md", str(default or ""))


def sync_baseline(name: str, text: str) -> dict:
    """【同步到出厂】：把 text 写为该工具的新出厂基线，并删掉 json 覆盖（状态最干净）。"""
    name = str(name or "")
    if name not in EDITABLE:
        raise ValueError("这个工具不允许改说明：%s" % (name or "(空)"))
    t = str(text or "")
    if not t.strip():
        raise ValueError("同步的内容不能为空")
    from prompts import prompt_files
    prompt_files.write_baseline("tool_desc/" + name + ".md", t)
    save(name, "")                       # 删 json 覆盖 -> 生效文本回落到刚写的新基线
    return {"name": name, "custom": False, "length": len(t)}


def overridden() -> dict:
    """当前被改过的工具 -> {名字: 覆盖文本}（给接口/卡片标来源用）。"""
    return _load()


def save(name: str, text: str) -> dict:
    """写一个工具的说明；text 为空 = **删掉这个覆盖**（回默认）。**只允许 EDITABLE 里的名字**。"""
    name = str(name or "")
    if name not in EDITABLE:
        raise ValueError("这个工具不允许改说明：%s" % (name or "(空)"))
    data = _load()
    text = str(text or "").strip()
    if text:
        data[name] = text
    else:
        data.pop(name, None)
    DESC_PATH.parent.mkdir(parents=True, exist_ok=True)
    if data:
        DESC_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        DESC_PATH.unlink(missing_ok=True)      # 没覆盖了 -> 文件也删掉（等于回到出厂）
    return {"name": name, "custom": bool(text), "length": len(text)}
