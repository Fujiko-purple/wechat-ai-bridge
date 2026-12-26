# -*- coding: utf-8 -*-
"""一次模型调用的故障转移循环（llm/provider_loop.py）。

从 Brain._chat 原样搬出：只负责「按链依次试一次模型调用」；工具循环/业务编排不进来。
self/模块全局统一由 ProviderLoopRuntime 代理，避免循环 import。
"""

import contextvars

from llm.support.errors import error_record

_PROVIDER_MSG_KEYS = ("role", "content", "name", "tool_calls", "tool_call_id")

# ---------------------------------------------------------------- A8：tools 被剥掉的信号
# 模型不支持 function calling 时，这一家会**剥掉 tools** 再发（老机制）。
# 对 R2 还能靠 JSON 兜底；对 R4（记忆判断）就等于"永远没有 tool_calls"——
# 以前会被当成"模型判断这轮不用记"（合法空输出）而**静默丢记忆**。
# 这里把"这次调用被剥了 tools"记进 ContextVar（同一任务内可读），由 memory/worker.py
# 把空输出区分为 tools_stripped（失败/需告警），不再静默。
TOOLS_STRIPPED: contextvars.ContextVar = contextvars.ContextVar(
    "wx_tools_stripped", default=False)
TOOLS_STRIPPED_REASON: contextvars.ContextVar = contextvars.ContextVar(
    "wx_tools_stripped_reason", default="")


def reset_tools_stripped() -> None:
    """每次业务调用前清一次（默认 False；不依赖上一次调用的残留）。"""
    TOOLS_STRIPPED.set(False)
    TOOLS_STRIPPED_REASON.set("")


def tools_were_stripped() -> bool:
    return bool(TOOLS_STRIPPED.get())


def tools_stripped_reason() -> str:
    return str(TOOLS_STRIPPED_REASON.get() or "")


def note_tools_stripped(reason: str) -> None:
    """记下"这次调用被剥了 tools"（bypass / 400 拒绝）。"""
    TOOLS_STRIPPED.set(True)
    TOOLS_STRIPPED_REASON.set(str(reason or "")[:120])


def _provider_messages(messages: list) -> list:
    """只把协议字段发给服务商；ts/时间戳等本地元数据留在 prompt_log，不进请求。"""
    return [{k: v for k, v in (m or {}).items() if k in _PROVIDER_MSG_KEYS}
            for m in (messages or [])]


def _msgs_chars(msgs: list) -> int:
    """这条请求真正**发出去**的字数（正文 + 图片/文本分段；工具调用的 JSON 也算）。

    2026-12-06（用户：「每一段发给 ai 的字数是多少」）：运行日志原来只说「msgs=70」，
    看不出这一轮到底塞了多少字。这里只数 content（string 或分段 list），不发任何东西、不炸：
    结构不认识就当 0，宁可少一个数字也不让日志把调用带崩。
    """
    total = 0
    for m in (msgs or []):
        try:
            c = (m or {}).get("content")
        except Exception:                                     # noqa: BLE001
            continue
        if isinstance(c, str):
            total += len(c)
        elif isinstance(c, list):
            for part in c:
                if isinstance(part, dict):
                    total += len(str(part.get("text") or ""))
    return total


# 🔴 2026-12-06：这张白名单就是**唯一**的转发边界 —— 名字不在里面，
#    getattr(rt, 名字, None) 直接是 None，调用点会**静默跳过**（不报错、不告警）。
#    血的教训：「厂商输出上限」(_vendor_output_limit) 2026-11-30 就写好了，

