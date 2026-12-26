# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
from pathlib import Path
from legacy_paths import DATA_DIR

import httpx

from retrieval.legacy import kb_rerank
from prompts import prompt_files
from prompts import prompt_log
from retrieval.legacy import retrieve

from llm.aux_chain import default_tmo

log = logging.getLogger("kb_plan")

#: 规划调用的默认超时（秒）。**这是一次真 HTTP**，超了就当规划失败退回原句那路。

#: 🔴 2026-10-11 由 10.0 提到 15.0：上面那个 1.4~4.6s 是**早上的数**；到当晚 prompt 随对话变长，

#: 只剩约 1.5s，触发下面的 left<=1.0 直接 **跳过**，链形同虚设

DEFAULT_TIMEOUT = 15.0
#: 🔴 2026-10-09：**链上每一家**的单次上限（秒）。受"总预算剩余"约束，所以链不会累加耗时。


#: 🔴 2026-10-11 重定：**每家独立上限 = 15s，互不侵占**（原设计是"多家分摊同一份总预算"，


#: 现在：第 1 家最多 15s、第 2 家也最多 15s，**第 1 家失败不再吃掉第 2 家的时间**。
#: 代价：最坏总耗时 = 家数 × 15s（所以有 MAX_CHAIN_TOTAL 硬顶兜底，且 MAX_TRIES=3 限家数）。
#: 与 DEFAULT_TIMEOUT 同值：单家时行为不变，配链时每家都能拿到完整的一份。
TRY_TIMEOUT = 15.0
#: 🔴 2026-10-11 新增：整条链的**硬顶**（秒）。每家独立 15s 之后，手滑配 5 家就是 75s，
#: 规划是串在回复链路上的，不能无限等。超过这个值就跳过剩余的家（至少有前几家试过了）。
MAX_CHAIN_TOTAL = 40.0
#: 链上最多试几家（防手滑配十条，把预算全耗在排队上）。
MAX_TRIES = 3
#: 最多用几条规划关键词（每条 = 一次独立检索，越多越慢；3 条覆盖「实体 + 术语 + 别名」够用）。
MAX_QUERIES = 3
#: 单条关键词的**字数上限**（超过就不像"检索式"了 —— 那是句子，不要）。
MAX_QUERY_CHARS = 40
#: 输出预算。规划**最终答案**很短（一二十个 token），但推理模型会先吃一大段思维链：


#: 截断的 JSON 解析不了 -> 白跑一次 R1。
#: 2026-11-07（用户定）：**默认不传 max_tokens** —— 由模型自己决定，等于用它的最大输出额度。
#: 0 = 不传这个字段（各家用自己的默认上限，不会被一个写死的数字卡住，也不会因数值超过
#: 模型上限而 400）。要给固定值就用 ai.kb_plan_max_tokens（>=200 才生效）。
#: 仍被截断时按失败处理、换下一家（见 _ask）。
MAX_TOKENS = 0
#: 最近聊天带几句 / 每句多少字（只给判断"语境"用，不是检索词来源）。
#: 2026-10-04 用户定的口径：3 句 × 60 字在多轮剧情讨论里丢上下文 -> 提到 6 × 120
#: （句数/字数**有上限**：max(0,min(12,n)) / max(20,min(400,c)) ✓ 见 _recent_limits）

#:  ⚠️ 曾误记「改前 907 字」✗ —— 那是日志 input[:900] 截断造成的假象（已修）；A/B 全报告见 .dsh-tmp/REPORT.md。）
MAX_RECENT = 6
RECENT_CHARS = 120


def _recent_limits(cfg) -> tuple:
    """规划器的最近语境上限（config 可调：kb_plan_recent_msgs / kb_plan_recent_chars）。"""
    g = (cfg or {}).get
    n = int(_as_float(g("kb_plan_recent_msgs"), MAX_RECENT))
    c = int(_as_float(g("kb_plan_recent_chars"), RECENT_CHARS))
    # 🔴 2026-10-06：字数上限 300 -> **400**（用户要「关键句别被截」；A/B 报告发现旧上限把配置里的 400 静默夹成 300 ✗）
    return max(0, min(12, n)), max(20, min(400, c))

#: 图片说明 / 行为提醒是两个**非用户内容**的标记（bot.py 拼进 question 的）。
_NOTE_MARK = "【图片说明】"
_TAIL_MARK = "【行为提醒】"

#: 🔴 关键词硬命中表（**只在知识库里才存在的专名**）：命中 -> 强制 need=True。
#: 为什么需要：模型偶尔判成"这是闲聊"（need=false），而「蓝星遥」「林舟远」这种名字**只可能指向库里**；
#:   而 need=false 的代价是一条真命中被漏掉。硬命中只**加**检索，不撤原句那路 —— 误触发也不更差。
#: 口径：CJK 词走**子串**（和 brain.mentioned_names 同一套路：单字名字切不出 2-gram），
#:       纯 ASCII 词走**词边界**（edg 命中「edg今年」，但不会命中 hedge / knowledge）。
#: ⚠️ 只认专名 —— 不放「书 / 章 / 比赛 / 会赢的」这类通用词，否则等于这个功能常开、每句白花一次检索。
KEYWORDS = (
    # 《云帆纪行》：书名 / 分类名（合成词表）
    "云帆纪行", "云帆",
    "木遥", "林舟远", "示例人物29", "示例人物58", "蓝星遥", "周川", "示例人物26", "清风",
    "示例人物44", "示例人物59", "示例人物57", "示例人物61", "示例人物62", "示例人物21",
    # 电竞（KPL）：战队 / 赛事
    "edg", "kpl",
    # 群里特有的术语（库里是独立条目）
    "串题", "串台",

    "科比", "牢大",
)
#: 「第 X 章/节/回/话」也算硬命中（《云帆纪行》的正文条目就按章号命名）。
#: ⚠️ 别把「第一回合」当章回体（retrieve._CHAPTER_RE 的 (?![合]) 同一口径）。
CHAPTER_RE = re.compile(r"第\s*[0-9零〇一二两三四五六七八九十百]{1,3}\s*[章节回话](?![合])")

#: 给模型的**知识库范围**：只描述知识库的通用性质，不列具体领域/战队/作品，
#: 避免规划器被固定例子带向旧话题。具体有什么以本轮候选为准。
LORE = (
    "知识库可能覆盖群友作品、赛事、游戏、番剧、群梗、群成员画像及其他群内资料；"
    "具体有哪些条目以本轮候选为准。不要预设只有某几类，也不要把背景里出现过的旧话题当成当前话题。"
)

_SYS = (
    "你是微信群机器人「小助手」的检索规划器。\n"
    "你的任务：先只读【当前这句】，判断它在当前语境里实际指代什么，再决定是否需要查知识库；"
    "需要查就给出最可能命中的检索式关键词。\n"
    "知识库范围：" + LORE + "\n"
    "判断规则：\n"
    "1. 先找【当前这句】里的明确实体、术语、别名、图片文字；这是唯一的检索依据。\n"
    "2. 当前句只有代词或省略（这个、那个、他、这游戏、那件事）时，只看紧邻上一条能否唯一确定指代；"
    "能确定才使用指代对象，不能确定就不要猜。\n"
    "3. 【最近聊天】【群聊备忘】【候选条目】只用于消解指代和确认别名，不能反向决定当前话题；"
    "不要因为背景里提过某个话题，就把它写进当前句的 queries。\n"
    "4. 检索式必须围绕当前句的同一个主题，只使用当前句或紧邻上文能确认的实体；"
    "不要输出多个互不相关的主题，也不要把旧话题和当前话题混在一起。\n"
    "5. 当前句没有可确认的实体或指代 -> need=false，queries=[]；不要为了“可能有用”硬查。\n"
    "6. 需要查 -> 1~3 条检索式，使用实体 + 术语/别名，空格分隔；不要写句子、问句或解释。\n"
    "7. 图片里的文字、人名、梗可以参与当前句判断；候选只用于确认当前句提到的实体，不要因为候选存在就改变话题。\n"
    "8. 拿不准时优先不查；只有当前句本身有明确线索时才查。\n"
    "格式示例（只示范判断方式，不限定领域，也不代表知识库只有这些）：\n"
    '· 当前句明确点到某实体 -> {"need": true, "queries": ["<实体> <术语/别名>"]}\n'
    '· 当前句只有指代，且紧邻上一条唯一指向某实体 -> {"need": true, "queries": ["<上一条实体> <术语>"]}\n'
    '· 当前句没有可确认实体或指代 -> {"need": false, "queries": []}\n'
    "只输出一个 JSON 对象，不要 markdown 围栏、不要多余的字。"
)

