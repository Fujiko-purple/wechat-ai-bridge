# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextvars import ContextVar

log = logging.getLogger("catchup")

CURSOR_PREFIX = "weflow:cursor:"
GAP_PREFIX = "weflow:cursor_gap:"

# 缺省值（config.yaml 的 catchup 段可覆盖；配置缺失时行为也要确定）
DEFAULT_PAGE = 100          # 每次往回翻多少条
DEFAULT_MAX = 500           # 一次补拉最多扫多少条（够不到游标就报 gap/unreached）
DEFAULT_WINDOW = 120.0      # 补拉里「最近 N 分钟内被 @」才真回（秒）
#: 补答「未回复的 @/引用」的年龄上限（秒）；超过就只记不回。0 = 不限（旧行为）。
AT_MAX_AGE_DEFAULT = 900.0

#: 补拉这一趟（以及它调用的 handle）为 True。
#: ⭐ 用 **contextvar**：按 asyncio 任务隔离 —— 别的任务（SSE / 轮询 / 冷却补回）照样是 False，
#:    不会被误当成补拉；而 handle() 是在补拉那个任务里 await 的，一定看得到。
_REPLAY: ContextVar[bool] = ContextVar("catchup_replay", default=False)

#: 有未消除缺口的群 / 当前 store / 当前配置都收进 CatchupSession（依赖表 #20，见下方）。
#: 模块级不再保留 _FROZEN/_STORE/_CFG —— 一份状态只有一个所有者，避免"两套读者"。


# ------------------------------------------------------------ 小工具
def _lbl(st) -> str:
    return str(getattr(st, "label", "") or getattr(st, "gid", "") or "?")


def _lid(msg) -> int:
    try:
        return int((msg or {}).get("localId") or 0)
    except (TypeError, ValueError):
        return 0


def _fmt(ts) -> str:
    """Unix 秒 -> 人可读（日志里要能一眼看出缺口有多大）。"""
    try:
        return time.strftime("%m-%d %H:%M:%S", time.localtime(int(ts))) if int(ts) else "?"
    except (TypeError, ValueError, OSError):
        return "?"


def cursor_key(gid: str, account_id: str = "") -> str:

    acct = str(account_id or "").strip()
    gid = str(gid or "")
    return CURSOR_PREFIX + ((acct + ":") if acct else "") + gid


def gap_key(gid: str, account_id: str = "") -> str:
    """缺口记录 kv 键（与 cursor_key 同一套账号命名空间规则）。"""
    acct = str(account_id or "").strip()
    gid = str(gid or "")
    return GAP_PREFIX + ((acct + ":") if acct else "") + gid


_NO_STORE_WARNED = {"done": False}


def _warn_no_store() -> None:
    """会话没有 store 时游标写不进去（静默失败最坑）—— 每个进程只喊一次。"""
    if _NO_STORE_WARNED["done"]:
        return
    _NO_STORE_WARNED["done"] = True
    log.warning("⚠️ 停机游标推不动：当前补拉会话没有 store —— 重启会回放整段运行期，去查 "
                "_bind_catchup_session() / session_for() 传进来的 store")


def _kv_get(store, key: str) -> str:
    if store is None:
        return ""
    try:
        return str(store.kv_get(key) or "")
    except Exception as e:                                       # noqa: BLE001
        log.warning("读 kv 失败（%s）：%s", key, e)
        return ""


def _kv_write(store, key: str, obj: dict) -> bool:
    if store is None:
        return False
    try:
        store.kv_set(key, json.dumps(obj, ensure_ascii=False))
        return True
    except Exception as e:                                       # noqa: BLE001
        log.warning("写 kv 失败（%s）：%s", key, e)
        return False


def _read_cursor_kv(store, key: str, gid: str) -> dict | None:
    """按**已算好的键**读停机游标（没有 / 读坏了 -> None = 按首次运行处理）。"""
    raw = _kv_get(store, key)
    if not raw:
        return None
    try:
        rec = json.loads(raw)
        lid = int((rec or {}).get("lid") or 0)
    except Exception:                                            # noqa: BLE001
        log.warning("[%s] 停机游标读不出来（当没有，按首次运行走）：%r", gid, raw[:80])
        return None
    if not isinstance(rec, dict) or lid <= 0:
        return None
    return rec


