# -*- coding: utf-8 -*-
"""routers/memory.py —— memory 域（P4-A：模块级路由 + Depends 依赖包）

路由是**模块级函数**，依赖由 _dep=Depends(_shared.deps) 注入（**每个 app 一份**，见 routers/_shared.py）。
⚠️ deps() 的 request 参数必须有 : Request 注解，否则 FastAPI 当查询参数用（422）。
⚠️ 注入参数名用 _dep：正文里叫 d 的局部变量很常见，会撞名。
"""

import asyncio
import inspect
import json
import os
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from admin.routers import _shared

router = APIRouter()


@router.get("/api/memory_criteria")
def api_memory_criteria_get(_dep=Depends(_shared.deps)):
    """生效文本 = data/memory_criteria.txt（自定义）> defaults/memory_criteria.md（出厂基线）。"""
    import memory.learn as _learn
    text = _learn.memory_criteria()
    return {"text": text, "length": len(text),
            "custom": _learn._CRITERIA_DATA.is_file(), "limit": _dep._MEMORY_CRITERIA_MAX}

# ---- 群成员动态提示词（2026-10-06；同日改为**文件存储**，照 kb_plan_sys 同构）----

#  · 你的自定义 = data/digest_prompt.md（用户要求：自定义全落 data/ 下，方便统一管理/备份/外改）
#  · 出厂默认   = defaults/digest_prompt.md（member_digest._DIGEST_FILE；「恢复出厂」的回退参照）
#  · 生效方式 = 每轮 generate **现读文件** —— 保存下一次刷新即生效，不用重启、不用刷缓存。

@router.get("/api/digest_prompt")
def api_digest_prompt_get(_dep=Depends(_shared.deps)):
    import memory.member_digest as _md
    text = _md.digest_prompt()
    return {"text": text, "length": len(text), "custom": _md.DIGEST_DATA_FILE.is_file()}

@router.put("/api/digest_prompt")
def api_digest_prompt_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    if "text" not in payload:
        raise HTTPException(400, "缺少 text 字段")
    import memory.member_digest as _md
    text = _dep._s(payload.get("text")).rstrip("\r\n")
    if not text.strip():
        try:
            _md.DIGEST_DATA_FILE.unlink(missing_ok=True)      # 清空保存 = 删自定义文件 -> 回落出厂
        except OSError as e:
            _dep.log.warning("删 %s 失败：%s", _md.DIGEST_DATA_FILE.name, e)
        _dep.log.info("群成员动态提示词已恢复出厂默认")
        back = _md.digest_prompt()
        return {"ok": True, "custom": False, "text": back, "length": len(back)}
    _md.DIGEST_DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    _md.DIGEST_DATA_FILE.write_text(text, encoding="utf-8")
    _dep.log.info("群成员动态提示词已更新（%d 字符）-> %s —— 下一轮刷新即生效",
                  len(text), _md.DIGEST_DATA_FILE.name)
    return {"ok": True, "custom": True, "text": text, "length": len(text)}

@router.post("/api/digest_prompt/sync")
def api_digest_prompt_sync(payload: dict = Body(default={}), _dep=Depends(_shared.deps)):

    import memory.member_digest as _md
    text = _dep._s(payload.get("text"))
    if not text.strip():
        raise HTTPException(400, "同步的内容不能为空（先把要认可的版本放进编辑器）")
    try:
        _md.reset_factory_prompt(text)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _dep.log.info("群成员动态提示词已设为新出厂基线（%d 字符）—— 旧自定义文件已清", len(text))
    return {"ok": True, "custom": False, "text": text, "length": len(text)}

@router.put("/api/memory_criteria")
def api_memory_criteria_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    """保存自定义（data/memory_criteria.txt）；清空保存 = 删文件回落出厂基线。保存**立刻生效**。"""
    if "text" not in payload:
        raise HTTPException(400, "缺少 text 字段")
    import memory.learn as _learn
    text = _dep._s(payload.get("text")).rstrip("\r\n")
    if not text.strip():
        import prompts.prompt_files as _pf
        _pf.clear_custom(_learn._CRITERIA_DATA)
        _learn.set_memory_criteria("", src="empty")   # 先打空缓存（空=无效 -> 强制现读基线）
        back = _learn.memory_criteria()
        _learn.set_memory_criteria(back, src="baseline")
        _dep.log.info("该记标准已恢复出厂基线")
        return {"ok": True, "custom": False, "text": back, "length": len(back), "limit": _dep._MEMORY_CRITERIA_MAX}
    _learn._CRITERIA_DATA.parent.mkdir(parents=True, exist_ok=True)
    _learn._CRITERIA_DATA.write_text(text, encoding="utf-8")
    _learn.set_memory_criteria(text, src="file")   # 同进程立刻生效（不用等 TTL、不用重启）
    if len(text) > _dep._MEMORY_CRITERIA_MAX:
        _dep.log.warning("该记标准很长（%d 字符 > 建议 %d）—— 已保存，但会持续占 prompt 预算",
                    len(text), _dep._MEMORY_CRITERIA_MAX)
    else:
        _dep.log.info("该记标准已更新（%d 字符）—— brain 下次回复即生效", len(text))
    return {"ok": True, "custom": True, "text": text, "length": len(text), "limit": _dep._MEMORY_CRITERIA_MAX}

@router.post("/api/memory_criteria/sync")
def api_memory_criteria_sync(payload: dict = Body(default={}), _dep=Depends(_shared.deps)):
    """【同步到出厂】：当前内容写为新出厂基线（2026-10-06 用户设计，与群成员动态提示词同款）。"""
    import memory.learn as _learn
    text = _dep._s(payload.get("text"))
    if not text.strip():
        raise HTTPException(400, "同步的内容不能为空")
    try:
        _learn.reset_factory_criteria(text)
        _learn.set_memory_criteria(text, src="baseline")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:                                  # noqa: BLE001
        _dep.log.warning("同步出厂基线失败：%s", e)
        raise HTTPException(500, "同步失败：" + str(e))
    return {"ok": True, "custom": False, "text": text, "length": len(text), "limit": _dep._MEMORY_CRITERIA_MAX}