#    output_token_limit=65536，我们仍发本地 32000，思考档位 max 把 32000 全吃光
#    (reasoning=32000 / reply=0) -> 上游 finish=MAX_TOKENS「达到输出上限」。
#    以后给 loop 加 brain 方法，**先加这里**。
PROVIDER_LOOP_FIELDS = frozenset({
    "ALLOWED_TEST_PROVIDER_NAMES", "TEST_PROVIDER_ALLOWLIST", "_EFFORT_NOTED",
    "_EmptyResponse", "_MAX_RETRY_BUDGET", "_RETRY_BACKOFF", "_attach_images",
    "_aux_label", "_breaker_fail", "_breaker_ok", "_brief_error", "_client_for",
    "_effort_key", "_effort_reject_reason", "_empty_diag", "_empty_needs_budget",
    "_ensure_tools_watchdog", "_is_timeout", "_last_provider", "_note_test_blocked",
    "_prompt_log_record", "_prov_name", "_provider_chain", "_read_active_caps",
    "_read_ai_settings", "_record_switch", "_record_usage", "_retryable", "_settings_tool_sig",
    "_stream_chat", "_strip_effort", "_strip_tools", "_tools_allowed",
    "_tools_mem_override", "_tools_reject_reason", "asyncio", "effort_for_model",
    "is_test_process", "log", "mark_effort_unsupported", "mark_tools_unavailable",
    "max_retries", "retry_timeout_same", "stream_reply", "test_allows_base", "time",
    "_vendor_output_limit",
})


class ProviderLoopRuntime:
    __slots__ = ("_brain", "_globals")

    def __init__(self, brain, globals_map):
        object.__setattr__(self, "_brain", brain)
        object.__setattr__(self, "_globals", globals_map)

    def __getattr__(self, name):
        if name not in PROVIDER_LOOP_FIELDS:
            raise AttributeError(name)
        if name in self._globals:
            return self._globals[name]
        return getattr(self._brain, name)

    def __setattr__(self, name, value):
        if name not in PROVIDER_LOOP_FIELDS:
            raise AttributeError(name)
        setattr(self._brain, name, value)


def _only_label(rt, base_url: str, model: str) -> str:

    host = str(base_url or "").split("//")[-1].split("/")[0]
    want = str(base_url or "").rstrip("/").lower()
    # ① 优先从**主链**里找：链项自带用户配的 name（且 _provider_chain 在转发白名单里）
    try:
        for p in (rt._provider_chain() or []):
            if not isinstance(p, dict):
                continue
            if str(p.get("base_url") or "").rstrip("/").lower() == want:
                return (str(p.get("name") or p.get("id") or host) + "｜" + str(model))
    except Exception:                                          # noqa: BLE001
        pass
    # ② 再退回设置文件（运行时对象不一定转发 _read_ai_settings）
    try:
        data = rt._read_ai_settings() or {}
        for p in (data.get("providers") or []):
            if not isinstance(p, dict):
                continue
            if str(p.get("base_url") or "").rstrip("/").lower() == want:
                return (str(p.get("name") or p.get("id") or host) + "｜" + str(model))
    except Exception:                                          # noqa: BLE001
        pass
    return host + "｜" + str(model)


