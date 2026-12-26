# -*- coding: utf-8 -*-
"""routers/persona.py —— persona 域（P4-A：模块级路由 + Depends 依赖包）

路由是**模块级函数**，依赖由 _dep=Depends(_shared.deps) 注入（**每个 app 一份**，见 routers/_shared.py）。
⚠️ deps() 的 request 参数必须有 : Request 注解，否则 FastAPI 当查询参数用（422）。
⚠️ 注入参数名用 _dep：正文里叫 d 的局部变量很常见，会撞名。
"""

import asyncio
import inspect
import json
import os
import time

from prompts import prompt_files

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from admin.routers import _shared

router = APIRouter()


def _live():
    """人设的唯一来源模块（data/persona.md）。懒导入：删掉它也不该让整个面板起不来。"""
    from prompts import persona_store
    return persona_store


@router.get("/api/persona")
def api_persona_get(_dep=Depends(_shared.deps)):
    # 🔴 2026-10-01：读的是**唯一来源** data/persona.md（不再是 kv 优先 —— 那样会和 defaults 漂移）
    try:
        text = _live().read_live()
    except Exception as e:                                     # noqa: BLE001
        _dep.log.warning("读 %s 失败：%s", "data/persona.md", e)
        text = ""
    # ⚠️ 只有"文件根本不在"才回退旧 kv —— 文件在（哪怕内容是空）就以文件为准
    if not _live().exists():
        text = _dep._s(_dep._call(_dep._fn("kv_get"), "persona", ""))
    return {"text": text, "length": len(text)}

@router.put("/api/persona")
def api_persona_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    if "text" not in payload:
        raise HTTPException(400, "缺少 text 字段")
    text = _dep._s(payload.get("text"))
    # 🔴 写进唯一来源（原子写）；不再写 kv —— 只有一份，就不会再漂移
    path = _live().write_live(text)
    _dep.log.info("人设已更新（%d 字符）-> %s —— brain 下次回复即生效", len(text), path.name)
    return {"ok": True, "length": len(text)}

@router.post("/api/persona/sync")
def api_persona_sync(_dep=Depends(_shared.deps)):
    """【同步到出厂】（2026-10-06 用户设计，全站同款）：当前人设 -> 新出厂基线（defaults/persona.md）。

    人设的出厂基线原本只当「首次安装模板」；现在它同时是「我认可的版本」——
    之后就算 data/persona.md 改坏，模板里永远有一份可回退的底稿。
    ⚠️ defaults 在 git 里 —— 覆盖后 git diff 可见、可版本回退。
    """
    from prompts import prompt_files
    try:
        text = _live().read_live()
    except Exception as e:                                      # noqa: BLE001
        raise HTTPException(400, "读当前人设失败：%s" % e)
    if not text.strip():
        raise HTTPException(400, "当前人设是空的，没有可同步的内容")
    prompt_files.write_baseline("persona.md", text)
    _dep.log.info("人设已设为新出厂基线（%d 字符）-> defaults/persona.md", len(text))
    return {"ok": True, "length": len(text)}

# ---------------------------------------------------------------- 检索规划提示词（kb_plan · 2026-10-04）
#  人设页第三张卡：每轮回复前小模型「先想好查什么」用的提示词。照记忆标准同一套思路：
#  出厂默认在**代码里**（kb_plan._SYS）；这里读写 data/kb_plan_sys.txt；清空保存 = 回落默认。
#  机器人每轮现读文件 —— 保存下一次回复即生效，不用重启。
@router.get("/api/kbplan_sys")
def api_kbplan_sys_get(_dep=Depends(_shared.deps)):
    """规划器当前生效的提示词 + **它现在会打到哪家/哪个模型**。

    ⚠️ 面板对**老记录**（那时还没把 sys/model 写进记录）就靠这里兜底显示"当前生效版"，
       并且必须**标明是当前、不是当时**（不然会误导追溯）。
    """
    from retrieval.legacy import kb_plan
    text = kb_plan._sys_text()
    model = provider = ""
    try:
        model = str(kb_plan._endpoint({})[2] or "")
        provider = str(kb_plan._provider_label({}) or "")
    except Exception as e:                                     # noqa: BLE001
        _dep.log.warning("读规划器端点失败（面板显示留空）：%s", e)
    return {"text": text, "custom": bool(kb_plan._sys_override()), "length": len(text),
            "model": model, "provider": provider}

# ---------------------------------------------------------------- 前端版本号（2026-10-04）
#  前端（拆分后）拿它和**首次调用的响应**比对：不一样 -> 右下角弹「有新版本 · 点这里刷新」。
#  🔴 为什么必须有：前端改了、页面没重新加载 -> 用户看到的还是旧界面（今天为此来回三次）。
#  ⚠️ 算法只有一份（web_assets.asset_version），和注入 ?v= 用的那个是同一个函数。
@router.get("/api/asset_version", include_in_schema=False)
def api_asset_version():
    from admin.web_assets import asset_version
    return {"v": asset_version()}