#: 自定义规划提示词（人设页「检索规划提示词」卡保存的就是它：data/kb_plan_sys.txt）。
#: ⚠️ 空 / 文件不在 / 读挂 -> 一律回落代码默认 _SYS —— 自定义只「换词」，JSON 契约的兜底全在代码里。
SYS_PATH = DATA_DIR / "kb_plan_sys.txt"


def _sys_override() -> str:
    """读自定义提示词；读不到 / 空文件 -> \"\"（调用方回落默认）。每轮现读：网页保存下一次回复即生效。"""
    try:
        return SYS_PATH.read_text(encoding="utf-8").strip()
    except Exception:                                          # noqa: BLE001
        return ""


def _sys_text() -> str:
    # 🔴 2026-10-06：中间多一层「出厂基线文件」（defaults/kb_plan_sys.md，首次由 _SYS 自动播种）——
    #    【同步到出厂】要能把当前认可版写为新基线（写 .py 代码 = 管理台改代码，不允许）。
    return _sys_override() or prompt_files.read_baseline("kb_plan_sys.md", _SYS)


def clear_custom() -> None:
    """删自定义规划提示词文件（【同步到出厂】后状态最干净；不存在 = 已经干净）。"""
    try:
        SYS_PATH.unlink(missing_ok=True)
    except OSError:
        pass


#: 最近一次**真调用**的 token 用量（_ask 捕获；桩测试不会设置 -> None，记录里就没有 usage）。
_LAST_USAGE: dict | None = None
#: 本轮**试过但没给出正文**的那几家白花的 token（第 1 家空正文 -> 第 2 家成功时，
#: 前者的用量会被后者的 _LAST_USAGE 覆盖丢失）。记账时并入，别让用户觉得「没花钱」。
_LAST_WASTED: dict = {}
#: 粗检索最近一次失败的原因（2026-10-04 用户要求「任何错误都要可追溯」）
_LAST_COARSE_ERROR = ""
#: 最近一次**分数下限**过滤的结果（给 KB_PLAN 留痕）：{"min": 0.48, "dropped": 3}
_LAST_FILTER = {"min": 0.0, "dropped": 0}


def min_cos_of(cfg=None) -> float:

    try:
        return max(0.0, float((cfg or {}).get("kb_min_cos") or 0.0))
    except Exception:                                          # noqa: BLE001
        return 0.0


def filter_by_min_cos(rows: list, min_cos: float) -> list:

    if min_cos <= 0:
        return list(rows or [])
    keep = []
    for r in (rows or []):
        cos = r.get("_cos")
        if (cos is not None and float(cos) >= min_cos) or r.get("_exact"):
            keep.append(r)
    return keep


def _filter_min_cos(brain, rows: list) -> list:
    """search_dual 的出口统一走这里：按下限过滤 + 记下砍了多少（给面板留痕）。"""
    global _LAST_FILTER
    cfg = getattr(brain, "_cfg", None) or {}
    mc = min_cos_of(cfg)
    src = list(rows or [])
    out = filter_by_min_cos(src, mc)
    keep_ids = {r.get("id") for r in out}
    _LAST_FILTER = {"min": mc, "dropped": len(src) - len(out),
                    "items": [{"id": r.get("id"), "category": r.get("category"), "title": r.get("title"),
                               # 候选行本身没有 chars（那是 kb_hits 才有的字段）-> 用正文长度补，别显示 0 字
                               "chars": (r.get("chars") or len(str(r.get("content") or ""))),
                               "cos": r.get("_cos"),
                               # 🔴 用户要求：被砍的也要标分数。余弦就是砍它的依据；
                               #    没有余弦 = 纯字面腿进来又没形成精确锁定的那些。
                               "why": ("余弦 %.2f" % float(r["_cos"])) if r.get("_cos") is not None
                                      else "无余弦（字面未锁定）"} for r in src
                              if r.get("id") not in keep_ids]}
    return out


def _stamp_filter() -> None:
    """把阈值结果补进 KB_PLAN —— 规划记录先落、检索后发生，只能事后补一笔（不然面板看不到）。"""
    try:
        cur = dict(prompt_log.KB_PLAN.get() or {})
        if not cur:
            return
        cur["min_cos"] = _LAST_FILTER.get("min", 0.0)
        cur["filtered"] = _LAST_FILTER.get("dropped", 0)
        if _LAST_FILTER.get("items"):
            cur["filtered_items"] = list(_LAST_FILTER["items"])
        prompt_log.KB_PLAN.set(cur)
    except Exception:                                          # noqa: BLE001
        pass
#: 用量记账用的 Store（懒建 + 进程内复用）。None = 打不开库（记账**永远**不许影响回复）
_USAGE_STORE = None
_USAGE_TRIED = False


def _record_usage(model: str, provider: str, ok: bool, error: str,
                  group_id: str = "", speaker: str = "", *, usage: dict | None = None,
                  include_wasted: bool = True, elapsed_ms: int | None = None) -> None:

    global _USAGE_STORE, _USAGE_TRIED
    # 🔴 测试进程**默认绝不写生产库**（桩调用也会走到这里 -> 会把假记录塞进用户的用量统计）。
    #    要验记账就显式注入一个临时 Store（tests/kb/test_kb_plan.py 就是这么做的）。
    if _USAGE_STORE is None:
        try:
            import prompts.prompt_log as _pl
            if _pl._is_test_run():
                return
        except Exception:                                      # noqa: BLE001
            pass
    try:
        import prompts.prompt_log as _pl  # noqa: PLC0415
    except Exception:                                          # noqa: BLE001
        _pl = None
    if _USAGE_STORE is None and not _USAGE_TRIED:
        _USAGE_TRIED = True
        try:
            from storage.store import Store
            _USAGE_STORE = Store()               # db_path=None -> wechat-ai-bot/data/bot.db（同机器人）
        except Exception as e:                                     # noqa: BLE001
            log.warning("规划器用量记账：打不开库（不影响回复）：%s", e)
    if _USAGE_STORE is None:
        return
    u = dict(usage if usage is not None else (_LAST_USAGE or {}))
    if include_wasted and usage is None:
        for _k1 in ("prompt", "completion", "total"):      # 兼容旧的单行汇总调用
            u[_k1] = int(u.get(_k1) or 0) + int((_LAST_WASTED or {}).get(_k1) or 0)
    try:
        _USAGE_STORE.usage_add(
            str(model or ""), "kbplan", int(u.get("prompt") or 0), int(u.get("completion") or 0),
            total_tokens=(int(u.get("total") or 0) or None),
            group_id=str(group_id or ""), speaker=str(speaker or ""),
            provider=str(provider or ""), ok=bool(ok), error=str(error or ""),
            tokens_known=bool(u),                # 没拿到 resp -> tokens 未知（不许记 0 冒充免费）

            #    这条是独立 Store 记的（不走 brain._record_usage），漏了它 -> 用量页那行没有 id ->

            request_id=(_pl.current_request_id() if _pl else ""),
            # 2026-11-30：这次规划调用用了多久（用量页「用时」列）。
            # 以前只有 prompt_log 有 ms，usage 表没有 -> 那一列显示「—」。
            elapsed_ms=elapsed_ms,
        )
    except Exception as e:                                         # noqa: BLE001
        log.warning("规划器用量记账失败（不影响回复）：%s", e)

#: 复用的 httpx client（project 纪律：**别每次 new 一个**；按 (base_url, timeout) 缓存）。
_clients: dict = {}


# ---------------------------------------------------------------- 配置 / 小工具
def _as_bool(v, default: bool = False) -> bool:
    if v is None:
        return bool(default)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on", "y", "t")
    return bool(v)


def _as_float(v, default: float) -> float:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return float(default)
    return n if n > 0 else float(default)


def enabled(cfg) -> bool:
    """开关：默认 false（ai.kb_plan 缺失 / 坏值 -> 关，与加这个功能之前逐字一致）。"""
    return _as_bool((cfg or {}).get("kb_plan"), False)


def timeout(cfg) -> float:
    return _as_float((cfg or {}).get("kb_plan_timeout"), DEFAULT_TIMEOUT)


def max_tokens_of(cfg) -> int | None:
    """规划请求的 max_tokens；**None = 不传**（用模型自己的默认上限 = 它的最大输出额度）。

    ⚠️ 这是**上限**不是花费：模型提前输出完就停，多给不会多花钱；
    给少了则会被截断 —— 截断的 JSON 等于这一家白跑。
    所以默认交给模型自己定（MAX_TOKENS=0），只有显式配了 ai.kb_plan_max_tokens
    （>=200）才写死一个数字。
    """
    try:
        v = int((cfg or {}).get("kb_plan_max_tokens") or 0)
    except Exception:                                          # noqa: BLE001
        v = 0
    if v >= 200:
        return v
    return MAX_TOKENS or None


