# -*- coding: utf-8 -*-
"""routers/prompts.py —— prompts 域（P4-A：模块级路由 + Depends 依赖包）

路由是**模块级函数**，依赖由 _dep=Depends(_shared.deps) 注入（**每个 app 一份**，见 routers/_shared.py）。
⚠️ deps() 的 request 参数必须有 : Request 注解，否则 FastAPI 当查询参数用（422）。
⚠️ 注入参数名用 _dep：正文里叫 d 的局部变量很常见，会撞名。
"""

import inspect
import json
import os
import threading
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from pathlib import Path
import re
from admin.routers import _shared
from memory.summary_window import summary_window
from retrieval.window import retrieval_window

router = APIRouter()

#: 「最近一次压缩」的进程内缓存：key=(群, (最新日期, 该文件字节数)) -> 响应。
#: 文件一追加（size 变）就失效，所以不会回旧数据；切群/反复刷新时 0 IO。
_SUM_LATEST_CACHE: dict = {}


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 2026-10-24（用户：上下文每次点都要等几秒）：request_id 反查不再每个请求都
# 从头 json.loads 整个 70MB 的当天文件。每个日文件维护一份「rid -> [(行号, 字节偏移)]」
# 索引；文件只追加，所以下次只读新增的尾部（size 变小则重建）。
_REQ_INDEX: dict = {}
_REQ_INDEX_LOCK = threading.Lock()


def _prompt_index(day: str, p: Path) -> dict:
    try:
        st = p.stat()
    except OSError:
        return {"size": 0, "offset": 0, "line_no": 0, "map": {}}
    with _REQ_INDEX_LOCK:
        ent = _REQ_INDEX.get(day)
        if ent and int(ent.get("size") or 0) == int(st.st_size):
            return ent
        if not ent or int(st.st_size) < int(ent.get("offset") or 0):
            ent = {"size": 0, "offset": 0, "line_no": 0, "map": {}}
        try:
            with open(p, "rb") as fh:
                fh.seek(int(ent.get("offset") or 0))
                while True:
                    pos = fh.tell()
                    raw = fh.readline()
                    if not raw:
                        break
                    if not raw.endswith(b"\n"):      # 正在追加的半行：先不索引，下次再读
                        break
                    ent["offset"] = fh.tell()
                    ent["line_no"] = int(ent.get("line_no") or 0) + 1
                    try:
                        rec = json.loads(raw.decode("utf-8"))
                    except Exception:                  # noqa: BLE001
                        continue
                    if not isinstance(rec, dict):
                        continue
                    rid = str(rec.get("request_id") or "").strip()
                    if rid:
                        ent.setdefault("map", {}).setdefault(rid, []).append(
                            (int(ent["line_no"]), int(pos)))
            ent["size"] = int(st.st_size)
            _REQ_INDEX[day] = ent
        except OSError:
            return {"size": 0, "offset": 0, "line_no": 0, "map": {}}
    return ent


def _records_for_rid(day: str, p: Path, rid: str) -> list:
    """按索引只读命中行（通常 1~5 行），不再扫全文件。"""
    idx = _prompt_index(day, p)
    hits = (idx.get("map") or {}).get(rid) or []
    if not hits:
        return []
    out = []
    try:
        with open(p, "rb") as fh:
            for line_no, pos in hits:
                fh.seek(int(pos))
                raw = fh.readline()
                try:
                    rec = json.loads(raw.decode("utf-8"))
                except Exception:                      # noqa: BLE001
                    continue
                if isinstance(rec, dict) and str(rec.get("request_id") or "") == rid:
                    rec["line"] = int(line_no)
                    rec["date"] = day
                    rec["msgs_count"] = len(rec.get("msgs") or [])
                    out.append(rec)
    except OSError:
        pass
    return out

def _prompts_dir(_dep) -> Path:
    ai = (_dep.cfg or {}).get("ai") if isinstance(_dep.cfg, dict) else {}
    custom = str((ai or {}).get("prompt_log_dir") or "").strip()
    from legacy_paths import DATA_DIR
    return Path(custom) if custom else (DATA_DIR / "prompts")

def _safe_prompt_file(_dep, date: str) -> Path:
    d = _dep._s(date).strip()
    if not _DATE_RE.match(d):
        raise HTTPException(status_code=400, detail="date 必须是 YYYY-MM-DD")
    root = _prompts_dir(_dep).resolve()
    p = (root / (d + ".jsonl")).resolve()
    if p.parent != root:                     # 双保险：拼出来必须还在这层目录里
        raise HTTPException(status_code=400, detail="路径不合法")
    return p