# ---------------------------------------------------------------- 末尾【行为提醒】（2026-10-04）
#  人设页第四张卡：机器人拼在**最后一条 user 消息末尾**的那段话（越靠后权重越高）。
#  出厂默认在代码里（brain._TAIL_REMINDER_DEFAULT）；这里读写 data/tail_reminder.txt；清空 = 回默认。

@router.get("/api/tail_reminder")
def api_tail_reminder_get(_dep=Depends(_shared.deps)):
    """当前生效的【行为提醒】：文件覆盖 > 配置 > 代码默认（并标明来源，别让人以为是自定义的）。"""
    from llm import brain
    ov = brain.tail_override()
    cfg_txt = ""
    try:
        cfg_txt = str(((_dep.cfg or {}).get("ai") or {}).get("tail_reminder_text") or "").strip()
    except Exception:                                          # noqa: BLE001
        cfg_txt = ""
    text = brain.tail_text(cfg_txt)
    src = "file" if ov else ("config" if cfg_txt else "code")
    on = True
    try:
        on = bool(((_dep.cfg or {}).get("ai") or {}).get("tail_reminder", True))
    except Exception:                                          # noqa: BLE001
        on = True
    return {"text": text, "custom": bool(ov), "length": len(text), "source": src, "on": on}


@router.post("/api/tail_reminder/sync")
def api_tail_reminder_sync(payload: dict = Body(default={}), _dep=Depends(_shared.deps)):
    """【同步到出厂】（2026-10-06 用户设计，全站提示词同款）：当前内容 -> 新出厂基线。"""
    text = _dep._s(payload.get("text"))
    if not text.strip():
        raise HTTPException(400, "同步的内容不能为空")
    prompt_files.write_baseline("tail_reminder.md", text)
    prompt_files.clear_custom(prompt_files.TAIL_PATH)
    _dep.log.info("【行为提醒】已设为新出厂基线（%d 字符）", len(text))
    return {"ok": True, "custom": False, "text": text, "length": len(text), "source": "baseline"}

@router.put("/api/tail_reminder")
def api_tail_reminder_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    if "text" not in payload:
        raise HTTPException(400, "缺少 text 字段")
    from llm import brain
    text = str(payload.get("text") or "").strip()
    if not text:
        try:
            brain.TAIL_PATH.unlink(missing_ok=True)            # 清空 = 恢复默认
        except Exception as e:                                 # noqa: BLE001
            _dep.log.warning("删 %s 失败：%s", brain.TAIL_PATH.name, e)
        _dep.log.info("【行为提醒】已恢复默认（%d 字符）", len(brain._TAIL_REMINDER_DEFAULT))
        return {"ok": True, "custom": False, "text": brain._TAIL_REMINDER_DEFAULT,
                "length": len(brain._TAIL_REMINDER_DEFAULT), "source": "code"}
    brain.TAIL_PATH.parent.mkdir(parents=True, exist_ok=True)
    brain.TAIL_PATH.write_text(text, encoding="utf-8")
    _dep.log.info("【行为提醒】已更新（%d 字符）-> %s —— 下一次回复即生效", len(text), brain.TAIL_PATH.name)
    return {"ok": True, "custom": True, "text": text, "length": len(text), "source": "file"}


@router.post("/api/kbplan_sys/sync")
def api_kbplan_sys_sync(payload: dict = Body(default={}), _dep=Depends(_shared.deps)):
    """【同步到出厂】（2026-10-06 用户设计，全站提示词同款）：当前内容 -> 新出厂基线。"""
    from retrieval.legacy import kb_plan
    text = _dep._s(payload.get("text"))
    if not text.strip():
        raise HTTPException(400, "同步的内容不能为空")
    prompt_files.write_baseline("kb_plan_sys.md", text)
    kb_plan.clear_custom()
    _dep.log.info("检索规划提示词已设为新出厂基线（%d 字符）", len(text))
    return {"ok": True, "custom": False, "text": text, "length": len(text)}

@router.post("/api/summary_sys/sync")
def api_summary_sys_sync(payload: dict = Body(default={}), _dep=Depends(_shared.deps)):
    """【同步到出厂】（2026-10-06 用户设计，全站提示词同款）：当前内容 -> 新出厂基线。"""
    text = _dep._s(payload.get("text"))
    if not text.strip():
        raise HTTPException(400, "同步的内容不能为空")
    prompt_files.write_baseline("summary_sys.md", text)
    prompt_files.clear_custom(prompt_files.SUMMARY_PATH)
    _dep.log.info("总结提示词已设为新出厂基线（%d 字符）", len(text))
    return {"ok": True, "custom": False, "text": text, "length": len(text), "source": "baseline"}