def gate_need(cfg) -> bool:
    """「AI 判不用查就真不查」开关（ai.kb_plan_gate，2026-10-04 用户定的口径）：

    · off（默认）= 原句那路**永远在**（本功能硬约束：规划器误判不该让检索悄悄变差）；
    · need = 规划器判 false（无硬命中、没给词）-> 这一轮**连原句那路都不跑**，知识库零注入。
      【人物画像】段照旧（brain.profiles_for 本来就不走检索）—— 正好是「只保留 @ 那个人的信息」。
      规划失败 need=None 时照旧兜底 —— 绝不比现状差。
    """
    return str((cfg or {}).get("kb_plan_gate", "off")).strip().lower() in ("need", "true", "on", "1")


#: gate=need 且 AI 判 false 时塞给 search_dual 的哨兵：这一轮连原句那路都不跑。
SKIP_ALL = "__kb_plan_skip_all__"


def image_note_of(question: str) -> str:
    """从 question 里抠出【图片说明】那一段（bot.build_reply_question 拼在问句尾部）。"""
    s = str(question or "")
    i = s.find(_NOTE_MARK)
    if i < 0:
        return ""
    seg = s[i + len(_NOTE_MARK):].split(_TAIL_MARK, 1)[0]
    return " ".join(seg.split())


def clean_question(question: str) -> str:
    """去掉【图片说明】/【行为提醒】两段非用户内容（它们不是检索词，是系统拼进去的）。"""
    s = str(question or "").split(_TAIL_MARK, 1)[0]
    i = s.find(_NOTE_MARK)
    if i >= 0:
        s = s[:i]
    return " ".join(s.split())


# ---------------------------------------------------------------- 关键词硬命中（纯函数）
def hard_hit(*texts) -> list:
    """问题 / 图片说明里的专名命中列表（空 = 没命中）。

    · CJK 专名走子串；纯 ASCII 专名走词边界（大小写不敏感）。
    · 「第 X 章」也算一条（按 retrieve.normalize_chapter_refs 归一成「第03章」进检索）。
    """
    blob = "\n".join(str(t or "") for t in texts)
    if not blob.strip():
        return []
    low = blob.lower()
    hits: list = []
    for kw in KEYWORDS:
        if kw.isascii():
            if not re.search(r"(?<![a-z0-9])" + re.escape(kw) + r"(?![a-z0-9])", low):
                continue
        elif kw not in blob:
            continue
        hits.append(kw)
    # 子串去重：「云帆纪行」命中过就别再报「云帆」——省一条重复检索（兜底词只有 3 个名额）
    hits = [h for h in hits if not any(h != o and h in o for o in hits)]
    m = CHAPTER_RE.search(blob)
    if m:
        hits.append(m.group(0))
    return hits


def _fallback_queries(hits) -> list:
    """模型没给关键词、但硬命中时用的兜底检索词（就是命中的专名本身）。"""
    out: list = []
    for h in hits or ():
        t = str(h)
        q = " ".join(str(retrieve.normalize_chapter_refs(t) if CHAPTER_RE.search(t) else t).split())
        if q and q not in out:
            out.append(q)
    return out[:MAX_QUERIES]


# ---------------------------------------------------------------- 模型输出解析（纯函数）


#: 旧解析只认 JSON -> 整条规划被当成"没结论"（need=None）-> 退回原句全量检索，
#: 结果既没用到它给的精确检索式，又把 7 万字知识库塞进主回复。
_LOOSE_NEED_RE = re.compile(r"need\s*[:=：]\s*(true|false|1|0|yes|no|是|否|需要|不需要)", re.I)
_LOOSE_ITEM_RE = re.compile(r"^\s*(?:\d+\s*[.、)）]|[-*·•])\s*(.+)$")
_LOOSE_HEAD_RE = re.compile(r"(检索式|检索词|关键词|query)", re.I)


def _clean_query(q: str) -> str:
    t = " ".join(re.sub(r"[，,、；;]+", " ", str(q or "")).split())
    if not t or len(t) > MAX_QUERY_CHARS:
        return ""
    if any(ch in t for ch in "。？！?!~～"):
        return ""
    return t


def _parse_loose(s: str):
    """纯文本降级解析：need=true / need：false + 「检索式：」下面的编号条目。"""
    m = _LOOSE_NEED_RE.search(s or "")
    if not m:
        return None, []
    word = m.group(1).lower()
    need = word in ("true", "1", "yes", "是", "需要")
    if not need:
        return False, []
    queries: list = []
    started = False
    for line in (s or "").split("\n"):
        if _LOOSE_HEAD_RE.search(line) and not _LOOSE_ITEM_RE.match(line):
            started = True
            continue
        if not started:
            continue
        im = _LOOSE_ITEM_RE.match(line)
        if not im:
            if line.strip():
                break
            continue
        t = _clean_query(im.group(1))
        if t and t not in queries:
            queries.append(t)
        if len(queries) >= MAX_QUERIES:
            break
    return True, queries


def parse_plan(text: str):
    """模型输出 -> (need, queries)。解析不了 / 形状不对 -> (None, [])。"""
    s = str(text or "").strip()
    i = s.find("{")
    if not s:
        return None, []
    if i < 0:
        return _parse_loose(s)
    try:
        obj, _ = json.JSONDecoder().raw_decode(s[i:])
    except ValueError:
        return _parse_loose(s)
    if not isinstance(obj, dict):
        return _parse_loose(s)
    need = obj.get("need")
    need = need if isinstance(need, bool) else None
    queries: list = []
    raw = obj.get("queries")
    for q in (raw if isinstance(raw, list) else []):
        t = " ".join(re.sub(r"[，,、；;]+", " ", str(q or "")).split())
        if not t or len(t) > MAX_QUERY_CHARS or t in queries:
            continue
        if any(ch in t for ch in "。？！?!~～"):        # 整句 / 带语气 -> 不是检索式，丢掉
            continue
        queries.append(t)
    return need, queries[:MAX_QUERIES]


def build_messages(question: str, recent_texts, image_note: str, sys_text: str | None = None,
                   recent_max: int | None = None, recent_chars: int | None = None,
                   coarse: list | None = None, memo: str = "") -> list:
    """拼提示词（纯函数，好单测：图片说明必须进判断输入）。

    sys_text=None = 代码默认 _SYS —— 测试与老调用**不读自定义文件**，断言才钉得住。
    recent_max/chars=None = 代码默认（6 句 × 120 字）—— plan_query 会把 config 的可调值传进来。
    """
    n_r = MAX_RECENT if recent_max is None else max(0, int(recent_max))
    c_r = RECENT_CHARS if recent_chars is None else max(1, int(recent_chars))
    parts: list = []

    #    KPL/旧摘要/候选把注意力带跑，规划器拿旧话题硬凑检索式。
    #    当前句必须先出现，并明确标注它是唯一判断依据。
    q_now = " ".join(str(question or "").split()) or "（空）"
    parts.append("【当前这句】\n" + q_now)
    note = " ".join(str(image_note or "").split())
    if note:
        parts.append("【图片说明】" + note[:c_r])

    recent = [" ".join(str(t or "").split())[:c_r]
              for t in (recent_texts or [])][-n_r:]
    recent = [t for t in recent if t]
    if recent:
        parts.append("【最近聊天（只是背景，别把它们当成要查的内容）】\n"
                     + "\n".join("%d. %s" % (i, t) for i, t in enumerate(recent, 1)))
    # 🔴 2026-10-04（用户拍板的分工）：**共享的"处境" = 聊天记录 + 摘要** —— 规划器和主模型
    #    必须看到同一份，判断才不会各说各话；**不共享**的是各自的任务材料（规划器=库里候选+输出要求，
    #    主模型=人设+细检索召回）。
    m = " ".join(str(memo or "").split())
    if m:
        parts.append("【群聊备忘（摘要 · 和主模型看到的是同一份）】\n" + m[:1200])
    if coarse:
        # 🔴 2026-10-06（用户拍板「检索到的条目内容**全部**注入给规划器，按次计费不要吝啬」）：

        #    （摇奶茶/跑路）标题看不出来，规划器判不出该查，细检索就整轮空转。
        #    现在每条带**正文全文**（单条 6000 字保护，与细检索注入主模型的单条上限同款，
        #    只防失控超长条目，正常条目都是全文）；规划器输出只有一个 JSON，输入给足才划算。
        lines = ["【知识库里可能相关的条目（候选 · 含条目全文，供你判断要不要查、该查什么）】"]
        for i, c in enumerate(coarse, 1):
            line = "%d. #%s [%s] %s" % (i, c.get("id"), c.get("category"), c.get("title"))
            body = str(c.get("snippet") or "").strip()
            if body:
                line += "\n    全文：" + body[:6000]
            lines.append(line)
        lines.append("（上面是候选条目的全文；只用于确认当前句提到的实体/别名；"
                     "不要因为候选存在就改变当前话题。）")
        parts.append("\n".join(lines))
    parts.append("【最后确认】当前句：" + q_now + "\n"
                 "检索式只能围绕这句当前句；最近聊天、备忘和候选不能改变当前话题；"
                 "没有可确认实体就 need=false。")
    return [{"role": "system", "content": sys_text or _SYS},
            {"role": "user", "content": "\n".join(parts)}]


