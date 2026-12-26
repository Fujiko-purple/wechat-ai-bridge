# -*- coding: utf-8 -*-
"""辅助任务「自定义链」的公共读取口（2026-10-11）。

起因（用户）：每个调用模型的地方旁边都要能配自己的时长，统一走一个接口，
            不要每处各写一份、改起来到处找。

现状：链项的 timeout（秒）散在 brain._parse_chain / web_tools._parse_search_chain /
      kb_plan._chain 三处读 —— 这个模块收敛这一件事，三处 import 同一个函数。

语义：**链项自带的超时**。范围外/缺失/非法一律返回 0.0，由调用方回落自己的默认值
      （brain 落 ttfb_timeout 三级回退；web_tools 落全局 st['timeout']；kb_plan 落 TRY_TIMEOUT）。
      所以"不填"= 与加这个字段之前**一字不差**。
"""

#: 允许的超时范围（秒）。低于 1s 必然误杀；高于 300s 等于没设。
LO, HI = 1.0, 300.0


def chain_tmo(it, lo=LO, hi=HI) -> float:
    """链项（dict）自带的超时秒数；缺失/非法/超范围 -> 0.0。"""
    try:
        v = float((it or {}).get("timeout") or 0)
        return v if lo <= v <= hi else 0.0
    except (TypeError, ValueError):
        return 0.0

def parse_chain(conf, provs) -> list:
    """aux.<key>.chain -> 可直接打的列表（原 brain._parse_chain，2026-10-11 挪来）。

    口径同 webapp._norm_aux / kb_plan._find_provider：provider 按 id 或 **name** 认得，
    找不到/停用/没 base_url/没模型 -> 跳过。
    （P0 审计：原来 resolve_aux 在 mode=chain 分支提前 return，chain 恒空 -> 动态那条是死代码）
    """
    out = []
    _items = [x for x in ((conf or {}).get("chain") or [])
              if isinstance(x, dict) and str(x.get("provider") or "").strip()]
    for _it in _items[:8]:   # P4（审计）：**先剔空项再截断** —— 否则 8 个空项能把整条链饿死
        if not isinstance(_it, dict):
            continue
        _cpid = str(_it.get("provider") or "").strip()
        _cmid = str(_it.get("model") or "").strip()
        _cp = next((x for x in (provs or []) if isinstance(x, dict) and _cpid in (
            str(x.get("id") or ""), str(x.get("name") or ""))), None)
        if _cp is None or _cp.get("enabled") is False or not str(_cp.get("base_url") or ""):
            continue
        if not _cmid:
            _cm = [str(m.get("id")) for m in (_cp.get("models") or [])
                   if isinstance(m, dict) and m.get("id") and m.get("enabled") is not False]
            _cmid = _cm[0] if _cm else ""
        if not _cmid:
            continue
        out.append({"base_url": str(_cp.get("base_url")), "api_key": str(_cp.get("api_key") or ""),
                    "model": _cmid, "label": "%s｜%s" % (_cp.get("name") or _cpid, _cmid),
                    "timeout": chain_tmo(_it)})     # 链项自带超时（0 = 用默认，行为同加它之前）
    return out

#: 辅助任务的中文名 + 功能描写（与前端 admin/web/js/pages/40-settings.js 的 AUX_ROWS 对齐）——
#: 保存日志/提示里要"展示各自的功能"，而不是一串裸 key。
AUX_META = {
    "plan": ("检索规划", "回复前判断要不要查知识库、用什么词查"),
    "summary": ("滚动摘要", "把久远的对话压成摘要"),
    "digest": ("群成员动态", "定时汇总群友在聊什么"),
    "toolplan": ("工具规划", "主回复前判断要不要用工具、用哪个只读工具"),
    "memory": ("记忆判断", "第 4 次：主回复发送后判断这一轮值不值得记住"),
}


def chain_desc(settings, only=None) -> str:
    """把 aux.*.chain 摘要成**每个功能一行**（保存日志用）：
    「辅助链 检索规划（回复前判断要不要查知识库）：aistudio-cl/x 10s → default/y」。
    用户要求：①每个功能单独展示、带功能描写，不要都挤在一个前缀后面；②每家的时长要看得见。
    """
    aux = (settings or {}).get("aux") or {}
    if only:
        aux = {k: v for k, v in aux.items() if k in set(only)}     # 只报"这次真正改了"的功能
    lines = []
    for k in sorted(aux.keys()):
        c = aux.get(k)
        if not isinstance(c, dict):
            continue
        nm, hint = AUX_META.get(k, (k, ""))
        _dt = c.get("default_timeout") or 0
        if not _dt:      # 没配 -> 显示**实际生效的兜底**（2026-10-11 用户：检索规划那行少了「默认 Ns」）
            _dt = (aux_eff_defaults(settings, {}) or {}).get(k) or 0
        _dts = ("，默认 %ss" % (int(_dt) if float(_dt) == int(float(_dt)) else _dt)) if _dt else ""
        if str(c.get("mode") or "") == "chain":
            lines.append("辅助链 %s（%s）：模式=跟故障转移链%s" % (nm, hint, _dts))
            continue
        ch = [x for x in (c.get("chain") or [])
              if isinstance(x, dict) and str(x.get("provider") or "").strip()]
        if not ch:
            # 没自定义链 ≠ 没配：可能是"跟主家"——要说清是哪个功能、什么模式
            _mode0 = "跟主家" if not str(c.get("provider") or "").strip() else "指定一家"
            lines.append("辅助链 %s（%s）：模式=%s（无自定义链）%s" % (nm, hint, _mode0, _dts))
            continue
        _head = "辅助链 %s（%s）：模式=指定一家%s ｜ " % (nm, hint, _dts)
        lines.append(_head + " → ".join(
            "%s/%s%s" % (x.get("provider"), x.get("model") or "默认",
                         (" %ss" % (int(x["timeout"]) if float(x["timeout"]) == int(float(x["timeout"]))
                                   else x["timeout"])) if x.get("timeout") else "") for x in ch))
    return "\n".join(lines) if lines else "（没配自定义链）"

