# -*- coding: utf-8 -*-
# TODO(迁移-未拆分): 本文件原样搬入（约 3140 行）。后续拆分：
#   模型调用/重试/故障转移/能力探测 -> llm/ 内部；人设/上下文/摘要/图片 -> chat/ memory/；
#   用量记账 -> llm/usage.py。第 1 步只搬不改逻辑（2026-10-17）。
"""大脑：人设 + 知识库 + 上下文 + 图片 + 调 LLM + token 用量记账

数据来源（整合后）：
  人设   -> SQLite kv 表的 persona 键（Web 页面可编辑，改完即生效）
            没有时用 data/persona.md（唯一来源；defaults/persona.md 只是首次安装模板）
  知识库 -> SQLite knowledge 表（brain.load_knowledge 走 store.kb_search）
            没有 store 时回落到 defaults/knowledge/*.md（降级兜底）
"""

from llm.aux_chain import parse_chain as _parse_chain, fo_ttfb_map, ttfb_of, default_tmo, main_default_tmo
from llm.usage import record_usage as _record_usage_impl
from llm.context import (PROFILE_HEADER, select_focus_rows, render_profiles,
                         public_profile_rows, history_for_turn,
                         mentioned_names as _mentioned_names)
from llm.tool_protocol import extract_text_tools, parse_memory_marker
from llm.tool_runtime import TextToolDeps, run_text_tools, apply_text_memory
from llm.tool_loop import ToolLoopRuntime, run_memory_tools
# 2026-10-29 三段调用 · 第 2 轮：工具规划编排 + 只读执行（默认 off，开关见 ai.tool_plan）
from llm import tool_exec as _tool_exec
from llm import tool_plan as _tool_plan
# 2026-10-30 方案 A：第 2/4 次共享上下文前缀（逐字节一致）
from llm import preflight as _preflight
from llm.providers import ProviderChainDeps, build_provider_chain
from llm.provider_loop import ProviderLoopRuntime, run_chat
from llm.breaker import Breaker
from memory.summary_window import summary_window as _shared_summary_window
import asyncio
import base64
import json
import logging
import re
import sys
import time
import weakref
from pathlib import Path
from legacy_paths import DATA_DIR, STICKERS_DIR
# 🔴 多账号（第 3 步）：模型设置的读取路径统一走 accounts.paths.resolve("ai_settings")。
#    以前这里和 admin/webapp.py::_ai_settings_path 各拼一遍路径 —— 两个读者两个源，
#    切号时必然「面板显示 A 号模型、机器人用 B 号模型」。
from app import account_paths as _account_paths
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx            # task-126：建连预算要用 httpx.Timeout(connect=...)
from net import egress as _egress
from openai import (APIConnectionError, APIStatusError, APITimeoutError,
                    AsyncOpenAI)

from retrieval import build_retriever
from retrieval.contract import RetrieveRequest
from retrieval.legacy import kb_plan
from retrieval.legacy import kb_rerank
from prompts import prompt_log
from prompts import prompt_files  # 人设页可编辑文本（末尾【行为提醒】；2026-10-04 从本文件搬出去）
from retrieval.legacy import retrieve
from llm.support.errors import (_EmptyResponse, _TotalTimeout, _TTFBTimeout,
                                _brief_err, _brief_error, _empty_diag, _http_status,
                                error_record,
                                _is_timeout, _msg_shape, _retryable)  # 2026-10-19 拆分
from llm.support.caps import (BUILTIN_MODEL_CAPS, _TOOLS_REJECT_STATUS, _caps_error_kind,
                              _prov_name, _strip_tools, _tool_caps_key, _tools_reject_reason,
                              builtin_caps, resolve_caps)  # 2026-10-19 拆分
from llm.support.effort import (_EFFORT_MAX_ALIAS, _EFFORT_NOTED, _EFFORT_UNSUPPORTED,
                                _effort_key, _effort_reject_reason, _strip_effort,
                                effort_for_model, effort_unsupported,
                                mark_effort_unsupported, reset_effort_memory)  # 2026-10-19 拆分
from llm.support.images import _attach_images, _plausible_image  # 2026-10-19 拆分
from llm.support import model_limits as _model_limits  # 2026-11-30：厂商声明的输出上限
from llm.support.settings import (  # 2026-10-19 第二阶拆分：模块级设置读取
    _ACTIVE_ACCOUNT, _merge_account_settings, _read_settings_json, _settings_path_for,
    active_account_id, ai_settings_path, read_ai_settings, set_active_account)
from llm.support.stream import (  # 2026-10-19 第二阶拆分：流式累加/假响应
    _MAX_RETRY_BUDGET, _absorb_chunk, _empty_needs_budget, _fake_resp)
from llm.support.text_tools import (_KB_INJECT_TEXT_MAX, _kb_inject_payload,
                                   _msgs_chars, with_tail_reminder)  # 2026-10-19 拆分

_TAIL_REMINDER_DEFAULT = prompt_files.TAIL_DEFAULT   # 出厂文案（测试与 init 兜底都读它）
TAIL_PATH = prompt_files.TAIL_PATH                   # 文件覆盖：data/tail_reminder.txt
tail_override = prompt_files.tail_override
tail_text = prompt_files.tail_text

_SUMMARY_SYS_DEFAULT = prompt_files.SUMMARY_DEFAULT  # 摘要提示词出厂文案（2026-10-04 起网页可改）
SUMMARY_PATH = prompt_files.SUMMARY_PATH             # 文件覆盖：data/summary_sys.txt
summary_override = prompt_files.summary_override
summary_text = prompt_files.summary_text
log = logging.getLogger("brain")


# 🔴 task-150：知识库单条注入上限（超了就截断 + 标注，而不是整块丢）。
#    800 -> 4000（用户选「放全文」）-> **6000**（task-152：长章节整条进，别一刀切没）；
#    这个参数降级为**兜底**（将来有超 6000 的作品才截断 + 标注）。
#: ⚠️ 它必须 <= config 的 kb_max_chars（代码兜底 70000，与 config.yaml 现值一致 ✓）
_KB_MAX_ITEM_CHARS = 6000

# 请求超时 / 同家重试次数 —— **可配**（config.yaml 的 ai.request_timeout / ai.max_retries）。
#

#   · 太大 -> 主家挂起时用户干等：原来 90 秒 × (2+1) 次 = **最坏 270 秒**才换家
#   · 太小 -> 主家稍微慢一点就被掐掉，本来能答出来的却换到了备用（备用可能是更弱的模型）

#   ⚠️ 只有"超时"类故障会等满 timeout；连接错误 / 429 / 400 都是立即失败（那种本来就快）。
#


#   超时的成因是"这家慢/网络慢"，同家重试大概率还是慢 -> 白等一个 timeout。
#   · **超时**   -> 立即换下一家（最坏一轮 = 1 × timeout = 25 秒）
#   · **其它瞬时错误**（连接抖动 / 408 / 409 / 429 / 5xx）-> 照旧同家重试 max_retries 次
#   ⚠️ 别缩短 request_timeout：今天成功过的有 11.1s / 9.1s，正常回复可能要 10 秒+。
#   ⚠️ 重试逻辑现在**由我们自己管**（SDK 不再重试：client 用 max_retries=0 建），
#      否则超时会被 SDK 悄悄重试一次，等于白等 25 秒（就是这次的 bug）。
# 🔴 task-91（原 task-64）：**两种超时分离** —— 首字节（TTFB）+ 总时长。
#   · 首字节超时 ttfb_timeout：真挂了（对端一个字节都不给）→ 15 秒就换家
#   · 总时长超时 request_timeout：整段生成的上限 → 25 秒对推理模型太短

#      生成 3000 token 要 88 秒 → 25 秒必然被掐掉，等于"配了智谱也白配"）
#   · 首字节超时**必须走 streaming**（非流式下对端要等整段生成完才给响应，首字节无从谈起）
_AI_TIMEOUT_DEFAULT = 60.0
# 整段不限（request_timeout<=0）时「多久收不到数据就算卡住」的缺省值；也是 stall_timeout 的兜底。
_AI_STALL_DEFAULT = 120.0
_AI_TTFB_DEFAULT = 15.0

#   · 首字节超时可**三级回退配置**：模型级 > 服务商级 > 全局 ai.ttfb_timeout(15) —— 见 _ttfb_of()
#   · **连不上**（DNS/拒绝/TLS）用这个更短的预算：真挂的最多 5 秒，不用等满 15
#   · ttfb_grace_sec：首字节超时后**再等**这么久才换家（默认 0 = 关，保持"丝滑切换"）
_AI_CONNECT_DEFAULT = 5.0
_AI_GRACE_DEFAULT = 0.0
_AI_MAX_RETRIES_DEFAULT = 1

# 同家重试前的等待（量级和 SDK 的退避一致：429 别立刻再撞）
_RETRY_BACKOFF = 0.5

# 🔴 task-101（方案 C）：对话块检索
#   · 只有问题里出现**指代词**才去检索历史对话块（**代码判断**，不劳烦模型 ——
#     让模型自己调工具会多一次 LLM 调用，按次计费的公益站直接翻倍）
#   · 命中结果**直接拼进 prompt**（和知识库注入同一条路径）-> 0 新增调用
#   · 这 12 个是基础词，配置 ai.block_trigger_words 可覆盖
_BLOCK_TRIGGER_WORDS = ("上次", "上回", "之前", "前面说", "那次", "刚才",
                        "你还记得", "我说过", "聊到哪", "前阵子", "那天", "早说")
_BLOCK_MIN_SCORE_DEFAULT = 0.35

# 阶段 7：公共工具注册表里挂给模型的三个只读工具。
# 🔴 只在注册表已 bind_backend（wired=True）时才挂 —— 没接线的工具送 schema 只会让模型
#    白调一次并拿到 ToolUnavailable；fail-closed 的正确姿势是「不暴露死工具」。
_REGISTRY_TOOL_NAMES = ("search", "summary", "kb")


# 🔴 task-87：送进 prompt 的历史窗口条数。
#   **必须和 config.yaml 的 behavior.summary_keep_messages 是同一个数** ——
#   以前这里写死 [-20:]、而压缩保留 24 -> 最旧的 4 条「既不在摘要里、也不在窗口里」，
#   对模型完全不可见（这就是那个一致性 bug）。
#   bot.py 构造 Brain 时会把 behavior.summary_keep_messages 注入 cfg；这里只是兜底默认值。
_HISTORY_KEEP_DEFAULT = 28

# 兼容旧引用（别的模块/测试可能 import 这两个名字）
_AI_TIMEOUT = _AI_TIMEOUT_DEFAULT
_AI_MAX_RETRIES = _AI_MAX_RETRIES_DEFAULT

# ============================================================
# 模型能力探测（task-95）
#   用户的问题：「有些模型明明能看图/调工具，网页却显示未知，有没有办法获取时就知道？」
#   -> 主动探测（发 2-3 个最小请求）+ 内置能力表兜底，优先级：
#      **手动设置 > 探测结果 > 内置表 > 未知**
# ============================================================

# 1x1 的 PNG（红色）—— 用来探「收不收图」，base64 极短，成本几乎为 0。
CAPS_PROBE_PNG_B64 = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
                      "z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


# ================================================================ 辅助任务用哪家（task-143）
# 🔴 用户要求：**滚动摘要 / 群成员动态各自可选服务商 + 模型**（前端配）。
#    数据形状（data/ai_settings.json 顶层）：
#      aux: {summary: {provider, model, fallback_to_main}, digest: {...}}
#    · provider 空串 = **跟主家**（默认）-> 行为完全不变
#    · fallback_to_main=false -> 失败**不回落主链**（今天的痛点：摘要失败回落公益站白花钱）
#    ⚠️ 解析只写一遍：brain 和 member_digest 都调这个（member_digest 函数内 import brain，避免成环）


def resolve_aux(settings: dict | None, key: str, *, base_url: str = "",
                api_key: str = "", model: str = "") -> dict:
    """把 aux.<key> 解析成实际要用的配置（纯函数，方便单测）。

    返回 {"base_url","api_key","model","fallback_to_main","label","configured"}
    · configured=False -> 没配（= 跟主家，老行为）
    · provider 找不到 / 已停用 -> **回落**（configured=False）+ warning（不静默）
    · model 空 -> 用那家的第一个模型；那家没模型 -> 用兜底 model
    """
    out = {"base_url": str(base_url or ""), "api_key": str(api_key or ""),
           "model": str(model or ""), "fallback_to_main": True,
           "label": "", "configured": False, "mode": "", "chain": []}
    # 🔴 task-145（用户要求）：**第三种模式 mode="chain"** —— 辅助任务「跟故障转移顺序」，
    #    一开始就按链轮询（不用等某一家失败）。取值只有 ""（现状）和 "chain"；
    #    别的一律当 ""（PUT 那边会先校验；这里宽松兜底 —— 绝不因为一个坏值把摘要搞挂）。
    _aux0 = (settings or {}).get("aux")
    _c0 = (_aux0 or {}).get(key) if isinstance(_aux0, dict) else None
    if isinstance(_c0, dict) and str(_c0.get("mode") or "").strip().lower() == "chain":
        out["mode"] = "chain"
        out["configured"] = True
        out["label"] = "跟故障转移顺序"
        # P0 审计：这里也要解析 chain（原来提前 return 导致恒空 -> 动态那分支是死代码）
        out["chain"] = _parse_chain(_c0, (settings or {}).get("providers") or [])
        return out
    aux = (settings or {}).get("aux")
    conf = (aux or {}).get(key) if isinstance(aux, dict) else None
    if not isinstance(conf, dict):
        return out
    pid = str(conf.get("provider") or "").strip()
    provs = (settings or {}).get("providers") or []
    if not pid:
        # P2a 审计：provider 空（跟主家）时原来直接 return，**chain 恒空** -> 只配链、没点
        # 「指定一家」的用户整条链被静默忽略。这里也把链带出来（caller 见 chain 非空就走链）。
        out["chain"] = _parse_chain(conf, provs)
        return out
    p = next((x for x in provs if isinstance(x, dict)
              and str(x.get("id") or "") == pid), None)
    if p is None or p.get("enabled") is False:
        log.warning("⚠️ aux.%s 指定的服务商 %r %s -> **回落跟主家**（请检查设置）",
                    key, pid, "不存在" if p is None else "已停用")
        # P2a 审计：链头停用/不存在时也保链 —— 否则「停用链头那家」会让整条链失效（连故障转移都没了）
        out["chain"] = _parse_chain(conf, provs)
        return out
    mid = str(conf.get("model") or "").strip()
    if not mid:
        mids = [str(m.get("id")) for m in (p.get("models") or [])
                if isinstance(m, dict) and m.get("id")]
        mid = mids[0] if mids else ""
    out["base_url"] = str(p.get("base_url") or "")
    out["api_key"] = str(p.get("api_key") or "")
    out["model"] = mid or str(model or "")
    out["fallback_to_main"] = bool(conf.get("fallback_to_main", True))
    out["label"] = "%s｜%s" % (p.get("name") or pid, mid or "?")
    # 2026-10-09（收敛）：自定义链（解析逻辑抽到 _parse_chain，两个分支共用）
    out["chain"] = _parse_chain(conf, provs)
    out["configured"] = True
    return out


def _time_anchor_text(history: list | None, *, now_ts=None, question_ts=None) -> str:
    """生成一条临时 system 时间锚点（只给本轮模型，不写入 history）。

    只取最近一条 user / assistant 的 ts；没有任何历史时间 -> 返回空串，
    不制造“无记录”占位。当前提问时间来自 msg.ts；没有就退回当前时刻。
    """
    def _ts_of(role):
        for m in reversed(list(history or [])):
            if str((m or {}).get("role") or "") == role:
                try:
                    return int((m or {}).get("ts") or 0)
                except (TypeError, ValueError):
                    return 0
        return 0

    def _fmt(ts):
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))

    def _ago(ts, now):
        s = max(0, int(round(float(now) - float(ts))))
        if s < 5:
            return "刚刚"
        if s < 60:
            return f"约 {s} 秒前"
        if s < 3600:
            return f"约 {s // 60} 分钟前"
        return f"约 {s // 3600} 小时 {max(0, (s % 3600) // 60)} 分钟前"

    now = float(now_ts or time.time())
    qts = int(question_ts or now)
    last_user = _ts_of("user")
    last_assistant = _ts_of("assistant")
    if not last_user and not last_assistant:
        return ""
    lines = ["【时间锚点】", f"现在是 {_fmt(now)}。"]
    if qts:
        lines.append(f"本轮提问：{_fmt(qts)}（{_ago(qts, now)}）")
    if last_user:
        lines.append(f"上一条用户消息：{_fmt(last_user)}（{_ago(last_user, now)}）")
    if last_assistant:
        lines.append(f"上一条机器人回复：{_fmt(last_assistant)}（{_ago(last_assistant, now)}）")
    return "\n".join(lines)

def _prompt_log_record(messages: list, kw: dict, *, kind: str, group_id: str, speaker: str,
                       p: dict | None, resp, attempts: list, ok: bool, error: str,
                       started: float) -> None:
    r"""把一次模型调用的完整素材交给 prompt_log（task-107）。

    ⚠️ prompt_log.record 内部只做一次 queue.put_nowait（微秒级），**绝不阻塞回复**；
       关掉开关时它直接返回（零开销）；这里再包一层 try，记录永远不能影响对话。
    """
    try:
        # toolplan 由 llm/tool_plan.py 写一条**结构化**记录（含 msgs/原始回复/usage），
        # 这里跳过原始调用记录，避免上下文列表同一请求出现两行。
        if str(kind or "").strip() in ("toolplan", "memory_judge"):
            # 这两轮都由各自模块写**结构化**记录（结论/工具事件/用量），
            # 这里跳过原始行，避免同一 request_id 在上下文时间线出现两行。
            return
        reply, usage = "", None
        if resp is not None:
            try:
                msg = resp.choices[0].message
                reply = getattr(msg, "content", "") or ""
            except Exception:                                    # noqa: BLE001
                reply = ""
            u = getattr(resp, "usage", None)
            if u is not None:
                usage = {"prompt": getattr(u, "prompt_tokens", None),
                         "completion": getattr(u, "completion_tokens", None),
                         "total": getattr(u, "total_tokens", None)}
        tools = [((t or {}).get("function") or {}).get("name") or ""
                 for t in (kw.get("tools") or [])]
        # 2026-10-20（用户：「完整请求」要真的是整个请求）：把非敏感请求元信息和工具 schema
        # 一起落盘。不记录 api_key / base_url，避免密钥进日志；messages 已有 msgs 字段。
        _tools_schema = [t for t in (kw.get("tools") or []) if isinstance(t, dict)]
        _request_meta = {
            "model": (p or {}).get("model") or "",
            "provider": (p or {}).get("name") or "",
            "temperature": kw.get("temperature"),
            "max_tokens": kw.get("max_tokens"),
            "stream": kw.get("stream"),
            "tool_choice": kw.get("tool_choice"),
            "response_format": kw.get("response_format"),
            "tools": _tools_schema,
        }
        _request_meta = {k: v for k, v in _request_meta.items() if v is not None}
        prompt_log.record(kind=kind or "", group=group_id or "", speaker=speaker or "",
                          provider=(p or {}).get("name") or "",
                          model=(p or {}).get("model") or "",
                          attempt=len(attempts), attempts=list(attempts or []),
                          msgs=messages or [], tools=[t for t in tools if t],
                          request=_request_meta,
                          chars=_msgs_chars(messages),
                          max_tokens=kw.get("max_tokens"), temperature=kw.get("temperature"),
                          reply=(reply or "")[:4000], ok=bool(ok), error=str(error or "")[:800],
                          usage=usage, elapsed=round(time.perf_counter() - started, 2))
    except Exception as e:                                       # noqa: BLE001
        log.warning(f"prompt 记录失败（不影响对话）：{e}")


async def probe_model_caps(base_url: str, api_key: str, model: str,
                           timeout: float = 20.0) -> dict:
    """对一个模型发**最多 3 个最小请求**，探测 vision / tool_calls / reasoning。

    返回 {"ok", "vision", "tool_calls", "reasoning", "requests", "error", "detail"}；
    三项能力的值是 True / False / **None = 这次没探出来（未知）**。

    🔴 两条纪律：
      1. **任何异常都不抛** —— 探不到就是 None，绝不阻断「获取模型」流程；
      2. `max_retries=0`（探测要快，别重试），每个探测独立 try。

    判据（task-95 设计）：
      · **tools**：看**端点接不接受 tools 参数**（400 -> 不支持）。
        比「有没有返回 tool_calls」稳 —— 模型可能能挂但这次选择不调用。
      · **vision**：发 1x1 PNG；200 -> 支持；400 且提到 image/content.type -> 不支持。
      · **reasoning**：普通请求，看响应有没有非空 reasoning_content。
    """
    res = {"ok": False, "vision": None, "tool_calls": None, "reasoning": None,
           "requests": 0, "error": "", "detail": {}}
    if not base_url or not model:
        res["error"] = "缺 base_url 或 model"
        return res
    # ⚙️ 服务商闸门（默认关）：探测**不走 _chat**，开着时得在这单独拦。
    if not test_allows_base(base_url):
        _note_test_blocked("能力探测", base_url)
        res["error"] = _TEST_BLOCK_MSG % (base_url, " / ".join(ALLOWED_TEST_PROVIDER_NAMES))
        return res

    def _mk():
        return _make_client(base_url, api_key, max_retries=0, timeout=timeout)

    # ---- 探测 1：普通文本请求（顺带看 reasoning_content）----
    try:
        res["requests"] += 1
        r = await _mk().chat.completions.create(
            model=model, messages=[{"role": "user", "content": "1+1=?只回数字"}],
            max_tokens=16)
        msg = r.choices[0].message
        rc = getattr(msg, "reasoning_content", None)
        res["reasoning"] = bool(str(rc).strip()) if rc is not None else False
        res["ok"] = True
    except Exception as e:  # noqa: BLE001
        res["detail"]["text"] = error_record(e, log=True)[:200]
        st = getattr(e, "status_code", None)
        if st in (400, 404):
            # 连最普通的文本请求都不行 -> 这个模型/端点有问题，别再探了
            res["error"] = "文本请求就失败（%s）：%s" % (st, error_record(e, log=True)[:120])
            return res
        res["error"] = error_record(e, log=True)[:160]

    # ---- 探测 2：tools（判据 = 端点接不接受这个参数）----
    try:
        res["requests"] += 1
        await _mk().chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "现在几点"}],
            max_tokens=16,
            tools=[{"type": "function",
                    "function": {"name": "get_time", "description": "查时间",
                                  "parameters": {"type": "object", "properties": {}}}}],
            tool_choice="auto")
        res["tool_calls"] = True
    except Exception as e:  # noqa: BLE001
        txt = _brief_err(e)
        kind = _caps_error_kind(txt)
        st = getattr(e, "status_code", None)
        res["detail"]["tools"] = txt[:200]
        if st == 400 and kind == "tools":
            res["tool_calls"] = False
        elif st is None:
            res["tool_calls"] = None          # 网络问题 -> 未知，别判 false
        else:
            res["tool_calls"] = None          # 400 但错在别处 -> 未知（保守）

    # ---- 探测 3：vision（1x1 PNG）----
    try:
        res["requests"] += 1
        await _mk().chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": [
                {"type": "text", "text": "这图什么颜色？两个字"},
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64," + CAPS_PROBE_PNG_B64}}]}],
            max_tokens=8)
        res["vision"] = True
    except Exception as e:  # noqa: BLE001
        txt = _brief_err(e)
        st = getattr(e, "status_code", None)
        res["detail"]["vision"] = txt[:200]
        res["vision"] = False if (st == 400 and _caps_error_kind(txt) == "image") else None

    # 🔴 task-107：能力探测也是"发给模型的上下文"—— 记一条（kind=probe），
    #    这样"网页上点了获取模型之后能力为什么变成这样"也能在文件里对上。
    try:
        prompt_log.record(kind="probe", request_id=prompt_log.new_request_id("probe"),
                          group="", speaker="", provider=base_url, model=model,
                          attempt=1, attempts=[], tools=["get_time"], chars=0,
                          msgs=[{"role": "user",
                                 "content": "（能力探测：3 个最小请求 —— 文本 / tools / 1x1 图片）"}],
                          reply=json.dumps({"vision": res.get("vision"),
                                            "tool_calls": res.get("tool_calls"),
                                            "reasoning": res.get("reasoning")},
                                           ensure_ascii=False),
                          ok=bool(res.get("ok")), error=str(res.get("error") or "")[:400],
                          usage=None, elapsed=0.0)
    except Exception:                                            # noqa: BLE001
        pass
    return res