def _key_tokens(text: str, limit: int = 40) -> list:
    """把一句话切成 2~4 字的候选片段（去掉 @提及 与【】标记）—— 粗检索的输入。"""
    import re as _re
    t = _re.sub(r"@[^\s@]{1,24}", " ", str(text or ""))
    t = _re.sub(r"【[^】]*】", " ", t)
    out, seen = [], set()
    for run in _re.findall(r"[\u4e00-\u9fffA-Za-z0-9]{2,}", t):
        n = len(run)
        for size in (4, 3, 2):
            for i in range(0, max(1, n - size + 1)):
                tok = run[i:i + size]
                if len(tok) < 2 or tok in seen:
                    continue
                seen.add(tok)
                out.append(tok)
                if len(out) >= limit:
                    return out
    return out


def coarse_on(cfg: dict) -> bool:
    """ai.kb_coarse（默认开）：规划器要不要带「候选条目全文」。行为测试用 False 隔离那一路本地检索。"""
    return _as_bool((cfg or {}).get("kb_coarse"), True)


def _coarse_from_retrieve(brain, q: str, group_id: str) -> list:

    global _LAST_COARSE_ERROR
    out = []
    try:
        from retrieval.legacy import kb_rerank
        recall = q
        vec = ""
        try:
            vec = brain._kb_query_vec(recall) or ""
        except Exception:                                   # noqa: BLE001
            vec = ""
        rows = kb_rerank.search(brain.store, q, recall, 8, group_id, vec,
                                getattr(brain, "_kb_model", ""),
                                getattr(brain, "_cfg", None))
    except Exception as e:                                  # noqa: BLE001
        _LAST_COARSE_ERROR = ("%s: %s" % (type(e).__name__, e))[:160]
        log.warning("🧠 粗检索（kb_rerank 引擎）失败（不影响回复）：%s", e)
        return []
    budget = int(getattr(brain, "kb_max_chars", 0) or 0)
    used = 0
    for r in rows or []:
        body = " ".join(str(r.get("content") or "").split())
        chars = len(body)
        if budget and used + chars > budget:
            continue
        used += chars
        out.append({"id": r.get("id"), "category": str(r.get("category") or ""),
                    "title": str(r.get("title") or ""), "where": "hybrid",
                    "snippet": body, "chars": chars,
                    "score": int(r.get("_score") or 0)})
    return out


def coarse_hits(brain, text: str, limit: int = 8) -> list:

    store = getattr(brain, "store", None)
    if store is None:
        return []
    toks = _key_tokens(text)
    if not toks:
        return []
    global _LAST_COARSE_ERROR
    try:
        rows = store.kb_list(enabled_only=True)
    except Exception as e:                                     # noqa: BLE001
        _LAST_COARSE_ERROR = ("%s: %s" % (type(e).__name__, e))[:160]
        log.warning("粗检索：读知识库失败（不影响回复）：%s", e)
        return []
    scored = []
    for r in rows or []:
        title = str(r.get("title") or "")
        tags = str(r.get("tags") or "")
        content = str(r.get("content") or "")
        best, where = 0, ""
        for tok in toks:
            if tok in title:
                if len(tok) * 3 > best:
                    best, where = len(tok) * 3, "title"
                    break                                          # 标题命中够强，不再扫这条
            elif tok in tags:
                if len(tok) * 2 > best:
                    best, where = len(tok) * 2, "tags"
            elif tok in content and len(tok) > best:
                best, where = len(tok), "content"
        if best:
            scored.append((best, where, r))
    scored.sort(key=lambda x: (-x[0], x[1], -(x[2].get("id") or 0)))
    out = []
    for _s, where, r in scored[:max(1, int(limit))]:
        body = " ".join(str(r.get("content") or "").split())
        # 🔴 2026-10-06（用户拍板「不要吝啬 token，按次计费，检索内容全部注入给规划器」）：

        #    群成员动态标题是「人名 · 月份」，正文里的事件（摇奶茶/跑路）标题看不出来，
        #    规划器判不出该查，细检索整轮空转。规划器输出只有一个 JSON（几十 token），
        #    输入给足才是钱花在刀刃上。
        out.append({"id": r.get("id"), "category": str(r.get("category") or ""),
                    "title": str(r.get("title") or ""), "where": where, "snippet": body,
                    "chars": len(body),
                    # 🔴 2026-10-04（用户：规划器这边为啥没有分数）：粗检索是**纯本地关键词匹配**，
                    #    没有余弦可标 —— 它的"分数"就是命中强度：标题 ×3 / 标签 ×2 / 正文 ×1，
                    #    再乘命中片段长度。把 where + score 一起记下来，面板就能标「命中标题 · 6 分」。
                    "score": int(_s)})
    return out


# ---------------------------------------------------------------- 一次小模型调用
def _client(base_url: str, tmo: float = 0.0):
    """按 base_url 取（缓存的）异步 client。

    🔴 2026-10-09：缓存键**只留 base_url**（原来还带 tmo）—— 加了链之后，每一家的 tmo 会随
    「剩余预算」浮动（min(TRY_TIMEOUT, left)），同一个地址就会缓存出好几个 client（连接池泄漏，
    交叉验证时被点名）。实际超时一律由 _ask_one 的 asyncio.wait_for 控制，client 自身的 timeout
    只是个兜底上界。connect 2026-10-09 由 2s 放宽到 5s（审计 P3：注释原写「保持 2s 别动」，
    与代码矛盾）：2s 太紧，链路走代理时大量误杀（失败发生在连接阶段、上游后台同时显示成功）；
    代价有界 —— 单次硬上限始终是 wait_for(tmo+1)，总预算不变（最坏 ≈ budget+1）。
    注意：挂起型连接失败的首家/单家会从 2s 变 5s 才换家，共享预算里后面几家份额会变小。
    """
    key = str(base_url)
    c = _clients.get(key)
    if c is None or getattr(c, "is_closed", False):
        c = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=5.0),
                              headers={"Content-Type": "application/json"})
        _clients[key] = c
    return c


async def aclose() -> None:
    """关掉缓存的 client（测试 / 退出用）。"""
    for c in list(_clients.values()):
        try:
            await c.aclose()
        except Exception:                                      # noqa: BLE001
            pass
    _clients.clear()


def _provider_label(cfg) -> str:
    """厂家显示名（模型页 aux.plan 的那家；取不到就空——用量页厂家列留空不碍事）。"""
    try:
        import llm.brain as _brain
        a = _brain.resolve_aux(_brain.read_ai_settings(), "plan")
        if a.get("configured") and a.get("mode") != "chain":
            return str(a.get("label") or "")
        if a.get("mode") == "chain":
            return "跟故障转移顺序"
    except Exception:                                          # noqa: BLE001
        pass
    return ""


def _endpoint(cfg) -> tuple:
    """规划用哪家：aux.plan（模型页「检索规划」那栏）> kb_plan_* > summary_* > config.yaml 的主家。

    · aux.plan.mode="chain"（跟故障转移顺序）-> kb_plan 是**独立单次调用**、不走链，
      取链头（active 那家 + active_model / 它的第一个模型）近似；
    · aux 没配 / 读挂 -> 退回老三级，行为不变。
    """
    g = (cfg or {}).get
    legacy = (str(g("kb_plan_base_url") or g("summary_base_url") or g("base_url") or ""),
              str(g("kb_plan_api_key") or g("summary_api_key") or g("api_key") or ""),
              str(g("kb_plan_model") or g("summary_model") or g("model") or ""))
    try:
        import llm.brain as _brain
        st = _brain.read_ai_settings()
        a = _brain.resolve_aux(st, "plan", base_url=legacy[0], api_key=legacy[1], model=legacy[2])
        if a.get("configured"):
            if a.get("mode") == "chain":
                act = str(st.get("active_provider") or "")
                p = next((x for x in (st.get("providers") or []) if isinstance(x, dict)
                          and str(x.get("id") or "") == act), None)
                if p:
                    mids = [str(m.get("id")) for m in (p.get("models") or [])
                            if isinstance(m, dict) and m.get("id")]
                    return (str(p.get("base_url") or ""), str(p.get("api_key") or ""),
                            (str(st.get("active_model") or "") or (mids[0] if mids else legacy[2])))
                return legacy
            if a.get("base_url") and a.get("model"):
                return (a["base_url"], a["api_key"], a["model"])
    except Exception:                                          # noqa: BLE001
        pass
    return legacy


