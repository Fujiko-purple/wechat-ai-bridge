# -*- coding: utf-8 -*-
"""routers/stickers.py —— stickers 域（P4-A：模块级路由 + Depends 依赖包）

路由是**模块级函数**，依赖由 _dep=Depends(_shared.deps) 注入（**每个 app 一份**，见 routers/_shared.py）。
⚠️ deps() 的 request 参数必须有 : Request 注解，否则 FastAPI 当查询参数用（422）。
⚠️ 注入参数名用 _dep：正文里叫 d 的局部变量很常见，会撞名。
"""

import inspect
import json
import os
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from fastapi import File
from fastapi import Form
from fastapi import UploadFile
from fastapi.responses import FileResponse
from pathlib import Path
import hashlib
import re
from admin.routers import _shared

router = APIRouter()


@router.get("/api/stickers")
def api_stickers(tag: str = Query(""), enabled: str = Query(""), sort: str = Query("count"),
                 source: str = Query(""), _dep=Depends(_shared.deps)):

    items, note = _dep._load_stickers(_dep.cfg)
    folder = _dep._stickers_dir(_dep.cfg)

    # 不能用写死的「仅当前账号」。首次访问时 _stickers_dir 已触发一次性 bootstrap。
    scope = _dep._sticker_scope(_dep.cfg)
    all_rows = [_dep._sticker_row(it, folder) for it in items]

    # 分块统计（前端要显示「哪块多少张」，也给切换按钮上的数字用）
    blocks: dict = {}
    for r in all_rows:
        b = blocks.setdefault(r["source"], {"source": r["source"], "total": 0, "enabled": 0})
        b["total"] += 1
        if r["enabled"]:
            b["enabled"] += 1
    for _f, src, _sub in _dep.STICKER_BLOCKS:
        blocks.setdefault(src, {"source": src, "total": 0, "enabled": 0})

    # 小助手自设是否生效（stickers.py 的 prefer_whale；config 里没写就是默认 True）
    prefer_whale = True
    _pw = _dep._cfg_get(_dep.cfg, "stickers", "prefer_whale", default=None)
    if _pw is None:
        _pw = _dep._cfg_get(_dep.cfg, "bot", "prefer_whale", default=None)
    if _pw is not None:
        prefer_whale = bool(_pw)

    src_filter = (source or "").strip()
    rows0 = all_rows if src_filter in ("", "all") else [
        r for r in all_rows if r["source"] == src_filter]

    # 自定义标签：**按当前筛选**里出现过的算（统计要跟着筛选走）
    _custom: dict = {}
    for r in rows0:
        for t in r["tags"]:
            if t not in _dep.STICKER_TAGS:
                _custom[t] = _custom.get(t, 0) + 1
    custom_tags = [t for t, _ in sorted(_custom.items(), key=lambda kv: (-kv[1], kv[0]))]
    vocab = list(_dep.STICKER_TAGS) + custom_tags

    # 情绪统计按**发送次数**加权（用户关心"群里最常用的是什么情绪"，不是条目数）
    agg: dict = {}
    for r in rows0:
        for t in r["tags"]:
            a = agg.setdefault(t, {"tag": t, "count": 0, "stickers": 0, "sends": 0})
            a["stickers"] += 1
            a["sends"] += r["count"]
    top = sorted(agg.values(), key=lambda a: (-a["sends"], a["tag"]))

    rows = rows0
    tag_filter = (tag or "").strip()
    if tag_filter:
        rows = [r for r in rows if tag_filter in r["tags"]]
    if enabled in ("true", "1", "yes"):
        rows = [r for r in rows if r["enabled"]]
    elif enabled in ("false", "0", "no"):
        rows = [r for r in rows if not r["enabled"]]
    if sort == "md5":
        rows.sort(key=lambda r: r["md5"])
    elif sort == "tags":
        # 按情绪排（第一个标签）。自设那批没有被发过（count 全是 0），
        # 「按次数排」对它是空转 —— 所以给一个对自设有意义的排序。
        rows.sort(key=lambda r: ((r["tags"][0] if r["tags"] else "zzz"), r["md5"]))
    else:
        rows.sort(key=lambda r: (-r["count"], r["md5"]))
    # 这批的「被发次数」有没有意义（自设 = 从来没发过 -> 全 0）
    counts_meaningful = any(r["count"] > 0 for r in rows)

    return {
        "items": rows,
        "count": len(rows),
        # ⚠️ 这几个统计**按当前筛选（source）算** —— 用户切到「自设」时，

        "total": len(rows0),
        "grand_total": len(all_rows),
        "enabled_count": sum(1 for r in rows0 if r["enabled"]),
        "with_image": sum(1 for r in rows0 if r["has_image"]),
        "counts_meaningful": counts_meaningful,
        "blocks": [blocks[src] for _f, src, _sub in _dep.STICKER_BLOCKS],
        "source": src_filter,
        "prefer_whale": prefer_whale,
        "active_block": "whale" if prefer_whale else "group",
        "files": {src: str(folder / fname) for fname, src, _sub in _dep.STICKER_BLOCKS},
        "tag_filter": tag_filter,
        "enabled_filter": enabled,
        "sort": sort,
        "account_id": scope.get("account_id") or "",
        "scope": scope,
        # 词表 = 内置（固定顺序，当"推荐词"）+ 索引里实际出现过的**自定义**标签（按出现次数排）
        # 这样用户在网页上加的自定义标签，刷新/筛选/点选面板里都还在。
        "vocabulary": vocab,
        "builtin_tags": list(_dep.STICKER_TAGS),
        "custom_tags": custom_tags,
        "tags": top,                      # 带 sends/stickers，前端画 TOP3 用
        "note": note,
        "index_file": str(folder / "index.json"),
    }