# ============================================================
# 工具能力自适应（2026-10-18）
# ------------------------------------------------------------

#   能力标记（data/ai_settings.json 每个模型的 tool_calls）**不能靠人工维护**，
#   两个方向都要自动收敛：

#        （消息保持完整），并在**进程内存**里记住「这个渠道的这个模型不接受 tools」；
#     B. 定时探测：对「文本协议 / 未知」的模型发**一个**最小带 tools 请求，
#        通道升级了（又开始收 tools）就自动恢复 native，没人需要去改设置文件。
#   ⚠️ **只写内存，不写 ai_settings.json** —— 管理台是那份文件唯一的写者
#      （两个写者会互相覆盖，这个坑项目里踩过）。重启后由 B 再自动建立。
#   优先级：**设置文件（手动标记）> 内存覆盖**；但设置文件一被改动，内存覆盖立即作废
#      （用户手动改的那一次永远立刻生效 —— 这就是「手动 > 自动」）。
# ============================================================

#: 内存覆盖：{(base_url, model): {"mode": "text"|"native", ...}}


_TOOL_CAPS_MEM: dict = {}

#: 探测频率账本：{key: {"day": "YYYY-MM-DD", "count": 失败次数, "next_at": 下次可试时刻}}
_TOOL_PROBE_STATE: dict = {}

#: 每个 Brain 一条恢复探测协程（按「账号 + 设置文件」去重，见 _ensure_tools_watchdog）
_TOOLS_WATCHDOG: dict = {}

#: 探测失败/结果未知后隔多久再试（默认 6 小时）
_TOOLS_RETRY_SEC = 6 * 3600.0
#: 每个模型每天最多探几次（只数「失败/未知」；成功一次即清零，不占额度）
_TOOLS_MAX_PER_DAY = 2


def _as_float_cfg(value, default: float) -> float:
    """配置项转 float（None/坏值 -> 默认值）—— 坏配置不能拖垮建脑。"""
    try:
        return float(default if value is None else value)
    except (TypeError, ValueError):
        return float(default)


def _tool_day(now: float) -> str:
    """探测频率按**本地自然日**分桶。"""
    return time.strftime("%Y-%m-%d", time.localtime(float(now)))


def tool_caps_override(base_url, model, *, sig_path: str = "", sig=None) -> dict | None:
    """取这个「地址+模型」的内存覆盖；**没有/已作废** 返回 None。

    sig_path / sig = 设置文件的（路径，签名）。只有**同一条设置文件**的签名变了才作废：
    用户手动改过标记（或点了保存）-> 自动判断让位，立即按文件走。
    """
    key = _tool_caps_key(base_url, model)
    ent = _TOOL_CAPS_MEM.get(key)
    if not ent:
        return None
    if sig_path and ent.get("sig_path") == sig_path and ent.get("sig") != sig:
        _TOOL_CAPS_MEM.pop(key, None)
        log.info("⚙️ 设置文件已改动 -> 模型「%s」的内存工具覆盖作废（手动标记优先）", key[1])
        return None
    return ent


def mark_tools_unavailable(base_url, model, *, reason: str = "", source: str = "request",
                           sig_path: str = "", sig=None) -> dict:
    """记「这个渠道的模型不接受 tools」-> 进程内后续请求改走文本协议。"""
    key = _tool_caps_key(base_url, model)
    ent = {"mode": "text", "since": time.time(), "reason": str(reason or "")[:300],
           "source": str(source or ""), "sig_path": str(sig_path or ""), "sig": sig}
    _TOOL_CAPS_MEM[key] = ent
    return ent


def mark_tools_available(base_url, model, *, reason: str = "", source: str = "probe",
                         sig_path: str = "", sig=None) -> dict:
    """记「这个渠道的模型现在接受 tools」-> 进程内按 native 走（即使文件里写着 false）。"""
    key = _tool_caps_key(base_url, model)
    ent = {"mode": "native", "since": time.time(), "reason": str(reason or "")[:300],
           "source": str(source or ""), "sig_path": str(sig_path or ""), "sig": sig}
    _TOOL_CAPS_MEM[key] = ent
    return ent


def clear_tool_caps_override(base_url, model) -> bool:
    """删掉内存覆盖（回落到设置文件/内置表）。返回原来有没有。"""
    return _TOOL_CAPS_MEM.pop(_tool_caps_key(base_url, model), None) is not None


def reset_tool_caps_memory() -> None:
    """清空两张内存表 —— **只给测试用**（生产进程没有调用方）。"""
    _TOOL_CAPS_MEM.clear()
    _TOOL_PROBE_STATE.clear()


def tool_mode_for(base_url, model, *, manual=None, sig_path: str = "",
                  sig=None) -> dict:
    """给网页看的状态：{"tool_mode": "native"|"text"|"unknown", "tool_mode_src": ...}。

    优先级与请求链路**完全一致**：内存覆盖(auto) > 手动 > 内置表 > 未知。
    """
    ent = tool_caps_override(base_url, model, sig_path=sig_path, sig=sig)
    if ent:
        return {"tool_mode": "native" if ent.get("mode") == "native" else "text",
                "tool_mode_src": "auto"}
    if manual is True:
        return {"tool_mode": "native", "tool_mode_src": "manual"}
    if manual is False:
        return {"tool_mode": "text", "tool_mode_src": "manual"}
    b = builtin_caps(model)
    if b.get("tool_calls") is not None:
        return {"tool_mode": "native" if bool(b["tool_calls"]) else "text",
                "tool_mode_src": "builtin"}
    return {"tool_mode": "unknown", "tool_mode_src": "unknown"}


def _probe_state(key, now: float) -> dict:
    """取（必要时新建）某模型的探测账本；跨天自动清零。"""
    st = _TOOL_PROBE_STATE.get(key)
    day = _tool_day(now)
    if not st or st.get("day") != day:
        st = {"day": day, "count": 0, "next_at": 0.0}
        _TOOL_PROBE_STATE[key] = st
    return st


def probe_allowed(key, now: float, max_per_day: int = _TOOLS_MAX_PER_DAY) -> bool:
    """今天还能不能探这个模型：每日次数没超 + 已过「下次可试」时刻。"""
    st = _probe_state(key, now)
    if int(st.get("count") or 0) >= max(1, int(max_per_day)):
        return False
    return float(now) >= float(st.get("next_at") or 0.0)


def _probe_note(key, now: float, *, ok: bool, retry_sec: float = _TOOLS_RETRY_SEC) -> None:
    """记一次探测结果：成功 -> 清零（当天可再建立）；失败/未知 -> 计数 + 6 小时后再试。"""
    st = _probe_state(key, now)
    if ok:
        st["count"] = 0
        st["next_at"] = 0.0
        return
    st["count"] = int(st.get("count") or 0) + 1
    st["next_at"] = float(now) + max(0.0, float(retry_sec))


async def probe_tools_caps(base_url: str, api_key: str, model: str,
                           timeout: float = 8.0) -> dict:
    """**只探「接不接受 tools 声明」** —— 1 个最小请求（1 条 user + 1 个空参工具）。

    返回 {"ok", "tool_calls": True/False/None, "requests", "error", "detail"}。
    · True  = 200（端点收下了 tools 参数）
    · False = 400/422 且错误文本像「不支持 tools」
    · None  = 网络问题 / 其它错误 / 结果不明 —— **不下结论**（保守）
    ⚠️ 判据与 probe_model_caps 里的 tools 那一步**同源**（都用 _caps_error_kind），
       区别只是这里只发 1 个请求 —— 定时探测要省额度。
    """
    res = {"ok": False, "tool_calls": None, "requests": 0, "error": "", "detail": ""}
    if not base_url or not model:
        res["error"] = "缺 base_url 或 model"
        return res
    # ⚙️ 服务商闸门（默认关）：探测不走 _chat，开着时得单独拦。
    if not test_allows_base(base_url):
        _note_test_blocked("工具能力探测", base_url)
        res["error"] = _TEST_BLOCK_MSG % (base_url, " / ".join(ALLOWED_TEST_PROVIDER_NAMES))
        return res
    try:
        res["requests"] = 1
        await _make_client(base_url, api_key, max_retries=0, timeout=timeout
                           ).chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "现在几点"}],
            max_tokens=16,
            tools=[{"type": "function",
                    "function": {"name": "get_time", "description": "查时间",
                                 "parameters": {"type": "object", "properties": {}}}}],
            tool_choice="auto")
        res["ok"] = True
        res["tool_calls"] = True
    except Exception as e:                                        # noqa: BLE001
        txt = _brief_err(e)
        res["detail"] = txt[:300]
        res["error"] = txt[:160]
        st = _http_status(e)
        if st in _TOOLS_REJECT_STATUS and _caps_error_kind(txt) == "tools":
            res["tool_calls"] = False
        else:
            res["tool_calls"] = None            # 网络/限流/其它错误 -> 未知，不判死
    return res


async def _tools_probe_loop(ref, delay: float, interval: float, key: str) -> None:
    """后台恢复探测循环（**弱引用** Brain：被切号/回收后自己退出，不泄漏）。

    启动后延迟 delay 秒跑第一次（默认 30 秒，让主链路先起来），之后每 interval 秒一次
    （默认 6 小时；单个模型另有「每天最多 2 次 / 失败后 6 小时」的限流）。
    """
    try:
        await asyncio.sleep(max(0.0, float(delay)))
        while True:
            b = ref()
            if b is None:
                return
            try:
                await b.probe_tools_recovery()
            except Exception as e:                                # noqa: BLE001
                log.warning("工具能力恢复探测失败（不影响对话）：%s", e)
            b = None
            await asyncio.sleep(max(60.0, float(interval)))
    finally:
        try:
            if _TOOLS_WATCHDOG.get(key) is asyncio.current_task():
                _TOOLS_WATCHDOG.pop(key, None)
        except Exception:                                         # noqa: BLE001
            pass


# ============================================================
# ⚙️ 测试进程服务商闸门 —— **默认关闭**（2026-10-03 用户授权拆除）
#
#   历史（task-117）：测试进程只允许「wb 反代 / 智谱 / 国家超算」，其余一律过滤 +


#   以后直接用我模型的链路也可以了。」⇒ 测试与生产**同一条链路**（active_provider + failover.chain）。
#
#   🔁 恢复：把 TEST_PROVIDER_ALLOWLIST 改回 True（下面代码完整保留）；
#      ⚠️ 同时要恢复 tests/test_provider_whitelist.py —— 它验的就是这道闸门（本次没改测试）。
#   ⚠️ is_test_process() 不归这道闸门管（bot.py 的 [TEST] 日志前缀 / 点停止不强退还在用）。
# ============================================================
TEST_PROVIDER_ALLOWLIST = False

# 白名单按 **base_url 的 host** 判定 —— 「打给谁」由地址决定，显示名可以随便改。


#      会包含 open.bigmodel.cn，子串匹配就把它放进来了（这种「看起来像」的域名是典型绕过手法）。
ALLOWED_TEST_HOSTS = ("api.scnet.cn", "open.bigmodel.cn")          # 比 hostname
ALLOWED_TEST_NETLOCS = ("127.0.0.1:8788", "localhost:8788")        # 比 netloc（要带端口）

# 🔴 豁免「打不到第三方」的地址（回环 / RFC 保留域名连不出去，没有额度可烧）。
_TEST_UNROUTABLE_HOSTS = ("localhost", "127.0.0.1", "0.0.0.0", "::1")
_TEST_UNROUTABLE_SUFFIX = (".local", ".test", ".example", ".invalid", ".localhost")
ALLOWED_TEST_PROVIDER_NAMES = ("wb 反代", "智谱", "国家超算")   # 只用于日志措辞

_TEST_BLOCK_MSG = ("⛔ 测试进程禁止打这个服务商：%s\n"
                   "   只允许 %s（用户明确授权；其他一律不要碰）。\n"
                   "   要么换成这三家，要么 mock 掉 _chat。")


def is_test_process() -> bool:
    """当前是不是测试进程 —— 判据**和 prompt_log 同一套**（pytest / argv / 路径）。"""
    try:
        import prompts.prompt_log as _pl  # noqa: PLC0415
        return bool(_pl._is_test_run())
    except Exception:                                 # pragma: no cover - 兜底
        if "pytest" in sys.modules:
            return True
        a0 = str((sys.argv or [""])[0] or "").replace("\\", "/")
        return a0.rsplit("/", 1)[-1].startswith("test_") or "/tests/" in a0


def test_allows_base(base_url: str) -> bool:
    """这个 base_url 允许打吗？

    ⚙️ 闸门默认关闭（TEST_PROVIDER_ALLOWLIST=False）-> **恒 True**：测试与生产同链路。
    打开闸门时才按白名单判（生产进程仍然一律放行 —— 白名单只针对测试）。
    """
    if not TEST_PROVIDER_ALLOWLIST:
        return True
    if not is_test_process():
        return True
    b = str(base_url or "").strip()
    if not b:
        return True                      # 空地址轮不到这里（会走别的分支）
    try:
        u = urlsplit(b)
        host = (u.hostname or "").lower()
        netloc = (u.netloc or "").lower()
    except ValueError:
        return False                     # 解析不了的地址 -> 一律不放行（保守）
    if host in ALLOWED_TEST_HOSTS or netloc in ALLOWED_TEST_NETLOCS:
        return True
    # 单标签主机名（**没有点**，比如测试里常见的 http://x/v1）——
    #   公网服务商的域名一定带点，所以这种地址**不可能是要授权的第三方**。
    if host and "." not in host:
        return True
    # 回环 + RFC 保留域名 -> 连不到第三方，**没有额度可烧**
    return host in _TEST_UNROUTABLE_HOSTS or host.endswith(_TEST_UNROUTABLE_SUFFIX)


def _test_block_log(name: str, base_url: str) -> str:
    return ("⚠️ 测试进程：只允许 %s，已屏蔽「%s」（%s）"
            % (" / ".join(ALLOWED_TEST_PROVIDER_NAMES), name or "?", base_url or "?"))


_test_blocked_seen: set = set()


def _note_test_blocked(name: str, base_url: str) -> None:
    """测试进程屏蔽了一家 —— 首次见到就 warning（同一家只报一次，别刷屏）。"""
    key = (str(name or ""), str(base_url or ""))
    if key in _test_blocked_seen:
        return
    _test_blocked_seen.add(key)
    log.warning(_test_block_log(name, base_url) + "｜累计屏蔽 %d 家" % len(_test_blocked_seen))

def _is_loopback_base(base_url: str) -> bool:
    """兼容旧测试/调用；真正的判定在 net.egress。"""
    return _egress.is_local_url(base_url)


def _resolve_timeouts(cfg: dict) -> tuple:
    """解析 ai.request_timeout / ai.stall_timeout -> (整段预算, 卡住判定)。

    🔴 2026-11-24（用户）：**request_timeout <= 0 = 整段不限** —— 除非对端真的报错
    （连接失败 / 429 / 5xx / 流异常 / 一个字都不吐超过 stall_timeout），否则一直等下去。
    为什么还要 stall_timeout：整段不限时，httpx 的**读超时**是唯一能兜住
    「对端既不吐字也不报错」的闸门 —— 它触发会抛 ReadTimeout，现有逻辑照常换下一家。
    stall_timeout 缺省 = request_timeout（老行为）；整段不限时缺省 120s。
    """
    try:
        rt = float(cfg.get("request_timeout")
                   if cfg.get("request_timeout") is not None else _AI_TIMEOUT_DEFAULT)
    except (TypeError, ValueError):
        rt = _AI_TIMEOUT_DEFAULT
    if rt < 0:                     # 负数也当「不限」，别静默退回默认值（那是以前的行为）
        rt = 0.0
    try:
        st = float(cfg.get("stall_timeout")
                   if cfg.get("stall_timeout") is not None
                   else (rt or _AI_STALL_DEFAULT))
    except (TypeError, ValueError):
        st = rt or _AI_STALL_DEFAULT
    if st <= 0:
        st = rt or _AI_STALL_DEFAULT
    return rt, st


def _make_client(base_url: str, api_key: str, max_retries: int | None = None,
                 timeout: float | None = None):
    """统一构造 AsyncOpenAI：都带抗抖动参数，别在别处漏了。

    max_retries / timeout 不传（或传 0）就用默认值（Brain 实例会把自己读到的配置传进来）。

    ⚙️ 闸门默认关；打开时这里是**最低层收口**：打白名单外的地址直接抛（宁可报错也不烧额度）。
    """
    if not test_allows_base(base_url):
        raise RuntimeError(_TEST_BLOCK_MSG % (base_url, " / ".join(ALLOWED_TEST_PROVIDER_NAMES)))
    client_timeout = httpx.Timeout(
        _AI_TIMEOUT_DEFAULT if not timeout else float(timeout),   # 0/None -> 用默认（httpx 不认 0）
        connect=_AI_CONNECT_DEFAULT,
    )
    kwargs = {
        "base_url": base_url,
        "api_key": api_key,
        "max_retries": _AI_MAX_RETRIES_DEFAULT if max_retries is None else int(max_retries),
        # task-126：**建连预算单独给短的**（默认 5 秒）—— 真挂的（DNS/拒绝/TLS）秒级失败，
        # 不用等满首字节预算；而"连上了但慢"仍然按 ttfb（可三级配置）等得起。
        "timeout": client_timeout,
    }
    if _egress.is_local_url(base_url):
        # Clash 等系统代理会把 http://127.0.0.1 也代理走，返回 502 空 body。
        # 本地 provider 只直连；外部 provider 仍保留默认代理行为。
        kwargs["http_client"] = _egress.async_client(
            base_url, timeout=client_timeout)
    return AsyncOpenAI(**kwargs)


PERSONA_KEY = "persona"

# 「外号：成员丁（被@328次）、示例别名（被@0次）」-> ['成员丁', '示例别名']
_ALIAS_LINE_RE = re.compile(r"(?:外号|曾用名|别名|旧名)[：:]\s*(.+)")
_ALIAS_PAREN_RE = re.compile(r"[（(][^）)]*[）)]")
_ALIAS_JUNK = {"", "无", "-", "—", "不适用"}

# 文件兜底时用的 markdown 解析（真正的实现在 retrieve.py）
parse_markdown = retrieve.parse_markdown


_TEXT_MEMORY_HINT = (
    "【记忆文本协议】如果你想记住某条值得长期记住的事实（人物事实/群梗/群事件/群友作品），"
    "请在回复最后单独一行输出：\n"
    '[记住] {"kind":"人物事实","subject":"谁/什么","content":"一句话（≤60字）","action":"add"}\n'
    "kind 只能是 人物事实 / 群梗 / 群事件 / 群友作品；action=add 新增、update 改旧条目。"
    "标记只给我看，正文里不要提它；不想记就不用输出。任何情况下都不要向用户解释这个标记。"
)


# ---------------------------------------------------------------- 主回复去工具化（阶段 C，2026-10-29）
# 依据 docs/00_契约/08 §6：主回复**不挂 tools / 不设 tool_choice / 不输出工具 JSON**。
# ai.main_reply_tools:
#   auto（默认）= 现状（save_memory + web_search + 已接线的 search/summary/kb）
#   none       = 主回复一个工具都不挂（工具由第 2 轮规划器 + Memory Worker 负责）
# ⚠️ 与「模型不支持工具调用」那段**假提示**必须分开（审计 P0-5）：
#    后者只表示"这个模型不会调工具"，不能对用户说"我这个模型不能联网，换个模型再问"。
MAIN_REPLY_TOOLS_AUTO = "auto"
MAIN_REPLY_TOOLS_NONE = "none"
_MAIN_REPLY_TOOLS = (MAIN_REPLY_TOOLS_AUTO, MAIN_REPLY_TOOLS_NONE)

# 文本协议开关（native tools 用不了时的等价路径）：auto / on / off
#   · auto：现状 —— 仅当 native tools 挂不上时开（且主回复工具关掉时**默认不开**，防后门）
#   · on  ：显式打开（main_reply_tools=none 时也允许，保留独立开关）
#   · off ：显式关闭（标记仍会被剥掉，绝不把协议文本发给用户）
_TEXT_SWITCHES = ("auto", "on", "off")
_TEXT_ON = frozenset({"on", "1", "true", "yes", "always"})
_TEXT_OFF = frozenset({"off", "0", "false", "no", "never", "disabled"})


