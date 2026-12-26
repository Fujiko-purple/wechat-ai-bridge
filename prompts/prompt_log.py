# -*- coding: utf-8 -*-
r"""prompt_log.py —— 记录**每次发给模型的完整上下文**（task-107 阶段 1）

用户要的：「每次 ai 发消息，都把系统发给 ai 的上下文记录下来，
这样我就知道它每次基于什么提示词和上下文回答，也方便后面的修改」。

════════ 为什么是 JSONL 文件而不是数据库 ════════
  · prompt 是**调试数据**，不是业务数据：一次约 8~12 KB × 每天约 100 次 = **1 MB/天**，
    一年 365 MB —— 库现在 297 MB，不能让它翻倍；
  · 文件**好删**（删旧文件不动库）、**好搜**（grep / jq 直接看）。

════════ 三条纪律 ════════
  1. **绝不拖慢回复**：主链路只调 record()，内部只是一次 queue.put_nowait（微秒级）；
     队列满了**丢最旧的**，宁可丢记录也不让回复等。
  2. **绝不抛异常**：写失败只 warning —— 记录是附属功能，不能把机器人带崩。
  3. **绝不上传**：prompt 含人设 + 知识库 + 群聊，**只写本地文件**。

════════ 文件布局 ════════
    data/prompts/YYYY-MM-DD.jsonl      每天一个文件，一行一条 JSON
    字段：ts / group / speaker / provider / model / kind / attempt / attempts /
          msgs（完整 messages）/ tools / chars / reply / usage / error / ok
          + full_context（本轮未截断完整原文；仅 R3 记录；网页「完整原文」tab）
          + task-153：kb_hits / kb_dropped / kb_dropped_ids（这一轮知识库**命中明细**，
            由 retrieve.render_kb 写进 KB_HITS 口子；开关 ai.prompt_log_kb_hits，见 kb_hits_enabled）

清理：> keep_days 天删；总大小 > max_mb 时删最旧的（**永远保留最新的那个文件**）。
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import queue
import random
import sys
import tempfile
import threading
import time
from pathlib import Path
from legacy_paths import DATA_DIR, CONFIG_PATH as _CONFIG_PATH

log = logging.getLogger("bot")

DEFAULT_DIR = DATA_DIR / "prompts"
DEFAULT_KEEP_DAYS = 7
DEFAULT_MAX_MB = 500
CONFIG_PATH = _CONFIG_PATH   # 只为读 ai.prompt_log_kb_hits
DEFAULT_KB_HITS = True        # 命中明细开关的**代码兜底**（config.yaml 没写这个键时）
QUEUE_MAX = 2000          # 队列上限；满了丢最旧（绝不阻塞主链路）
BATCH_MAX = 200           # 后台线程序一次最多攒多少条再落盘

_cfg = {"enabled": False, "dir": DEFAULT_DIR, "keep_days": DEFAULT_KEEP_DAYS,
        "max_mb": DEFAULT_MAX_MB, "kb_hits": None}     # kb_hits: None = 还没配 -> 读 config.yaml
_q: "queue.Queue[dict]" = queue.Queue(maxsize=QUEUE_MAX)
_thread: threading.Thread | None = None
_lock = threading.Lock()
_dropped = 0              # 因为队列满被丢掉的条数（记在日志里，方便发现"记录不完整"）
_prod_warned = False      # 是否已提示过"正在写生产目录"（task-118）
_written = 0
_cleaned = False          # 每个进程只自动清理一次


# ---------------------------------------------------------------- 配置
def configure(*, enabled: bool | None = None, directory: str = "",
              keep_days=None, max_mb=None, auto_cleanup: bool = True,
              kb_hits: bool | None = None) -> dict:
    """设置记录开关与清理参数（幂等，可反复调）。返回当前配置。

    · enabled=False -> record() **直接返回**（连队列都不入，零开销）
    · auto_cleanup=True -> 后台线程里清理一次（不阻塞调用方）
    """
    global _cleaned
    with _lock:
        if enabled is not None:
            _cfg["enabled"] = bool(enabled)
        # ⚠️ 目录解析（task-107 踩过）：prompt_log 是**全局单例**，测试里建 Brain 会走
        #    Brain.__init__ -> configure()；只要没显式给目录就会指到生产的 data/prompts ——

        #    （用户就分不清哪条是真的了）。所以：**测试进程 + 指着生产目录 -> 换临时目录**。
        env_dir = str(os.environ.get("WXBOT_PROMPT_LOG_DIR") or "").strip()
        want = env_dir or str(directory or "").strip()
        if want:
            _cfg["dir"] = Path(want)
        elif _same_path(_cfg.get("dir"), DEFAULT_DIR) and _is_test_run():
            _tmp = Path(tempfile.mkdtemp(prefix="promptlog_test_"))
            _cfg["dir"] = _tmp
            log.warning(f"⚠️ 检测到测试进程：prompt 记录改写到临时目录 {_tmp}"
                        f"（绝不写生产 {DEFAULT_DIR}）")
        if keep_days is not None:
            try:
                _cfg["keep_days"] = max(0, int(keep_days))
            except (TypeError, ValueError):
                _cfg["keep_days"] = DEFAULT_KEEP_DAYS
        if max_mb is not None:
            try:
                _cfg["max_mb"] = max(0, int(max_mb))
            except (TypeError, ValueError):
                _cfg["max_mb"] = DEFAULT_MAX_MB
        # task-153：命中明细开关（**不传就保持原样** —— 别在这里回落 config，见 kb_hits_enabled）
        if kb_hits is not None:
            _cfg["kb_hits"] = bool(kb_hits)
        snapshot = dict(_cfg)
        do_clean = bool(auto_cleanup) and not _cleaned
        _cleaned = True
    if do_clean:
        # ⚠️ 后台线程清理：启动路径上不能做磁盘扫描（几十毫秒也不行）
        threading.Thread(target=_safe_cleanup, name="prompt-log-clean", daemon=True).start()
    return snapshot


def production_dir() -> Path:
    """生产目录（data/prompts）—— 测试里拿它做"行数没变"的守卫。"""
    return DEFAULT_DIR


def _is_test_run() -> bool:

    # ⚠️ 只看 pytest：**不能**看 unittest —— 它在测试进程里会被各种库顺手 import 进来，
    #    而生产进程也可能被间接 import（那样机器人会把记录写到临时目录，功能静默失效）。
    if "pytest" in sys.modules:
        return True
    argv0 = str((sys.argv or [""])[0] or "").replace("\\", "/")
    name = argv0.rsplit("/", 1)[-1].lower()
    if name.startswith(("test_", "check_", "dbg", "debug", "probe_", "tmp", "try_")):
        return True
    low = argv0.lower()
    return any(x in low for x in ("/tests/", "/tmp/", "/temp/", "data/tmp"))


def _same_path(a, b) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except Exception:                                        # noqa: BLE001
        return str(a) == str(b)


def stats() -> dict:
    """给测试/排查用：写了多少条、丢了多少条。"""
    return {"enabled": bool(_cfg["enabled"]), "dir": str(_cfg["dir"]),
            "written": _written, "dropped": _dropped, "queue": _q.qsize()}


# ---------------------------------------------------------------- 知识库命中明细（task-153）
#  retrieve.render_kb() 每渲染一次知识库，就把**元数据**写进这个口子（id/分类/标题/字数/截断/排名），
#  record() 顺手带上 —— 以前知识库是替换进人设的 {knowledge}，日志里根本看不出这一轮注入了哪几条。
#  ⚠️ 只记元数据：**不存正文**（前端点进去现拉）、**不进 prompt**（不占 token）。
KB_HITS: contextvars.ContextVar[dict | None] = contextvars.ContextVar("prompt_kb_hits", default=None)

# kb_plan（2026-10-04）：AI 检索规划的结果口子 —— kb_plan.plan_query 写、record() 顺手带上。
# 网页「① 用户问的」的「AI 检索」行（改写后的检索语句 + 硬命中 + 规划器原始返回截 200 字）按它渲染。
KB_PLAN: contextvars.ContextVar[dict | None] = contextvars.ContextVar("prompt_kb_plan", default=None)

# 🔴 2026-10-19（用户要求）：**照旧注入**的画像/动态口子 —— brain.load_knowledge 写、record() 带上。
#   背景：人物画像 / 群成员动态**不依赖检索**（每轮按说话人/被提到的人注入），
#   以前弹窗②只写一句「照旧注入，见①」，用户看不到注入了谁、内容是什么，更没法发现"画像写错了"。
#   现在带上条目元数据 + 正文（id/分类/标题/字数/text），前端可展开预览，也能跳知识库去改。
#   ⚠️ 只记**画像/动态**这两类（知识库命中另有 KB_HITS）；每条正文在 brain 侧截到 3000 字。
KB_INJECT: contextvars.ContextVar[dict | None] = contextvars.ContextVar("prompt_kb_inject", default=None)

#   [{name, ms, ok, error, args, args_chars, result_chars, text}, ...] —— 由工具执行层写入；text 有界。
TOOL_EVENTS: contextvars.ContextVar[list | None] = contextvars.ContextVar("prompt_tool_events", default=None)


def set_tool_events(events) -> None:
    """记录本轮工具执行耗时/结果（只给下一次 record 用；不抛）。"""
    try:
        TOOL_EVENTS.set(list(events or []))
    except Exception:  # noqa: BLE001
        pass

_kb_hits_cfg: bool | None = None      # config.yaml 读到的值（读一次就缓存：改配置要重启）


def _read_kb_hits_cfg() -> bool:
    """从 config.yaml 读 ai.prompt_log_kb_hits（**读一次就缓存**；读不到/坏了用代码兜底）。"""
    global _kb_hits_cfg
    if _kb_hits_cfg is None:
        try:
            import yaml
            cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
            _kb_hits_cfg = bool((cfg.get("ai") or {}).get("prompt_log_kb_hits", DEFAULT_KB_HITS))
        except Exception as e:                                # noqa: BLE001
            log.warning(f"读 config.yaml 的 prompt_log_kb_hits 失败（按默认 {DEFAULT_KB_HITS}）：{e}")
            _kb_hits_cfg = DEFAULT_KB_HITS
    return _kb_hits_cfg


def kb_hits_enabled() -> bool:
    """要不要给记录附上知识库命中明细（优先级：configure(kb_hits=) > config.yaml > 兜底 True）。

    ⚠️ **启动时读一次**（和 kb_embed 一致）—— 改 config.yaml 要重启机器人才生效。
    """
    if _cfg.get("kb_hits") is not None:
        return bool(_cfg["kb_hits"])
    return _read_kb_hits_cfg()


# ---------------------------------------------------------------- request_id（task-112）
#  一次**用户请求**（群里某个人问了它一句）产生的所有调用共用一个 id：
#    主回复 + 工具循环第二轮 + 每次重试换家 —— 这样网页上"点那条回复"就能精确看到
#    "它当时基于什么回答"，不用靠时间猜（并发时时间会连错）。
#
#  ⚠️ 为什么用 **contextvar** 而不是给 _chat 加参数：_chat 有 6 处调用点
#     （主回复/工具轮/摘要×2/summarize/probe），逐个加参数迟早漏一个；contextvar 在入口
#     set 一次，下游 _chat / record 自动带上，而且**天然按 asyncio 任务隔离** ——
#     两个群同时说话也不会串。
_rid: contextvars.ContextVar[str] = contextvars.ContextVar("prompt_request_id", default="")
#: 2026-10-31：本轮上下文**未截断副本**，只给网页“完整原文”查看；不进模型。
_full_context: contextvars.ContextVar[str] = contextvars.ContextVar("prompt_full_context", default="")


def new_request_id(prefix: str = "r") -> str:
    """生成一个短 id：r + 毫秒(36进制) + 4 位随机 —— 够唯一、肉眼可读、好贴 URL。"""
    return "%s%s-%04x" % (prefix, format(int(time.time() * 1000), "x"),
                          random.randint(0, 0xFFFF))


def current_request_id() -> str:
    return _rid.get()


def set_full_context(text) -> None:
    """记录本轮上下文全文（只给 UI 查看，模型仍用原 budget 文本）。"""
    try:
        _full_context.set(str(text or ""))
    except Exception:                                    # noqa: BLE001
        pass


def current_full_context() -> str:
    return _full_context.get()


# ---------------------------------------------------------------- 本轮累计（运行日志的「本轮汇总」）
#  2026-12-06（用户：「像上下文里面就有详细的记录 运行日志这里我认为也是需要有的」）：
#    上下文弹窗能按 request_id 把这一轮的每次调用汇总出来；运行日志那一行也想显示
#    「3 次调用 / 入 60,441 tok / 出 6,916 tok / 46.6s」。
#  ⭐ 这里只做**进程内累计**（contextvar，天然按 asyncio 任务隔离，两群同时说话不会串）：
#     record() 每调一次 +1，顺手累加 usage/elapsed —— 不读库、不加字段、不改任何记录内容。
#  ⚠️ 取数要在「摘要 / 记忆」这些后置调用**之前**（turn_finish 开头就快照），否则总耗时会把
#     它们也算进「这一轮回复」里。
_usage_acc: contextvars.ContextVar = contextvars.ContextVar("pl_usage_acc", default=None)


def _reset_usage() -> None:
    _usage_acc.set({"calls": 0, "in": 0, "out": 0, "sec": 0.0})


def _acc_usage(fields: dict) -> None:
    """把一次调用的 usage/elapsed 累进本轮（**关着记录也照常累**；绝不抛）。"""
    acc = _usage_acc.get()
    if acc is None:
        return
    try:
        acc["calls"] += 1
        u = fields.get("usage") or {}
        acc["in"] += int(u.get("prompt") or 0)
        acc["out"] += int(u.get("completion") or 0)
        acc["sec"] += float(fields.get("elapsed") or 0.0)
    except Exception:                                        # noqa: BLE001 - 脏数据只影响汇总数字
        pass


def current_usage() -> dict:
    """本轮（当前 request_id 作用域内）累计：{calls, in, out, sec}；没开轮次就空 dict。"""
    acc = _usage_acc.get()
    return dict(acc) if acc else {}


def set_request_id(rid: str) -> str:
    """把当前（asyncio 任务内）的 request_id 设成 rid；返回设之前的值。"""
    KB_HITS.set(None)      # 🔴 task-153：新的一轮 -> 上一轮的命中明细作废（防串到没检索的那轮）
    KB_PLAN.set(None)      # kb_plan 同理：新的一轮不带上一轮的检索规划（2026-10-04）
    KB_INJECT.set(None)    # 🔴 2026-10-19：画像/动态注入明细同理
    TOOL_EVENTS.set(None)  # 2026-10-20：新一轮 -> 上一轮的工具事件作废
    _full_context.set("")  # 新的一轮先清空，避免串到没检索的轮次
    _reset_usage()         # 本轮汇总也从零开始
    _prev = _rid.get()
    _rid.set(str(rid or ""))
    return _prev


# 🔴 2026-10-07（用户要看「离压缩还有多远」）：**真水位** = 群状态里的历史条数
#   （28~48 循环的那个数；prompt 的 msgs 数恒 ≈ keep+系统段，不是水位）。
#   bot 入口 set 一次，记录时顺手带上 —— 弹窗/列表显示「水位 41/48」。
_window = contextvars.ContextVar("pl_window", default=None)


def set_window(n) -> None:
    try:
        _window.set(int(n) if n is not None else None)
    except Exception:                                    # noqa: BLE001
        pass
    return None


def current_window():
    return _window.get()


def clear_request_id() -> None:
    _rid.set("")
    _full_context.set("")
    _reset_usage()


def ensure_request_id(prefix: str = "r") -> str:
    """当前没有就生成一个（给"自己发起"的调用用：reply 入口、摘要、探测）。"""
    cur = _rid.get()
    if cur:
        return cur
    cur = new_request_id(prefix)
    KB_HITS.set(None)      # 同上：新生成的一轮，明细也从零开始
    KB_PLAN.set(None)      # kb_plan 同理
    KB_INJECT.set(None)    # 画像/动态注入明细同理
    TOOL_EVENTS.set(None)
    _rid.set(cur)
    return cur


class request_scope:
    """with request_scope("sum"): ... —— 这段代码的调用用一个**新** id，出来自动还原。

    摘要/动态/探测这类"不是某个人提问"的调用用它，免得混进群消息那一轮（Lead 的要求）。
    """

    def __init__(self, prefix: str = "r"):
        self.rid = new_request_id(prefix)
        self._token = None

    def __enter__(self):
        KB_HITS.set(None)      # 摘要/探测是**独立的一轮**：命中明细也隔离开（task-153）
        KB_PLAN.set(None)      # kb_plan 同理：独立的一轮不带上一轮的检索规划
        KB_INJECT.set(None)    # 画像/动态注入明细同理
        _reset_usage()         # 独立的一轮：汇总也单独算
        self._token = _rid.set(self.rid)
        return self.rid

    def __exit__(self, *exc):
        try:
            if self._token is not None:
                _rid.reset(self._token)
        except Exception:                                     # noqa: BLE001
            _rid.set("")
        return False


# ---------------------------------------------------------------- 记录
def record(**fields) -> None:
    """主链路调用：只做一次入队（微秒级）。**关掉时零开销、绝不抛。**"""
    _acc_usage(fields)                 # 本轮汇总不依赖「记录开关」
    if not _cfg["enabled"]:
        return
    try:
        _ensure_thread()
        item = dict(fields)
        item.setdefault("ts", time.time())
        # 🔴 task-112：每条记录都带上 request_id（调用方给了就用它的）
        if not item.get("request_id"):
            item["request_id"] = _rid.get()
        _fc = _full_context.get()
        if _fc and not item.get("full_context"):
            item["full_context"] = _fc
        # 🔴 2026-10-07：真水位（st.history 条数）—— bot 入口 set_window 挂进 contextvar，
        #    记录顺手带上；列表显示「水位 N/48」（msgs_count 恒 ≈ keep+系统段，不是水位）。
        if item.get("window") is None and _window.get() is not None:
            item["window"] = _window.get()
        # 🔴 task-153：知识库命中明细（这一轮 render_kb 写下的）—— 开关关 / 这轮没检索 -> 整段都没有
        if kb_hits_enabled():
            _kb = KB_HITS.get()
            if _kb:
                item.setdefault("kb_hits", list(_kb.get("hits") or []))
                item.setdefault("kb_dropped", int(_kb.get("dropped") or 0))
                if _kb.get("dropped_ids"):
                    item.setdefault("kb_dropped_ids", list(_kb["dropped_ids"]))
                if _kb.get("dropped_items"):    # 丢弃项也带元数据（面板要能点开看内容 / 跳知识库）
                    item.setdefault("kb_dropped_items", list(_kb["dropped_items"]))
                # 当轮实际预算（前端「预算上限 N 字」读它；老记录没有 -> 前端回落到常量）
                if _kb.get("budget"):
                    item.setdefault("kb_budget", int(_kb["budget"]))
        # 🔴 kb_plan（2026-10-04）：AI 检索规划的结果（这轮真做过规划才有；数据很小，不设开关）
        _plan = KB_PLAN.get()
        if _plan:
            item.setdefault("kb_plan", dict(_plan))
        # 🔴 2026-10-19（用户要求）：画像/动态是「照旧注入、不依赖检索」的 —— 也带上，
        #    ② 面板里能展开看内容（带 id，可预览 / 跳知识库改），不再只有一句「见①」。
        _inj = KB_INJECT.get()
        if _inj:
            item.setdefault("kb_inject", dict(_inj))

        _tools_ev = TOOL_EVENTS.get()
        if _tools_ev and item.get("tool_events") is None:
            item["tool_events"] = list(_tools_ev)
        try:
            _q.put_nowait(item)
        except queue.Full:
            # 丢最旧的 —— 记录功能**永远不能**让回复等
            global _dropped
            try:
                _q.get_nowait()
                _q.task_done()
                _dropped += 1
            except queue.Empty:
                pass
            # 🔴 2026-10-04（用户要求「错误也要留痕迹」）：原来只自增计数、**一个字都不打** ——
            #    记录不完整却没人知道。这里节流告警（第 1 条 + 之后每 100 条一次），
            #    同时 /api/prompts 会把 dropped 带给网页，面板上直接标「已丢 N 条」。
            if _dropped == 1 or _dropped % 100 == 0:
                log.warning("prompt 记录队列满：已丢 %d 条（记录不完整，网页会标出来）", _dropped)
            try:
                _q.put_nowait(item)
            except queue.Full:
                _dropped += 1
    except Exception as e:                                    # noqa: BLE001
        log.warning(f"prompt 记录入队失败（不影响对话）：{e}")


def _ensure_thread() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    with _lock:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_writer_loop, name="prompt-log", daemon=True)
            _thread.start()


def _writer_loop() -> None:
    """后台线程：攒批 -> 按天追加写。**任何异常都只 warning，绝不让线程死掉。**"""
    global _written
    while True:
        try:
            first = _q.get(timeout=0.5)
        except queue.Empty:
            continue
        batch = [first]
        try:
            while len(batch) < BATCH_MAX:
                batch.append(_q.get_nowait())
        except queue.Empty:
            pass
        try:
            _write_batch(batch)
            _written += len(batch)
        except Exception as e:                                # noqa: BLE001
            log.warning(f"prompt 记录写盘失败（不影响对话）：{e}")
        finally:
            for _ in batch:
                try:
                    _q.task_done()
                except Exception:                             # noqa: BLE001
                    pass


def _write_batch(batch: list) -> None:
    d = Path(_cfg["dir"])
    d.mkdir(parents=True, exist_ok=True)
    # 🔴 task-118②：第一次往**生产目录**写时明确记一条 —— 以后再出现"测试垃圾混进来"，
    #    日志里就能立刻看到是哪个进程写的（之前只能翻文件猜）。
    global _prod_warned
    if not _prod_warned and _same_path(d, DEFAULT_DIR) and not _is_test_run():
        _prod_warned = True
        log.info("📝 prompt 记录写入生产目录：%s（进程 argv0=%s）", d, (sys.argv or [""])[0])
    by_day: dict = {}
    for item in batch:
        by_day.setdefault(day_str(item.get("ts")), []).append(item)
    for day, items in by_day.items():
        with open(d / f"{day}.jsonl", "a", encoding="utf-8") as f:
            for item in items:
                f.write(json.dumps(item, ensure_ascii=False, default=str) + "\n")


def flush(timeout: float = 3.0) -> bool:
    """等队列落盘（测试/关机用）。返回是否排空。"""
    end = time.time() + max(0.0, timeout)
    while time.time() < end:
        if _q.empty():
            time.sleep(0.05)          # 再给写线程一点时间把最后一批写完
            return _q.empty()
        time.sleep(0.02)
    return _q.empty()


def stop(timeout: float = 2.0) -> None:
    """收尾：尽力把队列写干净（守护线程会随进程退出，这里只是给它一点时间）。"""
    flush(timeout)


# ---------------------------------------------------------------- 清理
def find_request(request_id: str, *, max_files: int = 7) -> list[dict]:
    """按 request_id 在最近几个 prompt JSONL 里找记录（只给管理台详情用）。

    不抛：文件读不到 / 坏行都跳过。返回新→旧文件顺序里的命中记录。
    """
    rid = str(request_id or "").strip()
    if not rid:
        return []
    out: list[dict] = []
    try:
        root = Path(str(_cfg.get("dir") or DEFAULT_DIR))
        files = sorted(root.glob("*.jsonl"), reverse=True)[:max_files]
    except Exception:                                        # noqa: BLE001
        return []
    for path in files:
        try:
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    if rid not in line:
                        continue
                    try:
                        item = json.loads(line)
                    except Exception:                    # noqa: BLE001
                        continue
                    if str(item.get("request_id") or "") == rid:
                        out.append(item)
        except OSError:
            continue
    return out


def day_str(ts=None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(float(ts if ts is not None else time.time())))


def _parse_day(name: str):
    """从文件名解析日期（不是 YYYY-MM-DD.jsonl 的返回 None）。"""
    base = name[:-6] if name.endswith(".jsonl") else name
    try:
        return time.mktime(time.strptime(base, "%Y-%m-%d"))
    except ValueError:
        return None


def cleanup(directory=None, keep_days=None, max_mb=None, *, now=None) -> dict:
    """删过期/超额的文件。**纯逻辑**（测试直接调）。

    返回 {"deleted_old", "deleted_big", "kept", "bytes", "files"}
    """
    d = Path(directory or _cfg["dir"])
    keep = DEFAULT_KEEP_DAYS if keep_days is None else int(keep_days)
    cap = DEFAULT_MAX_MB if max_mb is None else int(max_mb)
    res = {"deleted_old": 0, "deleted_big": 0, "kept": 0, "bytes": 0, "files": 0, "dir": str(d)}
    if not d.exists():
        return res
    files = [p for p in d.glob("*.jsonl") if p.is_file()]
    res["files"] = len(files)
    if not files:
        return res
    now_ts = float(now if now is not None else time.time())
    entries = []
    for p in files:
        day = _parse_day(p.name)
        try:
            size = p.stat().st_size
        except OSError:
            continue
        # 排序用："文件名里的日期" 优先，取不到就用 mtime
        entries.append({"path": p, "day": day if day is not None else p.stat().st_mtime,
                        "size": size})
    # ① 太老 -> 删
    if keep > 0:
        keep_from = now_ts - keep * 86400.0
        for e in entries:
            if e["day"] < keep_from:
                try:
                    e["path"].unlink()
                    res["deleted_old"] += 1
                except OSError as ex:                          # noqa: BLE001
                    log.warning(f"删旧 prompt 文件失败 {e['path'].name}：{ex}")
    left = [e for e in entries if e["path"].exists()]
    # ② 总量超上限 -> 从最旧的开始删（**永远留最新的一个**）
    total = sum(e["size"] for e in left)
    cap_bytes = max(0, cap) * 1024 * 1024
    if cap_bytes and total > cap_bytes and len(left) > 1:
        for e in sorted(left, key=lambda x: x["day"]):
            if total <= cap_bytes or len([x for x in left if x["path"].exists()]) <= 1:
                break
            if not e["path"].exists():
                continue
            try:
                e["path"].unlink()
                total -= e["size"]
                res["deleted_big"] += 1
            except OSError as ex:                              # noqa: BLE001
                log.warning(f"按体积删 prompt 文件失败 {e['path'].name}：{ex}")
    left = [e for e in left if e["path"].exists()]
    res["kept"] = len(left)
    res["bytes"] = sum(e["size"] for e in left)
    if res["deleted_old"] or res["deleted_big"]:
        log.info(f"🧹 prompt 记录清理：删过期 {res['deleted_old']} 个 / 删超额 "
                 f"{res['deleted_big']} 个 · 保留 {res['kept']} 个（{res['bytes'] / 1048576:.1f} MB）")
    return res


def _safe_cleanup() -> None:
    try:
        cleanup()
    except Exception as e:                                    # noqa: BLE001
        log.warning(f"prompt 记录清理失败（不影响对话）：{e}")