async def run_chat(rt,  messages: list[dict], *, kind: str = "", group_id: str = "",
                speaker: str = "", **kw):
    """按服务商链依次尝试**一次模型调用**；成功返回 (resp, 实际用的那家)。

    🔴 这里只重试"一次模型调用"，**绝不**把工具循环包进来 ——
       工具执行（save_memory 写库 / 联网查询）副作用只能发生一次。
    · 空响应（content 为空**且**没有 tool_calls）也算失败 -> 换下一家。
      这治的是老毛病：思维链吃光 max_tokens -> content 空 -> 什么都不发（同一家重试还是空，
      所以必须换家）。
    · 每个「厂商+模型」组合只试一次（tried 去重，防来回乒乓）——
      同一个端点上的**另一个模型**会继续往下试（模型级故障的对策）。
    · 全失败抛最后一个异常 —— 上层 bot.py 会回「……我这边卡了一下」。
    """
    # 2026-10-18：工具能力自适应 —— 第一次走到这里就挂上后台恢复探测（幂等、失败不影响对话）。
    rt._ensure_tools_watchdog()
    _sig_path, _sig = rt._settings_tool_sig()
    chain = rt._provider_chain()
    # 🔴 task-103③：辅助任务（滚动摘要）锁定**单家**：不走故障转移链。
    #    ⚠️ 必须在这里 pop 掉 —— 它会被透传给 SDK（多一个参数就是 400）。
    only = kw.pop("only_provider", None)
    # 🔴 task-130①：图片素材 —— **带不带图按"将要试的那一家"的能力决定**（不是入口按 active 定）。
    #    以前换家时能力判断不跟着换：主家能看图、备用家不收图，图还是发过去 -> 400。
    _pics = list(kw.pop("pics", None) or [])
    _vision_note = str(kw.pop("vision_note", "") or "")
    if only:
        _b, _k, _m, _t = (list(only) + ["", "", "", 0])[:4]   # [:4] -> 三元组老调用方照样兼容
        if _b and _m:
            # ⚙️ 闸门（默认关）：辅助家绕过主链，打开时也得在这过一道
            if rt.test_allows_base(_b):
                chain = [{"name": _only_label(rt, _b, _m),  # 用**用户给的服务商名**，不是 host
                          "base_url": str(_b), "api_key": str(_k), "model": str(_m), **({"ttfb_timeout": float(_t)} if _t else {})}]
            else:
                rt._note_test_blocked(rt._aux_label(), str(_b))
                # 被屏蔽 -> 不锁定单家，退回**已过滤**的主链（该压还得压）
    if not chain:
        if rt.TEST_PROVIDER_ALLOWLIST and rt.is_test_process():
            raise RuntimeError(
                "⛔ 测试进程：没有任何**已授权**的服务商可用（只允许 %s）。"
                "请用 tools/make_test_brain.py 造 Brain，别直接读生产 ai_settings.json。"
                % " / ".join(rt.ALLOWED_TEST_PROVIDER_NAMES))
        raise RuntimeError("没有任何可用的 AI 服务商（检查 data/ai_settings.json / config.yaml）")
    tried: set = set()
    last: BaseException | None = None
    timings: list = []                      # [(谁, 这一家花了多久)] —— 用户要看"卡在哪一步"
    t_round = rt.time.perf_counter()
    # 🔴 task-107：这一轮"发给模型的上下文"的尝试轨迹（换家/重试都记，才看得出为什么换）
    _pl_attempts: list = []

    def _round_note() -> str:
        detail = " + ".join(f"{n} {s:.1f}s" for n, s in timings)
        return (f"本轮共 {len(timings)} 次尝试，总耗时 {rt.time.perf_counter() - t_round:.1f} 秒"
                + (f"（{detail}）" if detail else ""))

    strict_chain = bool(getattr(rt, "chain_strict", False))
    for i, p in enumerate(chain):
        sig = (p["base_url"], p["model"])
        if not strict_chain:
            if sig in tried:
                continue
            tried.add(sig)
        else:
            # 严格模式：按链下标识别，允许同一模型在链里出现多次（每项都走一遍）
            tried.add(i)
        nxt = next((q for j, q in enumerate(chain[i + 1:], i + 1)
                    if strict_chain or (q["base_url"], q["model"]) not in tried), None)
        t0 = rt.time.perf_counter()
        # 🔴 task-130：**这一家专属**的一份请求参数。
        #    为什么要 copy：空响应重试时要**只放大这一家的预算**，
        #    不能把放大后的值带到下一家/下一轮（那会让行为变得不好预测）。
        kw_i = dict(kw)
        # 🔴 2026-11-30（用户定，B 方案）：**厂商允许多少就用多少** —— 只升不降。
        #    ① 带图请求**不动**预算（image_max_tokens=4000 是按「看图」调过的）；
        #    ② 厂商声明的上限比本地预算大 -> 用厂商的（思考+正文共用这一个数，
        #       本地只给一半就会「思考吃光、正文 0 字、finish=length」）；
        #    ③ 读不到（智谱/wb2api/卡嘉莉 的 /models 没这个字段）-> 保持本地预算。
        _vendor_of = getattr(rt, "_vendor_output_limit", None)
        if callable(_vendor_of):
            try:
                _vend = await _vendor_of(p)
            except Exception:                    # noqa: BLE001 - 探测失败绝不影响这次请求
                _vend = None
            #    带图的请求**不动**预算：image_max_tokens=4000 是专门按「看图」调过的，
            #    而且图片请求的挡位是 low，不存在"思考吃光预算"那个问题。
            if _pics:
                _vend = None
            if _vend and int(_vend) > int(kw_i.get("max_tokens") or 0):
                rt.log.info("📏 「%s」/ %s：厂商上限 %s > 本地预算 %s -> 用厂商的",
                            p.get("name") or "", p.get("model") or "",
                            _vend, kw_i.get("max_tokens") or "未设")
                kw_i = dict(kw_i, max_tokens=int(_vend))
        # 🔴 2026-12-06（用户）：**本地不再写死输出上限**。
        #    · 0 / 未设 = 跟随厂商：上一段已经用厂商声明的数顶上去；
        #    · 厂商也没声明（智谱/wb2api/卡嘉莉 的 /v1/models 没这个字段）-> **不发这个参数**，
        #      让上游用它自己的默认值 —— 不再由我们替上游拍一个 32000。
        #    为什么不能留个 32000：它和思考共用同一个预算，思考一膨胀就把正文掐成 0 字

        if not kw_i.get("max_tokens"):
            kw_i.pop("max_tokens", None)
        try:
            client = rt._client_for(p["base_url"], p["api_key"], retries=0)
            # 🔎 打印**实际发出去**的参数 —— 排查「空响应」时最需要知道的就是

            #    到底是哪一层把它改了，只有打出真正发出的值才能定位）。
            # 🔴 task-130①：**这一家**的能力决定带不带图（caps 跟着换家走）
            caps_i = rt._read_active_caps(p["base_url"], p["model"])
            _use_pics = bool(_pics) and bool(caps_i.get("vision", True))
            msgs_i = rt._attach_images(messages, _pics if _use_pics else [],
                                    "" if _use_pics else _vision_note)
            msgs_i = _provider_messages(msgs_i)   # 本地 ts 不发给服务商
            if _pics and not _use_pics:
                rt.log.warning(f"🖼️ 「{p['name']}」/ {p['model']} 看不到图"
                            f"（vision={caps_i.get('vision')}）-> 这一家**不带图**，改用文字说明")

            #   -> 这一家**本次就不挂**（等价 tool_calls=false 的文本协议路径）。
            if kw_i.get("tools") and not rt._tools_allowed(p["base_url"], p["model"]):
                _ent = rt._tools_mem_override(p["base_url"], p["model"]) or {}
                kw_i = rt._strip_tools(kw_i)
                note_tools_stripped("bypass:%s" % str(_ent.get("reason") or "")[:60])
                rt.log.info("⚙️ 「%s」/ %s 在进程内工具旁路里（%s）-> 本次不挂 tools"
                         "（文本协议；不写 ai_settings.json）",
                         p["name"], p["model"], str(_ent.get("reason") or "")[:60])
                if kind in ("memory_judge", "toolplan"):
                    # A8：这两轮**没有工具就等于没有能力**（R4 尤其：写不了记忆）
                    rt.log.warning("⚙️ 关键轮次 kind=%s 被剥掉 tools（%s）—— %s",
                                   kind, str(_ent.get("reason") or "")[:60],
                                   "记忆判断本轮将无法写库" if kind == "memory_judge"
                                   else "工具规划只能靠 JSON 兜底")

            #    挡位 max（400 Invalid reasoning_effort），但认 high；pg-/build-/agy- 同站都认 max。
            #    -> 按「这一家的模型族」归一挡位（不逼用户改全局挡位：改全局 pg 就吃亏）。

            _eff_old = kw_i.get("reasoning_effort")
            if _eff_old:
                _eff_new = rt.effort_for_model(p["base_url"], p["model"], _eff_old)
                if _eff_new != _eff_old:
                    kw_i = dict(kw_i)
                    if _eff_new:
                        kw_i["reasoning_effort"] = _eff_new
                    else:
                        kw_i.pop("reasoning_effort", None)
                    _ek = rt._effort_key(p["base_url"], p["model"])
                    if _ek not in rt._EFFORT_NOTED:
                        rt._EFFORT_NOTED.add(_ek)
                        rt.log.info("⚙️ 「%s」/ %s 的挡位 %s -> %s（该模型族不认原始值）",
                                 p["name"], p["model"], _eff_old,
                                 _eff_new or "不声明（实测被拒过）")
            rt.log.info(
                "🧾 请求「%s」/ %s：max_tokens=%s temp=%s 挡位=%s tools=%s msgs=%d"
                % (p["name"], p["model"], kw_i.get("max_tokens") or "自动", kw_i.get("temperature"),
                   kw_i.get("reasoning_effort") or "(不声明)",
                   len(kw_i.get("tools") or []) or "无", len(msgs_i)),
                extra={"metrics": {"入": "{:,} 字".format(_msgs_chars(msgs_i))}})
            # 🔴 task-84：同家重试**由我们自己决定**（SDK 的 max_retries 已置 0）：

            #    · 连接抖动 / 408 / 409 / 429 / 5xx -> 照旧重试 self.max_retries 次
            #    · 400 / 鉴权 / 空响应 -> 不重试（重试没用）
            max_tries = max(0, int(rt.max_retries)) + 1

            async def _do_call(_params):
                """发一次请求（流式/非流式统一入口）—— 工具降级时用它**原样**再发一遍。"""
                if rt.stream_reply:
                    # 🔴 task-91：流式 —— 首字节超时才算得出「服务商没响应」
                    return await rt._stream_chat(client, p, msgs_i, _params)
                # 🔴 task-130①：发的是**这一家专属**的 msgs_i（带图 or 文字说明）
                return await client.chat.completions.create(
                    model=p["model"], messages=msgs_i, **_params)

            for attempt in range(max_tries):
                try:
                    try:
                        resp = await _do_call(kw_i)
                    except Exception as _e0:
                        # 🔴 2026-10-18（A · 失败自动降级）：挂 tools 被 400/422 拒绝
                        #   -> 本次立刻去掉 tools **原样重发一次**（消息保持完整），
                        #      并把这个「地址+模型」记进进程内存（后续请求不再挂）。
                        #   ⚠️ 只认「400/422 + 文本像不支持 tools」；别的 400 照旧不重试。
                        _why = rt._tools_reject_reason(_e0)
                        if _why and kw_i.get("tools"):
                            rt.mark_tools_unavailable(
                                p["base_url"], p["model"], reason=_why, source="request",
                                sig_path=_sig_path, sig=_sig)
                            rt.log.warning(
                                "⚙️ 模型「%s」拒绝 tools 声明（%s）-> 本次改文本协议重试"
                                " + 内存旁路（进程内生效，不写 ai_settings.json）",
                                p["model"], _why[:120])
                            kw_i = rt._strip_tools(kw_i)
                            note_tools_stripped("request:%s" % _why[:60])
                            if kind in ("memory_judge", "toolplan"):
                                rt.log.warning(
                                    "⚙️ 关键轮次 kind=%s 被剥掉 tools（模型拒绝：%s）—— %s",
                                    kind, _why[:80],
                                    "记忆判断本轮将无法写库" if kind == "memory_judge"
                                    else "工具规划只能靠 JSON 兜底")
                            resp = await _do_call(kw_i)
                        else:
                            # 🔴 2026-10-18（挡位不认）：400/422 明确说 reasoning_effort 的

                            #   -> 去掉 reasoning_effort 再发一次 + 记内存（以后直接不声明）。
                            _why_eff = rt._effort_reject_reason(_e0)
                            if not _why_eff or not kw_i.get("reasoning_effort"):
                                raise
                            rt.mark_effort_unsupported(p["base_url"], p["model"],
                                                    reason=_why_eff)
                            rt.log.warning(
                                "⚙️ 模型「%s」不认挡位 %s（%s）-> 去掉 reasoning_effort 重试"
                                "（这个组合以后直接不声明；不写 ai_settings.json）",
                                p["model"], kw_i.get("reasoning_effort"), _why_eff[:120])
                            kw_i = rt._strip_effort(kw_i)
                            resp = await _do_call(kw_i)
                    # ⚠️ 判空必须在**循环内**：空响应现在是"可重试错误"（用户拍板），
                    #    抛在循环外的话重试策略根本看不到它。
                    msg = resp.choices[0].message
                    if not (msg.content or "").strip() and not getattr(msg, "tool_calls", None):
                        # task-70：空响应要留**完整诊断**（finish_reason / 出多少 token /
                        # reasoning 多少字 / 有没有 tool_calls），否则查不出为什么空。
                        raise rt._EmptyResponse(rt._empty_diag(resp), resp=resp)
                    break
                except Exception as e:
                    if rt._is_timeout(e):
                        # 2026-10-22（用户）：网络抖动时先在同家重试；只有重试次数用完
                        # 才换下一家。配置 ai.retry_timeout_same 控制（默认关，保持旧行为）。
                        if rt.retry_timeout_same and attempt + 1 < max_tries:
                            _pl_attempts.append({
                                "provider": p.get("name") or "",
                                "model": p.get("model") or "",
                                "ok": False, "ms": None,
                                "retry": attempt + 1,
                                "error": error_record(e) + "（超时，同家重试前的那一次）",
                            })
                            rt.log.warning(
                                f"⏱️ 「{p['name']}」/ {p['model']} 超时 -> "
                                f"同家重试第 {attempt + 1}/{max_tries - 1} 次"
                                f"（按配置 ai.retry_timeout_same）")
                            await rt.asyncio.sleep(rt._RETRY_BACKOFF)
                            continue
                        if max_tries > 1:
                            rt.log.warning(
                                f"⏱️ 「{p['name']}」超时：同家重试已用完，直接换下一家"
                                f"（本次共 {attempt + 1} 次尝试）")
                        raise
                    if attempt + 1 < max_tries and rt._retryable(e):
                        # 🔴 被放弃的这一次**也要记账**：token 是真花了的（空响应常常花满
                        #    max_tokens，一次就是几千~几万个出 token）。不记的话，重试会让
                        #    账单凭空少一截 —— 那正是 task-70 用户投诉过的"漏记"。
                        #    每次尝试恰好一条：被放弃的记在这儿，最后一次由外层 except 记。
                        if kind:
                            rt._record_usage(
                                getattr(e, "resp", None), kind, group_id=group_id,
                                speaker=speaker, model=p["model"], provider=rt._prov_name(p),
                                ok=False,
                                error=(getattr(e, "diag", None) or error_record(e))
                                      + "（同家重试前的那一次）",
                                elapsed_ms=int((rt.time.perf_counter() - t0) * 1000),
                            )
                        _pl_attempts.append({
                            "provider": p.get("name") or "", "model": p.get("model") or "",
                            "ok": False, "ms": None, "retry": attempt + 1,
                            "error": error_record(e) + "（同家重试前的那一次）"})
                        # 🔴 task-130 核心：**空响应多半是「思维链吃光预算」**。

                        #    换 30000 两次都成功 —— 就是上面 _retryable 注释里那条）。
                        #    -> 这种先把预算放大再试。**换家判定一个字没改**：
                        #       放大后仍然失败 -> 照旧走下一家。
                        # ⚠️ 自动模式（没给预算）不放大：上游默认可能本来就比 4000 大，
                        #    我们硬塞一个 4000 只会让「思考吃光预算」更容易发生。
                        _old_b = int(kw_i.get("max_tokens") or 0)
                        if rt._empty_needs_budget(e) and _old_b > 0:
                            _new_b = min(max(_old_b * 6, 4000), rt._MAX_RETRY_BUDGET)
                            if _new_b > _old_b:
                                kw_i = dict(kw_i, max_tokens=_new_b)
                                rt.log.warning(
                                    f"📈 「{p['name']}」这次空响应是**被预算截断**的"
                                    f"（finish=length）-> max_tokens {_old_b} -> {_new_b} 再试"
                                    f"（同预算重试只会再空一次，白花钱）")
                        rt.log.warning(f"↻ 「{p['name']}」{error_record(e, log=True)}"
                                    f"（第 {attempt + 1}/{max_tries} 次尝试），同家重试一次")
                        await rt.asyncio.sleep(rt._RETRY_BACKOFF)
                        continue
                    raise
            dt = rt.time.perf_counter() - t0
            # 🔴 2026-11-30：这次调用用了多久，**挂到响应对象上**跟着 resp 走 ——
            #    成功路径的 usage 由调用方记账（这里不重复记），只有这样才能让
            #    用量明细那一行也带上耗时（以前只有 prompt_log 的 jsonl 里有）。
            try:
                resp._bot_elapsed_ms = int(dt * 1000)
            except Exception:                     # noqa: BLE001 - 挂不上就算了，绝不影响回复
                pass
            timings.append((f"{p['name']}", dt))
            _pl_attempts.append({"provider": p.get("name") or "",
                                 "model": p.get("model") or "", "ok": True,
                                 "ms": round(dt, 2), "error": ""})
            rt._last_provider = p
            rt._breaker_ok(p)          # 成功 -> 熔断计数清零（半开试成功就恢复）
            if i > 0:
                rt.log.warning(f"✅ 已切到「{p['name']}」/ {p['model']} 并成功"
                            f"（这一家 {dt:.1f}s）—— 本次由它回答")
                rt.log.warning(f"🔁 {_round_note()}")       # 用户一看就知道卡在哪一步
                # 落一条可统计的记录（网页"今天切了几次"）；主家没挂就不记
                rt._record_switch(chain[0], p, error_record(last) if last else "")
            # 🔴 task-107：成功这一条（含完整 msgs / 回复 / usage / 尝试轨迹）
            # 2026-10-18：用**这一家实际发出去**的参数（工具降级/预算放大后 kw_i 才是真相，
            #   否则 prompt 记录里会写着"挂了 tools"而实际没挂）。
            rt._prompt_log_record(messages, kw_i, kind=kind, group_id=group_id,
                               speaker=speaker, p=p, resp=resp,
                               attempts=_pl_attempts, ok=True, error="", started=t_round)
            return resp, p
        except Exception as e:
            dt = rt.time.perf_counter() - t0
            timings.append((f"{p['name']}", dt))
            _pl_attempts.append({"provider": p.get("name") or "",
                                 "model": p.get("model") or "", "ok": False,
                                 "ms": round(dt, 2),
                                 "error": getattr(e, "diag", None) or error_record(e)})
            last = e
            # 真失败都算：超时 / 连不上 / 5xx / 429 / 空响应 / 400（连续 N 次就熔断）
            rt._breaker_fail(p, e)
            # 🔴 task-70：**失败的调用也要记账** —— token 是真花了的（空响应甚至花满预算）。
            #    不记的话用户看「用量明细」会以为"有输入输出 = 成功"。

            #    ⚠️ 成功路径**不在**这里记（由调用方记一次），所以不会重复。
            if kind:
                rt._record_usage(
                    getattr(e, "resp", None), kind, group_id=group_id, speaker=speaker,
                    model=p["model"], provider=rt._prov_name(p), ok=False,
                    error=getattr(e, "diag", None) or error_record(e),
                    elapsed_ms=int(dt * 1000),      # 2026-11-30：失败也记等了多久
                )
            if nxt is not None:

                #    没有耗时数字根本看不出是超时等满还是别的原因。
                rt.log.warning(f"⚠️ 服务商「{p['name']}」失败（{error_record(e, log=True)}，等了 {dt:.1f} 秒），"
                            f"切到「{nxt['name']}」/ {nxt['model']}")
            else:
                # 🔴 2026-11-25：改成 error_record —— 分类 + 上游原文一行说完。
                #    原来这里要三行（标签 + _d），而 _d 跟标签里的诊断还常常重复。
                rt.log.error(f"⛔ 所有服务商都失败了（最后一家「{p['name']}」/ "
                          f"{p['model']}：{error_record(e, log=True)}）")
                rt.log.error(f"⛔ {_round_note()}")
    # 🔴 task-107：全失败也要记一条（否则"为什么换家了/为什么没回"在文件里看不到）
    rt._prompt_log_record(messages, kw, kind=kind, group_id=group_id, speaker=speaker,
                       p=None, resp=None, attempts=_pl_attempts, ok=False,
                       error=(getattr(last, "diag", None) or error_record(last))
                             if last is not None else "所有服务商都失败了",
                       started=t_round)
    raise last if last is not None else RuntimeError("所有服务商都失败了")