def fo_ttfb_map(data, provs) -> dict:

    out = {}
    try:
        for c in ((data or {}).get("failover") or {}).get("chain") or []:
            if not isinstance(c, dict) or not c.get("ttfb_timeout"):
                continue
            pid = str(c.get("provider") or "")
            cb = next((str(x.get("base_url") or "").strip() for x in (provs or [])
                       if pid in (str(x.get("id") or ""), str(x.get("name") or ""))), "")
            if cb:
                out[(cb, str(c.get("model") or "").strip())] = float(c["ttfb_timeout"])
    except (TypeError, ValueError):
        return {}
    return out


def ttfb_of(model, base, provs, fo_map, default) -> float:

    _fo = fo_map.get((str(base or "").strip(), str(model or "").strip()))
    if _fo is not None:
        return _fo
    for p in (provs or []):
        if str(p.get("base_url") or "").strip() != base:
            continue
        for m in (p.get("models") or []):
            if isinstance(m, dict) and str(m.get("id") or "") == model:
                v = m.get("ttfb_timeout")
                if v is not None:
                    try:
                        f = float(v)
                        return f if f >= 0 else default
                    except (TypeError, ValueError):
                        pass
        v = p.get("ttfb_timeout")
        if v is not None:
            try:
                f = float(v)
                return f if f >= 0 else default
            except (TypeError, ValueError):
                pass
        break
    return default

def default_tmo(settings, key, fallback) -> float:
    """**某个辅助功能自己的默认时长**（用户需求 8）。

    统一读取口，但**按功能分开存** —— 检索规划读 aux.plan.default_timeout，
    群成员动态读 aux.digest.default_timeout，滚动摘要读 aux.summary.default_timeout。
    这样"统一的是接口，不是值"：每个功能旁边都能配自己的默认。

    优先级：链项手填（chain_tmo）> 这里的默认 > 调用方给的 fallback（代码兜底常量）。
    """
    try:
        c = ((settings or {}).get("aux") or {}).get(key) or {}
        v = float(c.get("default_timeout") or 0)
        return v if 1.0 <= v <= 300.0 else float(fallback)
    except (TypeError, ValueError):
        return float(fallback)


def main_default_tmo(settings, fallback) -> float:
    """**主回复的默认时长**（用户需求 8：主回复模型旁边配一个默认，新加的模型都跟着它）。

    存 ai_settings.json 的顶层 ttfb_timeout —— 这一级以前**没人读**
    （交叉审计 P4 证实：真正生效的全局来自 config.yaml，网页改不到）。
    优先级：failover.chain[i].ttfb_timeout（手填）> 模型级 > 服务商级 > **这里** > config.yaml。
    """
    try:
        v = float((settings or {}).get("ttfb_timeout") or 0)
        return v if 1.0 <= v <= 300.0 else float(fallback)
    except (TypeError, ValueError):
        return float(fallback)

def save_log_line(path, nprovs, active_provider, active_model, effort, settings, changed_aux=None, only_ttfb=False) -> str:
    """「AI 设置已保存」那一行日志的文案（搬到这里，webapp 的体积棘轮就压得住）。

    · changed_aux 非空 = 用户只保存了某个辅助功能 -> **只报它自己**（模式 + 链路 + 各家时长）；
    · 否则 = 整页保存 -> 打原来那句（服务商/模型/挡位）+ 各功能的链。
    """
    if only_ttfb:
        _t = (settings or {}).get("ttfb_timeout") or 0
        return "主回复默认时长已更新：%ss（没单独配的模型都用它）" % (_t if _t else "留空=用 config.yaml")
    if changed_aux:
        return "已保存：" + chain_desc(settings, only=changed_aux)
    return ("AI 设置已保存：%s（%d 个服务商，当前服务商 %s / 模型 %s，挡位 %s）\n%s"
            % (path, nprovs, active_provider, active_model, effort, chain_desc(settings)))

def aux_eff_defaults(cur: dict, cfg) -> dict:
    """每个辅助功能「留空时实际会等多久」（前端拿它当占位符，别再硬编码 15）。

    顺序：该功能的 `aux.<key>.default_timeout` > 代码兜底（summary/digest 回主回复默认）；
    search 仍用顶层 search.timeout。用户改「这个功能的默认时长」后，前端/后端必须
    立刻读到这里的新值，否则 UI 占位符会显示旧的 15s，和实际行为脱节。
    """
    def _f(v, dflt, lo):
        try:
            n = float(v)
        except (TypeError, ValueError):
            return float(dflt)
        return n if n >= lo else float(dflt)
    main = _f((cur or {}).get("ttfb_timeout"), 0.0, 0.0) or _f((cfg or {}).get("ttfb_timeout"), 15.0, 1.0)
    aux = (cur or {}).get("aux") if isinstance((cur or {}).get("aux"), dict) else {}
    out = {"plan": 15.0, "summary": main, "digest": main,
           "toolplan": 6.0, "memory": 8.0}
    for _k in list(out):
        try:
            _v = float((aux.get(_k) or {}).get("default_timeout") or 0)
        except (TypeError, ValueError):
            _v = 0.0
        if 1.0 <= _v <= 300.0:
            out[_k] = _v
    sr = (cur or {}).get("search") if isinstance((cur or {}).get("search"), dict) else {}
    out["search"] = _f(sr.get("timeout"), 45.0, 5.0)
    return out