@router.put("/api/kbplan_sys")
def api_kbplan_sys_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    if "text" not in payload:
        raise HTTPException(400, "缺少 text 字段")
    from retrieval.legacy import kb_plan
    text = str(payload.get("text") or "").strip()
    if not text:
        try:
            kb_plan.SYS_PATH.unlink(missing_ok=True)           # 清空 = 恢复代码默认
        except Exception as e:                                 # noqa: BLE001
            _dep.log.warning("删 %s 失败：%s", kb_plan.SYS_PATH.name, e)
        _dep.log.info("检索规划提示词已恢复代码默认（%d 字符）", len(kb_plan._SYS))
        return {"ok": True, "custom": False, "text": kb_plan._SYS, "length": len(kb_plan._SYS)}
    kb_plan.SYS_PATH.parent.mkdir(parents=True, exist_ok=True)
    kb_plan.SYS_PATH.write_text(text, encoding="utf-8")
    _dep.log.info("检索规划提示词已更新（%d 字符）-> %s —— 下一次回复即生效",
                  len(text), kb_plan.SYS_PATH.name)
    return {"ok": True, "custom": True, "text": text, "length": len(text)}


@router.get("/api/summary_sys")
def api_summary_sys_get(_dep=Depends(_shared.deps)):
    """群聊摘要的**总结提示词**：文件覆盖 > 代码默认（并标来源，别让人以为是自定义的）。"""
    from llm import brain
    ov = brain.summary_override()
    text = brain.summary_text()
    return {"text": text, "custom": bool(ov), "length": len(text),
            "source": ("file" if ov else "code"),
            "default": brain._SUMMARY_SYS_DEFAULT, "default_length": len(brain._SUMMARY_SYS_DEFAULT)}


@router.put("/api/summary_sys")
def api_summary_sys_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    if "text" not in payload:
        raise HTTPException(400, "缺少 text 字段")
    from llm import brain
    text = str(payload.get("text") or "").strip()
    if not text:
        try:
            brain.SUMMARY_PATH.unlink(missing_ok=True)          # 清空 = 恢复代码默认
        except Exception as e:                                  # noqa: BLE001
            _dep.log.warning("删 %s 失败：%s", brain.SUMMARY_PATH.name, e)
        _dep.log.info("摘要提示词已恢复代码默认（%d 字符）", len(brain._SUMMARY_SYS_DEFAULT))
        return {"ok": True, "custom": False, "text": brain._SUMMARY_SYS_DEFAULT,
                "length": len(brain._SUMMARY_SYS_DEFAULT), "source": "code"}
    brain.SUMMARY_PATH.parent.mkdir(parents=True, exist_ok=True)
    brain.SUMMARY_PATH.write_text(text, encoding="utf-8")
    _dep.log.info("摘要提示词已更新（%d 字符）-> %s —— 下一次压缩即生效",
                  len(text), brain.SUMMARY_PATH.name)
    return {"ok": True, "custom": True, "text": text, "length": len(text), "source": "file"}


# ---------------------------------------------------------------- 三段调用卡片（2026-10-29）
#  来历：docs/00_契约/09_三段调用方案A.md §11 —— 人设页提示词卡片：
#    · 工具规划提示词 = 第 2 次（原生 tools：search / web_search；JSON 只是兜底）；
#    · （旧「记忆收尾提示词」卡已按 §11.3 删除，端点保留兼容读取）。
#  契约照 /api/summary_sys（同一套 prompt registry，不另造存储）：
#    GET 返回**生效文本** + 来源 + 出厂基线；PUT 空文本 = 删自定义文件、回出厂基线。
#  🔴 代码已接第 2/4 轮；默认 ai.tool_plan=off / ai.memory_worker=auto，
#     wired 按当前配置动态返回，避免「保存了但不知道何时生效」的误解。
def _ai_cfg(_dep) -> dict:
    try:
        ai = (_dep.cfg or {}).get("ai") or {}
        return ai if isinstance(ai, dict) else {}
    except Exception:                                            # noqa: BLE001
        return {}


def _mode_of(_dep, key: str, default: str = "off") -> str:
    raw = _ai_cfg(_dep).get(key, default)
    if isinstance(raw, dict):
        raw = raw.get("mode", default)
    return str(raw if raw is not None else default).strip().lower()


def _tool_plan_wired(_dep) -> bool:
    """提示词已接第 2 轮；默认 off 时只保存不调用。"""
    return _mode_of(_dep, "tool_plan") in ("shadow", "execute")


def _memory_close_wired(_dep) -> bool:
    """记忆收尾已接第 4 轮；auto 只在 main_reply_tools=none 时启用。"""
    mem = _mode_of(_dep, "memory_worker", "auto")
    if mem in ("off", "0", "false", "no", "never", "disabled"):
        return False
    if mem in ("on", "1", "true", "yes", "always"):
        return True
    return _mode_of(_dep, "main_reply_tools", "auto") == "none"


def _tool_plan_note(_dep) -> str:
    if _tool_plan_wired(_dep):
        return "已接第 2 轮；当前 ai.tool_plan 开启，下一轮生效"
    return "已接第 2 轮；当前 ai.tool_plan=off（默认），开启 shadow/execute 后生效"


def _memory_close_note(_dep) -> str:
    if _memory_close_wired(_dep):
        return "已接第 4 轮；当前 ai.memory_worker 已启用"
    return "已接第 4 轮；默认 auto，仅在 ai.main_reply_tools=none 时启用"