def _read_gap_kv(store, key: str, gid: str) -> dict | None:
    raw = _kv_get(store, key)
    if not raw:
        return None
    try:
        rec = json.loads(raw)
    except Exception:                                            # noqa: BLE001
        log.warning("[%s] 缺口记录读不出来：%r", gid, raw[:80])
        return None
    return rec if isinstance(rec, dict) else None


class CatchupSession:


    def __init__(self, store=None, cfg=None, *, account_id: str = "", logger=None):
        self.store = store
        self.cfg = cfg if isinstance(cfg, dict) else {}
        self.account_id = str(account_id or "").strip()
        self.log = logger or log
        self.frozen = set()
        self.cursors = {}          # gid -> rec（本进程最近读/写的快照，排障用）

    @property
    def namespace(self) -> str:
        return self.account_id

    def cursor_key(self, gid: str) -> str:
        return cursor_key(gid, self.account_id)

    def gap_key(self, gid: str) -> str:
        return gap_key(gid, self.account_id)

    def read_cursor(self, gid: str) -> dict | None:
        rec = _read_cursor_kv(self.store, self.cursor_key(gid), gid)
        if rec is not None:
            self.cursors[str(gid)] = rec
        return rec

    def read_gap(self, gid: str) -> dict | None:
        return _read_gap_kv(self.store, self.gap_key(gid), gid)

    def bind(self) -> "CatchupSession":
        """成为模块当前会话（note()/hold()/run() 都走它）。返回 self。"""
        set_active_session(self)
        return self

    def note(self, st, lid, msg: dict | None = None) -> None:
        """把游标推进到「实际拉到的这条」并落盘（只许往前）。"""
        try:
            lid = int(lid or 0)
        except (TypeError, ValueError):
            return
        if lid <= 0:
            return
        if lid > int(getattr(st, "last_id", 0) or 0):
            st.last_id = lid
        raw = msg or {}
        rec = {"lid": lid, "ts": int(raw.get("ts") or 0),
               "uid": str(raw.get("uid") or ""), "at": int(time.time())}
        st._cursor_rec = rec
        gid = str(getattr(st, "gid", "") or "")
        if gid:
            self.cursors[gid] = dict(rec)
        self._persist(st)

    def _persist(self, st) -> None:
        rec = getattr(st, "_cursor_rec", None)
        if self.store is None or not rec:
            return
        gid = str(getattr(st, "gid", "") or "")
        if not gid:
            return
        if gid in self.frozen:
            return
        self.cursors[gid] = dict(rec)
        _kv_write(self.store, self.cursor_key(gid), rec)

    def describe(self) -> dict:
        return {
            "account_id": self.account_id,
            "namespace": self.namespace,
            "has_store": self.store is not None,
            "frozen": sorted(str(g) for g in self.frozen),
            "cursors": len(self.cursors),
            "cursor_keys": sorted(self.cursors)[:16],
        }


#: 没有账号时的默认会话（模块级旧语义：键不带命名空间、冻结集合进程级）。
_DEFAULT_SESSION = CatchupSession(None, {})
#: 当前生效的会话：默认启动 = _DEFAULT_SESSION；账号启动/热切后 = 对应账号的会话。
_ACTIVE_SESSION = _DEFAULT_SESSION


def set_active_session(session) -> CatchupSession:
    """切换当前补拉会话（None -> 默认会话）。**只换引用，不写盘**。"""
    global _ACTIVE_SESSION
    _ACTIVE_SESSION = session if session is not None else _DEFAULT_SESSION
    return _ACTIVE_SESSION


def active_session() -> CatchupSession:
    return _ACTIVE_SESSION


def session_for(store=None, cfg=None, *, account_id: str = "", logger=None) -> CatchupSession:
    """按账号造一个会话（不激活；调用方决定何时 bind）。"""
    return CatchupSession(store, cfg, account_id=account_id, logger=logger)


def read_cursor(store, gid: str, *, session=None) -> dict | None:
    """读停机游标（默认读**当前会话**的账号命名空间）。"""
    sess = session or _ACTIVE_SESSION
    return sess.read_cursor(gid)


def read_gap(store, gid: str, *, session=None) -> dict | None:
    """读"这里缺了一段"的记录（默认读**当前会话**的账号命名空间）。"""
    sess = session or _ACTIVE_SESSION
    return sess.read_gap(gid)