def _pick_model(p: dict, want: str) -> str:
    """从这家挑模型：点名了就用点名的（找不到也照用，让上游报错），没点名用第一个。"""
    if want:
        return want
    mids = [str(m.get("id")) for m in (p.get("models") or []) if isinstance(m, dict) and m.get("id")]
    return mids[0] if mids else ""


def _find_provider(st: dict, pid: str):
    """按 id **或** name 找服务商（网页上两种写法都可能存进来）。"""
    for p in (st.get("providers") or []):
        if isinstance(p, dict) and pid and pid in (str(p.get("id") or ""), str(p.get("name") or "")):
            return p
    return None


def _main_chain(st: dict, cfg: dict) -> list:
    """Build the main failover chain for R1, mirroring llm.providers order.

    R1 used to stop at the active provider when aux.plan.mode=chain or when
    plan was "跟主家"; that made the UI checkbox "失败时回落主链" a lie and
    caused R1 to fall through to the next turn stage after one failed provider.
    This helper returns the same provider/model order the main reply uses, as
    the 5-tuple shape consumed by _ask.
    """
    provs = [p for p in (st.get("providers") or [])
             if isinstance(p, dict) and p.get("enabled", True)]
    if not provs:
        return []
    by_id = {str(p.get("id") or ""): p for p in provs}
    by_name = {str(p.get("name") or ""): p for p in provs}

    def _first_model(p):
        ms = [str(m.get("id")) for m in (p.get("models") or [])
              if isinstance(m, dict) and m.get("id") and m.get("enabled", True)]
        return ms[0] if ms else ""

    def _pick(p, mid):
        mid = str(mid or "").strip()
        known = {str(m.get("id")) for m in (p.get("models") or [])
                 if isinstance(m, dict) and m.get("id")}
        return mid if mid and (not known or mid in known) else _first_model(p)

    out, seen = [], set()

    def _add(p, mid="", timeout=0.0):
        if not isinstance(p, dict) or not str(p.get("base_url") or ""):
            return
        model = _pick(p, mid)
        if not model:
            return
        sig = (str(p.get("base_url")), model)
        if sig in seen:
            return
        seen.add(sig)
        out.append((str(p.get("base_url")), str(p.get("api_key") or ""), model,
                    str(p.get("name") or p.get("id") or ""), float(timeout or 0.0)))

    active_id = str(st.get("active_provider") or "")
    active = by_id.get(active_id) or next((p for p in provs if p.get("id")), None)
    fo = st.get("failover") if isinstance(st.get("failover"), dict) else {}
    explicit = fo.get("chain") if isinstance(fo.get("chain"), list) else []
    strict = bool((cfg or {}).get("chain_strict", False))
    if explicit:
        if active is not None and not strict:
            _add(active, str(st.get("active_model") or ""))
        for e in explicit:
            if not isinstance(e, dict):
                continue
            pid = str(e.get("provider") or e.get("provider_id") or "").strip()
            p = by_id.get(pid) or by_name.get(pid)
            if p is None:
                continue
            try:
                tmo = float(e.get("ttfb_timeout") or 0)
            except (TypeError, ValueError):
                tmo = 0.0
            _add(p, str(e.get("model") or ""), tmo)
    else:
        if active is not None:
            _add(active, str(st.get("active_model") or ""))
        for p in provs:
            if p is not active:
                _add(p)
    return out


def _chain(cfg) -> list:
    """🔴 2026-10-09：规划要**按哪几家依次试** -> [(base, key, model, label, timeout), ...]。

    ① aux.plan.chain 非空 -> 用户自定义链；fallback_to_main 为真时再接主故障转移链；
    ② mode="chain"       -> 直接按主故障转移链；
    ③ 指定一家 / 跟主家  -> 指定一家按该家，跟主家走主故障转移链。

    2026-10-31：R1 以前 mode=chain 只取 active 一家、也不实现「失败时回落主链」，
    和 UI/其它轮次不一致；现在统一走 _main_chain，整条主链都会按顺序试。
    """
    g = (cfg or {}).get
    legacy = (str(g("kb_plan_base_url") or g("summary_base_url") or g("base_url") or ""),
              str(g("kb_plan_api_key") or g("summary_api_key") or g("api_key") or ""),
              str(g("kb_plan_model") or g("summary_model") or g("model") or ""))
    try:
        import llm.brain as _brain
        st = _brain.read_ai_settings()
        sec = ((st.get("aux") or {}).get("plan") or {}) if isinstance(st, dict) else {}
        # 第三轮复验【新问题3】：只有「指定一家」（provider 非空）时自定义链才生效。
        #    「跟主家」（provider 空且 mode 空）必须忽略链 —— 否则界面上不渲染链行、
        #    后端却在偷偷用它，界面与实际不符；mode=chain 同理（跟主链）。
        # P3（审计）：原来要求 provider 非空。但"新备用行默认留空"之后，用户很容易把第 1 行
        #   也选回「选一家…」-> provider 变空串 -> **整条链被静默忽略**。现在：provider 非空
        #   **或**链里有非空项，都算要用链。
        _has_real = any(str((x or {}).get("provider") or "").strip()
                        for x in (sec.get("chain") or []) if isinstance(x, dict))
        _use_chain = (bool(str(sec.get("provider") or "").strip()) or _has_real) \
            and str(sec.get("mode") or "") != "chain"
        raw_chain = sec.get("chain") if _use_chain else None
        if isinstance(raw_chain, list) and raw_chain:
            out = []
            # 问题7（第三轮复验）：**先去重、再截断** —— 原来先截前 3 项，若里面有重复，
            # 就会白占名额（[p1,p2,p2,p3] 只剩 2 家可用）。这里先归一化去重，再看总数。
            _seen, _norm = set(), []
            for _raw in raw_chain:
                if isinstance(_raw, str):
                    _pid0, _, _mid0 = _raw.partition("/")
                else:
                    _pid0 = str((_raw or {}).get("provider") or "")
                    _mid0 = str((_raw or {}).get("model") or "")
                _k0 = (_pid0.strip(), _mid0.strip())
                if not _k0[0] or _k0 in _seen:
                    continue
                _seen.add(_k0)
                _norm.append(_raw)
            if len(_norm) > MAX_TRIES:
                log.warning("🔗 规划链配了 %d 家（去重后），只用前 %d 家（MAX_TRIES）", len(_norm), MAX_TRIES)
            for item in _norm[:MAX_TRIES]:
                _tmo0 = 0.0
                if isinstance(item, str):                       # 兼容简写 "服务商/模型"
                    pid, _, mid = item.partition("/")
                else:
                    pid = str((item or {}).get("provider") or "")
                    mid = str((item or {}).get("model") or "")
                    # 🔴 2026-10-11 新增：**每家可带自己的超时**（网页上逐行填）。
                    #    没填 = 0.0 -> 用 TRY_TIMEOUT 默认值。范围 1~300s，非法值忽略。
                    try:
                        _tv = float((item or {}).get("timeout") or 0)
                        _tmo0 = _tv if 1.0 <= _tv <= 300.0 else 0.0
                    except (TypeError, ValueError):
                        _tmo0 = 0.0
                pr = _find_provider(st, pid.strip())
                if pr is None or not str(pr.get("base_url") or ""):
                    continue
                if pr.get("enabled") is False:
                    # ★5（交叉验证）：与 webapp._norm_aux 的 PUT 校验口径一致 ——
                    #    那边拒绝停用的家（400），这边也别再打它，否则用户停用后
                    #    「网页保存不了、链还在偷偷打这家」，两边打架。
                    log.warning("🔗 规划链里的 %r 已停用，跳过", pid.strip())
                    continue
                if any(x[0] == str(pr["base_url"]) and x[2] == _pick_model(pr, mid.strip())
                       for x in out):
                    continue        # ★6：同址同模型去重，别白试一家刚失败过的
                out.append((str(pr["base_url"]), str(pr.get("api_key") or ""),
                            _pick_model(pr, mid.strip()), str(pr.get("name") or pid.strip()),
                            _tmo0))
            if out:
                if sec.get("fallback_to_main", True):
                    _have = {(x[0], x[2]) for x in out}
                    for _x in _main_chain(st, cfg):
                        if (_x[0], _x[2]) not in _have:
                            out.append(_x)
                            _have.add((_x[0], _x[2]))
                return out
        a = _brain.resolve_aux(st, "plan", base_url=legacy[0], api_key=legacy[1], model=legacy[2])
        if a.get("configured"):
            if a.get("mode") == "chain":
                _main = _main_chain(st, cfg)
                if _main:
                    return _main
                act = str(st.get("active_provider") or "")
                pr = _find_provider(st, act)
                if pr:
                    return [(str(pr.get("base_url") or ""), str(pr.get("api_key") or ""),
                             str(st.get("active_model") or "") or _pick_model(pr, ""),
                             str(pr.get("name") or act), 0.0)]
            if a.get("base_url") and a.get("model"):
                _out = [(a["base_url"], a.get("api_key") or "", a["model"], str(a.get("label") or ""), 0.0)]
                if a.get("fallback_to_main", True):
                    _have = {(_out[0][0], _out[0][2])}
                    for _x in _main_chain(st, cfg):
                        if (_x[0], _x[2]) not in _have:
                            _out.append(_x)
                            _have.add((_x[0], _x[2]))
                return _out
        _main = _main_chain(st, cfg)
        if _main:
            return _main
    except Exception as e:                                     # noqa: BLE001
        # ★9（交叉验证）：原来这里完全静默 —— 链里写错一个 provider id 就悄悄退化成单家，
        #    日志一个字都没有。至少留一行痕迹。
        log.warning("🔗 规划链解析失败（回落单家）：%s: %s", type(e).__name__, e)
    return [legacy + ("", 0.0)] if (legacy[0] and legacy[2]) else []