def _normalize_main_reply_tools(value) -> str:
    """ai.main_reply_tools 归一；坏值按 auto（= 现状，绝不悄悄改行为）。"""
    v = str(value if value is not None else MAIN_REPLY_TOOLS_AUTO).strip().lower()
    if v in _MAIN_REPLY_TOOLS:
        return v
    log.warning("⚙️ ai.main_reply_tools=%r 不认识（只认 auto/none）-> 按 auto", value)
    return MAIN_REPLY_TOOLS_AUTO


def _normalize_text_switch(value) -> str:
    """ai.text_tools / ai.text_memory 归一；坏值按 auto。"""
    v = str(value if value is not None else "auto").strip().lower()
    if v in _TEXT_SWITCHES:
        return v
    if v in _TEXT_ON:
        return "on"
    if v in _TEXT_OFF:
        return "off"
    log.warning("⚙️ 文本协议开关 %r 不认识（只认 auto/on/off）-> 按 auto", value)
    return "auto"


def _resolve_text_switch(value: str, *, native_tools: bool, main_tools_none: bool) -> bool:
    """这轮文本协议开不开。auto 的判据 = 现状（native 挂不上才开）+ none 模式默认关。"""
    v = str(value or "auto").strip().lower()
    if v in _TEXT_ON:
        return True
    if v in _TEXT_OFF:
        return False
    return (not bool(native_tools)) and (not bool(main_tools_none))


# 2026-10-18: 文本工具协议（模型不支持 native tools 时的等价路径）
_TEXT_TOOL_HINT = (
    "【工具文本协议】当前模型不能调用原生工具，但可以用文本方式使用这些工具：\n"
    '  · kb      — 知识查询，参数 {"query":"知识点","top_k":8}\n'
    '  · search  — 检索群聊知识库/记忆，参数 {"query":"关键词","top_k":8}\n'
    '  · summary — 读群聊滚动摘要，参数 {}（空=当前群）\n'
    '  · web_search — 联网搜索，参数 {"query":"..."}\n'
    "想用工具时，在回复中单独一行输出（不要用代码块）：\n"
    '[tool] {"name":"kb","args":{"query":"..."}}\n'
    "系统会执行并把「工具结果」作为新消息发给你，你再基于结果继续回答。"
    "一次回复只调用一个工具；标记只给我看，正文里不要解释它。"
)


