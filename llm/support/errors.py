# -*- coding: utf-8 -*-
"""LLM 调用异常 / 错误摘要 / 空响应诊断（纯函数 · 无模块级可变状态）。

从 llm/brain.py 原样搬出（2026-10-19 后端结构拆分）：
  · _TTFBTimeout / _TotalTimeout / _EmptyResponse —— 三种自造异常
  · _brief_err / _http_status / _brief_error      —— 错误文本 / HTTP 状态提取
  · _is_timeout / _retryable                      —— 超时 / 瞬时错误判定
  · _msg_shape / _empty_diag                      —— 空响应诊断（只记结构，不记内容）

⚠️ 本模块不做 IO、不读写任何模块级可变全局；brain.py 保留同名 re-export。
"""
import asyncio

from openai import APIConnectionError, APIStatusError, APITimeoutError


class _TTFBTimeout(TimeoutError):
    """首字节超时：请求发出去了，但 ttfb_timeout 秒内**一个 chunk 都没来**。

    继承 TimeoutError -> _is_timeout() 认为是超时 -> task-84 的策略自动生效：
    **不在同家重试**，直接换下一家（这才是"秒级故障转移"）。
    ⚠️ 请求已经发出去了，**可能已经在计费** —— 所以失败也要记账（token 未知）。
    """


class _TotalTimeout(TimeoutError):
    """总时长超时：首字节来了，但整段生成超过了 request_timeout。

    ⚠️ 同样可能已经花掉一部分 token（拿不到 usage）—— 如实记成「未知」，不编数字。
    """


def _brief_err(e: BaseException) -> str:
    """取错误里最有信息量的一小段文本（400 的 body 常常在 message 里）。"""
    parts = [str(e)]
    body = getattr(e, "body", None)
    if body is not None:
        parts.append(str(body))
    return " ".join(parts)[:600]


def _http_status(e: BaseException) -> int | None:
    """从异常里取 HTTP 状态码（openai 的 APIStatusError / httpx 的 response 都认）。

    取不到返回 None —— **None 不等于 400**：网络错误不能当"能力不被接受"处理。
    """
    for obj in (e, getattr(e, "response", None)):
        st = getattr(obj, "status_code", None)
        if st is None:
            continue
        try:
            return int(st)
        except (TypeError, ValueError):
            continue
    return None


def _is_timeout(e: BaseException) -> bool:

    return (isinstance(e, (APITimeoutError, asyncio.TimeoutError, TimeoutError,
                           _TTFBTimeout, _TotalTimeout))
            or "timeout" in type(e).__name__.lower()
            or "timed out" in str(e).lower())


def _retryable(e: BaseException) -> bool:

    if _is_timeout(e):
        return False
    if isinstance(e, _EmptyResponse):
        return True
    if isinstance(e, APIStatusError):
        sc = int(getattr(e, "status_code", 0) or 0)
        return sc in (408, 409, 429) or sc >= 500
    return isinstance(e, APIConnectionError)


class _EmptyResponse(RuntimeError):
    """空响应：带完整诊断 + 那个 resp（记账要用它的 token —— 钱已经花了）。

    做成异常是为了让"空响应"走和其它失败一样的换家路径，同时把诊断带去记账。
    """

    def __init__(self, diag: str, resp=None):
        super().__init__(diag)
        self.diag = diag
        self.resp = resp


def _msg_shape(msg) -> str:

    try:
        d = None
        if isinstance(msg, dict):
            d = msg
        else:
            for attr in ("model_dump", "to_dict", "dict"):
                fn = getattr(msg, attr, None)
                if callable(fn):
                    try:
                        d = fn()
                        break
                    except Exception:      # noqa: BLE001
                        d = None
            if not isinstance(d, dict):
                d = dict(vars(msg)) if hasattr(msg, "__dict__") else {}
        if not d:                          # 连 __dict__ 都没有 -> 退回 dir()（只留公开属性名）
            names = [k for k in dir(msg) if not k.startswith("_")][:20]
            return "keys=[" + ", ".join(names) + "]"
        parts = []
        for k, v in d.items():
            if v is None:
                parts.append(f"{k}=None")
            elif isinstance(v, str):
                parts.append(f"{k}=str({len(v)})")
            elif isinstance(v, (list, tuple)):
                parts.append(f"{k}=list({len(v)})")
            elif isinstance(v, dict):
                parts.append(f"{k}=dict({len(v)})")
            else:
                parts.append(f"{k}={type(v).__name__}")
        return "keys=[" + ", ".join(parts) + "]"
    except Exception as e:                 # noqa: BLE001 - 诊断绝不能把主流程带崩
        return f"keys=(读取失败：{e})"