def replaying() -> bool:
    """这一趟是不是「停机补拉」。handle() 用它给"启动前的旧消息"放行。

    ⚠️ 只放行**补拉这一趟**：正常轮询里，比启动早 _START_GRACE 的消息仍然一律跳过
       （task-99 的契约 —— 否则重启后会把窗口里的旧消息当新的回一遍）。
    """
    return bool(_REPLAY.get())


def reply_done_key(gid: str, uid: str) -> str:
    """这条**已经把回复发进群了**的标记（跨重启可见）。
    2026-10-11：补拉重放没法区分「上一进程还没回」与「上一进程已经回过」——
    这个标记就是那个缺失的事实。只有**真发出去**才写它，所以「入库了但没回」照样补。"""
    return "reply_done:%s:%s" % (gid, uid)


def mark_replied(store, gid: str, uid: str) -> None:
    """回复**真的发进群之后**调用：写一个跨重启可见的标记。
    hold() 靠它区分「上一进程已经回过了」（拦）与「入了库但没发出去」（照样补）。"""
    try:
        if store is not None and uid:
            store.kv_set(reply_done_key(gid, uid), str(int(time.time())))
    except Exception:                                          # noqa: BLE001
        pass


def at_max_age(sess) -> float:
    """补答「未回复的 @/引用」的年龄上限（秒）。0/负数 = 不限；缺省 900。"""
    try:
        cfg = (getattr(sess, "cfg", None) or {}).get("catchup") or {}
        v = cfg.get("at_max_age_seconds", AT_MAX_AGE_DEFAULT)
        return max(0.0, float(AT_MAX_AGE_DEFAULT if v is None else v))
    except (TypeError, ValueError):
        return AT_MAX_AGE_DEFAULT


def hold(st, uid: str, ts, *, trigger: str = "") -> bool:
    """补拉期间这条**只记不回**吗？返回 True = 不回（消息已经入库/进上下文了）。

    ⚠️ 三条纪律：
      1. 不是补拉这一趟 -> 立刻返回 False（正常轮询零影响）；
      2. 拦下的先**钉死"已触发过"**：否则 1 秒后轮询把同一份再送来时，去重那一段会用
         "第二次带了触发信息"的补判**再回一遍** —— 那就是重启刷屏；
      3. 非 @ 的旧消息 > reply_within_seconds 只记不回；**@/引用**在 at_max_age_seconds
         （默认 15 分钟）以内补答一次，更旧的只记不回（不许把半小时前的话当新的回）。
    """
    if not _REPLAY.get():
        return False
    if uid:
        st.triggered[uid] = True
        if len(st.triggered) > 4000:                # 有界：补拉一次可能几百条
            for k in list(st.triggered)[:1500]:
                st.triggered.pop(k, None)
    sess = _ACTIVE_SESSION
    if uid and sess.store is not None and _kv_get(sess.store, reply_done_key(st.gid, uid)):
        return True                             # 上一进程已把回复发进群 -> 只记不回（防重复回复）
    if trigger:
        # 🔴 2026-11-24（用户）：**补答有年龄上限**。原因：19:32 那条 @ 因为全链失败只发了
        #    兜底话、没写 reply_done，重启补拉时被当成「没回过的 @」，33 分钟后当新消息答了一遍。
        #    现在：只有 at_max_age_seconds（默认 900 = 15 分钟）以内的才补答；更旧的只记不回。
        age = (time.time() - float(ts)) if ts else 0.0
        cap = at_max_age(sess)
        if cap <= 0 or age <= cap:
            log.info("[%s] 补回未回复的 %s 消息（%.0f 秒前%s）",
                     getattr(st, "gid", ""), trigger, age,
                     "" if cap <= 0 else "，上限 %.0f 秒" % cap)
            return False
        log.info("[%s] ⏳ 补拉：未回复的 %s 消息已过 %.1f 分钟（超过 %.0f 分钟上限）-> 只记不回：%s",
                 getattr(st, "gid", ""), trigger, age / 60.0, cap / 60.0, uid or "(无 uid)")
        return True
    win = float((sess.cfg.get("catchup") or {}).get("reply_within_seconds", DEFAULT_WINDOW) or 0)
    if ts and (time.time() - float(ts)) <= win:
        return False                                # 最近 N 分钟 -> 语境还在 -> 真回
    return True