@router.get("/api/tool_plan_sys")
def api_tool_plan_sys_get(_dep=Depends(_shared.deps)):
    """工具规划提示词（第 2 轮）：文件覆盖 > 出厂基线（并标来源，别让人以为是自定义的）。"""
    ov = prompt_files.tool_plan_override()
    text = prompt_files.tool_plan_text()
    base_txt = prompt_files.read_baseline("tool_plan_sys.md", prompt_files.TOOL_PLAN_DEFAULT)
    return {"text": text, "custom": bool(ov), "length": len(text),
            "source": ("file" if ov else "baseline"),
            "default": base_txt, "default_length": len(base_txt),
            "code_default": prompt_files.TOOL_PLAN_DEFAULT,
            "code_default_length": len(prompt_files.TOOL_PLAN_DEFAULT),
            "path": str(prompt_files.TOOL_PLAN_PATH.name),
            "wired": _tool_plan_wired(_dep), "note": _tool_plan_note(_dep)}


@router.put("/api/tool_plan_sys")
def api_tool_plan_sys_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    """保存工具规划提示词；text 为空 = 删掉覆盖、回出厂基线。**下一次用到即生效**；wired 动态反映当前配置。"""
    if "text" not in payload:
        raise HTTPException(400, "缺少 text 字段")
    text = str(payload.get("text") or "").strip()
    if not text:
        try:
            prompt_files.TOOL_PLAN_PATH.unlink(missing_ok=True)     # 清空 = 恢复出厂基线
        except Exception as e:                                      # noqa: BLE001
            _dep.log.warning("删 %s 失败：%s", prompt_files.TOOL_PLAN_PATH.name, e)
        back = prompt_files.tool_plan_text()
        _dep.log.info("工具规划提示词已恢复出厂基线（%d 字符）", len(back))
        return {"ok": True, "custom": False, "text": back, "length": len(back),
                "source": "baseline", "wired": _tool_plan_wired(_dep)}
    prompt_files.TOOL_PLAN_PATH.parent.mkdir(parents=True, exist_ok=True)
    prompt_files.TOOL_PLAN_PATH.write_text(text, encoding="utf-8")
    _dep.log.info("工具规划提示词已更新（%d 字符）-> %s —— 下一次用到即生效",
                  len(text), prompt_files.TOOL_PLAN_PATH.name)
    return {"ok": True, "custom": True, "text": text, "length": len(text),
            "source": "file", "wired": _tool_plan_wired(_dep)}


@router.post("/api/tool_plan_sys/sync")
def api_tool_plan_sys_sync(payload: dict = Body(default={}), _dep=Depends(_shared.deps)):
    """【同步到出厂】（全站提示词同款）：当前内容 -> 新出厂基线（prompts/defaults/tool_plan_sys.md）。"""
    text = _dep._s(payload.get("text"))
    if not text.strip():
        raise HTTPException(400, "同步的内容不能为空")
    prompt_files.write_baseline("tool_plan_sys.md", text)
    prompt_files.clear_custom(prompt_files.TOOL_PLAN_PATH)
    _dep.log.info("工具规划提示词已设为新出厂基线（%d 字符）", len(text))
    return {"ok": True, "custom": False, "text": text, "length": len(text),
            "source": "baseline", "wired": _tool_plan_wired(_dep)}


@router.get("/api/memory_close_sys")
def api_memory_close_sys_get(_dep=Depends(_shared.deps)):
    """记忆收尾提示词（第 4 轮）：文件覆盖 > 出厂基线（并标来源，别让人以为是自定义的）。"""
    ov = prompt_files.memory_close_override()
    text = prompt_files.memory_close_text()
    base_txt = prompt_files.read_baseline("memory_close_sys.md", prompt_files.MEMORY_CLOSE_DEFAULT)
    return {"text": text, "custom": bool(ov), "length": len(text),
            "source": ("file" if ov else "baseline"),
            "default": base_txt, "default_length": len(base_txt),
            "code_default": prompt_files.MEMORY_CLOSE_DEFAULT,
            "code_default_length": len(prompt_files.MEMORY_CLOSE_DEFAULT),
            "path": str(prompt_files.MEMORY_CLOSE_PATH.name),
            "wired": _memory_close_wired(_dep), "note": _memory_close_note(_dep)}