async def _ask_one(messages: list, base: str, key: str, model: str, tmo: float,
                  max_tokens: int | None = None) -> str:
    """发一次 /chat/completions（**单家、单次**）；失败抛异常。

    finish_reason 记在 _LAST_FINISH_REASON：`length` = 输出被 max_tokens 截断，
    调用方必须当失败（截断的 JSON 解析不了，留着只会白白吞掉这一家）。
    """
    global _LAST_USAGE, _LAST_FINISH_REASON
    _LAST_USAGE = None
    _LAST_FINISH_REASON = ""
    body = {"model": model, "messages": messages, "temperature": 0, "stream": False}
    _mt = int(max_tokens or MAX_TOKENS or 0)
    if _mt > 0:                                  # 0 = 不传：让模型用自己最大的输出额度
        body["max_tokens"] = _mt
    headers = {"Authorization": "Bearer " + key} if key else {}
    c = _client(base, tmo)
    r = await asyncio.wait_for(
        c.post(base.rstrip("/") + "/chat/completions", json=body, headers=headers),
        timeout=tmo + 1.0)                      # 双保险：httpx 超时之外再加一层
    r.raise_for_status()
    data = r.json()
    u = data.get("usage") or {}
    _LAST_USAGE = {"prompt": int(u.get("prompt_tokens") or 0),
                   "completion": int(u.get("completion_tokens") or 0),
                   "total": int(u.get("total_tokens") or 0)}
    ch = (data.get("choices") or [{}])[0]
    _LAST_FINISH_REASON = str(ch.get("finish_reason") or "").strip().lower()
    return str(((ch.get("message") or {}).get("content")) or "")


#: 最近一次 _ask_one 的 finish_reason（length = 被 max_tokens 截断）
_LAST_FINISH_REASON: str = ""
#: 最近一次 _ask 走到了链上第几家（plan_query 留痕 / 日志用）
_LAST_CHAIN: dict = {}
#: 最近一次 _ask 的逐家尝试明细：每家失败/成功都留一行，用量页逐行展示
_LAST_ATTEMPTS: list = []


async def _ask(messages: list, cfg) -> str:

    global _LAST_CHAIN, _LAST_ATTEMPTS, _LAST_WASTED
    chain = _chain(cfg)
    _LAST_CHAIN = {"tries": 0, "label": "", "model": "", "count": len(chain)}
    _LAST_ATTEMPTS = []
    if not chain:
        raise RuntimeError("没配 base_url / model（config.yaml 的 ai 段）")
    # ★2026-10-11：每家**独立**拿到 per_try 秒，不再从同一份总预算里抠。
    # 旧的 left/budget 写法会让"慢的第 1 家"把后面的家饿死（实证见 TRY_TIMEOUT 注释）。
        # 🔴 2026-10-11（需求 8）：**检索规划自己的默认时长** = aux.plan.default_timeout 优先；
    # 没配才回落 TRY_TIMEOUT（代码兜底）。链项手填的仍最优先（见下面的 tmo）。
    try:
        import llm.brain as _brain  # 本文件惯用局部 import（别依赖外层作用域）
        per_try = default_tmo(_brain.read_ai_settings() or {}, "plan", TRY_TIMEOUT)
    except Exception:                                              # noqa: BLE001
        per_try = TRY_TIMEOUT if len(chain) > 1 else timeout(cfg)
    # 输出上限：默认 None = 不传，让模型用自己的最大输出额度（见 max_tokens_of）。
    mt = max_tokens_of(cfg)
    t0 = time.perf_counter()
    last = None
    for i, item in enumerate(chain):
        base, key, model, label, tmo_item = (list(item) + ["", "", "", "", 0.0])[:5]
        spent = time.perf_counter() - t0
        cap = max(MAX_CHAIN_TOTAL, sum(float(x[4] or 0) or per_try for x in chain))
        if spent >= cap:               # 硬顶兜底：防手滑配太多家把回复拖死
            log.warning("🔗 检索规划：整条链已耗 %.1fs（上限 %.0fs），跳过剩余 %d 家",
                        spent, cap, len(chain) - i)
            break
        # 🔴 2026-10-11：**每家自己的时长优先**（网页上逐行填的），没填才用 TRY_TIMEOUT。
        #    这样"慢的那家"可以单独配 25s，快的那家配 8s，互不侵占。
        tmo = float(tmo_item or 0) or per_try
        # 2026-11-30：**这一家**用了多久（用量页「用时」列要的是单次耗时，不是整条链）
        _t_one = time.perf_counter()
        try:
            txt = await _ask_one(messages, base, key, model, tmo, max_tokens=mt)
            if _LAST_FINISH_REASON == "length":

                # 症状：原始返回停在 `{"need": true, "query": "`，这一家白跑。
                # 当失败处理 -> 换下一家（比直接判 need=None 退回原句检索更值）。
                _u1 = _LAST_USAGE or {}
                for _k1 in ("prompt", "completion", "total"):
                    _LAST_WASTED[_k1] = int(_LAST_WASTED.get(_k1) or 0) + int(_u1.get(_k1) or 0)
                _mt_txt = ("max_tokens=%d" % mt) if mt else "模型自身的输出上限"
                last = RuntimeError("第 %d 家输出被截断（%s）" % (i + 1, _mt_txt))
                _LAST_ATTEMPTS.append({"provider": label, "model": model, "ok": False,
                                       "error": "输出被截断（%s，finish_reason=length）" % _mt_txt,
                                       "usage": dict(_u1),
                                       "elapsed_ms": int((time.perf_counter() - _t_one) * 1000)})
                log.warning("🔗 检索规划：第 %d/%d 家「%s」输出被截断（%s），换下一家",
                            i + 1, len(chain), label, _mt_txt)
                continue
            if not str(txt or "").strip():
                # ★2（交叉验证）：**空正文不是成功**。推理模型输出预算被思维链吃光时，
                #    典型形态就是 200 + 空正文；原来这里 return 了，第 2/3 家白配，
                #    而且留痕显示成功（静默失败）。现在当失败处理，继续换下一家。
                _u0 = _LAST_USAGE or {}          # 这一家花了 token（空正文也算钱）
                for _k0 in ("prompt", "completion", "total"):
                    _LAST_WASTED[_k0] = int(_LAST_WASTED.get(_k0) or 0) + int(_u0.get(_k0) or 0)
                last = RuntimeError("第 %d 家返回空正文" % (i + 1))
                _LAST_ATTEMPTS.append({"provider": label, "model": model, "ok": False,
                                       "error": "返回空正文", "usage": dict(_u0),
                                       "elapsed_ms": int((time.perf_counter() - _t_one) * 1000)})
                log.warning("🔗 检索规划：第 %d/%d 家「%s」返回空正文，换下一家",
                            i + 1, len(chain), label)
                continue
            _LAST_ATTEMPTS.append({"provider": label, "model": model, "ok": True,
                                   "error": "", "usage": dict(_LAST_USAGE or {}),
                                   "elapsed_ms": int((time.perf_counter() - _t_one) * 1000)})
            _LAST_CHAIN = {"tries": i + 1, "label": label, "model": model, "count": len(chain)}
            if i:
                log.info("🔗 检索规划：前 %d 家失败，第 %d 家「%s」接上（累计 %.1fs）",
                         i, i + 1, label, time.perf_counter() - t0)
            return txt
        except Exception as e:                                 # noqa: BLE001
            last = e
            _err_txt = type(e).__name__ + ((": " + str(e)) if str(e) else "")
            _LAST_ATTEMPTS.append({"provider": label, "model": model, "ok": False,
                                   "error": _err_txt.strip(),
                                   "usage": dict(_LAST_USAGE or {}),
                                   "elapsed_ms": int((time.perf_counter() - _t_one) * 1000)})
            log.warning("🔗 检索规划：第 %d/%d 家「%s」失败（%s: %s），换下一家",
                        i + 1, len(chain), label, type(e).__name__, str(e)[:60])
    raise last if last is not None else RuntimeError("规划链全部失败（无可用家）")