def _latest_prompt_date(_dep) -> str:
    d = _prompts_dir(_dep)
    if d.exists():
        days = sorted(p.stem for p in d.glob("*.jsonl") if _DATE_RE.match(p.stem))
        if days:
            return days[-1]
    return time.strftime("%Y-%m-%d")

@router.get("/api/prompts/dates")
def api_prompts_dates(_dep=Depends(_shared.deps)):

    d = _prompts_dir(_dep)
    items = []
    if d.exists():
        for p in sorted(d.glob("*.jsonl"), reverse=True):
            if not _DATE_RE.match(p.stem):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            items.append({"date": p.stem, "bytes": st.st_size,
                          "mtime": int(st.st_mtime)})
    today = time.strftime("%Y-%m-%d")
    dates = [x["date"] for x in items]
    return {"items": items, "dir": str(d), "available": True,
            "latest": dates[0] if dates else "",
            "today": today, "has_today": today in dates}

@router.get("/api/prompts/summary_latest")
def api_prompts_summary_latest(group: str = Query(""), _dep=Depends(_shared.deps)):
    """这个群**最近一次压缩**：一次扫完，直接返回整条 summary 记录（含日期）。

    2026-12-06（用户：「切换的慢 需要等待加载」「切换快了…信息都丢失掉」）：
    前端原来是 `/dates` + 逐日 `/api/prompts?kind=summary` + `/detail` 三段（最多 14 次请求），
    切一次群要等好几秒，切快了还会互相覆盖。这里在服务端从最新一天往回扫，
    找到这个群最后一条 kind=summary 就停，整条记录直接带回去（1 次请求）。
    """
    gid = _dep._s(group).strip()
    root = _prompts_dir(_dep)
    if not root.exists():
        return {"ok": True, "available": True, "date": "", "item": None}
    days = sorted((p.stem for p in root.glob("*.jsonl") if _DATE_RE.match(p.stem)), reverse=True)
    # 进程内缓存：同一个群只要「最新那天的文件」没变，就直接回上次的结果（切来切去 0 等待）。
    # key 里带 (最新日期, 文件大小) —— 文件一追加就失效，不会返回旧数据。
    try:
        _newest = root / (days[0] + ".jsonl") if days else None
        _sig = (days[0], _newest.stat().st_size) if _newest and _newest.exists() else ("", 0)
    except OSError:
        _sig = ("", 0)
    _ck = (gid, _sig)
    if _ck in _SUM_LATEST_CACHE:
        return _SUM_LATEST_CACHE[_ck]
    for day in days[:21]:
        found = None
        try:
            with open(root / (day + ".jsonl"), encoding="utf-8") as fh:
                for i, raw in enumerate(fh, 1):
                    raw = raw.strip()
                    if not raw or "summary" not in raw:      # 便宜预筛：绝大多数行不是摘要
                        continue
                    try:
                        rec = json.loads(raw)
                    except Exception:                     # noqa: BLE001
                        continue
                    if not isinstance(rec, dict) or _dep._s(rec.get("kind")) != "summary":
                        continue
                    if gid and _dep._s(rec.get("group")) != gid:
                        continue
                    rec["line"] = i
                    rec["date"] = day
                    rec["msgs_count"] = len(rec.get("msgs") or [])
                    found = rec          # 同一天多条 -> 取最后一条（最新）
        except OSError:
            continue
        if found:
            _res = {"ok": True, "available": True, "date": day, "item": found}
            _SUM_LATEST_CACHE[_ck] = _res
            return _res
    _res = {"ok": True, "available": True, "date": "", "item": None}
    _SUM_LATEST_CACHE[_ck] = _res
    return _res