def _empty_diag(resp) -> str:
    r"""空响应的**完整诊断** —— 下次再出现"空响应"，一眼看出是思维链吃光还是模型真没吐。

    带上：finish_reason / prompt_tokens / completion_tokens / reasoning_content 长度 /
    有没有 tool_calls。task-70：用户明确要求"空响应的信息也要记录到用量统计"。
    """
    try:
        ch = resp.choices[0]
        msg = ch.message
        u = getattr(resp, "usage", None)
        pt = int(getattr(u, "prompt_tokens", 0) or 0)
        ct = int(getattr(u, "completion_tokens", 0) or 0)
        finish = str(getattr(ch, "finish_reason", "") or "")
        rc = (getattr(msg, "reasoning_content", None)
              or getattr(msg, "reasoning", None) or "")
        tc = getattr(msg, "tool_calls", None) or []
        if finish == "length" and ct > 0:
            why = "疑似思维链吃光预算（调大 max_tokens 或降 reasoning_effort）"
        elif finish == "length":
            why = "被 max_tokens 截断（且没吐出正文）"
        elif finish == "stop" and ct <= 20:
            why = "模型真的没吐内容（finish=stop 且几乎没输出）"
        elif finish == "stop" and ct > 20:

            # 只能靠后面 keys 里的字段长度看出来（见 _msg_shape）
            why = (f"finish=stop 但 content 空、却出了 {ct} 个 token"
                   f" -> 看后面 keys 里哪个字段把它装走了（可能是不标准字段/我们没解析的结构）")
        elif finish == "content_filter":
            why = "被内容安全策略拦了"
        else:
            why = "未知原因"
        tail = ""
        last = getattr(resp, "_last_chunk", None)
        if last is not None:
            # 流式（task-91）：假 resp 的 message 是我们自己拼的，光看它看不出"最后那块长什么样"
            # -> 把最后一个 chunk 的 delta 结构也记上（排查"思考吃光"仍然靠它）
            delta = getattr(last, "delta", None) or last
            tail = " | 末块:" + _msg_shape(delta)
        return (f"空响应（finish={finish or '?'}, 入={pt}, 出={ct}, "
                f"reasoning={len(str(rc))} 字, tool_calls={len(tc)}）-> {why} | {_msg_shape(msg)}"
                + tail)
    except Exception as e:                     # noqa: BLE001 - 诊断本身绝不能把主流程带崩
        return f"空响应（诊断信息读取失败：{e}）"


def _brief_error(e: BaseException) -> str:
    """把异常翻译成一眼看得懂的中文 —— 故障转移的日志是给用户看的。"""
    name = type(e).__name__
    text = str(e) or ""
    low = text.lower()
    if "空响应（" in text:
        return text          # 已经是完整诊断（finish/出多少 token/reasoning 多少字），原样用
    if "空响应" in text:
        return "空响应（模型没吐出内容）"
    if isinstance(e, _TTFBTimeout):
        # task-126：**要和使用户看到的用量明细一致** —— 这种是"连上了但太慢"，
        # 该去给这家/这个模型配长 ttfb_timeout，而不是当成"服务商挂了"。
        return "首字节超时（连上了但太慢 -> 给这家/这个模型配长 ttfb_timeout）"
    if isinstance(e, _TotalTimeout):
        return "总时长超时（生成太久）"
    if "timeout" in name.lower() or "timed out" in low or "timeout" in low:
        return "超时"
    if "connection" in name.lower() or "connect" in low:
        # task-126：与"首字节超时"区分开 —— 这种是**压根没连上**（DNS/拒绝/TLS），
        # 不用改超时，去查地址/网络；而且有 connect_timeout(默认5s) 兜底，秒级失败。
        return "连不上（DNS/连接被拒/TLS —— 不是慢，别改超时）"
    # 🔴 2026-11-25：**别把 403 一律当「密钥无效」**。403 至少有三种完全不同的意思，

    #    「Region not supported」，我照着「密钥无效」查了半天；另一批是 Cloudflare 1010）。

    code = _http_status(e)
    if code == 401 or "401" in text or "unauthorized" in low or "invalid api key" in low:
        return "密钥无效（401）"
    if code == 403 or "403" in text:
        if ("region" in low or "not supported" in low or "unsupported country" in low
                or "location is not supported" in low):
            return "地区不支持（403 Region not supported -> 换出口/节点，不是密钥问题）"
        if "1010" in text or "cloudflare" in low:
            return "被 Cloudflare 拦（403 / error 1010 —— 换客户端指纹或出口）"
        return "被拒（403 —— 看 body：鉴权/风控/地区，别只看状态码）"
    if code == 429 or "429" in text or "rate limit" in low or "too many requests" in low:
        return "被限流"
    if code in (500, 502, 503, 504) or any(c in text for c in ("500", "502", "503")) or "server error" in low:
        return "服务端错误"
    return name

def error_record(e: BaseException, *, log: bool = False) -> str:

    brief = _brief_error(e)
    raw = " ".join(str(e or "").split())
    if not raw or raw in brief:
        return brief
    limit = 120 if log else 200
    if len(raw) > limit:
        raw = raw[:limit] + "…"
    return "%s｜%s: %s" % (brief, type(e).__name__, raw)