@router.put("/api/stickers/{md5}")
def api_sticker_update(md5: str, payload: dict = Body(...), _dep=Depends(_shared.deps)):
    """改 tags / desc / enabled。**只动这几个键**，其余字段（比如 url）原样保留。"""
    items, note = _dep._load_stickers(_dep.cfg)
    for it in items:
        if _dep._s(it.get("md5")) != md5:
            continue
        if "tags" in payload:
            raw_tags = payload["tags"]
            if isinstance(raw_tags, str):
                raw_tags = re.split(r"[,，]", raw_tags)
            if not isinstance(raw_tags, list):
                raise HTTPException(400, "tags 要么是数组，要么是逗号分隔的字符串")
            picked = []
            for t in raw_tags:
                t = _dep._s(t).strip()
                if t and t not in picked:
                    picked.append(t[:12])
            it["tags"] = picked[:6]
        if "desc" in payload:
            it["desc"] = _dep._s(payload["desc"]).strip()[:300]
        if "enabled" in payload:
            it["enabled"] = bool(payload["enabled"])
        _shared.save_stickers(_dep.cfg, items)
        return {"ok": True, "item": _dep._sticker_row(it, _dep._stickers_dir(_dep.cfg))}
    raise HTTPException(404, "没有这个表情：" + md5)

@router.get("/api/stickers/{md5}/image")
def api_sticker_image(md5: str, _dep=Depends(_shared.deps)):
    """返回表情图片（content-type 按扩展名给）。路径做了防穿越校验。"""
    items, note = _dep._load_stickers(_dep.cfg)
    root = _dep._stickers_dir(_dep.cfg).resolve()
    for it in items:
        if _dep._s(it.get("md5")) != md5:
            continue
        fname = _dep._sticker_file_ok(it.get("file"))
        if not fname:
            raise HTTPException(400, "索引里的 file 字段不合法（只允许纯文件名）")
        # ⚠️ 自设的图在 stickers/whale/ 子目录 —— 用该条自己的 base
        base = Path(it.get("_base") or root).resolve()
        path = (base / fname).resolve()
        if base != path.parent or (root not in path.parents and root != path.parent):
            raise HTTPException(400, "路径越界")
        if not path.is_file():
            raise HTTPException(404, "图片文件不在盘上：" + fname)
        return FileResponse(str(path),
                            media_type=_dep.STICKER_IMAGE_EXT.get(path.suffix.lower(),
                                                              "application/octet-stream"),
                            headers={"Cache-Control": "public, max-age=3600"})
    raise HTTPException(404, "没有这个表情：" + md5)

