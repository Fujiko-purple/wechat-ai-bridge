# -*- coding: utf-8 -*-
"""模型能力：内置能力表 / 优先级合并 / 错误分类 / 服务商命名（纯函数 · 无状态）。

从 llm/brain.py 原样搬出（2026-10-19 后端结构拆分）：
  · BUILTIN_MODEL_CAPS / builtin_caps   —— 内置能力表（长前缀优先）
  · _caps_error_kind / _TOOLS_REJECT_STATUS / _tools_reject_reason —— 400 能力分类
  · _strip_tools                        —— 去掉 tools / tool_choice（不原地改）
  · resolve_caps                        —— 手动 > 探测 > 内置 > 未知
  · _tool_caps_key / _prov_name         —— 内存表 / 日志用的键与名字

⚠️ 纯计算：不读写模块级可变全局；brain.py 保留同名 re-export。
"""
from llm.support.errors import _brief_err, _http_status


# 键是**模型名前缀**；匹配时**长前缀优先**（glm-5.3-flash 必须赢过 glm-5.3 和 glm-5）。
# **没写到的字段 = 不声明**（留 None，交给探测或保持未知）—— 别替用户脑补。
BUILTIN_MODEL_CAPS = [
    ("glm-5.3-flash", {"vision": True,  "tool_calls": True}, "实测收图"),
    ("glm-5.3",       {"vision": False, "tool_calls": True},
     "实测不收图：400 里 content.type 取值范围只有 text"),
    ("glm-4v",        {"vision": True},                      "4v = 视觉版"),
    ("qwen2-vl",      {"vision": True},                      "vl = 视觉版"),
    ("qwen-vl",       {"vision": True},                      "vl = 视觉版"),
    ("gpt-4o",        {"vision": True,  "tool_calls": True}, ""),
    ("claude",        {"vision": True,  "tool_calls": True}, ""),
    ("glm-5",         {"tool_calls": True},                  ""),
    ("glm-4",         {"tool_calls": True},                  ""),
    ("deepseek",      {"tool_calls": True},                  ""),
    ("gpt-",          {"tool_calls": True},                  ""),
]


def builtin_caps(model_id: str) -> dict:
    """按模型名前缀查内置表 -> {"vision"?,"tool_calls"?,"reasoning"?,"src":"builtin:<前缀>"}。

    没命中返回 {}（空 = 不声明任何东西，交给探测）。**长前缀优先**。
    """
    mid = (model_id or "").strip().lower()
    if not mid:
        return {}
    for prefix, caps, _note in sorted(BUILTIN_MODEL_CAPS, key=lambda x: -len(x[0])):
        if mid.startswith(prefix):
            out = dict(caps)
            out["src"] = "builtin:" + prefix
            return out
    return {}


def _caps_error_kind(text: str) -> str:
    """把报错文本分类成 image / tools / other。

    用途：400 时判断**到底哪项能力不被接受** —— 不能因为 400 就把三项全判 false。
    """
    t = (text or "").lower()
    if any(k in t for k in ("image", "vision", "modality", "content.type", "image_url",
                            "图片", "多模态")):
        return "image"
    # 2026-10-18：补上中文/厂商常见说法（pg-gemini 的通道报错就是中文
    # 「Playground 通道暂不支持 tools 声明」）——漏判就会白白把一次 400 当成故障换家。
    if any(k in t for k in ("tool", "function", "tool_choice", "tools 声明",
                            "工具调用", "工具调用能力", "函数调用")):
        return "tools"
    return "other"


def _strip_tools(kw: dict) -> dict:
    """去掉 tools / tool_choice（**不原地改**）—— 文本协议路径就用这份参数。"""
    return {k: v for k, v in (kw or {}).items() if k not in ("tools", "tool_choice")}


#: 这些状态码才可能是「参数不被接受」。400 是标准；422 是部分中转对未知参数的写法。
_TOOLS_REJECT_STATUS = (400, 422)


def _tools_reject_reason(e: BaseException) -> str:
    """这次失败是不是「这个渠道不接受 tools 声明」？是就返回错误摘要，否则空串。

    判据（**两个条件都满足**，避免误降级）：
      1. HTTP 状态是 400 / 422（网络错误 / 429 / 5xx 都不算 —— 那些是瞬时故障）；
      2. 错误文本被 _caps_error_kind 判成 tools（含 tools / function / 工具调用…）。
    """
    if _http_status(e) not in _TOOLS_REJECT_STATUS:
        return ""
    txt = _brief_err(e)
    return txt if _caps_error_kind(txt) == "tools" else ""


def resolve_caps(manual: dict, probed: dict, model_id: str) -> dict:
    """按优先级算出最终能力：**手动 > 探测 > 内置表 > 未知(None)**。

    manual / probed 形如 {"vision": True/False/None, ...}；返回同一形状 + "src"。
    """
    out: dict = {}
    src: dict = {}
    b = builtin_caps(model_id)
    for k in ("vision", "tool_calls", "reasoning"):
        m = (manual or {}).get(k)
        p = (probed or {}).get(k)
        if m is not None:
            out[k], src[k] = bool(m), "manual"
        elif p is not None:
            out[k], src[k] = bool(p), "probed"
        elif b.get(k) is not None:
            out[k], src[k] = bool(b[k]), "builtin"
        else:
            out[k], src[k] = None, "unknown"
    out["src"] = src
    return out


def _tool_caps_key(base_url, model) -> tuple:
    """内存表的键：地址 + 模型名（都归一化成小写、去尾斜杠）。

    ⚠️ **必须带地址**：同一个模型名在不同渠道下的能力可能完全不同
       （aistudio-cl 的 pg-gemini 拒 tools，别家同名模型未必）。
    """
    return (str(base_url or "").strip().rstrip("/").lower(),
            str(model or "").strip().lower())


def _prov_name(p: dict) -> str:
    """服务商的可读名字（没写 name 就用 base_url）—— 记账/日志都用它。"""
    p = p or {}
    return str(p.get("name") or p.get("base_url") or p.get("model") or "")