def note(st, lid, msg: dict | None = None) -> None:

    _ACTIVE_SESSION.note(st, lid, msg)


def advance_from_raw(st, raw_msg: dict | None) -> bool:

    try:
        lid = int((raw_msg or {}).get("localId") or 0)
    except (TypeError, ValueError):
        return False
    if lid <= 0:
        return False
    if lid <= int(getattr(st, "last_id", 0) or 0):
        return False        # 没有新消息：轮询每 2 秒把最近 20 条重送一遍，别重复写库

    sess = _ACTIVE_SESSION
    if getattr(sess, "store", None) is None:
        _warn_no_store()
        return False
    try:
        note(st, lid, {"ts": int((raw_msg or {}).get("createTime") or 0)})
        return True
    except Exception as e:                                     # noqa: BLE001
        log.warning("推进停机游标失败（不影响消息处理）：%s", e)
        return False

def _persist(st) -> None:
    """把内存里那份游标写进 kv（有缺口没消除的群**不写** —— 游标冻结在缺口之前）。"""
    _ACTIVE_SESSION._persist(st)


# ------------------------------------------------------------ 启动补拉
async def run(store, wf, states, handle, cfg=None, *, session=None) -> dict:

    sess = session if session is not None else _ACTIVE_SESSION
    sess.store = store
    sess.cfg = cfg if isinstance(cfg, dict) else {}
    set_active_session(sess)
    rep = {"first_run": [], "ok": [], "gap": [], "unreached": [], "empty": [], "renumber": [],
           "replayed": 0, "skipped": 0, "errors": [], "account": sess.account_id}
    try:
        ccfg = sess.cfg.get("catchup") or {}
        if store is None:
            log.info("停机补拉：没有记忆库（store 关着）-> 没有游标可用，跳过")
            return rep
        if not ccfg.get("enabled", True):
            log.info("停机补拉：已关闭（catchup.enabled=false）")
            return rep
        mode = (sess.cfg.get("weflow") or {}).get("start_from_local_id", "latest")
        if str(mode) != "latest":
            log.info("停机补拉：weflow.start_from_local_id=%s（调试模式，从头处理）-> 不补拉", mode)
            return rep
        groups = list(states.values())
        if not groups:
            return rep
        # 先把「已知缺口」读进内存：这些群的游标是冻结的（note() 不许跨过它）
        sess.frozen.clear()
        for st in groups:
            rec = sess.read_gap(str(getattr(st, "gid", "") or ""))
            if rec and rec.get("kind", "") in ("hole", "unreached"):
                sess.frozen.add(str(st.gid))
        log.info("停机补拉：开始（%d 个群；有未消除缺口的 %d 个%s）", len(groups),
                 len(sess.frozen),
                 "；账号 %s" % sess.account_id if sess.account_id else "")
        results = await asyncio.gather(
            *(_one_group(st, wf, handle, ccfg, sess) for st in groups), return_exceptions=True)
        for st, r in zip(groups, results):
            if isinstance(r, Exception):
                rep["errors"].append("%s: %s" % (_lbl(st), r))
                log.warning("[%s] 停机补拉失败（不影响启动与运行）：%s", _lbl(st), r)
                continue
            rep["replayed"] += int(r.get("replayed") or 0)
            rep["skipped"] += int(r.get("skipped") or 0)
            rep[r.get("status") or "ok"].append(r)
        log.info("停机补拉：结束 —— 补回 %d 条（跳过已入库 %d 条）；缺口 %d 个 / 没翻完 %d 个%s",
                 rep["replayed"], rep["skipped"], len(rep["gap"]), len(rep["unreached"]),
                 ("；失败 %d 个群" % len(rep["errors"])) if rep["errors"] else "")
    except Exception as e:                                       # noqa: BLE001
        log.warning("停机补拉整体失败（不影响启动与运行）：%s", e, exc_info=True)
        rep["errors"].append(str(e))
    return rep