@router.put("/api/memory_close_sys")
def api_memory_close_sys_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    """保存记忆收尾提示词；text 为空 = 删掉覆盖、回出厂基线。**下一次用到即生效**；wired 动态反映当前配置。"""
    if "text" not in payload:
        raise HTTPException(400, "缺少 text 字段")
    text = str(payload.get("text") or "").strip()
    if not text:
        try:
            prompt_files.MEMORY_CLOSE_PATH.unlink(missing_ok=True)  # 清空 = 恢复出厂基线
        except Exception as e:                                      # noqa: BLE001
            _dep.log.warning("删 %s 失败：%s", prompt_files.MEMORY_CLOSE_PATH.name, e)
        back = prompt_files.memory_close_text()
        _dep.log.info("记忆收尾提示词已恢复出厂基线（%d 字符）", len(back))
        return {"ok": True, "custom": False, "text": back, "length": len(back),
                "source": "baseline", "wired": _memory_close_wired(_dep)}
    prompt_files.MEMORY_CLOSE_PATH.parent.mkdir(parents=True, exist_ok=True)
    prompt_files.MEMORY_CLOSE_PATH.write_text(text, encoding="utf-8")
    _dep.log.info("记忆收尾提示词已更新（%d 字符）-> %s —— 下一次用到即生效",
                  len(text), prompt_files.MEMORY_CLOSE_PATH.name)
    return {"ok": True, "custom": True, "text": text, "length": len(text),
            "source": "file", "wired": _memory_close_wired(_dep)}


@router.post("/api/memory_close_sys/sync")
def api_memory_close_sys_sync(payload: dict = Body(default={}), _dep=Depends(_shared.deps)):
    """【同步到出厂】（全站提示词同款）：当前内容 -> 新出厂基线（prompts/defaults/memory_close_sys.md）。"""
    text = _dep._s(payload.get("text"))
    if not text.strip():
        raise HTTPException(400, "同步的内容不能为空")
    prompt_files.write_baseline("memory_close_sys.md", text)
    prompt_files.clear_custom(prompt_files.MEMORY_CLOSE_PATH)
    _dep.log.info("记忆收尾提示词已设为新出厂基线（%d 字符）", len(text))
    return {"ok": True, "custom": False, "text": text, "length": len(text),
            "source": "baseline", "wired": _memory_close_wired(_dep)}


# ---------------------------------------------------------------- 联网搜索助手提示词（2026-10-06）
#  模型页 ·「联网搜索」卡片：**搜索助手自己的系统提示词**（发给搜索模型，不是主模型）。
#  出厂默认在代码里（prompt_files.SEARCH_DEFAULT）；这里读写 data/search_sys.txt；清空 = 回默认。
#  ⚠️ 探测（网页「测试搜索能力」）与实际搜索**共用这一段** —— 保存完点测试，用的就是新的那版。
@router.get("/api/search_sys")
def api_search_sys_get(_dep=Depends(_shared.deps)):
    """联网搜索提示词：文件覆盖 > 代码默认（并标来源，别让人以为是自定义的）。"""
    import prompts.prompt_files as pf
    ov = pf.search_override()
    text = pf.search_text()
    return {"text": text, "custom": bool(ov), "length": len(text),
            "source": ("file" if ov else "code"),
            "default": pf.SEARCH_DEFAULT, "default_length": len(pf.SEARCH_DEFAULT),
            "path": str(pf.SEARCH_PATH.name)}


# ---- 表情标签提示词（2026-10-06 用户要求：静态文案可编辑，只有 {tags} 词表动态注入）----

@router.get("/api/sticker_tags")
def api_sticker_tags_get(_dep=Depends(_shared.deps)):
    """模板文本（带 {tags} 占位符）：data/sticker_tags.md（自定义）> defaults（基线）。"""
    import prompts.prompt_files as _pf
    custom = _pf.STICKER_PATH.is_file()
    text = _pf.sticker_template()
    return {"text": text, "length": len(text), "custom": custom}

@router.put("/api/sticker_tags")
def api_sticker_tags_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    if "text" not in payload:
        raise HTTPException(400, "缺少 text 字段")
    import prompts.prompt_files as _pf
    text = _dep._s(payload.get("text")).rstrip("\r\n")
    if not text.strip():
        _pf.clear_custom(_pf.STICKER_PATH)
        back = _pf.sticker_template()
        _dep.log.info("表情标签模板已恢复出厂默认")
        return {"ok": True, "custom": False, "text": back, "length": len(back)}
    _pf.STICKER_PATH.parent.mkdir(parents=True, exist_ok=True)
    _pf.STICKER_PATH.write_text(text, encoding="utf-8")
    _dep.log.info("表情标签模板已更新（%d 字符）—— 下一次请求即生效", len(text))
    if "{tags}" not in text:
        _dep.log.warning("表情标签模板里没有 {tags} 占位符 —— 实时词表会被附在末尾（建议补上）")
    return {"ok": True, "custom": True, "text": text, "length": len(text)}

@router.post("/api/sticker_tags/sync")
def api_sticker_tags_sync(payload: dict = Body(default={}), _dep=Depends(_shared.deps)):
    """【同步到出厂】（2026-10-06 用户设计，全站同款）：当前模板 -> 新出厂基线。"""
    import prompts.prompt_files as _pf
    text = _dep._s(payload.get("text"))
    if not text.strip():
        raise HTTPException(400, "同步的内容不能为空")
    prompt_files.write_baseline("sticker_tags.md", text)
    _pf.clear_custom(_pf.STICKER_PATH)
    _dep.log.info("表情标签模板已设为新出厂基线（%d 字符）", len(text))
    return {"ok": True, "custom": False, "text": text, "length": len(text)}