@router.post("/api/stickers/bootstrap")
def api_stickers_bootstrap(_dep=Depends(_shared.deps)):
    """创建/确认**本号空表情库**（2026-10-17 语义调整后不再复制共享库）。

    正常情况下首次访问 /api/stickers 就自动建好空库了；这个接口给：
      · 建空库失败（磁盘/权限）-> 修好后手动重试；
      · 老页面/旧调用想显式确认本号库存在（幂等：已有 manifest -> already=true）。
    需要共享库内容请调用 POST /api/stickers/import-shared（用户点按钮）。
    """
    from accounts import sticker_library
    scope = _dep._sticker_scope(_dep.cfg)
    acct = _dep._s(scope.get("account_id"))
    if not acct:
        raise HTTPException(400, "没有账号上下文，无法初始化本号表情库")
    if _dep._s(scope.get("source")) == "external":
        raise HTTPException(400, "当前使用自定义表情目录（web.stickers_dir），不操作本号私有库")
    result = sticker_library.bootstrap(acct, base_dir=_dep.BASE_DIR)
    if not result.get("ok"):
        raise HTTPException(500, "初始化本号空表情库失败：" + _dep._s(result.get("error") or "未知错误"))
    _dep._invalidate_stickers(_dep.cfg)
    _dep._reload_active_stickers(_dep.cfg)
    new_scope = _dep._sticker_scope(_dep.cfg)
    _dep.log.warning("本号空表情库已确认：%s -> %s（0 个文件，already=%s）",
                     acct, result.get("path"), bool(result.get("already")))
    return {"ok": True, "already": bool(result.get("already")),
            "bootstrap": result, "scope": new_scope,
            "note": "本号表情库是空库（0 张）；需要共享库内容请点「从共享库导入」"}


@router.post("/api/stickers/import-shared")
def api_stickers_import_shared(_dep=Depends(_shared.deps)):
    """把共享表情库**显式**复制进本号（用户点「从共享库导入」才执行）。

    幂等：已存在的文件跳过；manifest 按 md5 合并，不覆盖本号已有条目；
    不会写旧项目（只读来源）；同一个号的操作有账号级文件锁。
    成功后 scope.imported_files 显示本次导入的图片数。
    """
    from accounts import sticker_library
    scope = _dep._sticker_scope(_dep.cfg)
    acct = _dep._s(scope.get("account_id"))
    if not acct:
        raise HTTPException(400, "没有账号上下文，无法导入共享表情库")
    if _dep._s(scope.get("source")) == "external":
        raise HTTPException(400, "当前使用自定义表情目录（web.stickers_dir），不导入本号私有库")
    result = sticker_library.import_shared(acct, base_dir=_dep.BASE_DIR)
    if not result.get("ok"):
        msg = _dep._s(result.get("error") or "未知错误")
        # 没有可导入内容 / 账号非法 = 请求问题；复制失败 = 服务端问题
        code = 400 if ("没有可导入" in msg or "不合法" in msg or "自导入" in msg) else 500
        raise HTTPException(code, "从共享库导入失败：" + msg)
    _dep._invalidate_stickers(_dep.cfg)
    _dep._reload_active_stickers(_dep.cfg)
    new_scope = _dep._sticker_scope(_dep.cfg)
    _dep.log.warning("表情库已从共享库导入到本号：%s <- %s（图片 %d 张 / 新增索引 %d 条 / 跳过 %d）",
                     acct, result.get("source"), result.get("imported_files", 0),
                     result.get("entries_added", 0), result.get("skipped", 0))
    return {"ok": True, "already": bool(result.get("already")),
            "imported": result.get("imported_files", 0),
            "imported_files": result.get("imported_files", 0),
            "imported_entries": result.get("entries_added", 0),
            "skipped": result.get("skipped", 0),
            "source": result.get("source", ""),
            "path": result.get("path", ""),
            "scope": new_scope}