@router.get("/api/prompts")
def api_prompts(date: str = Query(""), group: str = Query(""), kind: str = Query(""),
                limit: int = Query(200), offset: int = Query(0),
                order: str = Query("desc"), _dep=Depends(_shared.deps)):

    day = _dep._s(date).strip() or _latest_prompt_date(_dep)
    p = _safe_prompt_file(_dep, day)
    lim = max(1, min(1000, int(limit or 200)))
    off = max(0, int(offset or 0))
    if not p.exists():
        return {"items": [], "count": 0, "total": 0, "date": day, "available": True,
                "note": "这一天还没有记录"}
    items, matched = [], 0
    rows: list = []                 # task-141：先全收（保持文件顺序 = 早 -> 晚），最后按 order 排
    by_kind: dict = {}
    plan_by_rid: dict = {}          # 🔴 2026-10-06：request_id -> 同轮检索规划用的模型（卡片徽章用）
    try:
        with open(p, encoding="utf-8") as fh:
            for i, raw in enumerate(fh, 1):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                except Exception:                        # noqa: BLE001
                    continue
                if not isinstance(rec, dict):
                    continue
                if group and _dep._s(rec.get("group")) != group:
                    continue
                # 🔴 task-118③：按类型统计**全量**（不受类型筛选影响）——
                #    网页默认只看 reply，但要能告诉用户"另外还有 N 条摘要"（摘要不能藏没了）。
                by_kind[_dep._s(rec.get("kind")) or "(无)"] =                         by_kind.get(_dep._s(rec.get("kind")) or "(无)", 0) + 1
                # 🔴 2026-10-06（用户：卡片上「后面还可以跟着一个规划器+模型」）：
                #    同一轮的检索规划排在主回复**前面**（先规划后回答，文件顺序即此序），
                #    单遍扫描先记下每个 request_id 用的规划模型，reply 行就能带上它。
                if _dep._s(rec.get("kind")) == "kbplan" and rec.get("request_id"):
                    plan_by_rid.setdefault(_dep._s(rec.get("request_id")), _dep._s(rec.get("model")))
                if kind and _dep._s(rec.get("kind")) != kind:
                    continue
                matched += 1
                msgs = rec.get("msgs") or []
                rows.append({
                    "line": i, "request_id": _dep._s(rec.get("request_id")),
                    "ts": rec.get("ts") or 0,
                    "time": time.strftime("%m-%d %H:%M:%S",
                                          time.localtime(float(rec.get("ts") or 0))),
                    "group": _dep._s(rec.get("group")), "speaker": _dep._s(rec.get("speaker")),
                    "kind": _dep._s(rec.get("kind")), "provider": _dep._s(rec.get("provider")),
                    "model": _dep._s(rec.get("model")), "ok": bool(rec.get("ok", True)),
                    "chars": int(rec.get("chars") or 0),
                    "elapsed": rec.get("elapsed"), "msgs_count": len(msgs),
                    "tools": rec.get("tools") or [],
                    # 🔴 2026-10-05（用户：列表里「用了工具」和「没用」区分不出来）：
                    #    `tools` 是**这次请求带了多少个工具可用**（每次都是那 4 个，等于没信息）✗；
                    #    这里算**真的调用了没有** = msgs 里 role=='tool' 的条数（= 工具步数）。
                    #    在线算（不落盘）-> **老记录也标得上**。
                    #    2026-10-31：方案 A 的 R2 工具执行结果以 system 证据注入 R3，
                    #    没有 role=tool 消息；再补 tool_events，否则列表会误显示「无工具」。
                    "tool_steps": (sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "tool")
                                   or len(rec.get("tool_events") or [])),

                    "window": rec.get("window"),                   # 🔴 2026-10-07：真水位（28~48 循环），前端显示「水位 N/48」
                    # 🔴 2026-10-06：同轮检索规划的模型（卡片第二个徽章；老记录/没规划 = 空）
                    "plan_model": plan_by_rid.get(_dep._s(rec.get("request_id")), ""),
                    "usage": rec.get("usage"),
                    "reply_head": _dep._s(rec.get("reply"))[:80],
                    "error_head": _dep._s(rec.get("error"))[:120],
                })
    except OSError as e:
        return {"items": [], "count": 0, "total": 0, "date": day, "available": False,
                "note": f"读不了记录文件：{e}"}
    # task-141：新的在前（默认）；asc 时保持"早 -> 晚"的老行为
    if _dep._s(order).lower() != "asc":
        rows.reverse()
    items = rows[off:off + lim]
    groups = sorted({_dep._s(x.get("group")) for x in items if x.get("group")})

    _scope = _dep._group_scope(_dep.cfg)
    if _scope.get("scoped"):
        _allowed = set(_scope.get("ids") or [])
        groups = [g for g in groups if g in _allowed]
    kinds = sorted({_dep._s(x.get("kind")) for x in items if x.get("kind")})
    import prompts.prompt_log as _pl  # 🔴 记录丢弃数：网页要标「已丢 N 条」
    _dropped = int((_pl.stats() or {}).get("dropped") or 0)   # （队列满丢最旧 -> 那几轮上下文查不到，不许静默）
    # 🔴 2026-10-06（用户：显示 33/48 才知道还有多久触发压缩）：把**压缩水位**带给前端
    import json as _json
    _bh = (_dep.cfg or {}).get("behavior") or {}
    trig = int(_bh.get("summary_trigger_messages") or 48)
    keep = int(_bh.get("summary_keep_messages") or 28)
    try:
        _raw = _dep._call(_dep._fn("kv_get"), "summary_window", "")
        _d = _json.loads(_raw) if isinstance(_raw, str) and _raw.strip() else None
        if isinstance(_d, dict):
            trig = int(_d.get("trigger") or trig)
            keep = int(_d.get("keep") or keep)
    except Exception:                                        # noqa: BLE001
        pass
    return {"items": items, "count": len(items), "total": matched, "date": day,
            "available": True, "dir": str(_prompts_dir(_dep)), "groups": groups, "kinds": kinds,
            "dropped": _dropped, "window": {"trigger": trig, "keep": keep},
            "group_filter": _dep._s(group), "kind_filter": _dep._s(kind), "by_kind": by_kind,
            "all_count": sum(by_kind.values()),
            "limit": lim, "offset": off, "order": ("asc" if _dep._s(order).lower() == "asc" else "desc")}

