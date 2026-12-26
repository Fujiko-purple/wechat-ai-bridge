# -*- coding: utf-8 -*-
# TODO(迁移-未拆分): 本文件原样搬入（约 2903 行）。后续按职责拆：
#   消息接收/图片管线/限频/回复流水线/启动装配；第 1 步只搬不改逻辑（2026-10-17）。


import asyncio
import collections
import hashlib
import json
import logging
import os
import random
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# ---------------- 启动选号（多账号第 4 步，默认关闭） ----------------
# 为什么必须有开关（不能默认读 selected）：


#   违反本步硬约束「不设 BOT_ACCOUNT/BOT_USE_SELECTED 时与迁移前一致」。
#   所以只有 BOT_USE_SELECTED=1 且未显式设 BOT_ACCOUNT 时才读 selected。
# ⚠️ 必须在 import 其它项目模块之前设置环境变量：prompts/persona_store.py 在 import
#    期就读取 BOT_ACCOUNT 决定 LIVE 人设路径（晚了就晚了）。
_SELECTED_BOOT = ""
_SELECTED_BOOT_NOTE = ""


def _bot_use_selected() -> bool:
    return (os.environ.get("BOT_USE_SELECTED") or "").strip().lower() in (
        "1", "true", "yes", "on")


def _read_registry_selected() -> tuple:
    """读 v2/data/accounts.json 的 selected（只做启动选号，不碰登录态）。"""
    path = Path(__file__).resolve().parents[1] / "data" / "accounts.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "", "BOT_USE_SELECTED=1 但 %s 不存在（按公共配置启动）" % path
    except Exception as exc:                                 # noqa: BLE001
        return "", "BOT_USE_SELECTED=1 但读 %s 失败：%s: %s" % (
            path, type(exc).__name__, exc)
    if not isinstance(data, dict):
        return "", "BOT_USE_SELECTED=1 但 accounts.json 顶层不是对象（按公共配置启动）"
    selected = str(data.get("selected") or "").strip()
    accounts = data.get("accounts") or {}
    if not selected:
        return "", "BOT_USE_SELECTED=1 但 accounts.json 没有 selected（按公共配置启动）"
    if not isinstance(accounts, dict) or selected not in accounts:
        return "", ("BOT_USE_SELECTED=1 但 selected=%r 不在 accounts 里"
                    "（按公共配置启动）" % selected)
    return selected, ""


if not (os.environ.get("BOT_ACCOUNT") or "").strip() and _bot_use_selected():
    _SELECTED_BOOT, _SELECTED_BOOT_NOTE = _read_registry_selected()
    if _SELECTED_BOOT:
        os.environ["BOT_ACCOUNT"] = _SELECTED_BOOT

from legacy_paths import LEGACY_ROOT, LOGS_DIR, DEFAULTS_DIR

# 配置的 YAML 解析已收进 app/config_loader.py（阶段 4b 第 1 步），本文件不再直接 import yaml。
from app import catchup  # 🔴 2026-10-04 停机消息补拉（游标 + 缺口 + 普通只记不回）
# 线上实例活锁 / 测试模式端口守卫（2026-10-18 测试隔离）：只在启动期读，不参与业务。
from app import live_instance as _live_instance
# 多账号（第 4 步）：生产循环对象化 + 切号 stop 句柄（见 app/runtime.py）。
from app import runtime as _runtime_mod
# 多账号（阶段 4）：账号运行时对象 + 同进程热切编排（见 app/account_runtime.py）。
from app import account_runtime as _account_runtime_mod
# 多账号（阶段 4b 第 1 步）：按号加载配置（config.yaml + config.<alias>.yaml）。
# 默认账号仍在 import 期加载一次（见下方 CFG），所以默认启动行为逐字节不变。
from app import config_loader as _config_loader
# 🔴 多账号（第 3 步）：账号 -> 路径的唯一解析入口（内部走 accounts.paths.resolve）。
from app import account_paths as _account_paths
# 🔴 只读启动（第 5 步）：BOT_USE_SELECTED=1 时按 accounts 分级降级（默认路径不启用）。
from app import readonly as _readonly_mod

from app import limits as _limits_mod
# 群成员动态线程（阶段 4b 第 5 步 · 依赖表 #16）：每运行时一个 worker，可停可重建。
from app import digest_thread as _digest_thread_mod
from prompts import prompt_log
from app import quote_fill
from app import summary_roll
from chat.images import compress_image as _compress_image_impl
from chat.images import prepare_image_for_model as _prepare_image_impl
from chat.protocol_clean import clean_model_reply
from chat.adjacent import pick_adjacent_full_text as _pick_adjacent_impl
from chat.turn_context import TurnContextDeps, build_turn_context as _build_turn_context_impl
from chat.turn_gate import TurnGateDeps, should_skip_turn as _should_skip_turn_impl
from chat.turn_images import TurnImageDeps, fetch_turn_images as _fetch_turn_images_impl
from chat.img_window import (img_window_seconds, img_max_count,
                             DEFAULT_SECONDS as _IMG_WINDOW_DEFAULT)
from chat import history_store
from chat.turn_pipeline import handle_turn as _handle_turn_impl
from chat.turn_runtime import TurnRuntime
from chat.turn_send import TurnSendDeps, send_text_parts as _send_text_parts_impl
from chat.turn_finish import TurnFinishDeps, finish_turn as _finish_turn_impl
from memory.summary_window import summary_window
from retrieval import build_retriever
from retrieval.legacy import retrieve
from kb import forge_kb  # 🔴 task-149 自动炼库（异步 · 全包 · 开关）
from app import selfmsg  # 🔴 2026-10-04 自我消息治理 + 发图记历史
from app import msg_serial  # 同群消息**串行**（2026-10-04）

from app import group_names as _group_names
from llm.brain import Brain
from legacy_access.sender import build_sender
from llm.tools_extra import fetch_image, parse_command, run_summarize
from legacy_access.weflow_client import WeFlowClient

# 2026-10-19 后端结构拆分：纯函数搬到 chat/ 包（这里按模块 re-export，外部 import 不变）
from chat.names import _is_asker, display_name  # noqa: F401
from chat.media import (_appmsg_text, _MEDIA_WORDS, _plausible_image, build_reply_question,
                       is_image, is_media_placeholder, is_sticker, quoted_context)  # noqa: F401
from chat.ids import _msg_id, msg_fingerprint  # noqa: F401

LOG_DIR = LOGS_DIR
# 2026-10-18：测试隔离 —— WXBOT_TEST=1 时日志写临时数据目录，别污染生产 logs/bot.log
# （之前测试进程导入 bot.py 会往生产 bot.log 写 [TEST] 日志，看起来像线上读通道切了 Alpha）
if (os.environ.get("WXBOT_TEST") or "").strip().lower() in ("1", "true", "yes", "on"):
    _test_root = (os.environ.get("BOT_DATA_DIR") or os.environ.get("WXBOT_DATA_ROOT") or "").strip()
    if _test_root:
        LOG_DIR = Path(_test_root) / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

# 🔴 这两个文件（stdout.log / stderr.log）是**裸文件对象**，不受 RotatingFileHandler 管

#    也就是说「日志无轮转」上一轮**只修了一半**（perf + maint 两个代理独立报的）。
#    ⭐ 所以这里补一次「启动时轮转」：超过 _STDIO_MAX_BYTES 就改名成 .1（只留一份），再重开。
#    ⚠️ 为什么只能在启动时做：它们是 sys.stdout/sys.stderr 的**替身**，运行中换文件对象会让
#       已经持有旧对象的代码（print / 未捕获回溯）继续写老文件 —— 那样更乱。
_STDIO_MAX_BYTES = 20 * 1024 * 1024


def _rotate_stdio_file(path) -> None:
    """启动时轮转 stdout.log / stderr.log（超限就改名 .1，只保留一份备份）。"""
    try:
        if path.exists() and path.stat().st_size > _STDIO_MAX_BYTES:
            bak = path.with_name(path.name + ".1")
            try:
                bak.unlink()
            except OSError:
                pass
            path.rename(bak)
    except OSError:
        pass


# ⚠️ pythonw.exe（无控制台窗口）下，进程**没有控制台**，stdout/stderr 虽然存在但没地方去。

#    日志停在加载向量模型那一步，网页也起不来。原因是输出缓冲区填满后没有任何读者。
#    修法：自己把它们接到文件上（不依赖启动器怎么写命令行）。
def _ensure_output_files() -> None:
    """没有控制台时，把 stdout/stderr 接到日志文件，避免缓冲区阻塞。

    ⚠️ 2026-10-18 测试隔离：WXBOT_TEST=1 时**不重定向**。
    run_all_tests 用子进程的 stdout/stderr 解析 [OK]/[FAIL]；后台/CI 没有控制台，
    一旦重定向到 logs/stdout.log，测试进程的输出会全部消失（表现为「0 项」）。
    """
    if (os.environ.get("WXBOT_TEST") or "").strip().lower() in (
            "1", "true", "yes", "on"):
        return
    try:
        import ctypes
        if ctypes.windll.kernel32.GetConsoleWindow() != 0:
            return          # 有控制台窗口（开发时直接 python bot.py）→ 保持原样，方便看输出
    except Exception:
        return              # 非 Windows 或取不到 → 不折腾
    for name, stream in (("stdout.log", sys.stdout), ("stderr.log", sys.stderr)):
        _rotate_stdio_file(LOG_DIR / name)          # 🔴 先轮转（见上面 _STDIO_MAX_BYTES 的说明）
        if stream is None or getattr(stream, "closed", True):
            try:
                f = open(LOG_DIR / name, "a", encoding="utf-8", buffering=1)
                if name == "stdout.log":
                    sys.stdout = f
                else:
                    sys.stderr = f
            except OSError:
                pass
    # 即便流对象还在，也可能指向一个没有读者的句柄 —— 统一重开一次最稳
    try:
        if ctypes.windll.kernel32.GetConsoleWindow() == 0:
            sys.stdout = open(LOG_DIR / "stdout.log", "a", encoding="utf-8", buffering=1)
            sys.stderr = open(LOG_DIR / "stderr.log", "a", encoding="utf-8", buffering=1)
    except Exception:
        pass


# 🔴 日志轮转（审计：原先是两个裸 FileHandler · 38.6MB/天 ×2 = 77MB/天 · 无上限 · data/ 已 7.89GB）
#    ⭐ 换成 RotatingFileHandler：单文件 20MB × (1 + 5 备份) ≈ 上限 120MB/文件族。
#    ⚠️ 顺手去掉**重复的 handler**（原来 bot.log 被写两遍 —— 同一条日志出现两行）。
from logging.handlers import RotatingFileHandler as _RFH   # noqa: E402


def _rotating(path, level=logging.INFO):
    """统一的轮转 handler（20MB × 5 备份 · utf-8）。"""
    h = _RFH(str(path), maxBytes=20 * 1024 * 1024, backupCount=5, encoding="utf-8")
    h.setLevel(level)
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s [%(name)s] %(message)s"))
    return h


# ⚠️ pythonw（无控制台窗口）兜底：把 stdout/stderr 接到 logs/*.log（没窗口时输出缓冲会阻塞）。
#    这行被审计修复时**误删过**（替换行区间多吞了）—— 补回来了，别再删。
_ensure_output_files()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
    handlers=[_rotating(LOG_DIR / "bot.log"), logging.StreamHandler()],   # 落盘（轮转）+ 控制台
)
for _h in list(logging.getLogger().handlers):        # ⚠️ 去掉可能的重复 handler
    if isinstance(_h, logging.FileHandler) and not isinstance(_h, _RFH):
        logging.getLogger().removeHandler(_h)