@router.post("/api/stickers/reset")
def api_stickers_reset(payload: dict | None = Body(default=None),
                       _dep=Depends(_shared.deps)):
    """危险操作：把**本号私有表情库**清空为空库（保留目录、写回空 manifest）。

    必须二次确认：JSON body {"confirm": "RESET"}；缺省/写错 -> 400。
    只动 data root 下 accounts/<id>/stickers；绝不删共享库 / 旧按号目录 / 目录本身。
    """
    confirm = _dep._s(payload.get("confirm")) if isinstance(payload, dict) else ""
    if confirm != "RESET":
        raise HTTPException(400, '清空本号表情库需要二次确认：JSON body 传 {"confirm": "RESET"}')
    from accounts import sticker_library
    scope = _dep._sticker_scope(_dep.cfg)
    acct = _dep._s(scope.get("account_id"))
    if not acct:
        raise HTTPException(400, "没有账号上下文，无法清空本号表情库")
    if _dep._s(scope.get("source")) == "external":
        raise HTTPException(400, "当前使用自定义表情目录（web.stickers_dir），拒绝清空")
    result = sticker_library.reset(acct, base_dir=_dep.BASE_DIR)
    if not result.get("ok"):
        raise HTTPException(500, "清空本号表情库失败：" + _dep._s(result.get("error") or "未知错误"))
    _dep._invalidate_stickers(_dep.cfg)
    _dep._reload_active_stickers(_dep.cfg)
    new_scope = _dep._sticker_scope(_dep.cfg)
    _dep.log.warning("本号表情库已清空重建为空库：%s（移除 %d 项；共享库/旧项目未动）",
                     acct, result.get("removed", 0))
    return {"ok": True, "removed": result.get("removed", 0),
            "path": result.get("path", ""), "scope": new_scope,
            "note": "本号表情库已清空（目录保留，空 manifest）；共享库与旧项目没有改动"}


@router.post("/api/stickers/bulk")
def api_stickers_bulk(payload: dict = Body(...), _dep=Depends(_shared.deps)):

    action = _dep._s(payload.get("action")).strip()
    if action not in ("enable-all", "disable-all"):
        raise HTTPException(400, "action 只能是 enable-all / disable-all")
    source = _dep._s(payload.get("source")).strip()
    if source not in ("", "whale", "group"):
        raise HTTPException(400, "source 只能是 whale / group（或不传 = 全部）")
    want = (action == "enable-all")
    items, note = _dep._load_stickers(_dep.cfg)
    if source:
        items = [it for it in items if _dep._s(it.get("source")).strip() == source]
    if not items:
        return {"ok": True, "changed": 0, "total": 0, "enabled": want, "note": note}
    changed = 0
    for it in items:
        if bool(it.get("enabled", True)) != want:
            changed += 1
        it["enabled"] = want
    _shared.save_stickers(_dep.cfg, items)
    _dep.log.warning("表情库批量%s%s：%d 条（改了 %d 条）",
                "启用" if want else "停用",
                ("（仅 %s 块）" % source) if source else "",
                len(items), changed)
    return {"ok": True, "changed": changed, "total": len(items), "enabled": want,
            "source": source or "all"}

@router.delete("/api/stickers/{md5}")
def api_sticker_delete(md5: str, _dep=Depends(_shared.deps)):
    """删除表情：图片**移到 stickers/_deleted/**（不真删，误删能捞回来），并从索引里移除。

    与"服务商软删"一个思路：先能恢复，再谈彻底。
    """
    items, note = _dep._load_stickers(_dep.cfg)
    folder = _dep._stickers_dir(_dep.cfg)
    for i, it in enumerate(items):
        if _dep._s(it.get("md5")) != md5:
            continue
        fname = _dep._sticker_file_ok(it.get("file"))
        moved = ""
        # 🔴 task-140A：**图片不都在 stickers/ 根目录**（自设那批在 stickers/whale/）。
        #    以前只找根目录 -> 删自设条目时永远报「原本就没有文件」-> **图片留在原地没被移走**
        #    （13:33:42 的日志就是这么暴露的：「图片移到 _deleted/（原本就没有文件）」）。
        #    现在按「条目自己的 _base -> 各块的图片子目录 -> 根目录」依次找。
        src = None
        if fname:
            _cands = []
            _b = _dep._s(it.get("_base"))
            if _b:
                _cands.append(Path(_b) / fname)
            for _f2, _src2, _sub2 in _dep.STICKER_BLOCKS:
                _cands.append((folder / _sub2 / fname) if _sub2 else (folder / fname))
            _cands.append(folder / fname)
            src = next((c for c in _cands if c.is_file()), None)
        if src is not None:
            trash = folder / _dep.STICKER_TRASH
            trash.mkdir(parents=True, exist_ok=True)
            dst = trash / fname
            if dst.exists():
                dst = trash / (Path(fname).stem + "-" + md5[:6] + Path(fname).suffix)
            try:
                os.replace(str(src), str(dst))
                moved = dst.name
            except OSError as e:
                raise HTTPException(500, "移动图片到 _deleted 失败：" + str(e))
        items.pop(i)
        _shared.save_stickers(_dep.cfg, items)
        _dep.log.warning("表情已删除：%s（图片移到 %s/%s）", md5, _dep.STICKER_TRASH, moved or "（原本就没有文件）")
        return {"ok": True, "md5": md5, "moved_to": (_dep.STICKER_TRASH + "/" + moved) if moved else "",
                "remaining": len(items),
                "note": "图片已移到 stickers/" + _dep.STICKER_TRASH + "/，没有真删 —— 要恢复就手工移回它原来那一块"
                        "（自设 -> stickers/whale/，群友 -> stickers/）并把它加回对应那份 json"}
    raise HTTPException(404, "没有这个表情：" + md5)