@router.get("/api/summary_window")
def api_summary_window_get(_dep=Depends(_shared.deps)):
    """压缩水位（满多少条触发 / 压缩后保留多少）：kv['summary_window'] > behavior 配置。

    2026-10-25：不再在这里维护第三份解析；统一走 memory.summary_window.summary_window。
    """
    _bh = (_dep.cfg or {}).get("behavior") or {}

    class _KVStore:
        def kv_get(self, key, default=""):
            return _dep._call(_dep._fn("kv_get"), key, default)

    trig, keep = summary_window(_bh, _KVStore())
    return {"trigger": trig, "keep": keep}

@router.put("/api/summary_window")
def api_summary_window_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    """改压缩水位（网页「压缩水位」）：写 kv，机器人每轮现读 —— 下一轮对话即按新水位跑。"""
    import json as _json
    try:
        trig = int(payload.get("trigger") or 0)
        keep = int(payload.get("keep") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "trigger / keep 必须是数字")
    if not (10 <= trig <= 500):
        raise HTTPException(400, "触发条数要在 10~500 之间")
    if not (2 <= keep <= trig - 2):
        raise HTTPException(400, "保留条数要在 2 ~ 触发条数-2 之间（必须留出增长的空隙）")
    _dep._call(_dep._fn("kv_set"), "summary_window",
               _json.dumps({"trigger": trig, "keep": keep}))
    _dep.log.info("压缩水位已更新：满 %d 条触发压缩、保留 %d 条（机器人每轮现读，下一轮生效）",
                  trig, keep)
    return {"ok": True, "trigger": trig, "keep": keep}


@router.get("/api/img_window")
def api_img_window_get(_dep=Depends(_shared.deps)):
    """图片跟随窗口（秒）：kv["img_window"] > behavior.image_asker_window_seconds > 180。

    2026-12-06（用户：「这个图片跟随最新消息的时间可不可以我自己在前端调？」）——
    与压缩水位 / 检索窗口同一套口径：网页改、kv 存、机器人**每轮现读**（下一轮生效，不用重启）。
    0 = 关闭「自动带提问人的图」（只剩当前消息就是图 / 明确引用图）。
    """
    from chat.img_window import (img_window_seconds, img_max_count, DEFAULT_SECONDS, MAX_SECONDS,
                                 DEFAULT_KEEP, MAX_KEEP)
    _bh = (_dep.cfg or {}).get("behavior") or {}
    _img = (_dep.cfg or {}).get("img") or {}

    class _KVStore:
        def kv_get(self, key, default=""):
            return _dep._call(_dep._fn("kv_get"), key, default)

    sec = img_window_seconds(_bh, _KVStore())
    try:
        cfg_sec = float(_bh.get("image_asker_window_seconds", DEFAULT_SECONDS) or DEFAULT_SECONDS)
    except (TypeError, ValueError):
        cfg_sec = DEFAULT_SECONDS
    # 2026-12-06（用户：「少了个跟随图片的最大数量自定义」）：张数与时间窗一起返回，同一个 kv 键。
    cnt = img_max_count(_img, _KVStore())
    try:
        cfg_cnt = int(_img.get("keep", DEFAULT_KEEP) or DEFAULT_KEEP)
    except (TypeError, ValueError):
        cfg_cnt = DEFAULT_KEEP
    return {"asker_seconds": sec, "config_seconds": cfg_sec,
            "default_seconds": DEFAULT_SECONDS, "max_seconds": MAX_SECONDS,
            "max_count": cnt, "config_max_count": cfg_cnt,
            "default_max_count": DEFAULT_KEEP, "max_max_count": MAX_KEEP}