def _mark_test_logs() -> None:

    try:
        import llm.brain as _brain
        if not _brain.is_test_process():
            return
    except Exception:                                    # noqa: BLE001
        return

    class _TestPrefix(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            try:
                if not str(record.getMessage()).startswith("[TEST]"):
                    record.msg = "[TEST] " + str(record.getMessage())
                    record.args = ()                     # 已经插值过，别再格式化一次
            except Exception:                            # noqa: BLE001
                pass
            return True

    for _h in list(logging.getLogger().handlers):
        _h.addFilter(_TestPrefix())


_mark_test_logs()
log = logging.getLogger("bot")

# 启动选号的结果（见文件顶部 BOT_USE_SELECTED 的说明）
if _SELECTED_BOOT:
    log.warning("BOT_USE_SELECTED=1 -> 按 accounts.json.selected 启动账号：%s", _SELECTED_BOOT)
elif _SELECTED_BOOT_NOTE:
    log.warning(_SELECTED_BOOT_NOTE)

# 「群成员动态」后台刷新线程的停止信号（关机器人时置位，线程会自己退出）
# 阶段 4b 第 5 步（#16）：线程包装成 AccountRuntime.digest（DigestWorker）后可停可重建；
# 这里保留模块级 Event 作为**默认启动那条线程**的停止信号（main finally 的既有契约不换）。
_DIGEST_STOP = threading.Event()
# 当前生效的 digest worker（默认启动 = main 起的那条；热切后 = 新运行时的 worker）。
_DIGEST_WORKER = None

# 生产运行时（main() 里创建；切号 stop 从这里取）。见 app/runtime.py。
_RUNTIME = None
_SWITCH_GUARD = None
# 账号运行时（阶段 4）：包住 reader/sender/群名/人设/私有资产。
# attach 模式 = 复用启动期对象（默认启动）；None = 还没建（启动没走完 / 只 import 了模块）。
_ACCOUNT_RUNTIME = None

# 显式停止事件（阶段 4b 第 0 步）：main 只等它（或「全部任务自然结束」），
# 不再用 asyncio.gather 等生产任务 —— 见 _wait_until_stopped 的说明。
_STOP_EVENT = asyncio.Event()
_STOP_REASON = ""

BASE_DIR = LEGACY_ROOT
# ---------------- 配置加载（阶段 4b 第 1 步：import 期一次 -> 函数可重复调用） ----------------
# 迁移前这里是内联的三步（yaml.safe_load -> BOT_PORT 覆盖 -> config.<账号>.yaml 深合并）。
# 现在收回 app/config_loader.py：**默认账号仍在 import 期加载一次**（下面这行），
# 所以不设 BOT_ACCOUNT/BOT_USE_SELECTED 时的合并语义、日志、路径逐字节不变。
# 账号短名与 accounts.json 的 id 的映射见 accounts/aliases.py（wxid_xxx_xxxx <-> brother/new）。
# ⚠️ 不设 BOT_ACCOUNT 时 load_config 连 accounts.json 都不会读（与迁移前一致）。
_ACCT = os.environ.get("BOT_ACCOUNT", "").strip()
CFG = _config_loader.load_config(_ACCT, base_dir=BASE_DIR, logger=log)
if os.environ.get("WXBOT_TEST") == "1" and os.environ.get("BOT_DATA_DIR"):
    _sandbox = Path(os.environ["BOT_DATA_DIR"]).resolve()
else:
    _sandbox = None
# 配置版本号：每次 _bind_config 递增（热切换过配置后，缓存/排障可以据此判断）
CFG_EPOCH = 0


_TURN_RUNTIME = None


def _invalidate_turn_runtime() -> None:

    global _TURN_RUNTIME
    _TURN_RUNTIME = None


def _bind_config(cfg: dict) -> None:
    """把「由 CFG 派生的模块全局」一次绑定（import 期与热切激活走**同一份代码**）。

    覆盖依赖表两项：
      · **#1** CFG / BOT / BH / NAMES / RET / _SELF_NAMES（账号配置本体）；
      · **#2** IMG_* / ADJ_* / SU_* / _WF_CFG / _READER_CFG（账号+群维度的派生常量）。
    ⚠️ #3（STICKERS）/ #4（brain）是**对象**，不进本函数：它们由 AccountRuntime 按号新建，
        激活时由 _activate_stickers_step / _activate_brain_step 换引用（见派发表）。
    ⚠️ #8（STATES）是对象，不进本函数：AccountRuntime 按目标号建新表，激活步骤
        _activate_states_step 再换全局引用（见依赖表）。这里绝不「假装切了」。
    ⚠️ **先算完全部新值再落状态**：任何一项坏掉都在改状态之前抛，不会半绑定。
    """
    global CFG, BOT, BH, BH_REPLY_WITH_AT, NAMES, RET, _SELF_NAMES, CFG_EPOCH
    global STARTUP, SU_PARALLEL, SU_VECTOR_ASYNC, SU_WEBAPP_EARLY
    global IMG_CFG, IMG_MODE, IMG_HISTORY_N, IMG_KEEP, IMG_SELF_EXCLUDE, IMG_BACKFILL
    global IMG_COMPRESS, IMG_COMPRESS_MAX_BYTES, IMG_COMPRESS_MAX_DIM
    global IMG_COMPRESS_QUALITY, IMG_ASKER_WINDOW, IMG_CUES
    global ADJ_WINDOW, ADJ_KEEP, ADJ_MIN_CHARS, ADJ_LOOKBACK
    global _READER_CFG, _WF_CFG, _WF_KIND
    bot_cfg = cfg["bot"]                     # KeyError 与迁移前一致（缺 bot 段 = 配置坏）
    bh_cfg = cfg["behavior"]                 # 同上
    names = bot_cfg.get("name_aliases") or [bot_cfg["name"]]
    ret_cfg = cfg.get("retrieve", {})
    reply_with_at = bh_cfg.get("reply_with_at", True)
    self_names = set(names) | {bot_cfg["name"]}

    # ---- 启动流程开关（task-69 提速）。三个都能单独退回老行为 —— 启动顺序动过，留好退路 ----
    startup_cfg = cfg.get("startup") or {}
    su_parallel = bool(startup_cfg.get("parallel_weflow", True))    # WeFlow 调用并发（~17s -> ~3s）
    su_vector_async = bool(startup_cfg.get("vector_async", True))   # 向量模型后台加载（~11s -> 0）
    su_webapp_early = bool(startup_cfg.get("webapp_early", True))   # webapp 提前起（5 秒内可访问）

    # ---- 图片（task-51：跟着消息走，不再靠猜）+ 紧邻上文（task-129）+ 压缩 ----
    # 老做法：图被"摘"出来塞进一个全局队列 -> 丢了"哪张图属于哪条消息" -> 只能靠 cue words
    # 新做法：按**消息 uid** 存图（连带"是谁发的"）-> 取图判据 = 引用图 / 提问人自己刚发的图。
    img_cfg = cfg.get("img") or {}
    img_mode = str(img_cfg.get("mode", "message")).strip().lower()   # message | guess
    img_history_n = max(1, int(img_cfg.get("history_n", 10) or 10))
    img_keep = max(1, int(img_cfg.get("keep", 3) or 3))
    img_self_exclude = bool(img_cfg.get("self_exclude", True))
    img_backfill = bool(img_cfg.get("weflow_backfill", True))
    # 压缩（抄类脑娘的 _ATTACHMENT_IMAGE_MAX_BYTES / _COMPRESS_MAX_DIMENSION / _COMPRESS_QUALITY）
    img_compress = bool(img_cfg.get("compress", True))
    img_compress_max_bytes = max(0, int(img_cfg.get("compress_max_bytes", 1024 * 1024) or 0))
    img_compress_max_dim = max(0, int(img_cfg.get("compress_max_dim", 1024) or 0))
    img_compress_quality = min(95, max(1, int(img_cfg.get("compress_quality", 75) or 75)))
    # 「提问人自己刚发的图」的时间窗（task-59）—— 现在它是**主力判据**：
    #   发图人 == 提问人 且 在窗口内 -> 带；否则一律不带（别人的图不再当话题）

    #    模型只收到文字，回「我这边半张图都没瞅见」（专业杀猪屠宰场 15:37）。跨轮重复带由 since 边界挡住。
    img_asker_window = float(bh_cfg.get("image_asker_window_seconds", 180) or 180)
    # task-129：**紧邻上文**（提问人自己刚发的长文本）要**完整带上** —— task-59 图片判据的文本版
    adj_window = float(bh_cfg.get("adjacent_text_window_seconds", 300) or 300)
    adj_keep = max(1, int(bh_cfg.get("adjacent_text_keep", 2) or 2))
    # 只对**会被截断**的长消息生效（retrieve._ONE_LINE_MAX = 300）-> 短消息行为完全不变
    adj_min_chars = max(0, int(bh_cfg.get("adjacent_text_min_chars", 300) or 300))
    # 允许"隔着一两句插话"也算紧邻（群里常有别人插嘴），但只往回看这么多条
    adj_lookback = max(1, int(bh_cfg.get("adjacent_text_lookback", 3) or 3))
    # 只用来做「引用文字 + 问的是图」这一个判断（见 pick_images_for_turn 的 ②）
    # task-139：兜底表也补上媒体词（配置里没有 image_cue_words 时用这份）
    img_cues = list(bh_cfg.get("image_cue_words")
                    or ["图", "照片", "截图", "表情", "动图", "视频", "表情包", "看看", "文字", "内容"])

    # ---- 读消息来源：优先账号覆盖里的 reader.*（否则退回 weflow.*）----
    # 2026-10-17 修：原来只有 weflow.*，config.<账号>.yaml 里的 reader.kind/source_database
    # 是死配置（全仓无引用）
    reader_cfg = dict(cfg.get("reader") or {}) or {}
    wf_cfg = dict(cfg.get("weflow") or {})
    if reader_cfg.get("kind"):
        wf_cfg["kind"] = reader_cfg["kind"]
    if reader_cfg.get("base_url"):
        wf_cfg["base_url"] = reader_cfg["base_url"]
    wf_kind = str(wf_cfg.get("kind") or "weflow").lower()

    # —— 以上全部成功才落状态 ——
    CFG = cfg
    BOT = bot_cfg
    BH = bh_cfg
    BH_REPLY_WITH_AT = reply_with_at
    NAMES = names
    RET = ret_cfg
    _SELF_NAMES = self_names
    STARTUP = startup_cfg
    SU_PARALLEL = su_parallel
    SU_VECTOR_ASYNC = su_vector_async
    SU_WEBAPP_EARLY = su_webapp_early
    IMG_CFG = img_cfg
    IMG_MODE = img_mode
    IMG_HISTORY_N = img_history_n
    IMG_KEEP = img_keep
    IMG_SELF_EXCLUDE = img_self_exclude
    IMG_BACKFILL = img_backfill
    IMG_COMPRESS = img_compress
    IMG_COMPRESS_MAX_BYTES = img_compress_max_bytes
    IMG_COMPRESS_MAX_DIM = img_compress_max_dim
    IMG_COMPRESS_QUALITY = img_compress_quality
    IMG_ASKER_WINDOW = img_asker_window
    IMG_CUES = img_cues
    ADJ_WINDOW = adj_window
    ADJ_KEEP = adj_keep
    ADJ_MIN_CHARS = adj_min_chars
    ADJ_LOOKBACK = adj_lookback
    _READER_CFG = reader_cfg
    _WF_CFG = wf_cfg
    _WF_KIND = wf_kind
    CFG_EPOCH += 1
    _invalidate_turn_runtime()


_bind_config(CFG)


def get_config() -> dict:
    """当前进程**生效**的配置（热切相关的新代码请走这里，别直接摸模块级 CFG）。

    默认启动 = import 期按默认账号加载的 CFG（**同一个对象**，所以 get_config() is CFG）；
    热切激活后 = 新账号的配置（与 CFG 也是同一个对象，_bind_config 绑定）。
    """
    runtime = _ACCOUNT_RUNTIME
    cfg = getattr(runtime, "cfg", None) if runtime is not None else None
    return cfg if isinstance(cfg, dict) and cfg else CFG


get_cfg = get_config

# 🔴 日志降噪开关（性能审计【中3】）：httpx/httpcore 默认**每发一个请求打一行 INFO**，

#    （38.6MB/天 x 2 份 ≈ 77MB/天，且当时无轮转）。所以默认压到 WARNING：失败照样看得见。
#    ⚠️ 想**看每条 HTTP 请求**（排查连接/超时问题）-> config.yaml 里加：
#         log:
#           http_info: true
#    ⚠️ tools_extra 里已经压过一道；这里是**后设**的，所以开关能把它抬回来。
if (CFG.get("log") or {}).get("http_info"):
    for _noisy_lg in ("httpx", "httpcore"):
        logging.getLogger(_noisy_lg).setLevel(logging.INFO)
# NAMES / BH / BH_REPLY_WITH_AT / RET / _SELF_NAMES 由上面 _bind_config(CFG) 绑定（值不变）。
# 启动流程开关（STARTUP / SU_*）、图片与紧邻上文（IMG_* / ADJ_*）、读源（_READER_CFG /
# _WF_CFG / _WF_KIND）同属**配置派生值**，一起收进 _bind_config（阶段 4b 第 2 步 · 依赖表 #2）：
#   · import 期由 _bind_config(CFG) 绑定一次 —— 取值、默认值、注释全部与迁移前逐条相同；
#   · 热切激活时由同一个 _bind_config 重算 —— 不再有「改表就以为切了」的第二份逻辑。
# ⚠️ 别在这里再加 X = CFG.get(...)：那会让热切后的值与新配置不一致（半切换）。

# ---------------- 启动期读通道装配（本地只读 / Alpha -> 本地自动降级） ----------------
# 默认行为不变：只有 weflow.kind/reader.kind = local，或 reader.fallback = local
# 时才会走到下面两个新分支；其它情况构造路径与迁移前逐字节一致。
def _reader_account_for_local():

    acct_id = (_ACCT or os.environ.get("BOT_ACCOUNT") or "").strip()
    if acct_id:
        try:
            from accounts import Registry
            acct = Registry(_account_paths.registry_path()).get(acct_id)
            if acct is not None and str(getattr(acct, "subject_id", "") or ""):
                return acct
        except Exception as exc:                             # noqa: BLE001 - 回退到配置 shim
            log.debug("启动期读取账号对象失败（用配置 shim）：%s: %s",
                      type(exc).__name__, exc)
    from accounts import Account, Source
    wxid = str(BOT.get("expected_wxid") or "").strip()
    location = str((_READER_CFG or {}).get("source_database")
                   or (_WF_CFG or {}).get("source_database") or "").strip()
    return Account(
        id=acct_id or "legacy",
        subject_id=wxid,
        display_name=str(BOT.get("name") or ""),
        state="ready",
        sources=([Source(id="startup-reader", role="session", location=location)]
                 if location else []),
    )


def _reader_fallback_enabled(reader_cfg=None) -> bool:
    cfg = reader_cfg if isinstance(reader_cfg, dict) else (_READER_CFG or {})
    return str((cfg or {}).get("fallback") or "").strip().lower() == "local"


def _wrap_reader_fallback(reader):
    """按 reader.fallback=local 套一层降级；未配置 -> 原样返回（零行为变化）。"""
    if not _reader_fallback_enabled():
        return reader
    try:
        from access import wrap_local_fallback
        wrapped = wrap_local_fallback(reader, _reader_account_for_local(), CFG,
                                      base_dir=str(BASE_DIR))
    except Exception as exc:                                 # noqa: BLE001 - Alpha 仍可用
        log.warning("启用本地只读降级失败（继续只用 Alpha）：%s: %s",
                    type(exc).__name__, exc)
        return reader
    if wrapped is not reader:
        log.warning("已启用 Alpha 失败降级 -> 本地只读"
                    "（reader.fallback=local；降级后保持到进程重启）")
    return wrapped


# 🔴 中3（审计）：BOT 回复入库的 uid 里带**进程内自增**，保证同毫秒也不会撞
_REPLY_SEQ = __import__("itertools").count()
# 机器人自己的各种叫法（_SELF_NAMES）由 _bind_config 绑定 —— 热切时跟着 NAMES 一起换。

# 向量检索函数（启动时创建）。模型缺失/加载失败时保持 None —— 那就是纯 2-gram，回复不会挂。
VECTOR_SEARCH = None


_last_fail_notice = 0.0


from expression.stickers import StickerBook
# 🔴 2026-10-01 修（代码一致性审计）：README 写了「stickers.prefer_whale 决定发哪套表情」、
#    网页也把它的状态显示出来（webapp.py:3558），但这里**根本没传**这个参数 -> 线上恒 True，

#    ⭐ 照 webapp 同一套查找顺序读（stickers.prefer_whale -> bot.prefer_whale -> True），
#      保证「网页显示的就是真的在用的」。config.yaml 里没有这个键 -> 行为零变化。
#    ⚠️ 阶段 4b 第 2 步起，这条查找顺序只有**一份实现**：
#      app/account_runtime.sticker_prefer_whale()（AccountRuntime.reload_stickers 也用它），
#      否则「import 建的表情库」与「热切建的表情库」会各读一套（又是两套读者）。
# 🔴 多账号（第 3 步）：表情库路径统一走 accounts.paths.resolve("stickers")，不再自己拼 "stickers"。
#    · 有账号 -> 本号私有库（默认空库）；legacy 继承者私有库为空时首次访问自动从旧共享库
#      导入一次（.bootstrap.json source=legacy），之后只读私有层。
#    · 不设 BOT_ACCOUNT 时解析结果就是 BASE_DIR/stickers，与迁移前逐字节相同。
#    · 为什么必须走 resolve：admin/webapp.py 的 _stickers_dir 是**另一个读者**，
#      两边各拼路径就会出现「页面看的是 A 号表情、机器人发的是 B 号表情」。
STICKERS = StickerBook(
    _account_paths.read_path("stickers", base_dir=BASE_DIR,
                             legacy_fallback=_account_paths.sticker_legacy_fallback(CFG, _ACCT)),
    prefer_whale=_account_runtime_mod.sticker_prefer_whale(CFG))

# 读取源：_READER_CFG / _WF_CFG / _WF_KIND 由 _bind_config(CFG) 绑定（依赖表 #2）。
# 下面只负责「按解析结果建启动期通道」—— 通道对象本身属 #6，热切时由 AccountRuntime 新建。
if _WF_KIND == "local":
    # 本地只读：完全不走 Alpha HTTP。data_dir/keys 由 access.reader.reader_settings 解析
    # （账号数据源 > reader.source_database > 微信默认布局）。
    from access import build_reader as _build_reader
    wf = _build_reader(_reader_account_for_local(), CFG, kind="local",
                       base_dir=str(BASE_DIR))
    log.warning("读消息来源：本地只读（%s；不依赖 Alpha）",
                getattr(wf, "data_dir", ""))
elif _WF_KIND == "alpha":
    from legacy_access.alpha_client import AlphaClient
    wf = AlphaClient(_WF_CFG["base_url"], _WF_CFG["token"],
                     poll_interval=float((CFG.get("weflow") or {}).get("poll_interval") or 2.0),
                     self_wxid=str(BOT.get("expected_wxid") or ""))
    wf.set_self_aliases(BOT.get("name_aliases") or [])
    wf = _wrap_reader_fallback(wf)          # 默认原样返回；配置 fallback 才包
    log.warning("读消息来源：Alpha（%s）", _WF_CFG["base_url"])
else:
    wf = WeFlowClient(_WF_CFG["base_url"], _WF_CFG["token"])
    log.warning("读消息来源：WeFlow（%s）", CFG["weflow"]["base_url"])
store = None
# 🔴 多账号（第 3 步）：人设路径也走 accounts.paths.resolve("persona")。
#    · config.<账号>.yaml 里显式写了 persona.file 时仍以它为准（迁移前就是它，显式配置不能被打败）；
#    · 没写时由 resolve 决定：data/persona.<账号id>.md 存在就用它，否则回落 data/persona.md（legacy）；
#    · 不设 BOT_ACCOUNT -> 与迁移前逐字节相同（data/persona.md）。
_persona_file = str((CFG.get("persona") or {}).get("file") or "").strip()
_persona_path = (BASE_DIR / _persona_file) if _persona_file else \
    _account_paths.read_path("persona", base_dir=BASE_DIR)
if _sandbox is not None:
    _persona_path = _sandbox / "persona.md"
brain = Brain(
    # 🔴 task-87：把 behavior 的保留条数注入 brain —— 让「压缩后保留几条」和
    #    「送进 prompt 的窗口几条」**真正同一个数**（以前 brain 写死 [-20:]、这里保留 24，
    #    最旧那 4 条既不在摘要也不在窗口 = 对模型完全不可见）。
    {**CFG["ai"], "summary_keep_messages": BH.get("summary_keep_messages", 28)},
    # 这两个是「出厂默认」：只在新装 / 数据库里没有人设时用来播种。
    # 运行时的真相来源是 data/bot.db（改人设请在 Web 页面改）。
    persona_path=str(_persona_path),   # 唯一来源；账号覆盖可指向各自人设（见上面 resolve 注释）

    kb_dir=str(DEFAULTS_DIR / "knowledge"),
)
# 🔴 任务 B：发送通道的身份名 = accounts.resolve_display_name（display_name > config > id）。
#    以前这里写死 BOT["name"]（config.bot.name）——改了 accounts.json 的显示名，hook 的
#    payload / 手动通道的「[待发送] X」还是旧名（账户改名只联动了一半）。
def resolved_bot_name(cfg=None) -> str:
    """当前进程的机器人显示名（唯一入口；账号上下文 = _ACCT/P_BOT_ACCOUNT）。

    没有账号时 resolve 会回 config.bot.name —— 与迁移前逐字节相同。
    """
    cfg = CFG if cfg is None else cfg
    try:
        from accounts import resolve_display_name
        return resolve_display_name(_ACCT, cfg)
    except Exception:                                            # noqa: BLE001 - 名字不能挡启动
        bot = (cfg or {}).get("bot") if isinstance(cfg, dict) else None
        return str((bot or {}).get("name") or "")


sender = build_sender({**CFG["sender"], "bot_name": resolved_bot_name()},
                      resolved_bot_name())


# ============================================================
# 每个群各自的状态
# ============================================================
class GroupState:
    """一个群的独立状态。聊天记录、去重游标、成员表都互不干扰。"""

    def __init__(self, gid: str, label: str = "", sandbox: bool = False,
                 history_turns: int = None):
        self.gid = gid

        self.alias = (label or "").strip()
        self.label = self.alias or gid
        self.sandbox = sandbox
        # 依赖表 #8：history_turns 仍跟**这个号**走（import 期传 None = 沿用 BH；热切传目标 cfg）。
        # 🔴 2026-12-08（用户拍板）：它**不再用来设 deque 上限** —— 历史不设上限，
        #    压缩失败/重启都不许丢老消息；减少上下文的唯一路径是「压缩成功 -> 并进摘要 -> 弹出」。
        self.history_turns = int(BH["history_turns"] if history_turns is None else history_turns)
        self.history: collections.deque = collections.deque()
        self.last_id = 0                       # REST 消息递增游标
        self.seen: collections.deque = collections.deque(maxlen=2000)
        self.names: dict[str, str] = {}        # wxid -> 显示名
        # ---- 图片：跟着消息走（task-51）----
        # 按**消息 uid** 存图，另记最近消息的顺序 —— 这样「哪张图属于哪条消息」不会再丢。
        # 「连发 3 张再 @」= 这 3 条都在最近 history_n 条里 -> 3 张都带上，不用猜。
        self.image_by_id: dict[str, tuple[float, dict, str]] = {}   # uid -> (ts, raw_msg, sender)
        self.recent_msg_ids: collections.deque = collections.deque(maxlen=IMG_HISTORY_N * 4)
        # ---- 旧的猜测式字段（img.mode=guess 才用；留着是为了能一键退回）----
        self.recent_images: list = []      # [(ts, raw_msg, sender), ...] 最多 IMG_KEEP 条
        self.last_image: tuple[float, dict] | None = None
        # 滚动摘要：短期窗口滑出去的对话压成备忘，存在 kv 表里（重启不丢）
        # 🔴 task-87：摘要是**分段**的（最多 2 段）—— 压缩时只重写最老那段，最近那段原样保留，
        #    治「越压越糊」。summary 是各段拼起来的文本（送 prompt、以及老读者照旧看它）。
        self.summary: str = ""
        self.summary_segs: list[str] = []
        # 🔴 task-98：这条消息**已经触发过回复**了没（按 uid）。
        #    用途：同一条消息的第二份（另一个通道）带来看得懂的触发信息时补一次判断，
        #    但**绝不能**因此回两遍 —— 所以触发过的记在这里。
        self.triggered: dict[str, bool] = {}
        # 🔴 task-114：**冷却期被挡下的消息先排队**（按说话人 -> 最新那一条）。
        #    以前是直接 return 丢掉 —— 用户连发两条（@一条 + 引用一条）只收到一条回复，
        #    感受就是"我引用了它，它不理我"。现在：冷却结束由 poll 循环补回，
        #    同一个人**只留最新一条**（既不刷屏也不吞消息）；有界（见 PENDING_* 常量）。
        # 🔴 2026-11-25：FIFO 列表（按到达顺序）；以前是 dict[speaker]，会让同一人连发时覆盖
        self.pending: list = []
        # 依赖表 #15：**每群**最后一次成功发送的时刻（随 #8 的按号重建换新，不跨号继承）。
        # 账号级窗口（分钟/小时/天）在 AccountLimits 里；这里是群维度的状态。
        self.last_sent_ts: float = 0.0

    def set_group_name(self, name: str) -> None:

        self.label = (name or "").strip() or self.alias or self.gid

    def __repr__(self) -> str:
        tag = "🧪" if self.sandbox else "🏠"
        return f"<{self.label}({tag}) {self.gid}>"


def _load_groups(cfg: dict = None, assets=None) -> dict[str, GroupState]:

    cfg = CFG if cfg is None else cfg
    bot_cfg = cfg.get("bot") if isinstance(cfg.get("bot"), dict) else {}
    bh_cfg = cfg.get("behavior") if isinstance(cfg.get("behavior"), dict) else {}
    history_turns = bh_cfg.get("history_turns", BH["history_turns"])
    if history_turns is None:
        history_turns = BH["history_turns"]
    raw = bot_cfg.get("groups")
    if not raw:
        gid = bot_cfg.get("group_id") or ""
        out = {gid: GroupState(gid, "默认群", False, history_turns)} if gid else {}
    else:
        out = {}
        for g in raw:
            gid = (g.get("id") or "").strip()
            if not gid:
                continue
            out[gid] = GroupState(gid, g.get("label") or "", bool(g.get("sandbox")),
                                  history_turns)
    if assets is not None:
        try:
            extra = assets.read_groups()
        except Exception as exc:                                 # noqa: BLE001 - 私有层坏了不拖垮切号
            log.warning("读取账号私有群列表失败（按配置群列表继续）：%s: %s",
                        type(exc).__name__, exc)
            extra = []
        for item in extra:
            if not isinstance(item, dict):
                continue
            gid = str(item.get("group_id") or "").strip()
            if not gid or item.get("enabled") is False:
                continue
            old = out.get(gid)
            label = item.get("alias")
            if label is None:
                label = item.get("label")
            if label is None:
                label = old.alias if old is not None else ""
            sandbox = bool(item.get("sandbox", old.sandbox if old is not None else False))
            out[gid] = GroupState(gid, str(label or ""), sandbox, history_turns)
    return out


STATES: dict[str, GroupState] = _load_groups()


# ---- 依赖表 #8 / #9：账号态访问器（唯一读法；热切激活换全局引用）----
# 迁移期保留模块全局作为「当前生效值」：import 期/默认启动 = 这里；热切激活时

# ⚠️ 代码里不要再直接读 STATES / SELF_WXID / START_TS（注释/依赖表除外）——
#    直接读会绕过访问器，将来加「运行时优先」逻辑时会漏掉。
def get_states() -> dict:
    """当前生效的群状态表：运行时有自己的一份就用它，否则用模块全局。"""
    rt = _ACCOUNT_RUNTIME
    states = getattr(rt, "states", None) if rt is not None else None
    return states if isinstance(states, dict) else STATES


def get_self_wxid() -> str:

    rt = _ACCOUNT_RUNTIME
    value = str(getattr(rt, "self_wxid", "") or "") if rt is not None else ""
    return value or SELF_WXID


def get_start_ts() -> int:

    rt = _ACCOUNT_RUNTIME
    try:
        value = int(getattr(rt, "start_ts", 0) or 0) if rt is not None else 0
    except (TypeError, ValueError):
        value = 0
    return value or START_TS


def _set_self_wxid(value: str) -> None:
    """启动探测到自身 wxid 时写回（模块全局 + 当前运行时，两个读者同一份）。"""
    global SELF_WXID
    value = str(value or "").strip()
    SELF_WXID = value
    rt = _ACCOUNT_RUNTIME
    if rt is not None:
        try:
            rt.bind_identity(self_wxid=value)
        except Exception:                                    # noqa: BLE001 - 探测写回不能影响主流程
            pass


# 为什么在这里改 GroupState.label：它是**所有日志/展示的唯一出口**（grep st.label 有 49 处）。
# 刷新后改 st.label，日志自动跟随真名；拿不到真名时仍是配置 label，最后回退群 ID。
def _apply_group_name(gid: str, name: str) -> None:
    st = get_states().get(gid)
    if st is not None:
        st.set_group_name(name)


def _apply_all_group_names() -> None:
    for gid, st in get_states().items():
        name = GROUP_NAMES.real_name(gid)
        setter = getattr(st, "set_group_name", None)
        if callable(setter):
            setter(name)
        elif name:
            # 替身/轻量状态对象（测试）没有 setter：只更新展示名，行为与 GroupState 一致
            try:
                st.label = name
            except Exception:                                # noqa: BLE001
                pass


GROUP_NAMES = _group_names.get_resolver()          # 与 webapp 同进程共享同一个实例
GROUP_NAMES.set_labels({gid: st.alias for gid, st in get_states().items()})
GROUP_NAMES.set_on_change(_apply_group_name)
try:
    _GROUP_NAME_REFRESH_SEC = float(BOT.get("group_name_refresh_sec", 300))
except (TypeError, ValueError):
    _GROUP_NAME_REFRESH_SEC = 300.0
if _GROUP_NAME_REFRESH_SEC < 0:                    # 负数按「关闭定期」处理
    _GROUP_NAME_REFRESH_SEC = 0.0
GROUP_NAMES.set_refresh_sec(_GROUP_NAME_REFRESH_SEC)


brain.sandbox_groups = {gid for gid, st in get_states().items() if st.sandbox}

SELF_WXID = ""
START_TS = 0
# 🔴 task-99：比启动时刻还早这么多的消息一律当"启动前的旧消息"跳过。

#     本来 ts 就 > START_TS（START_TS 是**当前账号**开始跑的时刻：默认启动 = 进程启动，
#     热切后 = 新运行时 start()），根本不需要靠宽限来救。
#   · 为什么不能太大：重启前几秒那条消息，上一个进程很可能已经回过了 —— 宽限越大，
#     越容易把"已经回过的旧消息"再回一遍（就是用户这次遇到的毛病）。
#   30 秒 = 足够盖住时钟偏差，又把风险窗口压到最小。
_START_GRACE = 30
# 启动期那份 messages 缓存，最新消息比启动时刻还早这么多 -> 认为它偏旧，起始游标要真读一次
_START_CACHE_FRESH = 60

# 账号级限频（跨群共享）—— 阶段 4b 第 5 步（#15）起状态收进 AccountLimits：
#   · 默认启动 = 进程这份 _ACTIVE_LIMITS（下面三个别名指向它的 deques，行为逐字节不变）；
#   · attach 运行时挂**同一个对象**（计数连续）；

#   ⚠️ 别名只是为了兼容旧读者/测试（USER_LAST["x"]、SENT_MIN.append(...) 仍然有效）；
#      真正的判定只读 _ACTIVE_LIMITS，绝不在两处各维护一份状态。
_ACTIVE_LIMITS = _limits_mod.AccountLimits()
USER_LAST: dict[str, float] = _ACTIVE_LIMITS.user_last
SENT_MIN: collections.deque = _ACTIVE_LIMITS.sent_min
SENT_HOUR: collections.deque = _ACTIVE_LIMITS.sent_hour
SENT_DAY: collections.deque = _ACTIVE_LIMITS.sent_day

LOCK_FILE = (_sandbox or BASE_DIR) / ".bot.lock"


# ============================================================
# 单实例锁
# ============================================================
# ============================================================
# 线上实例 / 测试模式守卫（2026-10-18 测试隔离）
# ============================================================
#: 退出码：测试模式碰线上端口 / 直跑 bot 与线上实例端口冲突
EXIT_TEST_MODE = 5
EXIT_LIVE_CONFLICT = 4


def effective_web_port() -> int:
    """bot 实际会绑的管理台端口（config.yaml web.port，已被 BOT_PORT/BOT_INTERNAL_PORT 覆盖）。"""
    try:
        return int((CFG.get("web") or {}).get("port", 8787))
    except (TypeError, ValueError):
        return 8787


def _web_enabled() -> bool:
    return bool((CFG.get("web") or {}).get("enabled", True))


def assert_test_mode_ports_for_runtime() -> None:
    """WXBOT_TEST=1 时硬性拒绝线上端口 / 线上数据目录（防止子代理误绑、误写）。"""
    if not _live_instance.is_test_mode():
        return
    if not _web_enabled():
        return
    ports = [effective_web_port()]
    raw = (os.environ.get("BOT_INTERNAL_PORT") or "").strip()
    if raw:
        try:
            ports.append(int(raw))
        except ValueError:
            pass
    _live_instance.assert_test_mode_ports(ports, role="app.bot")
    _live_instance.assert_test_data_root(role="app.bot")


def check_live_instance_conflict() -> None:
    """直跑守卫：线上活锁存在且端口冲突 -> 抛 LiveInstanceError（调用方退出，不抢端口）。

    三种冲突：
      1. 要绑的端口就是线上 launcher 的页面入口（8789）；
      2. 要绑线上 bot 内部端口（8799），但本进程不是那个 launcher 拉起的子进程；
      3. 没有活锁（老版本 launcher）但线上端口正被监听 —— 同样拒绝。
    """
    if not _web_enabled():
        return
    port = effective_web_port()
    launched_by = (os.environ.get(_live_instance.LAUNCHED_BY_ENV) or "").strip()
    for item in _live_instance.live_locks_in_scope():
        lock = item.get("lock") or {}
        if not item.get("alive"):
            continue
        pid = int(lock.get("launcher_pid") or 0)
        ext = int(lock.get("external_port") or 0)
        intp = int(lock.get("internal_port") or 0)
        if ext and port == ext:
            raise _live_instance.LiveInstanceError(
                "端口 %d 是线上启动器的页面入口（launcher pid=%d）。直跑 bot 会抢线上端口，"
                "已拒绝启动；请通过启动器启动，或设置 BOT_INTERNAL_PORT 用别的端口。"
                % (port, pid))
        if intp and port == intp:
            expected = "launcher:%d" % pid
            if launched_by != expected:
                raise _live_instance.LiveInstanceError(
                    "端口 %d 是线上 bot 的内部端口（launcher pid=%d，当前标记 %r）。"
                    "不是该启动器拉起的子进程，拒绝抢端口；测试请用随机端口。"
                    % (port, pid, launched_by or "-"))
    if port in _live_instance.PRODUCTION_PORTS and _live_instance.port_in_use(port):
        raise _live_instance.LiveInstanceError(
            "线上端口 %d 正在被监听（没有活锁，可能是旧版 launcher/bot）。"
            "拒绝直跑抢端口；测试请用 run_all_tests.py 或 tests_support.spawn_test_bot()。"
            % port)


def guard_startup_environment() -> None:
    """main() 启动第一道闸：测试模式断言 + 线上实例冲突。"""
    try:
        assert_test_mode_ports_for_runtime()
        check_live_instance_conflict()
    except _live_instance.TestModeViolation as exc:
        log.critical("=" * 56)
        log.critical("  ⛔ %s", exc)
        log.critical("=" * 56)
        sys.exit(EXIT_TEST_MODE)
    except _live_instance.LiveInstanceError as exc:
        log.critical("=" * 56)
        log.critical("  ⛔ %s", exc)
        log.critical("  （没有启动，也没有抢端口；线上实例不受影响）")
        log.critical("=" * 56)
        sys.exit(EXIT_LIVE_CONFLICT)


def acquire_single_instance_lock() -> None:
    if LOCK_FILE.exists():
        try:
            old_pid = int(LOCK_FILE.read_text().strip())
        except Exception:
            old_pid = 0
        if old_pid:
            alive = False
            try:
                if os.name == "nt":
                    import subprocess
                    # 🔴 2026-10-01 修（日志审计发现）：原来是 text=True —— 走**默认编码**，而启动脚本
                    #    设了 PYTHONUTF8=1 -> subprocess 用 UTF-8 解；tasklist 在「PID 不存在」时打的
                    #    是**中文提示**（GBK，首字节 0xd0）-> 解码在**读取线程**里抛 UnicodeDecodeError
                    #    （stderr 里 4 天 6 次线程 traceback），主流程只拿到**空串** -> alive=False。
                    #    也就是说：这条判据在"输出解不开"的任何情况下都会**静默放行** ——
                    #    而放行的代价是「两个机器人同时轮询同一个群 = 群里回两遍」。
                    #    ⭐ 修法：**完全不解码**，在字节上比 PID（PID 一定是 ASCII，对编码免疫）；
                    #       顺手核对镜像名 —— PID 会被回收，光有 PID 不算「机器人还活着」（踩坑 #22）。
                    out = subprocess.run(
                        ["tasklist", "/FI", f"PID eq {old_pid}", "/NH", "/FO", "CSV"],
                        capture_output=True, timeout=10,
                    ).stdout
                    alive = (b'"%d"' % old_pid) in out and b"python" in out.lower()
                else:
                    os.kill(old_pid, 0)
                    alive = True
            except Exception as e:
                # ⚠️ 探测本身失败（tasklist 不在 / 超时）-> **宁可拦住也不放行**：
                #    放行 = 可能重复启动（群里回两遍）；拦住 = 删掉锁文件再启动（下一行日志就教这个）。
                log.warning(f"单实例锁探测失败（按「占用」处理）：{type(e).__name__}: {e}")
                alive = True
            if alive and old_pid != os.getpid():
                log.critical("=" * 56)
                log.critical(f"  ⛔ 已有机器人在运行（PID={old_pid}），拒绝重复启动！")
                log.critical(f"     确认那个进程不在了，就删除锁文件：{LOCK_FILE}")
                log.critical("=" * 56)
                sys.exit(3)
    LOCK_FILE.write_text(str(os.getpid()), encoding="utf-8")
    log.info(f"已获取单实例锁（PID={os.getpid()}）")


def release_lock() -> None:
    try:
        if LOCK_FILE.exists() and LOCK_FILE.read_text().strip() == str(os.getpid()):
            LOCK_FILE.unlink()
    except Exception:
        pass


# ============================================================
# 账号守卫
# ============================================================
_ACTIVE_ACCOUNT = ""

# 只读启动（BOT_USE_SELECTED=1）的进程级状态：

#   _READONLY_GATE    发送闸（每发一次现算账号状态）
#   _WEBAPP_APP       提前建的 FastAPI app（把只读状态挂到 app.state，/api/status 读）
_BOOT_ACCOUNT_ID = ""
_READONLY_GATE = None
_WEBAPP_APP = None


# 启动期"最近消息"缓存：**一次读，三处用**（账号守卫 / 自身 wxid / 起始游标）。

#    原以为瓶颈是"六次串行 HTTP"，改成并发之后**一点没快**（3 个请求：串行 9.25s / 并发 8.91s）
#    —— WeFlow 服务端本身就是**串行处理**的，客户端并发救不了启动。
#    唯一有效的手段是**减少请求次数**：这三件事本来各读一次消息（每群 3 次），现在合成 1 次。
_BOOT_MSG_CACHE: dict[str, dict] = {}


async def _fetch_recent(st: GroupState, limit: int = 80, *, boot: bool = False) -> dict:
    """读一个群的最近消息。boot=True 时走启动期缓存（同一次启动内只真读一次）。"""
    if not boot:
        return await wf.messages(st.gid, limit=limit) or {}
    key = f"{st.gid}|{limit}"
    if key not in _BOOT_MSG_CACHE:
        _BOOT_MSG_CACHE[key] = await wf.messages(st.gid, limit=limit) or {}
    return _BOOT_MSG_CACHE[key]


async def detect_active_account(*, boot: bool = False) -> str:
    """从最近消息里推断微信当前登录的账号（最可靠的证据）。多群**并发**试。

    任务 task-69：各群互不依赖，直接并发；结果按**配置顺序**取第一个命中的（可复现）。
    ⚡ 顺手把**机器人自己的 wxid** 也定下来 —— 判据是同一个（isSend=1 的那条的 senderUsername），
       以前这一步要另外再读一遍消息（probe_self_wxid），现在白捡。
    """
    global _ACTIVE_ACCOUNT
    if not get_states():
        return _ACTIVE_ACCOUNT

    async def probe(st: GroupState):
        try:
            return await _fetch_recent(st, 80, boot=boot)
        except Exception as e:                                   # noqa: BLE001
            log.debug(f"[{st.label}] 推断账号时读消息失败：{e}")
            return None

    results = await asyncio.gather(*(probe(st) for st in get_states().values()),
                                   return_exceptions=True)
    for data in results:
        if not isinstance(data, dict):
            continue
        for m in (data.get("messages") or []):
            if int(m.get("isSend") or 0) == 1:
                who = m.get("senderUsername") or ""
                _ACTIVE_ACCOUNT = who
                if who and not get_self_wxid():
                    _set_self_wxid(who)               # ⚡ 同一份数据，顺手定下自身 wxid
                return _ACTIVE_ACCOUNT
    if not _ACTIVE_ACCOUNT:
        log.warning("推断微信登录账号失败（所有群都读不到自己发的消息）")
    return _ACTIVE_ACCOUNT


def logged_in_account() -> str:

    base = Path(os.environ.get("USERPROFILE", "")) / "xwechat_files" / "all_users" / "login"
    if not base.exists():
        return ""
    best, best_m = "", 0.0
    try:
        for d in base.iterdir():
            f = d / "key_info.db"
            if not d.is_dir() or not f.exists():
                continue
            m = f.stat().st_mtime
            if m > best_m:
                best, best_m = d.name, m
    except OSError:
        return ""
    return best


def weflow_account() -> str:
    # 2026-10-17：alpha 模式下 WeFlow 配置文件已失效（里面还留着旧账号 wxid）→ 跳过该项，
    # 账号由 logged_in_account()（读微信登录密钥库 mtime，最可靠）负责判定。
    if str((CFG.get("weflow") or {}).get("kind") or "").lower() == "alpha":
        return ""
    cfg = Path(os.environ.get("APPDATA", "")) / "weflow" / "WeFlow-config.json"
    if not cfg.exists():
        return ""
    try:
        return (json.loads(cfg.read_text(encoding="utf-8")).get("myWxid") or "").strip()
    except Exception:
        return ""


def _selected_boot_status() -> dict:
    """启动时现算一次 accounts 状态（expected 为空 -> 由 matched/selected 决定进程账号）。"""
    return _readonly_mod.evaluate(_switch_registry_path())


def _live_readonly_gate():
    """当前生效的发送闸（阶段 4b 第 5 步 · #14）。

    优先用已绑定的 gate（热切后它绑的是**目标运行时**，expected 现读 runtime.account_id）；
    没有 gate 但进程有启动账号时按旧口径临时造一个（等价于迁移前行为，供独立台/测试用）。
    返回 None = 本进程没有只读闸（默认启动路径）。
    """
    gate = _READONLY_GATE
    if gate is not None:
        return gate
    if _BOOT_ACCOUNT_ID:
        return _readonly_mod.ReadonlyGate(_switch_registry_path(), _BOOT_ACCOUNT_ID)
    return None


def _selected_live_status() -> dict:
    """运行期状态：按**当前**账号现算（strict：没有账号就永远不放行发送）。

    #14 之后「当前账号」不再是启动时常量：有 gate 就交给它（gate 绑定的 runtime
    在热切后已经指向目标账号），没有就按启动账号兜底（与迁移前逐字节等价）。
    """
    gate = _live_readonly_gate()
    if gate is not None:
        return gate.status()
    return _readonly_mod.evaluate(_switch_registry_path(),
                                  expected_account=_BOOT_ACCOUNT_ID,
                                  strict_expected=True)


def _current_webapp_app():
    """当前进程里的 FastAPI app（预建的 _WEBAPP_APP 优先，否则问 webapp 模块）。"""
    app = _WEBAPP_APP
    if app is not None:
        return app
    try:
        from admin import webapp as _webapp
        return _webapp.current_app()
    except Exception:                                        # noqa: BLE001
        return None


def _publish_readonly_state(status: dict) -> None:
    """把守卫结论挂到 FastAPI app.state（/api/status 会读它做兜底）。"""
    app = _current_webapp_app()
    if app is None:
        return
    try:
        app.state.readonly = bool(status.get("readonly"))
        app.state.readonly_reason = str(status.get("readonly_reason") or "")
        app.state.account_id = str(status.get("account") or "")
        app.state.login_state = str(status.get("login_state") or "")
        # 有本标记 = 本进程走过 BOT_USE_SELECTED 守卫；status 用它决定
        # 「启动时没有账号 -> 后来补了账号也不能凭空放行」。
        app.state.readonly_guard = True
    except Exception as e:                                   # noqa: BLE001
        log.warning("发布只读状态到 webapp 失败（页面仍会现算 accounts）：%s: %s",
                    type(e).__name__, e)


def _arm_readonly_sender(gate=None) -> None:
    """给发送通道包上只读闸（只在 BOT_USE_SELECTED=1 时调用；默认路径不创建）。

    gate 缺省 = 按启动账号新建（迁移前行为）。热切激活会传入**绑定新运行时**的 gate，
    并让同一个包装层 rebind 到新通道（阶段 4b 第 5 步 · #14）：
    「判哪个号」与「真正发消息的通道」必须同时换，否则就是半切换。
    """
    global sender, _READONLY_GATE
    if gate is None:
        gate = _readonly_mod.ReadonlyGate(_switch_registry_path(), _BOOT_ACCOUNT_ID)
    _READONLY_GATE = gate
    if isinstance(sender, _readonly_mod.ReadonlySender):
        sender.rebind(gate=gate)
    else:
        sender = _readonly_mod.ReadonlySender(sender, gate)


def _bind_readonly_gate(gate, inner=None) -> None:

    global _READONLY_GATE, sender
    _READONLY_GATE = gate
    if gate is None:
        return
    new_sender = inner
    if new_sender is None and _ACCOUNT_RUNTIME is not None:
        new_sender = getattr(_ACCOUNT_RUNTIME, "sender", None)
    if isinstance(sender, _readonly_mod.ReadonlySender):
        sender.rebind(inner=new_sender, gate=gate)
    elif new_sender is not None:
        sender = _readonly_mod.ReadonlySender(new_sender, gate)


def _boot_selected_account(verbose: bool = True) -> dict:
    """BOT_USE_SELECTED=1 的启动守卫：能发则 ready 启动，不能发则**只读启动**（绝不 exit）。

    与旧守卫的区别（也是本步的全部诉求）：
      · 旧：登录号 != config.expected_wxid -> sys.exit(2)，整台机器人连历史都看不了；
      · 新：登录号匹配 accounts 里任一账号 -> ready；否则选定 selected/第一个可用账号，
        进程继续起（reader/检索/网页都活着），发送闸自动拒绝。
    """
    global _BOOT_ACCOUNT_ID
    try:
        status = _selected_boot_status()
    except Exception as e:                                   # noqa: BLE001
        # 守卫自己坏了也不能把启动带走：按"只读 + 无账号"处理，发送一律拒绝。
        log.warning("只读守卫探测异常（按只读启动）：%s: %s", type(e).__name__, e)
        status = {
            "login_state": "locked", "readonly": True,
            "readonly_reason": "guard_error", "account": "",
            "account_state": "", "account_error": "guard_error",
            "logged_in": "", "login_account": "", "selected": "",
            "accounts_count": 0,
        }

    _BOOT_ACCOUNT_ID = str(status.get("account") or "")
    _publish_readonly_state(status)
    _arm_readonly_sender()

    if not status.get("readonly"):
        log.info("✅ 账号检查通过（BOT_USE_SELECTED=1，账号=%s，登录=%s）",
                 _BOOT_ACCOUNT_ID or "-", status.get("logged_in") or "-")
        return status

    if verbose:
        log.warning("=" * 64)
        log.warning("  ⚠️ 只读模式启动：%s",
                    _readonly_mod.describe(status))
        log.warning("  · 微信登录：%s", status.get("logged_in") or "（未探测到）")
        log.warning("  · 进程账号：%s（state=%s，启动前选中：%s）",
                    _BOOT_ACCOUNT_ID or "（无）",
                    status.get("account_state") or "-",
                    status.get("selected") or "-")
        log.warning("  · 能读：历史 / 检索 / 管理页面照常；不能发：发送通道已挂只读闸")
        log.warning("  · 恢复：登录进程账号（%s）后自动恢复发送；换号请走页面切号 + 重启",
                    _BOOT_ACCOUNT_ID or "（无）")
        log.warning("=" * 64)
    return status


def _account_check(verbose: bool) -> bool:
    """⚠️ 不要用"哪个账号 DB 最近被改"判断 —— WeFlow 打开某个库也会改它的 .db-shm，会误报。

    BOT_USE_SELECTED=1 时改走 accounts 分级判定（只读不再等于退出）：
    返回 False 只表示"当前不允许发送"（account_still_ok 会暂停回复），
    启动阶段由 check_account 区分 ready / 只读，不会 sys.exit。
    """
    if _bot_use_selected():
        status = _selected_live_status()
        if not status.get("readonly"):
            return True
        if verbose:
            log.warning("账号守卫：只读（%s）；进程账号=%s，登录=%s",
                        _readonly_mod.describe(status),
                        status.get("account") or "-",
                        status.get("logged_in") or "（未登录）")
        return False

    expected = (BOT.get("expected_wxid") or "").strip()
    if not expected:
        if verbose:
            log.warning("未配置 bot.expected_wxid，跳过账号检查（不推荐）")
        return True

    login_acc = logged_in_account()      # ⭐ 最可靠：微信登录记录
    wx_acc = _ACTIVE_ACCOUNT             # 最近自己发的消息（来自 WeFlow）
    wf_acc = weflow_account()            # WeFlow 在读哪个库
    if verbose:
        log.info(f"微信登录的是   = {login_acc or '（读不到）'}   ← 以此为准")
        log.info(f"最近自己发的   = {wx_acc or '（读不到）'}")
        log.info(f"WeFlow 读取的  = {wf_acc or '（读不到）'}")
        log.info(f"期望的机器人   = {expected}（小号）")

    bad = []
    if login_acc and not login_acc.startswith(expected):
        bad.append(("微信登录", login_acc))
    if wx_acc and not wx_acc.startswith(expected):
        bad.append(("最近自己发的消息", wx_acc))
    if wf_acc and not wf_acc.startswith(expected):
        bad.append(("WeFlow 读取", wf_acc))
    if bad:
        if verbose:
            log.critical("=" * 60)
            log.critical("  ⛔ 账号不匹配，拒绝启动！")
            for name, acc in bad:
                log.critical(f"     {name} 用的是：{acc}")
            log.critical(f"     应该是      ：{expected}（小号）")
            log.critical("  ⚠️ 微信登录哪个号，hook 就以哪个号发消息！")
            log.critical("=" * 60)
        return False
    return True


async def check_account() -> None:
    if _bot_use_selected():
        # 只读降级只在开关打开时启用；不设 BOT_USE_SELECTED 时下面那条 exit 2 一个字不变。
        # 先做守卫（只读盘 accounts.json + 登录密钥库，毫秒级）再读 WeFlow：
        # 这样网页一打开就能看到「只读（未登录）」，不用等 WeFlow 探测（可能几秒）。
        _boot_selected_account(verbose=True)
        await detect_active_account(boot=True)  # boot=True：这次读的消息后面还要复用
        return
    await detect_active_account(boot=True)      # boot=True：这次读的消息后面还要复用
    if not _account_check(verbose=True):
        sys.exit(2)
    log.info("✅ 账号检查通过")


_LAST_ACCT_CHECK = 0.0


async def account_still_ok(interval: float = 60.0) -> bool:
    """周期性复查。WeFlow 切到别的号时返回 False -> 暂停发送；切回来自动恢复。

    BOT_USE_SELECTED=1：判据换成 accounts（登录号 + 账号 state），不再看 WeFlow 的
    expected_wxid —— 否则 selected 号与 config.yaml 不一致时，明明 ready 也会被旧守卫
    每分钟拦一次。只读启动时这里返回 False（回复链路在调模型前就停，省 token），
    发送闸仍然独立再拦一次（纵深防御）。
    """
    global _LAST_ACCT_CHECK
    now = time.time()
    if now - _LAST_ACCT_CHECK < interval:
        return True
    _LAST_ACCT_CHECK = now
    if _bot_use_selected():
        status = _selected_live_status()
        if status.get("readonly"):
            log.warning("⛔ 账号不可发（%s），暂停回复；恢复到进程账号后自动继续",
                        _readonly_mod.describe(status))
            return False
        return True
    await detect_active_account()
    if not _account_check(verbose=False):
        log.warning("⛔ 检测到账号不对（比如 WeFlow 切到了大号），暂停发送；切回来会自动恢复")
        return False
    return True


# ============================================================
# 消息归一化
# ============================================================
def normalize(msg: dict) -> dict:
    if msg.get("event") == "message.new":
        src = msg.get("sourceName") or ""

        return {
            # 🔴 task-89：uid 在 handle 里按**内容指纹**算（两个通道必须一致，否则去重失效）。 chan_uid 只用来记日志/排查（rawid 与 localId 是两套编号，不能互相换算）。
            "uid": "",
            "chan_uid": f"sse:{msg.get('rawid')}",
            "via": "sse",

            #      groupName / rawid / sessionId / sessionType / sourceName / timestamp -> 所以 "localType": 1（**一律当文字**）是**必要的兜底**，不是偷懒也不是漏改。

            #       两副本靠**内容指纹**去重（日志里的「同一条消息两个通道都到了」）。

            #       文字（内容就是 `[表情]` / `[图片]` 这种占位符）—— 观察到的一直是轮询先到。
            #    📌 想复核：再订阅一次 /api/v1/push/messages 看字段清单（只读，别写东西）。
            "localType": 1,
            "content": msg.get("content") or "",
            "sender": src,
            "is_own": src in _SELF_NAMES,
            "sessionId": msg.get("sessionId") or "",
            "ts": int(msg.get("timestamp") or 0),
            "textlike": True,
        }

    sender_wxid = msg.get("senderUsername") or ""
    lt = int(msg.get("localType") or 0)
    # ⚠️ 引用消息的 localType 是 (57 << 32) | 49，不是 1，必须用 wf.is_text()
    # ⚠️ 运行时消息用 live: 前缀，**不能沿用导入数据的 rest:**

    #    localId 是另起一套编号（119、120、121…）。两套编号撞在一起 ->
    #    新消息要写的 rest:124 已经被导入的老消息占了 ->
    #    INSERT OR IGNORE 静默跳过 -> **群里所有新消息都没存进去**，
    #    只有机器人自己的回复（uid 是 bot:<群>:<毫秒>）活了下来。
    #    症状：网页「最近消息」里只剩机器人自己的话。
    return {
        "uid": "",                                   # 同上：handle 里按内容指纹算
        "chan_uid": f"live:{msg.get('localId')}",
        "via": "live",
        "localType": lt,
        "textlike": wf.is_text(msg),
        "content": msg.get("content") or "",
        "sender": sender_wxid,
        "is_own": int(msg.get("isSend") or 0) == 1,
        "sessionId": "",
        "ts": int(msg.get("createTime") or 0),
        "_raw": msg,
    }


def looks_triggering(msg: dict, raw_msg: dict | None) -> bool:

    content = (msg.get("content") or "").strip()
    if content and wf.parse_mention(content, NAMES) is not None:
        return True
    if get_self_wxid() and raw_msg and wf.quoted_sender(raw_msg) == get_self_wxid():
        return True
    return False


def index_message(st: GroupState, msg: dict, raw_msg: dict | None = None) -> None:

    uid = str(msg.get("uid") or "").strip()
    if not uid or msg.get("is_own"):
        return
    st.recent_msg_ids.append(uid)
    if not is_image(msg) or not raw_msg:
        return
    sender = str(msg.get("sender") or "")
    if IMG_SELF_EXCLUDE and get_self_wxid() and sender == get_self_wxid():
        return
    ts = float(msg.get("ts") or time.time())
    st.image_by_id[uid] = (ts, raw_msg, sender)
    # 别让字典无限长大：超过 3 倍时间窗的老图直接扔掉（选择逻辑只看时间窗，留太久没意义）。
    # ⚠️ 现在**不能**只按"还在不在 recent_msg_ids 里"裁 —— 那个 deque 只有 IMG_HISTORY_N*4 长，
    #    群里刷屏时会把提问人几分钟前刚发的图挤掉，变成"发过图却看不到"。
    cutoff = time.time() - max(IMG_ASKER_WINDOW, 60) * 3
    if len(st.image_by_id) > st.recent_msg_ids.maxlen:
        for k in [k for k, v in st.image_by_id.items() if float(v[0]) < cutoff]:
            st.image_by_id.pop(k, None)


def remember(st: GroupState, msg: dict, raw_msg: dict | None = None) -> None:

    index_message(st, msg, raw_msg)
    if store is None:
        return
    content = (msg.get("content") or "").strip()
    if not content:
        return
    # ⚠️ 跳过"自己发的"：机器人回复在 _send() 里已经存过一次了。
    #    不跳的话，下一轮轮询会把这条从 WeFlow 读回来**再存一遍** ——

    #    （群里其实只发了一条，是库里重复。）📌 判据与 handle 那道硬拦同源（selfmsg.is_own）。
    if selfmsg.is_own(msg, st.gid):
        return
    try:
        ok = store.add_message(st.gid, {
            "uid": msg.get("uid"),
            "localType": msg.get("localType"),
            "textlike": bool(msg.get("textlike")),
            "content": content,
            "sender": msg.get("sender") or "",
            "speaker": display_name(msg.get("sender") or "", st.names),
            "is_own": bool(msg.get("is_own")),
            "ts": int(msg.get("ts") or 0),
        })
        # ⚠️ add_message 撞 uid 时**返回 False 而不抛异常**（用的是 INSERT OR IGNORE）。
        #    以前这里不检查返回值 —— 结果 uid 撞车时群里所有消息被静默丢掉，
        #    查了半天才发现。**以后再遇到"消息没进库"先看这条日志。**
        if not ok:
            log.warning(f"[{st.label}] ⚠️ 消息没入库（uid 重复？）uid={msg.get('uid')} "
                        f"{(content or '')[:30]}")
    except Exception as e:
        log.warning(f"消息入库失败（不影响回复）：{e}")


# ============================================================
# 限频 / 静默
# ============================================================
def in_quiet_hours() -> bool:
    qh = BH.get("quiet_hours")
    if not qh or len(qh) != 2:
        return False
    now = datetime.now().strftime("%H:%M")
    start, end = qh
    return (start <= now or now < end) if start > end else (start <= now < end)


def _bind_limits(limits) -> None:

    global _ACTIVE_LIMITS, USER_LAST, SENT_MIN, SENT_HOUR, SENT_DAY
    if limits is None:
        limits = _limits_mod.AccountLimits()
    _ACTIVE_LIMITS = limits
    USER_LAST = limits.user_last
    SENT_MIN = limits.sent_min
    SENT_HOUR = limits.sent_hour
    SENT_DAY = limits.sent_day


def rate_ok() -> bool:
    """账号级限频（跨群共享）：状态在 _ACTIVE_LIMITS（每运行时一份，见 app/limits.py）。"""
    return _ACTIVE_LIMITS.rate_ok(BH, logger=log)


def mark_sent(speaker: str = "", st=None) -> None:

    now = _ACTIVE_LIMITS.mark_sent(speaker)
    if st is not None:
        try:
            st.last_sent_ts = now
        except Exception:                                    # noqa: BLE001 - 替身状态对象
            pass


# 🔴 task-114：冷却期排队的上限（有界，绝不无限涨）
PENDING_MAX = 50          # 一个群最多同时排多少条（有界，绝不无限涨）
PENDING_TTL = 20.0        # 排了 20 秒还没轮到就丢掉（触发消息已不再排队，见 turn_gate）


def _cooling_left(speaker: str) -> float:
    """冷却还剩几秒（<=0 = 可以回）。**不记日志** —— 给"能不能补回"的判断用。"""
    return _ACTIVE_LIMITS.cooling_left(speaker, BH.get("per_user_cooldown", 3))


def user_cooling(speaker: str) -> bool:
    left = _cooling_left(speaker)
    if left > 0:
        log.info(f"[{speaker}] 刚回过，冷却中（还剩 {left:.0f} 秒），跳过")
        return True
    return False


def _stash_pending(st: "GroupState", speaker: str, msg: dict, raw_msg, question: str) -> None:
    """排队（FIFO，按到达顺序）。

    🔴 2026-11-25（用户定）：**触发消息（@/引用）不再走这条路** —— 它们直接进群串行队列，
    严格按到达顺序回。这里只兜「非触发 + 冷却期」的消息，且**不许按人覆盖**：
    以前是 dict[speaker]，同一个人连发时只留最后一条 —— 顺序就是这么丢的。
    """
    now = time.time()
    st.pending = [p for p in list(st.pending)
                  if now - float((p or {}).get("at") or 0) <= PENDING_TTL]
    st.pending.append({"speaker": speaker, "msg": msg, "raw": raw_msg,
                       "question": question, "at": now})
    if len(st.pending) > PENDING_MAX:
        st.pending = st.pending[-PENDING_MAX:]     # 有界：超了丢最早的
    log.info(f"[{st.label}] ⏳ {speaker} 冷却中 -> 排队（第 {len(st.pending)} 条，按到达顺序补回）")


async def process_pending(st: "GroupState") -> int:
    """把排队的那几条**按到达顺序**补回来。返回这一轮补回了几条。

    ⚠️ 四条纪律：
      1. 冷却没结束 -> **break**（队首没到点就整队等，不许越位 —— 这就是顺序）；
      2. 处理前先从队首摘掉 -> 绝不会重复处理；
      3. 走 handle(force=True)：跳过 seen 去重和游标，但**不再入库**（那条早就存过了）；
      4. 超过 PENDING_TTL 的直接丢（回也过时了），日志留痕。
    """
    if not st.pending:
        return 0
    if not BH.get("pending_after_cooldown", True):
        st.pending.clear()                            # 开关关掉 = 老行为（丢掉）
        return 0
    done = 0
    now = time.time()
    while st.pending:
        item = st.pending[0]
        speaker = str((item or {}).get("speaker") or "")
        if now - float((item or {}).get("at") or 0) > PENDING_TTL:
            st.pending.pop(0)
            log.info(f"[{st.label}] ⏭️ 排队太久（> {PENDING_TTL:.0f}s），丢掉："
                     f"{(item.get('question') or '')[:24]}")
            continue
        if speaker and _cooling_left(speaker) > 0:
            break                                     # 队首还没到点 -> 整队等（保顺序）
        st.pending.pop(0)                             # ⚠️ 先摘下来：绝不重复处理
        try:
            log.info(f"[{st.label}] ▶️ 按顺序补回 {speaker} 那条："
                     f"{(item.get('question') or '')[:24]}")
            await handle(item.get("raw"), st.gid, force=True)
            done += 1
        except Exception as e:                        # noqa: BLE001
            log.warning(f"[{st.label}] 补回排队消息失败（丢掉这一条）：{e}")
    return done


# ============================================================
# 图片
# ============================================================
# IMG_KEEP / IMG_HISTORY_N 现在由 config.yaml 的 img 段驱动，
# 定义在文件顶部（GroupState 要用它们）。这里不再硬编码。


#   却被当成"在问图"——因为配置里的 image_cue_words 有「这个/什么/文字/内容」这类**宽词**，
#   命中后就把提问人 30 秒内发过的旧图翻出来；那张图取不到 -> 提示模型「用户引用了图片但没取到」
#   -> 模型回答"图又被系统吞了"，用户一脸问号（他引用的明明是文字）。
# 修法：判断"引用文字时是不是在问图"只认**确实在说图**的词；宽词仍留给 guess 模式的
#   历史兜底路径（recent_image_from_weflow 自己读 BH.image_cue_words），不参与这个判断。
_IMG_STRONG_CUES = ("图", "照片", "截图", "表情", "动图", "视频", "表情包", "这张")


def _cue_hit(question: str) -> bool:

    q = str(question or "")
    return any(c and c in q for c in _IMG_STRONG_CUES)


def describe_image_sources(raws: list, names: dict | None = None, *, asker: str = "",
                           asker_wxid: str = "", quoted_ids: set | None = None) -> str:
    """拼一句「这些图是谁发的」交给模型。没有图时返回空串。

    🔴 为什么必须要有（用户提的真 bug，task-74）：
       有人**引用机器人自己刚发的表情包**问「你发这个啥意思」时，原来的 prompt 是
           「提问人：你发这个啥意思」 + [图片]
       —— **模型不知道图是自己发的**，很容易当成提问人发的，然后答非所问。
       （发送者信息本来就在 raw_msg 里（senderUsername），只是传 (bytes, mime) 给 brain 时丢了；
         这里把它捡回来。图是自己发的、还是别人发的、还是提问人刚发的，判据都在这。）

    三种来源：
      ① 机器人自己发的（SELF_WXID）-> 「你自己刚发出去的表情包」（被引用时补一句"对方引用了它"）
      ② 提问人自己刚发的            -> 「<提问人> 刚发的」
      ③ 别人发的                    -> 「<那个人> 发的」
    """
    if not raws:
        return ""
    qids = quoted_ids or set()
    names = names or {}
    # ⚠️ 自己的 wxid 有**两个**来源，缺一不可：
    #    · SELF_WXID：启动时探测出来的（最权威）
    #    · bot.expected_wxid：config 里写死的那个 —— 账号守卫本来就按它卡，
    #      所以"是不是我"拿它判定同样可靠。


    self_ids = {x for x in (get_self_wxid(), str(BOT.get("expected_wxid") or "").strip()) if x}
    parts: list[str] = []
    for r in raws:
        sender = str((r or {}).get("senderUsername") or "")
        is_quoted = _msg_id(r) in qids
        tail = "（对方引用了它）" if is_quoted else ""
        if sender and sender in self_ids:
            parts.append("你自己刚发出去的表情包" + tail)
        elif _is_asker(sender, asker, asker_wxid, names):
            parts.append((f"{asker} 刚发的" if asker else "提问人刚发的") + tail)
        else:
            who = display_name(sender, names) or "群里某个人"
            parts.append(f"{who} 发的" + tail)
    if len(parts) == 1:
        return f"【图片说明】{parts[0]}"
    return "【图片说明】" + "；".join(f"{i}. {p}" for i, p in enumerate(parts, 1))


def pick_adjacent_full_text(msgs, *, asker: str = '', asker_wxid: str = '',
                            names: dict | None = None, now: float | None = None,
                            keep: int | None = None, window: float | None = None,
                            min_chars: int | None = None, lookback: int | None = None,
                            question: str = '') -> list[dict]:
    """兼容入口：实现已下沉 chat/adjacent.py（注入提问人判据与本文件的默认常量）。"""
    return _pick_adjacent_impl(
        msgs, is_asker=_is_asker, asker=asker, asker_wxid=asker_wxid, names=names,
        now=now,
        keep=ADJ_KEEP if keep is None else keep,
        window=ADJ_WINDOW if window is None else window,
        min_chars=ADJ_MIN_CHARS if min_chars is None else min_chars,
        lookback=ADJ_LOOKBACK if lookback is None else lookback,
        question=question)


def pick_images_for_turn(st: GroupState, question: str = '', *, asker: str = '',
                         asker_wxid: str = "", quote_text: str = "",
                         explicit: list | None = None, keep: int | None = None,
                         now: float | None = None,
                         cue_text: str | None = None,
                         since: float | None = None,
                         allow_stickers: bool = False,
                         window: float | None = None) -> tuple[list, str]:

    # 没显式传就**现读**网页设置（与时间窗同一个口径）；显式传的（测试/特殊调用）优先。
    keep = _img_keep() if keep is None else max(1, int(keep))
    now = time.time() if now is None else float(now)
    _since = 0.0 if since is None else float(since)

    if explicit:
        return list(explicit)[-keep:], "本条就是图 / 明确引用了那张图"

    # 🔴 task-139②：**别只靠"quote_text 非空"就断定引用的是文字** —— 上游给的是占位符时
    #    （[动画表情] 这类）根本不该走这条路。这里再兜一道（判据与 quoted_context 共用）。
    # 2026-10-27：引用文字就是引用文字，不再用关键词猜“用户是不是其实想问图”。
    # 要看图 -> 引用那张图，或当前直接发图；这样不依赖正则/关键词，也不会把旧图翻出来。
    if quote_text and not is_media_placeholder(quote_text):
        return [], "引用的是文字 → 不带图（要看图请引用图或直接发图）"

    # 2026-12-06：窗口改成「每轮现读」（网页可调），调用方也可显式传 window（测试用）。
    #   读不到 kv / 配置坏了都退回配置里的值，绝不影响回复。
    if window is None:
        try:
            window = _img_window()
        except Exception:                                    # noqa: BLE001
            window = IMG_ASKER_WINDOW
    window = float(window)
    if window <= 0:
        # 网页把窗口设成 0 = **关闭自动带图**（只保留「当前消息就是图 / 明确引用图」这两条路）。
        # ⚠️ 必须显式返回：下面那句判据是「window > 0 且 超时 -> 跳过」，

        return [], "图片跟随已关闭（设置里把秒数设成 0）→ 只带当前图/引用图"
    mine: list[tuple[float, dict]] = []
    _old_after_since = 0
    for _uid, item in st.image_by_id.items():
        try:
            ts, raw, sender = item
        except (TypeError, ValueError):
            continue
        if IMG_SELF_EXCLUDE and get_self_wxid() and sender == get_self_wxid():
            continue
        if window > 0 and now - float(ts) > window:
            continue                       # 超出时间窗 -> 不算"刚发的"
        if not _is_asker(sender, asker, asker_wxid, st.names):
            continue                       # 🔴 不是提问人自己发的 -> 一律不带
        if is_sticker(raw) and not allow_stickers:
            continue                       # 表情包默认不自动带（除非 explicit/明确问表情）
        if _since > 0 and float(ts) <= _since:
            _old_after_since += 1
            continue                       # 上一轮已经看过的旧图，不跨轮重复带
        mine.append((float(ts), raw))
    if mine:
        mine.sort(key=lambda x: x[0])
        mins = (now - mine[0][0]) / 60.0
        reason = f"提问人自己发过 {len(mine)} 张（{mins:.1f} 分钟前）"
        if _since > 0:
            reason += "；只看上一回复之后的新图"
        return ([r for _t, r in mine[-keep:]], reason)
    if _old_after_since:
        return [], "上一回复之后没有新图（旧图不跨轮重复带）→ 不带"
    if asker or asker_wxid:
        return [], "提问人自己没发过图（别人的图不当话题）→ 不带"
    return [], "没引用图片、也判断不出提问人 → 不带"


async def images_from_weflow_history(st: GroupState, limit: int | None = None, *,
                                      asker: str = "", asker_wxid: str = "",
                                      since: float | None = None,
                                      allow_stickers: bool = False) -> list[dict]:
    """内存里没有图时（刚重启过），回 WeFlow 把**提问人自己刚发的图**捞出来。

    跟内存那条路**同一套规则**（task-59：发图人 == 提问人 + 时间窗），所以重启前后行为一致。
    顺便把**所有**图片补进 st 的索引（索引是忠实记录），选谁交给 pick_images_for_turn。
    ⚠️ 返回的只是"提问人自己的那几张"，别人的图不返回 —— 别在这里放宽。
    """
    limit = IMG_HISTORY_N if limit is None else max(1, int(limit))
    try:
        d = await wf.messages(st.gid, limit=limit)
    except Exception as e:
        log.warning(f"回查图片失败（不影响回复）：{e}")
        return []
    out: list[dict] = []
    now = time.time()
    _since = 0.0 if since is None else float(since)
    try:
        _win = _img_window()             # 与内存路径同一个窗口（网页可调，每轮现读）
    except Exception:                    # noqa: BLE001
        _win = IMG_ASKER_WINDOW
    for m in reversed(list(d.get("messages") or [])):      # 接口给的是新->旧，转成旧->新
        if int(m.get("localType") or 0) not in (3, 47):     # 图片 + 表情包
            continue
        if is_sticker(m) and not allow_stickers:
            continue                       # 表情包默认不回查/不自动带
        raw_sender = m.get("senderUsername") or ""
        if IMG_SELF_EXCLUDE and get_self_wxid() and raw_sender == get_self_wxid():
            continue
        ts = float(m.get("createTime") or now)
        uid = f"wf:{m.get('localId')}"
        st.image_by_id[uid] = (ts, m, raw_sender)           # 索引里存 **wxid**，比对才可靠
        st.recent_msg_ids.append(uid)
        # 🔴 跟选图规则保持一致：只认**提问人自己**刚发的（别人的图不当话题）
        if _win > 0 and now - ts > _win:
            continue
        if _since > 0 and ts <= _since:
            continue                       # 与内存路径同一跨轮边界
        if not _is_asker(raw_sender, asker, asker_wxid, st.names):
            continue
        out.append(m)
    if out:
        log.info(f"🖼️ 内存里没有图，回 WeFlow 在最近 {limit} 条里找到提问人自己发的 {len(out)} 张")
    return out[-IMG_KEEP:]


def compress_image(data: bytes, mime: str = "image/jpeg", *,
                   max_bytes: int | None = None, max_dim: int | None = None,
                   quality: int | None = None) -> tuple[bytes, str, bool]:
    """兼容入口：实现已下沉 chat/images.py；这里只把 config.yaml 的常量注入。"""
    return _compress_image_impl(
        data, mime, enabled=IMG_COMPRESS,
        max_bytes=IMG_COMPRESS_MAX_BYTES if max_bytes is None else int(max_bytes),
        max_dim=IMG_COMPRESS_MAX_DIM if max_dim is None else int(max_dim),
        quality=IMG_COMPRESS_QUALITY if quality is None else int(quality),
        log=log)


def prepare_image_for_model(data: bytes, mime: str = "image/jpeg") -> tuple[bytes, str]:
    """兼容入口：实现已下沉 chat/images.py。"""
    return _prepare_image_impl(
        data, mime, enabled=IMG_COMPRESS,
        max_bytes=IMG_COMPRESS_MAX_BYTES, max_dim=IMG_COMPRESS_MAX_DIM,
        quality=IMG_COMPRESS_QUALITY, log=log)


def note_recent_image(st: GroupState, raw_msg: dict, sender: str = "") -> None:
    """[guess 模式] 记下"最近一张图"（其实是个小队列，最多 IMG_KEEP 张）。"""
    st.last_image = (time.time(), raw_msg, sender)
    st.recent_images.append((time.time(), raw_msg, sender))
    del st.recent_images[:-IMG_KEEP]          # 只留最近 IMG_KEEP 张


def recent_image_if_asked(st: GroupState, question: str, asker: str = "") -> list:

    now = time.time()
    asker_window = float(BH.get("image_asker_window_seconds", 30))
    cue_window = float(BH.get("image_lookback_seconds", 120))
    keep = max(asker_window, cue_window)
    # 先清掉过期的
    st.recent_images = [x for x in st.recent_images if now - x[0] <= keep]
    if st.recent_images:
        st.last_image = st.recent_images[-1]
    else:
        st.last_image = None
        return []

    mine = [x for x in st.recent_images if asker and x[2] == asker and now - x[0] <= asker_window]
    if mine:
        pick, why = mine[-IMG_KEEP:], "发图的人就是提问的人"
    else:
        cues = BH.get("image_cue_words") or []
        if not any(c and c in question for c in cues):
            return []
        recent = [x for x in st.recent_images if now - x[0] <= cue_window]
        if not recent:
            return []
        pick, why = recent[-1:], "问题里提到看图"      # 只带最近一张
    log.info(f"🖼️ 带上 {len(pick)} 张图（{why}，最近一张 {int(now - pick[-1][0])} 秒前）")
    return [raw for _, raw, _ in pick]


# 引用图片的 XML 里 md5="..."（微信 .dat 的索引键）
_QUOTE_IMG_MD5_RE = re.compile(r'md5="([0-9a-f]{32})"', re.I)


async def _find_quoted_message(st, mid: str, *, image_only: bool = True):
    """按 serverId 在最近 200 条里找回被引用的那条消息（引用图取图/X 用）。

    找不到 / 接口失败都返回 None（不抛，不影响回复）；image_only=True 时只认
    图片/表情消息（localType 3/47）。
    """
    mid = str(mid or "").strip()
    if not mid:
        return None
    try:
        d = await wf.messages(st.gid, limit=200)
    except Exception as e:                             # noqa: BLE001
        log.warning(f"找引用消息失败（不影响回复）：{e}")
        return None
    for m in (d.get("messages") or []):
        if str(m.get("serverId") or "") != mid:
            continue
        if image_only and int(m.get("localType") or 0) not in (3, 47):
            continue
        return m
    return None


async def quoted_image(st: GroupState, raw_msg: dict) -> dict | None:

    quote = raw_msg.get("quote") or {}
    if not isinstance(quote, dict) or not quote:
        # type=57 appmsg 的引用图藏在 refermsg 里，没有顶层 quote；先归一。
        try:
            from chat.media import quote_from_appmsg
            quote = quote_from_appmsg(raw_msg.get("content") or "") or {}
        except Exception:                                  # noqa: BLE001
            quote = {}
    if not isinstance(quote, dict):
        return None
    qcontent = str(quote.get("content") or "").strip()
    # 2026-10-18：本地流的「引用图片」quote.content 是**整段 XML**（<msg><img md5="...">），

    # 从 XML 里抠 md5，直接构造一条"图片消息"交给取图链路。
    _raw_q = qcontent.replace("&lt;", "<").replace("&gt;", ">")
    if "<img" in _raw_q:
        _mm = _QUOTE_IMG_MD5_RE.search(_raw_q)
        if _mm:
            _qmd5 = _mm.group(1).lower()
            # 2026-10-19：wxgf 图的 XML md5 是**原图** md5，本地 .dat 解密出的是 HEVC
            # 容器（md5 不同）-> 带 hevc_mid_size（= 解密后字节数）给取图链路做尺寸兜底。
            _hints = {}
            for _attr in ("hevc_mid_size", "hevc_size"):
                _m2 = re.search(_attr + r'="(\d+)"', _raw_q)
                if _m2:
                    _hints[_attr] = int(_m2.group(1))
            _mid = str(quote.get("platformMessageId") or "").strip()
            log.info(f"🖼️ 引用的是一张图（XML 形态，md5={_qmd5[:8]}…）-> 按 md5 取图"
                     + (f"（id={_mid[:14]}…）" if _mid else ""))
            # 2026-10-19：XML 分支原来直接返回**只有 md5 的假消息**，丢掉了 platformMessageId。
            # 先按 serverId 把原图消息找回来 —— 拿到 localId 后 WeFlow 的 media=1 兜底才可用。
            _found = await _find_quoted_message(st, _mid)
            if _found is not None:
                log.info(f"🖼️ 引用消息里引用的图片找到了（按 id={_mid[:14]}…）")
                out = dict(_found)
                out.setdefault("sender", str(quote.get("sender") or ""))
                out["content"] = qcontent
                out["md5"] = _qmd5
                out.update(_hints)
                # 补上群 ID：本地 .dat 不在时，fetch_image 的 media=1 回查
                # 不能靠 localId 猜会话（WeFlow 的 localId 只在会话内唯一）。
                out["talker"] = str(getattr(st, "gid", "") or "")
                return out
            return {"md5": _qmd5, "localType": 3,
                    "sender": str(quote.get("sender") or ""),
                    "content": qcontent, "serverId": _mid, **_hints,
                    "talker": str(getattr(st, "gid", "") or "")}
        return None
    if not is_media_placeholder(qcontent):
        return None                    # 🔴 task-139：同一套判据（原来是白名单，漏 [动画表情]）
    mid = str(quote.get("platformMessageId") or "").strip()
    if not mid:
        return None
    m = await _find_quoted_message(st, mid)
    if m is not None:
        who = display_name(str(quote.get("sender") or ""), st.names)
        log.info(f"🖼️ 引用消息里引用的图片找到了（{who} 发的那张，id={mid[:14]}…）")
        return m
    log.info(f"🖼️ 引用了图（{qcontent}）但按 id 没捞到（可能超出 200 条窗口）")
    return None


async def recent_image_from_weflow(st: GroupState, question: str, asker: str = "",
                                   asker_wxid: str = "") -> dict | None:

    cues = BH.get("image_cue_words") or []
    if not any(c and c in question for c in cues):
        return None
    try:
        d = await wf.messages(st.gid, limit=15)
    except Exception as e:
        log.warning(f"回查图片失败（不影响回复）：{e}")
        return None
    # ⚠️ 兜底值跟 bot.py:1203 和 config.yaml:357（都是 120）对齐 —— 同一个键在同一个文件里
    #    原来写了两个兜底（120 / 180），缺键时行为取决于走哪条路（2026-10-01 一致性审计抓到）
    lookback = float(BH.get("image_lookback_seconds", 120))
    now = time.time()
    # ⚠️ 判据必须跟内存那条路（recent_image_if_asked）**一致**：
    #    问题里提到看图 -> 拿最近一张（不管谁发的）；
    #    没提看图但发图人就是提问人 -> 也拿。
    #    之前这里多卡了一道「发图人必须 == 提问人」，导致

    cue_hit = any(c and c in question for c in cues)
    found_any = None
    _cands: list = []                     # 窗口内所有候选（用于"同一个人的都带上"）

    def same_person_fn(mm):
        rs = mm.get("senderUsername") or ""
        if asker_wxid and rs == asker_wxid:
            return True
        return bool(asker and display_name(rs, st.names) == asker)

    for m in (d.get("messages") or []):
        if int(m.get("localType") or 0) not in (3, 47):     # 图片 + 表情包
            continue
        ts = int(m.get("createTime") or 0)
        if not ts or now - ts > lookback:
            continue
        raw_sender = m.get("senderUsername") or ""
        # ⚠️ 排除机器人自己发的图 —— 它自己也会发表情包，
        #    否则"最近一张图"经常是它自己的表情，用户发的图反而被跳过。
        if get_self_wxid() and raw_sender == get_self_wxid():
            continue
        who = display_name(raw_sender, st.names)
        # ⚠️ 比对要用 **wxid**，不能只比显示名：
        #    st.names 没加载时 display_name 会原样返回 wxid，

        # 提问人的 wxid：优先用调用方传进来的（最可靠），
        # 没有就从 st.names 反查（names 没加载时反查不到）
        target_wxid = asker_wxid
        if not target_wxid and asker:
            for w, n in (st.names or {}).items():
                if n == asker:
                    target_wxid = w
                    break
        same_person = bool(
            (asker and who and who == asker)
            or (target_wxid and raw_sender and raw_sender == target_wxid)
        )
        if not (cue_hit or same_person):
            continue                      # 既没提看图、也不是本人发的，跳过
        _cands.append((int(now - ts), m, who))
        if found_any is None:
            found_any = (m, who, ts)
    if found_any is None:
        log.info(f"🖼️ 回 WeFlow 也没找到可用的图（{int(lookback)} 秒窗口内没有图片消息）")
        return None
    # 把窗口内**同一个人的**都捞出来（连着发好几张时都要带上），最多 IMG_KEEP 张
    picked = [(a, mm, w) for (a, mm, w) in _cands if same_person_fn(mm)][-IMG_KEEP:] or [found_any]
    m, who, ts = found_any
    log.info(f"🖼️ 内存里没有最近图，回 WeFlow 找到了 {len(picked)} 张"
             f"（最近一张 {int(now - ts)} 秒前 {who} 发的）")
    st.recent_images = [(now - a, mm, w) for (a, mm, w) in picked][-IMG_KEEP:]
    st.last_image = (now - ts, m, who)    # 顺便补进内存
    return [mm for _, mm, _ in picked]


# ============================================================
# 核心：处理一条消息
# ============================================================
# ============================================================
# handle() 的分步拆解（2026-10-19 第二阶段重构）
#   原则：**行为逐字不变** —— 只把无状态/显式传参的步骤搬成函数；
#   依赖模块级配置/运行时的部分仍留在 handle 里（不制造"状态两个源"）。
# ============================================================
async def _gate_turn(st, speaker, msg, raw_msg, question, trigger="") -> bool:
    """本轮要不要直接结束：夜间静默 / 冷却期 / 限频 / 账号失效 / 随机装死。

    实现已下沉 chat/turn_gate.py；这里只装配依赖（行为不变）。
    """
    return await _should_skip_turn_impl(
        speaker=speaker, msg=msg, raw_msg=raw_msg, question=question, trigger=trigger,
        deps=TurnGateDeps(
            quiet_hours=in_quiet_hours,
            user_cooling=user_cooling,
            rate_ok=rate_ok,
            account_ok=account_still_ok,
            skip_probability=BH.get("skip_probability", 0),
            rng=random.random,
            pending_after_cooldown=BH.get("pending_after_cooldown", True),
            stash_pending=lambda sp, m, r, q: _stash_pending(st, sp, m, r, q),
            logger=log,
        ),
    )


async def _fetch_turn_images(st, msg, raw_msg, speaker, sender_raw, quoted_ids, qtext,
                             image_raw, img_note, question, question_placeholder,
                             typed_question=""):
    """4) 取图 + 图片说明校准 + “看不到图”提示 + @占位文案收尾。

    实现已下沉 chat/turn_images.py；这里只装配依赖（行为逐字不变）。
    """
    result = await _fetch_turn_images_impl(
        names=st.names, msg=msg, raw_msg=raw_msg, speaker=speaker,
        sender_raw=sender_raw, quoted_ids=quoted_ids, qtext=qtext,
        image_raw=image_raw, img_note=img_note, question=question,
        question_placeholder=question_placeholder, typed_question=typed_question,
        deps=TurnImageDeps(
            fetch_image=fetch_image, wf=wf,
            prepare_image=prepare_image_for_model,
            describe_sources=describe_image_sources,
            plausible=_plausible_image, cue_hit=_cue_hit, logger=log,
        ),
    )
    return result.images, result.question, result.note


async def _build_turn_context(st, speaker, sender_raw, question) -> str:

    _recent_n, _hit_n = _retrieval_window()
    return await _build_turn_context_impl(
        group_id=st.gid, names=st.names,
        speaker=speaker, sender_raw=sender_raw, question=question,
        deps=TurnContextDeps(
            store=store,
            retriever_factory=build_retriever,
            adjacent_picker=pick_adjacent_full_text,
            bot_names=NAMES,
            vector_search=VECTOR_SEARCH,
            recent_n=_recent_n,
            hit_n=_hit_n,
            adjacent_lookback=ADJ_LOOKBACK,
            logger=log,
        ),
    )


def _turn_runtime():
    """首次调用时快照 bot 依赖；编排只读这个上下文。"""
    global _TURN_RUNTIME
    if _TURN_RUNTIME is None:
        _TURN_RUNTIME = TurnRuntime(**{k: v for k, v in globals().items() if k in TurnRuntime.FIELDS})
    return _TURN_RUNTIME


@msg_serial.serialized(lambda: get_states())
async def handle(raw_msg: dict, gid_hint: str = "", *, force: bool = False) -> None:
    """同群串行入口；编排实现见 chat/turn_pipeline.py。"""
    return await _handle_turn_impl(_turn_runtime(), raw_msg, gid_hint, force=force)


def _features_ctx(store, st, speaker, brain):
    """AI 兜底开局用的 FeatureCtx（跟 features.host.run 里那份同源）；三道闸任一关 -> None。"""
    from games import contract, host
    if not host.feat_on(CFG, store, st.gid, "blackjack", "start", logger=log) \
            or not host.cooldown_hit(CFG, store, st.gid, "blackjack", "start", logger=log):
        return None
    return contract.FeatureCtx(
        store=store, send=None, cfg=(CFG.get("features") or {}), log=log, gid=st.gid, label=st.label,
        speaker=speaker, brain=brain, kv=(host._Kv(store) if store is not None else None),
        lock=host._gid_lock(st.gid), now=time.time())


# ---- 第 4 轮：记忆收尾（发送成功后异步跑；默认 auto = 只有主回复去工具化时才需要）----
_MEMORY_WORKER = None


def _memory_worker():
    """懒建一次 MemoryWorker；内部每次现取 brain/store/CFG（热切换后仍然正确）。

    初始化失败只 warning：记忆收尾是**可选**功能，绝不能影响发送。
    """
    global _MEMORY_WORKER
    if _MEMORY_WORKER is not None:
        return _MEMORY_WORKER
    try:
        from memory import worker as _memory_worker_mod
        _MEMORY_WORKER = _memory_worker_mod.MemoryWorker(
            get_brain=lambda: brain,
            get_store=lambda: store,
            get_cfg=lambda: (CFG.get("ai") or {}),
            prompt_log=prompt_log,
            logger=log,
        )
    except Exception as e:                                   # noqa: BLE001
        log.warning("记忆收尾初始化失败（本轮不做收尾）：%s", e)
        return None
    return _MEMORY_WORKER


async def _send(st: GroupState, speaker: str, reply: str, question: str = "", uid: str = "",
                question_ts: float | int | None = None,
                history_question: str | None = None) -> None:
    # 模型可能想在回复里带一张表情：[表情:嘲讽]

    reply, emo_tag = STICKERS.split(reply)
    if not reply and not emo_tag:
        return


    #    模型经常写成「先答一句 + 空行 + 再补一句」。发成**一条气泡**的话，

    #    所以这里按空行拆开、逐条发，中间留一点打字间隔。
    #    历史/数据库里仍然存**完整原文**（拼回去），这样上下文是连贯的。
    _send_res = await _send_text_parts_impl(
        label=st.label, group_id=st.gid, speaker=speaker, reply=reply,
        deps=TurnSendDeps(
            cfg=BH, reply_with_at=BH_REPLY_WITH_AT,
            send_text=lambda part: selfmsg.send_and_note(sender.send_text, st.gid, part),
            usage_store=store, logger=log, sleep=asyncio.sleep, rng=random,
        ),
    )
    parts = _send_res.parts
    sent_ok = _send_res.sent_ok
    ok = sent_ok
    # 🔴 task-139②：**「最后一条文字发送成功」的时刻** —— 写库的 ts 用这个。
    #    取在这里（表情包之前）：文字在前、表情在后，两者各自的 ts 才不会颠倒。
    _sent_ts = int(time.time())
    await _finish_turn_impl(
        st=st, speaker=speaker, reply=reply, question=question, uid=uid,
        parts=parts, sent_ok=ok, sent_ts=_sent_ts, emo_tag=emo_tag,
        question_ts=question_ts, history_question=history_question,
        deps=TurnFinishDeps(
            stickers=STICKERS, sender=sender, store=store, bot_name=BOT["name"],
            self_wxid=get_self_wxid(), prompt_log=prompt_log,
            next_reply_seq=lambda: next(_REPLY_SEQ),
            mark_sent=mark_sent, maybe_roll_summary=maybe_roll_summary,
            mark_replied=catchup.mark_replied, log=log,
            memory_worker=_memory_worker(),      # 第 4 轮：发送成功后的记忆收尾（异步）
        ),
    )


# ============================================================
# 启动
# ============================================================
async def restore_history() -> None:
    """从记忆库恢复每个群的最近几轮问答 —— 重启不再失忆。

    做法：messages 表里机器人自己的回复 is_own=True，把它和前面最近的一条
    非自己的消息配成一问一答。不完美（多个人同时说话时会配错），但比从零开始强得多。

    另外把上次算出来的滚动摘要也从 kv 读回来。
    """
    if store is None:
        return
    keep = BH["history_turns"] * 2
    # 2026-10-18：恢复条数**不能超过压缩水位** —— 原来恢复 28 轮 = 56 条，
    # 而触发点是 48 条（24 轮）-> 每次重启后第一轮都是「水位 56/48」（超水位、看不懂）。
    _trig = 0
    try:
        _trig, _keep0 = _summary_window()
        keep = min(keep, max(4, _trig - 2))
    except Exception:                    # noqa: BLE001 - 水位读不到就保持原值
        pass
    for st in get_states().values():
        # 🔴 2026-12-02：**先扩容再恢复**。history_turns*2 常常正好等于恢复条数，
        #    maxlen 没扩容前，下一轮 append 的 2 条会顶掉最早 2 条 -> 水位原地踏步

        if _trig:
            try:
                summary_roll.ensure_history_capacity(st, _trig, log)
            except Exception as e:                       # noqa: BLE001
                log.warning(f"[{st.label}] 恢复前扩容失败（继续恢复）：{e}")
        try:
            st.summary = store.kv_get(f"conv_summary:{st.gid}") or ""
        except Exception:
            st.summary = ""
        # 🔴 task-87：分段摘要在新键里（JSON 数组）。**老数据只有上面那条单段字符串** ——
        #    这里当成长度 1 的数组，平滑兼容，不用迁移。
        try:
            raw_segs = store.kv_get(f"conv_summary_segs:{st.gid}") or ""
            segs = json.loads(raw_segs) if raw_segs else []
            if not isinstance(segs, list):
                segs = []
        except Exception:
            segs = []
        segs = [str(s) for s in segs if str(s or "").strip()]
        st.summary_segs = segs or ([st.summary] if st.summary.strip() else [])
        # 🔴 2026-12-08：优先**逐条回放**落库的历史（chat/history_store.py，写时落库）。
        #    为什么不再"猜配对"：机器人回复要 30~120 秒，中间有人插话时，
        #    "回复的前一条"根本不是当时的问题 —— 恢复出来的问答会配错人、配错话。
        #    没有落库记录（老数据 / 首次升级）才退回下面的旧逻辑。
        _replay = history_store.load(store, st.gid)
        if _replay:
            for _t in _replay:
                st.history.append(_t)
            log.info(f"[{st.label}] 从记忆库恢复 {len(_replay)} 条历史（逐条回放）"
                     + (f"，另有 {len(st.summary)} 字备忘" if st.summary else ""))
            continue
        try:
            msgs = store.recent(st.gid, 200)
        except Exception as e:
            log.warning(f"[{st.label}] 恢复历史失败：{e}")
            continue
        turns: list[dict] = []
        pending = None
        for m in msgs:
            if m.get("is_own") and not str(m.get("uid") or "").startswith("botimg:"):  # botimg 不进恢复
                if pending is not None:
                    # 引用消息在库里是整段 XML；恢复 history 时只取用户实际打的字，
                    # 不把被引用回复再塞进 user 历史（否则模型会看到同一内容两次）。
                    _pcontent = _appmsg_text(str(pending.get("content") or ""))
                    turns.append({"role": "user",
                                  "content": f"{pending.get('speaker')}：{_pcontent}",
                                  "ts": int(pending.get("ts") or 0)})
                    turns.append({"role": "assistant",
                                  "content": clean_model_reply(m.get("content")),
                                  "ts": int(m.get("ts") or 0)})
                    pending = None
            else:
                pending = m
        for t in turns[-keep:]:
            st.history.append(t)
        if st.history:
            log.info(f"[{st.label}] 从记忆库恢复 {len(st.history) // 2} 轮对话"
                     + (f"，另有 {len(st.summary)} 字备忘" if st.summary else ""))


# 2026-10-25（重构第三阶段）：滚动摘要压缩逻辑下沉到 app/summary_roll.py。
# 这里只保留最小兼容入口，store / brain / cfg / log 显式传入，避免新模块反向依赖本文件。
def _summary_window() -> tuple[int, int]:
    return summary_window(BH, store)


def _img_window() -> float:
    """图片跟随窗口（秒）：kv['img_window'] > behavior.image_asker_window_seconds > 180。

    **每轮现读** —— 网页「设置 -> 图片」改完，下一轮就按新窗口判断，不用重启机器人。
    ⚠️ 只影响「提问人自己发的图」这条判据；当前图 / 引用图不受它约束。
    """
    return img_window_seconds(BH, store)


def _img_keep() -> int:
    """最多带几张「提问人自己刚发的图」：kv['img_window'].max_count > img.keep > 3，**每轮现读**。

    2026-12-06（用户：「最大数量好像写死在代码里面 是 3 张 多的就不能一起带过去了」）：
    原来只有启动时读一次的 IMG_KEEP；现在跟时间窗同一条路 —— 网页改完下一轮生效。
    """
    return img_max_count(IMG_CFG, store)


def _retrieval_window() -> tuple[int, int]:
    """群聊背景 / 相关命中条数（2026-12-02 用户要求前端可调）。

    口径与压缩水位同构：kv['retrieval_window'] > config.yaml 的 retrieval > 40 / 12。
    **每轮现读** —— 网页改完下一轮生效，不用重启。
    """
    from retrieval.window import retrieval_window
    return retrieval_window(RET, store)


async def maybe_roll_summary(st: GroupState) -> None:
    await summary_roll.maybe_roll_summary(
        st, store=store, brain=brain, cfg=BH, log=log)


async def seed_last_id() -> None:
    """每个群各取一次最新 localId。任务 task-69：多群并发。"""
    mode = CFG["weflow"].get("start_from_local_id", "latest")

    async def one(st: GroupState) -> None:
        if mode != "latest":
            st.last_id = int(mode)
            log.info(f"[{st.label}] 起始 localId = {st.last_id}（调试模式）")
            return
        try:
            # 🔴 task-99：启动期那份缓存**可能偏旧**（甚至那次 WeFlow 自己还在同步）——

            #    重启后窗口里的旧消息就都被当成新的处理了。
            #    ⚠️ 但不能无条件再读一次：task-69 的启动提速契约是「每个群只读一次消息」
            #    （有测试盯着）-> 所以只在**缓存明显偏旧**时才真读一次（约 1 秒）。
            data = await _fetch_recent(st, 80, boot=True)
            msgs = data.get("messages") or []
            newest_ms = max((int(m.get("createTime") or 0) for m in msgs), default=0)
            _start_ts = get_start_ts()
            if not msgs or (_start_ts and newest_ms < _start_ts - _START_CACHE_FRESH):
                log.info(f"[{st.label}] 启动期缓存偏旧（最新消息比启动早 "
                         f"{_start_ts - newest_ms:.0f} 秒）-> 真读一次取最新游标")
                try:
                    data = await _fetch_recent(st, 80, boot=False)
                    _BOOT_MSG_CACHE[f"{st.gid}|80"] = data     # 刷新缓存，后面复用
                    msgs = data.get("messages") or []
                except Exception as e:                     # noqa: BLE001
                    log.warning(f"[{st.label}] 起始游标真读失败，沿用启动期缓存：{e}")
            if msgs:
                newest = max(int(m.get("localId") or 0) for m in msgs)
                # 只许往前推（别把已有的游标弄小 —— 那等于放行更多旧消息）
                st.last_id = max(int(st.last_id or 0), newest)
            log.info(f"[{st.label}] 起始 localId = {st.last_id}（历史消息不再处理）")
        except Exception as e:                                   # noqa: BLE001
            log.warning(f"[{st.label}] 取起始游标失败：{e}")

    await asyncio.gather(*(one(st) for st in get_states().values()), return_exceptions=True)


async def load_names() -> None:
    """取每个群的成员映射。任务 task-69：多群并发。"""

    async def one(st: GroupState) -> None:
        try:
            st.names = await wf.name_map(st.gid, refresh=True)
            log.info(f"[{st.label}] 成员 {len(st.names)} 人：" +
                     "、".join(st.names.values()))
        except Exception as e:                                   # noqa: BLE001
            log.warning(f"[{st.label}] 取群成员失败：{e}")

    await asyncio.gather(*(one(st) for st in get_states().values()), return_exceptions=True)


async def probe_self_wxid() -> None:
    """探测机器人自己的 wxid（引用触发要用）。任务 task-69：多群并发。

    同一个号在所有群里的 wxid 是同一个值，所以谁先命中都行；
    按**配置顺序**取第一个非空的，保证结果可复现。
    """
    if get_self_wxid():
        # ⚡ 账号守卫那一步（detect_active_account）已经从同一份数据里定下自身 wxid 了 ——

        log.info(f"机器人自身 wxid = {get_self_wxid()}（引用触发可用了；账号守卫时已顺手定下）")
        return

    async def one(st: GroupState) -> str:
        try:
            probe = await _fetch_recent(st, 80, boot=True)       # 复用启动期缓存
        except Exception:                                        # noqa: BLE001
            return ""
        for m in (probe.get("messages") or []):
            if wf.is_own(m):
                return m.get("senderUsername") or ""
        return ""

    results = await asyncio.gather(*(one(st) for st in get_states().values()),
                                   return_exceptions=True)
    for r in results:
        if isinstance(r, str) and r:
            _set_self_wxid(r)
            break
    if get_self_wxid():
        log.info(f"机器人自身 wxid = {get_self_wxid()}（引用触发可用了）")
    else:
        log.warning("未能探测到自身 wxid，引用触发暂不可用（先 @ 它一次即可）")


def _pool_sync_once() -> dict:
    """把新消息同步进公共池（后台任务用；同步函数，丢线程跑）。

    为什么要有：最近消息页 / 检索读的是 data/shared/pool.db，
    以前只有手动 `python -m pool.sync` 才更新 -> 页面停在最后一次同步。
    """
    from pool import schema as _pool_schema
    from pool import sync as _pool_sync
    wxid = ""
    data_dir = ""
    try:
        wxid = str(get_self_wxid() or "").strip()
    except Exception:                              # noqa: BLE001
        wxid = ""
    try:
        cfg = CFG or {}
        data_dir = str(((cfg.get("reader") or {}).get("source_database") or "")).strip()
    except Exception:                              # noqa: BLE001
        data_dir = ""
    try:
        target = _pool_sync.resolve_cli_target(
            account=_ACCT, wxid=wxid or _ACCT, data_dir=data_dir)
    except Exception as e:                         # noqa: BLE001
        return {"ok": False, "reason": "resolve_failed", "error": str(e)[:200],
                "account": _ACCT, "wxid": wxid, "data_dir": data_dir}
    account_id = str((target or {}).get("account_id") or "").strip()
    wxid = str((target or {}).get("wxid") or wxid or "").strip()
    data_dir = str((target or {}).get("data_dir") or data_dir or "").strip()
    if not account_id:
        return {"ok": False, "reason": "no_account", "account": _ACCT}
    if not (wxid and data_dir):
        return {"ok": False, "reason": "no_source", "wxid": wxid, "data_dir": data_dir}
    # 显式给 wxid/data_dir 打开行源：incremental(account_id) 里的 open_source 只认
    # account 对象，传字符串 id 会报「无法从 account 解析 wxid/data_dir」。
    # CLI 同款 keys 路径（%LOCALAPPDATA%/wxbot-local-reader/<wxid>.json）
    _keys_path = os.path.join(
        os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
        "wxbot-local-reader",
        re.sub(r"[^0-9A-Za-z_.-]+", "_", wxid) + ".json")
    source = _pool_sync.open_source(None, wxid=wxid, data_dir=data_dir,
                                     keys_path=_keys_path)
    conn = _pool_schema.connect()
    try:
        return _pool_sync.incremental(conn, account_id, source=source)
    finally:
        try:
            conn.close()
        except Exception:                          # noqa: BLE001
            pass
        try:
            source.close()
        except Exception:                          # noqa: BLE001
            pass


async def loop_pool_sync() -> None:
    """每 30 秒把新消息同步进公共池（最近消息页 / 检索用）。"""
    await asyncio.sleep(15)                            # 启动后稍等（让 catchup 先跑完）
    while True:
        try:
            out = await asyncio.to_thread(_pool_sync_once)
            # incremental 返回的是 stats（没有 ok 键）：有 reason = 我们自己的失败；
            # 有 inserted/groups_ok = 成功跑完（可能 0 新增）。
            if out.get("reason"):
                log.warning("群池同步未完成：%s", {k: out.get(k) for k in (
                    "reason", "error", "account", "wxid", "data_dir") if out.get(k) is not None})
            elif out.get("inserted"):
                log.info("🗃️ 群池同步：新增 %d 条 / 扫描 %d 条（%d 群 · %.1fs）",
                         out["inserted"], out.get("seen") or 0, out.get("groups_ok") or 0,
                         (out.get("elapsed_ms") or 0) / 1000.0)
        except Exception as e:                         # noqa: BLE001
            log.warning("群池同步失败（下轮重试）：%s", e)
        await asyncio.sleep(30)


async def loop_index() -> None:
    """后台增量编码：把新入库、还没向量的消息陆续补上。

    ⚠️ 为什么必须有这个（设计缺口）：
      向量检索只能搜到**有向量**的消息。新消息入库后如果不编码，
      就变成"搜不到的最新聊天" —— 而最新聊天恰恰是最相关的。
      之前只有 build_index.py 手动编码，跑完那一刻是最新的，之后就开始落后。

    低优先级后台任务：每 index_interval 秒醒一次，每次最多处理 index_batch 条，
    失败只记日志，绝不影响正常对话。
    """
    if store is None:
        return
    interval = float(CFG.get("retrieve", {}).get("index_interval", 120))
    batch = int(CFG.get("retrieve", {}).get("index_batch", 200))
    try:
        from retrieval.legacy import embed
    except Exception as e:
        log.warning(f"向量编码模块不可用，不启动增量编码：{e}")
        return

    # ⚡ task-69：向量模型是**后台**加载的，这里先等它就绪（最多等 5 分钟），
    #    免得刚启动就去 get_embedder() 又同步阻塞一次。
    if VECTOR_SEARCH is None:
        for _ in range(150):
            await asyncio.sleep(2)
            if VECTOR_SEARCH is not None:
                break
        if VECTOR_SEARCH is None:
            log.info("向量检索还没就绪，本次不启动增量编码（回复不受影响）")
            return

    while True:
        await asyncio.sleep(interval)
        try:
            emb = await asyncio.to_thread(embed.get_embedder)
        except Exception as e:
            log.warning(f"向量模型加载失败，增量编码暂停（不影响对话）：{e}")
            return
        try:
            await index_once(emb)
        except Exception as e:                                   # noqa: BLE001
            log.warning(f"增量编码这一轮失败（下轮再试）：{e}")


async def index_once(emb) -> tuple[int, int]:
    """跑**一轮**增量编码：① 消息（按群扫）② 知识库（不分群）。返回 (消息条数, 知识库条数)。

    ⚠️ 从 loop_index 的 while True 里抽出来，就是为了能单测 ——
       不然那个死循环根本没法验（task-76 要求「造一条没向量的 knowledge -> 跑一轮 -> 补上」）。
    """
    if store is None:
        return (0, 0)
    batch = int(CFG.get("retrieve", {}).get("index_batch", 200))
    # ---------- ① 消息（按群扫）----------
    msg_total = 0
    for st in get_states().values():
        try:
            todo = await asyncio.to_thread(
                store.index_candidates, "message", st.gid, emb.model_name, batch)
            if not todo:
                continue
            vecs = await asyncio.to_thread(emb.encode, [c["text"] for c in todo])
            rows = [{"uid": c["uid"], "group_id": c["group_id"], "kind": "message",
                     "vec": v, "dim": emb.dimension, "model": emb.model_name}
                    for c, v in zip(todo, vecs)]
            msg_total += await asyncio.to_thread(store.emb_put_many, rows)
        except Exception as e:                                   # noqa: BLE001
            log.warning(f"[{st.label}] 增量编码失败（下轮再试）：{e}")

    # ---------- ② 知识库（**单独扫一遍，不分群**）----------
    # 🔴 task-76 修的就是这里：以前只扫 message，知识库的新增/改动**永远没有向量**，
    #    只能靠手动跑 build_index.py --kind knowledge —— 越积越多。
    #    影响面：2-gram 那一路正常（问法带原词就能中），但**纯语义改写**的问法吃不到新条目。
    # ⚠️ index_candidates 对 kind='knowledge' **忽略 group_id**（它一次扫所有 enabled 条目，
    #    全局条目 group_id='' 也含在内）—— 所以**不能**像 message 那样按群循环，
    #    否则同一条目会被扫 N 遍、白编码 N 次。
    kb_total = 0
    try:
        kb_todo = await asyncio.to_thread(
            store.index_candidates, "knowledge", None, emb.model_name, batch)
        if kb_todo:
            kb_vecs = await asyncio.to_thread(emb.encode, [c["text"] for c in kb_todo])
            kb_rows = [{"uid": c["uid"], "group_id": c["group_id"], "kind": "knowledge",
                        "vec": v, "dim": emb.dimension, "model": emb.model_name}
                       for c, v in zip(kb_todo, kb_vecs)]
            kb_total = await asyncio.to_thread(store.emb_put_many, kb_rows)
    except Exception as e:                                       # noqa: BLE001
        log.warning(f"知识库增量编码失败（下轮再试）：{e}")

    # ---------- ③ 对话块（方案 C / task-101）：先封口，再补编码 ----------
    # 🔴 块只在"话题断了"（间隔 > 5 分钟）时才封口 -> 每轮通常 0~1 块，毫秒级，
    #    不会拖慢 loop_index。封口幂等（UNIQUE + INSERT OR IGNORE），失败下轮再试。
    # ⚠️ 封口要扫该群消息 -> 必须 to_thread，别阻塞事件循环；
    #    编码那一路和 knowledge 一样**只扫一次、不按群循环**（index_candidates 忽略 group_id）。
    for st in get_states().values():
        try:
            sealed = await asyncio.to_thread(store.blocks_seal, st.gid)
            if sealed:
                log.info(f"[{st.label}] 🧩 对话块：新封口 {sealed} 块")
        except Exception as e:                                   # noqa: BLE001
            log.warning(f"[{st.label}] 对话块封口失败（下轮再试）：{e}")
    blk_total = 0
    try:
        blk_todo = await asyncio.to_thread(
            store.index_candidates, "block", None, emb.model_name, batch)
        if blk_todo:
            blk_vecs = await asyncio.to_thread(emb.encode, [c["text"] for c in blk_todo])
            blk_rows = [{"uid": c["uid"], "group_id": c["group_id"], "kind": "block",
                         "vec": v, "dim": emb.dimension, "model": emb.model_name}
                        for c, v in zip(blk_todo, blk_vecs)]
            blk_total = await asyncio.to_thread(store.emb_put_many, blk_rows)
    except Exception as e:                                       # noqa: BLE001
        log.warning(f"对话块增量编码失败（下轮再试）：{e}")
    if blk_total:
        log.info(f"🧩 对话块：新块 {blk_total} 条补上向量")

    # 日志分开写：以后一眼能看出是哪一路没跑（合起来写就又看不出来了）
    if msg_total or kb_total:
        log.info(f"🔎 增量编码：消息 {msg_total} 条 / 知识库 {kb_total} 条 已补上向量")
    else:
        log.debug("🔎 增量编码：消息 0 条 / 知识库 0 条（都齐了）")
    return (msg_total, kb_total)


async def loop_sse() -> None:
    while True:
        try:
            log.info("连接 SSE ...")
            async for evt in wf.stream():
                await handle(evt)
        except Exception as e:
            log.warning(f"SSE 断开（{e}），5 秒后重连")
            await asyncio.sleep(5)


# 🔴 2026-10-01：WeFlow 持续返回 500 的累计（第一次 + 每 5 分钟提醒一次，见下面 loop_poll）
_POLL500 = {"n": 0, "first": 0.0, "last": 0.0}


async def loop_poll() -> None:
    """轮询兜底：每个群各拉各的"""
    while True:
        for st in get_states().values():
            try:
                data = await wf.messages(st.gid, limit=20)
                for m in reversed(data.get("messages") or []):
                    await handle(m, st.gid)
                    # 🔴 2026-11-24：**在这里**推进停机游标 —— 轮询是唯一看到每条原始消息的地方。

                    #    长期不动（11-24 重启时停在 11-20 08:06），每次重启回放整段运行期 1000+ 条。
                    catchup.advance_from_raw(st, m)
                # 🔴 task-114：顺带把冷却期排队的那条补回来（冷却 3 秒 + 轮询 2 秒 ≈ 最多 5 秒）
                await process_pending(st)
            except Exception as e:
                msg = str(e)
                # 🔴🔴 2026-10-01 修：原来这里是 `if "500" not in msg` —— **静默过滤掉所有 500**。

                #    **整整 1.5 小时一条消息都读不到，而日志里一个字都没有**
                #    （用户来问「为啥没收到」才发现）。
                #    ⭐ 500 常常是"读太快"的瞬时错、逐条打会刷屏；但**持续 500 = 全链路断了**，
                #       必须看得见 -> 改成：第一次立刻提醒，之后每 5 分钟提醒一次（带累计次数和时长）。
                if "500" in msg:
                    _c = _POLL500
                    _c["n"] += 1
                    _now = time.time()
                    if not _c["first"]:
                        _c["first"] = _now
                    if _c["n"] == 1 or (_now - _c["last"]) >= 300:
                        _c["last"] = _now
                        log.warning(
                            "[%s] 🔴 WeFlow 一直返回 500（累计 %d 次 · 已持续 %.0f 分钟）：%s"
                            " —— 这样下去机器人**读不到任何消息**；先去重启 WeFlow",
                            st.label, _c["n"], (_now - _c["first"]) / 60.0, msg[:90])
                else:
                    # 🟢 2026-10-01（日志审计）：500 断了又好了要有**闭合日志** —— 否则只有
                    #    「🔴 一直返回 500」那条，恢复没恢复只能靠人往下翻日志去猜。
                    if _POLL500["n"]:
                        log.info("[%s] 🟢 WeFlow 已恢复（此前累计 %d 次 500 · 持续 %.0f 分钟）",
                                 st.label, _POLL500["n"],
                                 ((time.time() - _POLL500["first"]) / 60.0) if _POLL500["first"] else 0.0)
                    _POLL500["n"] = 0
                    _POLL500["first"] = 0.0
                    # ⚠️ 有些异常的 str() 是**空的**（典型：asyncio.TimeoutError -> str(e) == ""），
                    #    只打 {e} 会得到「轮询失败: 」这种**什么都看不出来**的日志
                    #    （2026-09-27 用户看运行日志时踩到）。所以一定带上**类型名**。
                    log.warning(f"[{st.label}] 轮询失败: {type(e).__name__}: {e}")
        await asyncio.sleep(CFG["weflow"].get("poll_interval", 2.0))


async def _open_browser_when_ready(host: str, port: int, timeout: float = 40.0) -> None:
    import socket
    url = f"http://{host}:{port}/"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                break
        except OSError:
            await asyncio.sleep(0.5)
    else:
        log.warning(f"管理页面端口 {port} 一直没就绪，不自动开浏览器")
        return
    try:
        import webbrowser
        webbrowser.open(url)
        log.info(f"🌐 已打开管理页面：{url}")
    except Exception as e:
        log.warning(f"自动开浏览器失败（手动访问 {url} 即可）：{e}")


def _on_web_shutdown() -> None:

    log.critical("=" * 56)
    log.critical("  ⛔ 收到停止指令（管理页面关闭或点了停止按钮），正在优雅退出 ...")
    log.critical("=" * 56)
    try:
        loop = asyncio.get_running_loop()
    except Exception as e:                                     # noqa: BLE001
        log.error("拿不到事件循环（忽略）：%s", e)
        loop = None
    if loop is None:
        # 没有事件循环（极少数：从线程/关闭过程中调用）—— 直接置停止事件，让 main 收尾。
        _request_stop("webapp-shutdown")
    if loop is not None:
        # ⚠️ 现在还在**任务里**（webapp 的 _do_shutdown 调过来的），先把"我自己"记下来：
        #    call_later 的回调不是任务，那时 asyncio.current_task() 返回 None —— 拿它当判据
        #    会把**正在编排关停的那个任务**也取消掉（测试当场就红了，生产里则是自己取消自己）。
        try:
            _cur_task = asyncio.current_task()
        except Exception:                                      # noqa: BLE001
            _cur_task = None

        def _stop_all() -> None:
            # ⚠️ **延迟 0.5 秒**再动手：webapp 是先回 HTTP 响应再关，抢跑会把正在飞回去的
            #    「正在停止机器人…」响应打断 -> 用户看到 **500** + 一串 anyio traceback

            victims = []
            for t in asyncio.all_tasks(loop):
                if t.done() or t is _cur_task:
                    continue
                if t.get_name() == "webapp":
                    continue          # 网页任务**优雅退出**（见下），别硬 cancel
                victims.append(t)
            log.warning("正在取消 %d 个后台任务（main 的 finally 会收尾）", len(victims))
            for t in victims:
                t.cancel()
            if victims:
                pass
            # 网页：让 uvicorn 自己收（should_exit=True 会让 start_webapp 正常返回），
            # 这样既不会有取消噪音，main 的等待也能正常结束。
            try:
                import admin.webapp as _w
                srv = getattr(_w, "_SERVER", None)
                if srv is not None:
                    srv.should_exit = True
            except Exception as e:                             # noqa: BLE001
                log.warning("通知 uvicorn 退出失败（忽略）：%s", e)
            # 🔴 阶段 4b 第 0 步：显式停止事件（和上面 0.5 秒延迟同一个时机 —— 不能抢在
            #    「正在停止…」响应飞回去之前让 main 收尾，否则用户看到 500）。
            _request_stop("webapp-shutdown")
        loop.call_later(0.5, _stop_all)
    try:
        import llm.brain as _b
        if _b.is_test_process():
            return                                             # 测试进程不许强退
    except Exception:                                          # noqa: BLE001
        pass
    try:
        def _hard_exit() -> None:
            log.error("⚠️ 点停止后 6 秒进程仍未退出（多半在等一个非 daemon 线程："
                      "向量模型加载 / 编码）-> 强制退出。收尾动作其实已经做完了，这一步只是让进程真的消失。")
            os._exit(0)
        threading.Timer(6.0, _hard_exit).start()
    except Exception:                                          # noqa: BLE001
        pass


def _store_db_path(cfg: dict) -> str:
    """配置里的 bot.db 路径（绝对化；store.enabled=false -> 空串）。"""
    store_cfg = (cfg.get("store") if isinstance(cfg, dict) else None) or {}
    if not isinstance(store_cfg, dict) or not store_cfg.get("enabled", True):
        return ""
    path = Path(str(store_cfg.get("db_path") or "data/bot.db"))
    return str(path if path.is_absolute() else (BASE_DIR / path))


def _start_member_digest_thread(db_path: str):

    global _DIGEST_WORKER
    worker = _digest_thread_mod.DigestWorker(
        CFG, str(db_path or ""), account_id="", logger=log,
        stop_event=_DIGEST_STOP, announce_account=False)
    _DIGEST_WORKER = worker
    if _ACCOUNT_RUNTIME is not None:
        try:
            _ACCOUNT_RUNTIME.attach_digest(worker)
            _digest_acct = str(getattr(_ACCOUNT_RUNTIME, "account_id", "") or "")
            if _digest_acct:
                worker.account_id = _digest_acct      # 只影响 describe；日志保持迁移前那一行
        except Exception as e:                        # noqa: BLE001
            log.debug("挂载群成员动态 worker 失败（不影响线程本身）：%s: %s",
                      type(e).__name__, e)
    try:
        worker.start()
    except Exception as e:                            # noqa: BLE001 - start 内部已兜底，双保险
        log.warning(f"群成员动态自动刷新启动异常（机器人照常运行）：{e}")
    return worker


async def warm_vector_search() -> None:
    """后台加载向量模型（~11 秒）。

    ⚠️ 为什么放后台：这一步是**纯本地加载**（SentenceTransformer），不依赖网络也不依赖
       WeFlow。原来它卡在启动流程里同步跑，白白让网页和轮询晚 11 秒才起来。
       加载期间 VECTOR_SEARCH 是 None —— 检索会自动回落到 2-gram（retrieve 本来就支持），
       所以这段时间回复照常，只是召回质量略低，不会报错。
    """
    global VECTOR_SEARCH
    if not RET.get("use_vector", True) or store is None:
        return
    t0 = time.time()
    log.info("🔎 向量检索：后台加载中（未就绪时先用关键词检索，不影响回复）")
    try:
        vs = await asyncio.to_thread(retrieve.make_vector_search, store)
    except Exception as e:                                       # noqa: BLE001
        log.warning(f"向量检索初始化失败（继续用纯 2-gram）：{e}")
        return
    if vs:
        VECTOR_SEARCH = vs
        log.info(f"🔎 向量检索已就绪（{store.emb_count('message')} 条消息已编码；"
                 f"后台加载用了 {time.time() - t0:.1f} 秒）")
    else:
        log.warning("向量检索不可用（模型没下或加载失败），继续用纯 2-gram")


async def _step_health() -> None:
    """WeFlow 健康检查（单独包一层：它失败不能拖垮别的启动步骤）。"""
    try:
        h = await wf.health()
        log.info(f"WeFlow: {h}")
    except Exception as e:                                       # noqa: BLE001
        log.warning(f"WeFlow 状态检查失败（继续启动）：{e}")


async def _bootstrap_weflow() -> None:

    steps = [
        ("群成员映射", load_names()),
        ("探测自身wxid", probe_self_wxid()),
        ("恢复对话历史", restore_history()),
        ("起始游标", seed_last_id()),
    ]
    results = await asyncio.gather(*(c for _n, c in steps), return_exceptions=True)
    for (name, _c), r in zip(steps, results):
        if isinstance(r, Exception):
            log.warning(f"启动步骤「{name}」失败（不影响其它步骤）：{type(r).__name__}: {r}")
    _BOOT_MSG_CACHE.clear()      # 启动期缓存用完就扔（周期性的账号复查要读实时数据）


def _start_webapp_task(log_buffer_attached: bool):
    """起 Web 管理页面。返回 task 或 None。

    ⚠️ 页面读的全是 SQLite / config（webapp 不 import bot），所以**只要 store 好了就能起** ——
       不需要等 WeFlow。这就是"提前起"能成立的前提。

    BOT_USE_SELECTED=1 时这里**先自己 create_app**（再交给 start_webapp）：
    这样 check_account 跑完就能把 readonly / account_id 挂到 app.state，
    /api/status 从第一个请求起就能看到"只读（未登录）"。默认路径仍走原来的
    "start_webapp 内部 create_app"，一行时序都不变。
    """
    global _WEBAPP_APP
    wcfg = CFG.get("web", {})
    if not (wcfg.get("enabled", True) and log_buffer_attached):
        return None
    try:
        from admin import webapp
        host = wcfg.get("host", "127.0.0.1")
        port = int(wcfg.get("port", 8787))
        # 把切号 stop 回调挂到每个 webapp app 上（不改 admin/webapp.py；包装 create_app）。
        # 没有这一步 POST /api/account/switch 会继续 501（admin 侧只看
        # app.state.account_switch_stops 和事件循环里的 poll/sse 任务名）。
        try:
            _runtime_mod.install_stops_provider(webapp, _account_switch_stops)
        except Exception as _e:                              # noqa: BLE001
            log.warning("切号 stop 注册失败（切换仍会 501）：%s: %s", type(_e).__name__, _e)
        # 阶段 4：热切 provider（不满足 22 项依赖时自己返回 unavailable -> 路由自动降级软重启）。
        # 挂接本身只打 debug 日志：默认启动的日志必须逐字节不变。
        try:
            _account_runtime_mod.install_hot_switch_provider(webapp, _account_hot_switch)
        except Exception as _e:                              # noqa: BLE001
            log.debug("热切 provider 注册失败（切号继续走软重启）：%s: %s",
                      type(_e).__name__, _e)
        if hasattr(webapp, "set_shutdown_callback"):
            webapp.set_shutdown_callback(_on_web_shutdown)
        app_obj = None
        if _bot_use_selected():
            try:
                app_obj = webapp.create_app(store, brain, CFG, reader=wf)
                _WEBAPP_APP = app_obj
                # 退回开关（startup.webapp_early=false）：守卫可能已经跑过，
                # 页面晚起也要立刻拿到只读状态，别等下一次启动。
                if _READONLY_GATE is not None:
                    _publish_readonly_state(_READONLY_GATE.status())
            except Exception as _e:                          # noqa: BLE001
                # 建 app 失败不拖垮网页：回落到 start_webapp 内部原路径
                log.warning("按 selected 账号预建 webapp 失败（走原路径）：%s: %s",
                            type(_e).__name__, _e)
                _WEBAPP_APP = None
        task = asyncio.create_task(
            webapp.start_webapp(store, brain, CFG, host=host, port=port,
                                app=app_obj, reader=wf),
            name="webapp",
        )
        log.info(f"🌐 管理页面：http://{host}:{port}/")
        # 启动器接管页面入口（8789）时会给子进程 BOT_OPEN_BROWSER=0：
        # 页面由启动器开一次；bot 每次重启别再弹新标签页（旧标签页会被浏览器重复打开）。
        open_browser = bool(wcfg.get("open_browser", True))
        if (os.environ.get("BOT_OPEN_BROWSER") or "").strip().lower() in (
                "0", "false", "no", "off"):
            open_browser = False
        if open_browser:
            asyncio.create_task(_open_browser_when_ready(host, port), name="browser")
        return task
    except Exception as e:                                       # noqa: BLE001
        log.warning(f"Web 管理页面启动失败（机器人照常运行）：{e}", exc_info=True)
        return None


# ============================================================
# 切号 stop / 观察器（多账号第 4 步）
# ============================================================
def _switch_registry_path():
    """accounts.json 路径（和 admin/routers/accounts.py 的默认口径一致）。"""
    try:
        return _account_paths.registry_path()
    except Exception:                                        # noqa: BLE001
        return Path(__file__).resolve().parents[1] / "data" / "accounts.json"


def _catchup_account_id() -> str:

    return (_BOOT_ACCOUNT_ID or _ACCT or os.environ.get("BOT_ACCOUNT") or "").strip()


def _bind_catchup_session(account_id=None, cfg=None):
    """把进程当前补拉会话绑到 account_id（空 -> 默认会话，键格式与迁移前一致）。

    返回当前会话。**只换引用，不读写游标**；真正读写在 catchup.run/note 里。
    """
    acct = _catchup_account_id() if account_id is None else str(account_id or "")
    if not acct:
        return catchup.set_active_session(None)
    sess = catchup.session_for(store, cfg if cfg is not None else CFG,
                               account_id=acct, logger=log)
    return catchup.set_active_session(sess)


def _current_account_obj():
    """当前进程账号对象（没有账号 -> None；读失败不影响已建通道的启动）。"""
    acct_id = (_ACCT or os.environ.get("BOT_ACCOUNT") or "").strip()
    if not acct_id:
        return None
    try:
        from accounts import Registry
        return Registry(_switch_registry_path()).get(acct_id)
    except Exception as e:                                   # noqa: BLE001
        log.warning("读取账号对象失败（运行时仍按已建通道启动）：%s: %s",
                    type(e).__name__, e)
        return None


def _make_switch_stop(runtime):
    """造一个 stop 回调：先 runtime.stop()，再起观察器盯 select。"""
    global _SWITCH_GUARD
    window = 30.0
    try:
        window = float((CFG.get("runtime") or {}).get("switch_timeout", 30.0) or 30.0)
    except (TypeError, ValueError):
        window = 30.0
    guard = _runtime_mod.SwitchGuard(
        _switch_registry_path(),
        previous_id=(_ACCT or None),
        timeout=window,
        interval=0.2,
        on_switched=_on_switch_observed,
        on_timeout=_on_switch_timeout,
        logger=log,
    )
    _SWITCH_GUARD = guard
    # guard.wrap 内部 await runtime.stop()（即 runtime.stops()[0] 的同一份逻辑），
    # 然后在 select 发生前把观察任务挂起。stop 本身不抛，switch 能正常走到 select。
    return guard.wrap(runtime)


async def _refuse_switch_stop():

    raise RuntimeError(
        "机器人生产运行时还在启动（或已停止），禁止在此时切号；"
        "请等启动完成后再切换（避免半启动状态按旧号继续）")


def _account_switch_stops():
    """admin 每次切号现取：返回当前运行时的 stop 回调（未就绪 -> 拒绝，不是 501）。"""
    runtime = _RUNTIME
    if runtime is None or runtime.state in ("created", "starting", "stopping"):
        return [_refuse_switch_stop]
    return [_make_switch_stop(runtime)]


def _on_switch_observed(result):
    """观察器确认 select 已落盘：写软重启标记（不 os._exit，网页继续活着）。"""
    selected = str((result or {}).get("selected") or "")
    generation = None
    try:
        from accounts import Registry
        account = Registry(_switch_registry_path()).get(selected)
        generation = getattr(account, "handle_generation", None)
    except Exception:                                        # noqa: BLE001
        pass
    marker = _runtime_mod.write_restart_marker(
        selected, generation, reason="account_switch", extra={"observed": result})
    log.critical("=" * 64)
    log.critical("  🔁 账号已切换为 %s（generation=%s），旧生产已停止。",
                 selected or "-", generation)
    log.critical("  本进程不做热切：CFG / Brain / STICKERS / webapp 都是启动期建的，"
                 "只换 reader/sender 会串号。")
    if marker:
        log.critical("  已写重启标记：%s", marker)
    else:
        log.critical("  ⚠️ 重启标记写入失败，请手动重启进程。")
    log.critical("  重启方式：设置 BOT_USE_SELECTED=1 后启动（按 accounts.json.selected 起）。")
    log.critical("=" * 64)


def _on_switch_timeout(result):

    detail = result or {}
    log.critical("⛔ 账号切换：stop 已执行，但 %.0f 秒内没观察到 select 落盘；"
                 "生产保持停止（不恢复旧号，遵守 access.switch 契约）。请人工检查 accounts.json。",
                 float(detail.get("timeout") or 0))


# ============================================================
# 阶段 4：热切（账号运行时对象化 → 依赖清单 → 如实降级）
# ============================================================
# 22 项单例清单（docs/00_契约/10_群级公共池读权限方案.md §7.3.2；报告 docs/工程结构.md 有逐项说明）
# 在本进程里的**现状**。status 取值：
#   objectified   已收进 app/account_runtime.py，切号能换（activation 指向已实现的激活步骤）
#   startup       仍是启动期单例 -> 切号必须重启（本阶段如实降级，不假成功）

#   not_switched  按设计不随号换（全局只读 / 进程级资源）
# ⚠️ 这张表是**判据**，不是文档：_hot_switch_blockers() 只认它。
#    改任何一行 status / activation 都等于改变「能不能热切」，必须同步改测试与报告。
_HOT_SWITCH_DEPENDENCIES = [
    {"id": 1, "item": "CFG / BOT / BH / NAMES / RET", "scope": "账号",
     "where": "app/config_loader.load_config() + accounts/aliases.py（import 期只加载默认账号）",
     "status": "objectified", "activation": "cfg",
     "note": "按号配置：accounts.json 的 alias/subject_id 映射到 config.<alias>.yaml；"
             "默认启动仍在 import 期加载一次（行为逐字节不变），热切激活走 _bind_config 重绑"},
    {"id": 2, "item": "IMG_* / ADJ_* / SU_* / _WF_CFG / _READER_CFG / PENDING_*", "scope": "账号+群",
     "where": "app/bot.py _bind_config()（import 期与热切激活同一份计算）",
     "status": "objectified", "activation": "cfg",
     "note": "配置派生常量已全部收进 _bind_config（同一份代码算 import 期与切号后的值）；"
             "PENDING_MAX/TTL 是进程常量（与账号无关），pending 队列随 GroupState -> 仍由 #8 阻塞"},
    {"id": 3, "item": "STICKERS（表情库）", "scope": "账号",
     "where": "app/account_runtime.py AccountRuntime.reload_stickers()（bot import 期仍是默认进程那份）",
     "status": "objectified", "activation": "stickers",
     "note": "每号一份：私有层 stickers 有 manifest 就用它，否则回落 import 期同一条 resolve"
             "（data/stickers/<id> -> stickers/）；webapp._stickers_dir 已改为从 runtime 取（#12）"},
    {"id": 4, "item": "brain（Brain 实例）", "scope": "账号",
     "where": "app/account_runtime.py AccountRuntime.reload_brain()（bot import 期仍是默认进程那份）",
     "status": "objectified", "activation": "brain",
     "note": "每号一份：ai 段 + summary_keep + persona 路径 + 按号 ai_settings（合并 override/共享池）"
             "+ 模型客户端 + store；webapp 引用 #11，模块级读取 #13 已由 set_active_account 绑定"},
    {"id": 5, "item": "GROUP_NAMES（群名解析器）", "scope": "群级",
     "where": "app/group_names.py 进程单例",
     "status": "objectified", "activation": "group_names",
     "note": "保留单例（群级事实缓存）；切号只 set_reader + set_labels"},
    {"id": 6, "item": "wf / reader（读通道）", "scope": "账号",
     "where": "app/bot.py: wf = WeFlowClient(...) / AlphaClient(...)",
     "status": "objectified", "activation": "reader",
     "note": "AccountRuntime.reader（access.build_reader / attach 注入）"},
    {"id": 7, "item": "sender（发送通道）", "scope": "账号",
     "where": "app/bot.py: sender = build_sender(...)",
     "status": "objectified", "activation": "sender",
     "note": "AccountRuntime.sender（access.build_sender / attach 注入）"},
    {"id": 8, "item": "STATES（GroupState 表）", "scope": "账号×群",
     "where": "app/bot.py: _load_groups(cfg, assets) + AccountRuntime.reload_states()",
     "status": "objectified", "activation": "states",
     "note": "每号一张新表：目标 cfg.bot.groups + 私有 groups.yaml 合并；pending/游标/摘要"
             "都是新的；群名 resolver 在激活里 set_labels/set_reader（#5）"},
    {"id": 9, "item": "SELF_WXID / START_TS", "scope": "账号",
     "where": "AccountRuntime.self_wxid / start_ts + bot get_self_wxid()/get_start_ts()",
     "status": "objectified", "activation": "identity",
     "note": "SELF_WXID 缺省取 account.subject_id（探测到再写回）；START_TS 在账号模式 "
             "start() 落定；_START_GRACE 仍作用于新号自己的启动时刻"},
    {"id": 10, "item": "persona_store.LIVE", "scope": "账号",
     "where": "prompts/persona_store.py: persona_path(account_id) + set_active()",
     "status": "objectified", "activation": "persona",
     "note": "import 期常量已去掉；无账号仍是 data/persona.md；热切激活把管理与 brain "
             "指向同一个 path（私有层 > 旧按号 > 旧公共）"},
    {"id": 11, "item": "webapp.state（store/brain/cfg/router_deps）", "scope": "进程",
     "where": "admin/webapp.py rebind_account_state() + app.state",
     "status": "objectified", "activation": "webapp",
     "note": "重绑 app.state.cfg/brain + router_deps.cfg/_bot_group_id + 账号 id；"
             "status/groups 响应缓存按 app 失效；store 不变（readonly 闸仍由 #14 阻塞）"},
    {"id": 12, "item": "webapp._ai_settings_path / _stickers_dir", "scope": "账号",
     "where": "admin/webapp.py（函数接受 runtime/account_id；app.state.runtime 由 #11 重绑）",
     "status": "objectified", "activation": "webapp",
     "note": "有 runtime 就用它已解析的 ai_settings_path / stickers_dir（与 bot 同一个值）；"
             "没有账号上下文时仍走迁移前解析（默认启动逐字节不变）"},
    {"id": 13, "item": "llm.brain.read_ai_settings / _settings_path", "scope": "账号",
     "where": "llm/brain.py（Brain 自带 account_id/base_dir/_settings_path）",
     "status": "objectified", "activation": "brain",
     "note": "按号读 + accounts.private.resolve_ai_settings 合并（override > 共享池；内置默认不覆盖）；"
             "模块级 set_active_account 由 brain/attach 激活绑定，没绑时仍按进程环境"},
    {"id": 14, "item": "readonly 闸（ReadonlyGate/ReadonlySender）", "scope": "账号",
     "where": "app/readonly.py + AccountRuntime.readonly_gate + bot._READONLY_GATE",
     "status": "objectified", "activation": "readonly",
     "note": "每 runtime 一个 gate：expected 现读 runtime.account_id（不再钉死启动号）；"
             "热切激活把进程闸与 ReadonlySender 一起 rebind 到新运行时的通道"},
    {"id": 15, "item": "账号级限频（USER_LAST/SENT_MIN/SENT_HOUR/SENT_DAY）", "scope": "账号",
     "where": "app/limits.py AccountLimits + AccountRuntime.limits + GroupState.last_sent_ts",
     "status": "objectified", "activation": "limits",
     "note": "每 runtime 一份（跨群共享语义保留）：attach 挂进程原有计数，热切拿新的空计数；"
             "每群最后发送时刻随 GroupState（#8）按号重建"},
    {"id": 16, "item": "群成员动态线程（_DIGEST_STOP）", "scope": "账号×群",
     "where": "app/digest_thread.py DigestWorker + AccountRuntime.digest + memory/member_digest.py",
     "status": "objectified", "activation": "digest",
     "note": "每 runtime 一个 worker：stop 置自己的 Event + 有界 join；账号模式 start() 里按新号重起；"
             "默认启动仍用 _DIGEST_STOP（线程名/日志不变）"},
    {"id": 17, "item": "VECTOR_SEARCH（向量检索）", "scope": "全局",
     "where": "app/bot.py warm_vector_search()",
     "status": "not_switched", "activation": "",
     "note": "一次加载 10s+；按设计不随号换（只换查询上下文）"},
    {"id": 18, "item": "prompt_log / 提示词", "scope": "全局",
     "where": "prompts/",
     "status": "not_switched", "activation": "",
     "note": "提示词模板是全局只读资产"},
    {"id": 19, "item": "llm.registry / abilities / games", "scope": "全局",
     "where": "各模块注册表",
     "status": "not_switched", "activation": "",
     "note": "注册表全局；工具只吃 ctx（设计 §6.4）"},
    {"id": 20, "item": "catchup 游标", "scope": "账号×群",
     "where": "app/catchup.py CatchupSession + AccountRuntime.catchup",
     "status": "objectified", "activation": "catchup",
     "note": "游标/缺口键带账号命名空间（weflow:cursor:<账号>:<群>；无账号仍是旧键）；"
             "热切用新号会话，并在新运行时上挂一次 catchup 任务（旧号游标不会被读到）"},
    {"id": 21, "item": "HTTP client / 连接池", "scope": "账号",
     "where": "reader/sender 内部",
     "status": "objectified", "activation": "channels",
     "note": "随实例 aclose（BotRuntime.stop 已做）"},
    {"id": 22, "item": "webapp 响应缓存（status 5s / groups 10s）", "scope": "进程",
     "where": "admin/webapp.py _RESP_CACHE + admin/routers/_shared.ck()",
     "status": "objectified", "activation": "webapp",
     "note": "缓存键 = app | 账号 | generation | 业务键（_shared.cache_scope）；"
             "rebind_account_state 写 account_id/account_generation 并按 app 前缀清全部代数"},
]

#: 本进程**已实现**的激活步骤 = 派发表 `_hot_switch_activation_steps()` 的键。
#  ⚠️ 阶段 4b 起**不再手写两份清单**（份数 = 假成功的机会，见阶段 4 审计 R3：
#    旧写法「白名单」与「_activate_hot_switch_runtime」各写一份，只加名字不写代码也能放行）。
#    现在 `_HOT_SWITCH_ACTIVATED = frozenset(_hot_switch_activation_steps())`（定义在派发表旁边）。


def _hot_switch_blockers() -> list:
    """当前阻止热切的依赖（空列表 = 可以真热切）。只读，无副作用。"""
    blockers = []
    for dep in _HOT_SWITCH_DEPENDENCIES:
        status = str(dep.get("status") or "")
        activation = str(dep.get("activation") or "")
        if status == "not_switched":
            continue
        if status != "objectified":
            blockers.append({
                "id": dep["id"], "item": dep["item"], "scope": dep["scope"],
                "where": dep["where"], "code": "not_objectified",
                "reason": dep.get("note") or "仍是启动期单例",
            })
            continue
        if activation not in _HOT_SWITCH_ACTIVATED:
            blockers.append({
                "id": dep["id"], "item": dep["item"], "scope": dep["scope"],
                "where": dep["where"], "code": "activation_missing",
                "reason": "已对象化，但激活步骤 %r 未实现（阶段 4b）" % (activation or "-"),
            })
    return blockers


def _hot_switch_report() -> dict:
    """热切就绪报告（ready / unavailable + 逐项原因）。"""
    blockers = _hot_switch_blockers()
    if not blockers:
        # available=True 是"热切真正可用"的显式字段（status=ready 是路由契约里的就绪态；
        # admin 路由只把 unavailable 当降级，所以 ready 会走真 hot_switch）。
        return {"status": "ready", "available": True, "reason": "",
                "blockers": [], "restart_reasons": []}
    return _account_runtime_mod.unavailable_report(
        blockers, total=len(_HOT_SWITCH_DEPENDENCIES))


# ============================================================
# 热切失败闩锁（阶段 4b 第 2 步 · 阶段 4 审计 R2）
# ============================================================
# 审计 R2：热切失败后（生产已停、注册表已切），下一次请求会落到「运行时没在跑」的
# unavailable 分支 -> admin 路由**静默降级软重启** -> 再跑一遍 stop + 再 select 一次
# （generation 再 +1），把半切换掩盖成「切换成功，需重启」。闩锁的规则：
#   · 失败（SwitchAborted / SwitchUnconfirmed / 编排未知异常）后记录目标；
#     SwitchRejected 是**校验阶段**拒绝（生产一根手指没动），不闩锁（改好配置可直接重试）；
#   · 冷却期内**同一目标**直接 500（reason=hot_switch_latched），不再进 hot_switch；
#   · 生产已停（运行时在但没在跑）时，**任何**目标都直接 500 —— 不假装「换一个号就没事」；
#   · 成功即清闩锁；进程重启自动清零（模块级状态）；冷却默认 600 秒（config.runtime.hot_switch_latch_sec）。
_HOT_SWITCH_LATCH = {}
_HOT_SWITCH_LATCH_REASON = "hot_switch_latched"


def _hot_switch_latch_sec() -> float:
    """闩锁冷却秒数（config.runtime.hot_switch_latch_sec，默认 600；非法值回落默认）。"""
    raw = (CFG.get("runtime") or {}).get("hot_switch_latch_sec", 600.0)
    try:
        return max(0.0, float(600.0 if raw is None else raw))
    except (TypeError, ValueError):
        return 600.0


def _hot_switch_latch_state(now=None) -> dict:
    """当前闩锁快照（只读；active=还在冷却期内）。"""
    now = time.time() if now is None else float(now)
    state = dict(_HOT_SWITCH_LATCH)
    at = float(state.get("at") or 0.0)
    cooldown = _hot_switch_latch_sec()
    state["age_sec"] = round(max(0.0, now - at), 3) if at else 0.0
    state["cooldown_sec"] = cooldown
    state["active"] = bool(state.get("account")) and (now - at) < cooldown
    return state


def _latch_hot_switch(account_id: str, exc) -> dict:
    """记录一次热切失败（**冷却期内**只记第一次：后续失败都是同一现场，第一次信息最全）。

    ⚠️ 冷却过期后必须允许覆盖：否则「10 分钟前失败过一次」会让后面真正的失败不再上锁
       （active 按旧 at 算 = 过期），闩锁就形同虚设。
    """
    global _HOT_SWITCH_LATCH
    if _hot_switch_latch_state().get("active"):
        return _hot_switch_latch_state()
    ctx = dict(getattr(exc, "context", None) or {})
    problems = ctx.get("problems") or []
    _HOT_SWITCH_LATCH = {
        "account": str(account_id or ""),
        "code": str(getattr(exc, "code", "") or type(exc).__name__),
        "reason": str(ctx.get("reason") or ""),
        "message": str(exc)[:500],
        "generation": ctx.get("generation"),
        "problems": list(problems) if isinstance(problems, list) else [],
        "at": time.time(),
    }
    state = _hot_switch_latch_state()
    log.error("热切失败已加闩锁：account=%s code=%s reason=%s（冷却 %.0f 秒，不再自动重试）",
              state.get("account") or "-", state.get("code") or "-",
              state.get("reason") or "-", state.get("cooldown_sec") or 0.0)
    return state


def _clear_hot_switch_latch() -> None:
    """清闩锁（热切成功 / 测试 / 人工处理完之后）。"""
    global _HOT_SWITCH_LATCH
    _HOT_SWITCH_LATCH = {}


def _latched_switch_error(target_id, latch) -> Exception:
    """闩锁期内的失败响应：SwitchUnconfirmed -> admin 路由 500，**不降级软重启**。"""
    other = bool(latch.get("account")) and latch.get("account") != target_id
    return _account_runtime_mod.SwitchUnconfirmed(
        _HOT_SWITCH_LATCH_REASON,
        "热切闩锁：上一次热切（目标 %s，code=%s）失败后生产可能已停止；冷却 %.0f 秒内"
        "拒绝再次自动热切%s（不自动重试、不降级软重启，请人工检查后重启进程）"
        % (latch.get("account") or "-", latch.get("code") or "-",
           latch.get("cooldown_sec") or 0.0,
           "（目标 %s 不同，但生产已停，同样拒绝）" % target_id if other else ""),
        reason=_HOT_SWITCH_LATCH_REASON, target_id=target_id, latch=latch)


async def _account_hot_switch(registry, target_id: str) -> dict:
    """admin 每次切号现取的热切 provider（无副作用地拒绝 / 真热切）。

    · 闩锁期内（R2）-> 直接抛 SwitchUnconfirmed -> 500，**不重试、不降级软重启**；
    · 依赖没全部对象化 -> 返回 unavailable（**一根手指都不动**），路由自动降级软重启；
    · 运行时还没建（main 没走完）-> unavailable（此时热切本来就不可能，软重启是唯一路）；
    · 运行时**在但没在跑**（上次热切失败/正在停）-> 直接 500，绝不降级（R2）；
    · 已就绪 -> 走 app/account_runtime.hot_switch（停旧 -> select -> 建新 -> start ->
      回读对账 -> 激活）；失败抛 SwitchRejected/Aborted/Unconfirmed，**不降级不重试**。
    """
    # ⓪ R2：闩锁检查在任何动作之前（连「就绪报告」都不看 —— 表变了也不能重试同一现场）
    latch = _hot_switch_latch_state()
    if latch.get("active"):
        runtime = _ACCOUNT_RUNTIME
        running = bool(runtime is not None and getattr(runtime, "running", False))
        if latch.get("account") == target_id or not running:
            raise _latched_switch_error(target_id, latch)
    report = _hot_switch_report()
    if report.get("status") != "ready":
        return report
    runtime = _ACCOUNT_RUNTIME
    if runtime is None:
        return _account_runtime_mod.unavailable_report([{
            "id": 0, "item": "AccountRuntime（账号运行时）", "scope": "账号",
            "where": "app/bot.py main()",
            "code": "runtime_not_ready",
            "reason": "账号运行时还没建（启动没走完），此时不能热切",
        }], total=len(_HOT_SWITCH_DEPENDENCIES))
    if not getattr(runtime, "running", False):
        # 生产已停（上一次热切失败 / 正在收尾）：热切不可能安全完成。
        # 以前这里返回 unavailable -> 路由静默降级软重启（再 stop 一遍、再 select 一次），
        # 那正是审计 R2 说的「把半切换掩盖成切换成功」。现在直接失败。
        raise _account_runtime_mod.SwitchUnconfirmed(
            "runtime_not_running",
            "账号运行时存在但没在跑（state=%r）：拒绝热切，也不降级软重启；"
            "请人工检查后重启进程" % (getattr(runtime, "state", ""),),
            reason="runtime_not_running", target_id=target_id)
    try:
        result = await _account_runtime_mod.hot_switch(
            registry, target_id,
            old_runtimes=[runtime],
            runtime_factory=_build_account_runtime_after_switch,
            on_activated=_activate_hot_switch_runtime,
            logger=log,
        )
    except _account_runtime_mod.SwitchRejected:
        # 校验阶段拒绝（目标停用/不存在）：生产一根手指没动，不闩锁 —— 改好配置可直接重试
        raise
    except BaseException as exc:                              # noqa: BLE001 - 先记账再原样抛
        _latch_hot_switch(target_id, exc)
        raise
    _clear_hot_switch_latch()
    return {
        "status": "switched",
        "account": result.get("account"),
        "generation": result.get("generation"),
        "state": result.get("state"),
        "previous": result.get("previous"),
        "hot_switched": True,
        "elapsed_sec": result.get("elapsed_sec"),
        "runtime": result.get("runtime_describe") or {},
    }


async def _build_account_runtime_after_switch(account, generation=None):
    """按**目标账号**新建完整账号运行时（阶段 4b 第 2 步 · 审计 R1 说的「真工厂」）。

    建出来的东西（全部**新建**，绝不复用旧生产）：
      · cfg        = _config_loader.load_config(account.id)（config.yaml + config.<alias>.yaml）
      · reader/sender = **工厂里就建**（rt.build_channels() -> access.build_reader/build_sender），
        不是等 start 再建，更不是复用旧通道 —— R1 的「start 之前对账」靠它；
      · brain      = AccountRuntime.reload_brain()（ai 段 + persona + 按号 ai_settings + 客户端）；
      · stickers   = AccountRuntime.reload_stickers()（按号路径 + prefer_whale）；
      · states     = _load_groups(目标 cfg, runtime.assets)（#8：配置群 + 私有 groups.yaml）；
      · identity   = account.subject_id -> SELF_WXID；start() 时落定 START_TS（#9）；
      · 任务清单    = poll + sse（use_sse）+ group_names（periodic）+ index（向量 && store）；
      · attached   = False（attach 运行时只是包住启动期对象，绝不能当热切结果 —— R1）。
    ⚠️ #8/#9/#10/#11 已对象化（第 3 步）、#12/#13（第 4a 步）；#14/#15/#16/#20/#22 已由
       第 5 步清掉 —— 依赖表全绿，_account_hot_switch 会真正走到这里（report=ready）。
    ⚠️ 这里任何一步失败都直接抛 -> hot_switch 的 build_failed（不重试、不回滚，fail-closed）。
    """
    acct_id = str(getattr(account, "id", "") or "").strip()
    if not acct_id:
        raise ValueError("按号建运行时需要 account.id（拿到 %r）" % (account,))
    cfg = _config_loader.load_config(
        acct_id, base_dir=BASE_DIR, registry_path=_switch_registry_path(), logger=log)
    bot_cfg = cfg.get("bot") if isinstance(cfg.get("bot"), dict) else {}
    labels = {}
    sandbox = set()
    for group in (bot_cfg.get("groups") or []):
        if not isinstance(group, dict):
            continue
        gid = str(group.get("id") or "").strip()
        if not gid:
            continue
        labels[gid] = str(group.get("label") or "")
        if group.get("sandbox"):
            sandbox.add(gid)
    specs = [_runtime_mod.TaskSpec("poll", loop_poll)]
    if (cfg.get("weflow") or {}).get("use_sse", True):
        specs.append(_runtime_mod.TaskSpec("sse", loop_sse))
    if GROUP_NAMES.periodic:
        # 群名解析器是群级共享单例（#5）—— 缓存保留，只换 reader/labels；
        # 旧运行时的 run_forever 任务随旧 BotRuntime 取消，新运行时必须重新挂一条。
        specs.append(_runtime_mod.TaskSpec("group_names", GROUP_NAMES.run_forever))
    if (cfg.get("retrieve") or {}).get("use_vector", True) and store is not None:
        specs.append(_runtime_mod.TaskSpec("index", loop_index))
    if store is not None:
        specs.append(_runtime_mod.TaskSpec("pool_sync", loop_pool_sync))
    stop_timeout = 10.0
    try:
        stop_timeout = float((cfg.get("runtime") or {}).get("stop_timeout", 10.0) or 10.0)
    except (TypeError, ValueError):
        stop_timeout = 10.0

    # 没有记忆库 / store 关掉 -> None（依赖表 activation=digest 的步骤容忍它）。
    digest_worker = None
    _digest_db = _store_db_path(cfg) if store is not None else ""
    if _digest_db:
        digest_worker = _digest_thread_mod.DigestWorker(
            cfg, _digest_db, account_id=acct_id, logger=log)
    runtime = _account_runtime_mod.AccountRuntime(
        account, config=cfg, base_dir=str(BASE_DIR), name="account-runtime",
        group_names=GROUP_NAMES, group_labels=labels,
        tasks=specs,
        stoppers=[digest_worker.stop] if digest_worker is not None else [],
        store=store,
        kb_dir=str(DEFAULTS_DIR / "knowledge"),
        sandbox_groups=sandbox,
        sticker_prefer_whale=_account_runtime_mod.sticker_prefer_whale(cfg),

        limits=_limits_mod.AccountLimits(),

        digest_worker=digest_worker,

        catchup_session=catchup.session_for(store, cfg, account_id=acct_id, logger=log),
        stop_timeout=stop_timeout,
        epoch=generation,
        logger=log,
    )
    # #14：只读闸绑定**这个**运行时（expected 现读 runtime.account_id）。

    runtime.readonly_gate = _readonly_mod.ReadonlyGate(
        _switch_registry_path(), runtime=runtime)
    # 通道 / 表情库 / 脑都在**工厂里**建好（不是拖到 start）：
    #   · 通道：start 之前就能对账「不是旧 reader/sender」（R1 的第一道判据）；
    #   · 表情库 -> 脑：脑里注入的标签表就是这本表情库（顺序不能反）。
    # 任何一步失败都直接抛 -> hot_switch 的 build_failed（不重试、不回滚）。
    await runtime.build_channels()
    runtime.reload_stickers()
    runtime.reload_brain(sandbox_groups=sandbox)
    # #8：按目标号重建 GroupState 表（配置群 + 私有 groups.yaml 合并；见 _load_groups）。
    # 必须在 brain 建好之后：_load_groups 要读 runtime.assets（私有层路径已就绪）。
    states = _load_groups(cfg, assets=runtime.assets)
    if not states:
        raise RuntimeError("目标号 %s 没有任何群（bot.groups / groups.yaml 都为空）："
                           "拒绝建一个不监听群的运行时" % acct_id)
    labels = {gid: st.alias for gid, st in states.items()}
    sandbox = {gid for gid, st in states.items() if st.sandbox}
    runtime.reload_states(states, group_labels=labels)
    if runtime.brain is not None:
        runtime.brain.sandbox_groups = set(sandbox)
    return runtime


# ------------------------------------------------------------
# 激活步骤（**声明 = 实现**：派发表是唯一事实来源，白名单从它派生）
# ------------------------------------------------------------
def _activate_cfg_step(new_runtime, result=None) -> None:
    """#1：把进程内 CFG/BOT/BH/NAMES/RET/_SELF_NAMES 重绑到新账号的配置。"""
    cfg = getattr(new_runtime, "cfg", None)
    if not isinstance(cfg, dict) or not cfg:
        # 依赖表宣称 cfg 已对象化却没有配置 = 半切换 -> fail-closed（宁可不切）
        raise RuntimeError("热切激活失败：新运行时没有 cfg（拒绝半切换，见依赖表 #1）")
    _bind_config(cfg)


def _activate_brain_step(new_runtime, result=None) -> None:

    global brain
    new_brain = getattr(new_runtime, "brain", None)
    if new_brain is None:
        # 依赖表宣称 #4 已对象化却没有脑 = 半切换 -> fail-closed（宁可不切）
        raise RuntimeError("热切激活失败：新运行时没有 brain（拒绝半切换，见依赖表 #4）")
    brain = new_brain
    try:
        import llm.brain as _brain_mod
        _brain_mod.set_active_account(
            str(getattr(new_runtime, "account_id", "") or ""),
            base_dir=str(getattr(new_runtime, "base_dir", "") or BASE_DIR),
            settings_path=str(getattr(new_brain, "_settings_path", "") or ""))
    except Exception as exc:                                   # noqa: BLE001 - 绑不上就是半切换
        raise RuntimeError("热切激活失败：模块级模型设置读取绑不到新号（#13）：%s: %s"
                           % (type(exc).__name__, exc)) from exc


def _activate_stickers_step(new_runtime, result=None) -> None:

    global STICKERS
    new_stickers = getattr(new_runtime, "stickers", None)
    if new_stickers is None:
        raise RuntimeError("热切激活失败：新运行时没有 stickers（拒绝半切换，见依赖表 #3）")
    STICKERS = new_stickers


def _activate_states_step(new_runtime, result=None) -> None:

    global STATES
    states = getattr(new_runtime, "states", None)
    if not isinstance(states, dict) or not states:
        raise RuntimeError("热切激活失败：新运行时没有群状态表（拒绝无群/半切换，见依赖表 #8）")
    STATES = states
    labels = {gid: st.alias for gid, st in states.items()}
    GROUP_NAMES.set_labels(labels)
    GROUP_NAMES.set_on_change(_apply_group_name)
    _apply_all_group_names()
    brain_obj = getattr(new_runtime, "brain", None)
    if brain_obj is not None:
        try:
            brain_obj.sandbox_groups = {gid for gid, st in states.items() if st.sandbox}
        except Exception:                                     # noqa: BLE001 - 激活不能因摘要失败半途
            pass


def _activate_identity_step(new_runtime, result=None) -> None:

    global SELF_WXID, START_TS
    account = getattr(new_runtime, "account", None)
    self_wxid = str(getattr(new_runtime, "self_wxid", "") or "").strip()
    if not self_wxid:
        self_wxid = str(getattr(account, "subject_id", "") or "").strip()
    try:
        start_ts = int(getattr(new_runtime, "start_ts", 0) or 0)
    except (TypeError, ValueError):
        start_ts = 0
    if not start_ts:
        start_ts = int(time.time())
    SELF_WXID = self_wxid
    START_TS = start_ts
    try:
        new_runtime.bind_identity(self_wxid=self_wxid, start_ts=start_ts)
    except Exception:                                         # noqa: BLE001 - 替身运行时没有该方法
        pass


def _activate_persona_step(new_runtime, result=None) -> None:

    from prompts import persona_store
    account_id = str(getattr(new_runtime, "account_id", "") or "").strip()
    path = getattr(new_runtime, "persona_path", None)
    if not account_id and not path:
        raise RuntimeError("热切激活失败：新运行时既没有账号 id 也没有人设路径"
                           "（拒绝半切换，见依赖表 #10）")
    persona_store.set_active(account_id or None, path=path)


def _activate_webapp_step(new_runtime, result=None) -> None:

    from admin import webapp as _webapp
    app = _WEBAPP_APP
    if app is None:
        # 默认启动路径（不设 BOT_USE_SELECTED）里 app 是 start_webapp 内部建的，
        # bot 没有引用；webapp 自己记一份 _ACTIVE_APP，切号时从这里拿。
        try:
            app = _webapp.current_app()
        except Exception:                                    # noqa: BLE001
            app = None
    if app is None:
        return
    cfg = getattr(new_runtime, "cfg", None)
    if not isinstance(cfg, dict) or not cfg:
        raise RuntimeError("热切激活失败：新运行时没有 cfg（webapp 无法重绑，见依赖表 #1）")
    _webapp.rebind_account_state(
        app,
        cfg=cfg,
        brain=getattr(new_runtime, "brain", None),
        # #12：页面路径函数从这里取账号/已解析路径（不再按进程环境各拼一遍）
        runtime=new_runtime,
        # 读通道跟着新运行时走（/api/status reader_backend 读它）
        reader=getattr(new_runtime, "reader", None),
        account_id=str(getattr(new_runtime, "account_id", "") or ""),
        generation=(result or {}).get("generation"),
    )


def _activate_reader_step(new_runtime, result=None) -> None:

    global wf
    reader = getattr(new_runtime, "reader", None)
    if reader is None:
        raise RuntimeError("热切激活失败：新运行时没有 reader（拒绝半切换）")
    wf = reader


def _activate_sender_step(new_runtime, result=None) -> None:

    global sender
    new_sender = getattr(new_runtime, "sender", None)
    if new_sender is None:
        raise RuntimeError("热切激活失败：新运行时没有 sender（拒绝半切换）")
    sender = new_sender


def _activate_group_names_step(new_runtime, result=None) -> None:

    reader = getattr(new_runtime, "reader", None)
    if reader is None:
        raise RuntimeError("热切激活失败：新运行时没有 reader（拒绝半切换）")
    GROUP_NAMES.set_reader(reader)
    labels = getattr(new_runtime, "group_labels", None) or {}
    if labels:
        GROUP_NAMES.set_labels(labels)


def _activate_readonly_step(new_runtime, result=None) -> None:

    gate = getattr(new_runtime, "readonly_gate", None)
    if gate is None:
        gate = _readonly_mod.ReadonlyGate(_switch_registry_path(), runtime=new_runtime)
    bind = getattr(gate, "bind_runtime", None)
    if callable(bind):
        bind(new_runtime)
    try:
        new_runtime.readonly_gate = gate          # AccountRuntime 的 setter 会再绑一次（幂等）
    except Exception:                            # noqa: BLE001 - 替身运行时只读属性
        pass
    if _READONLY_GATE is None and not _bot_use_selected():
        return                                   # 默认启动没有闸：不新建进程级状态
    inner = getattr(new_runtime, "sender", None)
    if inner is None:
        raise RuntimeError("热切激活失败：只读闸没有可包装的新 sender（拒绝半切换，见依赖表 #14）")
    _bind_readonly_gate(gate, inner=inner)
    _publish_readonly_state(gate.status())


def _activate_limits_step(new_runtime, result=None) -> None:

    limits = getattr(new_runtime, "limits", None)
    if limits is None:
        limits = _limits_mod.AccountLimits()
        try:
            new_runtime.limits = limits
        except Exception:                                    # noqa: BLE001 - 只读属性替身
            pass
    _bind_limits(limits)


def _activate_digest_step(new_runtime, result=None) -> None:

    global _DIGEST_WORKER
    worker = getattr(new_runtime, "digest", None)
    if worker is None:
        ensure = getattr(new_runtime, "ensure_digest_worker", None)
        if callable(ensure):
            try:
                worker = ensure()
            except Exception as exc:                             # noqa: BLE001
                log.warning("热切激活：建 digest worker 失败（机器人照常运行）：%s: %s",
                            type(exc).__name__, exc)
                worker = None
        if worker is not None:
            starter = getattr(new_runtime, "start_digest", None)
            if callable(starter):
                try:
                    starter()
                except Exception as exc:                         # noqa: BLE001
                    log.warning("热切激活：起 digest 线程失败（机器人照常运行）：%s: %s",
                                type(exc).__name__, exc)
    if worker is not None:
        starter = getattr(worker, "start", None)
        if callable(starter) and not bool(getattr(worker, "running", False)):
            try:
                starter()                                        # 幂等：已在跑直接 True
            except Exception as exc:                             # noqa: BLE001
                log.debug("digest worker start 失败（不影响切换）：%s: %s",
                          type(exc).__name__, exc)
    _DIGEST_WORKER = worker


async def _run_catchup_for(runtime) -> dict:

    try:
        sess = getattr(runtime, "catchup", None)
        return await catchup.run(
            getattr(runtime, "store", None),
            getattr(runtime, "reader", wf),
            getattr(runtime, "states", None) or get_states(),
            handle,
            getattr(runtime, "cfg", None) or CFG,
            session=sess)
    except Exception as exc:                                     # noqa: BLE001
        log.warning("切号后补拉失败（不影响新号生产）：%s: %s", type(exc).__name__, exc)
        return {"errors": [str(exc)]}


def _activate_catchup_step(new_runtime, result=None) -> None:

    want = str(getattr(new_runtime, "account_id", "") or "")
    sess = getattr(new_runtime, "catchup", None)
    if sess is None:
        binder = getattr(new_runtime, "bind_catchup", None)
        if callable(binder):
            try:
                sess = binder(None)
            except Exception as exc:                             # noqa: BLE001
                log.debug("热切激活：绑定补拉会话失败：%s: %s", type(exc).__name__, exc)
                sess = None
        if sess is None:
            sess = catchup.session_for(getattr(new_runtime, "store", None),
                                       getattr(new_runtime, "cfg", None) or {},
                                       account_id=want, logger=log)
            try:
                new_runtime.catchup = sess
            except Exception:                                    # noqa: BLE001 - 只读属性替身
                pass
    else:
        binder = getattr(new_runtime, "bind_catchup", None)
        if callable(binder):
            sess = binder(sess)
        else:
            sess.store = getattr(new_runtime, "store", None)
            sess.cfg = getattr(new_runtime, "cfg", None) or {}
    got = str(getattr(sess, "account_id", "") or "")
    if want and got != want:
        raise RuntimeError("热切激活失败：补拉会话属于 %r 而不是目标 %r（游标会串号，"
                           "拒绝半切换，见依赖表 #20）" % (got, want))
    catchup.set_active_session(sess)
    inner = getattr(new_runtime, "bot_runtime", None)
    if inner is not None and getattr(inner, "running", False) and sess.store is not None:
        try:
            inner.add_task("catchup", lambda: _run_catchup_for(new_runtime))
        except Exception as exc:                                 # noqa: BLE001 - 补拉不能挡住切换
            log.warning("切号后补拉任务挂载失败（新号照常跑）：%s: %s",
                        type(exc).__name__, exc)


def _activate_channels_step(new_runtime, result=None) -> None:
    """#21：内部 BotRuntime（任务句柄）+ 当前账号运行时引用。"""
    global _RUNTIME, _ACCOUNT_RUNTIME
    inner = getattr(new_runtime, "bot_runtime", None)
    if inner is not None:
        _RUNTIME = inner
    _ACCOUNT_RUNTIME = new_runtime


def _hot_switch_activation_steps() -> dict:
    """激活步骤派发表（**唯一**声明处；依赖表 activation 只能取这里的键）。

    键顺序 = 执行顺序：配置（其它步骤的输入）-> 脑/表情库 -> 群状态 -> 身份 -> 人设 ->
    通道 -> 群名 -> webapp -> 运行时句柄。
    ⚠️ 加键 = 同时声明「能激活」并且**真的有实现**；_activate_hot_switch_runtime 会按这张表
       逐个执行，所以不存在「只加名字不写代码」的假成功（阶段 4 审计 R3）。
    """
    return {
        "cfg": _activate_cfg_step,
        "brain": _activate_brain_step,
        "stickers": _activate_stickers_step,
        "states": _activate_states_step,
        "identity": _activate_identity_step,
        "persona": _activate_persona_step,
        "reader": _activate_reader_step,
        "sender": _activate_sender_step,
        "group_names": _activate_group_names_step,
        "webapp": _activate_webapp_step,
        "readonly": _activate_readonly_step,
        "limits": _activate_limits_step,
        "digest": _activate_digest_step,
        "catchup": _activate_catchup_step,
        "channels": _activate_channels_step,
    }


#: 与派发表**物理绑定**：加一个键 = 同时「声明能激活」+「真的有实现」（审计 R3）
_HOT_SWITCH_ACTIVATED = frozenset(_hot_switch_activation_steps())


def _activate_hot_switch_runtime(new_runtime, result=None) -> None:
    """激活：把进程内模块级引用切到新运行时（只覆盖已对象化的部分）。

    覆盖：cfg(#1，含 #2 的派生常量) / brain(#4，含模块级读取 #13) / stickers(#3) /
          states(#8) / identity(#9) / persona(#10) / reader(#6) / sender(#7) /
          群名(#5) / webapp(#11，含页面路径 #12 与响应缓存 #22) / readonly(#14) /
          限频(#15) / digest(#16) / catchup(#20) / 内部 BotRuntime(#21)。
    ⚠️ 依赖表已全部清零（阶段 4b 第 5 步）：22 项全为 objectified/not_switched，
       所以 _hot_switch_report().status == "ready"，本函数才会被真正调用。
    ⚠️ 先校验再动手：reader/sender/cfg/brain/stickers/states/persona/设置路径
       缺任何一个都在**改任何状态之前**抛（绝不半切换；测试断言 wf/sender/CFG 原样）。
    """
    steps = _hot_switch_activation_steps()
    # ⚠️ **先把全部硬前提校验完再动手**：任何一步抛在别的步骤之后，都会留下
    #    「CFG 已换、通道没换」这类半切换。所以下面没有任何赋值，只有检查。
    reader = getattr(new_runtime, "reader", None)
    new_sender = getattr(new_runtime, "sender", None)
    if reader is None or new_sender is None:
        raise RuntimeError("热切激活失败：新运行时没有 reader/sender（拒绝半切换）")
    if "cfg" in steps:
        cfg = getattr(new_runtime, "cfg", None)
        if not isinstance(cfg, dict) or not cfg:
            raise RuntimeError("热切激活失败：新运行时没有 cfg（拒绝半切换，见依赖表 #1）")
    if "brain" in steps and getattr(new_runtime, "brain", None) is None:
        raise RuntimeError("热切激活失败：新运行时没有 brain（拒绝半切换，见依赖表 #4）")
    if "brain" in steps:

        _acct = str(getattr(new_runtime, "account_id", "") or "").strip()
        _new_brain = getattr(new_runtime, "brain", None)
        if _acct and not getattr(_new_brain, "_settings_path", None):
            raise RuntimeError("热切激活失败：新号的脑没有模型设置路径"
                               "（拒绝半切换，见依赖表 #13）")
    if "stickers" in steps and getattr(new_runtime, "stickers", None) is None:
        raise RuntimeError("热切激活失败：新运行时没有 stickers（拒绝半切换，见依赖表 #3）")
    if "states" in steps:
        states = getattr(new_runtime, "states", None)
        if not isinstance(states, dict) or not states:
            raise RuntimeError("热切激活失败：新运行时没有群状态表（拒绝无群/半切换，见依赖表 #8）")
    if "persona" in steps and not (
            str(getattr(new_runtime, "account_id", "") or "").strip()
            or getattr(new_runtime, "persona_path", None)):
        raise RuntimeError("热切激活失败：新运行时没有人设身份/路径（拒绝半切换，见依赖表 #10）")
    # #14/#16/#20 的身份校验也必须在**改任何状态之前**：一旦执行到那一步才抛，
    # 前面的 cfg/brain/states 已经换了 = 半切换。替身运行时缺对象不算错（步骤会补/跳过），
    # 但**有对象却指向别的账号** = 工厂给错 = fail-closed。
    _want_acct = str(getattr(new_runtime, "account_id", "") or "").strip()
    if "readonly" in steps:
        _gate = getattr(new_runtime, "readonly_gate", None)
        if (_gate is not None and _want_acct
                and str(getattr(_gate, "expected_account", "") or "").strip() not in ("", _want_acct)):
            raise RuntimeError("热切激活失败：只读闸绑定的是 %r 而不是目标 %r"
                               "（拒绝半切换，见依赖表 #14）"
                               % (getattr(_gate, "expected_account", ""), _want_acct))
    if "digest" in steps:
        _dig = getattr(new_runtime, "digest", None)
        if (_dig is not None and _want_acct
                and str(getattr(_dig, "account_id", "") or "").strip() not in ("", _want_acct)):
            raise RuntimeError("热切激活失败：digest worker 属于 %r 而不是目标 %r"
                               "（拒绝半切换，见依赖表 #16）"
                               % (getattr(_dig, "account_id", ""), _want_acct))
    if "catchup" in steps:
        _sess = getattr(new_runtime, "catchup", None)
        if (_sess is not None and _want_acct
                and str(getattr(_sess, "account_id", "") or "").strip() != _want_acct):
            raise RuntimeError("热切激活失败：补拉会话属于 %r 而不是目标 %r"
                               "（游标会串号，拒绝半切换，见依赖表 #20）"
                               % (getattr(_sess, "account_id", ""), _want_acct))
    # 执行顺序 = 派发表键顺序（校验已全部通过，这里才允许改状态）
    for name, step in steps.items():
        step(new_runtime, result)
    _invalidate_turn_runtime()
    log.warning("热切激活：cfg/brain/表情库/群状态/身份/人设/reader/sender/群名/webapp "
                "已切到 account=%s（generation=%s）",
                getattr(new_runtime, "account_id", "") or "-",
                (result or {}).get("generation"))


async def _attach_account_runtime(runtime, account=None):
    """把账号运行时挂到当前生产运行时（attach 模式；默认启动与热切后都用它）。

    ⚠️ 默认启动零副作用：不建任务、不重新 build 通道、不动 reader/sender、不打 INFO 日志
       （硬约束：不设 BOT_USE_SELECTED 时任务名/顺序/路径/日志逐字节不变）。
    """
    stop_timeout = 10.0
    try:
        stop_timeout = float((CFG.get("runtime") or {}).get("stop_timeout", 10.0) or 10.0)
    except (TypeError, ValueError):
        stop_timeout = 10.0
    rt = _account_runtime_mod.AccountRuntime(
        account if account is not None else getattr(runtime, "account", None),
        config=CFG,
        base_dir=str(BASE_DIR),
        name="account-runtime",
        reader=getattr(runtime, "reader", None),
        sender=getattr(runtime, "sender", None),
        group_names=GROUP_NAMES,
        group_labels={gid: st.alias for gid, st in get_states().items()},
        persona_path=_persona_path,
        # #3 / #4：attach 模式**只挂引用**（不新建、不打日志）—— 默认启动零副作用。
        # 热切时新运行时由工厂按号新建，激活步骤再把这两个全局换掉。
        brain=brain,
        stickers=STICKERS,
        store=store,
        # #8 / #9：attach 只挂进程已有值（不新建对象、不改写默认启动语义）
        states=get_states(),
        self_wxid=get_self_wxid(),
        start_ts=get_start_ts(),
        # #14：启动期已有的只读闸直接挂到运行时（不重绑、不新建 —— 默认路径仍是 None）
        readonly_gate=_READONLY_GATE,
        # #15：attach 挂**进程原有那份**限频状态（计数连续；默认启动语义不变）
        limits=_ACTIVE_LIMITS,
        # #20：attach 挂进程当前补拉会话（默认启动 = 无账号默认会话，键格式不变）
        catchup_session=catchup.active_session(),
        bot_runtime=runtime,
        stop_timeout=stop_timeout,
        logger=log,
    )
    await rt.start()
    # #15：确认进程限频状态就是运行时那份（attach 传的就是 _ACTIVE_LIMITS，幂等；
    # 写成显式调用是为了让"当前限频属于哪个运行时"只有一处真相）。
    _bind_limits(rt.limits)
    # #10：让管理台的人设读写与 brain 指向同一个文件（有账号时；默认无账号仍是
    # data/persona.md，由 persona_store 的环境变量路径决定，行为不变）。
    if rt.account_id:
        try:
            from prompts import persona_store
            persona_store.set_active(rt.account_id, path=rt.persona_path)
        except Exception as _e:                              # noqa: BLE001 - 热切对象化不能影响启动
            log.debug("绑定当前账号人设路径失败（管理台仍按环境变量）：%s: %s",
                      type(_e).__name__, _e)
    return rt


# ============================================================
# 显式停止事件 + 任务监督（阶段 4b 第 0 步 · 阶段 4 审计 B1）
# ============================================================
# 为什么必须改（审计 §4 复现）：迁移前 main() 用
#     await asyncio.gather(*tasks)
# 等 poll/sse/index/webapp/vector。gather 默认 return_exceptions=False ——
# **任一子任务被 cancel，gather 立刻向 main 抛 CancelledError**。而热切的第一步就是
# `await old_runtime.stop()` -> cancel poll/sse -> main 关 store 退出（进程没了）。
# 也就是说：不修它，热切永远不可能真正可用（软重启路径同样受影响，只是它本来就要重启）。
#
# 修法：
#   1. main 只等「显式停止事件」或「全部任务自然结束」—— 子任务的取消/异常**不再传播**；
#   2. 任务异常逐个记 ERROR（CancelledError 不算错误：那是热切停旧生产的正常动作）；
#   3. finally 里**先** `await _RUNTIME.stop()` **再** `store.close()`（顺序不能反）。
def _request_stop(reason: str = "") -> None:
    """请求 main 收尾退出（幂等；网页「停止」按钮 / 测试 / 将来的信号处理都走这里）。"""
    global _STOP_REASON
    if reason and not _STOP_REASON:
        _STOP_REASON = reason
    try:
        _STOP_EVENT.set()
    except Exception:                                         # noqa: BLE001 - 停止请求绝不能抛
        pass


def _reset_stop_event() -> None:
    """main 启动时清一次（同进程重复跑 main / 测试时，不带着上一次的停止状态）。"""
    global _STOP_REASON
    _STOP_REASON = ""
    try:
        _STOP_EVENT.clear()
    except Exception:                                         # noqa: BLE001
        pass


def _report_task_error(task) -> None:
    """任务结束后的异常记录（取消不算错误；已取过异常的不重复取）。不抛。"""
    if task is None:
        return
    try:
        if not task.done() or task.cancelled():
            return
        exc = task.exception()
    except asyncio.CancelledError:
        return
    except Exception:                                         # noqa: BLE001
        return
    if exc is None:
        return
    try:
        name = task.get_name()
    except Exception:                                         # noqa: BLE001
        name = repr(task)
    log.error("后台任务异常退出：%s：%s: %s", name, type(exc).__name__, exc)


async def _wait_until_stopped(tasks) -> str:
    """等「显式停止」或「全部任务结束」，返回 "stop" / "all_done"。

    ⚠️ **绝不**把子任务的 CancelledError 抛给调用方（这正是不再用 asyncio.gather 的原因）。
    ⚠️ 热切停掉 poll/sse 后 webapp 还在跑 -> 这里不会返回；main 继续服务（进程不退出）。
    ⚠️ 任务异常只记日志，不重启（重不重启是 4b 第 2 步的决定，见报告 §5.3）。
    """
    remaining = [t for t in (tasks or ()) if t is not None]
    if not remaining:
        return "all_done"
    stop_waiter = asyncio.create_task(_STOP_EVENT.wait(), name="stop-wait")
    try:
        while True:
            if _STOP_EVENT.is_set():
                return "stop"
            if not remaining:
                return "all_done"
            done, _pending = await asyncio.wait(
                [stop_waiter, *remaining], return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task is not stop_waiter:
                    _report_task_error(task)
            remaining = [t for t in remaining if not t.done()]
            if stop_waiter.done():
                return "stop"
    finally:
        if not stop_waiter.done():
            stop_waiter.cancel()


async def _shutdown_after_main(runtime, store_obj) -> None:
    """main 的收尾顺序：**先停生产运行时，再关 store**（审计 §4.3 的硬要求）。

    反过来的话（先关 store 再停任务）修复 gather 之后会出现「store 已关、任务还在跑」，
    任何还在用 store 的收尾/对账都会踩空。两侧错误都只记日志，保证另一侧一定执行。
    """
    if runtime is not None:
        try:
            await runtime.stop()
        except Exception as exc:                              # noqa: BLE001
            log.warning("停止运行时失败（继续关 store）：%s: %s", type(exc).__name__, exc)
    if store_obj is not None:
        try:
            store_obj.close()
        except Exception:                                     # noqa: BLE001
            pass


async def main() -> None:
    global START_TS, store, _RUNTIME, _ACCOUNT_RUNTIME

    _T0 = time.time()
    START_TS = int(time.time())
    _reset_stop_event()
    # 测试隔离第一道闸：WXBOT_TEST=1 拒绝线上端口/数据目录；直跑拒绝与线上实例抢端口。
    guard_startup_environment()
    if effective_web_port() in (8789, 8799):
        raise SystemExit("Reserved port")
    acquire_single_instance_lock()

    log_buffer_attached = False
    try:
        from admin import webapp
        webapp.attach_log_buffer(
            level=getattr(logging, str(CFG.get("web", {}).get("log_level", "INFO")).upper(), logging.INFO),
            capacity=int(CFG.get("web", {}).get("log_capacity", 2000)),
        )
        log_buffer_attached = True
    except Exception as e:
        log.warning(f"挂载网页日志缓冲失败：{e}")


    try:
        GROUP_NAMES.set_reader(wf)
        await GROUP_NAMES.refresh(reason="startup")
        _apply_all_group_names()
    except Exception as e:                                   # noqa: BLE001 - 群名不能挡住启动
        log.warning(f"初始化群名失败（回退配置 label / 群 ID）：{type(e).__name__}: {e}")

    log.info("=" * 56)
    # 🔴 任务 B：横幅也走显示名（accounts.json 改了名，启动日志立刻是新名）
    log.info(f" 微信群 AI 机器人：{resolved_bot_name()}")
    for st in get_states().values():
        tag = "🧪" if st.sandbox else "🏠"
        log.info(f"   {tag} {st.label}  {st.gid}")
    log.info(f" 发送方式：{CFG['sender']['mode']}")
    if GROUP_NAMES.periodic:
        log.info(f" 群名跟随：每 {GROUP_NAMES.refresh_sec:.0f} 秒刷新一次（真实群名优先）")
    else:
        log.info(" 群名跟随：只在启动时读一次（bot.group_name_refresh_sec=0）")
    log.info("=" * 56)

    if not get_states():
        log.critical("⛔ config.yaml 里没有配置任何群（bot.groups）")
        sys.exit(1)

    # ---- 记忆库 ----
    db_path = None                     # 下面「群成员动态」线程要用；开库失败时不能是未定义
    if CFG.get("store", {}).get("enabled", True):
        try:
            from storage.store import Store
            db_path = Path(CFG["store"].get("db_path", "data/bot.db"))
            if _sandbox is not None:
                db_path = _sandbox / "bot.db"
            if not db_path.is_absolute():
                db_path = BASE_DIR / db_path
            db_path.parent.mkdir(parents=True, exist_ok=True)
            store = Store(str(db_path))
            brain.store = store
            kb_n = len(store.kb_list())
            log.info(f"🧠 记忆库：{db_path}  知识 {kb_n} 条")
            for st in get_states().values():
                log.info(f"   {st.label}：消息 {store.count(st.gid)} 条")
        except Exception as e:
            log.error(f"打开记忆库失败，将无记忆运行：{e}", exc_info=True)
            store = None

    # ---- 公共工具后端接线（阶段 7）----
    # 管理台「工具」页的 search/summary/kb 声明 uses_backend=True；store/brain 建好之后
    # 在这里绑定。依赖缺失时 bind_default_backends 返回 skipped（不绑定）—— 工具保持
    # fail-closed（backend_not_bound），不会把「没接线」伪装成「查不到」。
    try:
        from app import tool_backends as _tool_backends
        _tb = _tool_backends.bind_default_backends(store=store, brain=brain, cfg=CFG)
        if _tb.get("executable"):
            log.info("🧰 公共工具后端：%s", _tb.get("summary"))
        else:
            log.warning("🧰 公共工具后端未接线（search/summary/kb 会 fail-closed）：%s",
                        _tb.get("summary"))
    except Exception as e:                                         # noqa: BLE001
        log.warning("公共工具后端接线失败（工具保持 fail-closed）：%s: %s",
                    type(e).__name__, e)

    # ---- ① Web 管理页面：**尽早起**（页面只读 SQLite/config，不用等 WeFlow）----
    # 用户诉求：「每次重启有 43 秒网页打不开」—— 先把页面点着，再慢慢初始化。
    web_task = _start_webapp_task(log_buffer_attached) if SU_WEBAPP_EARLY else None
    if web_task is not None:
        log.info(f"⚡ webapp 已提前启动（启动后 {time.time() - _T0:.1f} 秒）")

    # ---- ② 向量检索：**后台加载**（~11 秒不阻塞启动；未就绪时检索自动回落 2-gram）----
    global VECTOR_SEARCH
    vector_task = None
    if RET.get("use_vector", True) and store is not None:
        if SU_VECTOR_ASYNC:
            vector_task = asyncio.create_task(warm_vector_search(), name="vector")
        else:
            await warm_vector_search()          # 退回开关：老行为（同步阻塞加载）

    # ---- ③ 账号守卫：必须**最先过**（不是小号就不该继续初始化）----
    await check_account()

    # ---- ④ WeFlow 初始化：并发（原来 6 次串行 HTTP ≈ 17 秒）----
    _t_wf = time.time()
    if SU_PARALLEL:

        asyncio.create_task(_step_health(), name="wf-health")
        await _bootstrap_weflow()
    else:
        h = await wf.health()
        log.info(f"WeFlow: {h}")
        await load_names()
        await probe_self_wxid()
        await restore_history()
        await seed_last_id()
    # 依赖表 #20：补拉游标按**当前账号**命名（BOT_ACCOUNT / BOT_USE_SELECTED 时带账号前缀；
    # 不设 BOT_* 时仍是迁移前的 weflow:cursor:<gid>，行为逐字节不变）。
    _bind_catchup_session()
    await catchup.run(store, wf, get_states(), handle, CFG,
                      session=catchup.active_session())   # 🔴 停机补拉（普通只记不回；未回复 @ 自动补回）
    log.info(f"⚡ WeFlow 初始化完成：{time.time() - _t_wf:.1f} 秒（{'并发' if SU_PARALLEL else '串行'}）")

    if web_task is None:                        # 退回开关：老顺序（WeFlow 之后才起页面）
        web_task = _start_webapp_task(log_buffer_attached)

    # ---- ⑤ 生产运行时对象化：poll/sse 的 Task 句柄由 BotRuntime 持有 ----
    # ⚠️ 默认行为不变：注入的就是启动期已经建好的 wf/sender（**不重新 build**），
    #    任务名 / 创建顺序 / 后面 tasks 列表的顺序与迁移前一致。
    _rt_timeout = 10.0
    try:
        _rt_timeout = float((CFG.get("runtime") or {}).get("stop_timeout", 10.0) or 10.0)
    except (TypeError, ValueError):
        _rt_timeout = 10.0
    _specs = [_runtime_mod.TaskSpec("poll", loop_poll)]
    if CFG["weflow"].get("use_sse", True):
        _specs.append(_runtime_mod.TaskSpec("sse", loop_sse))
    # 群名跟随：定期刷新（refresh_sec=0 时不加任务，只在启动时读过那一次）
    if GROUP_NAMES.periodic:
        _specs.append(_runtime_mod.TaskSpec("group_names", GROUP_NAMES.run_forever))
    if store is not None:
        _specs.append(_runtime_mod.TaskSpec("pool_sync", loop_pool_sync))
    _RUNTIME = _runtime_mod.BotRuntime(
        account=_current_account_obj(),
        config=CFG,
        name=str(BOT.get("name") or "bot"),
        reader=wf,
        sender=sender,
        tasks=_specs,
        # 群成员动态是**线程**不是 asyncio 任务 -> 用 threading.Event 当额外 stopper。
        stoppers=[_DIGEST_STOP.set] if db_path is not None else [],
        stop_timeout=_rt_timeout,
        logger=log,
    )
    await _RUNTIME.start()
    tasks = list(_RUNTIME.tasks)          # poll, sse（顺序不变）
    if web_task is not None:
        tasks.append(web_task)
    if vector_task is not None:
        tasks.append(vector_task)
    # 后台增量编码：保证向量索引不会落后于新消息（内部会先等向量检索就绪）

    if RET.get("use_vector", True) and store is not None:
        tasks.append(_RUNTIME.add_task("index", loop_index))
    # ---- ⑤.1 账号运行时对象化（阶段 4）----
    # 把「可安全热切」的资产（reader/sender/群名/人设/私有资产）收进 AccountRuntime。
    # ⚠️ attach 模式：复用上面已建好的 wf/sender/_RUNTIME，**不建任务、不重新 build 通道、
    #    不打 INFO 日志** —— 默认启动的任务名/顺序/路径/日志逐字节不变。
    # ⚠️ 失败只 debug：默认生产不能因为「热切对象没建起来」而受影响。
    try:
        _ACCOUNT_RUNTIME = await _attach_account_runtime(_RUNTIME)
    except Exception as _e:                                  # noqa: BLE001
        log.debug("账号运行时对象化失败（默认生产不受影响；热切会被判为不可用）：%s: %s",
                  type(_e).__name__, _e)
    # 💓 炼库心跳「已就绪」行（2026-10-01）：心跳只在**窗口到期**那一刻写，重启后群里没人说话

    #    这里主动报一句，把「没上线」和「上线了但还没消息」分开。内部整段兜住，绝不影响启动。
    try:
        forge_kb.startup_line(CFG.get("forge_kb") or {}, store)
    except BaseException:                                      # noqa: BLE001
        pass
    log.info(f"启动 {len(tasks)} 个任务：{[t.get_name() for t in tasks]}")
    log.info(f"✅ 启动流程走完：{time.time() - _T0:.1f} 秒"
             f"（webapp={'已起' if web_task else '关'}，向量={'后台加载中' if vector_task else '同步/关'}）")

    # 全部任务都起来了才起「群成员动态」刷新线程 —— 不能拖慢启动
    if db_path is not None:
        try:
            _start_member_digest_thread(str(db_path))
        except Exception as e:  # noqa: BLE001
            log.warning(f"群成员动态自动刷新启动异常（机器人照常运行）：{e}")

    # 🔴 阶段 4b 第 0 步：**不再** `await asyncio.gather(*tasks)`。
    #    gather 在任一子任务被 cancel 时会向 main 抛 CancelledError —— 热切停 poll/sse
    #    就会把进程带走（审计 §4 已用真 BotRuntime 复现）。现在：
    #      · 只等「显式停止事件」（_request_stop）或「全部任务自然结束」；
    #      · 任务异常只记 ERROR，不传播、不退出（CancelledError 不算错误）。
    try:
        _waited_for = await _wait_until_stopped(tasks)
        log.debug("生产任务等待结束（%s，reason=%s），开始收尾",
                  _waited_for, _STOP_REASON or "-")
    finally:
        # ⚠️ 顺序不能反：先停运行时（cancel 任务 + 关通道），再关 store。
        await _shutdown_after_main(_RUNTIME, store)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("已退出（Ctrl+C）")
    except asyncio.CancelledError:
        # 管理页面点「停止机器人」时走这里：webapp 会 cancel 掉其它 task。
        # 这是正常关闭路径，不是错误，别让它打出一堆 traceback 吓人。
        log.info("机器人已停止（管理页面触发的优雅关闭）")
    except SystemExit:
        raise
    except Exception as e:
        log.critical(f"异常退出: {e}", exc_info=True)
    finally:
        # 🔴 中7（审计）：关停时要**唤停调度线程** —— 否则它继续 `time.sleep(6h)`、进程退不干净
        #    （原来 `_DIGEST_STOP` 建了但没人 `.set()`）；配 member_digest 的 `stop.wait` -> 立刻醒。
        try:
            if not _DIGEST_STOP.is_set():
                _DIGEST_STOP.set()
                log.info("已通知群成员动态调度线程停止")
        except Exception:
            pass
        # #16：热切后的那条线程有自己的停止信号（不共用 _DIGEST_STOP），关停时一并停。
        try:
            if _DIGEST_WORKER is not None:
                _DIGEST_WORKER.stop()
                _DIGEST_WORKER.join(_digest_thread_mod.JOIN_TIMEOUT)
        except Exception:
            pass
        try:
            if store is not None:
                store.close()
        except Exception:
            pass
        release_lock()
        log.info("清理完成，进程已退出")