@router.post("/api/search_sys/sync")
def api_search_sys_sync(payload: dict = Body(default={}), _dep=Depends(_shared.deps)):
    """【同步到出厂】（2026-10-06 用户设计；搜索助手界面已摘除，端点保持契约完整）。"""
    text = _dep._s(payload.get("text"))
    if not text.strip():
        raise HTTPException(400, "同步的内容不能为空")
    prompt_files.write_baseline("search_sys.md", text)
    prompt_files.clear_custom(prompt_files.SEARCH_PATH)
    _dep.log.info("搜索助手提示词已设为新出厂基线（%d 字符）", len(text))
    return {"ok": True, "custom": False, "text": text, "length": len(text), "source": "baseline"}

@router.put("/api/search_sys")
def api_search_sys_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    if "text" not in payload:
        raise HTTPException(400, "缺少 text 字段")
    import prompts.prompt_files as pf
    text = str(payload.get("text") or "").strip()
    if not text:
        try:
            pf.SEARCH_PATH.unlink(missing_ok=True)             # 清空 = 恢复代码默认
        except Exception as e:                                 # noqa: BLE001
            _dep.log.warning("删 %s 失败：%s", pf.SEARCH_PATH.name, e)
        _dep.log.info("联网搜索提示词已恢复代码默认（%d 字符）", len(pf.SEARCH_DEFAULT))
        return {"ok": True, "custom": False, "text": pf.SEARCH_DEFAULT,
                "length": len(pf.SEARCH_DEFAULT), "source": "code"}
    pf.SEARCH_PATH.parent.mkdir(parents=True, exist_ok=True)
    pf.SEARCH_PATH.write_text(text, encoding="utf-8")
    _dep.log.info("联网搜索提示词已更新（%d 字符）-> %s —— 下一次搜索即生效",
                  len(text), pf.SEARCH_PATH.name)
    return {"ok": True, "custom": True, "text": text, "length": len(text), "source": "file"}


def _tool_view(t: dict, where: str) -> dict:
    """把一份 tool schema 拍平成前端好画的样子。"""
    fn = (t or {}).get("function") or (t or {})
    params = ((fn.get("parameters") or {}).get("properties") or {})
    return {"name": str(fn.get("name") or ""), "description": str(fn.get("description") or ""),
            "params": [{"name": k, "description": str((v or {}).get("description") or "")}
                       for k, v in params.items()],
            "where": where}


def _web_city(cfg) -> str:
    """web 工具说明里的默认城市 = config.yaml 的 ai.default_city（与 bot.py 交给 brain 的**同一个源**）。

    🔴 中-3：以前只读接口调的是 wt.web_tools()（无参）-> 默认城市被写成模块常量 DEFAULT_CITY，
       于是卡片里 get_weather 显示的默认城市可能和真机不一致。现在显式把 cfg 里的值传进去。
    """
    try:
        ai = (cfg or {}).get("ai") or {}
        city = str(ai.get("default_city") or "").strip()
    except Exception:                                          # noqa: BLE001
        city = ""
    if city:
        return city
    try:
        import llm.web_tools as wt
        return str(wt.DEFAULT_CITY)
    except Exception:                                          # noqa: BLE001
        return "北京"


def _web_mounted_names(cfg) -> list:
    """当前**真会挂上**的 web 工具名（中-4）：只构建、不改全局（build_tools，不是 web_tools）。

    ⚠️ web_search 是条件工具（ai.search.enabled 关着就不挂）—— registry.CONDITIONAL 里写明了的那类。
    """
    import llm.web_tools as wt
    return [str((t.get("function") or {}).get("name") or "") for t in wt.build_tools(_web_city(cfg))]