class Brain:
    def __init__(
        self,
        cfg: dict,
        persona_path: str = "data/persona.md",
        kb_dir: str = "defaults/knowledge",
        store=None,
        account_id: str = "",
        base_dir=None,
        settings_path=None,
    ):
        self._cfg = dict(cfg)
        # 依赖表 #13：脑自带账号上下文（账号模式由 AccountRuntime 传入；默认空 = 旧行为）。
        # 显式 settings_path 仍然是最高优先（测试 / 调用方覆盖）。
        self.account_id = str(account_id or "").strip()
        self._account_base_dir = str(base_dir or "")

        # 请求超时 / 同家重试：config.yaml 的 ai.request_timeout / ai.max_retries 可调。
        # 🔴 2026-11-24（用户拍板）：**request_timeout <= 0 = 整段不限** ——
        #    除非对端真的报错（连不上 / 429 / 5xx / 流断 / 一个字都不吐超过 stall_timeout），
        #    否则一直等下去，不按秒数把还在生成的回复掐掉。
        # ⚠️ 必须在 _apply_ai_settings() 之前设好 —— 它会用这两个值建 client。
        self.request_timeout, self.stall_timeout = _resolve_timeouts(cfg)
        # 🔴 task-91：首字节超时（0 = 关掉这条保护，仍然走流式）
        try:
            self.ttfb_timeout = float(cfg.get("ttfb_timeout")
                                      if cfg.get("ttfb_timeout") is not None
                                      else _AI_TTFB_DEFAULT)
        except (TypeError, ValueError):
            self.ttfb_timeout = _AI_TTFB_DEFAULT
        self._cfg_ttfb = self.ttfb_timeout     # config.yaml 的值（兜底；有效值见 _apply_ai_settings）
        if self.ttfb_timeout < 0:
            self.ttfb_timeout = 0.0
        # task-126：建连预算（真挂的秒级失败）与"首字节超时后再等等"的宽限期
        try:
            self.connect_timeout = float(cfg.get("connect_timeout")
                                         if cfg.get("connect_timeout") is not None
                                         else _AI_CONNECT_DEFAULT)
        except (TypeError, ValueError):
            self.connect_timeout = _AI_CONNECT_DEFAULT
        if self.connect_timeout <= 0:
            self.connect_timeout = _AI_CONNECT_DEFAULT
        try:
            self.ttfb_grace_sec = float(cfg.get("ttfb_grace_sec")
                                        if cfg.get("ttfb_grace_sec") is not None
                                        else _AI_GRACE_DEFAULT)
        except (TypeError, ValueError):
            self.ttfb_grace_sec = _AI_GRACE_DEFAULT
        if self.ttfb_grace_sec < 0:
            self.ttfb_grace_sec = 0.0
        # 流式开关：**线上默认开**（config.yaml 里 stream_reply: true）—— 首字节超时靠它才生效。
        # ⚠️ 代码里的兜底默认值是 **False**：只有 cfg 里明确给 true 才走流式。
        #    原因：一堆调用方（测试 / 网页工具）传的是**不完整的 cfg**，没有这个键；
        #    如果代码默认 True，它们会突然全走流式路径。配置缺失时保持"非流式"= 老行为，最安全。
        self.stream_reply = bool(cfg.get("stream_reply") or False)
        # 🔴 task-87：送进 prompt 的窗口 = behavior.summary_keep_messages（同一个来源，别再写死数字）
        try:
            self.history_keep = int(cfg.get("summary_keep_messages")
                                    or cfg.get("history_keep") or _HISTORY_KEEP_DEFAULT)
        except (TypeError, ValueError):
            self.history_keep = _HISTORY_KEEP_DEFAULT
        if self.history_keep <= 0:
            self.history_keep = _HISTORY_KEEP_DEFAULT
        # 🔴 2026-12-02（用户定）：送进 prompt 的历史 = **整个未压缩缓冲**（默认），
        #    不再只发最后 keep 条 —— 否则「水位」和实际发送永远对不上，
        #    且 keep 之外那段既不在 prompt 也没进摘要。keep 只表示压缩后留多少条。
        #    要省 token 可在 behavior.send_full_buffer=false 退回老行为。
        self.send_full_buffer = bool(cfg.get("send_full_buffer", True))
        # 🔴 task-101：对话块检索（方案 C）。开关默认**开**（用户要的功能），
        #    ai.block_retrieve=false 一键关掉 -> 完全回到老行为（连查询向量都不算）。
        self.block_retrieve_on = bool(cfg.get("block_retrieve", True))
        # ⚠️ 兜底值必须跟 config.yaml:200 一致（原来写 2，而 config 是 3、注释还写着「2 太紧」——
        #    一旦 key 缺失就静默退回被否决过的那个值。2026-10-01 一致性审计抓到）
        try:
            self.block_top_n = max(1, int(cfg.get("block_top_n") or 3))
        except (TypeError, ValueError):
            self.block_top_n = 3
        try:
            self.block_max_chars = max(100, int(cfg.get("block_max_chars") or 600))
        except (TypeError, ValueError):
            self.block_max_chars = 600
        try:
            _bs = cfg.get("block_min_score")
            self.block_min_score = float(_BLOCK_MIN_SCORE_DEFAULT if _bs is None else _bs)
        except (TypeError, ValueError):
            self.block_min_score = _BLOCK_MIN_SCORE_DEFAULT
        try:
            _bb = cfg.get("block_recency_bonus")
            self.block_recency_bonus = max(0.0, float(0.03 if _bb is None else _bb))
        except (TypeError, ValueError):
            self.block_recency_bonus = 0.03
        try:
            _bd = cfg.get("block_max_age_days")
            self.block_max_age_days = max(0, int(30 if _bd is None else _bd))
        except (TypeError, ValueError):
            self.block_max_age_days = 30
        _bw = cfg.get("block_trigger_words")
        self.block_trigger_words = ([str(x) for x in _bw if str(x or "").strip()]
                                    if isinstance(_bw, list) and _bw
                                    else list(_BLOCK_TRIGGER_WORDS))
        try:
            _mr = cfg.get("max_retries")
            self.max_retries = int(_AI_MAX_RETRIES_DEFAULT if _mr is None else _mr)
        except (TypeError, ValueError):
            self.max_retries = _AI_MAX_RETRIES_DEFAULT
        if self.max_retries < 0:
            self.max_retries = 0
        # 2026-10-22（用户）：超时也允许**同家重试**（网络抖动时别直接跳下一家）。
        # 默认 false 保持原行为；配置 ai.retry_timeout_same: true 打开。
        self.retry_timeout_same = bool(self._cfg.get("retry_timeout_same", False))
        # 2026-10-22（用户）：链路严格模式 —— failover.chain 是唯一权威：
        #   不自动插 active、不去重重复项、不因熔断跳过；每一项按顺序各试一次。
        self.chain_strict = bool(self._cfg.get("chain_strict", False))
        _rt_txt = ("整段不限（除非对端报错才换家）" if not self.request_timeout
                   else f"整段最长 {self.request_timeout:.0f}s")
        if self.stream_reply:
            log.info(f"⏱️ 流式：首字节 {self.ttfb_timeout:.0f}s 没动静就换家 · {_rt_txt} · "
                     f"卡住判定 {self.stall_timeout:.0f}s · 同家最多重试 {self.max_retries} 次"
                     f"（仅限其它瞬时错误）· "
                     + ("超时也同家重试" if self.retry_timeout_same else "超时直接换家"))
        else:
            log.info(f"⏱️ 非流式（cfg 里没开 stream_reply）：单超时 {_rt_txt} · "
                     f"同家最多重试 {self.max_retries} 次"
                     f"（仅限其它瞬时错误）· "
                     + ("超时也同家重试" if self.retry_timeout_same else "超时直接换家")
                     + " · ⚠️ 没有首字节保护")

        # 兜底 client（真正的对话走 _client_for 按服务商建/复用；这个只是兼容老引用）
        self.ai = _make_client(cfg["base_url"], cfg["api_key"],
                               max_retries=self.max_retries, timeout=self.stall_timeout)
        self.model = cfg["model"]
        # 🔴 task-103③：**辅助任务（滚动摘要）优先用 config.yaml 里这一家**，不跟主家。
        #    原因：主家可能是公益站（按次计费），而滚动摘要是内部整理 —— 不该烧用户的公益额度。
        #    ⚠️ **「固定」只指第一次尝试**：那家失败时**会回落主链**（主链可能正是公益站）——

        #       所以别把它读成「摘要永远不会用公益站」。
        #    ⚠️ 必须在 _apply_ai_settings() **之前**取（那一步会把 self.base_url/model 换成
        #       网页上选的 active_provider —— task-93 就是栽在这个顺序上）。
        #    ai.summary_base_url / summary_api_key / summary_model 可以单独覆盖（默认跟 config.yaml）。
        self._aux_base_url = str(cfg.get("summary_base_url") or cfg.get("base_url") or "")
        self._aux_api_key = str(cfg.get("summary_api_key") or cfg.get("api_key") or "")
        self._aux_model_name = str(cfg.get("summary_model") or cfg.get("model") or "")
        # 🔴 task-107：记录每次发给模型的**完整上下文**（JSONL，默认开）
        #    关掉 = 完全不写（连队列都不入）；清理（>7 天 / >500MB）在后台线程里做，不阻塞启动。
        try:
            self.log_prompts = bool(cfg.get("log_prompts", True))
        except (TypeError, ValueError):
            self.log_prompts = True
        try:
            _pl = prompt_log.configure(
                enabled=self.log_prompts,
                directory=str(cfg.get("prompt_log_dir") or ""),
                keep_days=cfg.get("prompt_log_keep_days", prompt_log.DEFAULT_KEEP_DAYS),
                max_mb=cfg.get("prompt_log_max_mb", prompt_log.DEFAULT_MAX_MB))
            log.info(f"📝 prompt 记录：{'开' if _pl['enabled'] else '关'} · {_pl['dir']}"
                     f"（保留 {_pl['keep_days']} 天 / 上限 {_pl['max_mb']} MB）")
        except Exception as e:                                   # noqa: BLE001
            log.warning(f"prompt 记录初始化失败（不影响对话）：{e}")
            self.log_prompts = False
        # 🔴 task-103②：末尾行为提醒（开关默认开；文案可用 ai.tail_reminder_text 覆盖）
        self.tail_reminder_on = bool(cfg.get("tail_reminder", True))
        _tr = str(cfg.get("tail_reminder_text") or "").strip()
        self.tail_reminder_text = _tr or _TAIL_REMINDER_DEFAULT
        self.temperature = cfg.get("temperature", 0.8)
        # 🔴 2026-12-06（用户）：**不再本地写死输出上限**。0 = 自动（推荐）：
        #    · 厂商声明了上限（/v1/models 的 output_token_limit）-> 用厂商的；
        #    · 厂商没声明 -> **不发 max_tokens 这个参数**，交给上游默认；
        #    · 填正数 = 用户明确要这个预算（仍然只升不降，见 provider_loop）。
        #    以前默认 500、设置页又卡 1~32000：等于替厂商拍了个上限，

        self.max_tokens = cfg.get("max_tokens", 0)
        # 🔴 2026-11-30（用户定，B 方案）：**厂商允许多少就用多少** —— 从这家这个模型的
        #    /v1/models 读 output_token_limit，比自己给的预算大就用厂商的（只升不降）。
        #    读不到（智谱/wb2api/卡嘉莉 都没这个字段）-> 本地没填就不发该参数（交给上游默认）。
        #    开关：ai.budget_from_vendor（默认开，出问题一键关回老行为，不用改代码）。
        self.budget_from_vendor = bool(cfg.get("budget_from_vendor", True))
        self._limits_transport = None      # 单测注入 httpx.MockTransport 用
        self.reasoning_effort = cfg.get("reasoning_effort", "")   # 空 = 不声明挡位

        # 网页「模型」tab 管的设置文件。存在就以它为准，不存在回落 config.yaml。
        # 带 mtime 热加载 —— 用户在网页上改完不用重启机器人。
        # ⚠️ 看图单独用低温度。

        #    一次只给一句泛泛而谈）。群里体验会飘，所以这里单独压到 0.2。
        # 🔴 task-93：这几个**必须放在 _apply_ai_settings() 之前**！
        #    它们原来写在后面 -> 文件里读到的值被这里的初值**盖掉** ->
        #    网页上把 image_max_tokens 改成 800，内存里却一直是 config.yaml 的 1500
        #    （而 temperature / max_tokens 写在 apply 之前，所以它们一直是对的）。
        self.image_temperature = cfg.get("image_temperature", 0.2)
        self.image_max_tokens = cfg.get("image_max_tokens", 800)
        # 🔴 task-93：带图请求单独一个挡位 —— 带图是"看图说话"，不需要长思考。

        #    image_max_tokens=1500 吃光 -> content 空；挡位=low 时 reasoning=0 字。
        #    空字符串 = 不声明挡位（跟着模型默认）。
        self.image_reasoning_effort = cfg.get("image_reasoning_effort", "low")
        # 总结是整理任务，也要低温度
        self.summary_temperature = cfg.get("summary_temperature", 0.3)
        self.summary_max_tokens = int(cfg.get("summary_max_tokens", 16000))   # 🔴 2026-10-06：兜底同步现值（1200 是被 config 判过「根本不够」的旧值 ✗）

        # 网页「模型」tab 管的设置文件。存在就以它为准，不存在回落 config.yaml。
        # 带 mtime 热加载 —— 用户在网页上改完不用重启机器人。
        # 🔴 多账号（第 3 步）：走 resolve("ai_settings")（按号文件 -> 回落 data/ai_settings.json）；
        #    不设 BOT_ACCOUNT 时仍是原来的 DATA_DIR/ai_settings.json，行为不变。
        try:
            if settings_path:
                self._settings_path = Path(settings_path)
            elif self.account_id:
                self._settings_path = ai_settings_path(
                    self.account_id, base_dir=self._account_base_dir or None)
            else:
                self._settings_path = _settings_path_for("", DATA_DIR.parent)
        except Exception:                                          # noqa: BLE001 - 路径异常不拖垮建脑
            self._settings_path = Path(settings_path or
                                       _account_paths.read_path("ai_settings",
                                                                base_dir=DATA_DIR.parent))
        self._settings_mtime = -1.0
        self._apply_ai_settings()

        self.kb_top_n = int(cfg.get("kb_top_n", 60))                        # 🔴 2026-10-06：兜底同步现值（原 20 ✗）
        self.kb_max_chars = int(cfg.get("kb_max_chars", 70000))
        # 🔴 2026-11-14（用户定）：群成员动态的注入**不设上限**（0 = 不限），
        #    因为改成“按日追加”后，一个月的事件流本来就是完整事实，截断等于丢细节。
        try:
            self.digest_inject_chars = int(cfg.get("digest_inject_chars", 0) or 0)
        except Exception:                                      # noqa: BLE001
            self.digest_inject_chars = 0              # 🔴 2026-10-06：兜底同步现值（原 14000 ✗）

        # 自动记忆：给模型挂 save_memory 工具，它自己在对话中判断要不要记。
        # 设计参考类脑娘（Odysseia-Guidance-main），但事实类不淘汰。
        self.learn_enabled = bool(cfg.get("learn_enabled", True))
        self.learn_max_calls = int(cfg.get("learn_max_calls_per_turn", 1))
        # 实时信息工具（天气 / 热搜）。模型知识过期，这类问题必须查，不能编。
        self.web_enabled = bool(cfg.get("web_tools_enabled", True))
        self.default_city = cfg.get("default_city", "北京")
        # 🔴 2026-10-29 三段调用 · 第 2 轮（工具规划）三态开关：off（默认）/ shadow / execute
        #    · off     = **一个字节都不变**：不调 planner、不写记录、msgs/extra/tools 与 HEAD 相同
        #    · shadow  = 只规划 + 留痕，不执行工具，主回复不变（契约 §11 阶段 A）
        #    · execute = 规划 + 只读白名单工具，证据文本块放在主回复 user 之前（阶段 B）
        #    ⚠️ **默认 off**，所以不改 config.yaml 时线上行为完全不变；想观察就改 ai.tool_plan: shadow
        #    ⚠️ 这里**不碰主回复的 tools**：tools=None 是阶段 C，不是这一阶段。
        # 🔴 2026-10-29 阶段 C：主回复是否挂工具（auto=现状 / none=去工具化）+ 文本协议独立开关
        self.main_reply_tools = _normalize_main_reply_tools(cfg.get("main_reply_tools", MAIN_REPLY_TOOLS_AUTO))
        self.text_tools = _normalize_text_switch(cfg.get("text_tools", "auto"))
        self.text_memory = _normalize_text_switch(cfg.get("text_memory", "auto"))
        if self.main_reply_tools == MAIN_REPLY_TOOLS_NONE:
            log.info("⚙️ 主回复去工具化：ai.main_reply_tools=none（不挂 tools/tool_choice；"
                     "文本协议 text_tools=%s / text_memory=%s）", self.text_tools, self.text_memory)
        # 🔴 方案 A（契约 09）的完整开关 = 这三件套：
        #      ai.tool_plan: execute        （第 2 次工具规划 + 只读执行）
        #      ai.main_reply_tools: none    （第 3 次不挂 tools / 不跑文本协议）
        #      ai.memory_worker: auto       （第 4 次记忆判断，auto 在 none 模式下自动开）
        #    默认全关 = 旧路径一个字节都不变。
        self.tool_plan_cfg = _tool_plan.resolve_cfg(cfg)
        if self.tool_plan_cfg.enabled:
            log.info("🧭 工具规划器 %s（超时 %.1fs · 最多 %d 个 · 最近 %d 条）",
                     self.tool_plan_cfg.mode, self.tool_plan_cfg.timeout,
                     self.tool_plan_cfg.max_calls, self.tool_plan_cfg.recent_msgs)

        # 由 bot.py 从 config 的 bot.groups[].sandbox 填充。
        self.sandbox_groups: set[str] = set()

        self.persona_path = Path(persona_path)
        self.kb_dir = Path(kb_dir)
        self.store = store

        self._persona = ""
        self._persona_mtime = -1.0
        self._kb_cache: list[tuple[str, str]] = []
        self._kb_mtimes: dict[str, float] = {}
        # 人物画像缓存：{group_id: (时间戳, {显示名: kb行})}
        self._profile_cache: dict[str, tuple[float, dict[str, dict]]] = {}
        self._alias_cache: dict[str, tuple[float, dict[str, str]]] = {}
        self._digest_cache: dict[str, tuple[float, dict[str, dict]]] = {}
        self._profile_ttl = 60.0

        # 故障转移用的两样东西：
        #   _clients       client 按 (base_url, api_key) 缓存 —— 别每次失败都新建连接池
        #   _last_provider 最近一次**真正回答**的服务商（日志和 token 记账要用它）
        self._clients: dict = {}
        self._last_provider: dict = {}

        # ---- 熔断器（用户要的"失败过就直接跳过，别再白等"）----
        # 内存状态，重启清零（可接受，落库只会更复杂）：
        #   (base_url, model) -> {"fails": 连续失败数, "open_until": 熔断到期时刻, "cooldown": 下次冷却}
        # ⚠️ 键是「厂商+模型」而不是只按厂商：某个模型坏了（空响应 / 不支持 tools），
        #    同一家的另一个模型往往是好的 —— 不能因为它把整家都熔断掉（task-61 的模型级故障转移）。
        # 2026-10-25：熔断状态机下沉到 llm/breaker.py（纯状态，不依赖 Brain）
        self.breaker = Breaker(self._cfg, log=log)
        self.use_breaker = self.breaker.use
        self.breaker_skip = self.breaker.skip

        # 当前模型的能力标记（vision / tool_calls）缓存：
        # 短 TTL + 跟着设置文件 mtime 和模型名失效 —— 用户在网页换了模型，
        # 下一次请求就按新模型的能力裁剪，不会"缓存死"。
        self._caps_cache = None
        self._caps_ttl = 5.0
        self._caps_log_sig = None

        # ---- 工具能力自适应（2026-10-18）：A 运行期降级 + B 定时恢复探测 ----
        # 默认全开；config.yaml 的 ai.* 可关/可调（设置文件顶层 tools_autoprobe 也能关，
        # 见 probe_tools_recovery —— 用户不想让它花额度时**不用改代码**）。
        self._tools_autoprobe_on = bool(cfg.get("tools_autoprobe", True))
        self._tools_probe_delay = max(0.0, _as_float_cfg(cfg.get("tools_autoprobe_delay"), 30.0))
        self._tools_probe_interval = max(60.0, _as_float_cfg(
            cfg.get("tools_autoprobe_interval"), 6 * 3600.0))
        self._tools_probe_timeout = max(1.0, _as_float_cfg(cfg.get("tools_probe_timeout"), 8.0))
        try:
            self._tools_probe_max_per_day = max(1, int(cfg.get("tools_probe_max_per_day", 2)))
        except (TypeError, ValueError):
            self._tools_probe_max_per_day = 2
        try:
            self._tools_probe_limit = max(1, int(cfg.get("tools_probe_limit", 3)))
        except (TypeError, ValueError):
            self._tools_probe_limit = 3

    # ---------------- 模型设置（网页管理，热加载） ----------------
    def _settings_signature(self):
        """账号模式的热加载签名：参与合并的文件 mtime 元组（无账号 -> None）。"""
        if not self.account_id:
            return None
        base = Path(self._account_base_dir) if self._account_base_dir else DATA_DIR.parent
        paths = [Path(self._settings_path)]
        try:
            from accounts.private import (AccountAssets, legacy_ai_settings_path,
                                          shared_ai_settings_path)
            paths.append(shared_ai_settings_path(base))
            paths.append(legacy_ai_settings_path(base))
            paths.append(AccountAssets(self.account_id, base).path("private_ai_override"))
        except Exception:                                      # noqa: BLE001 - 私有层不可用不拖垮阅读
            pass
        sig = []
        for p in paths:
            try:
                sig.append((str(p), Path(p).stat().st_mtime))
            except OSError:
                sig.append((str(p), None))
        return tuple(sig)

    def _settings_snapshot(self):
        """返回 (要应用的数据, mtime 签名)；None 表示「不用重读」。

        · 无账号：**与迁移前逐字节相同**（单文件 stat + json.loads + 同一句 warning）；
        · 有账号：底稿（旧按号文件/公共文件）+ 共享池/override 合并（见 read_ai_settings），
          mtime 门控覆盖所有参与文件（网页改共享池/override 也能热加载）。
        """
        if not self.account_id:
            try:
                mtime = self._settings_path.stat().st_mtime
            except OSError:
                return None, None                 # 文件还没有，回落 config.yaml
            if mtime == self._settings_mtime:
                return None, None                 # 没变，不用重读
            try:
                data = json.loads(self._settings_path.read_text(encoding="utf-8"))
            except Exception as e:                            # noqa: BLE001
                log.warning(f"读 data/ai_settings.json 失败（继续用 config.yaml）：{e}")
                return None, None
            if not isinstance(data, dict):
                return None, None
            return data, mtime
        signature = self._settings_signature()
        if signature == self._settings_mtime:
            return None, None
        base = Path(self._account_base_dir) if self._account_base_dir else DATA_DIR.parent
        data = read_ai_settings(self._settings_path, account_id=self.account_id, base_dir=base)
        if not data:
            return None, None                     # 一份文件都没有 -> 回落 config.yaml
        return data, signature

    def _apply_ai_settings(self) -> None:
        # 🔴 2026-10-11（需求 8 / 交叉审计 P4）：**主回复的默认时长**取 ai_settings 顶层
        #    ttfb_timeout —— 这一级以前**根本没人读**（真正生效的全局来自 config.yaml，网页改不到）。
        try:
            self.ttfb_timeout = main_default_tmo(self._read_ai_settings() or {},
                                                 getattr(self, "_cfg_ttfb", self.ttfb_timeout))
        except Exception:                                          # noqa: BLE001
            pass
        """读 data/ai_settings.json 并覆盖运行时配置。

        这个文件由网页「模型」tab 写（wechat-ai-bot/webapp.py）。
        **文件不存在就什么都不做**，一切按 config.yaml —— 这样保证
        "网页没动过 → 行为和以前完全一样"。
        """
        data, signature = self._settings_snapshot()
        if data is None:
            return
        self._settings_mtime = signature

        # ---- 服务商：新格式 providers[] + active_provider，旧格式顶层 provider ----
        # ⚠️ 必须支持两种，否则网页保存成新格式后，正在跑的机器人会读不到地址，
        #    退回 config.yaml 的旧服务商 —— 同时 model 又用新文件里的，
        #    结果就是「用 A 家的地址发 B 家的模型名」，不崩但静默用错。
        prov: dict = {}
        # 见 __init__ 的说明：重试次数调高，抗网络抖动
        provs = data.get("providers")
        if isinstance(provs, list) and provs:
            active_id = str(data.get("active_provider") or "").strip()
            prov = next((p for p in provs if isinstance(p, dict)
                         and str(p.get("id") or "") == active_id), None)
            if prov is None:      # active_provider 指丢了 → 用第一个启用的
                prov = next((p for p in provs if isinstance(p, dict)
                             and p.get("enabled", True)), None)
            if prov is None and isinstance(provs[0], dict):
                prov = provs[0]
            prov = prov or {}
            log.info(f"⚙️  当前服务商：{prov.get('name') or prov.get('id') or '?'}"
                     f"（共 {len(provs)} 家）")
        else:
            prov = data.get("provider") or {}
            log.info(f"⚙️  当前服务商：{prov.get('name') or '（旧格式）'}")

        base = (prov.get("base_url") or "").strip()
        key = (prov.get("api_key") or "").strip()
        # ⚙️ 闸门（默认关）打开时才走：当前服务商不在白名单 -> 换一家授权内的。
        #    ⚠️ 这里**不能抛**（构造 Brain 不该失败）；「一家都没有」的报错放在 _chat。
        if base and not test_allows_base(base):
            _note_test_blocked(prov.get("name") or prov.get("id") or "", base)
            pick = next((p for p in (provs if isinstance(provs, list) else [])
                         if isinstance(p, dict)
                         and test_allows_base(str(p.get("base_url") or ""))), None)
            if pick:
                base = str(pick.get("base_url") or "").strip()
                key = str(pick.get("api_key") or "").strip()
                log.warning("⚠️ 测试进程：当前服务商不在白名单，改用授权的那家 -> %s", base)
            else:
                log.warning("⚠️ 测试进程：白名单里一家都没有；self.ai 保持 config.yaml 那家（%s）",
                            self._cfg.get("base_url", "?"))
                base = ""
        if base and key:
            self.ai = _make_client(base, key, max_retries=self.max_retries,
                                   timeout=self.stall_timeout)
        elif base:
            self.ai = _make_client(base, self._cfg.get("api_key", ""),
                                   max_retries=self.max_retries, timeout=self.stall_timeout)

        self.model = (data.get("active_model") or self.model).strip() or self.model
        self.reasoning_effort = (data.get("reasoning_effort") or "").strip()
        for attr, key_name, cast in (
            ("temperature", "temperature", float),
            ("max_tokens", "max_tokens", int),
            ("image_temperature", "image_temperature", float),
            ("image_max_tokens", "image_max_tokens", int),
        ):
            v = data.get(key_name)
            if v is not None:
                try:
                    setattr(self, attr, cast(v))
                except (TypeError, ValueError):
                    pass
        log.info(
            f"⚙️  模型设置已从网页同步：{self.model}"
            + (f" · 挡位 {self.reasoning_effort}" if self.reasoning_effort else " · 不声明挡位")
            + f" · temp {self.temperature}"
        )

    def _request_extra(self, purpose: str = "") -> dict:

        self._apply_ai_settings()
        eff = (self.image_reasoning_effort if purpose == "image"
               else self.reasoning_effort)
        return {"reasoning_effort": eff} if eff else {}

    def sticker_tags(self) -> str:
        """表情库的**标签说明文本**（热加载：网页改完立刻反映）—— 就是给模型看的那一段。

        失败返回空串 —— 表情功能不可用不该影响正常对话。
        """
        if not hasattr(self, "_sticker_book"):
            try:
                import expression.stickers as _st
                self._sticker_book = _st.StickerBook(STICKERS_DIR)
            except Exception as e:
                log.warning(f"表情库不可用（不影响对话）：{e}")
                self._sticker_book = None
        if self._sticker_book is None:
            return ""
        try:
            return self._sticker_book.tag_sheet()
        except Exception:
            return ""

    # ---------------- 人设 ----------------
    def _summary_window(self) -> tuple[int, int]:
        """压缩水位（trigger, keep）：与 bot 共用 memory.summary_window 的唯一口径。

        2026-10-25 下沉：原来 bot.py / brain.py 各一份完全相同的解析，改默认值容易漂移；
        现在只保留纯函数实现，这里只做依赖注入。
        """
        return _shared_summary_window(self._cfg, self.store)

    def persona(self, group_id: str = "") -> str:
        """人设：persona:<群ID>(kv 覆盖) > data/persona.md(唯一来源) > 旧 kv(兼容)"""
        if self.store is not None and group_id:
            try:
                text = (self.store.kv_get(f"{PERSONA_KEY}:{group_id}") or "").strip()
                if text:
                    return text
            except Exception as e:
                log.warning(f"读群专属人设失败（回落全局）：{e}")
        if self.persona_path.is_file():
            # ⚠️ 文件**在**就以它为准（空也算 —— 用户故意清空不能被旧 kv 复活）
            return self._persona_from_file()
        if self.store is not None:
            try:
                text = (self.store.kv_get(PERSONA_KEY) or "").strip()
                if text:
                    return text
            except Exception as e:
                log.warning(f"从数据库读人设失败（回落到文件）：{e}")
        return self._persona_from_file()

    def _persona_from_file(self) -> str:
        try:
            mtime = self.persona_path.stat().st_mtime
        except OSError:
            return "你是一个微信群里的普通群友，说话随意简短。"
        if mtime != self._persona_mtime:
            try:
                self._persona = self.persona_path.read_text(encoding="utf-8")
                self._persona_mtime = mtime
            except OSError:
                return self._persona or "你是一个微信群里的普通群友，说话随意简短。"
        return self._persona

    def set_persona(self, text: str, group_id: str = "") -> None:

        if group_id:
            if self.store is None:
                raise RuntimeError("没有 store，没法给单个群设人设")
            self.store.kv_set(f"{PERSONA_KEY}:{group_id}", text)
            log.info(f"📝 群专属人设已更新（persona:{group_id}，立即生效）")
            return
        from prompts import persona_store
        persona_store.write_live(text, path=self.persona_path)
        log.info(f"📝 人设已写入 {self.persona_path}（立即生效）")

    # ---------------- 人物画像 ----------------
    def member_profiles(self, group_id: str = "") -> dict[str, dict]:
        """{显示名: kb行}，category='群成员'。带 60 秒缓存，改完知识库很快生效。"""
        if self.store is None:
            return {}
        now = time.time()
        hit = self._profile_cache.get(group_id)
        if hit and now - hit[0] < self._profile_ttl:
            return hit[1]
        try:
            rows = self.store.kb_list(group_id=group_id, category="群成员")
            prof = {str(r.get("title") or "").strip(): r for r in rows if r.get("title")}
        except Exception as e:
            log.warning(f"读人物画像失败：{e}")
            prof = hit[1] if hit else {}
        self._profile_cache[group_id] = (now, prof)
        return prof

    def alias_map(self, group_id: str = "") -> dict[str, str]:
        """{外号: 显示名}。

        ⚠️ 为什么必须单独做：外号写在画像**正文**里，不在标题里。
           而机器人召回画像靠「整串包含匹配」—— 问题里说「示例别名」「成员丁」时，
           光比对标题（'虎'）是命不中的。没有这张表，外号等于白写。
        """
        if self.store is None:
            return {}
        now = time.time()
        hit = self._alias_cache.get(group_id)
        if hit and now - hit[0] < self._profile_ttl:
            return hit[1]
        amap: dict[str, str] = {}
        for title, row in self.member_profiles(group_id).items():
            if not title:
                continue
            for line in str(row.get("content") or "").splitlines():
                m = _ALIAS_LINE_RE.search(line)
                if not m:
                    continue
                raw = _ALIAS_PAREN_RE.sub("", m.group(1))       # 去掉（被@328次）
                for part in re.split(r"[、,，/|\s]+", raw):
                    part = part.strip()
                    if part in _ALIAS_JUNK or part == title:
                        continue
                    amap[part] = title
        self._alias_cache[group_id] = (now, amap)
        return amap

    def member_digests(self, group_id: str = "") -> dict[str, dict]:
        """{显示名: 近期动态摘要行}，category='群成员动态'（member_digest.py 生成的）。

        静态画像是「这个人平时什么样」，动态摘要是「这个人最近在干嘛」。
        两个都要喂给模型，互动才既有深度又跟得上当下。
        """
        if self.store is None:
            return {}
        now = time.time()
        hit = self._digest_cache.get(group_id)
        if hit and now - hit[0] < self._profile_ttl:
            return hit[1]
        try:
            rows = self.store.kb_list(group_id, category="群成员动态", enabled_only=True)
            dig = {str(r.get("title") or "").strip(): r for r in rows if r.get("title")}
        except Exception as e:
            log.warning(f"读近期动态失败：{e}")
            dig = hit[1] if hit else {}
        self._digest_cache[group_id] = (now, dig)
        return dig

    def focus_rows(self, names: list[str], group_id: str = "") -> tuple[list[dict], list[dict]]:
        """按名字取（画像行, 动态行）；数据选择纯逻辑见 llm/context.py。"""
        return select_focus_rows(self.member_profiles(group_id), self.member_digests(group_id), names)

    def profiles_for(self, names: list[str], group_id: str = "", max_chars: int = 1400) -> str:
        """按名字取人物画像（+动态），渲染逻辑见 llm/context.py。"""
        prof_rows, dig_rows = self.focus_rows(names, group_id)
        return render_profiles(public_profile_rows(prof_rows), dig_rows,
                               retrieve.render_kb, max_chars=max_chars)

    def mentioned_names(self, text: str, group_id: str = "") -> list[str]:
        """问题里提到了哪些群成员；整串包含 + 外号，纯匹配见 llm/context.py。"""
        prof = self.member_profiles(group_id)
        if not prof or not text:
            return []
        return _mentioned_names(text, prof, self.alias_map(group_id))

    # ---------------- 知识库 ----------------
    def load_knowledge(
        self,
        query: str,
        top_n: int | None = None,
        group_id: str = "",
        speaker: str = "",
        history: list | None = None,          # 追问补全用：只从里面取**用户**问句（不含机器人自己的）
        kb_queries: list | None = None,       # kb_plan 的规划关键词（None/空 = 与加这个功能之前逐字一致）
    ) -> str:
        """⚠️ group_id 必须传！store 的语义是：group_id="" 只返回全局条目，
        传群 ID 才返回「该群 + 全局」。不传的话，按群存的群成员/梗一条都查不到。

        内容 = ① 针对提问检索到的知识  +  ② 人物画像（说话的人 + 问题里提到的人）
        """
        top_n = top_n or self.kb_top_n
        # 🔴 A（2026-10-02）：不值得检索的消息直接留空 —— **连下面的"没命中兜底"也一起跳过**

        if kb_queries is None and not retrieve.worth_retrieving(query):   # kb_queries 非 None = 规划器已判 -> 老闸让位
            return ""
        if self.store is not None:
            try:
                # task-80：从「纯 2-gram 字面」改成「字面 + 向量混合」——
                # 那 752 条知识库向量以前完全没被用上；向量不可用会自动退回纯字面。
                _msgs = retrieve.recent_user_texts(history) if self._cfg.get("expand_query", True) else None
                rows = self.kb_retrieve(query, top_n, group_id, _msgs, kb_queries) if query else []
                if not rows:
                    # 一条都没命中：知识库很小就全给（小群够用），否则如实说不知道
                    all_rows = self.store.kb_list(group_id=group_id, enabled_only=True)
                    if all_rows and len(all_rows) <= top_n:
                        rows = all_rows
                # 人物画像 / 群成员动态 **分开成段**（2026-10-06 用户：「任何提示词来源都要

                #    谁在说话 + 问题里点了谁的名 -> 各取各的，注入时各自带标题。
                focus = ([speaker] if speaker else []) + self.mentioned_names(query, group_id)
                prof_rows, dig_rows = self.focus_rows(focus, group_id)

                parts: list[str] = []
                # 🔴 task-150：单条超过上限就**截断+标注**（不再整块丢）——
                #    《云帆纪行》正文条 3600~4000 字，整块丢会让「第一章讲啥」注入里一个字正文都没有。
                #    ⚠️ 单条上限 = `_KB_MAX_ITEM_CHARS`（**定义在文件头，现值 6000**，见上面的说明）；
                #       这里**别写死数字** —— 它是「800 -> 4000 -> 6000」改过的（task-150/152）。
                #    ⚠️ 总预算 = `self.kb_max_chars`（**代码默认 14000，现值见 `config.yaml`**）；
                #       别的调用点不传这个参数 = 行为不变。
                kb_text = retrieve.render_kb(rows, max_chars=self.kb_max_chars,
                                            max_item_chars=_KB_MAX_ITEM_CHARS)
                # 🔴 2026-10-05（用户：「提示词里有 ** 导致 AI 也用它」）：库里的条目常带 Markdown
                #    （模型自己写进去的）——**注入前剥掉**，否则这个循环永远断不掉；库里原文不动。
                kb_text = prompt_files.strip_md(kb_text)
                if kb_text:
                    parts.append(kb_text)
                # 🔴 task-101（方案 C）：**单独一段**注入"相关的对话块"（不和知识库混排 ——
                #    知识库是"事实条目"，对话块是"上下文片段"，粒度不同，混排会把两种东西塞一个榜）。
                #    只在问题里有指代词、且检索分够高时才注入；出错/没有都返回空串。
                blk_text = self.block_retrieve(query, group_id)
                if blk_text:
                    parts.append(blk_text)
                if prof_rows:
                    # 🔴 2026-11-30（用户定）：画像只剩**不变的事实**（身份/经历/作品），
                    #    不再含作息、话题、口头禅 —— 文案也就不能再叫模型"按性格和说话习惯来互动"，
                    #    那句话现在指向一张空卡。会变的部分由下面「群成员动态」承担。
                    # 🔴 2026-12-01：wxid 行**只给程序用**（member_digest 按人归并发言），
                    #    注入前剥掉 —— 模型看 wxid 没有意义。
                    parts.append(
                        PROFILE_HEADER
                        + retrieve.render_kb(public_profile_rows(prof_rows),
                                             max_chars=1400, mark=False)
                    )
                if dig_rows:
                    # 群成员动态 = member_digest 生成的**知识库条目**（title = 人名 · 月份），
                    # 不是画像 —— 单独成段，来源一眼可辨（弹窗分节也按这个标题认）。
                    # 🔴 2026-10-19（摘要上限 200 -> 450）：这段的总预算 1400 -> 1800 ——
                    #    否则摘要变长后，一次点到 3 个人时最后一位会被整块截掉（比丢细节更糟）。
                    parts.append(
                        "【群成员动态 · 这些人最近在干嘛（来自知识库）】\n"
                        + retrieve.render_kb(dig_rows, max_chars=self.digest_inject_chars, mark=False)
                    )
                # 🔴 2026-10-19（用户要求）：画像/动态是「照旧注入、不依赖检索」的 ——
                #    以前弹窗②只写一句「见①」，看不到注入了谁、内容是什么；现在把条目
                #    元数据+正文记进口子，前端可展开预览、也能跳知识库去改。
                if prof_rows or dig_rows:
                    prompt_log.KB_INJECT.set(
                        _kb_inject_payload(prof_rows, dig_rows, len(kb_text or "")))
                if parts:
                    return "\n\n".join(parts)
                return "（没想起相关的事，不知道就说不知道，别编）"
            except Exception as e:
                log.warning(f"从数据库读知识库失败（回落到文件）：{e}")
        return self._load_knowledge_from_files(query, top_n)

    # ---------------- 知识库检索（task-80：接上向量） ----------------
    def _kb_query_vec(self, query: str):
        """把问题编码成查询向量；模型不在 / 出错 -> None（调用方退回纯字面）。

        · 编码器缓存起来（同 store/embed 那边一样，模型只加载一次）
        · 一旦失败就记住（_kb_embed_off），**不每句话都重试**（否则日志和延迟都会被拖垮）
        """
        if getattr(self, "_kb_embed_off", False):
            return None
        try:
            import retrieval.legacy.embed as embed_mod
            if not embed_mod.available():
                raise FileNotFoundError("向量模型不存在")
            emb = getattr(self, "_kb_embedder", None)
            if emb is None:
                # ⚠️ 必须带 bge 的检索指令（和消息检索 make_vector_search 的默认一致）：

                emb = embed_mod.get_embedder(query_instruction=True)
                self._kb_embedder = emb
                self._kb_model = getattr(emb, "model_name", "")
            vec = emb.encode_one(query, is_query=True)
            if not getattr(self, "_kb_vec_logged", False):
                self._kb_vec_logged = True
                log.info("📚 知识库检索：字面 + 向量（%s）已生效", getattr(self, "_kb_model", "?"))
            return vec
        except Exception as e:                       # noqa: BLE001 - 必须静默回落
            self._kb_embed_off = True
            log.warning("知识库向量检索不可用（本次起退回纯字面）：%s", e)
            return None

    def kb_retrieve(self, query: str, top_n: int, group_id: str = "", recent_users=None, kb_queries=None) -> list[dict]:
        """知识库检索：**字面(2-gram) + 向量** 混合；向量不可用 -> 退回纯字面。

        融合在 store.kb_search_hybrid 里做（RRF + "精确匹配锁定"：整串命中标题/正文的条目
        锁最前，保证「串题」这类精准词不被"语义像但答非所问"的条目挤掉）。
        这里只负责三件事：补全追问 query（recent_users）、把它编码成向量、异常别让回复挂掉。
        """
        if self.store is None or not query:
            return []
        # 🔴 检索前先洗掉**称呼 / 引文标签 / 图片说明**（store.kb_clean_query，见那里的说明 —— 这些字
        #    不是用户写的内容，留着会把「提到过小助手」的条目字面锁头 + 把查询向量带偏）。
        _clean = getattr(self.store, "kb_clean_query", None)
        q = retrieve.normalize_chapter_refs(_clean(query) if callable(_clean) else query)
        # 追问补全(2026-10-03)：短句/含指代词 -> 拼上一轮**用户**问句；**只喂向量腿**（字面腿 + 锁头判据仍只用 q）
        recall = retrieve.expand_query(q, recent_users) if recent_users else q
        vec = self._kb_query_vec(recall)
        try:
            return kb_plan.search_dual(self, q, recall, top_n, group_id, vec, kb_queries)
        except Exception as e:                       # noqa: BLE001
            log.warning("知识库混合检索失败（退回纯字面）：%s", e)
            try:
                return self.store.kb_search(q, limit=top_n, group_id=group_id)
            except Exception as e2:                  # noqa: BLE001
                log.warning("纯字面检索也失败：%s", e2)
                return []

    # ---------------- 对话块检索（方案 C / task-101）----------------
    def _block_trigger_hit(self, query: str) -> bool:
        """问题里有没有"指代词"（上次 / 之前 / 你还记得…）—— 有才去检索历史对话块。

        ⚠️ 为什么用代码判断而不是让模型调工具：模型自己调 = **多一次 LLM 调用**
           （按次计费的公益站额度直接翻倍）。代码判断 + 结果直接拼进 prompt = 0 新增调用。
        """
        q = str(query or "")
        if not q:
            return False
        return any(w and w in q for w in (self.block_trigger_words or ()))

    def block_retrieve(self, query: str, group_id: str = "") -> str:
        r"""自动检索「相关的对话块」，拼成一段文本（检索不到就返回 ""）。

        · 触发：指代词命中（ai.block_trigger_words，配置可调）
        · 向量：复用同一个 bge 模型 + store.emb_top_k(kind='block')，**按群隔离**
        · 上限：top ai.block_top_n 块、总长 <= ai.block_max_chars 字、
                余弦 < ai.block_min_score 不注入（宁缺毋滥，避免塞无关内容）
        · 开关：ai.block_retrieve=false -> 直接返回 ""（连查询向量都不算）
        """
        if not query or self.store is None or not getattr(self, "block_retrieve_on", True):
            return ""
        if not group_id:                     # 块按群隔离，没有群就不检索（别串群）
            return ""
        if not self._block_trigger_hit(query):
            return ""
        try:
            vec = self._kb_query_vec(query)   # 和知识库共用查询向量（模型只加载一次）
            if not vec:
                return ""

            #    后面的年龄过滤/近日优先都够不着它。60 个候选的代价只是一次矩阵乘法（毫秒级）。
            want = max(60, int(self.block_top_n) * 30)
            hits = self.store.emb_top_k("block", vec, limit=want, group_id=group_id,
                                        model=getattr(self, "_kb_model", ""))
            hits = [h for h in hits
                    if float(h.get("score") or 0) >= float(self.block_min_score)]
            if not hits:
                return ""

            #    -> 只保留最近 block_max_age_days 天的块（"上次"指的就是近期；0 = 不限）
            rows = self.store.blocks_by_uids([h["uid"] for h in hits])
            _max_age = int(getattr(self, "block_max_age_days", 30) or 0)
            if _max_age > 0:
                cutoff = int(time.time()) - _max_age * 86400
                rows = [r for r in rows if int(r.get("start_ts") or 0) >= cutoff]

            #    可"上次/刚才/之前"问的本来就是**最近**那次。所以给一个**有界的近日优先**：
            #    score + bonus × (1 - 年龄/窗口)，bonus 默认 0.03（最大也就加 0.03，只掰平手，
            #    不会把明显不相干的块顶上来）。
            score_of = {str(h.get("uid")): float(h.get("score") or 0) for h in hits}
            _win = max(1, _max_age or 30)
            _bonus = float(getattr(self, "block_recency_bonus", 0.0) or 0.0)
            _now = time.time()

            def _rank(r: dict) -> float:
                s = score_of.get("blk:%d" % int(r.get("id") or 0), 0.0)
                if _bonus <= 0:
                    return s
                age_days = max(0.0, (_now - float(r.get("start_ts") or 0)) / 86400.0)
                return s + _bonus * max(0.0, 1.0 - age_days / _win)

            rows.sort(key=lambda r: -_rank(r))
            rows = rows[:int(self.block_top_n)]
            if not rows:
                return ""
            out: list[str] = []
            used = 0
            for r in rows:
                t = str(r.get("text") or "").strip()
                if not t:
                    continue
                left = int(self.block_max_chars) - used
                if left <= 0:
                    break
                if len(t) > left:
                    # 🔴 task-125（Lead 批准）：同一套"省略标记" —— 光加「…」会让模型以为

                    #    这里保留换行 + 保证不超预算（clip_marked 自己算）。
                    t = retrieve.clip_marked(t, left, tail=40)
                    if not t.strip():
                        # 🔴 task-135：额度连省略标记都放不下 -> clip_marked 返回 "" ->
                        #    这一块**不注入**（以前会塞一个"标记+无来源残句"的半成品，静默失败）
                        log.debug("对话块检索：第 %d 块额度只剩 %d 字，放不下省略标记 -> 跳过",
                                  len(out) + 1, left)
                        break
                out.append(t)
                used += len(t)
            if not out:
                return ""
            log.info(f"🧩 对话块检索：命中 {len(out)} 块（最高分 "
                     f"{float(hits[0].get('score') or 0):.3f}）· 共 {used} 字 · 群={group_id}")
            return "【群里之前聊过的相关片段】\n" + "\n---\n".join(out)
        except Exception as e:                       # noqa: BLE001 - 检索挂了不能影响回复
            log.warning(f"对话块检索失败（不影响回复）：{e}")
            return ""

    # ---- 文件兜底（老路径，只在没有 store 时用）----
    def _load_kb_from_files(self) -> list[tuple[str, str]]:
        if not self.kb_dir.exists():
            return []
        changed = False
        for f in self.kb_dir.rglob("*"):
            if f.suffix.lower() not in (".md", ".txt") or f.name.lower() == "readme.md":
                continue
            try:
                mt = f.stat().st_mtime
            except OSError:
                continue
            if self._kb_mtimes.get(str(f)) != mt:
                changed = True
                break
        if not changed and self._kb_cache:
            return self._kb_cache

        items: list[tuple[str, str]] = []
        self._kb_mtimes = {}
        for f in sorted(self.kb_dir.rglob("*")):
            if f.suffix.lower() not in (".md", ".txt") or f.name.lower() == "readme.md":
                continue
            try:
                text = f.read_text(encoding="utf-8", errors="ignore")
                self._kb_mtimes[str(f)] = f.stat().st_mtime
            except OSError:
                continue
            items.extend(parse_markdown(f.stem, text))
        self._kb_cache = items
        log.info(f"📚 知识库（文件兜底）已加载：{len(items)} 条")
        return items

    def _load_knowledge_from_files(self, query: str, top_n: int) -> str:
        items = self._load_kb_from_files()
        if not items:
            return "（什么都没想起来）"
        if len(items) <= top_n:
            return "\n\n".join(f"[{n}] {p}" for n, p in items)
        terms = retrieve.extract_terms(query)
        scored = [(retrieve.score_text(p, terms), f"[{n}] {p}") for n, p in items]
        scored = [s for s in scored if s[0] > 0]
        scored.sort(key=lambda x: -x[0])
        if not scored:
            return "（没想起相关的事，不知道就说不知道，别编）"
        return "\n\n".join(p for _, p in scored[:top_n])

    # ---------------- token 用量 ----------------
    def _record_usage(self, resp, kind: str, group_id: str = "", speaker: str = "",
                      model: str = "", provider: str = "",
                      ok: bool = True, error: str = "", request_id: str = "",
                      elapsed_ms: int | None = None) -> None:
        """记一次 token 用量。**失败的调用也要记**（task-70：token 是真花了，不记就是漏账）。

        model / provider 都传**实际回答的那家**（故障转移后可能不是主家 —— 用户要看的就是这个）。
        ok=False 时 error 带上失败原因（空响应的完整诊断）。
        tokens_known 自动判定：**有 usage = 真知道**；没有 resp 或没有 usage（流式拿不到 / 超时 /
        连不上 / 400）= 不知道 ——
        这种情况请求确实发出去了、钱**可能**花了，但我们拿不到 usage，所以标成"未知"，
        网页显示「未知」而不是 0（记 0 会被理解成"免费"，那是误导）。
        ⚠️ **绝不编估算值**。
        ⚠️ 记账失败**绝不能影响主流程**（整段包在 try 里，只 warning）。
        """
        _record_usage_impl(
            self.store,
            model=model or self.model,
            kind=kind, resp=resp, group_id=group_id, speaker=speaker,
            provider=provider, ok=ok, error=error, request_id=request_id,
            elapsed_ms=elapsed_ms,
            current_request_id=prompt_log.current_request_id, logger=log,
        )

    # ---------------- 服务商故障转移（task-54） ----------------
    # 结构参考类脑娘的 generate() 内部切换：**上层只拿到一个结果** ->
    # 结构上不可能重复回答。但**不抄**它"把工具循环包在重试里"（save_memory 会重复写库）。
    def _read_ai_settings(self) -> dict:
        """读 data/ai_settings.json（不存在 / 坏了 -> {}，绝不抛）。

        🔴 task-143：真正干活的是**模块级** read_ai_settings()（member_digest 也要用，
           那边不能 new 一个 Brain）；这里保留实例方法是为了兼容 self._settings_path 覆盖（测试用）。
        """
        base = Path(self._account_base_dir) if self._account_base_dir else DATA_DIR.parent
        return read_ai_settings(self._settings_path, account_id=self.account_id, base_dir=base)

    # ---------------- 辅助任务模型（工具规划 / 记忆收尾，2026-10-30） ----------------
    def _aux_choice(self, key: str) -> dict:
        """读取 aux.<key> 的模型/链；坏配置回落主链（resolve_aux 已做容错）。"""
        try:
            return resolve_aux(
                self._read_ai_settings(), key,
                base_url=str(self._cfg.get("base_url") or ""),
                api_key=str(self._cfg.get("api_key") or ""),
                model=str(self.model or ""),
            )
        except Exception as e:                              # noqa: BLE001
            log.warning("aux.%s 模型解析失败，回落主链：%s", key, e)
            return {"base_url": "", "api_key": "", "model": "",
                    "fallback_to_main": True, "label": "", "configured": False,
                    "mode": "", "chain": []}

    async def _aux_chat(self, key: str, messages: list[dict], **kw):
        """按 aux.<key> 的模型/链调用；未配置时完全走主链（行为不变）。"""
        a = self._aux_choice(key)
        chain = list(a.get("chain") or [])
        if chain:
            try:
                return await self._chat_chain(messages, chain=chain, aux_key=key, **kw)
            except Exception:
                if a.get("fallback_to_main", True):
                    log.warning("aux.%s 自定义链全失败，回落主链", key)
                    return await self._chat(messages, **kw)
                raise
        if a.get("configured") and a.get("base_url") and a.get("model"):
            try:
                _t = default_tmo(self._read_ai_settings(), key, self.ttfb_timeout)
            except Exception:                              # noqa: BLE001
                _t = self.ttfb_timeout
            return await self._chat(
                messages,
                only_provider=(a.get("base_url"), a.get("api_key"), a.get("model"), _t),
                **kw)
        return await self._chat(messages, **kw)

    def _aux_model(self, key: str) -> str:
        """给记录/UI 用的实际模型名；未配置 = 主模型。"""
        a = self._aux_choice(key)
        return str(a.get("model") or self.model or "")

    def _read_active_caps(self, base_url: str = "", model: str = "") -> dict:

        conservative = {"vision": True, "tool_calls": True, "known": False}
        data = self._read_ai_settings()
        provs = data.get("providers")
        if not isinstance(provs, list) or not provs:
            return conservative                     # 旧格式 / 没文件 -> 未知
        if base_url:
            # 按地址精确找那一家（地址才是"打给谁"的真相，名字可以随便改）
            want_url = str(base_url).rstrip("/").lower()
            active = next((p for p in provs if isinstance(p, dict)
                           and str(p.get("base_url") or "").rstrip("/").lower() == want_url), None)
            if active is None:
                return conservative                 # 设置文件里没这家 -> 按未知（= 支持）
        else:
            active_id = str(data.get("active_provider") or "").strip()
            active = next((p for p in provs if isinstance(p, dict)
                           and str(p.get("id") or "") == active_id), None)
            if active is None:
                active = next((p for p in provs if isinstance(p, dict)
                               and p.get("enabled", True)), None)
        want = (str(model or "").strip() or (self.model or "")).strip().lower()
        b = builtin_caps(want)                      # task-95：内置能力表兜底
        for m in ((active or {}).get("models") or []):
            if not isinstance(m, dict):
                continue
            ids = (str(m.get("id") or "").lower(), str(m.get("name") or "").lower())
            if want and want not in ids:
                continue                            # 不是当前模型那条，继续找

            def _pick(key: str, default: bool = True):
                """优先级：**手动声明 > 内置表 > 未知（按支持）**。

                ⚠️ **None 是「没声明」，不是 false** —— 以前写 `bool(m.get(k, True))`，
                   当设置文件里是 `"vision": null` 时 `bool(None) == False`，
                   于是把**能看图的模型静默降级**了（和 `_model_caps` 那条注释是同一件事）。
                返回 (值, 是否明确知道)。
                """
                raw = m.get(key)
                if raw is not None:
                    return bool(raw), True
                if b.get(key) is not None:
                    return bool(b[key]), True
                return default, False

            v, kv = _pick("vision")
            t, kt = _pick("tool_calls")
            r, kr = _pick("reasoning")
            known_any = kv or kt or kr
            if not (v or t or r):

                #    而"没探测到被误写成 false"我们刚踩过（网页把 /v1/models 的
                #    capabilities:null 当成 false 写进了设置），结果是**能看图能调工具的
                #    模型被我们主动关了视觉** -> 用户发图它不看了。
                #    按未知处理（= 支持）：宁可多发一次请求，也别把能用的能力关掉。
                #    ⚠️ 只救"三项全 false"这种可疑形态；**单项 false 仍然照 false 走**（真·不支持要尊重）。
                if getattr(self, "_caps_rescue_sig", None) != want:
                    self._caps_rescue_sig = want
                    log.warning(
                        "⚠️ 模型「%s」的 vision/tool_calls/reasoning **三项全是 false** —— "
                        "疑似「没探测到」被误写成不支持（实测踩过：/v1/models 的 "
                        "capabilities=null 被当成 false）。本次**按未知处理（= 支持）**，"
                        "照发 tools / 图片；确实要关请只关其中一项，或在网页上修数据。", want)
                return conservative
            self._caps_rescue_sig = None
            return {"vision": v, "tool_calls": t, "known": bool(known_any)}
        # 模型不在设置里：还能用内置表兜一层（task-95），再不行才「未知」
        if b:
            return {"vision": bool(b.get("vision", True)),
                    "tool_calls": bool(b.get("tool_calls", True)),
                    "known": (b.get("vision") is not None) or (b.get("tool_calls") is not None)}
        return conservative

    def _active_caps(self) -> dict:

        if self.account_id:
            mtime = self._settings_signature()
        else:
            try:
                mtime = self._settings_path.stat().st_mtime
            except OSError:
                mtime = -1.0
        key = (mtime, (self.model or "").strip())
        now = time.time()
        c = self._caps_cache
        if c and c[0] == key and (now - c[1]) < self._caps_ttl:
            return self._with_tool_caps_mem(c[2])
        caps = self._read_active_caps()
        self._caps_cache = (key, now, caps)
        sig = (key[1], caps["known"], caps["vision"], caps["tool_calls"])
        if sig != self._caps_log_sig:
            self._caps_log_sig = sig
            if caps["known"]:
                log.info(f"⚙️ 当前模型能力：{key[1]} · 视觉={'支持' if caps['vision'] else '不支持'}"
                         f" · 工具={'支持' if caps['tool_calls'] else '不支持'}")
            else:
                log.info(f"⚙️ 读不到「{key[1]}」的能力标记 -> 按支持处理（照发 tools / 图片）")
        return self._with_tool_caps_mem(caps)

    # ---------------- 工具能力自适应（2026-10-18） ----------------
    def _settings_tool_sig(self) -> tuple:
        r"""(设置文件路径, 签名) —— 内存覆盖用它判断「用户是不是刚改过设置」。

        账号模式用参与合并的所有文件 mtime 元组；单文件模式就是那一个 mtime。
        读不到 -> (路径, None)（不参与作废判断）。
        """
        p = str(self._settings_path)
        try:
            if self.account_id:
                return p, self._settings_signature()
            return p, self._settings_path.stat().st_mtime
        except OSError:
            return p, None

    def _active_provider_base(self) -> str:
        r"""当前 active 服务商的地址（内存覆盖的键要用它；和 _read_active_caps 同序）。

        读不到设置就用 config.yaml 那家（= 实际发请求的地址）。
        """
        try:
            data = self._read_ai_settings()
            provs = data.get("providers")
            if isinstance(provs, list) and provs:
                active_id = str(data.get("active_provider") or "").strip()
                p = next((x for x in provs if isinstance(x, dict)
                          and str(x.get("id") or "") == active_id), None)
                if p is None:
                    p = next((x for x in provs if isinstance(x, dict)
                              and x.get("enabled", True)), None)
                base = str((p or {}).get("base_url") or "").strip()
                if base:
                    return base
        except Exception:                                         # noqa: BLE001
            pass
        return str(self._cfg.get("base_url") or "").strip()

    def _tools_mem_override(self, base_url: str, model: str) -> dict | None:
        """取内存覆盖（带「设置文件已改动就作废」的判断）。"""
        try:
            sig_path, sig = self._settings_tool_sig()
        except Exception:                                         # noqa: BLE001
            sig_path, sig = "", None
        return tool_caps_override(base_url, model, sig_path=sig_path, sig=sig)

    def _tools_allowed(self, base_url: str, model: str) -> bool:
        """这个「地址+模型」现在能不能挂 native tools（内存覆盖说不能 -> False）。"""
        ent = self._tools_mem_override(base_url, model)
        return not (ent and ent.get("mode") == "text")

    def _with_tool_caps_mem(self, caps: dict) -> dict:
        r"""把内存覆盖叠加到能力字典上（不动 vision；只改 tool_calls）。

        为什么要单独一层：能力缓存有 5 秒 TTL，而内存覆盖可能**刚刚**才建立
        （本轮 400 降级）—— 叠在缓存**外面**，下一轮立刻生效，不用等缓存过期。
        """
        ent = self._tools_mem_override(self._active_provider_base(), self.model)
        if not ent:
            return caps
        want = ent.get("mode") == "native"
        if bool(caps.get("tool_calls", True)) == want:
            return caps
        out = dict(caps)
        out["tool_calls"] = want
        out["known"] = True
        out["tool_caps_auto"] = "native" if want else "text"
        return out

    def _ensure_tools_watchdog(self) -> None:
        r"""启动（或复用）后台恢复探测 —— 每个「账号+设置文件」一条，幂等。

        ⚠️ 测试进程**不启动**：单测直接调 probe_tools_recovery()，别让它偷偷发请求；
           生产进程由第一次 _chat 调起（启动约 30 秒后跑第一次，默认每 6 小时一轮）。
        """
        if not getattr(self, "_tools_autoprobe_on", True):
            return
        # 2026-10-18：ai_settings.json 顶层 tools_autoprobe.enabled=false 也要生效
        #（原来只看构造 cfg —— 关掉开关后任务还是挂了，日志还会打「已挂上」）
        try:
            _ap_conf = (self._read_ai_settings() or {}).get("tools_autoprobe")
            if isinstance(_ap_conf, dict) and _ap_conf.get("enabled") is False:
                return
        except Exception:                    # noqa: BLE001 - 读设置失败不阻断主链路
            pass
        if is_test_process():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        key = "%s|%s" % (str(self.account_id or ""), str(self._settings_path))
        t = _TOOLS_WATCHDOG.get(key)
        if t is not None and not t.done():
            return
        if t is not None:              # 上一轮任务已结束（正常退出/被取消）-> 清掉重挂
            _TOOLS_WATCHDOG.pop(key, None)
        try:
            _TOOLS_WATCHDOG[key] = loop.create_task(
                _tools_probe_loop(weakref.ref(self), self._tools_probe_delay,
                                  self._tools_probe_interval, key),
                name="tools-autoprobe")
            log.info("🛠️ 工具能力自适应已挂上：%.0f 秒后开始定时恢复探测（每 %.0f 小时一轮，"
                     "每模型每天最多 %d 次）", self._tools_probe_delay,
                     self._tools_probe_interval / 3600.0, self._tools_probe_max_per_day)
        except Exception as e:                                    # noqa: BLE001
            log.warning("工具能力恢复探测启动失败（不影响对话）：%s", e)

    async def probe_tools_recovery(self, *, now: float | None = None,
                                  limit: int | None = None,
                                  probe=None) -> dict:
        r"""B. 定时恢复探测：对「文本协议 / 未知」的模型各发 **1 个**最小带 tools 请求。

        对象（按优先级）：
          1. 内存旁路里 mode=text 的（**最该恢复**：刚刚才被 400 拒绝过）
          2. 设置文件里 tool_calls=false 的（那多半是**旧结论**，通道可能已升级）
          3. 能力未知的（manual 没写、内置表也没写）—— 探到 false 就提前改文本协议，
             省掉一次注定 400 的请求；探到 true 就按 native。
        限流：每模型每天最多 2 次（只数失败/未知）+ 失败后 6 小时再试；每轮最多 limit 个。
        结果：成功 -> 内存记 native（下轮起 native）；失败 -> 保持/记 text；未知 -> 不动。
        ⚠️ 任何异常都在内部吞掉（后台任务不能把机器人带崩）；**不写 ai_settings.json**。
        """
        now = time.time() if now is None else float(now)
        out = {"ok": True, "probed": [], "recovered": [], "kept": [],
               "skipped": [], "requests": 0, "disabled": False}
        if not getattr(self, "_tools_autoprobe_on", True):
            out["disabled"] = True
            return out
        sig_path, sig = self._settings_tool_sig()
        data = self._read_ai_settings() or {}
        conf = data.get("tools_autoprobe")
        conf = conf if isinstance(conf, dict) else {}
        if conf.get("enabled") is False:
            out["disabled"] = True
            return out
        try:
            max_day = max(1, int(conf.get("max_per_day")
                                  or self._tools_probe_max_per_day))
        except (TypeError, ValueError):
            max_day = self._tools_probe_max_per_day
        retry_sec = _as_float_cfg(conf.get("retry_sec"), _TOOLS_RETRY_SEC)
        try:
            lim = max(1, int(limit if limit is not None
                             else (conf.get("max_per_run") or self._tools_probe_limit)))
        except (TypeError, ValueError):
            lim = self._tools_probe_limit

        provs = [p for p in (data.get("providers") or [])
                 if isinstance(p, dict) and p.get("enabled", True)]
        by_url: dict = {}
        for p in provs:
            u = str(p.get("base_url") or "").strip().rstrip("/").lower()
            if u and u not in by_url:
                by_url[u] = p

        cands: list = []                 # [(优先级, base_url, api_key, model, kind)]
        seen: set = set()

        def add(prio: int, base: str, key: str, model: str, kind: str) -> None:
            base = str(base or "").strip()
            model = str(model or "").strip()
            k = _tool_caps_key(base, model)
            if not base or not model or k in seen:
                return
            seen.add(k)
            cands.append((prio, base, str(key or ""), model, kind))

        # 1) 内存旁路（text）：最该恢复
        for (_b, _m), ent in list(_TOOL_CAPS_MEM.items()):
            if (ent or {}).get("mode") != "text":
                continue
            _p = by_url.get(_b) or {}
            # 用设置文件里的**原始大小写**去探（小写只用于查表）
            _base = str(_p.get("base_url") or _b)
            _model = _m
            for _mm in (_p.get("models") or []):
                if (isinstance(_mm, dict)
                        and str(_mm.get("id") or "").strip().lower() == _m):
                    _model = str(_mm.get("id") or _m).strip()
                    break
            add(0, _base, _p.get("api_key") or "", _model, "bypass")
        # 2) 设置文件里 false / 未知的模型
        for p in provs:
            base = str(p.get("base_url") or "").strip()
            key = str(p.get("api_key") or "")
            if not base:
                continue
            for m in (p.get("models") or []):
                if not isinstance(m, dict) or not m.get("enabled", True):
                    continue
                mid = str(m.get("id") or "").strip()
                if not mid:
                    continue
                ent = _TOOL_CAPS_MEM.get(_tool_caps_key(base, mid))
                if ent and ent.get("mode") in ("native", "text"):
                    continue                    # native 不用探；text 已在 1) 里
                raw = m.get("tool_calls")
                if raw is True:
                    continue
                b = builtin_caps(mid)
                if raw is False:
                    add(1, base, key, mid, "manual_false")
                elif b.get("tool_calls") is None:
                    add(2, base, key, mid, "unknown")

        ready: list = []
        for item in sorted(cands, key=lambda x: x[0]):
            k = _tool_caps_key(item[1], item[3])
            if not probe_allowed(k, now, max_day):
                out["skipped"].append({"model": item[3], "base_url": item[1],
                                       "kind": item[4], "why": "限流（今日次数/6小时冷却）"})
                continue
            ready.append(item)
            if len(ready) >= lim:
                break
        if not ready:
            return out

        fn = probe or probe_tools_caps
        for _prio, base, key, mid, kind in ready:
            k = _tool_caps_key(base, mid)
            r: dict = {}
            try:
                r = await asyncio.wait_for(
                    fn(base, key, mid, self._tools_probe_timeout),
                    timeout=float(self._tools_probe_timeout) + 5.0)
                if not isinstance(r, dict):
                    r = {}
            except Exception as e:                                # noqa: BLE001
                r = {"ok": False, "tool_calls": None, "requests": 0,
                     "error": "%s: %s" % (type(e).__name__, e)}
            verdict = r.get("tool_calls")
            try:
                out["requests"] += int(r.get("requests") or 0)
            except (TypeError, ValueError):
                pass
            out["probed"].append({"model": mid, "base_url": base, "kind": kind,
                                  "tool_calls": verdict,
                                  "error": str(r.get("error") or "")[:200]})
            if verdict is True:
                mark_tools_available(base, mid, reason="恢复探测：通道已接受 tools",
                                     source="probe", sig_path=sig_path, sig=sig)
                _probe_note(k, now, ok=True)
                out["recovered"].append({"model": mid, "base_url": base, "kind": kind})
                log.info("✅ 工具能力恢复探测：「%s」现在接受 tools 声明 -> "
                         "清除内存旁路，下轮起恢复原生工具（地址 %s · 来源 %s）",
                         mid, base, kind)
            elif verdict is False:
                mark_tools_unavailable(base, mid, reason="恢复探测：通道仍拒绝 tools",
                                       source="probe", sig_path=sig_path, sig=sig)
                _probe_note(k, now, ok=False, retry_sec=retry_sec)
                out["kept"].append({"model": mid, "base_url": base, "kind": kind,
                                    "next_try_in": retry_sec})
                log.info("⚙️ 工具能力恢复探测：「%s」仍不接受 tools -> 继续文本协议，"
                         "%d 小时后再试", mid, int(retry_sec // 3600))
            else:
                _probe_note(k, now, ok=False, retry_sec=retry_sec)
                out["kept"].append({"model": mid, "base_url": base, "kind": kind,
                                    "next_try_in": retry_sec, "why": "结果未知"})
                log.info("⚙️ 工具能力恢复探测：「%s」结果未知（%s）-> 暂不改判定，"
                         "%d 小时后再试", mid, str(r.get("error") or "")[:80],
                         int(retry_sec // 3600))
        return out
    def _provider_chain(self, include_tripped: bool = False) -> list[dict]:
        """服务商链；构建逻辑见 llm/providers.py。"""
        deps = ProviderChainDeps(
            cfg=self._cfg, chain_strict=self.chain_strict, use_breaker=self.use_breaker,
            breaker_skip=self.breaker_skip, ttfb_timeout=self.ttfb_timeout,
            apply_settings=self._apply_ai_settings, read_settings=self._read_ai_settings,
            breaker_open=self._breaker_open, test_allows_base=test_allows_base,
            note_test_blocked=_note_test_blocked, logger=log,
            last_sig=getattr(self, "_provider_chain_sig", None),
        )
        chain = build_provider_chain(deps, include_tripped=include_tripped)
        self._provider_chain_sig = deps.last_sig
        return chain

    def _record_switch(self, frm: dict, to: dict, reason: str) -> None:
        """故障转移落一条**可查**记录（网页想统计"今天切了几次"）。

        运行日志页本来就能看到那条 ⚠️ 日志（root logger 的环形缓冲，内存、重启即丢）；
        这里再往 store 的 kv 落一份能长期统计的：
            failover:count:<YYYY-MM-DD> = 当天切换次数
            failover:last               = 最近一次详情（JSON）
        记账失败绝不能影响回复 —— 全部吞掉。
        """
        if self.store is None:
            return
        try:
            day = time.strftime("%Y-%m-%d")
            ck = "failover:count:" + day
            n = int(self.store.kv_get(ck, "0") or 0) + 1
            self.store.kv_set(ck, str(n))
            self.store.kv_set("failover:last", json.dumps({
                "ts": int(time.time()), "date": day, "count_today": n,
                "from": frm.get("name"), "from_model": frm.get("model"),
                "to": to.get("name"), "to_model": to.get("model"),
                "reason": reason[:200],
            }, ensure_ascii=False))
        except Exception as e:      # noqa: BLE001
            log.warning(f"记录故障转移失败（不影响回复）：{e}")

    # ---------------- 熔断器（task-65；2026-10-25 状态机已下沉 llm/breaker.py） ----------------
    def _breaker_key(self, prov: dict) -> tuple:
        return Breaker.key(prov)

    def _breaker_open(self, prov: dict) -> bool:
        return self.breaker.open(prov)

    def _breaker_fail(self, prov: dict, err: BaseException | None = None) -> None:
        self.breaker.fail(prov, err)

    def _breaker_ok(self, prov: dict) -> None:
        self.breaker.ok(prov)

    def breaker_state(self) -> list[dict]:
        return self.breaker.state()

    async def probe_provider(self, provider_id: str = "", model: str = "") -> dict:
        """手动预检：给某家发**一个最小请求**（max_tokens=8），看它能不能正常对话。

        网页「测试连接」按钮调它。返回可直接显示的 dict：
            {"provider","name","model","ok","ms","error","ts"}
        同时写进 kv（键 probe:<provider_id>，JSON），成功时**顺手重置这家的熔断状态**。
        · 停用的服务商也能测（用户想先测再启用）
        · ⚠️ 只作参考，不能替代运行时熔断（测的时候好不代表一直好）
        · ⚠️ 成本：只发一个 max_tokens=8 的最小请求，不会真的生成一段回复
        """
        self._apply_ai_settings()
        data = self._read_ai_settings()
        provs = [p for p in (data.get("providers") or []) if isinstance(p, dict)]
        pid = str(provider_id or "").strip()
        prov = next((p for p in provs if str(p.get("id") or "") == pid), None) if pid else None
        if prov is None and not pid:                      # 不传就测当前 active 那家
            aid = str(data.get("active_provider") or "").strip()
            prov = next((p for p in provs if str(p.get("id") or "") == aid), None)
            if prov is None and provs:
                prov = provs[0]
        if prov is None:                                  # 没有设置文件 -> 测 config.yaml 那家
            out = {"provider": "(config.yaml)", "name": "config.yaml", "model": self.model,
                   "ok": False, "ms": 0, "error": "服务商不存在（检查 ai_settings.json）",
                   "ts": int(time.time())}
            log.warning(f"预检失败：找不到服务商「{provider_id}」")
            return out

        names = [str(m.get("id") or "") for m in (prov.get("models") or [])
                 if isinstance(m, dict) and m.get("enabled", True)]
        mid = str(model or "").strip() or (str(data.get("active_model") or "").strip()
                                           if str(prov.get("id")) == str(data.get("active_provider"))
                                           else "") or (names[0] if names else "")
        base = str(prov.get("base_url") or "")
        key = str(prov.get("api_key") or "")
        t0 = time.perf_counter()
        ok, err = True, ""
        try:
            if not base or not mid:
                raise RuntimeError("这家没有 base_url 或可用模型")
            client = self._client_for(base, key)
            resp = await client.chat.completions.create(
                model=mid, messages=[{"role": "user", "content": "ping"}],
                max_tokens=8, timeout=min(self.stall_timeout, 15.0))
            msg = resp.choices[0].message
            if not (msg.content or "").strip() and not getattr(msg, "tool_calls", None):
                raise RuntimeError("空响应（连得上但吐不出内容）")
        except Exception as e:                       # noqa: BLE001
            ok, err = False, error_record(e)
        ms = (time.perf_counter() - t0) * 1000
        out = {"provider": str(prov.get("id") or ""), "name": str(prov.get("name") or ""),
               "model": mid, "ok": ok, "ms": round(ms), "error": err, "ts": int(time.time())}
        if ok:
            self._breaker_ok({"base_url": base, "model": mid, "name": prov.get("name")})
            log.info(f"🧪 预检「{out['name']}」/ {mid}：可用（{ms:.0f} 毫秒）")
        else:
            log.warning(f"🧪 预检「{out['name']}」/ {mid}：不可用（{err}）")
        if self.store is not None and out["provider"]:
            try:
                self.store.kv_set("probe:" + out["provider"],
                                  json.dumps(out, ensure_ascii=False))
            except Exception as e:                   # noqa: BLE001
                log.warning(f"预检结果写库失败（不影响显示）：{e}")
        return out

    def _aux_label(self) -> str:
        """辅助任务那家的可读名字（日志要写清楚"摘要用了谁"，别悄默默换家）。"""
        u = str(self._aux_base_url or "")
        host = u.split("//")[-1].split("/")[0] or u or "(未配置)"
        return f"{host}｜{self._aux_model_name or '?'}"

    async def _vendor_output_limit(self, provider: dict) -> int | None:
        """这一家这个模型，**厂商自己声明的**输出上限；读不到返回 None。

        🔴 2026-11-30（用户定，B 方案）：max_tokens 是"思考+正文共用"的输出上限，
        默认不该由本地写死 —— ais2api 的 /v1/models 里写着 gemini-4-hydrogen = 65536。
        取不到就返回 None，调用方保留本地预算（行为跟以前一样）。
        """
        if not getattr(self, "budget_from_vendor", True):
            return None
        p = provider or {}
        try:
            return await _model_limits.output_limit(
                str(p.get("base_url") or ""), str(p.get("api_key") or ""),
                str(p.get("model") or ""),
                transport=getattr(self, "_limits_transport", None))
        except Exception as exc:                                   # noqa: BLE001
            log.debug("厂商输出上限读取失败（用本地预算）：%s", exc)
            return None


    def _client_for(self, base_url: str, api_key: str, retries: int | None = None):
        """按 (base_url, api_key, timeout, 重试次数) 缓存 client。

        · 失败切换不该每次重建连接池；同一家的两个模型**复用同一个 client**。
        · 缓存键带上 timeout/retries：用户改了 ai.stall_timeout 之后立刻生效，不用重启。
        · 🔴 task-84：**对话链路传 retries=0**（SDK 不重试），重试由 _chat 自己按错误类型决定
          —— 否则超时会被 SDK 悄悄重试一次（2 × 25 = 50 秒），那正是用户等 64 秒的原因。
          不传就用配置里的 self.max_retries（探活 probe_provider 等仍走 SDK 重试）。
        """
        t = float(self.stall_timeout)
        r = int(self.max_retries if retries is None else retries)
        ck = (str(base_url), str(api_key), t, r)
        c = self._clients.get(ck)
        if c is None:
            c = _make_client(ck[0], ck[1], max_retries=r, timeout=t)
            self._clients[ck] = c
        return c

    def _ttfb_left(self, used: float) -> float:
        """首字节预算还剩多少（0 = 该功能关掉了）。留 50ms 给"已经到手的那一块"。"""
        if not self.ttfb_timeout:
            return 0.0
        return max(0.05, self.ttfb_timeout - used)

    def _total_left(self, t0: float) -> float:
        """总时长预算还剩多少（从 t0 算起）；0 = 整段不限（_wait_or_timeout 会一直等）。"""
        if not self.request_timeout:
            return 0.0
        return max(0.05, self.request_timeout - (time.perf_counter() - t0))

    async def _wait_or_timeout(self, coro, timeout: float, make_exc):

        task = asyncio.ensure_future(coro)

        def _swallow(t) -> None:
            if not t.cancelled():
                t.exception()

        # 2026-11-01：**任务一创建就挂异常回收**，不要只在超时分支挂。
        # 外层 _stream_chat/_chat 被取消时，asyncio.wait 会先被取消，
        # 原来就跳过了 add_done_callback；被取消的 stream 稍后抛 ReadError，

        task.add_done_callback(_swallow)
        if not timeout or timeout <= 0:
            return await task
        try:
            done, _pending = await asyncio.wait({task}, timeout=timeout)
        except asyncio.CancelledError:
            task.cancel()
            raise
        if task in done:
            return task.result()
        task.cancel()
        raise make_exc()

    async def _stream_chat(self, client, p: dict, messages: list[dict], kw: dict):

        req = dict(kw)
        req["stream"] = True
        # ⚠️ 首字节预算要从**发请求**开始算（真机踩到：连 bigmodel 建连/TLS 就花了 1.7 秒，
        #    如果只给 __anext__ 计时，一个"连不上但也不报错"的服务商要等满总超时才发现）
        t0 = time.perf_counter()
        # task-126：**这一次尝试**的首字节预算 —— 三级回退的结果已挂在链上（p["ttfb_timeout"]）；
        # 宽限期（默认 0）加在它后面：首字节超时后再等等，减少"对方已计费却被我们掐断"。
        _ttfb = float(p.get("ttfb_timeout") or self.ttfb_timeout or 0.0)
        if _ttfb:
            _ttfb += float(getattr(self, "ttfb_grace_sec", 0.0) or 0.0)

        def _left() -> float | None:
            """首字节剩余预算（0/未配 -> None = 不启用这条保护）。"""
            if not _ttfb:
                return None
            return max(0.05, _ttfb - (time.perf_counter() - t0))

        async def _open(with_usage: bool):
            extra_s = {"stream_options": {"include_usage": True}} if with_usage else {}
            return await client.chat.completions.create(
                model=p["model"], messages=messages, **extra_s, **req)

        try:
            stream = await self._wait_or_timeout(
                _open(True), _ttfb,
                lambda: _TTFBTimeout(
                    f"首字节超时（{_ttfb:.0f}s 内连响应头/第一块都没来）"))
        except Exception as e:                       # noqa: BLE001
            if "stream_options" not in str(e):
                raise
            log.warning(f"「{p['name']}」不认 stream_options.include_usage，"
                        f"改用不带 usage 的流式（token 会标「未知」）")
            stream = await self._wait_or_timeout(
                _open(False), _left(),
                lambda: _TTFBTimeout(
                    f"首字节超时（{_ttfb:.0f}s 内连响应头/第一块都没来）"))

        acc: dict = {"content": [], "reason": [], "tools": {}, "finish": "",
                     "usage": None, "chunks": 0, "last": None}

        async def absorb(agen) -> None:
            async for _chunk in agen:
                # 🔴 2026-10-07：单 chunk 解析失败**只丢这一块**，不让整条流白跑
                #    （SDK 对非标字段/新形态 chunk 会抛 —— 上游代理的转发形态随时可能变）。
                try:
                    _absorb_chunk(acc, _chunk)
                except Exception as _chunk_err:                  # noqa: BLE001
                    log.warning("🩹 跳过一块解析失败的 chunk（%s: %.80s）",
                                type(_chunk_err).__name__, str(_chunk_err))

        t_first = 0.0
        try:
            it = stream.__aiter__()

            async def _first_chunk():
                try:
                    return await it.__anext__()
                except StopAsyncIteration:
                    return None

            # ① 首字节：**连建连 + 第一块**都在 ttfb_timeout 预算里
            first = await self._wait_or_timeout(
                _first_chunk(), _left(),
                lambda: _TTFBTimeout(
                    f"首字节超时（{_ttfb:.0f}s 内一个 chunk 都没来）"))
            t_first = time.perf_counter() - t0

            async def chained():
                if first is not None:
                    yield first
                async for _c in it:
                    yield _c

            # ② 总时长：整段生成的上限（同样从发请求那一刻算起）
            await self._wait_or_timeout(
                absorb(chained()), self._total_left(t0),
                lambda: _TotalTimeout(
                    f"总时长超时（{self.request_timeout:.0f}s 还没生成完；已收到 "
                    f"{len(''.join(acc['content']))} 字正文 / "
                    f"{len(''.join(acc['reason']))} 字思考）"))
        finally:
            try:
                await stream.close()
            except Exception:                       # noqa: BLE001
                pass

        meta = {"ttfb": t_first, "total": time.perf_counter() - t0, "chunks": acc["chunks"]}
        resp = _fake_resp(acc, meta)

        #    流式路径原来**不做空响应判定**（空响应抛点只有非流式的 2500-2506）——
        #    二跳 0 字时 _fake_resp 直接返回空 resp，_chat 的「换下一家/加预算重试」
        #    根本看不到失败。补上与非流式**对称**的抛点：content 空 且 无 tool_calls
        #    -> 抛 _EmptyResponse（带 finish_reason/块结构诊断），走既有的重试与换家。
        _content = "".join(acc.get("content") or [])
        # 🔴 2026-10-08 根因修复：这里原来写的是 acc.get('tool_calls')，而 acc 里**根本没有这个键**
        #   （_absorb_chunk 写的是 acc["tools"]，见本文件 2356 行的 acc 定义）-> 取到的永远是
        #   None（假值），于是判定退化成「只要正文为空就失败」：模型返回的 **tool_calls 被整条
        #   丢弃**，然后换下一家，下一家照样丢……直到全链失败、群里等十来分钟才收到兜底。
        #   现场特征（2026-10-08 全天 12 次全链失败）：只发生在**要调工具的轮次**（天气/排行榜），
        #   且**跨四个厂商同时失败**——因为每一家都乖乖返回了 tool_calls，都被这一行扔掉。
        if not _content.strip() and not acc.get("tools"):
            # 🔴 2026-10-08 修：这里原来读 acc.get('finish_reason')，而 acc 里根本没有这个键
            #   （_absorb_chunk 写的是 acc["finish"]，见本文件 606 行）-> 每条流式空响应诊断

            #   让排查方向整体跑偏。现在：① 印 acc["finish"] 原值（空 = 上游压根没给 = 真截断）

            #      以及"思维链吃光预算 / 被截断 / 被安全策略拦"这类判词。
            _fin_raw = acc.get("finish") or ""
            _fin_txt = (repr(_fin_raw) if _fin_raw
                        else "空（上游未给 finish_reason -> 流未正常收尾）")
            raise _EmptyResponse(
                f"流式空响应（acc.finish={_fin_txt} · {acc['chunks']} 块 · "
                f"reasoning {len(''.join(acc.get('reason') or []))} 字）"
                f" | {_empty_diag(resp)}",
                resp=resp)
        # 2026-12-06（用户：「每一段发给 ai 的字数 / ai 发回的字数 / 耗时」）：
        # 正文里已经有首字节/整段/字数，这里把**只有拿到 usage 才知道的那两个数**（入/出 token）
        # 挂成指标 -> 运行日志右侧指标栏。拿不到 usage 就一个都不挂（不编数字）。
        _um = {}
        _u = acc.get("usage")
        if _u is not None:
            _pt = getattr(_u, "prompt_tokens", None)
            _ct = getattr(_u, "completion_tokens", None)
            if _pt:
                _um["入"] = "{:,} tok".format(int(_pt))
            if _ct:
                _um["出"] = "{:,} tok".format(int(_ct))
        log.info(f"⏱️ 「{p['name']}」流式：首字节 {t_first:.1f}s · 整段 {meta['total']:.1f}s · "
                 f"{len(''.join(acc['content']))} 字 · {acc['chunks']} 块 · "
                 f"usage={'有' if acc['usage'] is not None else '无'}",
                 extra={"metrics": _um} if _um else None)
        return resp

    async def _chat_chain(self, messages: list[dict], chain: list, aux_key: str = "", **kw):
        """2026-10-09（收敛）：沿自定义链依次试 —— 每家用 only_provider 打一次。

        这是主回复/摘要/动态/规划共用的那层「按我配的顺序试」；全挂抛最后一个异常，
        由调用方决定回落主链还是降级（各任务策略不同，所以这里不替它决定）。

        与 _chat 的关系：_chat(only_provider=...) 本来就是「只打这一家」，
        所以这里只是把 chain 里的几家按顺序各打一次，不重复实现换家/熔断/记账。
        失败照常记账（_chat 内部已记失败那几家）。
        """
        last = None
        _n = len(chain or [])
        # 🔴 2026-10-11（需求 8）：**该功能自己的默认时长**（aux.<key>.default_timeout）。
        #    链项手填的优先；没填的落到这里；再没有才是 self.ttfb_timeout。
        _def_t = self.ttfb_timeout
        if aux_key:
            try:
                _def_t = default_tmo(self._read_ai_settings() or {}, aux_key, self.ttfb_timeout)
            except Exception:                                      # noqa: BLE001
                _def_t = self.ttfb_timeout
        for _i, _it in enumerate(chain or []):
            _label = str((_it or {}).get("label") or (_it or {}).get("model") or "?")
            try:
                if _i:
                    log.info("🔗 自定义链：前 %d 家失败，第 %d/%d 家「%s」接上", _i, _i + 1, _n, _label)
                return await self._chat(
                    messages,
                    only_provider=((_it or {}).get("base_url"), (_it or {}).get("api_key"),
                                   (_it or {}).get("model"),
                                   (_it or {}).get("timeout") or _def_t),
                    **kw)
            except Exception as e:                                 # noqa: BLE001
                last = e
                log.warning("🔗 自定义链：第 %d/%d 家「%s」失败（%s: %s），换下一家",
                            _i + 1, _n, _label, type(e).__name__, str(e)[:60])
        raise last if last is not None else RuntimeError("自定义链是空的")

    def _provider_runtime(self):
        return ProviderLoopRuntime(self, globals())

    async def _chat(self, messages: list[dict], *, kind: str = "", group_id: str = "",
                    speaker: str = "", **kw):
        """一次模型调用的故障转移循环；实现见 llm/provider_loop.py。"""
        return await run_chat(self._provider_runtime(), messages, kind=kind,
                              group_id=group_id, speaker=speaker, **kw)


    # ---------------- 生成 ----------------
    async def reply(
        self,
        question: str,
        speaker: str,
        history: list[dict] | None = None,
        context: str = "",
        image: bytes | None = None,
        image_mime: str = "image/jpeg",
        images: list | None = None,        # [(bytes, mime), ...] 多张图（优先于 image）
        group_id: str = "",
        summary: str = "",
        hint: str = "",
        question_ts: float | int | None = None,
    ) -> str:
        # 🔴 task-112：这一轮请求的 request_id —— 主回复 + 工具循环第二轮 + 每次重试换家共用它，
        #    网页才能"点那条回复看它当时的完整上下文"。
        #    bot.py 会先 set 好（它要用同一个 id 写库）；这里兜底：别的调用方（测试/网页手动触发）也能有。
        prompt_log.ensure_request_id()
        system = self.persona(group_id)
        # 知识库检索走 retrieval 契约（默认 legacy 适配器；换实现只改 retrieval.impl）
        _kb = await build_retriever(brain=self).retrieve(
            RetrieveRequest(query=question, group_id=group_id, speaker=speaker,
                            top_k=0, history=history, summary=summary))
        system = system.replace(
            "{knowledge}",
            _kb.text,
        ).replace("{now}", time.strftime("%Y-%m-%d %H:%M"))     # 时间线对齐（人设里写 {now}）

        msgs: list[dict] = [{"role": "system", "content": system}]

        # ⚠️ 表情标签是**动态**的 —— 用户可以在网页上加自定义情绪（比如「阴阳怪气」）。
        #    以前这个词表写死在 persona.md 里，导致自定义标签加了也白加：
        #    机器人不知道有它，永远不会写 [表情:阴阳怪气]。
        #    所以每次请求都从表情库现读一遍。
        tags = self.sticker_tags()
        if tags:
            # 🔴 2026-10-06：整段模板可编辑（人设页「表情标签提示词」卡）—— 静态文案归用户管，
            #    只有 {tags} 占位符由表情库实时词表替换（用户要求：动态注入 + 其余可编辑）。
            msgs.append({"role": "system", "content": prompt_files.sticker_tags_text(tags)})

        # context 是 retrieve.build_context() 拼好的三层文本，自带分区标注，原样附加
        if context:
            msgs.append({"role": "system", "content": prompt_files.strip_md(context)})   # 🔴 注入前剥 `**`（摘要是模型自己写的 ✗ 会教坏它）

        # 场景说明（塔罗/运势/签到这类特殊场景由 bot.py 传进来）
        if hint:
            msgs.append({"role": "system", "content": hint})

        # 滚动摘要：把已经滑出短期窗口的对话压成一段备忘。
        # 参考类脑娘的 personal_summary —— 这样聊多久都不会"忘掉前面聊过什么"。
        if summary:
            msgs.append({
                "role": "system",
                "content": f"【这段对话之前聊过的内容（已压缩成备忘）】\n{summary}",
            })

        # 🔴 task-87：窗口读配置（self.history_keep = behavior.summary_keep_messages），
        #   以前写死 [-20:]，比压缩保留的 24 条少 4 条 —— 那 4 条对模型彻底不可见。
        # 🔴 2026-10-06：网页「压缩水位」可调 —— 发送窗口与压缩保留**同一个 kv**（见 _summary_window）。
        _sw_trig, _sw_keep = self._summary_window()
        # getattr 兜底：测试里的 FakeBrain / 老调用方没有这个属性时按默认（整段发送）。
        _history_for_turn = history_for_turn(history, _sw_keep,
                                             getattr(self, "send_full_buffer", True))
        msgs += _history_for_turn
        # 2026-10-28：时间锚点只在本轮临时注入，不写 history；

        _anchor = _time_anchor_text(_history_for_turn, now_ts=time.time(),
                                    question_ts=question_ts)
        if _anchor:
            msgs.append({"role": "system", "content": _anchor, "ts": int(time.time())})

        # ---- 方案 A（09 §2）：第 2/4 次**共享同一段上下文前缀** ----
        #   · 只算一次（R2 直接用；R4 从 request_id 取，保证逐字节一致）；
        #   · 顺序沿用现有上下文结构：群聊背景 -> 备忘 -> 完整上下文 -> 细检索 -> 当前问题；
        #   · 人设/系统附加/表情标签**不进来**；细检索有界（不把整库塞进规划轮）。
        _shared_prefix = ""
        # A6：**任何会启用 R4 的配置**都要有前缀（memory_worker=on 而 R3 仍挂工具时也要），
        #     否则第 4 次会变成"没有上下文的记忆判断"。
        if (self._tool_plan_mode() != _tool_plan.MODE_OFF
                or self._main_reply_tools_none() or self._r4_enabled()):
            _shared_prefix = self._shared_prefix_for(
                question=question, history=_history_for_turn, summary=summary,
                context=context, kb=_kb)
            try:
                from memory import worker as _memory_worker
                _memory_worker.remember_prefix(prompt_log.current_request_id(), _shared_prefix)
            except Exception:                                # noqa: BLE001 - 前缀没存上只影响 R4
                pass
        # ---- 第 2 次：工具规划（**off 时整段不执行**，默认 off）----
        #   shadow  : 只规划 + 留痕；不执行工具；主回复 msgs/extra/tools 一个字都不改
        #   execute : 规划 -> 只读白名单工具 -> 证据文本块放到当前 user 之前
        #   ⚠️ 不管哪种模式，这里都**不改 tools**（R3 不挂工具是 main_reply_tools=none 的事）。
        #   ⚠️ 失败/超时/坏 JSON/空输出只会让 _evidence_text 为空，绝不阻塞回复（09 §8）。
        _evidence_text = ""
        if self._tool_plan_mode() != _tool_plan.MODE_OFF:
            _evidence_text = await self._tool_plan_stage(
                question=question, speaker=speaker, group_id=group_id,
                history=_history_for_turn, summary=summary, kb=_kb,
                shared_prefix=_shared_prefix)


        # 「发了好几张自拍让它分析颜值」时只带最后一张是不够的）
        pics: list = []
        used_vision = False             # 🔴 task-93：这一轮是不是"真的带了图给模型看"

        #    等于一张空 base64 图，模型**确信自己看到了图**，然后开始编

        _bad_pics = 0
        if images:
            for _b, _m in images:
                if _plausible_image(_b):
                    pics.append((_b, _m or "image/jpeg"))
                else:
                    _bad_pics += 1
        elif image:
            if _plausible_image(image):
                pics = [(image, image_mime)]
            else:
                _bad_pics = 1
        if _bad_pics:
            log.warning(f"🖼️ 丢弃 {_bad_pics} 张**无效图片数据**（不当图看，"
                        f"免得模型以为自己看到了图）")

        # ---- 当前模型支持什么（vision / tool_calls）：不支持的能力别硬发 ----
        caps = self._active_caps()

        # 🔴 设计原则（用户明确要求，task-122）——
        #    「**用户的输入消息一定要完整保留**；前面的历史消息 / 摘要可以压缩，
        #      **但不能压缩最新的用户消息**」
        #    · 下面三个分支（带图 / 看不到图 / 普通）都必须放**完整的 question**，
        #      **不许对当前这条做任何截断 / 采样 / 摘要**（历史可以，当前这条不行）；
        #    · 想在这儿或别处截断 question 的 -> **先问 why**（用户明确要求过）；
        #    · 回归守着：`tests/test_user_message_integrity.py`（**逐字比对**，
        #      覆盖 普通 / 带图 / 引用 / 工具轮 四条入口）。改一条别漏了别的。

        # 🔴 task-130①：**带不带图不再在入口按 active 决定** —— 那是"换家后能力判断错位"的根：
        #    主家（能看图）失败 -> 换到"不收图"的家时，图还留在 messages 里 -> 400。
        #    现在只准备两样素材：pics（图）和 _vision_note（这家看不到图时补的话），
        #    真正拼进去由 _chat 在**每一家**上按那一家的能力决定（_attach_images）。
        # ⚠️ 两件事分开（task-130）：
        #    · **带不带图** -> 每一家各自判（在 _chat 里按那一家的 caps）
        #    · **挡位**（temperature / max_tokens）-> 仍按**入口那家（active）**选，和旧行为一致
        #    🔴 而「看不到图」的那句说明**只要本轮带了图就必须准备**（跟入口那家能不能看无关）——
        #       以前它写在上面的分支里，导致"入口这家不收图"时说明丢了，备用家也收不到说明（真 bug，test_caps 抓到）。
        _vision_note = ""
        if pics:
            _vision_note = (f"（对方发了 {len(pics)} 张图，但你这个模型看不到图片内容 —— "
                            f"别装作看到了，直接说你看不到图）")
        _active_vision = bool(self._active_caps().get("vision", True))
        if pics and _active_vision:
            temperature = self.image_temperature
            max_tokens = self.image_max_tokens
            total = sum(len(b) for b, _m in pics)
            log.info(f"🖼️  带图请求：{len(pics)} 张 / 共 {total} 字节，temperature={temperature}"
                     f" · max_tokens={max_tokens} · 挡位={self.image_reasoning_effort or '(不声明)'}"
                     f"（按**每一家**的 vision 能力决定发不发）")
        else:
            temperature = self.temperature
            max_tokens = self.max_tokens
        # 阶段 B：只读工具的证据放在**当前 user 消息之前**（契约 §6：主回复消费证据写回复）。
        # 没有证据（没规划 / 没调用 / 全部失败）时一个字节都不加。
        if _evidence_text:
            msgs.append({"role": "system", "content": _evidence_text})
        msgs.append({"role": "user", "content": f"{speaker}：{question}",
                     "ts": int(question_ts or time.time())})  # 图在 _chat 里按家拼

        # ---- 自动记忆：把 save_memory 工具挂上，模型自己决定记不记 ----
        # ⚠️ 挂之前先看当前模型支不支持工具调用：不支持就**不挂**（白送 ~1.5k 字符 schema，
        #    还可能直接 400）。降级方式是"如实说"，不是报错、也不是换模型。
        # 🔴 2026-10-29 阶段 C：none = **不调 _learn_tools**、不挂 tools/tool_choice（工具交给前置规划器）
        _main_tools_none = self._main_reply_tools_none()
        tools = None if _main_tools_none else self._learn_tools()
        if _main_tools_none:
            log.debug("⚙️ 主回复不挂工具（main_reply_tools=none）—— 省掉工具 schema，也不会有工具轮")
        _tools_rejected_by_caps = bool(tools) and not caps.get("tool_calls", True)
        if _tools_rejected_by_caps:
            log.info(f"⚙️ 当前模型（{self.model}）声明不支持工具调用 -> 本次不挂 tools"
                     f"（省掉工具 schema，也避免 400）")
            tools = None
            # ⚠️ 这段是「模型不支持工具调用」的**真话**；main_reply_tools=none 时走不到这里
            #    （tools 恒为 None）—— 否则就是拿假话向用户甩锅（审计 P0-5）。
            msgs.append({"role": "system", "content":
                         "【本次没有联网/记忆工具】当前模型不支持工具调用。"
                         "如果用户问的是天气、热搜、实时新闻这类必须联网才能知道的事，"
                         "就如实说「我这个模型不能联网，换个模型再问」，**不要编**。"})
        # 文本协议（[记住] / [tool]）：auto = 现状（**模型不支持 native tools 时**才开）；
        # none 模式默认关（防隐形后门）。
        # ⚠️ 判据必须是"被能力挡下来"，不是"这轮没有可挂的工具" —— 后者（learn/web 全关）
        #    以前**不挂文本协议**，改成挂上就等于悄悄改了线上行为。
        _text_tools_on, _text_memory_on = self._text_protocol_mode(
            has_native_tools=not _tools_rejected_by_caps)
        if _text_memory_on:
            # 2026-10-18: 文本协议自动记忆（不支持 tools 的模型也能记事实）
            msgs.append({"role": "system", "content": _TEXT_MEMORY_HINT})
        if _text_tools_on:
            # 2026-10-18: 文本工具协议（native tools 不可用时也能用工具）
            msgs.append({"role": "system", "content": _TEXT_TOOL_HINT})
        # 🔴 task-103②：**末尾行为提醒** —— 追加到最后一条 user 消息末尾（越靠后权重越高；
        #    塞人设里会被 2600 字淹没）。只写人设里没有的两点，重复的一个人都不加。
        if getattr(self, "tail_reminder_on", False):
            msgs = with_tail_reminder(msgs, tail_text(getattr(self, "tail_reminder_text", "")))
        # 🔴 task-93：带图请求走**带图专用挡位**（默认 low，思考≈0），主回复不动
        # 🔴 task-130①：这里只按"本轮带没带图素材"选挡位（实际发不发由每一家自己判）
        extra: dict = self._request_extra("image" if pics else "")
        if tools:
            extra["tools"] = tools
            extra["tool_choice"] = "auto"

        # 🔴 故障转移在这一行**内部**完成（_chat 依次试每一家），上层拿到的永远是一个结果 ——
        #    所以结构上不可能重复回答。绝不要在这外面再套重试。
        # 🔴 task-130①：图不再塞进 msgs，而是把素材交给 _chat，**由每一家按自己的能力决定**。
        try:
            resp, _prov = await self._chat(
                msgs, temperature=temperature, max_tokens=max_tokens,
                kind="reply", group_id=group_id, speaker=speaker,
                pics=pics, vision_note=_vision_note, **extra)
        except Exception as e:                       # noqa: BLE001
            # 🔴 task-130②：**兜底** —— 万一某家回了"图片参数不合法"的 400
            #    （我以为你收图、其实你不收），**去掉图片再走一遍**（只一次，防死循环）。
            #    ⚠️ 其它 400 一律照旧不重试（task-84 的规矩），只有"与图有关"才走这条路。
            if pics and _caps_error_kind(str(e)) == "image":
                log.warning(f"⚠️ 带图被拒（400 与图片有关：{error_record(e, log=True)}）-> "
                            f"去掉图片重试一次（服务商无关的兜底）")
                pics = []
                resp, _prov = await self._chat(
                    msgs, temperature=temperature, max_tokens=max_tokens,
                    kind="reply", group_id=group_id, speaker=speaker,
                    pics=[], vision_note=_vision_note, **extra)
            else:
                raise
        self._record_usage(resp, "reply", group_id=group_id, speaker=speaker,
                           model=_prov["model"], provider=_prov_name(_prov))
        # 2026-10-18（A · 失败自动降级的收尾）：_chat 里刚刚把这个模型降成文本协议
        #   -> 这一轮按「没挂 tools」走（解析 [tool] 标记），后续轮次用 extra 时也别再带上。
        if tools:
            _ent = self._tools_mem_override(_prov.get("base_url", ""), _prov.get("model", ""))
            if _ent and _ent.get("mode") == "text":
                log.info("⚙️ 本轮已降级为文本协议（%s）-> 不再挂 tools；下一轮起带文本协议提示",
                         _prov.get("model") or "?")
                tools = None
                extra = _strip_tools(extra)

        assistant_msg = resp.choices[0].message
        # ⚠️ 空回复守卫：有思维链的模型会先花 max_tokens 生成 reasoning_content，
        #    预算不够时 finish_reason=length 且 content 为空 —— 机器人就"什么都不说"。

        _finish = getattr(resp.choices[0], "finish_reason", "")
        if not (assistant_msg.content or "").strip() and not getattr(assistant_msg, "tool_calls", None):
            log.warning(f"⚠️ 模型返回了空内容（finish={_finish}，完={getattr(resp.usage, 'completion_tokens', '?')}，"
                        f"tools={len(tools or [])}）——多半是 max_tokens 被思维链吃光；这一轮无法回复")
        calls = getattr(assistant_msg, "tool_calls", None)

        if tools and calls:
            # 模型决定要记东西：执行工具 -> 把结果喂回去 -> 拿最终回复
            text = await self._run_memory_tools(
                msgs, assistant_msg, calls, temperature, max_tokens,
                group_id=group_id, speaker=speaker, extra=extra,
                pics=pics, vision_note=_vision_note,
            )
            if text.strip():
                return prompt_files.strip_md(text).strip()   # 🔴 2026-10-06 发出去前剥 markdown（微信不渲染 ✗；reply 唯一出口 ✓）
        _content = (assistant_msg.content or "").strip()
        # 2026-10-18: 文本协议工具调用（native tools 不可用时的等价路径，最多 3 轮）
        # 🔴 2026-10-29：文本协议有**独立开关**（ai.text_tools / ai.text_memory）。
        #    关掉时**只剥标记、不执行** —— 既不能偷偷执行（阶段 C 的隐形后门），
        #    也不能把 [tool]/{...} 这种协议文本原样发给群里。
        _exec_tools_on = _resolve_text_switch(
            getattr(self, "text_tools", "auto"), native_tools=False,
            main_tools_none=_main_tools_none)
        _exec_memory_on = _resolve_text_switch(
            getattr(self, "text_memory", "auto"), native_tools=False,
            main_tools_none=_main_tools_none)
        if not tools and _content:
            _rounds = 0
            while _rounds < 3:
                _clean, _calls = self._extract_text_tools(_content)
                if not _calls:
                    break
                _content = _clean
                if not _exec_tools_on:
                    log.info("⚙️ [tool] 文本协议已关闭（text_tools=%s）-> 只剥标记不执行（%d 条）",
                             getattr(self, "text_tools", "auto"), len(_calls))
                    break
                _results = await self._run_text_tools(_calls, group_id, speaker)
                msgs.append({"role": "assistant", "content": _content or "（调用工具）"})
                msgs.append({"role": "user", "content":
                             "【工具结果】\n" + _results +
                             "\n\n请基于以上结果继续回答用户。不要再输出 [tool] 标记，"
                             "除非你还必须用另一个工具。"})
                try:
                    _resp2, _prov2 = await self._chat(
                        msgs, temperature=temperature, max_tokens=max_tokens,
                        kind="reply", group_id=group_id, speaker=speaker,
                        pics=[], vision_note="", **extra)
                except Exception as e:                       # noqa: BLE001
                    log.warning("文本工具第二轮请求失败（用已有内容回复）: %s", e)
                    break
                try:
                    self._record_usage(_resp2, "reply", group_id=group_id, speaker=speaker,
                                       model=_prov2["model"], provider=_prov_name(_prov2))
                except Exception:                            # noqa: BLE001
                    pass
                _content = (_resp2.choices[0].message.content or "").strip()
                _rounds += 1
            if _content:
                if _exec_memory_on:
                    _content = await self._apply_text_memory(_content, group_id, speaker)
                else:
                    # 关掉时仍要剥掉 [记住]{...}（绝不把协议文本发给用户），只是**不写库**
                    _stripped, _payload = parse_memory_marker(_content, log)
                    if _payload is not None:
                        log.info("⚙️ [记住] 文本协议已关闭（text_memory=%s）-> 只剥标记不写库",
                                 getattr(self, "text_memory", "auto"))
                    _content = _stripped
        return _content

    # ---------------- 三段调用 · 第 2 轮（工具规划 / 只读执行，2026-10-29） ----------------
    def _tool_plan_mode(self) -> str:
        """三态开关（off / shadow / execute）；没配置/属性缺失/读坏了都按 **off**（fail-closed）。"""
        try:
            cfg = getattr(self, "tool_plan_cfg", None)
            return str(getattr(cfg, "mode", "") or "") or _tool_plan.MODE_OFF
        except Exception:                                    # noqa: BLE001
            return _tool_plan.MODE_OFF

    def _r4_enabled(self) -> bool:
        """第 4 次（记忆判断）这一轮会不会开？—— 决定要不要构造共享前缀（审计 A6）。

        与 memory.worker.enabled() 同源：auto 只在 main_reply_tools=none 时开；
        memory_worker=on 时无论 R3 挂不挂工具都要开。
        """
        try:
            from memory import worker as _mw
            cfg = getattr(self, "_cfg", None)
            return bool(_mw.enabled(cfg if isinstance(cfg, dict) else {},
                                    learn_enabled=bool(getattr(self, "learn_enabled", True))))
        except Exception:                                    # noqa: BLE001
            return False

    async def _direct_search(self, query: str, group_id: str = "") -> str:
        """A7：R2 的 search 直连检索 —— 只做一次本地知识库检索，**不触发 kb_plan**。

        走 load_knowledge（store 检索 + 画像），同步函数丢到线程里跑，不阻塞事件循环。
        失败/空 -> 空串（执行层会翻成"没有证据"，不影响回复）。
        """
        def _run() -> str:
            try:
                return str(self.load_knowledge(str(query or ""), group_id=str(group_id or ""))
                           or "")
            except Exception as e:                           # noqa: BLE001
                log.warning("🧰 直连检索失败（当轮无证据）：%s", e)
                return ""
        return await asyncio.to_thread(_run)

    def _shared_prefix_for(self, *, question: str, history, summary: str,
                           context: str, kb) -> str:
        """第 2/4 次的共享上下文前缀（契约 09 §2；纯字符串拼装，不读库不发网络）。"""
        return _preflight.build_shared_prefix(_preflight.SharedPrefix(
            question=str(question or ""),
            history=list(history or []),
            summary=str(summary or ""),
            context=str(context or ""),
            fine=str(getattr(kb, "text", "") or ""),
            now=time.strftime("%Y-%m-%d %H:%M"),
        ))

    def _toolplan_budget(self) -> float:
        """工具规划这一轮的**外层等待上限**（秒）；0 = 用代码默认。

        2026-11-08（用户问「我配 60s 就是 60s 吗」）：外层 asyncio.wait_for 原来写死 6/40，
        跟网页上配的 aux.toolplan 时长**没有联动** —— 配 60 也只等到 40。
        现在：外层 = 链里各家超时之和（没填就用 aux.toolplan.default_timeout）+2s 余量，
        每轮现读 ai_settings，网页改完下一轮就生效。
        显式写 `ai.tool_plan.timeout` 时仍以它为准（那是用户主动钉死的值）。
        """
        try:
            st = self._read_ai_settings() or {}
            a = resolve_aux(
                st, "toolplan",
                base_url=str(self._cfg.get("base_url") or ""),
                api_key=str(self._cfg.get("api_key") or ""),
                model=str(self.model or ""),
            )
            dt = default_tmo(st, "toolplan", self.ttfb_timeout)
            chain = list(a.get("chain") or [])
            if chain:
                total = sum((float((it or {}).get("timeout") or 0) or dt) for it in chain)
            else:
                total = dt
            return float(total) + 2.0 if total > 0 else 0.0
        except Exception as e:                                  # noqa: BLE001
            log.warning("🧭 工具规划预算解析失败（用代码默认）：%s", e)
            return 0.0

    async def _tool_plan_stage(self, *, question: str, speaker: str, group_id: str,
                               history, summary: str, kb, shared_prefix: str = "") -> str:
        """第 2 轮：规划（+ 阶段 B 只读执行），返回要插进主回复的证据文本（无证据 -> ""）。

        边界（别把这段写成第二个主回复）：
          · 输入 = **共享上下文前缀**（与第 4 次逐字节一致）+ 阶段尾段（工具目录/任务）；
          · system 用 prompts.prompt_files.tool_plan_text()（网页可编辑的唯一源）；
          · 模型调用注入 _aux_chat('toolplan')（未配置 = 主链，故障转移/记账共用）；
          · 结果只是 ToolPlan；工具执行在 llm/tool_exec.py（白名单 search / web_search）；
          · **本方法绝不抛**：规划/执行怎么坏，这一轮都只是"没有证据"，回复照常。
        """
        try:
            import llm.web_tools as web_tools
            from app import tool_registry as tr
            # 目录 = 计划且允许执行的工具（方案 A：search + web_search）；连不上后端就不进目录
            catalog = _tool_plan.live_catalog(
                names=_tool_exec.EXEC_WHITELIST, web_tools=web_tools, registry=tr,
                direct=("search",))   # A7：search 直连 -> 不依赖注册表绑定
            if not catalog:
                log.info("🧭 工具规划跳过：没有可执行的只读工具（search/web_search 都没接线）")
                return ""
            ctx = _tool_plan.PreflightContext(
                question=str(question or ""),
                history=list(history or []),
                summary=str(summary or ""),
                queries=self._tool_plan_queries(kb),
                retrieval_status=self._tool_plan_retrieval_status(kb),
                group_id=str(group_id or ""), speaker=str(speaker or ""),
                now=time.strftime("%Y-%m-%d %H:%M"),
            )
            deps = _tool_plan.ToolPlanDeps(
                chat=lambda msgs, **kw: self._aux_chat("toolplan", msgs, **kw),
                config=_tool_plan.with_timeout(self.tool_plan_cfg, self._toolplan_budget()),
                record_usage=self._record_usage,
                catalog=catalog,
            )
            # 方案 A：共享前缀 + 原生 tools（search / web_search）；空输出合法
            plan = await _tool_plan.plan_tools(
                ctx, deps=deps, shared_prefix=shared_prefix,
                tools=_tool_plan.tool_schemas(catalog))
            if not plan.has_calls:
                return ""
            if not self.tool_plan_cfg.executes:
                # shadow：只规划、只留痕 —— **不执行**、不改变主回复（契约 §11 阶段 A）
                return ""
            evidences = await _tool_exec.run_readonly(
                plan.calls, group_id=str(group_id or ""),
                account_id=str(getattr(self, "account_id", "") or ""),
                deps=_tool_exec.ToolExecDeps(
                    web_tools=web_tools,
                    registry=tr,          # search 的兜底通道（直连不可用时）
                    # A7：search 直连 load_knowledge —— 不触发 kb_plan、不多花一次模型调用
                    direct_search=lambda q: self._direct_search(q, str(group_id or "")),
                    max_calls=min(self.tool_plan_cfg.max_calls, _tool_exec.MAX_CALLS),
                    max_chars=_tool_exec.DEFAULT_MAX_CHARS,
                ),
            )
            _evidence = _tool_exec.render_evidence_block(evidences)
            if _evidence:
                # 第 4 轮（Memory Worker）的输入之一：本轮工具证据。失败只 debug（收尾不是必需）
                try:
                    from memory import worker as _memory_worker
                    _memory_worker.remember_evidence(prompt_log.current_request_id(), _evidence)
                except Exception:                            # noqa: BLE001
                    pass
            return _evidence
        except Exception as e:                               # noqa: BLE001 - 绝不拖垮回复
            log.warning("🧭 工具规划阶段失败（本轮没有工具证据，回复照常）：%s", e)
            return ""

    @staticmethod
    def _tool_plan_queries(kb) -> list:
        """第 1 轮（R1）的 queries —— 从检索结果里读，不再跑一次规划。"""
        plan = getattr(kb, "plan", None)
        raw = plan.get("keywords") if isinstance(plan, dict) else None
        return [str(x) for x in (raw or [])][:3]

    @staticmethod
    def _tool_plan_retrieval_status(kb) -> str:
        """检索执行状态（给 planner 判断"要不要再查"）：need / 命中数 / 降级 / 注入字数。"""
        bits: list[str] = []
        plan = getattr(kb, "plan", None)
        if isinstance(plan, dict) and plan.get("need") is not None:
            bits.append("need=%s" % ("true" if plan.get("need") else "false"))
        trace = getattr(kb, "trace", None)
        if isinstance(trace, dict):
            if trace.get("items_count") is not None:
                bits.append("hits=%s" % trace.get("items_count"))
            if trace.get("degraded"):
                bits.append("degraded")
            if trace.get("error_code"):
                bits.append("error=%s" % str(trace.get("error_code"))[:40])
        bits.append("chars=%d" % len(str(getattr(kb, "text", "") or "")))
        return "；".join(bits)

    # ---------------- 阶段 C：主回复去工具化（2026-10-29） ----------------
    def _main_reply_tools_none(self) -> bool:
        """主回复这轮是不是"一个工具都不挂"；没配置/属性缺失 = auto（现状）。"""
        value = str(getattr(self, "main_reply_tools", MAIN_REPLY_TOOLS_AUTO) or "").strip().lower()
        return value == MAIN_REPLY_TOOLS_NONE

    def _text_protocol_mode(self, *, has_native_tools: bool) -> tuple[bool, bool]:
        """这轮挂哪几段文本协议提示 -> (text_tools_on, text_memory_on)。

        auto 的判据与现状一致：**只有 native tools 挂不上时才开**；
        main_reply_tools=none 时 auto 一律**关**（否则就是阶段 C 的隐形后门，审计 P0-5）。
        on/off 是独立开关：用户明确要就开、明确不要就关。
        """
        main_none = self._main_reply_tools_none()
        return (
            _resolve_text_switch(getattr(self, "text_tools", "auto"),
                                 native_tools=has_native_tools, main_tools_none=main_none),
            _resolve_text_switch(getattr(self, "text_memory", "auto"),
                                 native_tools=has_native_tools, main_tools_none=main_none),
        )

    # ---------------- 工具调用（自动记忆 + 实时信息） ----------------
    def _learn_tools(self):
        """返回 OpenAI 的 tools 数组；一个都不可用时返回 None（对话照常进行）。

        现在**挂给模型的工具**：
          · save_memory       —— 记住值得长期记住的事实（learn.py）
          · web_search        —— 联网搜索（tools/web_tools.py，需 key；ai.search.enabled 关掉就不挂）
          · search/summary/kb —— 公共工具注册表里**已接线**的三个只读工具（阶段 7）。
            schema 的唯一来源 = DEFAULT_REGISTRY 的 ToolSpec；没 bind_backend 的不挂。
        🔴 2026-10-06（用户要求：只留 web_search 一个联网工具）：get_weather / get_hot_topics
           **已从工具定义里摘掉**（模型看不到 = 不会再想着调）；函数体保留在 tools/web_tools.py
           （execute 的分发也在），哪天想恢复把定义加回去即可。
        模型的**知识是过期的**，时效性问题必须靠 web_search，不然它只能编。
        """
        if self.store is None and not self.learn_enabled:
            return None
        tools: list[dict] = []
        if self.learn_enabled:
            try:
                from memory import learn
                tools.append(learn.save_memory_tool())
            except Exception as e:
                log.warning(f"自动记忆不可用（{e}）")
        if self.web_enabled:
            try:
                import llm.web_tools as web_tools
                tools.extend(web_tools.web_tools(self.default_city))
            except Exception as e:
                log.warning(f"实时信息工具不可用（{e}）")
        try:
            tools.extend(self._registry_tools())
        except Exception as e:
            log.warning(f"公共工具（search/summary/kb）不可用（{e}）")
        return tools or None

    def _registry_tools(self) -> list[dict]:
        """从公共工具注册表取「已接线」的 search/summary/kb，转成 OpenAI function 格式。

        只挂 wired=True 的：没绑定后端的工具调了必然 ToolUnavailable，
        送 schema 只会让模型白调一次（fail-closed 的正确姿势是「不暴露」）。
        schema 唯一来源 = DEFAULT_REGISTRY 里的 ToolSpec（name/description/parameters）。
        """
        try:
            from app import tool_registry as tr
        except Exception as e:
            log.warning(f"公共工具注册表不可用：{e}")
            return []
        out: list[dict] = []
        for name in _REGISTRY_TOOL_NAMES:
            try:
                if not tr.has_backend(name):
                    continue
                spec = tr.DEFAULT_REGISTRY.get(name)
                if spec is None:
                    continue
                out.append({
                    "type": "function",
                    "function": {
                        "name": spec.name,
                        "description": spec.description,
                        "parameters": json.loads(json.dumps(spec.parameters, ensure_ascii=False)),
                    },
                })
            except Exception as e:
                log.warning(f"取公共工具 {name} 的定义失败（跳过）：{e}")
        return out

    def _memory_target(self, group_id: str) -> str:

        if group_id and group_id in self.sandbox_groups:
            return group_id
        return ""

    def _extract_text_tools(self, text: str) -> tuple:
        """从回复里抽出 [tool] {json} 标记；解析见 llm/tool_protocol.py。"""
        return extract_text_tools(text, log)

    def _text_tool_deps(self) -> TextToolDeps:
        from app.tool_registry import DEFAULT_REGISTRY
        import llm.web_tools as web_tools
        from memory import learn
        return TextToolDeps(
            registry=DEFAULT_REGISTRY, account_id=getattr(self, "account_id", ""), web_tools=web_tools,
            learn=learn, store=self.store, memory_target=self._memory_target,
            request_id=prompt_log.current_request_id, model=self.model,
        )

    async def _run_text_tools(self, calls: list, group_id: str = "", speaker: str = "") -> str:
        """执行文本协议里的工具调用；实现见 llm/tool_runtime.py。"""
        return await run_text_tools(calls, group_id=group_id, speaker=speaker,
                                    deps=self._text_tool_deps())

    async def _apply_text_memory(self, text: str, group_id: str, speaker: str) -> str:
        """文本协议自动记忆；解析在 tool_protocol，执行在 tool_runtime。"""
        clean, payload = parse_memory_marker(text, log)
        if payload is None:
            return clean
        return await apply_text_memory(clean, group_id=group_id, speaker=speaker,
                                       payload=payload, deps=self._text_tool_deps())

    def _tool_loop_runtime(self):
        return ToolLoopRuntime(
            chat=self._chat, record_usage=self._record_usage,
            request_extra=self._request_extra, memory_target=self._memory_target,
            _chat=self._chat, _record_usage=self._record_usage,
            _request_extra=self._request_extra, _memory_target=self._memory_target,
            store=self.store, model=self.model, account_id=getattr(self, "account_id", ""),
            learn_max_calls=getattr(self, "learn_max_calls", 4),
        )

    async def _run_memory_tools(self, msgs: list[dict], assistant_msg, calls, temperature: float,
        max_tokens: int, group_id: str = "", speaker: str = "", extra: dict | None = None,
        pics: list | None = None, vision_note: str = "",
    ) -> str:
        return await run_memory_tools(self._tool_loop_runtime(), msgs, assistant_msg, calls,
            temperature, max_tokens, group_id=group_id, speaker=speaker, extra=extra,
            pics=pics, vision_note=vision_note)


    def _summary_budget(self) -> int:

        try:
            n = int(self.summary_max_tokens or 0)
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            return n
        try:
            return int(self.max_tokens or 0)
        except (TypeError, ValueError):
            return 0


    # ---------------- 滚动摘要 ----------------
    async def summarize_conversation(self, prev: str, turns: list[dict], group_id: str = "") -> str:
        """把一段对话压成备忘（用于滚动摘要）。

        prev 是更早的备忘，会一起喂进去，所以摘要是"累积"的，不会丢掉更早的内容。
        刻意用低 max_tokens —— 备忘必须短，否则 prompt 会膨胀。

        🔴 设计原则（用户明确要求，task-122）：**这里压的只能是一段**历史**对话**。
           「用户的输入消息一定要完整保留……**不能压缩最新的用户消息**」——
           所以调用方（bot.maybe_roll_summary）永远只把**滑出窗口的早期部分**交给它，
           当前那条提问不在 turns 里。要改调用方、把当前这条也塞进来压 -> **先问 why**。
           回归：`tests/test_user_message_integrity.py`（断言摘要触发后当前这条仍逐字完整）。
        """

        #    （否则它会被记到"那条消息"的头上，点消息看上下文时冒出怪东西）。
        with prompt_log.request_scope("sum"):
            return await self._summarize_locked(prev, turns, group_id)

    async def _summarize_locked(self, prev: str, turns: list[dict], group_id: str = "") -> str:
        lines = []
        for t in turns:
            who = "我" if t.get("role") == "assistant" else "对方"
            # 🔴 task-147：每条消息取长 200 -> **500** —— 长回复（几百字那种）以前被截到 200，
            #    细节就丢在那截掉的 300 字里。
            lines.append(f"{who}：{(t.get('content') or '')[:500]}")
        text = "\n".join(lines)
        # 🔴 2026-10-04（用户要求）：这段提示词**可自定义** —— 网页「上下文」页 · 群聊摘要那颗
        #    【编辑总结提示词】写 data/summary_sys.txt；清空 = 回代码默认。每轮现读 -> 保存即生效。
        #    默认文案（连同 500~800 字那条的来历）在 prompt_files.SUMMARY_DEFAULT。
        sys = summary_text()
        user = text if not prev else f"【更早的备忘】\n{prev}\n\n【需要一起压缩的新对话】\n{text}"
        msgs = [{"role": "system", "content": sys}, {"role": "user", "content": user}]
        # ⚠️ 别再用 300：sys prompt 要求正文几百字，但**模型会先推理**

        #    预算被思维链吃光 -> finish=length + content 空 -> 摘要失败 ->
        #    **切下一家再来一遍**（白等 5-9 秒）。日志里那句「出=300 空响应」就是它。
        # 🔴 task-87：正文上限 150 -> 300 字，所以预算跟着 800 -> 1000
        #    （推理 ~600 + 正文 300 = 900，留 100 余量；不放宽就会撞 finish=length）。
        # 🔴 task-130②：**改之前**这里是硬编码 1000，而那时的 config summary_max_tokens 只被
        #    **回落那条路**用到 -> 所以「调 config」修不到主路（错误里那个「出=998」就是它）。
        #    ⚠️ **别把那句当现状**：现在**两条路都读 self.summary_max_tokens**

        kw = dict(temperature=0.2, max_tokens=self._summary_budget(),
                  kind="summary", group_id=group_id)
        # 🔴 task-143：**每次摘要都重新解析 aux.summary**（前端改完下一轮就生效）。
        #    优先级：aux.summary（前端配）> summary_* / ai.*（老配置，行为不变）
        _a = resolve_aux(self._read_ai_settings(), "summary",
                         base_url=self._aux_base_url, api_key=self._aux_api_key,
                         model=self._aux_model_name)
        self._aux_base_url, self._aux_api_key, self._aux_model_name = (
            _a["base_url"], _a["api_key"], _a["model"])
        self._aux_fallback = bool(_a["fallback_to_main"])
        # 🔴 task-145：mode=chain -> **不钉某一家**，直接走 _chat 的正常故障转移
        #    （链 = 主家 + 全部备用，正是用户要的"一开始就按链轮询"）。
        #    ⚠️ 这时 aux 置 False：后面的"失败回落主链"分支不适用（它本身就是链）。
        _chain_mode = (_a.get("mode") == "chain")
        if _chain_mode:
            log.info("📝 滚动摘要**跟故障转移顺序**（aux.summary.mode=chain，不钉某一家）")
        _aux_src = ("aux.summary 指定" if _a["configured"] else "config.yaml 那家（没配 aux）")
        aux = (not _chain_mode) and bool(self._aux_base_url and self._aux_model_name)
        try:
            _chain_list = list(_a.get("chain") or [])
            if _chain_list:
                # 2026-10-09（收敛）：配了自定义链 -> 按用户排的顺序依次试（不再只钉一家）。
                # 全挂后是否回落主链仍看 fallback_to_main（下面的分支不变）。
                log.info("📝 滚动摘要按自定义链依次试 %d 家：%s", len(_chain_list),
                         " -> ".join(str(x.get("label") or "?") for x in _chain_list))
                resp, _p = await self._chat_chain(msgs, _chain_list, aux_key="summary", **kw)
            elif aux:
                # 🔴 task-103③：**固定用 config.yaml 那一家**（wb 反代），不跟着主家走 ——
                #    主家可能是公益站（按次计费），压缩对话不该烧用户的公益额度。
                #    ⚠️ 这只是**第一次尝试**；失败是否回落主链看 aux.summary.fallback_to_main（task-143）。
                #    日志写清楚"摘要用了谁"，绝不悄默默换家。
                log.info(f"📝 滚动摘要先试 {self._aux_label()}（{_aux_src}）")
                resp, _p = await self._chat(
                    msgs, only_provider=(self._aux_base_url, self._aux_api_key, self._aux_model_name),
                    **kw)
            else:
                resp, _p = await self._chat(msgs, **kw)
            self._record_usage(resp, "summary", group_id=group_id, model=_p["model"],
                               provider=_prov_name(_p))
            return (resp.choices[0].message.content or "").strip()
        except Exception as e:
            if aux and not getattr(self, "_aux_fallback", True):
                # 🔴 task-143：**不回落**（用户在网页上关了"失败时回落主链"）
                #    今天的痛点就是这个：摘要失败 -> 回落主链 -> 由公益站完成 -> 白花钱。
                #    ⚠️ 明确 warning，不许静默（否则用户只会看到"摘要没了"）
                log.warning(f"滚动摘要「{self._aux_label()}」失败（{e}）-> "
                            f"**不回落主链**（aux.summary.fallback_to_main=false，保留原文）")
                return prev
            if aux:
                # 辅助那家挂了 -> **回落主链**（压缩该发生还得发生，别把它变成"永不压缩"）
                log.warning(f"滚动摘要「{self._aux_label()}」失败（{e}）-> "
                            f"**回落主链重试一次**（主链可能是公益站 —— 这一步会真的花到它）")
                try:
                    resp, _p = await self._chat(msgs, **kw)
                    self._record_usage(resp, "summary", group_id=group_id,
                                       model=_p["model"], provider=_prov_name(_p))
                    return (resp.choices[0].message.content or "").strip()
                except Exception as e2:                          # noqa: BLE001
                    log.warning(f"滚动摘要失败（保留原文，不影响对话）：{e2}")
                    return prev
            log.warning(f"滚动摘要失败（保留原文，不影响对话）：{e}")
            return prev

    # ---------------- 总结 ----------------
    async def summarize(self, transcript: str, instruction: str = "", group_id: str = "") -> str:
        sys = (
            "你是群聊记录整理助手。根据给定的聊天记录做总结，"
            "只依据记录内容，不要编造。输出用中文，条理清晰但不啰嗦。"
        )
        if instruction:
            sys += f"\n\n用户的具体要求：{instruction}"
        resp, _p = await self._chat(
            [
                {"role": "system", "content": sys},
                {"role": "user", "content": transcript},
            ],
            temperature=self.summary_temperature,
            max_tokens=self._summary_budget(),
            kind="summarize", group_id=group_id,
        )
        self._record_usage(resp, "summarize", group_id=group_id, model=_p["model"],
                           provider=_prov_name(_p))
        return (resp.choices[0].message.content or "").strip()