# ---------------------------------------------------------------- 对外：规划一次
async def plan_query(question: str, recent_texts: list, image_note: str, cfg: dict,
                     group_id: str = "", speaker: str = "",
                     coarse: list | None = None, memo: str = "") -> dict:
    """一次小模型调用 -> {"need": bool|None, "queries": [str, ...]}

    · 开关关 / 超时 / 解析失败 / 返回空 -> {"need": None, "queries": []}（调用方退回现有规则，绝不阻塞回复）；
    · 关键词硬命中（KEYWORDS / 「第 X 章」，见 hard_hit）-> **强制 need=True**（不信 AI 的 need=false），
      模型没给词就用命中的专名兜底；
    · image_note 非空时**一起**进判断输入（图片也能触发检索）。
    """
    cfg = cfg or {}
    global _LAST_USAGE, _LAST_WASTED
    _LAST_USAGE = None
    _LAST_WASTED = {}
    out = {"need": None, "queries": []}
    if not enabled(cfg):
        # 🔴 2026-10-04（用户要求「错误也要留痕」）：原来这里**静默 return** —— 直接调 plan_query
        #    的路径（脚本/未来新调用方）连一条记录都不留，面板上②整块消失。补一条带原因的痕迹。
        prompt_log.KB_PLAN.set({"need": None, "queries": [], "ms": 0, "hard": [],
                                "raw": "", "input": "", "src": "default", "skipped": "disabled",
                                "model": str(_endpoint(cfg)[2]), "provider": str(_provider_label(cfg))})
        return out
    q = " ".join(str(question or "").split())
    hits = hard_hit(q, image_note)
    t0 = time.perf_counter()
    raw = ""
    msgs = None
    sys_txt = _sys_text()                  # 自定义提示词每轮现读（人设页保存 -> 下一次回复即生效）
    _ep = _endpoint(cfg)                   # 一次算好：KB_PLAN 与 kbplan 记录共用（原先同一轮解析三遍）
    _prov = _provider_label(cfg)
    global _LAST_COARSE_ERROR
    _LAST_COARSE_ERROR = ""        # 每轮重置；粗检索失败会写进 KB_PLAN.coarse_error
    _err = ""                      # 🔴 失败**必须留痕** —— 面板要给「规划器原始返回（失败）」
    try:
        _n, _c = _recent_limits(cfg)
        msgs = build_messages(q, recent_texts, image_note, sys_txt, _n, _c,
                              coarse=coarse, memo=memo)
        raw = await _ask(msgs, cfg)
        # ★3（交叉验证）：_ask 沿链试，**可能不是第一家答上来的** —— 记账/留痕要用真那家，
        #    否则用量页会指错家（违规口径：这一轮实际是谁回答的看用量明细）。
        _lc = _LAST_CHAIN or {}
        if _lc.get("tries"):
            _prov = str(_lc.get("label") or _prov)
            _ep = (_ep[0], _ep[1], str(_lc.get("model") or _ep[2]))
        need, queries = parse_plan(raw)
        out = {"need": need, "queries": queries}
    except Exception as e:                                     # noqa: BLE001 - 绝不抛给调用方
        _err = ("%s: %s" % (type(e).__name__, e))[:160]
        log.warning("🧠 检索规划失败（本次退回原句检索）：%s", e)
    if hits:
        if not out["queries"]:
            out["queries"] = _fallback_queries(hits)
        out["need"] = True
    _ms = int((time.perf_counter() - t0) * 1000)
    attempts = list(_LAST_ATTEMPTS)
    # 链上最后一家更能解释最终失败；成功时 _LAST_CHAIN 已经指到真正回答的那家。
    if _err and attempts:
        _last_a = attempts[-1]
        _prov = str(_last_a.get("provider") or _prov)
        _ep = (_ep[0], _ep[1], str(_last_a.get("model") or _ep[2]))
    log.info("🧠 检索规划 need=%s queries=%s（%.2fs · %s｜%s%s）",
             out["need"], out["queries"], _ms / 1000.0, _prov, _ep[2],
             "，硬命中 " + "/".join(hits) if hits else "",      # 🔴 日志也要写清用的哪家/哪个模型
             # 2026-12-06：耗时同时挂成指标 —— 运行日志右侧那一列就是用来「扫一眼谁慢」的
             extra={"metrics": {"耗时": "%.2fs" % (_ms / 1000.0)}})
    # 🔴 写进 prompt 日志记录口（2026-10-04）：网页「① 用户问的」的「AI 检索」行按它渲染。
    #    走到这里的都是**真做过规划**的（关开关 / 不值得检索在前面就 return 了）；
    #    raw 截 200 字 —— 够看出模型是不是胡说，又不给记录添肥。
    prompt_log.KB_PLAN.set({"need": out.get("need"),
                            "queries": [str(x) for x in (out.get("queries") or [])],
                            "ms": _ms, "hard": [str(h) for h in hits],
                            "raw": str(raw or "")[:200], "error": _err,
                            "input": (str(msgs[1]["content"]) if msgs else ""),   # 🔴 2026-10-05：原来 [:900] 截断 -> 弹窗显示假长度（真值 2.2k 只显示 900）；msgs 本来就是全量，截它没有任何收益
                            "src": "custom" if sys_txt != _SYS else "default",
                            "model": str(_ep[2]), "provider": str(_prov),
                            "attempts": attempts,
                            "sys": str(sys_txt),      # 规划器用的完整提示词（人设页可改那份）
                            # 🔴 粗检索候选也留痕：网页能回答"这一轮它手里有哪些候选、据什么给的检索式"
                            "coarse": [{"id": c.get("id"), "title": c.get("title"),
                                        "where": c.get("where"), "chars": c.get("chars"),
                                        "category": c.get("category"),
                                        # 🔴 2026-10-06：候选**全文**也留痕 —— 规划器判错时能对账
                                        #    「它手里明明有这条全文，为什么还判 false」
                                        "snippet": str(c.get("snippet") or "")[:6000]}
                                       for c in (coarse or [])],
                            "coarse_error": _LAST_COARSE_ERROR})
    if attempts:
        # 每家一行：成功/空正文/超时都单独记账，用量页能看出到底试了谁。
        for _a in attempts:
            _record_usage(str(_a.get("model") or ""), str(_a.get("provider") or ""),
                          ok=bool(_a.get("ok")), error=str(_a.get("error") or ""),
                          group_id=str(group_id or ""), speaker=str(speaker or ""),
                          usage=(_a.get("usage") or {}), include_wasted=False,
                          elapsed_ms=_a.get("elapsed_ms"))
    else:
        _record_usage(str(_ep[2]), str(_prov), ok=not _err, error=_err,
                      group_id=str(group_id or ""), speaker=str(speaker or ""),
                      elapsed_ms=_ms)          # 没走链（单家）时用整次耗时
    # 🔴 规划调用本身也进用量统计（2026-10-04 用户要的）：kind=kbplan ——
    #    用量页能看到规划器的厂家/模型/token，详情弹窗能看到完整提示词与原始返回。
    try:
        prompt_log.record(kind="kbplan", group=str(group_id or ""), speaker=str(speaker or ""),
                          provider=_prov, model=str(_ep[2]),
                          msgs=(msgs or []),
                          chars=sum(len(str(m.get("content") or "")) for m in (msgs or [])),
                          reply=str(raw or "")[:800], ok=out.get("need") is not None,
                          usage=(_LAST_USAGE or None), attempts=attempts,
                          elapsed=round(_ms / 1000.0, 2))
    except Exception as e:                                     # noqa: BLE001
        log.warning(f"kbplan 记录失败（不影响回复）：%s", e)
    return out


# ---------------------------------------------------------------- 双路合并（纯函数 + 接线）
def _row_key(row):
    return row.get("id") if isinstance(row, dict) else None