@router.get("/api/tools")
def api_tools_get(_dep=Depends(_shared.deps)):
    """R2 工具规划会带上哪些工具（名字 + 说明 + 参数）—— 给上下文弹窗/工具页做说明。

    🔴 2026-10-05（用户：「记忆标准在主回复上下文里看不到，我要所有来源都可追溯」）：
      **记忆标准不在 messages 里**，它是 save_memory 这个**工具定义**的说明（随请求以 tools 字段发）——
      所以弹窗要能单独看到它。
    ⚠️ 返回的是**当前**定义：历史记录只存了工具名，还原不了当时的说明（不装能还原）。
    """
    items = []
    # search 也是 R2 的模型工具：它同时是公共 registry 能力，但 /api/tools
    # 的 items 不能只列 web_search/save_memory，否则「模型工具」区会漏掉 search。
    try:
        _search_item = _tool_view({
            "type": "function",
            "function": {
                "name": "search",
                "description": "细检索不足时，再查一次知识库（本地检索，不联网）。",
                "parameters": {"type": "object", "properties": {
                    "query": {"type": "string", "description": "检索词"},
                    "top_k": {"type": "integer", "description": "最多返回几条"},
                }, "required": ["query"]},
            },
        }, "llm/tool_plan.py · SEARCH_FALLBACK")
        _search_item["also_public"] = True
        _search_item["round"] = "R2"
        items.append(_search_item)
    except Exception as e:                                      # noqa: BLE001
        _dep.log.warning("取 search 工具说明失败：%s", e)
    try:
        from memory import learn
        _memory_item = _tool_view(learn.save_memory_tool(), "learn.py · save_memory_tool()")
        _memory_item["round"] = "R4"
        items.append(_memory_item)
    except Exception as e:                                      # noqa: BLE001
        _dep.log.warning("取 save_memory 工具失败：%s", e)
    try:
        import llm.web_tools as wt
        fn = getattr(wt, "web_tools", None)
        if callable(fn):
            # 🔴 中-3 同类修复：只读接口不许写全局状态 —— 以前是 fn()（无参），
            #    会把模块级 _active_city 改成默认城市；现在显式传 cfg 的城市 + remember=False。
            for t in (fn(_web_city(_dep.cfg), remember=False) or []):
                _web_item = _tool_view(t, "tools/web_tools.py")
                _web_item["round"] = "R2"
                items.append(_web_item)
    except Exception as e:                                      # noqa: BLE001
        _dep.log.warning("取 web_tools 失败：%s", e)
    on = True
    try:
        on = bool(((_dep.cfg or {}).get("ai") or {}).get("web_tools_enabled", True))
    except Exception:                                          # noqa: BLE001
        on = True
    # ------------------------------------------------------------------
    # 阶段 6：在原有「LLM 工具说明」契约之上，追加**公共工具注册表**视图。
    # 原有 items / count / web_enabled / note 一个字都不改（上下文弹窗还在用）；
    # registry 是新增字段：按 scope 分组 + 当前账号可用性 + 注册表指纹。
    # 前端「设置 -> 公共工具与能力」读它；新工具只要在 app.tool_registry 登记一次，
    # 下一次请求就会出现（不写死任何工具名）。
    # ------------------------------------------------------------------
    acct = ""
    try:
        state = getattr(getattr(_dep, "app", None), "state", None)
        acct = str(getattr(state, "account_id", "") or "").strip()
        if not acct:
            rt = getattr(state, "runtime", None)
            if rt is not None:
                acct = str(getattr(rt, "account_id", "") or "").strip()
    except Exception:                                          # noqa: BLE001
        acct = ""
    registry = {}
    registry_error = ""
    try:
        from app import tool_registry as _tool_registry
        registry = _tool_registry.describe(acct)
    except Exception as e:                                     # noqa: BLE001
        # 注册表坏了也不能拖垮上下文弹窗：明确报错，但原字段照旧返回。
        _dep.log.warning("取工具注册表失败：%s", e)
        registry_error = "%s: %s" % (type(e).__name__, e)
        registry = {"schema": "tools.v1", "account_id": acct,
                    "groups": {"public": [], "account": []},
                    "counts": {"public": 0, "account": 0, "visible": 0,
                               "available": 0, "executable": 0},
                    "fingerprint": "", "note": ""}
    out = {"items": items, "count": len(items), "web_enabled": on,
           "note": "说明取**当前**定义；历史记录只存了工具名",
           "registry": registry,
           "tools": registry.get("groups") or {"public": [], "account": []},
           "tool_account": acct}
    if registry_error:
        out["registry_error"] = registry_error
    return out