@router.put("/api/img_window")
def api_img_window_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    """改图片跟随窗口（网页「设置 -> 图片」）：写 kv，机器人每轮现读 —— 下一轮即按新窗口判断。

    ⚠️ 0 有确切含义（关闭自动带图），所以**不能**像压缩水位那样顺手用 int(x or 默认)；
       这里先判 None、再判范围，0 要原样接受。
    """
    import json as _json
    from chat.img_window import MAX_SECONDS, MAX_KEEP, MIN_KEEP
    has_sec = "asker_seconds" in payload
    has_cnt = "max_count" in payload
    if not has_sec and not has_cnt:
        raise HTTPException(400, "至少要给 asker_seconds（秒）或 max_count（张）其中一个")
    # ⚠️ 两个设置共用一个 kv 键（img_window），所以只能**合并写**：
    #    谁都不能把另一个冲掉（改了张数，时间窗还得在）。
    cur = {}
    try:
        _raw = _dep._call(_dep._fn("kv_get"), "img_window", "")
        _d = _json.loads(_raw) if isinstance(_raw, str) and _raw.strip() else None
        if isinstance(_d, dict):
            cur = dict(_d)
    except Exception:                                        # noqa: BLE001 - 脏 kv 当空的
        cur = {}
    if has_sec:
        raw = payload.get("asker_seconds", None)
        try:
            sec = float(raw)
        except (TypeError, ValueError):
            raise HTTPException(400, "asker_seconds 必须是数字（秒）")
        if sec < 0 or sec > MAX_SECONDS:
            raise HTTPException(400, "asker_seconds 要在 0 ~ %d 秒之间" % int(MAX_SECONDS))
        cur["asker_seconds"] = sec
    if has_cnt:
        raw = payload.get("max_count", None)
        try:
            cnt = int(raw)
        except (TypeError, ValueError):
            raise HTTPException(400, "max_count 必须是整数（张）")
        if cnt < MIN_KEEP or cnt > MAX_KEEP:
            raise HTTPException(400, "max_count 要在 %d ~ %d 张之间" % (MIN_KEEP, MAX_KEEP))
        cur["max_count"] = cnt
    _dep._call(_dep._fn("kv_set"), "img_window", _json.dumps(cur))
    _dep.log.info("图片跟随设置已更新：%.0f 秒 / 最多 %d 张（0=关闭；机器人每轮现读，下一轮生效）",
                  float(cur.get("asker_seconds", 0) or 0), int(cur.get("max_count", 0) or 0))
    return {"ok": True, "asker_seconds": cur.get("asker_seconds", 0.0),
            "max_count": cur.get("max_count", 0)}

@router.get("/api/retrieval_window")
def api_retrieval_window_get(_dep=Depends(_shared.deps)):
    """群聊背景条数 / 相关命中条数：kv['retrieval_window'] > retrieval 配置 > 40 / 12。"""
    _ret = (_dep.cfg or {}).get("retrieval") or {}

    class _KVStore:
        def kv_get(self, key, default=""):
            return _dep._call(_dep._fn("kv_get"), key, default)

    recent_n, hit_n = retrieval_window(_ret, _KVStore())
    return {"recent_n": recent_n, "hit_n": hit_n}


@router.put("/api/retrieval_window")
def api_retrieval_window_put(payload: dict = Body(...), _dep=Depends(_shared.deps)):
    """改检索窗口（网页「群聊背景条数」）：写 kv，机器人每轮现读 -> 下一轮生效。"""
    import json as _json
    try:
        recent_n = int(payload.get("recent_n") or 0)
        hit_n = int(payload.get("hit_n") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "recent_n / hit_n 必须是数字")
    if not (5 <= recent_n <= 500):
        raise HTTPException(400, "群聊背景条数要在 5~500 之间")
    if not (1 <= hit_n <= 100):
        raise HTTPException(400, "相关命中条数要在 1~100 之间")
    _dep._call(_dep._fn("kv_set"), "retrieval_window",
               _json.dumps({"recent_n": recent_n, "hit_n": hit_n}))
    _dep.log.info("检索窗口已更新：群聊背景 %d 条 / 相关命中 %d 条（每轮现读，下一轮生效）",
                  recent_n, hit_n)
    return {"ok": True, "recent_n": recent_n, "hit_n": hit_n}