def merge_union(primary: list, extras: list, top_n: int, seen=None) -> list:
    """并集去重：primary 排最前且一条不丢，extras 只填 primary 没占满的空位。

    · top_n 已满 -> extras **一条都不加**（宁可不加，绝不挤掉原句那路的任何一条）；
    · 顺序 = primary 原顺序 + extras 里的新条目（**不做重排**，见模块 docstring 的取舍）。
    """
    out = [r for r in (primary or []) if isinstance(r, dict)]
    seen = set(seen or ()) | {_row_key(r) for r in out}
    cap = int(top_n or 0) or (len(out) + len(extras or []))
    for r in (extras or []):
        if len(out) >= cap:
            break
        if not isinstance(r, dict):        # 脏条目跳过，**不是**中断后面的
            continue
        k = _row_key(r)
        if k is None or k in seen:
            continue
        seen.add(k)
        out.append(r)
    return out


def _search_one(brain, query: str, top_n: int, group_id: str) -> list:
    """用一条规划关键词单独检索（和原句那路同一个入口：kb_rerank.search）。"""
    store = getattr(brain, "store", None)
    if store is None:
        return []
    _clean = getattr(store, "kb_clean_query", None)
    q = retrieve.normalize_chapter_refs(_clean(query) if callable(_clean) else query)
    if not q:
        return []
    vec = None
    fn = getattr(brain, "_kb_query_vec", None)
    if callable(fn):
        vec = fn(q)                       # 向量腿（模型不在 -> None，kb_search_hybrid 自动退回字面）
    return kb_rerank.search(store, q, q, top_n, group_id, vec,
                            getattr(brain, "_kb_model", ""), getattr(brain, "_cfg", None))


def search_dual(brain, query, recall, top_n, group_id, query_vec, queries) -> list:
    """知识库检索的唯一出口（brain.kb_retrieve 调它）：

    路① 原句（与 kb_rerank.search 逐字一致）-> 路② 规划关键词逐条补位 -> 并集去重。
    """
    if [str(x) for x in (queries or [])] == [SKIP_ALL]:
        return []                      # 🔴 gate=need：AI 判这轮不用查 -> 零检索零注入（画像段不受影响）
    rows = kb_rerank.search(brain.store, query, recall, top_n, group_id, query_vec,
                            getattr(brain, "_kb_model", ""), getattr(brain, "_cfg", None))
    planned = [str(q) for q in (queries or []) if str(q or "").strip()]
    if not planned:
        return _filter_min_cos(brain, rows)

    #    而且原句占满 top_n 时**连规划词都不查** -> 第二次（细）检索 == 第一次（粗）检索，
    #    规划器的精确检索式等于白给。现在按用户要的"两次检索"语义改成：
    #      **细检索 = 以规划词的精确语句为主**，原句那路补位；但**给原句留 1 个保底位置**
    #      （规划器给错词时，不许把"按原句查到的"整条挤没 —— 原设计的那条防线）。
    plan_rows: list = []
    for q in planned:
        try:
            plan_rows = merge_union(plan_rows, _search_one(brain, q, top_n, group_id), top_n)
        except Exception as e:                                 # noqa: BLE001
            log.warning("🧠 规划关键词「%s」检索失败（忽略这条）：%s", q, e)
    if not plan_rows:
        return _filter_min_cos(brain, rows)     # 规划词没召回 -> 原句那路照旧（阈值照卡）
    cap = int(top_n or 0) or (len(plan_rows) + len(rows))
    if rows:
        plan_rows = plan_rows[:max(1, cap - 1)]        # 保底：给原句那路留 1 个位置
    return _filter_min_cos(brain, merge_union(plan_rows, rows, cap))


# ---------------------------------------------------------------- 对外：brain.reply 的检索入口
def _accepts_kb_queries(fn) -> bool:

    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):          # 内建 / 取不到签名 -> 当它收（失败也不比现在差）
        return True
    return ("kb_queries" in params
            or any(p.kind is p.VAR_KEYWORD for p in params.values()))


async def plan_and_load(brain, question: str, group_id: str = "", speaker: str = "",
                        history=None, summary: str = "") -> str:
    """先规划、再按双路取知识库（返回值 = 注入人设 {knowledge} 的那段文本）。

    ⚠️ 传下去的 question 是**原样的**（含【图片说明】—— load_knowledge 里 kb_clean_query 会洗掉它，
       这是加本功能之前的行为，一个字不改）；只有**规划器的输入**用 clean_question 洗过的版本。
    """
    queries = None                    # None = 没规划/规划失败 -> load_knowledge 的 worth 老闸照旧
    try:
        q = clean_question(question)
        cfg = getattr(brain, "_cfg", None) or {}
        # 🔴 判断权口径（2026-10-04 用户定）：kb_plan 开着 -> 「要不要查」归**规划器**（它带着
        #    最近上下文判），worth 老闸**让位** —— 「塔罗」这类 <4 字短消息也送判；
        #    关着 / 规划失败没结论 -> queries 保持 None，老闸兜底（= kb_plan 之前的行为）。
        if q and (enabled(cfg) or retrieve.worth_retrieving(q)):
            _recent = retrieve.recent_user_texts(history)
            # 🔴 分工（2026-10-04 用户拍板）：**共享 = 聊天记录 + 摘要**（两人的"处境"必须一致）；
            #    **规划器专有 = 库里候选**（它得先知道库里有什么，才可能给出准的检索式）。
            #
            # 🔴 2026-10-06（用户：「粗检索和细检索应该共用一套检索逻辑、预算上限也一样」）：
            #    候选不再走 coarse_hits 的独立 2-gram 打分，**直接用 brain.kb_retrieve（= 细检索
            #    同款 search_dual：字面 + 向量 + 分数下限）按原句检索**，预算也用同一把尺子

            # ai.kb_coarse（默认开）：候选注入的开关 —— 行为测试用它隔离「多出来的那一路
            #    本地检索」，让 store 调用序列断言保持旧语义（线上默认开，规划器拿全文候选）。
            # 规划关着（ai.kb_plan=false）时整条链都不跑（含粗检索）—— 与关掉前逐字一致。
            coarse = (_coarse_from_retrieve(brain, q, group_id)
                      if (enabled(cfg) and coarse_on(cfg)) else [])
            plan = await plan_query(q, _recent, image_note_of(question), cfg,
                                    group_id=group_id, speaker=speaker,
                                    coarse=coarse,
                                    memo=summary)
            qs = plan.get("queries") or []
            # ai.kb_plan_gate: need —— AI 判 false（没硬命中、没给词）-> 连原句那路都不跑
            if plan.get("need") is False and not qs and gate_need(cfg):
                qs = [SKIP_ALL]
            if plan.get("need") is None and not qs:
                pass                                  # 规划失败 -> 老闸兜底
            else:
                queries = qs
        else:
            # 没触发检索也记一笔 —— 网页②才能明说「没触发」，不误报成「2026-10-03 之前的日志」。
            # 🔴 2026-10-04：**原因要分清**（用户要求全链路可追溯）：
            #    「规划器关着」和「老闸判定不值得查」是两件完全不同的事，混成一个 not_worth
            #    会让排查时以为"AI 看过觉得不用查"，其实根本没开。
            prompt_log.KB_PLAN.set({"need": None, "queries": [], "ms": 0, "hard": [],
                                    "raw": "", "input": "", "src": "default",
                                    "skipped": "disabled" if not enabled(cfg) else "not_worth"})
    except Exception as e:                        # noqa: BLE001 - 规划永远不许影响回复
        log.warning("🧠 检索规划入口异常（退回原句检索）：%s", e)
        # 🔴 不许静默：入口一炸就什么都没有 -> 面板②整块消失，排查的人只能看到"没记录"。
        #    这里补一条**带原因**的痕迹（跟 plan_query 里的 error 一个口径）。
        try:
            prompt_log.KB_PLAN.set({"need": None, "queries": [], "ms": 0, "hard": [],
                                    "raw": "", "input": "", "src": "default",
                                    "skipped": "entry_error",
                                    "error": ("%s: %s" % (type(e).__name__, e))[:160]})
        except Exception:                                     # noqa: BLE001
            pass
        queries = None
    if queries is None:
        return brain.load_knowledge(question, group_id=group_id, speaker=speaker, history=history)
    if _accepts_kb_queries(brain.load_knowledge):
        txt = brain.load_knowledge(question, group_id=group_id, speaker=speaker,
                                   history=history, kb_queries=queries)
    else:
        txt = brain.load_knowledge(question, group_id=group_id, speaker=speaker, history=history)
    _stamp_filter()          # 🔴 检索已经发生 -> 把「阈值砍掉几条」补进这一轮的 KB_PLAN（面板要看得见）
    return txt