@router.get("/api/tool_desc")
def api_tool_desc_get(_dep=Depends(_shared.deps)):
    """可编辑的工具说明（联网三件套）：当前生效文本 + **代码默认** + 来源（file/code）。

    契约照 /api/summary_sys：每条都带 default（代码默认说明）和 source（file=有覆盖 / code=没有）。
    🔴 中-3：只读接口**不许有副作用** —— 走 wt.build_tools()（只构建）而不是 wt.web_tools()；
       后者会 set_default_city() 写模块级 _active_city：看一次卡片就改掉运行期的默认城市。
    🔴 中-4：items 只列**当前真挂上**的工具；可改但没挂上的（ai.search.enabled=false 时的 web_search）
       放进 not_mounted 并注明 —— 那种情况下 PUT 仍会成功，不再算「静默不一致」。

    ⚠️ save_memory **不在里面** —— 它的可改部分是「记忆标准」（人设页第二张卡），
      两个入口改同一段话就是两个源（会漂移）✗。想看它的说明去 **`/api/tools`**（上下文弹窗那一步），
      那个接口才是「随请求发出去的全部工具」。
    """
    import llm.registry as reg
    import llm.web_tools as wt
    ov = reg.overridden()
    items = []
    try:
        for t in wt.build_tools(_web_city(_dep.cfg)):
            fn = (t.get("function") or {})
            nm = str(fn.get("name") or "")
            if not nm:
                continue
            code_default = str(fn.get("description") or "")
            text = reg.desc_for(nm, code_default)
            import prompts.prompt_files as _pf
            _bl = _pf.FACTORY_DIR / "tool_desc" / (nm + ".md")
            source = ("file" if nm in ov
                      else ("baseline" if _bl.is_file() else "code"))
            items.append({"name": nm, "text": text, "default": code_default,
                          "source": source,
                          "editable": nm in reg.EDITABLE,
                          "custom": nm in ov, "length": len(text),
                          "params": list(((fn.get("parameters") or {}).get("properties") or {}).keys())})
    except Exception as e:                                      # noqa: BLE001
        _dep.log.warning("取 web_tools 失败：%s", e)
        items = []
    names = [x["name"] for x in items]
    miss = [n for n in reg.EDITABLE if n not in names]
    # 🔴 2026-10-30（方案 A · 09 §3/§11）：卡片改名「工具目录说明」= 第 2 次规划器看到的两条目录：
    #   search（公共工具，协议定义只读） + web_search（说明可改）。这里给前端一份**目录视图**，
    #   items / editable / not_mounted 等老字段一个不动（其它调用方照旧）。
    catalog = []
    try:
        from app import tool_registry as _tr
        _spec = _tr.DEFAULT_REGISTRY.get("search")
        if _spec is not None:
            catalog.append({"name": "search", "text": str(getattr(_spec, "description", "") or ""),
                            "editable": False, "source": "registry",
                            "params": list(((getattr(_spec, "parameters", None) or {})
                                            .get("properties") or {}).keys()),
                            "note": "公共工具 · 协议定义只读（改说明会漂移，故不开放）"})
    except Exception as e:                                      # noqa: BLE001
        _dep.log.warning("取公共工具 search 说明失败：%s", e)
    for it in items:
        catalog.append({"name": it["name"], "text": it["text"], "editable": bool(it["editable"]),
                        "source": it["source"], "params": it.get("params") or [],
                        "default": it.get("default", ""), "custom": bool(it.get("custom")),
                        "length": it.get("length", len(it["text"]))})
    for nm in miss:                                             # 可改但当前没挂上（web_search 关着时）
        try:
            _desc = reg.desc_for(nm, "")
        except Exception:                                       # noqa: BLE001
            _desc = ""
        if _desc:
            catalog.append({"name": nm, "text": _desc, "editable": True, "source": "baseline",
                            "params": [], "mounted": False,
                            "note": "当前没挂上（联网搜索关着）；说明仍可改，等挂上就生效"})
    return {"items": items, "editable": list(reg.EDITABLE),
            "catalog": catalog,
            "not_mounted": miss,
            "note": "工具目录说明：search 只读；web_search 可改「什么时候该调」。参数结构不给改（协议契约）。清空保存 = 回代码默认。",
            "note_missing": ("这些可改工具当前没挂上（说明仍可改、等挂上就生效）：" + "、".join(miss)) if miss else "",
            "path": str(reg.DESC_PATH.name)}


@router.post("/api/tool_desc/{name}/sync")
def api_tool_desc_sync(name: str, payload: dict = Body(default={}), _dep=Depends(_shared.deps)):
    """【同步到出厂】（2026-10-06 用户设计，全站提示词同款）：当前说明 -> 该工具的新出厂基线。"""
    import llm.registry as reg
    text = str(payload.get("text") or "")
    if not text.strip():
        raise HTTPException(400, "同步的内容不能为空")
    _MAX = 4000
    if len(text) > _MAX:
        raise HTTPException(400, "太长了（%d 字，上限 %d）" % (len(text), _MAX))
    try:
        r = reg.sync_baseline(name, text)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _dep.log.info("工具说明已设为新出厂基线：%s（%d 字符）", name, r["length"])
    return {"ok": True, **r, "source": "baseline"}

@router.put("/api/tool_desc")
def api_tool_desc_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    """改一个工具的说明；text 为空 = 删掉覆盖回默认。**每轮现读**，保存下次请求即生效。"""
    name = str(payload.get("name") or "")
    if "text" not in payload:
        raise HTTPException(400, "缺少 text 字段")
    import llm.registry as reg
    text = str(payload.get("text") or "")
    # 🔴 低-13（交叉验证提的）：工具说明**每条回复都随请求发** —— 黏太长就是每条回复都变贵。
    _MAX = 4000
    if len(text) > _MAX:
        raise HTTPException(400, "太长了（%d 字，上限 %d）—— 工具说明要短而准" % (len(text), _MAX))
    try:
        r = reg.save(name, text)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _dep.log.info("工具说明已更新：%s（%d 字符，%s）—— 下一次请求即生效",
                  name, r["length"], "自定义" if r["custom"] else "回默认")
    # 🔴 中-4：可改但**当前没挂上**的工具（web_search 在 ai.search.enabled=false 时）PUT 仍然成功 ——
    #    在响应里如实注明 mounted=false，别让人以为保存没生效（它只是还没挂上去）。
    mounted = True
    try:
        mounted = name in _web_mounted_names(_dep.cfg)
    except Exception as e:                                      # noqa: BLE001
        _dep.log.warning("查 web 工具当前是否挂上失败：%s", e)
    out = {"ok": True, **r, "source": ("file" if r["custom"] else "code"), "mounted": mounted}
    if not mounted:
        out["note"] = ("「%s」当前没挂上（例如联网搜索关着）—— 说明已保存，等它重新挂上就生效" % name)
    return out