async def _one_group(st, wf, handle, ccfg, sess=None) -> dict:
    """一个群的补拉。返回 {status, replayed, skipped, ...}（status 见 run() 的 rep 键）。"""
    sess = sess or _ACTIVE_SESSION
    gid = str(getattr(st, "gid", "") or "")
    out = {"gid": gid, "label": _lbl(st), "status": "", "replayed": 0, "skipped": 0}
    cur = sess.read_cursor(gid)
    if cur is None:
        out["status"] = "first_run"
        out["seeded"] = await _seed_first_run(st, wf, sess)
        return out
    page = max(1, int(ccfg.get("page_size", DEFAULT_PAGE) or DEFAULT_PAGE))
    budget = max(1, int(ccfg.get("max_messages", DEFAULT_MAX) or DEFAULT_MAX))
    # ---- ① 从最新往回翻页，直到"够着游标"（= 中间这段是连续的）或翻页预算用尽 ----
    walk = await _walk_back(wf, gid, int(cur["lid"]), page, budget)
    fetched, pages, hit = walk["fetched"], walk["pages"], walk["hit"]
    has_more, top_lid = walk["has_more"], walk["top_lid"]
    newest, oldest = walk["newest"], walk["oldest"]
    # ---- ② 定状态：编号回退 / 够着了 / 缺一段 / 空的 ----
    if top_lid and top_lid < int(cur["lid"]):
        # 游标的编号比"现在能读到的最新"还大 -> WeFlow 的库被重建 / 换了账号（编号另起一套）
        out["status"] = "renumber"
        out["top_lid"] = top_lid
        log.warning("[%s] 🔴 停机补拉：游标 lid=%d 比 WeFlow 现在的最新 lid=%d 还新 —— "
                    "本地消息库可能被重建 / 换了账号（localId 另起一套）。本次**不重放**"
                    "（分不清哪些是新的），游标重设到 lid=%d；停机期间的消息**可能读不到了**"
                    "（如实报：不能假装完整）。", _lbl(st), int(cur["lid"]), top_lid, top_lid)
        _kv_write(sess.store, sess.cursor_key(gid),
                  {"lid": top_lid, "ts": 0, "uid": "", "at": int(time.time())})
        sess.frozen.discard(gid)
        _kv_write(sess.store, sess.gap_key(gid), {"kind": "renumber", "at": int(time.time()),
                                                  "old_lid": int(cur["lid"]), "new_lid": top_lid,
                                                  "old_ts": int(cur.get("ts") or 0)})
        return out
    gap_prev = sess.read_gap(gid)
    is_gap = bool(gap_prev and gap_prev.get("kind", "") in ("hole", "unreached"))
    floor = int(cur["lid"])
    if is_gap:
        floor = max(floor, int(gap_prev.get("newest_lid") or 0))   # 上次已经入库到这里了
    if hit:
        out["status"] = "ok"
        if is_gap:
            sess.frozen.discard(gid)
            _kv_write(sess.store, sess.gap_key(gid), {"kind": "resolved", "at": int(time.time()),
                                                      "was": gap_prev})
            log.info("[%s] 🟢 上次记的那个缺口**已经补上**（这次翻页够到了游标 lid=%d）"
                     "-> 缺口记录已清除，游标继续正常推进", _lbl(st), int(cur["lid"]))
    elif not fetched:
        out["status"] = "empty"
        log.info("[%s] 停机补拉：游标 lid=%d 之后**一条都没拉到**"
                 "（群里没人说话，或接口返回空）-> 不动游标", _lbl(st), int(cur["lid"]))
        return out
    else:
        # 🔴 够不到游标 -> 中间那段没读到：**如实记录 + 游标冻结（不往前跨）**。
        #    两种原因分开报（诊断方向完全不同，别让人往错的地方查）：
        #      · hole      服务端**没有更早的了** -> 那段是真没进库
        #                  （停机期间微信没登录 / WeFlow 的库被重建或截断）
        #      · unreached 翻页**预算用完**（服务端还有更多）-> 是「我们没翻到」，不是「没收到」
        kind = "hole" if not has_more else "unreached"
        times = int((gap_prev or {}).get("times") or 0) + 1
        out["status"] = "gap" if kind == "hole" else "unreached"
        out["from_lid"], out["to_lid"] = int(cur["lid"]), oldest
        sess.frozen.add(gid)                  # 两种都冻：没读过的范围不许被跨过去
        _kv_write(sess.store, sess.gap_key(gid), {
            "kind": kind, "at": int(time.time()), "times": times,
            "from_lid": int(cur["lid"]), "from_ts": int(cur.get("ts") or 0),
            "to_lid": oldest, "to_ts": _ts_of(fetched, oldest),
            "newest_lid": newest, "newest_ts": _ts_of(fetched, newest),
            "pages": pages, "budget": budget, "has_more": has_more})
        if kind == "hole":
            log.warning("[%s] 🔴 停机补拉发现缺口：往回翻了 %d 页 / %d 条，服务端**没有更早的了** —— "
                        "游标 lid=%d（%s）到能读到的最早一条 lid=%d（%s）之间**一整段没读到**。"
                        "常见原因：停机期间**微信没登录**（消息根本没进本地库）／"
                        "WeFlow 的库被重建或截断。已记进 kv（%s，第 %d 次），**游标停在 lid=%d 不往前跨**"
                        "（诚实 > 假装完整）；这段以后要是能读到了，再补一次就会 🟢 解除。",
                        _lbl(st), pages, len(fetched), int(cur["lid"]), _fmt(cur.get("ts")),
                        oldest, _fmt(_ts_of(fetched, oldest)), sess.gap_key(gid), times,
                        int(cur["lid"]))
        else:
            log.warning("[%s] 🔴 停机补拉**没翻完**：往回翻了 %d 页 / %d 条（服务端还有更多），"
                        "没够到游标 lid=%d（%s）—— 中间那段是**我们没翻到**（不是「没收到」）。"
                        "要把这段也补上：调大 catchup.max_messages（现在 %d）再来一次；"
                        "已记进 kv（%s，第 %d 次）。**游标同样冻在 lid=%d 不往前跨**"
                        "（否则这段以后就永远没人看了）。",
                        _lbl(st), pages, len(fetched), int(cur["lid"]), _fmt(cur.get("ts")),
                        budget, sess.gap_key(gid), times, int(cur["lid"]))

    if fetched:
        out["replayed"], out["skipped"] = await _replay(
            st, gid, handle, fetched, int(cur["lid"]), floor, newest)
    # ---- ④ 连续（没缺口）才把游标写到最后一条；缺口时 kv 里那份是冻着的 ----
    if out["status"] == "ok" and newest:
        rec = dict(getattr(st, "_cursor_rec", None) or {})
        if int(rec.get("lid") or 0) != newest:                  # 最后一条没走到 note()（被去重跳过）
            rec = {"lid": newest, "ts": _ts_of(fetched, newest)}
        rec = {"lid": newest, "ts": int(rec.get("ts") or _ts_of(fetched, newest)),
               "uid": str(rec.get("uid") or ""), "at": int(time.time())}
        _kv_write(sess.store, sess.cursor_key(gid), rec)
        sess.cursors[gid] = dict(rec)
    log.info("[%s] 停机补拉：游标 lid=%d（%s）-> 补回 %d 条 / 跳过已入库 %d 条%s",
             _lbl(st), int(cur["lid"]), _fmt(cur.get("ts")), out["replayed"], out["skipped"],
             "；游标 -> lid=%d" % newest if out["status"] == "ok" and newest else "")
    return out