@router.get("/api/prompts/request")
def api_prompts_request(request_id: str = Query(...), date: str = Query(""), _dep=Depends(_shared.deps)):
    """一轮请求的**所有**调用（task-112）：主回复 + 工具循环第二轮 + 每次重试/换家。

    网页从【最近消息】点机器人那条回复进来 —— 看它当时到底基于什么回答。
    ⚠️ request_id 只允许字母数字下划线横线（<=64 位）—— 防注入/穿越；date 不传就扫所有天。
    """
    rid = _dep._s(request_id).strip()
    if not re.match(r"^[A-Za-z0-9_\-]{1,64}$", rid):
        raise HTTPException(status_code=400, detail="request_id 格式不合法")
    day_arg = _dep._s(date).strip()
    if day_arg and not _DATE_RE.match(day_arg):
        raise HTTPException(status_code=400, detail="date 必须是 YYYY-MM-DD")
    d = _prompts_dir(_dep)
    if day_arg:
        days = [day_arg]
    elif d.exists():
        days = sorted((p.stem for p in d.glob("*.jsonl") if _DATE_RE.match(p.stem)),
                      reverse=True)
    else:
        days = []
    out = []
    for day in days:
        p = _safe_prompt_file(_dep, day)
        if not p.exists():
            continue
        try:
            out.extend(_records_for_rid(day, p, rid))
        except OSError:
            continue
    out.sort(key=lambda r: (float(r.get("ts") or 0), int(r.get("line") or 0)))
    # 反向（轻量版）：这个 id 对应的那条群消息 —— 有就显示，没有就算了（老数据没有）
    msg = None
    try:
        fn = getattr(_dep.store, "message_by_request_id", None)
        groups = []
        # 2026-10-17：反向查消息也只用当前账号的群（不再直接摸 cfg["bot"]["groups"]）
        for g in (_dep._bot_groups(_dep.cfg) or []):
            gid_ = _dep._s((g or {}).get("id"))
            if gid_:
                groups.append(gid_)
        if not groups:
            g0 = _dep._bot_group_id()
            groups = [g0] if g0 else []
        if callable(fn):
            for gid_ in groups:
                msg = _dep._call(fn, gid_, rid)
                if msg:
                    msg["group_id"] = gid_
                    break
    except HTTPException:
        msg = None
    _ai_cfg = (_dep.cfg or {}).get("ai") if isinstance(_dep.cfg, dict) else {}
    _ai_cfg = _ai_cfg if isinstance(_ai_cfg, dict) else {}
    return {"items": out, "count": len(out), "request_id": rid, "available": True,
            "message": msg, "dates": days[:7],
            "memory_worker": _dep._s(_ai_cfg.get("memory_worker") or "auto"),
            "kinds": sorted({_dep._s(r.get("kind")) for r in out if r.get("kind")})}

@router.get("/api/prompts/detail")
def api_prompts_detail(date: str = Query(...), line: int = Query(...), _dep=Depends(_shared.deps)):
    """某一天的**第 line 行**完整记录（含完整 msgs）。line 只允许数字（FastAPI 会挡非数字）。"""
    day = _dep._s(date).strip()
    p = _safe_prompt_file(_dep, day)
    ln = int(line)
    if ln < 1:
        raise HTTPException(status_code=400, detail="line 必须 >= 1")
    if not p.exists():
        raise HTTPException(status_code=404, detail="这一天没有记录")
    try:
        with open(p, encoding="utf-8") as fh:
            for i, raw in enumerate(fh, 1):
                if i != ln:
                    continue
                raw = raw.strip()
                if not raw:
                    break
                rec = json.loads(raw)
                if isinstance(rec, dict):
                    rec["line"] = i
                    rec["date"] = day
                    rec["msgs_count"] = len(rec.get("msgs") or [])
                    return rec
                break
    except (OSError, ValueError) as e:
        raise HTTPException(status_code=500, detail=f"读记录失败：{e}")
    raise HTTPException(status_code=404, detail="这一行不存在（可能是翻页后文件被清理了）")