@router.post("/api/stickers/import")
async def api_stickers_import(files: list[UploadFile] = File(...),
                              source: str = Form("whale"), _dep=Depends(_shared.deps)):

    src = _dep._s(source).lower()
    if src not in ("whale", "group"):
        src = "whale"                      # 不认识的取值 -> 按用户意图（能发的那块）
    folder = _dep._stickers_dir(_dep.cfg)
    folder.mkdir(parents=True, exist_ok=True)
    # 图片目录跟着 STICKER_BLOCKS 走（别写死）：whale 有子目录、group 在根目录
    _sub = next((s for _f, _name, s in _dep.STICKER_BLOCKS if _name == src), "")
    target = (folder / _sub) if _sub else folder
    target.mkdir(parents=True, exist_ok=True)
    items, _note = _dep._load_stickers(_dep.cfg)
    have = {_dep._s(it.get("md5")) for it in items}
    added, skipped, failed = [], [], []
    for uf in (files or []):
        name = _dep._s(getattr(uf, "filename", "")) or "未命名"
        ext = Path(name).suffix.lower()
        if ext not in _dep.STICKER_IMAGE_EXT:
            failed.append({"name": name, "why": "只支持 jpg / png / gif / webp"})
            continue
        try:
            data = await uf.read()
        except Exception as e:  # noqa: BLE001
            failed.append({"name": name, "why": "读取失败：" + str(e)})
            continue
        if not data:
            failed.append({"name": name, "why": "空文件"})
            continue
        if len(data) > _dep.STICKER_MAX_BYTES:
            failed.append({"name": name, "why": "超过 %d MB" % (_dep.STICKER_MAX_BYTES // 1048576)})
            continue
        digest = hashlib.md5(data).hexdigest()
        fname = digest + ext
        if digest in have or (target / fname).exists() or (folder / fname).exists():
            skipped.append({"name": name, "md5": digest, "why": "库里已经有这张了（内容相同）"})
            continue
        try:
            (target / fname).write_bytes(data)
        except OSError as e:
            failed.append({"name": name, "why": "写文件失败：" + str(e)})
            continue
        have.add(digest)
        # 🔴 task-140：按 source 决定进哪一块；字段形状对齐各自那份 json

        if src == "whale":
            items.append({"md5": digest, "file": fname, "name": Path(name).stem,
                          "bytes": len(data), "tags": [], "site_tags": [], "desc": "",
                          "enabled": True, "source": "whale", "_base": str(target)})
        else:
            items.append({"md5": digest, "file": fname, "count": 0, "tags": [], "desc": "",
                          "enabled": True, "source": "group", "_base": str(target)})
        added.append({"md5": digest, "file": fname, "name": name})
    if added:
        _shared.save_stickers(_dep.cfg, items)
    _dep.log.info("导入表情：新增 %d，跳过 %d，失败 %d", len(added), len(skipped), len(failed))
    return {"ok": True, "added": len(added), "skipped": len(skipped), "failed": len(failed),
            "items": added, "skipped_items": skipped, "failed_items": failed,
            # 不写死机器人名字：块名由前端按当前账号显示（S.botName + 「自设」）
            "note": ("已导入到「自设」（机器人会用它发）" if src == "whale"
                     else "已导入到「群友表情」（只收藏，机器人不会发）"),
            "source": src}