async def _walk_back(wf, gid, cur_lid, page, budget) -> dict:
    """从最新往回翻页，翻到"够着游标"为止。返回 fetched（新 -> 旧）+ 停止原因相关的事实。

    ⚠️ 三个终止条件**必须分清**（别把"我们没翻到"和"服务端没有"混为一谈）：
      · hit=True                  走到游标了 -> 中间这段是连续的（覆盖完整）
      · has_more=False            服务端没有更早的了 -> 那段是真没进库（缺口）
      · 预算用完（fetched 到顶）   服务端还有更多 -> 是「我们没翻到」（unreached，不是缺口）
    """
    fetched: list = []
    seen_lids: set = set()
    offset, pages, hit, has_more, top_lid = 0, 0, False, True, 0
    while len(fetched) < budget:
        data = await wf.messages(gid, limit=page, offset=offset)
        msgs = list((data or {}).get("messages") or [])
        if not msgs:
            break
        pages += 1
        if not top_lid:
            top_lid = _lid(msgs[0])                 # 第一页第一条 = 现在能读到的最新
        before = len(fetched)
        for m in msgs:
            lid = _lid(m)
            if lid <= 0:
                continue                            # 没有 localId 的没法排序：跳过（别当成"够着了"）
            if lid <= cur_lid:
                hit = True                          # 走到游标了 -> 这一段连续
                break
            if lid not in seen_lids:                # offset 被服务端忽略时防重
                seen_lids.add(lid)
                fetched.append(m)
        offset += len(msgs)
        has_more = bool((data or {}).get("hasMore"))
        if hit or not has_more:
            break
        if len(fetched) == before:
            break                                   # 这一页没有新东西（服务端忽略 offset）-> 别死循环
    newest, oldest = 0, 0
    for m in fetched:
        lid = _lid(m)
        newest = max(newest, lid)
        oldest = lid if not oldest else min(oldest, lid)
    return {"fetched": fetched, "pages": pages, "hit": hit, "has_more": has_more,
            "top_lid": top_lid, "newest": newest, "oldest": oldest}


def _with_media_placeholder(m: dict) -> dict:
    """源库图片/表情的 content 为空 -> 补可读占位（否则补拉时整条被 Store 跳过）。"""
    if str((m or {}).get("content") or "").strip():
        return m
    try:
        lt = int((m or {}).get("localType") or 0)
    except (TypeError, ValueError):
        lt = 0
    text = "[图片]" if lt == 3 else ("[动画表情]" if lt == 47 else "")
    if not text:
        return m
    out = dict(m)
    out["content"] = text
    return out


async def _replay(st, gid, handle, fetched, cur_lid, floor, newest) -> tuple:

    replayed = skipped = 0
    st.last_id = min(int(getattr(st, "last_id", 0) or 0), int(cur_lid))
    token = _REPLAY.set(True)
    try:
        for i, m in enumerate(reversed(fetched)):       # 接口是"最新在前" -> 反过来旧 -> 新
            if _lid(m) <= floor:
                skipped += 1
                continue
            try:
                await handle(_with_media_placeholder(m), gid)
                replayed += 1
            except Exception as e:                      # noqa: BLE001
                log.warning("[%s] 补拉这一条失败（跳过，继续后面的）：%s", _lbl(st), e)
            if i % 20 == 19:
                await asyncio.sleep(0)                  # 让出事件循环（别卡住网页/SSE）
    finally:
        _REPLAY.reset(token)
        if newest > int(getattr(st, "last_id", 0) or 0):
            st.last_id = newest                         # 进程内游标推到最新（本进程不重扫）
    return replayed, skipped


def _ts_of(msgs: list, lid: int) -> int:
    for m in msgs:
        if _lid(m) == int(lid):
            try:
                return int(m.get("createTime") or 0)
            except (TypeError, ValueError):
                return 0
    return 0


async def _seed_first_run(st, wf, sess=None) -> bool:
    """首次运行（没有游标）：**不从历史补拉**（行为与改前一致），只把游标种在"最新一条"上。

    种了它，从**下一次**停机开始就能精确补拉；不种的话，只要"启动过但从没收到过消息"，
    就会出现"停机期间的消息永远补不回来"的洞。
    """
    sess = sess or _ACTIVE_SESSION
    try:
        data = await wf.messages(st.gid, limit=1)
        msgs = list((data or {}).get("messages") or [])
    except Exception as e:                                       # noqa: BLE001
        log.warning("[%s] 停机补拉：首次运行但读最新一条失败（不影响启动）：%s", _lbl(st), e)
        return False
    m = msgs[0] if msgs else None
    lid = _lid(m)
    if lid <= 0:
        log.info("[%s] 停机补拉：没有游标（首次运行）-> 按原行为从最新开始；"
                 "这个群现在读不到消息，暂时不种游标", _lbl(st))
        return False
    rec = {"lid": lid, "ts": int((m or {}).get("createTime") or 0), "uid": "",
           "at": int(time.time())}
    ok = _kv_write(sess.store, sess.cursor_key(st.gid), rec)
    if ok:
        sess.cursors[str(st.gid)] = dict(rec)
    log.info("[%s] 停机补拉：没有游标（首次运行）-> 按原行为从最新开始，"
             "顺手把游标种在 lid=%d（%s）（下次停机就能精确补拉了）",
             _lbl(st), lid, _fmt((m or {}).get("createTime")))
    return ok
