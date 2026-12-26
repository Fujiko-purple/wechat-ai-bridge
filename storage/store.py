# -*- coding: utf-8 -*-
# TODO(迁移-未拆分): 原 2848 行五域一文件（消息/KB/kv/用量/向量）。
#   后续按仓储拆文件，SQL 只留 storage/；第 1 步只搬不改逻辑（2026-10-17）。
"""消息持久化（SQLite）—— 让机器人重启后还记得群里聊过什么。

项目里没有 embedding 端点（/v1/embeddings 返回 404），所以检索走
# （**早已上向量库** ✓ 2026-10-06 更正：embeddings 表 75,180 行，bge-small-zh-v1.5）

======================== 对外契约（已冻结，不要改名） ========================
    class Store:
        def __init__(self, db_path: str = "memory.db") -> None
        def add_message(self, group_id: str, msg: dict) -> bool
        def recent(self, group_id: str, n: int = 30) -> list[dict]
        def search(self, group_id: str, query: str, limit: int = 20,
                   exclude_uids: set[str] | None = None) -> list[dict]
        def count(self, group_id: str | None = None) -> int
        def close(self) -> None

    # add_message 入参 = bot.normalize() 的产物（bot.py 第 202 行起）：
    #   {"uid","localType","textlike","content","sender","is_own","sessionId","ts"}
    #   允许额外带 "speaker"（已解析好的显示名）；缺 speaker 时退回 sender。
    # 三个查询方法返回的 dict 形状完全一致：
    #   {"uid": str, "ts": int, "sender": str, "speaker": str,
    #    "content": str, "is_own": bool}

知识库（替代 knowledge/*.md）+ 键值表（2026-09-19 追加，Lead 冻结的契约）：
    class Store:
        # ---- 知识库 ----
        def kb_list(self, group_id="", category=None, enabled_only=False) -> list[dict]
        def kb_add(self, category, title, content, *, group_id="", tags="", source="manual") -> int
        # 🔴 task-104：actor 也要写进契约 —— 它是「收录日志」里的**谁干的**，
        #    默认 "unknown"（网页会显示成「未知来源」）；写库方**必须显式传**
        #    网页映射表（admin/web/js/pages/47-kblog.js 的 ACTOR_LABEL）里有的值：bot / web / build_kb / digest。
        def kb_upsert(self, category, title, content, *, group_id="", tags="", source=None,
                      actor="unknown", request_id="", model="", source_text="") -> int
        def kb_update(self, kb_id, **fields) -> bool
        def kb_delete(self, kb_id) -> bool
        def kb_search(self, query, limit=20, group_id="", enabled_only=True) -> list[dict]
        def kb_import_dir(self, path, group_id="") -> int
        # ---- 键值 ----
        def kv_get(self, key, default="") -> str
        def kv_set(self, key, value) -> None

    # knowledge 行形状（完全一致，不许加字段）：
    #   {"id","group_id","category","title","content","tags","source",
    #    "enabled","created_at","updated_at"}
    # group_id 语义："" = 全局。kb_list/kb_search 传群 ID 时返回「该群 + 全局」，
    #   传 "" 时只返回全局；全局条目所有群共享，群专属条目只在该群生效。

token 用量统计（2026-09-19 追加，Lead 冻结的契约）：
    def usage_add(self, model, kind, prompt_tokens, completion_tokens, *,
                  total_tokens=None, group_id="", speaker="") -> int
    def usage_stats(self, since_ts=None) -> dict
    def usage_daily(self, days=14) -> list[dict]
    def usage_by_kind(self, since_ts=None) -> list[dict]

额外提供（不改动冻结接口，属于加法）：
    add_many(group_id, msgs) -> int   批量入库（单事务，回填历史用）
    kb_categories(group_ids) -> list  知识库分类名（只查 category 一列，网页筛选用）
    with Store(path) as s: ...        上下文管理器
    store.db_path                     实际落库路径
    # 首页仪表盘总览（/api/dash/overview）要的 6 份聚合（2026-12-07，全部是加法）：
    usage_latency / usage_hourly / usage_stats_span / usage_kind_span / usage_daily_cost /
    messages_activity

设计要点
--------
* 去重：UNIQUE(group_id, uid)，重复入库返回 False（bot.py 的 SEEN/LAST_ID 只是
  内存去重，重启就丢；库里这层才是最终真相）。
* WAL + busy_timeout=10s + check_same_thread=False + 可重入锁：
  bot.py 长期持有连接时，build_kb.py / 回填脚本同时读写也不会
  "database is locked" 把机器人搞崩。
* 索引 (group_id, ts)：recent() 是 O(log n + n)，35k 条规模下毫秒级。
"""

from __future__ import annotations

from retrieval.legacy import kb_marks  # 候选行挂分数标记（2026-10-04）
import hashlib
from retrieval.legacy import kb_embed
import logging
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from datetime import date, timedelta
from pathlib import Path
from legacy_paths import DATA_DIR

log = logging.getLogger("store")

# 默认库：wechat-ai-bot/data/bot.db
# ⚠️ 用 __file__ 解析而不是相对路径 —— 不管是桌面 .bat、计划任务还是手动 cd，
#    拿到的都是同一个库文件（相对路径会随 cwd 变，很容易踩出"两个库"）。
_DEFAULT_DB = DATA_DIR / "bot.db"

# 单条消息最多存多少字符（防止一条巨型消息撑爆库和 prompt）
MAX_CONTENT = 4000
# search() 最多拼多少个 LIKE 条件（很长的问题会切出很多 2-gram）
MAX_QUERY_TERMS = 48
# 单个 term 最长多少字符（超长串做 LIKE 又慢又没意义）
MAX_TERM_LEN = 64

_BS = chr(92)  # 反斜杠；用 chr 写，避免源码里的转义地狱
_LIKE = "content LIKE ? ESCAPE '" + _BS + "'"

_INSERT_SQL = (
    "INSERT OR IGNORE INTO messages "
    "(group_id, uid, ts, sender, speaker, content, is_own, created_at, request_id) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)

# ---------------------------------------------------------------- 查询切词
# 检索关键词优先复用 retrieve.extract_terms：这样 store.search 和
# retrieve.score_text 的口径完全一致，不会出现"两层各切各的"的漂移。
# import 失败时退回本文件的兜底实现，保证 store.py 可以单独使用。
# task-155/156：知识库字面腿降噪（停用词/实词约束/长度先验/IDF/闸门大小写/切口碎片）也从 retrieve 接进来，
#          开关在 config.yaml 的 ai.kb_stopword_filter / kb_content_required / kb_len_norm /
#          kb_idf / kb_idf_cap / kb_gate_casefold / kb_frag_stop（全关 = 与改前逐字一致）。
_kb_literal_scores = _kb_valid_rows = None
try:
    from retrieval.legacy.retrieve import extract_terms as _extract_terms
    from retrieval.legacy.retrieve import parse_markdown as _parse_markdown
    from retrieval.legacy.retrieve import score_text as _score_text
    from retrieval.legacy.retrieve import kb_literal_scores as _kb_literal_scores, kb_valid_rows as _kb_valid_rows
except Exception as _e:  # noqa: BLE001 - 兜底优先，不让 import 问题炸掉机器人
    log.warning("retrieve 模块不可用，检索/导入会降级：%s", _e)
    _extract_terms = None
    _parse_markdown = None
    _score_text = None

_CJK_RUN = re.compile("([" + "\u4e00-\u9fff\u3400-\u4dbf" + "]+)")
_ASCII_WORD = re.compile("[A-Za-z0-9_]{" + "2," + "}")


def _fallback_terms(text: str) -> list[str]:
    """retrieve 不可用时的兜底切词：中文 2-gram、ASCII 取连续字母数字（少了停用词过滤）。"""
    out: list[str] = []
    seen: set[str] = set()
    for run in _CJK_RUN.findall(text or ""):
        grams = [run] if len(run) == 1 else [run[i:i + 2] for i in range(len(run) - 1)]
        for g in grams:
            if g not in seen:
                seen.add(g)
                out.append(g)
    for w in _ASCII_WORD.findall(text or ""):
        w = w.lower()
        if w not in seen:
            seen.add(w)
            out.append(w)
    return out


def _query_terms(query: str) -> list[str]:
    """query -> 去重后的检索词列表（保持出现顺序，最多 MAX_QUERY_TERMS 个）。"""
    q = str(query or "").strip()
    if not q:
        return []
    fn = _extract_terms or _fallback_terms
    try:
        raw = fn(q) or []
    except Exception as e:  # noqa: BLE001
        log.warning("extract_terms 失败，退回兜底切词：%s", e)
        raw = _fallback_terms(q)
    out: list[str] = []
    seen: set[str] = set()
    for t in raw:
        t = str(t).strip()
        if not t or len(t) > MAX_TERM_LEN or t in seen:
            continue
        seen.add(t)
        out.append(t)
    return out[:MAX_QUERY_TERMS]


def _like_escape(term: str) -> str:
    """转义 LIKE 通配符 —— 否则用户发一个 "%" 就会匹配全库。"""
    return (term.replace(_BS, _BS + _BS)
                .replace("%", _BS + "%")
                .replace("_", _BS + "_"))


KB_LOG_CLIP = 0             # 🔴 2026-11-17（用户）：**不截断**，改前/改后要能看全文。
                            #    0 = 不限；想恢复上限就改成正数（超过时尾部标注原文长度）。


def _clip(text, limit: int = KB_LOG_CLIP) -> str:
    """长正文裁剪。limit<=0 = 原样返回（默认不截断）。"""
    s = str(text if text is not None else "")
    if limit is None or int(limit) <= 0 or len(s) <= int(limit):
        return s
    return s[:int(limit)] + "……（已截断，原文 %d 字）" % len(s)


def _as_int(v, default: int = 0) -> int:
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int):
        return v
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return default


def _truthy(v) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "y", "on")
    return bool(v)


def _row_to_dict(row) -> dict:
    """库里的一行 -> 冻结契约要求的 6 键 dict。"""
    return {
        "uid": row[0] or "",
        "ts": _as_int(row[1]),
        "sender": row[2] or "",
        "speaker": row[3] or "",
        "content": row[4] or "",
        "is_own": bool(row[5]),
    }


# ---------------------------------------------------------------- 知识库检索打分
# 检索 query 里**不是用户写的字**——系统自己拼上去的包装文本 + @ 提及（详情见 README 四点四 §7）。


#   条目（13 条：串子 / 串题 / 你喜欢我吗 /《夏花》…）都凑够 2 个词，被判"高置信字面命中"

# ⚠️ 只洗**包装标签**：引文正文（用户真的在问的那段话）一个字都不动。
_KB_QUOTE_LABEL_RE = re.compile(r"【引用[^】：\n]{0,24}?(?:的话)?\s*[：:]\s*")
_KB_IMG_NOTE_RE = re.compile(r"【图片说明】[^\n]*")
_KB_MENTION_RE = re.compile(r"@[^\s@【】]+")


def _kb_clean_query(query: str) -> str:
    """把检索 query 里**系统拼上去的包装文本**去掉（@ 提及 / 引文标签 / 图片说明）。

    只在**知识库检索**这条路上用；「提到了谁」另有人物画像那条路管（用的是没洗过的原串）。
    洗空了 -> 退回原串（宁可多搜，也不制造"搜不到"）；幂等（kb_search_hybrid 会连着调）。
    """
    s = str(query or "")
    if not s.strip():
        return s
    c = _KB_MENTION_RE.sub(" ", _KB_IMG_NOTE_RE.sub(" ", _KB_QUOTE_LABEL_RE.sub(" ", s)))
    return c if c.strip() else s


def _kb_terms(query: str) -> list[str]:
    """知识库检索的关键词：中文 2-gram + 长词加权（就是 kb_search 一直用的那套）。

    先过 _kb_clean_query（称呼/引文标签/图片说明不进检索词）；切不出词（整句都是停用词，
    比如梗"对的对"）时退回整串子串匹配，和 store.search 的兜底一致 —— 否则永远搜不到这种条目。
    ⚠️ 这里是**锁头判据**用的原词，降噪（task-155）不作用在它上面（见 retrieve.kb_literal_scores）。
    """
    q = _kb_clean_query(query)
    terms = _query_terms(q)
    if terms:
        return terms
    return [q[:MAX_TERM_LEN]] if q.strip() else []


def _kb_term_hits(row: dict, terms: list, fields: tuple = ("title", "tags", "content")) -> int:
    """这条命中**多少个不同的** query 词（默认 title/tags/content 任一命中即算）。

    用来区分"真·高置信字面命中"和"只蹭到半个常见词"：
      · 「他几个冠军啊」-> KPL 式串法 命中 几个/个冠/冠军 三个词 -> 高置信
      · 「装成粉丝去招黑叫啥」-> 粉丝群体代号 只蹭到 粉丝 一个词 -> 不算（避免把干扰项锁到最前）

    fields 可以只给元数据（锁头那条判据只认 title/tags，理由见 _kb_lock_hit）。
    """
    if not terms:
        return 0
    text = "\x00".join(str(row.get(f) or "") for f in fields)
    return sum(1 for t in terms if t and t in text)


def _kb_lock_hit(row: dict, terms: list) -> bool:

    return _kb_term_hits(row, terms, fields=("title", "tags")) >= 2


def _kb_score(row: dict, terms: list) -> float:
    """一条知识的相关度：title×3 + tags×2 + content×1（标题命中比正文命中更值钱）。"""
    return (_score(row.get("title"), terms) * 3
            + _score(row.get("tags"), terms) * 2
            + _score(row.get("content"), terms))


# 口语问句末尾常见的语气词/标点：查知识库时要忽略掉
_TAIL_NOISE = "啊呀吧呢吗嘛哦哈喽喔嗯呗啦了着过？！?!。.，,、~～ "


def _kb_query_variants(query: str) -> list[str]:

    q = str(query or "").strip()
    if len(q) < 2:
        return []
    out = [q]
    core = q.rstrip(_TAIL_NOISE).strip()
    if len(core) >= 2 and core != q:
        out.append(core)
    return out


def _kb_exact_hit(row: dict, raw_query: str) -> bool:
    """query（或其"去掉语气词"的等价写法）是否**原样**出现在 title/content/tags 里。

    这是"高置信字面命中"，用来锁定这种条目：
      · 字面检索的失误是"只匹配到半个词"（冠军 -> 冬季冠军杯）
      · 向量检索的失误是"语义像但答非所问"
    整串命中是最可靠的信号 —— 命中就锁在最前面，不让语义相似项挤掉（"串题"就是这样保住的）。
    """
    ql = (row.get("title") or "").lower()
    bl = (row.get("content") or "").lower()
    tl = (row.get("tags") or "").lower()
    for v in _kb_query_variants(raw_query):
        v = v.lower()
        if v in ql or v in bl or v in tl:
            return True
    return False


# 知识库混合检索的候选池（两路各取这么多再融合）

#   池子开大（30）字面会把语义挤出 20 名外；锁升级后 8~24 等价（22 探针）；取 12 留召回余量。
_KB_POOL = 12
# 融合用的 k（和 retrieve._rrf_merge 保持一致；那边有就跟着那边走，避免两套参数漂移）
try:
    from retrieval.legacy.retrieve import _RRF_K as _RRF_K  # type: ignore
except Exception:                            # noqa: BLE001
    _RRF_K = 60


def _rrf_fuse(legs: list, weights: list, limit: int) -> list[dict]:
    """带权重的 RRF 融合。score(id) = Σ w_i / (k + rank_i)。

    · **按排名融合，不按原始分数** —— 字面分（2-gram 加权和）和余弦相似度量纲完全不同，
      直接相加是错的；按排名就免调归一化。
    · 平手按"第一次出现的顺序"，所以**把字面那一路放前面**，精确匹配天然占优。
    """
    total: dict = {}
    keep: dict = {}
    seq: dict = {}
    n = 0
    for leg, w in zip(legs, weights):
        for rank, row in enumerate(leg or []):
            rid = row.get("id")
            if rid is None:
                continue
            total[rid] = total.get(rid, 0.0) + (float(w) / (_RRF_K + rank + 1))
            if rid not in keep:
                keep[rid] = row
                seq[rid] = n
                n += 1
    order = sorted(total.items(), key=lambda kv: (-kv[1], seq[kv[0]]))
    return [keep[rid] for rid, _ in order[:limit]]


# ---------------------------------------------------------------- 对话块（方案 C / task-101）

DIALOGUE_GAP = 300           # 间隔超过这么多秒 -> 断块（5 分钟）
DIALOGUE_MAX_MESSAGES = 15   # 一块最多多少条
DIALOGUE_MAX_CHARS = 800     # 一块最多多少字
DIALOGUE_MSG_CHARS = 160     # 单条最多留多少字（p90 才 22 字，截断几乎不触发）

#    用户问「上次聊的那个比赛结果」，答案恰恰在机器人自己那条长回复里（比分表）；

DIALOGUE_OWN_CHARS = 160

_IMG_PATH_RE = re.compile(r"\.\./images/\S+|https?://\S+\.(?:jpg|jpeg|png|gif|webp)|[A-Za-z]:\\\S+\.(?:jpg|jpeg|png|gif)")


def _block_line_content(content: str, is_own: bool) -> str:
    """一条消息在块里的正文：图片路径换成 [图片]、按人截断、去空白。"""
    c = str(content or "").strip()
    if not c:
        return ""
    c = _IMG_PATH_RE.sub("[图片]", c)
    limit = DIALOGUE_OWN_CHARS if is_own else DIALOGUE_MSG_CHARS
    if len(c) > limit:
        c = c[:limit] + "…"
    return c.replace("\n", " ")


def dialogue_block_text(block: list[dict]) -> str:
    """把一块消息拼成给人看、也给向量编码的文本。

    格式：【MM-DD HH:MM 起，N 条】 + 每行「说话人：内容」
    · 空内容的消息不占行（但算在 N 条里）
    · 图片一律 [图片]（省 token，也避免把路径喂给模型）
    """
    if not block:
        return ""
    head = time.strftime("%m-%d %H:%M", time.localtime(int(block[0].get("ts") or 0)))
    lines = [f"【{head} 起，{len(block)} 条】"]
    for m in block:
        c = _block_line_content(m.get("content") or "", bool(m.get("is_own")))
        if c:
            who = str(m.get("speaker") or "?").strip() or "?"
            lines.append(f"{who}：{c}")
    return "\n".join(lines)


def chunk_dialogue(rows: list[dict], *, gap: int = DIALOGUE_GAP,
                   max_n: int = DIALOGUE_MAX_MESSAGES,
                   max_chars: int = DIALOGUE_MAX_CHARS) -> list[list[dict]]:
    r"""把**按时间升序**的消息切成对话块（纯函数，好单测）。

    断块条件（谁先到算谁）：
      · 与上一条的间隔 **> gap** 秒（正好 gap 不断 —— 边界有测试盯着）
      · 这一块已经有 **max_n** 条
      · 再加这条会超过 **max_chars** 字
    rows 需要 ts / speaker / content / is_own（uid 可选，用于回查）。
    """
    blocks: list[list[dict]] = []
    cur: list[dict] = []
    cur_chars = 0
    for m in rows or []:
        if not isinstance(m, dict):
            continue
        ts = _as_int(m.get("ts"))
        n_chars = len(_block_line_content(m.get("content") or "", bool(m.get("is_own"))))
        if cur:
            if ts - _as_int(cur[-1].get("ts")) > int(gap):
                blocks.append(cur)
                cur, cur_chars = [], 0
            elif len(cur) >= int(max_n):
                blocks.append(cur)
                cur, cur_chars = [], 0
            elif cur_chars + n_chars > int(max_chars):
                blocks.append(cur)
                cur, cur_chars = [], 0
        cur.append({"ts": ts, "speaker": m.get("speaker") or "", "content": m.get("content") or "",
                    "is_own": bool(m.get("is_own")), "uid": str(m.get("uid") or "")})
        cur_chars += n_chars
    if cur:
        blocks.append(cur)
    return blocks


def _block_row(r) -> dict:
    """dialogue_blocks 一行 -> dict（含拼给模型的文本）。"""
    return {"id": int(r[0]), "group_id": r[1] or "", "start_ts": int(r[2] or 0),
            "end_ts": int(r[3] or 0), "n_messages": int(r[4] or 0), "text": r[5] or ""}


_BLOCK_COLS = "id, group_id, start_ts, end_ts, n_messages, text"


# ---------------------------------------------------------------- 向量表 uid 约定
_EMB_SEP = "|"

# 哪些 kind 的**群前缀写进了 uid**（见 _emb_store_uid）：只有这两类的"行 -> 群"是绑死的，
# 失效时能按群精确丢；别的 kind（含 knowledge 和以后新增的）一律整类丢。
# ⚠️ 加新 kind 时先看 _emb_store_uid 走哪条分支，别照抄。
_EMB_GID_IN_UID = ("message", "block")


def _emb_store_uid(kind: str, group_id: str, uid: str) -> str:
    """embeddings 表里真正用的主键 uid。

    ⚠️ 那张表的主键是 (uid, kind)，**没有 group_id**。而 bot.py 的消息 uid 是
    "rest:{localId}" —— localId 是按会话计数的，两个群很容易撞上同一个数字。
    一旦撞了，(uid, kind) 会互相覆盖：一个群的向量被另一个群顶掉，还得反复重建。
    所以 message 入库时带上群前缀（"群ID|消息uid"），knowledge 用 "kb:{行id}"。
    emb_get_matrix() 返回时会去掉前缀，调用方拿到的仍然是消息自己的 uid。
    """
    k = str(kind or "")
    u = str(uid or "")
    if k == "knowledge":
        return u if u.startswith("kb:") else "kb:" + u
    gid = str(group_id or "")
    if not gid or _EMB_SEP in u:
        return u
    return gid + _EMB_SEP + u


def _emb_plain_uid(uid: str) -> str:
    """去掉群前缀，还原成调用方认识的 uid。"""
    u = str(uid or "")
    return u.split(_EMB_SEP, 1)[1] if _EMB_SEP in u else u


# ---------------------------------------------------------------- 知识库工具
_KB_COLS = ("id, group_id, category, title, content, tags, source, "
            "enabled, created_at, updated_at")

# kb_update 允许改的字段（其他字段一律拒绝，见 kb_update）
_KB_UPDATABLE = ("group_id", "category", "title", "content", "tags", "source", "enabled")


def _kb_row(row) -> dict:
    """knowledge 表的一行 -> 冻结契约要求的 10 键 dict（不多不少）。"""
    return {
        "id": int(row[0]),
        "group_id": row[1] or "",
        "category": row[2] or "",
        "title": row[3] or "",
        "content": row[4] or "",
        "tags": row[5] or "",
        "source": row[6] or "manual",
        "enabled": bool(row[7]),
        "created_at": _as_int(row[8]),
        "updated_at": _as_int(row[9]),
    }


def _fallback_score(text: str, terms: list) -> float:
    if not text or not terms:
        return 0.0
    low = str(text).lower()
    return float(sum(len(t) for t in set(terms) if t and t.lower() in low))


def _score(text, terms) -> float:
    """命中打分：优先用 retrieve.score_text（和消息检索同一套权重）。"""
    fn = _score_text or _fallback_score
    try:
        return float(fn(text, terms) or 0.0)
    except Exception:  # noqa: BLE001
        return _fallback_score(text, terms)


def _split_label(stem: str, label: str):
    """parse_markdown 的 label -> (category, title)。

    label 形如 "群成员 · 成员丙 > 外号"：category="群成员"、title="成员丙 > 外号"；
    整篇没有小标题时 label == stem，此时 category=title=文件名。
    """
    if not label or label == stem:
        return stem, stem
    cat, sep, rest = label.partition(" · ")
    if not sep:
        return stem, (label.strip() or stem)
    cat = cat.strip() or stem
    # 写文件的人常把一级标题写得和文件名一样（# 群成员 + ## 成员丙），
    # 这种重复的首层去掉，title 才是干净的 "成员丙"
    parts = [p.strip() for p in rest.split(">")]
    if parts and parts[0] == cat:
        parts = parts[1:]
    return cat, (" > ".join(p for p in parts if p) or cat)


class Store:
    """SQLite 消息仓库。线程安全，可长期持有。"""

    def __init__(self, db_path: str | None = None) -> None:
        """db_path=None -> wechat-ai-bot/data/bot.db（按文件位置解析，不受 cwd 影响）。

        传 ":memory:" 得到纯内存库（测试用，进程退出即消失）。
        """
        self.db_path = str(db_path) if db_path else str(_DEFAULT_DB)
        if self.db_path != ":memory:":
            try:
                parent = Path(self.db_path).expanduser().resolve().parent
                parent.mkdir(parents=True, exist_ok=True)   # data/ 不存在就建
            except OSError as e:
                log.warning("建库目录失败 %s：%s", self.db_path, e)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.db_path, timeout=10.0, check_same_thread=False
        )
        # ---- 向量矩阵缓存（2026-09-27 性能修复，见 _emb_get_matrix_cached 上面那段注释）----
        self._emb_cache: "OrderedDict[tuple, tuple]" = OrderedDict()
        self._emb_cache_bytes = 0      # 只统计 blob（uids 那点开销另算，量级 1/25）
        self._emb_epoch: dict = {}     # key -> 该键被失效过几次（防"构造期间被写"挂旧快照）
        self._emb_cache_lock = threading.RLock()
        self._emb_building: dict = {}  # key -> Event：同一个键只让一个线程去读盘
        self._emb_reader_conn = None   # 只读大向量的独立连接（不参与 _lock）
        self._emb_reader_lock = threading.Lock()
        # ---- 增量索引的"没活干"短路状态（2026-09-30 性能修复，见 index_candidates）----
        self._idx_none: dict = {}      # (kind, group, model) -> 上次算出"没有候选"时的指纹
        self._idx_lock = threading.Lock()
        self._init_schema()

    # ------------------------------------------------------------ 知识库变更日志
    def _kb_log(self, action: str, entry_id=None, group_id: str = "", category: str = "",
                title: str = "", source: str = "", actor: str = "unknown",
                detail: str = "", ts: int | None = None,
                before: str | None = None, after: str | None = None,
                request_id: str = "", model: str = "", source_text: str = "") -> None:      # 2026-10-05：可追溯到那次调用
        """写一条变更日志。**失败只告警，绝不影响主流程**（日志不能拖垮知识库写入）。

        before/after：改前 / 改后正文快照（删除时 before = 删之前的正文）。
        正文可能上千字 —— 入库前用 _clip 截断，别让日志表把库撑爆。
        """
        try:
            with self._lock:
                self._conn.execute(
                    "INSERT INTO kb_log (ts, action, entry_id, group_id, category, title, "
                    "source, actor, detail, before, after, request_id, model, source_text) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (int(ts if ts is not None else time.time()), str(action),
                     int(entry_id) if entry_id else None, str(group_id or ""),
                     str(category or ""), str(title or ""), str(source or ""),
                     str(actor or "unknown"), str(detail or ""),
                     None if before is None else _clip(before),
                     None if after is None else _clip(after),
                     str(request_id or ""), str(model or ""), str(source_text or "")),
                )
                self._conn.commit()
        except sqlite3.Error as e:
            log.warning("写 kb_log 失败（忽略）：%s", e)

    def _backfill_kb_log(self) -> None:
        """一次性回填：老库里的知识条目没有日志，用 created_at/updated_at 补出来。

        用 kv 打标记，**只跑一次**；这样网页上的「收录日志」一打开就有内容而不是空的。
        """
        try:
            if str(self.kv_get("kb_log_backfilled", "") or "").strip():
                return
            with self._lock:
                rows = self._conn.execute(
                    "SELECT id, group_id, category, title, source, created_at, updated_at "
                    "FROM knowledge"
                ).fetchall()
            actor_of = {"extracted": "build_kb", "owner": "web", "digest": "digest",
                        "manual": "web", "learned": "bot"}
            n_add = n_upd = 0
            for r in rows:
                actor = actor_of.get(str(r[4] or ""), "unknown")
                self._kb_log("add", entry_id=r[0], group_id=r[1], category=r[2], title=r[3],
                             source=r[4], actor=actor, detail="（回填：按创建时间）", ts=r[5])
                n_add += 1
                if int(r[6] or 0) > int(r[5] or 0) + 1:
                    self._kb_log("update", entry_id=r[0], group_id=r[1], category=r[2],
                                 title=r[3], source=r[4], actor=actor,
                                 detail="（回填：按修改时间）", ts=r[6])
                    n_upd += 1
            self.kv_set("kb_log_backfilled", "%d add / %d update" % (n_add, n_upd))
            log.info("kb_log 回填完成：%d 条 add + %d 条 update", n_add, n_upd)
        except Exception as e:  # noqa: BLE001 - 回填失败不能挡住启动
            log.warning("kb_log 回填失败（忽略）：%s", e)

    # ------------------------------------------------------------ 建表
    def _init_schema(self) -> None:
        with self._lock:
            try:
                # WAL：读写不互相阻塞（:memory: 会返回 "memory"，无副作用）
                self._conn.execute("PRAGMA journal_mode=WAL").fetchone()
                self._conn.execute("PRAGMA synchronous=NORMAL")
                self._conn.execute("PRAGMA busy_timeout=10000")
            except sqlite3.Error as e:
                log.warning("设置 PRAGMA 失败（不影响功能）：%s", e)
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    group_id   TEXT    NOT NULL,
                    uid        TEXT    NOT NULL,
                    ts         INTEGER NOT NULL DEFAULT 0,
                    sender     TEXT    NOT NULL DEFAULT '',
                    speaker    TEXT    NOT NULL DEFAULT '',
                    content    TEXT    NOT NULL DEFAULT '',
                    is_own     INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL DEFAULT 0,
                    UNIQUE (group_id, uid)
                )
                """
            )
            # 最近 N 条 / 时间范围查询走这个索引
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_group_ts "
                "ON messages (group_id, ts)"
            )
            # ---------------- 知识库（用户已决定不再用 knowledge/*.md） ----------------
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS knowledge (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id   TEXT NOT NULL DEFAULT '',
                    category   TEXT NOT NULL,
                    title      TEXT NOT NULL,
                    content    TEXT NOT NULL,
                    tags       TEXT NOT NULL DEFAULT '',
                    source     TEXT NOT NULL DEFAULT 'manual',
                    enabled    INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    UNIQUE(group_id, category, title)
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_kb_cat "
                "ON knowledge(group_id, category, enabled)"
            )
            # ---------------- 知识库变更日志（谁、什么时候、把什么写进/删出了知识库） ---------------- knowledge 表只有 created_at/updated_at：删掉的不留痕，也分不清是网页改的、
            # 机器人自动学的、还是脚本跑的。这张表补上这个盲区（task-26）。
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS kb_log (
                    id       INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts       INTEGER NOT NULL,
                    action   TEXT    NOT NULL,
                    entry_id INTEGER,
                    group_id TEXT    NOT NULL DEFAULT '',
                    category TEXT    NOT NULL DEFAULT '',
                    title    TEXT    NOT NULL DEFAULT '',
                    source   TEXT    NOT NULL DEFAULT '',
                    actor    TEXT    NOT NULL DEFAULT 'unknown',
                    detail   TEXT    NOT NULL DEFAULT '',
                    request_id TEXT  NOT NULL DEFAULT '',   -- 哪一次调用写的（2026-10-05）
                    model      TEXT  NOT NULL DEFAULT '',
                    source_text TEXT NOT NULL DEFAULT ''  -- 触发收录的用户消息（2026-10-31）
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_kb_log_ts ON kb_log(ts DESC)"
            )
            # 注意：回填在 _init_schema 末尾调用（那时 kv 表已经建好了） 平滑迁移：补 before/after（改前/改后正文快照）。老行留 NULL —— **不硬造**。
            try:
                cols = {r[1] for r in self._conn.execute("PRAGMA table_info(kb_log)").fetchall()}
                for col in ("before", "after", "request_id", "model", "source_text"):
                    if col not in cols:
                        self._conn.execute("ALTER TABLE kb_log ADD COLUMN %s TEXT" % col)
                        log.info("kb_log 迁移：补了 %s 列（老记录留 NULL）", col)
            except sqlite3.Error as e:
                log.warning("kb_log 迁移失败（不影响功能）：%s", e)
            # ---------------- 键值表（人设提示词等） ----------------
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS kv (
                    key        TEXT PRIMARY KEY,
                    value      TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL
                )
                """
            )
            # ---------------- token 用量（网页要看机器人烧了多少 token） ----------------
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS usage (
                    id                INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts                INTEGER NOT NULL,
                    model             TEXT    NOT NULL DEFAULT '',
                    kind              TEXT    NOT NULL DEFAULT '',
                    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens      INTEGER NOT NULL DEFAULT 0,
                    group_id          TEXT    NOT NULL DEFAULT '',
                    speaker           TEXT    NOT NULL DEFAULT '',
                    request_id        TEXT    NOT NULL DEFAULT '',  -- 哪一次调用（2026-10-05）
                    elapsed_ms        INTEGER NOT NULL DEFAULT 0     -- 这次调用用了多久（2026-11-30；0=没记过）
                )
                """
            )
            # 平滑迁移：usage 补 **provider（厂家）** 列 —— 用户要「这次用的哪家」（task-67）。 做法跟上面 kb_log 的迁移一致：PRAGMA 看一眼，缺了才 ALTER，**幂等**（重复跑不报错）； 老记录留空串（网页显示「—」），**不硬造**数据。
            try:
                cols = {r[1] for r in self._conn.execute("PRAGMA table_info(usage)").fetchall()}
                if "provider" not in cols:
                    self._conn.execute(
                        "ALTER TABLE usage ADD COLUMN provider TEXT NOT NULL DEFAULT ''"
                    )
                    log.info("usage 迁移：补了 provider 列（老记录留空）")
                # task-70：**失败的调用也要记账**，而且要一眼看出是失败的 ok    = 1 成功 / 0 失败（**老记录默认 1**：以前只记成功 —— 那时候失败 的调用根本没进库，所以老行确实是成功，不是硬造）
                #   error = 失败原因（空响应的完整诊断写这儿，下次出问题直接给我们看） 字段名跟 D 对齐（他说前端读 ok -> status -> success，我们直接用 ok）
                if "ok" not in cols:
                    self._conn.execute(
                        "ALTER TABLE usage ADD COLUMN ok INTEGER NOT NULL DEFAULT 1"
                    )
                    log.info("usage 迁移：补了 ok 列（老记录默认 1 = 成功）")
                if "error" not in cols:
                    self._conn.execute(
                        "ALTER TABLE usage ADD COLUMN error TEXT NOT NULL DEFAULT ''"
                    )
                    log.info("usage 迁移：补了 error 列（失败诊断）")
                # tokens_known = 这次调用的 token 数**到底知不知道** 1 = 知道（有 resp，数字是真的；**老记录全是成功的，所以默认 1 正确**）
                #   0 = 不知道（超时/连不上/400 没有 resp —— 请求确实发出去了、**钱可能花了**，
                #       但我们拿不到 usage。记 0 会被理解成"免费"，所以标出来让网页显示「未知」）
                # ⚠️ 刻意**不**用 -1 之类的哨兵值：那样每个 SUM 都得改，漏一个就把总账算错。
                if "request_id" not in cols:
                    self._conn.execute(
                        "ALTER TABLE usage ADD COLUMN request_id TEXT NOT NULL DEFAULT ''"
                    )
                    log.info("usage 迁移：补了 request_id 列（老记录留空 = 跳不了上下文）")
                if "tokens_known" not in cols:
                    self._conn.execute(
                        "ALTER TABLE usage ADD COLUMN tokens_known INTEGER NOT NULL DEFAULT 1"
                    )
                    log.info("usage 迁移：补了 tokens_known 列（老记录默认 1 = 已知）")
                # elapsed_ms = **这次调用从发出到收完用了多久**（2026-11-30 用户要：
                #   用量明细里要看"这次卡了多久"；以前只有 prompt_log 的 jsonl 里有，网页看不到）。
                #   老记录默认 0 = 没记过 -> 页面显示「—」，**不硬造**。
                if "elapsed_ms" not in cols:
                    self._conn.execute(
                        "ALTER TABLE usage ADD COLUMN elapsed_ms INTEGER NOT NULL DEFAULT 0"
                    )
                    log.info("usage 迁移：补了 elapsed_ms 列（老记录 0 = 没记过）")
            except sqlite3.Error as e:
                log.warning("usage 迁移失败（不影响功能）：%s", e)
            # 🔴 task-112：messages 补 **request_id** 列 —— 一次用户请求的所有模型调用
            #    共用一个 id，机器人自己那条回复也存下它，网页才能"点这条回复看它当时的完整上下文"。
            #    做法和上面一样：PRAGMA 看一眼、缺了才 ALTER、**幂等**；老消息留空串（关联不上是正常的）。
            #    ⚠️ 刻意**不改 uid 格式**（去重 + 轮询游标都依赖它）。
            try:
                cols = {r[1] for r in
                        self._conn.execute("PRAGMA table_info(messages)").fetchall()}
                if "request_id" not in cols:
                    self._conn.execute(
                        "ALTER TABLE messages ADD COLUMN request_id TEXT NOT NULL DEFAULT ''"
                    )
                    log.info("messages 迁移：补了 request_id 列（老消息留空）")
            except sqlite3.Error as e:
                log.warning("messages 迁移失败（不影响功能）：%s", e)
            # ---------------- 对话块（方案 C / task-101）----------------
            # 一条消息 -> 一段对话块：检索的单位从"一句话"变成"一段聊了什么"。
            # 向量仍然放 embeddings（kind='block'，uid=blk:<行id>），文本必须另存（那张表没有文本列）。
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dialogue_blocks (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id   TEXT    NOT NULL DEFAULT '',
                    start_ts   INTEGER NOT NULL DEFAULT 0,
                    end_ts     INTEGER NOT NULL DEFAULT 0,
                    n_messages INTEGER NOT NULL DEFAULT 0,
                    first_uid  TEXT    NOT NULL DEFAULT '',
                    last_uid   TEXT    NOT NULL DEFAULT '',
                    text       TEXT    NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL DEFAULT 0,
                    UNIQUE (group_id, start_ts, end_ts)
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_block_group_ts "
                "ON dialogue_blocks (group_id, start_ts)"
            )
            # ---------------- 向量索引（语义检索，bge-small-zh-v1.5 等） ----------------
            # uid 的约定见模块顶部的 _emb_store_uid()：message 带群前缀，knowledge 用 kb:id
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS embeddings (
                    uid        TEXT NOT NULL,
                    group_id   TEXT NOT NULL DEFAULT '',
                    kind       TEXT NOT NULL,
                    vec        BLOB NOT NULL,
                    dim        INTEGER NOT NULL,
                    model      TEXT NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (uid, kind)
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_emb_kind ON embeddings(kind, group_id)"
            )
            self._conn.commit()
        # 一次性回填放在最后：那时 kv 表已经建好（fresh 库首次打开时 kv 还不存在）
        self._backfill_kb_log()

    # ------------------------------------------------------------ 写
    def _prepare(self, group_id: str, msg: dict):
        """msg -> 一行参数；不该入库时返回 None。"""
        if not group_id or not isinstance(msg, dict):
            return None
        content = str(msg.get("content") or "").strip()
        if not content:
            return None
        if len(content) > MAX_CONTENT:
            content = content[:MAX_CONTENT]
        sender = str(msg.get("sender") or "").strip()
        speaker = str(msg.get("speaker") or "").strip() or sender
        uid = str(msg.get("uid") or "").strip()
        ts = _as_int(msg.get("ts"))
        if ts <= 0:
            # normalize() 拿不到 createTime 时 ts=0；用当前时间兜底， 否则这些消息永远排在 1970 年，把 recent() 的顺序搞乱。
            ts = int(time.time())
        if not uid:
            h = hashlib.sha1(
                (str(group_id) + "|" + str(ts) + "|" + sender + "|" + content)
                .encode("utf-8")
            ).hexdigest()[:20]
            uid = "auto:" + h
        return (
            str(group_id), uid, ts, sender, speaker, content,
            1 if _truthy(msg.get("is_own")) else 0, int(time.time()),

            str(msg.get("request_id") or "")[:64],
        )

    def add_message(self, group_id: str, msg: dict) -> bool:
        """入库一条消息。已存在（同 group_id + uid）返回 False；content 为空返回 False。"""
        row = self._prepare(group_id, msg)
        if row is None:
            return False
        with self._lock:
            cur = self._conn.execute(_INSERT_SQL, row)
            self._conn.commit()
            return cur.rowcount > 0

    def add_many(self, group_id: str, msgs) -> int:
        """批量入库（单事务）。返回真正新增的条数 —— 回填历史时用，快很多。"""
        if not group_id or not msgs:
            return 0
        rows = []
        for m in msgs:
            r = self._prepare(group_id, m)
            if r is not None:
                rows.append(r)
        if not rows:
            return 0
        with self._lock:
            before = self._conn.total_changes
            with self._conn:  # 单事务提交
                self._conn.executemany(_INSERT_SQL, rows)
            return self._conn.total_changes - before

    # ------------------------------------------------------------ 读
    def recent(self, group_id: str, n: int = 30) -> list[dict]:
        """最近 n 条，按 ts 升序返回（最老的在前）。"""
        n = _as_int(n)
        if not group_id or n <= 0:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT uid, ts, sender, speaker, content, is_own FROM messages "
                "WHERE group_id = ? ORDER BY ts DESC, rowid DESC LIMIT ?",
                (str(group_id), n),
            ).fetchall()
        return [_row_to_dict(r) for r in reversed(rows)]

    def request_ids_for(self, group_id: str, uids: list) -> dict:
        """给定消息 uid -> request_id（只返回**有值**的）。网页「看上下文」入口用。

        ⚠️ 不放进 _row_to_dict：那个 dict 是**冻结的 6 键契约**（test_store 有断言盯着），
           加键会把契约撑破；这里按需查一次，代价可以忽略（一页最多几十条）。
        """
        gid = str(group_id or "")
        want = [str(u or "") for u in (uids or []) if str(u or "")]
        if not gid or not want:
            return {}
        out: dict = {}
        with self._lock:
            for i in range(0, len(want), 400):
                part = want[i:i + 400]
                sql = ("SELECT uid, request_id FROM messages WHERE group_id = ? AND uid IN ("
                       + ",".join("?" * len(part)) + ") AND request_id != ''")
                for uid, rid in self._conn.execute(sql, [gid] + part):
                    if rid:
                        out[str(uid)] = str(rid)
        return out

    def message_by_request_id(self, group_id: str, request_id: str) -> dict | None:
        """反向查：这个 request_id 对应的那条**机器人回复**（网页"跳回群里那条消息"用）。

        没有就返回 None（老消息没有 request_id，这是正常的）。
        """
        gid = str(group_id or "")
        rid = str(request_id or "").strip()
        if not gid or not rid:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT uid, ts, speaker, content FROM messages "
                "WHERE group_id = ? AND request_id = ? AND is_own = 1 "
                "ORDER BY ts DESC LIMIT 1", (gid, rid)).fetchone()
        if not row:
            return None
        return {"uid": row[0] or "", "ts": _as_int(row[1]), "speaker": row[2] or "",
                "content": (row[3] or "")[:300], "request_id": rid}

    def window(self, group_id: str, ts: int, before: int = 2,
               after: int = 2) -> list[dict]:
        """取某条消息**前后各 N 条**的上下文窗口（按 ts 升序返回），给 retrieve 的 ② 层回填用。

        借参照项目「Small-to-Big」的思路（Odysseia 的记忆单元本身就是 10 条消息的块，
        命中后回填父文档）；我们检索到的是**单条消息**，上下文经常不够 ——
        用户问「对8 是什么意思」，只召回到孤零零一条「对8」，模型看不出语境。

        ⚠️ 两次查询（往前 / 往后）而不是一条 BETWEEN：同一个 ts 上可能有多条消息，
           用 BETWEEN 会把「同秒的其它消息」全漏进来、也可能截不到真正的邻居。
        中心那条会在两次查询里各出现一次，最后按 uid 去重。
        """
        gid = str(group_id or "")
        center = _as_int(ts)
        if not gid or center <= 0:
            return []
        b = max(0, _as_int(before))
        a = max(0, _as_int(after))
        if not b and not a:
            return []
        cols = "uid, ts, sender, speaker, content, is_own"
        rows: list = []
        with self._lock:
            if b:
                rows.extend(self._conn.execute(
                    f"SELECT {cols} FROM messages WHERE group_id = ? AND ts <= ? "
                    "ORDER BY ts DESC, rowid DESC LIMIT ?",
                    (gid, center, b + 1),
                ).fetchall())
            if a:
                rows.extend(self._conn.execute(
                    f"SELECT {cols} FROM messages WHERE group_id = ? AND ts >= ? "
                    "ORDER BY ts ASC, rowid ASC LIMIT ?",
                    (gid, center, a + 1),
                ).fetchall())
        # 按时间排好、按 uid 去重（中心那条查了两遍）
        out: list[dict] = []
        seen: set = set()
        for m in sorted((_row_to_dict(r) for r in rows),
                        key=lambda d: (_as_int(d.get("ts")), str(d.get("uid") or ""))):
            uid = m.get("uid")
            if not uid or uid in seen:
                continue
            seen.add(uid)
            out.append(m)
        return out

    def search_exact(self, group_id: str, phrase: str, limit: int = 10,
                     exclude_uids: set | None = None) -> list[dict]:
        r"""整串子串匹配：content 里**原样连续包含** phrase 的消息。

        和 search() 的分工：
            search()       把 query 切成 2-gram 分别 LIKE，按命中词长度求和打分
            search_exact() 要求 phrase 连续出现 —— 专给「精确提问」一路候选
        借参照项目 EXACT_MATCH_BOOST 的思想（它是 SQL ILIKE + 1000 分，
        我们在 retrieve._rrf_merge 里按 uid 加分）。群里问梗/黑话基本都是原文提问
        （「少人是谁」「大红是哪个队」），这一路几乎白捡。

        ASCII 大小写不敏感（SQLite LIKE 对 ASCII 天然不敏感），中文原样比对。
        排序 = ts DESC（最近的在前）：精确命中之间没有相关度可排，取最近的更有用。
        """
        limit = _as_int(limit)
        gid = str(group_id or "")
        ph = str(phrase or "")
        if not gid or limit <= 0 or not ph:
            return []
        sql = ("SELECT uid, ts, sender, speaker, content, is_own FROM messages "
               "WHERE group_id = ? AND content LIKE ? ESCAPE '" + _BS + "'")
        params: list = [gid, "%" + _like_escape(ph) + "%"]
        excl = [str(u) for u in (exclude_uids or ()) if u]
        if excl:
            sql += " AND uid NOT IN (" + ",".join("?" * len(excl)) + ")"
            params.extend(excl)
        sql += " ORDER BY ts DESC, rowid DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]

    def search(self, group_id: str, query: str, limit: int = 20,
               exclude_uids: set | None = None) -> list[dict]:
        r"""关键词检索历史消息。

        中文没有分词器，所以把 query 切成 2-gram 后逐个 LIKE 匹配，
        按命中权重求和打分（term 越长权重越高）。

        排序 = **相关度 DESC，平手时 ts DESC（最近的在前）**。
        ⚠️ 平手**不能**取最老的：35k 条 / 13 个月的规模下，常见词会命中上千条、
        分数大量平手，按 ts 升序会把 2025 年的老消息顶到前面 —— 越久远越容易被
        检索到，完全反了。（recent() 不受影响，它是时间窗口，仍然按 ts 升序。）

        为什么不能整串匹配：re.findall(r"[\w\u4e00-\u9fa5]{2,}", "旮旯给木是什么")
        得到的是**一整个词** "旮旯给木是什么"，拿去查永远命中不了 "旮旯给木"。
        """
        limit = _as_int(limit)
        if not group_id or limit <= 0:
            return []
        terms = _query_terms(query)
        if not terms:
            # 切不出词（整句都是停用词 / 单个 ASCII 字符）时退化成子串匹配， 宁可粗糙也别直接返回空。
            q = str(query or "").strip()
            if not q:
                return []
            terms = [q[:MAX_TERM_LEN]]

        patterns = [_like_escape(t) for t in terms]
        weights = [len(t) for t in terms]

        score_expr = " + ".join(
            "(CASE WHEN " + _LIKE + " THEN ? ELSE 0 END)" for _ in patterns
        )
        or_expr = " OR ".join([_LIKE] * len(patterns))
        sql = (
            "SELECT uid, ts, sender, speaker, content, is_own, ("
            + score_expr + ") AS score "
            "FROM messages WHERE group_id = ? AND (" + or_expr + ")"
        )
        # 参数顺序必须和 SQL 文本顺序一致：先 SELECT 里的打分，再 WHERE
        params: list = []
        for pat, w in zip(patterns, weights):
            params.append("%" + pat + "%")
            params.append(w)
        params.append(str(group_id))
        for pat in patterns:
            params.append("%" + pat + "%")

        excl = [str(u) for u in (exclude_uids or ()) if u]
        if excl:
            sql += " AND uid NOT IN (" + ",".join("?" * len(excl)) + ")"
            params.extend(excl)

        # 相关度优先；同分取最近的（ts DESC）。rowid DESC 只是让 ts 完全相同时 的结果稳定可复现（同一条消息重复检索顺序不会抖）。
        sql += " ORDER BY score DESC, ts DESC, rowid DESC LIMIT ?"
        params.append(limit)

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]

    def count(self, group_id: str | None = None) -> int:
        """总条数；给了 group_id 就只数这个群。"""
        with self._lock:
            if group_id:
                cur = self._conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE group_id = ?",
                    (str(group_id),),
                )
            else:
                cur = self._conn.execute("SELECT COUNT(*) FROM messages")
            return int(cur.fetchone()[0])

    def count_since(self, group_id: str | None = None, since_ts: int = 0,
                    is_own: bool | None = None) -> int:
        """数消息条数，给 Web 算「今日回复数」用。

        group_id  None = 所有群；给了就只数这个群
        since_ts  0    = 不限时间；否则只数 ts >= since_ts 的
        is_own    None = 不按收发过滤
                  True = 只数自己发的（= 机器人的回复数）
                  False= 只数别人发的（= 群里人类发言数）
        """
        where: list[str] = []
        params: list = []
        if group_id:
            where.append("group_id = ?")
            params.append(str(group_id))
        if _as_int(since_ts) > 0:
            where.append("ts >= ?")
            params.append(_as_int(since_ts))
        if is_own is not None:
            where.append("is_own = ?")
            params.append(1 if is_own else 0)
        sql = "SELECT COUNT(*) FROM messages"
        if where:
            sql += " WHERE " + " AND ".join(where)
        with self._lock:
            return int(self._conn.execute(sql, params).fetchone()[0])

    def is_seen(self, group_id: str, uid: str) -> bool:
        """这条消息是否已经在库里（给 Lead 做跨重启去重用，非契约接口）。"""
        if not group_id or not uid:
            return False
        with self._lock:
            cur = self._conn.execute(
                "SELECT 1 FROM messages WHERE group_id = ? AND uid = ? LIMIT 1",
                (str(group_id), str(uid)),
            )
            return cur.fetchone() is not None

    # ------------------------------------------------------------ 知识库
    def kb_list(self, group_id: str = "", category: str | None = None,
                enabled_only: bool = False) -> list[dict]:
        """列知识库条目。

        group_id 规则（全项目统一，Web 端和 B 都按这个理解）：
            group_id = ""            只返回全局条目（group_id 字段为空串的那些）
            group_id = "xxx@chatroom" 返回「该群的条目 + 全局条目」——
                                      全局条目所有群共享，群专属条目只在该群生效
        category     None = 不过滤；否则精确匹配分类（群成员/群里的梗/游戏黑话/大事记/话题/自定义...）
        enabled_only True = 只返回 enabled=1（被停用的条目不参与检索，但仍在库里）

        排序：category 升序 -> id 升序（同一分类的条目挨在一起，稳定可预测）
        """
        gid = str(group_id or "")
        sql = ("SELECT " + _KB_COLS + " FROM knowledge WHERE ")
        params: list = []
        if gid:
            sql += "(group_id = ? OR group_id = '')"
            params.append(gid)
        else:
            sql += "group_id = ''"
        if category is not None:
            sql += " AND category = ?"
            params.append(str(category))
        if enabled_only:
            sql += " AND enabled = 1"
        sql += " ORDER BY category ASC, id ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [_kb_row(r) for r in rows]

    def kb_categories(self, group_ids: list | None = None) -> list[str]:

        out: list[str] = []
        seen: set = set()
        with self._lock:
            for gid in (list(group_ids) if group_ids else [""]):
                g = str(gid or "")
                if g:
                    sql = ("SELECT DISTINCT category FROM knowledge "
                           "WHERE (group_id = ? OR group_id = '') ORDER BY category ASC")
                    params: list = [g]
                else:
                    sql = ("SELECT DISTINCT category FROM knowledge "
                           "WHERE group_id = '' ORDER BY category ASC")
                    params = []
                for (cat,) in self._conn.execute(sql, params):
                    c = str(cat or "")
                    if c and c not in seen:
                        seen.add(c)
                        out.append(c)
        return out

    def kb_add(self, category: str, title: str, content: str, *, group_id: str = "",
               tags: str = "", source: str = "manual", actor: str = "unknown",
               request_id: str = "", model: str = "") -> int:      # 2026-10-05：网页手动新增没有 id，传空
        """新增一条。返回新行 id。

        ⚠️ (group_id, category, title) 已经存在时**返回 -1，不抛异常**（便于 Web 层处理）。
           想"有则覆盖"请用 kb_upsert()。
        """
        if not str(category or "").strip() or not str(title or "").strip():
            return -1
        now = int(time.time())
        try:
            with self._lock:
                cur = self._conn.execute(
                    "INSERT INTO knowledge "
                    "(group_id, category, title, content, tags, source, enabled, "
                    " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)",
                    (str(group_id or ""), str(category).strip(), str(title).strip(),
                     str(content or ""), str(tags or ""), str(source or "manual"),
                     now, now),
                )
                self._conn.commit()
                new_id = int(cur.lastrowid or -1)
            if new_id > 0:
                self._kb_log("add", entry_id=new_id, group_id=group_id, category=category,
                             title=title, source=source, actor=actor,
                             detail="新增（%s）" % (source or "manual"),
                             after=str(content or ""),
                             request_id=request_id, model=model)
            return new_id
        except sqlite3.IntegrityError:
            return -1

    def kb_upsert(self, category: str, title: str, content: str, *, group_id: str = "",
                  tags: str = "", source: str | None = None, actor: str = "unknown",
                  request_id: str = "", model: str = "", source_text: str = "") -> int:      # 2026-10-05：可追溯

        if not str(category or "").strip() or not str(title or "").strip():
            return -1
        gid = str(group_id or "")
        cat = str(category).strip()
        ttl = str(title).strip()
        now = int(time.time())
        with self._lock:
            prev = self._conn.execute(
                "SELECT id, content FROM knowledge WHERE group_id = ? AND category = ? AND title = ?",
                (gid, cat, ttl),
            ).fetchone()
            existed = prev is not None
            old_content = str(prev[1] or "") if prev else None
            # 🔴 task-139⑧：**没显式给 source 就别动它**（SQL 里直接不写那一列）
            _set = ("content = excluded.content, tags = excluded.tags, "
                    "updated_at = excluded.updated_at")
            if source is not None:
                _set = ("content = excluded.content, tags = excluded.tags, "
                        "source = excluded.source, updated_at = excluded.updated_at")
            self._conn.execute(
                "INSERT INTO knowledge "
                "(group_id, category, title, content, tags, source, enabled, "
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?) "
                "ON CONFLICT(group_id, category, title) DO UPDATE SET " + _set,
                (gid, cat, ttl, str(content or ""), str(tags or ""),
                 str(source if source is not None else "manual"), now, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT id FROM knowledge WHERE group_id = ? AND category = ? AND title = ?",
                (gid, cat, ttl),
            ).fetchone()
        new_id = int(row[0]) if row else -1


        #    KB 向量只建不用 —— **一旦开 KB 混合检索这个 bug 立刻显形**。 （对照项目 Odysseia 的等价做法：「重建索引前先按实体删干净」。）
        if new_id > 0 and existed and old_content is not None \
                and str(old_content) != str(content or ""):
            with self._lock:
                self._conn.execute(
                    "DELETE FROM embeddings WHERE kind = 'knowledge' AND uid = ?",
                    (f"kb:{new_id}",),
                )
                self._conn.commit()
                # 级联删也要让知识向量缓存失效（否则改完正文，检索命中的还是旧向量）
                self._emb_cache_invalidate("knowledge")
        if new_id > 0:
            self._kb_log("update" if existed else "add", entry_id=new_id, group_id=gid,
                         category=cat, title=ttl, source=source, actor=actor,
                         detail=("覆盖更新" if existed else "新增") + "（%s）" % (source or "manual"),
                         before=old_content if existed else None, after=str(content or ""),
                         request_id=request_id, model=model, source_text=source_text)
        return new_id

    def kb_update(self, kb_id: int, *, actor: str = "unknown", **fields) -> bool:
        """改一条（按 id）。返回是否真的改到了（id 不存在返回 False）。

        允许的字段：group_id / category / title / content / tags / source / enabled。
        - enabled 接受 bool 或 0/1（True -> 1，False -> 0）
        - 不认识的字段名直接 ValueError —— 早炸早发现，不要静默忽略拼错的字段
        - 改成和另一条相同的 (group_id, category, title) 会撞唯一键 -> 返回 False（不抛）
        - updated_at 自动刷新；created_at 不动
        """
        if not fields:
            return False
        bad = [k for k in fields if k not in _KB_UPDATABLE]
        if bad:
            raise ValueError(
                "kb_update 不支持的字段：" + str(bad) + "（允许：" + str(list(_KB_UPDATABLE)) + "）"
            )
        sets: list[str] = []
        params: list = []
        for k, v in fields.items():
            if k == "enabled":
                v = 1 if _truthy(v) else 0
            elif k == "group_id":
                v = str(v or "")
            else:
                v = str(v if v is not None else "")
            sets.append(k + " = ?")
            params.append(v)
        sets.append("updated_at = ?")
        params.append(int(time.time()))
        params.append(int(kb_id))
        try:
            with self._lock:
                snap = self._conn.execute(
                    "SELECT group_id, category, title, source, content FROM knowledge WHERE id = ?",
                    (int(kb_id),),
                ).fetchone()
                old_content = str(snap[4] or "") if snap else None
                cur = self._conn.execute(
                    "UPDATE knowledge SET " + ", ".join(sets) + " WHERE id = ?", params
                )
                self._conn.commit()
                if cur.rowcount <= 0:
                    return False
                snap2 = self._conn.execute(
                    "SELECT group_id, category, title, source, content FROM knowledge WHERE id = ?",
                    (int(kb_id),),
                ).fetchone() or snap
                # 🔴 正文变了 -> 作废旧向量（同 kb_upsert 的理由： index_candidates 只看"向量行在不在"，不比较 updated_at， 所以正文改了向量永远不重建，检索命中的还是旧内容）
                if old_content is not None and str(snap2[4] or "") != old_content:
                    self._conn.execute(
                        "DELETE FROM embeddings WHERE kind = 'knowledge' AND uid = ?",
                        (f"kb:{int(kb_id)}",),
                    )
                    self._conn.commit()
                    # 同上：作废旧向量的同时把缓存也丢掉
                    self._emb_cache_invalidate("knowledge")
            # 日志在锁外写（_kb_log 自己加锁；RLock 也支持嵌套，这里只是让临界区短一点）
            if len(fields) == 1 and "enabled" in fields:
                action = "enable" if _truthy(fields["enabled"]) else "disable"
            else:
                action = "update"
            detail = "、".join("%s: %s" % (k, fields[k]) for k in sorted(fields))[:200]
            self._kb_log(action, entry_id=kb_id, group_id=(snap2[0] if snap2 else ""),
                         category=(snap2[1] if snap2 else ""), title=(snap2[2] if snap2 else ""),
                         source=(snap2[3] if snap2 else ""), actor=actor, detail=detail,
                         before=old_content,
                         after=(str(snap2[4] or "") if snap2 else None))
            return True
        except sqlite3.IntegrityError:
            return False

    def kb_delete(self, kb_id: int, *, actor: str = "unknown") -> bool:
        """按 id 删除，返回是否删掉了（id 不存在返回 False）。

        删除会**留快照**到 kb_log（标题/分类/来源），这样"删了什么"事后还能查。
        """
        with self._lock:
            snap = self._conn.execute(
                "SELECT group_id, category, title, source, content FROM knowledge WHERE id = ?",
                (int(kb_id),),
            ).fetchone()
            if not snap:
                return False
            cur = self._conn.execute("DELETE FROM knowledge WHERE id = ?", (int(kb_id),))

            self._conn.execute(
                "DELETE FROM embeddings WHERE kind = 'knowledge' AND uid = ?",
                (f"kb:{int(kb_id)}",),
            )
            self._conn.commit()
            # 同上：删条目的级联删向量，也要让缓存失效
            self._emb_cache_invalidate("knowledge")
            ok = cur.rowcount > 0
        if ok:
            self._kb_log("delete", entry_id=kb_id, group_id=snap[0], category=snap[1],
                         title=snap[2], source=snap[3], actor=actor,
                         detail="删除（正文快照已留档）", before=str(snap[4] or ""))
        return ok

    def kb_log(self, *, days: int = 0, action: str = "", actor: str = "", source: str = "",
               request_id: str = "", limit: int = 200, offset: int = 0) -> list[dict]:
        """知识库变更日志（新→旧）。days=0 表示不限时间。

        action 支持逗号分隔多个（例如 "add,delete"）。
        """
        where: list[str] = []
        params: list = []
        if days and _as_int(days, 0) > 0:
            where.append("ts >= ?")
            params.append(int(time.time()) - _as_int(days, 0) * 86400)
        acts = [a.strip() for a in str(action or "").split(",") if a.strip()]
        if acts:
            where.append("action IN (" + ",".join("?" * len(acts)) + ")")
            params.extend(acts)
        if str(actor or "").strip():
            where.append("actor = ?")
            params.append(str(actor).strip())
        if str(source or "").strip():
            where.append("source = ?")
            params.append(str(source).strip())
        if str(request_id or "").strip():          # 2026-10-05：这轮调用写了哪些知识
            where.append("request_id = ?")
            params.append(str(request_id).strip())
        sql = ("SELECT id, ts, action, entry_id, group_id, category, title, source, actor, detail, "
               "before, after, request_id, model, source_text FROM kb_log"
               + (" WHERE " + " AND ".join(where) if where else "")
               + " ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?")
        # 注意：store 里的 _as_int(v, default) 只有两个参数（不像 webapp 那个带 lo/hi）
        try:
            lim = max(1, min(2000, int(limit)))
        except (TypeError, ValueError):
            lim = 200
        try:
            off = max(0, int(offset))
        except (TypeError, ValueError):
            off = 0
        params.extend([lim, off])
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [{"id": r[0], "ts": r[1], "action": r[2], "entry_id": r[3], "group_id": r[4],
                 "category": r[5], "title": r[6], "source": r[7], "actor": r[8], "detail": r[9],
                 "before": r[10], "after": r[11],
                 "request_id": (r[12] or "") if len(r) > 12 else "",
                 "model": (r[13] or "") if len(r) > 13 else "",
                 "source_text": (r[14] or "") if len(r) > 14 else ""}
                for r in rows]

    def kb_log_get(self, log_id: int) -> dict | None:
        """取单条日志（详情页用）。**老记录没有 before/after 就返回 None，不硬造。**"""
        with self._lock:
            r = self._conn.execute(
                "SELECT id, ts, action, entry_id, group_id, category, title, source, actor, detail, "
                "before, after, request_id, model, source_text FROM kb_log WHERE id = ?", (int(log_id),)
            ).fetchone()
        if not r:
            return None
        return {"id": r[0], "ts": r[1], "action": r[2], "entry_id": r[3], "group_id": r[4],
                "category": r[5], "title": r[6], "source": r[7], "actor": r[8], "detail": r[9],
                "before": r[10], "after": r[11],
                "request_id": (r[12] or "") if len(r) > 12 else "",
                "model": (r[13] or "") if len(r) > 13 else "",
                "source_text": (r[14] or "") if len(r) > 14 else ""}

    def kb_log_count(self, *, days: int = 0, action: str = "", actor: str = "",
                     source: str = "", request_id: str = "") -> int:
        """日志条数（和 kb_log 同样的筛选条件；分页用）。"""
        where: list[str] = []
        params: list = []
        if days and _as_int(days, 0) > 0:
            where.append("ts >= ?")
            params.append(int(time.time()) - _as_int(days, 0) * 86400)
        acts = [a.strip() for a in str(action or "").split(",") if a.strip()]
        if acts:
            where.append("action IN (" + ",".join("?" * len(acts)) + ")")
            params.extend(acts)
        if str(actor or "").strip():
            where.append("actor = ?")
            params.append(str(actor).strip())
        if str(source or "").strip():
            where.append("source = ?")
            params.append(str(source).strip())
        if str(request_id or "").strip():          # 2026-10-05：这轮调用写了哪些知识
            where.append("request_id = ?")
            params.append(str(request_id).strip())
        sql = "SELECT COUNT(*) FROM kb_log" + (" WHERE " + " AND ".join(where) if where else "")
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return int(row[0]) if row else 0

    def kb_log_stats(self, since_ts: int = 0) -> dict:
        """今天新增/修改/删除/启停 + **机器人自动学的条数**（actor='bot'）。

        since_ts=0 时按**本地今天 0 点**算（用户在页面上看的就是"今天"）。
        """
        if not since_ts:
            lt = time.localtime()
            since_ts = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)))
        with self._lock:
            rows = self._conn.execute(
                "SELECT action, COUNT(*) FROM kb_log WHERE ts >= ? GROUP BY action",
                (int(since_ts),),
            ).fetchall()
            bot_today = self._conn.execute(
                "SELECT COUNT(*) FROM kb_log WHERE ts >= ? AND actor = 'bot'", (int(since_ts),)
            ).fetchone()
            bot_all = self._conn.execute(
                "SELECT COUNT(*) FROM kb_log WHERE actor = 'bot'"
            ).fetchone()
            total = self._conn.execute("SELECT COUNT(*) FROM kb_log").fetchone()
        by = {str(a): int(n) for a, n in rows}
        return {"since_ts": int(since_ts), "add": by.get("add", 0), "update": by.get("update", 0),
                "delete": by.get("delete", 0), "enable": by.get("enable", 0),
                "disable": by.get("disable", 0),
                "bot": int(bot_today[0] if bot_today else 0),
                "bot_total": int(bot_all[0] if bot_all else 0),
                "total": int(total[0] if total else 0)}

    def kb_clean_query(self, query: str) -> str:
        """知识库检索前把 query 里的**称呼 / 引文标签 / 图片说明**洗掉（= _kb_clean_query）。

        给 brain 用：它要拿**洗过的**串去编码查询向量 —— 不然向量那一路还是会朝
        「小助手」的语义去召回，把"提到过小助手"的条目捞回来（字面那一路 store 内部已洗）。
        """
        return _kb_clean_query(query)

    def kb_search(self, query: str, limit: int = 20, group_id: str = "",
                  enabled_only: bool = True) -> list[dict]:
        """按关键词检索知识库，返回按相关度降序的知识行（形状同 kb_list）。

        和消息检索同一套：retrieve 的 2-gram + score_text 长词加权；打分 = title×3 + tags×2 +
        content×1，只返回 > 0 的（同分按 id 升序）；query 先过 _kb_clean_query 洗掉称呼/引文标签。
        task-155 降噪（停用词/实词约束/长度先验）在 retrieve.kb_literal_scores，开关全关 = 逐字一致。
        """
        limit = _as_int(limit)
        if limit <= 0:
            return []
        terms = _kb_terms(query)
        if not terms:
            return []
        rows = self.kb_list(group_id=group_id, enabled_only=enabled_only)
        if _kb_literal_scores is not None:
            try:
                return [r for _, _, r in _kb_literal_scores(rows, terms, query)[:limit]]
            except Exception as e:  # noqa: BLE001 - 降噪挂了也不能让检索挂
                log.warning("retrieve.kb_literal_scores 失败，退回本地打分：%s", e)
        scored: list = []
        for row in rows:
            s = _kb_score(row, terms)
            if s > 0:
                scored.append((s, row["id"], row))
        scored.sort(key=lambda x: (-x[0], x[1]))
        return [r for _, _, r in scored[:limit]]

    # ---- 知识库向量检索（task-80：752 条向量以前完全没被用上）----
    def emb_top_k(self, kind: str, query_vec: bytes, limit: int = 30,
                  group_id: str | None = None, model: str = "") -> list[dict]:
        """拿一个查询向量跟库里同 kind 的向量比余弦，返回 [{"uid","score"}] 降序。

        · **只做 SQL + 数学**，不 import embed/torch（模型那层在调用方）—— store 保持独立
        · group_id 过滤（消息检索要传）；knowledge 不按群隔离 -> 传 None
        · model 给了就只比这个模型的向量（换模型后**旧向量不会被误用**）
        · uid 是去掉群前缀后的原 uid：message 是消息 uid，knowledge 是 "kb:<id>"
        """
        limit = _as_int(limit)
        if limit <= 0 or not query_vec:
            return []
        try:
            import numpy as np
        except Exception as e:                       # noqa: BLE001
            log.warning("numpy 不可用，向量检索跳过：%s", e)
            return []
        uids, blob = self.emb_get_matrix(kind, group_id=group_id, model=model)
        if not uids or not blob:
            return []
        qv = np.frombuffer(query_vec, dtype="<f4")
        dim = int(qv.shape[0])
        if dim <= 0 or len(blob) % (dim * 4) != 0:
            log.warning("向量维度对不上（query dim=%d，blob %d 字节），本次跳过",
                        dim, len(blob))
            return []
        mat = np.frombuffer(blob, dtype="<f4").reshape(-1, dim)
        n = min(len(uids), int(mat.shape[0]))
        scores = mat[:n] @ qv                        # 两边都归一化过 -> 点积即余弦
        order = list(np.argsort(-scores)[:limit])
        return [{"uid": uids[i], "score": float(scores[i])} for i in order]

    def kb_by_uids(self, uids: list, enabled_only: bool = True) -> list[dict]:
        """按 id 批量取知识条目（保持传入顺序；找不到 / 停用的跳过，形状同 kb_list）。

        向量检索拿回来的是 "kb:<id>"（也接受裸 id），要靠这个把整行捞出来。
        """
        ids: list = []
        for u in (uids or []):
            s = str(u or "").strip()
            if s.startswith("kb:"):
                s = s[3:]
            i = _as_int(s, -1)
            if i >= 0:
                ids.append(i)
        if not ids:
            return []
        got: dict = {}
        with self._lock:
            for i in range(0, len(ids), 800):
                chunk = ids[i:i + 800]
                sql = ("SELECT " + _KB_COLS + " FROM knowledge WHERE id IN ("
                       + ",".join("?" * len(chunk)) + ")")
                if enabled_only:
                    sql += " AND enabled = 1"
                for r in self._conn.execute(sql, chunk):
                    d = _kb_row(r)
                    got[d["id"]] = d
        out: list = []
        seen: set = set()
        for i in ids:
            if i in got and i not in seen:
                seen.add(i)
                out.append(got[i])
        return out

    def kb_search_hybrid(self, query: str, limit: int = 20, group_id: str = "",
                         query_vec: bytes | None = None, enabled_only: bool = True,
                         model: str = "", vector_weight: float = 1.3,
                         literal_weight: float = 1.3) -> list[dict]:

        limit = _as_int(limit)
        if limit <= 0:
            return []
        pool = max(limit, _KB_POOL)

        #    ⚠️ 两条 leg 用**同一个** cleaned（字面 leg 由 kb_search 内部再洗一次，幂等）。
        cleaned = _kb_clean_query(query)
        literal = self.kb_search(cleaned, limit=pool, group_id=group_id,
                                 enabled_only=enabled_only)
        if not query_vec:
            return literal[:limit]                    # 没有向量 -> 纯字面（= 老行为）

        # ---- 锁定"高置信字面命中"，不让它们被语义相似项挤下去 ---- ① 精确匹配：query（或去掉语气词的等价写法）整串出现在 title/content/tags 里
        #    ⚠️ 原串和洗完的串**都试**（洗过的更准，原串保证老行为不丢）
        # ② 命中 >= 2 个不同的 query 词 **且落在 title/tags 上**（= _kb_lock_hit，见那里的说明）
        kb_terms = _kb_terms(cleaned)
        lock_ids = {r["id"] for r in literal
                    if _kb_exact_hit(r, query) or _kb_exact_hit(r, cleaned)
                    or _kb_lock_hit(r, kb_terms)}

        vec_rows: list = []           # 向量那一路（vec_hits 留给 kb_marks.attach）
        vec_hits: list = []
        vec_rows: list = []
        try:
            vec_hits = self.emb_top_k("knowledge", query_vec, limit=pool, model=model)
            hits = vec_hits
            vec_rows = self.kb_by_uids([h["uid"] for h in hits], enabled_only=enabled_only)
            gid = str(group_id or "")
            if gid:                                   # 该群 + 全局（和 kb_list 一个语义）
                vec_rows = [r for r in vec_rows if (r.get("group_id") or "") in ("", gid)]
            else:                                     # 只全局
                vec_rows = [r for r in vec_rows if not (r.get("group_id") or "")]
        except Exception as e:                        # noqa: BLE001 - 向量挂了不能影响检索
            log.warning("知识库向量检索失败（本次退回纯字面）：%s", e)
            vec_rows = []
        if not vec_rows:
            return literal[:limit]

        fused = _rrf_fuse([literal, vec_rows], [float(literal_weight), float(vector_weight)], pool)
        head = [r for r in literal if r["id"] in lock_ids]
        head_ids = {r["id"] for r in head}
        out = head + [r for r in fused if r["id"] not in head_ids]
        if _kb_valid_rows is not None:      # ② 实词约束：零关键词支撑的语义命中不算有效命中
            try:
                out = _kb_valid_rows(out, kb_terms)
            except Exception as e:  # noqa: BLE001
                log.warning("有效命中闸门失败（本次不筛）：%s", e)
        return kb_marks.attach(out[:limit], vec_hits, lock_ids)   # 分数下限的信号（见 kb_marks.py）

    def kb_import_dir(self, path: str, group_id: str = "") -> int:
        """把某个目录下的 .md/.txt 一次性灌进知识库。

        返回写入（新增 + 覆盖）的条数。空目录 / 目录不存在 / retrieve 不可用 -> 返回 0（不抛）。

        - 用 retrieve.parse_markdown 切章节：category = 文件名（如 "群成员"），
          title = 小节路径（如 "成员丙"，层级更深时是 "成员丙 > 外号"），source = "import"
        - 按 (group_id, category, title) upsert —— 可以反复执行（幂等），
          知识库文件改了重跑一次就更新，不会产生重复条目
        - 跳过 README.md；同一个文件里标题重名时自动加 " (2)" 后缀，不互相覆盖
        - group_id="" 表示灌成全局条目（所有群共享）
        """
        if _parse_markdown is None:
            log.warning("parse_markdown 不可用（retrieve 模块缺失），kb_import_dir 跳过")
            return 0
        root = Path(str(path or "")).expanduser()
        if not root.is_dir():
            log.warning("kb_import_dir：目录不存在 %s", root)
            return 0
        n = 0
        used: dict = {}
        for fp in sorted(root.rglob("*")):
            if not fp.is_file() or fp.suffix.lower() not in (".md", ".txt"):
                continue
            if fp.name.lower() == "readme.md":
                continue
            try:
                text = fp.read_text(encoding="utf-8", errors="ignore")
            except OSError as e:
                log.warning("kb_import_dir 读取失败 %s：%s", fp, e)
                continue
            for label, para in _parse_markdown(fp.stem, text):
                cat, title = _split_label(fp.stem, label)
                key = (str(group_id or ""), cat, title)
                k = used.get(key, 0) + 1
                used[key] = k
                if k > 1:
                    title = title + " (" + str(k) + ")"   # 同文件重名小节
                if self.kb_upsert(cat, title, para, group_id=group_id, source="import") > 0:
                    n += 1
        return n

    # ------------------------------------------------------------ 键值
    def kv_list(self, prefix: str = "") -> list:
        """按前缀列 kv（key, value, updated_at）—— task-146 给「滚动摘要」只读页用。

        ⚠️ 只读接口，不提供写。前缀匹配用 LIKE（键是我们自己拼的，没有用户输入拼进 SQL）✓
        """
        with self._lock:
            if prefix:
                rows = self._conn.execute(
                    "SELECT key, value, updated_at FROM kv WHERE key LIKE ? ORDER BY key",
                    (str(prefix) + "%",)).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT key, value, updated_at FROM kv ORDER BY key").fetchall()
        return [{"key": r[0], "value": r[1], "updated_at": int(r[2] or 0)} for r in rows]


    def kv_get(self, key: str, default: str = "") -> str:
        """读一个字符串配置（人设提示词等）。没有这个 key 就返回 default。"""
        k = str(key or "")
        if not k:
            return str(default)
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM kv WHERE key = ?", (k,)
            ).fetchone()
        return row[0] if row is not None else str(default)

    def kv_set(self, key: str, value: str) -> None:
        """写一个字符串配置（有则覆盖，updated_at 自动刷新）。空 key 直接忽略。"""
        k = str(key or "")
        if not k:
            return None
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_at = excluded.updated_at",
                (k, str(value if value is not None else ""), int(time.time())),
            )
            self._conn.commit()
        return None

    # ------------------------------------------------------------ token 用量
    def usage_add(self, model: str, kind: str, prompt_tokens: int,
                  completion_tokens: int, *, total_tokens: int | None = None,
                  group_id: str = "", speaker: str = "", provider: str = "",
                  ok: bool = True, error: str = "",
                  tokens_known: bool = True, request_id: str = "",
                  elapsed_ms: int | None = None) -> int:
        """记一次 LLM 调用的 token 用量，返回新行 id。

        - ts 自动取当前时间（契约里没有 ts 参数，记的就是"现在"）
        - total_tokens = None 时自动 = prompt + completion（上游没给 total 也能记）
        - 负数一律按 0 存（上游给脏数据不许把统计搞乱）
        - provider = **实际回答的那家**（故障转移后可能不是主家 —— 用户要看的就是这个）
        - ok       = True 成功 / False 失败（**失败的调用也要记账**：token 是真花了的，
                     不记的话用户会以为"有输入输出 = 成功"）。老记录默认 True（以前只记成功）
        - error    = 失败原因（空响应的完整诊断放这儿）
        - tokens_known = **这次调用的 token 数知不知道**：
                     True  有 resp，数字是真的
                     False 超时/连不上/400 —— 没有 resp，拿不到 usage。请求确实发出去了、
                           **钱可能花了**，所以**不能记成"0 = 免费"**，要让网页显示「未知」
        - request_id = **这一轮的用户请求 id**（2026-10-05）：网页用量明细点一行 -> 跳到
                      「那次调用的完整上下文」。老记录是空串 -> 那行不显示跳转按钮（不硬造）
        - elapsed_ms = **这次调用从发出到收完用了多久**（2026-11-30）：失败也算（超时等到死
                      也要看得见）。None/负数按 0 存 = "没记过" -> 页面显示「—」
        - 高频写：同一个连接 + commit，不每次开新连接（性能提示来自 Lead）
        """
        p = max(0, _as_int(prompt_tokens))
        c = max(0, _as_int(completion_tokens))
        t = (p + c) if total_tokens is None else max(0, _as_int(total_tokens))
        e = 0 if elapsed_ms is None else max(0, _as_int(elapsed_ms))
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO usage (ts, model, kind, prompt_tokens, completion_tokens, "
                "total_tokens, group_id, speaker, provider, ok, error, tokens_known, request_id, "
                "elapsed_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (int(time.time()), str(model or ""), str(kind or ""), p, c, t,
                 str(group_id or ""), str(speaker or ""), str(provider or ""),
                 1 if ok else 0, str(error or "")[:500], 1 if tokens_known else 0,
                 str(request_id or ""), e),
            )
            self._conn.commit()
            return int(cur.lastrowid or -1)

    def usage_stats(self, since_ts: int | None = None) -> dict:
        """总用量。since_ts=None 表示全部；否则只统计 ts >= since_ts。

        返回 {"requests", "prompt_tokens", "completion_tokens", "total_tokens"}（全是 int）。
        """
        sql = ("SELECT COUNT(*), COALESCE(SUM(prompt_tokens), 0), "
               "COALESCE(SUM(completion_tokens), 0), COALESCE(SUM(total_tokens), 0) "
               "FROM usage")
        params: list = []
        if since_ts is not None:
            sql += " WHERE ts >= ?"
            params.append(_as_int(since_ts))
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return {
            "requests": int(row[0] or 0),
            "prompt_tokens": int(row[1] or 0),
            "completion_tokens": int(row[2] or 0),
            "total_tokens": int(row[3] or 0),
        }

    def usage_daily(self, days: int = 14) -> list[dict]:
        """按**本地时区自然日**聚合最近 days 天，缺的日期补 0（前端要画趋势图）。

        返回日期升序的列表，最后一项是今天：
            [{"date": "2026-09-19", "requests": .., "prompt_tokens": ..,
              "completion_tokens": .., "total_tokens": ..}, ...]
        days<=0 返回 []；days 上限 3660（防止传个天文数字把内存占满）。
        """
        days = _as_int(days)
        if days <= 0:
            return []
        days = min(days, 3660)
        today = date.today()
        start = today - timedelta(days=days - 1)
        start_ts = int(time.mktime(start.timetuple()))       # 本地 00:00:00
        with self._lock:
            rows = self._conn.execute(
                "SELECT date(ts, 'unixepoch', 'localtime') AS d, COUNT(*), "
                "COALESCE(SUM(prompt_tokens), 0), COALESCE(SUM(completion_tokens), 0), "
                "COALESCE(SUM(total_tokens), 0) FROM usage WHERE ts >= ? "
                "GROUP BY d ORDER BY d ASC",
                (start_ts,),
            ).fetchall()
        got = {r[0]: r for r in rows}
        out: list[dict] = []
        for i in range(days):
            d = (start + timedelta(days=i)).isoformat()
            r = got.get(d)
            out.append({
                "date": d,
                "requests": int(r[1]) if r else 0,
                "prompt_tokens": int(r[2] or 0) if r else 0,
                "completion_tokens": int(r[3] or 0) if r else 0,
                "total_tokens": int(r[4] or 0) if r else 0,
            })
        return out

    def usage_by_kind(self, since_ts: int | None = None) -> list[dict]:
        """按 kind（reply / summarize / extract ...）汇总，total_tokens 降序。

        返回 [{"kind": "reply", "requests": .., "total_tokens": ..}, ...]
        """
        sql = ("SELECT kind, COUNT(*), COALESCE(SUM(total_tokens), 0) FROM usage")
        params: list = []
        if since_ts is not None:
            sql += " WHERE ts >= ?"
            params.append(_as_int(since_ts))
        sql += " GROUP BY kind ORDER BY SUM(total_tokens) DESC, kind ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [{"kind": r[0] or "", "requests": int(r[1] or 0),
                 "total_tokens": int(r[2] or 0)} for r in rows]

    # ---- 用量明细（网页「用量统计」的明细表用，task-67）----
    _USAGE_COLS = ("id, ts, provider, model, kind, prompt_tokens, completion_tokens, "
                   "total_tokens, group_id, speaker, ok, error, tokens_known, request_id, "
                   "elapsed_ms")

    @staticmethod
    def _usage_row(r) -> dict:
        return {"id": int(r[0]), "ts": int(r[1] or 0), "provider": r[2] or "",
                "model": r[3] or "", "kind": r[4] or "", "prompt_tokens": int(r[5] or 0),
                "completion_tokens": int(r[6] or 0), "total_tokens": int(r[7] or 0),
                "group_id": r[8] or "", "speaker": r[9] or "",
                "ok": bool(r[10]), "error": r[11] or "",
                "tokens_known": bool(r[12]),
                "request_id": (r[13] or "") if len(r) > 13 else "",   # 2026-10-05：跳上下文用
                # 2026-11-30：这次调用用了多久（毫秒）。0 = 老记录没记过 -> 页面显示「—」
                "elapsed_ms": int(r[14] or 0) if len(r) > 14 else 0}

    def _usage_where(self, provider="", model="", kind="", group_id=None, ok=None):
        """明细/计数的公共筛选条件（精确匹配）。

        ok: None 不筛 / True 只看成功 / False 只看失败。
        """
        where, params = [], []
        if ok is not None:
            where.append("ok = ?")
            params.append(1 if ok else 0)
        if provider:
            where.append("provider = ?")
            params.append(str(provider))
        if model:
            where.append("model = ?")
            params.append(str(model))
        if kind:
            where.append("kind = ?")
            params.append(str(kind))
        if group_id is not None:
            where.append("group_id = ?")
            params.append(str(group_id))
        return (" WHERE " + " AND ".join(where) if where else ""), params

    def usage_recent(self, limit: int = 50, offset: int = 0, *, provider: str = "",
                     model: str = "", kind: str = "", group_id: str | None = None,
                     ok: bool | None = None) -> list[dict]:
        """用量**明细**（时间倒序，最新的在前），给网页的明细表用。

        返回 [{"id","ts","provider","model","kind","prompt_tokens","completion_tokens",
               "total_tokens","group_id","speaker","ok","error"}]
        · provider 是**实际回答的那家**；老记录（迁移前）是空串 -> 页面显示「—」
        · **ok** = True 成功 / False 失败（**失败的调用也记账**，老记录默认 True）；
          **error** = 失败原因，空响应会把完整诊断（finish_reason / 出多少 token /
          reasoning 多少字）写在这里 —— 用户要拿它查"为什么空"
        · **tokens_known** = False 表示"这次花了多少 token **不知道**"（超时/连不上/400 没有
          resp）—— 网页该显示「未知」而不是 0（记 0 会被理解成"免费"）
        · provider / model / kind 精确筛选，group_id 传了就按群过滤；ok=None 不筛
        · limit/offset 分页 —— 记录只会越来越多，前端别一次全渲染
        """
        limit = _as_int(limit)
        if limit <= 0:
            return []
        offset = max(0, _as_int(offset))
        where, params = self._usage_where(provider, model, kind, group_id, ok)
        sql = ("SELECT " + self._USAGE_COLS + " FROM usage" + where
               + " ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?")
        with self._lock:
            rows = self._conn.execute(sql, params + [limit, offset]).fetchall()
        return [self._usage_row(r) for r in rows]

    def usage_count(self, *, provider: str = "", model: str = "", kind: str = "",
                    group_id: str | None = None, ok: bool | None = None) -> int:
        """明细条数（分页要用）。筛选参数和 usage_recent 一致（含 ok）。"""
        where, params = self._usage_where(provider, model, kind, group_id, ok)
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM usage" + where,
                                          params).fetchone()[0])

    def usage_facets(self) -> dict:
        """明细表两个筛选下拉的候选值：{"providers": [...], "models": [...]}。

        · providers 里把空串归到 "（未记录）"，页面显示「—」
        · 按用量从多到少排，常用的排前面
        """
        with self._lock:
            pr = self._conn.execute(
                "SELECT provider, COUNT(*) c FROM usage GROUP BY provider ORDER BY c DESC, provider"
            ).fetchall()
            md = self._conn.execute(
                "SELECT model, COUNT(*) c FROM usage GROUP BY model ORDER BY c DESC, model"
            ).fetchall()
        return {"providers": [(r[0] or "（未记录）") for r in pr],
                "models": [r[0] or "" for r in md]}

    def _usage_by(self, field: str, since_ts=None) -> list[dict]:
        """按 field（provider / model）汇总，**成功失败分开算**。

        task-70：失败调用的花费也要看得见 —— 所以除了总数，还给 ok_requests / fail_requests
        和失败消耗的 token（fail_total_tokens）。
        """
        sql = ("SELECT %s, COUNT(*), COALESCE(SUM(prompt_tokens),0), "
               "COALESCE(SUM(completion_tokens),0), COALESCE(SUM(total_tokens),0), "
               "COALESCE(SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END),0), "
               "COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END),0), "
               "COALESCE(SUM(CASE WHEN ok = 0 THEN total_tokens ELSE 0 END),0), "
               "COALESCE(SUM(CASE WHEN tokens_known = 0 THEN 1 ELSE 0 END),0) "
               "FROM usage" % field)
        params: list = []
        if since_ts is not None:
            sql += " WHERE ts >= ?"
            params.append(_as_int(since_ts))
        sql += " GROUP BY %s ORDER BY SUM(total_tokens) DESC, %s ASC" % (field, field)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [{field: r[0] or "", "requests": int(r[1] or 0),
                 "prompt_tokens": int(r[2] or 0), "completion_tokens": int(r[3] or 0),
                 "total_tokens": int(r[4] or 0),
                 "ok_requests": int(r[5] or 0), "fail_requests": int(r[6] or 0),
                 "fail_total_tokens": int(r[7] or 0),
                 "unknown_requests": int(r[8] or 0)} for r in rows]

    def usage_by_provider(self, since_ts: int | None = None) -> list[dict]:
        """按**厂家**汇总（用户要的「按厂家拆分」）。老记录归到空串（页面显示「—」）。

        返回 [{"provider","requests","prompt_tokens","completion_tokens","total_tokens",
               "ok_requests","fail_requests","fail_total_tokens"}]
        —— **失败也算进来**（task-70：失败的花费不能看不见）。
        ⚠️ 刻意**不做成本估算** —— 各家单价不一样，我们没有这个数据，算出来就是编。
        """
        return self._usage_by("provider", since_ts)

    def usage_by_model(self, since_ts: int | None = None) -> list[dict]:
        """按**模型**汇总，字段同 usage_by_provider。"""
        return self._usage_by("model", since_ts)

    def usage_stats_split(self, since_ts: int | None = None) -> dict:
        """**成功 / 失败分开**的用量汇总（用户要「失败的花费也看得见」）。

        返回 {"all": {...}, "ok": {...}, "fail": {...}}，
        每个都是和 usage_stats 一样的 4 个键（requests / prompt_tokens /
        completion_tokens / total_tokens）**再加一个 unknown_requests**：
        那 N 次调用**花了多少 token 我们不知道**（超时/连不上/400 没有 resp），
        所以 token 总和只是"已知部分"，网页要单独提示，不能当成完整账。

        ⚠️ 没有动 usage_stats 的返回形状（那是冻结契约，网页和测试都锁着）——
           要看"失败花了多少"就用这个方法。
        """
        def _one(cond: str, params: list) -> dict:
            sql = ("SELECT COUNT(*), COALESCE(SUM(prompt_tokens),0), "
                   "COALESCE(SUM(completion_tokens),0), COALESCE(SUM(total_tokens),0), "
                   "COALESCE(SUM(CASE WHEN tokens_known = 0 THEN 1 ELSE 0 END),0) "
                   "FROM usage")
            where = []
            p = list(params)
            if cond:
                where.append(cond)
            if since_ts is not None:
                where.append("ts >= ?")
                p.append(_as_int(since_ts))
            if where:
                sql += " WHERE " + " AND ".join(where)
            with self._lock:
                row = self._conn.execute(sql, p).fetchone()
            return {"requests": int(row[0] or 0), "prompt_tokens": int(row[1] or 0),
                    "completion_tokens": int(row[2] or 0), "total_tokens": int(row[3] or 0),
                    # ⚠️ 这里面有 unknown_requests 次的花费**我们不知道**（没 resp）——
                    #    所以 token 总和是"已知的那部分"，页面要单独提示，别当成完整账。
                    "unknown_requests": int(row[4] or 0)}

        return {"all": _one("", []), "ok": _one("ok = 1", []), "fail": _one("ok = 0", [])}

    # ------------------------------------------------------ 仪表盘总览聚合（2026-12-07）
    # 首页一条 /api/dash/overview 要攒 8 份数（契约：.scratch/dash-overview-contract.md）。
    # 这些方法**只做 SQL 聚合**，router 只负责装配 —— SQL 不许搬到 admin/routers/dash.py 里。
    # · 一律单条 GROUP BY / 单次扫描，**不在循环里发查询**（usage 2 万行全表扫是毫秒级）；
    # · 读不到就给 None（首页显示「—」），**不许给 0** —— 项目铁律：读不到 ≠ 0。
    # -------------------------------------------------------------------------------

    #: 回复耗时的 4 个固定分桶边界（左闭右开，单位毫秒）+ 页面文案；第 5 桶是 >90 秒。
    LATENCY_BUCKETS = ((20000, "lt20", "<20 秒"),
                       (40000, "20_40", "20–40 秒"),
                       (60000, "40_60", "40–60 秒"),
                       (90000, "60_90", "60–90 秒"))

    @staticmethod
    def _pct_units(values) -> list:
        """一组计数 -> **合计正好 100.0** 的占比（保留 1 位小数）。

        为什么不用「各自 round」：5 个桶各自四舍五入后合计可能是 99.9 / 100.1，
        首页的占比条加起来不是 100%，用户一眼就看得出对不上。这里先把 1000 个 0.1% 单位
        按四舍五入分下去，再把漂移补给**最大的那项**，合计恒为 100.0。
        分母为 0（这批数据一次都没有）-> 全 None：占比不是 0，是算不出来。
        """
        total = sum(int(v or 0) for v in values)
        if total <= 0:
            return [None] * len(values)
        units = [int(round(int(v or 0) * 1000.0 / total)) for v in values]
        drift = 1000 - sum(units)
        if drift:
            units[max(range(len(values)), key=lambda i: int(values[i] or 0))] += drift
        return [round(u / 10.0, 1) for u in units]

    def usage_latency(self, since_ts: int | None = None, kind: str = "reply",
                      slowest: int = 3) -> dict:

        since = 0 if since_ts is None else _as_int(since_ts)
        cond = "ts >= ? AND kind = ? AND ok = 1 AND elapsed_ms > 0"
        params = [since, str(kind or "reply")]
        n_want = max(0, _as_int(slowest, 3))
        with self._lock:
            vals = sorted(int(r[0] or 0) for r in self._conn.execute(
                "SELECT elapsed_ms FROM usage WHERE " + cond, params).fetchall())
            slow_rows = self._conn.execute(
                "SELECT ts, elapsed_ms, model, request_id, speaker, group_id FROM usage "
                "WHERE " + cond + " ORDER BY elapsed_ms DESC, ts DESC LIMIT ?",
                params + [n_want]).fetchall() if n_want else []
        n = len(vals)
        counts = [0, 0, 0, 0, 0]
        for v in vals:
            if v < 20000:
                counts[0] += 1
            elif v < 40000:
                counts[1] += 1
            elif v < 60000:
                counts[2] += 1
            elif v < 90000:
                counts[3] += 1
            else:
                counts[4] += 1
        buckets = [{"key": key, "label": label, "n": counts[i], "pct": None}
                   for i, (_edge, key, label) in enumerate(self.LATENCY_BUCKETS)]
        buckets.append({"key": "gt90", "label": ">90 秒", "n": counts[4], "pct": None})
        pcts = self._pct_units(counts)
        for i, b in enumerate(buckets):
            b["pct"] = pcts[i]
        return {
            "n": n,
            "avg_ms": int(round(sum(vals) / n)) if n else None,
            "p50_ms": vals[(n + 1) // 2 - 1] if n else None,          # ceil(0.5n)，1-based 转下标
            "p90_ms": vals[(9 * n + 9) // 10 - 1] if n else None,     # ceil(0.9n)
            "max_ms": vals[-1] if n else None,
            "buckets": buckets,
            "slowest": [{"ts": int(r[0] or 0), "ms": int(r[1] or 0), "model": r[2] or "",
                         "request_id": r[3] or "", "speaker": r[4] or "",
                         "group_id": r[5] or ""} for r in (slow_rows or [])],
        }

    def usage_hourly(self, until_ts: int | None = None, hours: int = 24) -> list[dict]:

        hours = min(max(_as_int(hours, 24), 1), 240)
        until = int(time.time()) if until_ts is None else _as_int(until_ts)
        lt = time.localtime(until)
        # 本地整点：mktime 走本地时区，和 date(ts,'unixepoch','localtime') 同一口径
        end_start = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour,
                                     0, 0, 0, 0, -1)))
        start0 = end_start - (hours - 1) * 3600
        with self._lock:
            rows = self._conn.execute(
                "SELECT ((ts - ?) / 3600) AS k, COUNT(*), "
                "COALESCE(SUM(CASE WHEN kind = 'reply' THEN 1 ELSE 0 END), 0), "
                "COALESCE(SUM(total_tokens), 0) FROM usage "
                "WHERE ts >= ? AND ts < ? GROUP BY k",
                (start0, start0, end_start + 3600),
            ).fetchall()
        got = {int(r[0]): r for r in rows}
        out = []
        for i in range(hours):
            r = got.get(i)
            hour = time.localtime(start0 + i * 3600).tm_hour
            out.append({"hour": int(hour), "hh": "%02d:00" % hour,
                        "calls": int(r[1] or 0) if r else 0,
                        "replies": int(r[2] or 0) if r else 0,
                        "tokens": int(r[3] or 0) if r else 0})
        return out

    def usage_stats_span(self, since_ts: int | None = None,
                         until_ts: int | None = None) -> dict:
        """和 usage_stats **同形状**，但多了 until 上界：[since_ts, until_ts) 左闭右开。

        为什么需要它：首页「同比」要拿**昨天 00:00 ~ 昨天此刻**跟今天同一段时长比 ——
        usage_stats 只有 since 没有 until，两边时长不一样，比出来就没意义。
        返回 {"requests","prompt_tokens","completion_tokens","total_tokens"}（全 int）。
        """
        sql = ("SELECT COUNT(*), COALESCE(SUM(prompt_tokens), 0), "
               "COALESCE(SUM(completion_tokens), 0), COALESCE(SUM(total_tokens), 0) FROM usage")
        where, params = [], []
        if since_ts is not None:
            where.append("ts >= ?")
            params.append(_as_int(since_ts))
        if until_ts is not None:
            where.append("ts < ?")
            params.append(_as_int(until_ts))
        if where:
            sql += " WHERE " + " AND ".join(where)
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return {"requests": int(row[0] or 0),
                "prompt_tokens": int(row[1] or 0),
                "completion_tokens": int(row[2] or 0),
                "total_tokens": int(row[3] or 0)}

    def usage_kind_span(self, since_ts: int | None = None,
                        until_ts: int | None = None) -> list[dict]:
        """按 kind 汇总（[since_ts, until_ts) 左闭右开），**成功 / 失败 / 未知分开算**。

        首页「今天」那块要：各 kind 的调用次数（reply / toolplan / kbplan / summary / digest）、
        kind=reply 的输入/输出 token、整体失败次数与失败花费、以及「花了多少 token 不知道」的次数。
        一次 GROUP BY kind 全拿到，别在 router 里按 kind 反复查（那会变成 5 次往返）。
        返回 [{"kind","requests","prompt_tokens","completion_tokens","total_tokens",
               "ok_requests","fail_requests","fail_total_tokens","unknown_requests"}]，
        按 total_tokens 降序（与 usage_by_kind 的排序一致）。
        """
        sql = ("SELECT kind, COUNT(*), COALESCE(SUM(prompt_tokens), 0), "
               "COALESCE(SUM(completion_tokens), 0), COALESCE(SUM(total_tokens), 0), "
               "COALESCE(SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END), 0), "
               "COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0), "
               "COALESCE(SUM(CASE WHEN ok = 0 THEN total_tokens ELSE 0 END), 0), "
               "COALESCE(SUM(CASE WHEN tokens_known = 0 THEN 1 ELSE 0 END), 0) FROM usage")
        where, params = [], []
        if since_ts is not None:
            where.append("ts >= ?")
            params.append(_as_int(since_ts))
        if until_ts is not None:
            where.append("ts < ?")
            params.append(_as_int(until_ts))
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " GROUP BY kind ORDER BY SUM(total_tokens) DESC, kind ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [{"kind": r[0] or "", "requests": int(r[1] or 0),
                 "prompt_tokens": int(r[2] or 0), "completion_tokens": int(r[3] or 0),
                 "total_tokens": int(r[4] or 0), "ok_requests": int(r[5] or 0),
                 "fail_requests": int(r[6] or 0), "fail_total_tokens": int(r[7] or 0),
                 "unknown_requests": int(r[8] or 0)} for r in rows]

    def usage_daily_cost(self, days: int = 7) -> list[dict]:
        """**本地自然日**聚合最近 days 天（升序，末项=今天；缺的日期补 0），带每次回复成本。

        与 usage_daily 同一口径（date(ts,'unixepoch','localtime')），但多两列：
        reply_calls（kind=reply 的次数）、cost_per_reply（total_tokens / reply_calls）。
        **reply_calls=0 时 cost_per_reply 给 None** —— 那天没回复过，不是「每次回复 0 token」。
        返回 [{"date","requests","total_tokens","reply_calls","cost_per_reply"}]，
        cost_per_reply 保留 1 位小数（整数 token 除以次数，别给一长串浮点数）。
        days<=0 -> []；上限 3660（和 usage_daily 一样防天文数字撑爆内存）。
        """
        days = _as_int(days)
        if days <= 0:
            return []
        days = min(days, 3660)
        today = date.today()
        start = today - timedelta(days=days - 1)
        start_ts = int(time.mktime(start.timetuple()))       # 本地 00:00:00
        with self._lock:
            rows = self._conn.execute(
                "SELECT date(ts, 'unixepoch', 'localtime') AS d, COUNT(*), "
                "COALESCE(SUM(total_tokens), 0), "
                "COALESCE(SUM(CASE WHEN kind = 'reply' THEN 1 ELSE 0 END), 0) "
                "FROM usage WHERE ts >= ? GROUP BY d ORDER BY d ASC",
                (start_ts,),
            ).fetchall()
        got = {r[0]: r for r in rows}
        out = []
        for i in range(days):
            d = (start + timedelta(days=i)).isoformat()
            r = got.get(d)
            reply_calls = int(r[3] or 0) if r else 0
            total_tokens = int(r[2] or 0) if r else 0
            out.append({"date": d,
                        "requests": int(r[1] or 0) if r else 0,
                        "total_tokens": total_tokens,
                        "reply_calls": reply_calls,
                        "cost_per_reply": (round(total_tokens / reply_calls, 1)
                                           if reply_calls else None)})
        return out

    def messages_activity(self, since_ts: int | None = None) -> dict:

        since = 0 if since_ts is None else _as_int(since_ts)
        with self._lock:
            agg = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(is_own), 0), MAX(ts), "
                "MAX(CASE WHEN is_own = 1 THEN ts END) FROM messages WHERE ts >= ?",
                (since,)).fetchone()
            rows = self._conn.execute(
                "SELECT group_id, ts, content, speaker, is_own, messages, own FROM ("
                "SELECT m.group_id AS group_id, m.ts AS ts, m.content AS content, "
                "m.speaker AS speaker, m.is_own AS is_own, "
                "ROW_NUMBER() OVER (PARTITION BY m.group_id "
                "ORDER BY m.ts DESC, m.uid DESC) AS rn, "
                "COUNT(*) OVER (PARTITION BY m.group_id) AS messages, "
                "SUM(m.is_own) OVER (PARTITION BY m.group_id) AS own "
                "FROM messages m WHERE m.ts >= ?) WHERE rn = 1 "
                "ORDER BY messages DESC, group_id ASC",
                (since,)).fetchall()
        groups = [{"group_id": r[0] or "", "messages": int(r[5] or 0),
                   "own": int(r[6] or 0), "last_ts": int(r[1] or 0),
                   "last_text": r[2] or "", "last_speaker": r[3] or "",
                   "last_own": bool(r[4])} for r in rows]
        messages = int(agg[0] or 0)
        own = int(agg[1] or 0)
        return {"last_msg_ts": int(agg[2]) if agg[2] is not None else None,
                "last_own_ts": int(agg[3]) if agg[3] is not None else None,
                "messages": messages, "own": own, "other": messages - own,
                "groups": groups}

    # ---- 对话块（方案 C / task-101）----
    def message_groups(self) -> list[str]:
        """messages 表里出现过的群 id（建块/统计用，按消息量降序）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT group_id, COUNT(*) c FROM messages GROUP BY group_id ORDER BY c DESC"
            ).fetchall()
        return [r[0] or "" for r in rows if r[0]]

    def _blocks_seal_anchor(self, group_id: str) -> int:
        """blocks_seal 缺省 min_ts 时的**自动增量起点** = 该群已有块的 MAX(start_ts)。

        🔴 为什么起点是"最后一块的 start_ts"，不是 MAX(end_ts) - gap（2026-09-30 性能修复）：
          · chunk_dialogue 是**从左到右的贪心**切块 —— 只有从"某一块的第一条消息"开始喂，
            切出来的块边界才和全量重切**逐个一致**（已经写进去的块靠 UNIQUE 忽略掉，不重写）。
            从中间的 ts 开始喂，第一块的 start_ts 会变成"窗口里第一条消息"，
            于是每 120 秒都会 INSERT 出一条内容重叠的新块 —— 块表越滚越脏。
          · 该群**一块都没有**时返回 0 = 照旧全量扫（历史块必须靠这一跑补齐，不能省）。
        返回值同时当"对齐锚点"用：窗口重切出来的第一块 start_ts 应该正好等于它；
        不等 = 窗口前面插进了迟到的老消息，调用方退回全量重切一次（见 blocks_seal）。
        """
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT start_ts FROM dialogue_blocks WHERE group_id = ? "
                    "ORDER BY start_ts DESC LIMIT 1", (str(group_id or ""),)).fetchone()
        except sqlite3.Error as e:
            log.warning("读对话块增量起点失败（退回全量）：%s", e)
            return 0
        first = _as_int(row[0]) if row else 0
        return first if first > 0 else 0

    def blocks_seal(self, group_id: str, *, gap: int = DIALOGUE_GAP,
                    max_n: int = DIALOGUE_MAX_MESSAGES, max_chars: int = DIALOGUE_MAX_CHARS,
                    min_ts: int = 0, now: int | None = None) -> int:

        gid = str(group_id or "")
        if not gid:
            return 0
        t = int(now if now is not None else time.time())
        lo = max(0, _as_int(min_ts))
        anchor = 0
        if lo <= 0:
            anchor = self._blocks_seal_anchor(gid)
            lo = anchor                     # 0 = 第一次（还没有块）-> 全量
        for _attempt in (0, 1):
            with self._lock:
                rows = self._conn.execute(
                    "SELECT ts, speaker, sender, content, is_own, uid FROM messages "
                    "WHERE group_id = ? AND ts >= ? ORDER BY ts ASC, rowid ASC",
                    (gid, lo),
                ).fetchall()
            msgs = [{"ts": _as_int(r[0]), "speaker": r[1] or r[2] or "", "content": r[3] or "",
                     "is_own": bool(r[4]), "uid": r[5] or ""} for r in rows]
            if not msgs:
                return 0
            blocks = chunk_dialogue(msgs, gap=gap, max_n=max_n, max_chars=max_chars)
            if anchor and _as_int(blocks[0][0].get("ts")) != anchor:
                # 窗口第一块的起点≠锚点 = 锚点前面插进了迟到的老消息（乱序入库），
                # 增量重切会和全量重切错位 -> 退回全量重切一次（罕见，273ms）
                log.info("对话块增量起点错位（锚点 %d，窗口首块 %d）-> 退回全量重切",
                         anchor, _as_int(blocks[0][0].get("ts")))
                anchor, lo = 0, 0
                continue
            break
        # 末尾那块还没"结束"（离 now 不够 gap）-> 不封口
        while blocks and (t - _as_int(blocks[-1][-1].get("ts"))) < int(gap):
            blocks.pop()
        if not blocks:
            return 0
        written = 0
        with self._lock:
            for b in blocks:
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO dialogue_blocks "
                    "(group_id, start_ts, end_ts, n_messages, first_uid, last_uid, text, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (gid, _as_int(b[0].get("ts")), _as_int(b[-1].get("ts")), len(b),
                     str(b[0].get("uid") or ""), str(b[-1].get("uid") or ""),
                     dialogue_block_text(b), t),
                )
                written += max(0, int(cur.rowcount or 0))
            self._conn.commit()
        return written

    def blocks_by_uids(self, uids: list) -> list[dict]:
        """按 "blk:<id>"（也接受裸 id）批量取对话块，保持传入顺序、跳过不存在的。

        形状：{"id","group_id","start_ts","end_ts","n_messages","text"}
        """
        ids: list = []
        for u in (uids or []):
            s = str(u or "").strip()
            if s.startswith("blk:"):
                s = s[4:]
            i = _as_int(s, -1)
            if i >= 0:
                ids.append(i)
        if not ids:
            return []
        got: dict = {}
        with self._lock:
            for i in range(0, len(ids), 800):
                part = ids[i:i + 800]
                sql = ("SELECT " + _BLOCK_COLS + " FROM dialogue_blocks WHERE id IN ("
                       + ",".join("?" * len(part)) + ")")
                for r in self._conn.execute(sql, part):
                    d = _block_row(r)
                    got[d["id"]] = d
        out: list = []
        seen: set = set()
        for i in ids:
            if i in got and i not in seen:
                seen.add(i)
                out.append(got[i])
        return out

    def block_count(self, group_id: str = "") -> int:
        """对话块条数（group_id 给了就只看这个群）。"""
        with self._lock:
            if group_id:
                return int(self._conn.execute(
                    "SELECT COUNT(*) FROM dialogue_blocks WHERE group_id = ?",
                    (str(group_id),)).fetchone()[0])
            return int(self._conn.execute("SELECT COUNT(*) FROM dialogue_blocks").fetchone()[0])

    def blocks_recent(self, group_id: str = "", limit: int = 5) -> list[dict]:
        """最近几块（调试/人工看边界用）。"""
        sql = "SELECT " + _BLOCK_COLS + " FROM dialogue_blocks"
        p: list = []
        if group_id:
            sql += " WHERE group_id = ?"
            p.append(str(group_id))
        sql += " ORDER BY start_ts DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(sql, p + [max(1, _as_int(limit))]).fetchall()
        return [_block_row(r) for r in rows]

    # ------------------------------------------------------------ 向量（embeddings）
    def emb_put_many(self, rows: list[dict]) -> int:
        """批量 upsert 向量，返回真正写入的行数。

        rows: [{'uid', 'group_id', 'kind', 'vec', 'dim', 'model'}]
          · kind = 'message' | 'knowledge'
          · vec  = float32 little-endian 字节串（embed.Embedder.encode 的产物）
          · dim  = 缺省时按 len(vec)//4 推算
        跳过脏行（没 uid / 没 kind / vec 不是 bytes / vec 为空），不让脏数据进库。
        同一 (uid, kind) 直接覆盖（换模型重编码时就是靠这个）。
        """
        if not rows:
            return 0
        now = int(time.time())
        params: list = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            vec = r.get("vec")
            uid = str(r.get("uid") or "").strip()
            kind = str(r.get("kind") or "").strip()
            if not uid or not kind or not isinstance(vec, (bytes, bytearray)) or not vec:
                continue
            dim = _as_int(r.get("dim")) or (len(vec) // 4)
            gid = str(r.get("group_id") or "")
            params.append((_emb_store_uid(kind, gid, uid), gid, kind, bytes(vec),
                           int(dim), str(r.get("model") or ""), now))
        if not params:
            return 0
        with self._lock:
            before = self._conn.total_changes
            with self._conn:
                self._conn.executemany(
                    "INSERT INTO embeddings (uid, group_id, kind, vec, dim, model, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(uid, kind) DO UPDATE SET group_id = excluded.group_id, "
                    "vec = excluded.vec, dim = excluded.dim, model = excluded.model, "
                    "updated_at = excluded.updated_at",
                    params,
                )
            changed = self._conn.total_changes - before
        # 🔴 写进新向量 -> 相关缓存必须失效（**放在锁外**：只动内存里的字典）。
        #    按每条 (kind, group_id, model) 丢：同 kind 别的群 / 别的模型保留。
        #    一条也没写进去（changed == 0，loop_index 追平时的常态）就不动缓存 ——
        #    否则每 120 秒白丢一次 123MB 的矩阵。
        if changed:
            # 🔴 失效范围：**按 (kind, 群) 丢，不按 model 收窄**。
            #    主键是 (uid, kind)、**不含 model**，所以同一行重新编码可以换 model ——
            #    旧 model 那个键里还留着它，只丢"新 model"那个键会让旧键读到已经改过的
            #    矩阵（emb_get_matrix 的注释专门警告过"换模型后别读到旧模型的向量"）。
            #    knowledge 的 uid 是 "kb:<id>"、不带群前缀（见 _emb_store_uid），换个
            #    group_id 也是同一个主键 —— 那一类干脆整类丢（才 1.7MB，保守得起）。
            kinds: set = set()
            gids: dict = {}
            for r in rows:
                if not isinstance(r, dict):
                    continue
                k = str(r.get("kind") or "").strip()
                if not k or not str(r.get("uid") or "").strip():
                    continue                 # 脏行没写进库，不用动缓存
                if k in _EMB_GID_IN_UID:
                    gids.setdefault(k, set()).add(str(r.get("group_id") or ""))
                else:
                    kinds.add(k)
            for k in kinds:
                self._emb_cache_invalidate(kind=k)
            for k, gs in gids.items():
                for g in gs:
                    self._emb_cache_invalidate(kind=k, group_id=g)
        return changed

    # ------------------------------------------------------------ 向量矩阵缓存
    # 🔴 为什么有这一块（2026-09-27 性能修复，审计 data/tmp/audit/perf.md 严重 1 / 2）：
    #    emb_get_matrix('message') 一条 SQL 读走 63k 行 × 2048B ≈ 123MB，

    #    所以别拿裸进程基准判断）；而矩阵进内存之后**整个向量检索只要 2.6~2.9 ms**，
    #    也就是说 ~94% 的时间在读盘、真正的检索计算只占 0.4%。
    #    这条路径又是每条回复的必经步骤（retrieve.build_context:755 -> bot.py 的
    #    to_thread），所以那 2.7 秒等于每条回复的固定开销，且随库线性增长。
    #
    # 键 = (kind, group_id, model)，与 emb_get_matrix 的三个入参一一对应。
    #   ⚠️ group_id=None（所有群）与 group_id=""（群 id 就是空串）是**两种语义**，
    #      归一化时不要把两者并成一个键。
    #
    # 失效策略（**宁可多读一次盘，也绝不返回旧矩阵**）：
    #   ① 自己这条连接写 / 删向量时**主动**丢对应子集 —— emb_put_many / emb_clear /
    #      kb_upsert / kb_update / kb_delete 里的级联删（见 _emb_cache_invalidate）；
    #   ② 每次读之前比一次 PRAGMA data_version：**别的连接**改过库它就会变
    #      （别的进程跑 build_index.py / import_history.py 属于这种）-> 整个缓存作废；
    #   ③ 构造前后各读一次 data_version，期间库被改过就不缓存这份（见 emb_get_matrix）；
    #   ④ 任何一次失效都让"代际" +1，作废**正在构造**的那一份（并发下不会挂上旧快照）；
    #   ⑤ close() 顺手清掉，别让 123MB 挂在对象上。
    _EMB_CACHE_MAX_ENTRIES = 6                     # 键数上界（正常只有 2~4 个）
    _EMB_CACHE_MAX_BYTES = 1024 * 1024 * 1024      # 常驻上限 1GB：有界，不随调用次数增长
    _EMB_ANY = object()                            # 失效范围的通配符

    @staticmethod
    def _emb_key(kind, group_id, model) -> tuple:
        """emb_get_matrix 的三个入参 -> 缓存键（group_id=None 原样保留）。"""
        return (str(kind or ""), None if group_id is None else str(group_id),
                str(model or ""))

    def _emb_epoch_get(self, key: tuple) -> int:
        """这个键的失效次数（构造前取一次，构造完比对 —— 见 _emb_cache_invalidate）。

        ⚠️ 必须是**按键**的，不能用一个全局计数器：知识库每 2 分钟就新增向量，
        全局计数器会让主群那条 123MB 的 message 矩阵跟着一起失效（白重读 2.7 秒）。
        """
        with self._emb_cache_lock:
            return self._emb_epoch.get(key, 0)

    def _emb_data_version(self) -> int:

        try:
            with self._lock:
                if self._conn is None:
                    return -1
                row = self._conn.execute("PRAGMA data_version").fetchone()
            return int(row[0]) if row else -1
        except (sqlite3.Error, TypeError, ValueError):
            return -1

    def _emb_reader(self):

        if self.db_path == ":memory:":
            return None          # 内存库：另一个连接看到的是**另一个库**，必须用主连接
        conn = self._emb_reader_conn
        if conn is not None:
            return conn
        with self._emb_reader_lock:
            if self._emb_reader_conn is not None:
                return self._emb_reader_conn
            if self._conn is None:
                return None
            try:
                conn = sqlite3.connect(self.db_path, timeout=10.0,
                                       check_same_thread=False)
                conn.execute("PRAGMA busy_timeout=10000")
                conn.execute("PRAGMA query_only=1")
                self._emb_reader_conn = conn
            except sqlite3.Error as e:
                log.warning("向量只读连接打不开，退回主连接（会占用全局锁）：%s", e)
                return None
        return self._emb_reader_conn

    def _emb_reader_close(self) -> None:
        conn = self._emb_reader_conn
        self._emb_reader_conn = None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _emb_fetch_all(self, sql: str, params: list) -> list:
        """跑一条**大**查询：优先走独立只读连接（不占全局锁），拿不到才退回主连接。"""
        conn = self._emb_reader()
        if conn is not None:
            try:
                return conn.execute(sql, params).fetchall()
            except sqlite3.Error as e:
                log.warning("向量只读连接读取失败，关掉它退回主连接：%s", e)
                self._emb_reader_close()
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def _emb_cache_forget(self, key: tuple) -> None:
        """（调用方持 _emb_cache_lock）丢掉一个键，并维护字节数。"""
        ent = self._emb_cache.pop(key, None)
        if ent is not None:
            self._emb_cache_bytes -= len(ent[1][1])

    def _emb_cache_get(self, key: tuple, version: int):
        """命中返回 (uids, blob)，否则 None。data_version 对不上就当没有（顺手丢掉）。"""
        with self._emb_cache_lock:
            ent = self._emb_cache.get(key)
            if ent is None:
                return None
            if ent[0] != version:
                self._emb_cache_forget(key)
                return None
            self._emb_cache.move_to_end(key)
            return ent[1]

    def _emb_cache_put(self, key: tuple, version: int, epoch: int, value) -> None:
        uids, blob = value
        if not uids or not blob:
            return          # 空结果不缓存：本来就便宜，也省得"失效一旦漏网就永远空"
        with self._emb_cache_lock:
            if epoch != self._emb_epoch.get(key, 0):
                return      # 构造期间有人写过这个键的向量 -> 这份可能是旧的，不缓存
            self._emb_cache_forget(key)
            self._emb_cache[key] = (version, value)
            self._emb_cache_bytes += len(blob)
            while (len(self._emb_cache) > self._EMB_CACHE_MAX_ENTRIES
                   or self._emb_cache_bytes > self._EMB_CACHE_MAX_BYTES):
                if len(self._emb_cache) <= 1:
                    break   # 单条就超上限也留着：总比每次都重读 123MB 强
                k0, v0 = self._emb_cache.popitem(last=False)
                self._emb_cache_bytes -= len(v0[1][1])
                log.info("向量矩阵缓存淘汰（上限 %d 条 / %d MB）：%s",
                         self._EMB_CACHE_MAX_ENTRIES,
                         self._EMB_CACHE_MAX_BYTES // 1024 // 1024, k0)

    @classmethod
    def _emb_cache_may_hold(cls, key: tuple, kind, group_id, model) -> bool:
        """这个缓存条目**有没有可能包含** (kind, group_id, model) 描述的那些行。

        判据刻意保守（拿不准就算"可能"，宁可多丢）：
          · kind 不同 -> 一定不含 -> 留
          · key 的群是 None（"所有群"）或与目标同群 -> 可能含 -> 丢；别的群 -> 留
          · key 的 model 是 ""（"不挑模型"）或与目标同 model -> 丢；别的模型 -> 留
        """
        k, g, m = key
        if kind is not cls._EMB_ANY and k != kind:
            return False
        if group_id is not cls._EMB_ANY and g is not None and g != group_id:
            return False
        if model is not cls._EMB_ANY and m and m != model:
            return False
        return True

    def _emb_cache_invalidate(self, kind=_EMB_ANY, group_id=_EMB_ANY,
                              model=_EMB_ANY) -> int:
        """丢掉**可能受影响**的缓存条目，返回丢掉几条。参数 _EMB_ANY = 不限。

        写 / 删向量之后必须调（见各调用点）。除了丢掉受影响的条目，还要给它们记账
        （epoch +1）：某个线程此刻可能正拿着**旧快照**在构造同一个键，它构造完一看
        epoch 变了就不会把那份挂进缓存 —— 否则"旧矩阵"会以这种方式悄悄留在缓存里。
        ⚠️ 记账只针对**受影响的键**（kind 不同的、别的群的、别的模型的不算）。
        """
        with self._emb_cache_lock:
            dead = [k for k in self._emb_cache
                    if self._emb_cache_may_hold(k, kind, group_id, model)]
            for k in dead:
                self._emb_cache_forget(k)
            live = set(self._emb_cache) | set(self._emb_building)
            for k in [k for k in self._emb_epoch if k not in live]:
                self._emb_epoch.pop(k, None)   # 都不在缓存/构造中了，别把账本攒大
            for k in live:
                if self._emb_cache_may_hold(k, kind, group_id, model):
                    self._emb_epoch[k] = self._emb_epoch.get(k, 0) + 1
            return len(dead)

    def _emb_claim(self, key: tuple) -> bool:
        """抢"这个键由我来构造"。抢到 True（构造完必须 _emb_release）。"""
        with self._emb_cache_lock:
            if key in self._emb_building:
                return False
            self._emb_building[key] = threading.Event()
            return True

    def _emb_release(self, key: tuple) -> None:
        with self._emb_cache_lock:
            ev = self._emb_building.pop(key, None)
        if ev is not None:
            ev.set()

    def _emb_wait(self, key: tuple) -> None:
        """有别的线程正在构造同一个键 -> 等它（别各读一遍 123MB）。"""
        with self._emb_cache_lock:
            ev = self._emb_building.get(key)
        if ev is not None:
            ev.wait(timeout=60.0)

    def emb_get_matrix(self, kind: str, group_id: str | None = None,
                       model: str = "") -> tuple[list[str], bytes]:
        """一次把所有向量读成连续字节，返回 (uids, blob)。

        调用方：np.frombuffer(blob, dtype='<f4').reshape(len(uids), dim)

        · **group_id 传了才按群过滤**（向量检索必须传 —— 隔离是硬要求）；
          传 None = 所有群（只有"看总量"这种场景才该这么用，会打 warning）
        · model 为空 = 不挑模型；换模型后建议传 model，避免读到旧模型的向量
        · 返回的 uid 已去掉群前缀（调用方拿到的是消息自己的 uid）
        · 万一库里混着不同维度的向量（换模型没清干净），只保留占比最高的那种并告警，
          否则 reshape 会炸
        · 一次性读全部：35000 行逐行查会慢到不能用，所以这里一条 SQL 全读

        ⭐ 2026-09-27：结果按 (kind, group_id, model) 缓存（见上面的说明块）。
        命中时**返回同一份 (uids, blob)**（不再 b"".join 一次 123MB）——
        调用方只读，不要就地改这两个对象。
        失配时最多等 60 秒让第一个线程把矩阵读出来，绝不各读一遍 123MB。
        """
        key = self._emb_key(kind, group_id, model)
        for _ in range(3):
            ver = self._emb_data_version()
            hit = self._emb_cache_get(key, ver)
            if hit is not None:
                return hit
            epoch = self._emb_epoch_get(key)
            if self._emb_claim(key):
                try:
                    value = self._emb_read_matrix(kind, group_id, model)
                finally:
                    self._emb_release(key)
                # 构造前后 data_version 一致才缓存：期间**别的连接**写过库就先不挂，
                # 下次重读（宁可多读一次盘，也不能把可能过期的矩阵留在缓存里）
                if self._emb_data_version() == ver:
                    self._emb_cache_put(key, ver, epoch, value)
                return value
            self._emb_wait(key)
        # 兜底：等了两轮还没人缓存（空矩阵 / 期间库一直被人改）-> 自己读一次，不缓存
        return self._emb_read_matrix(kind, group_id, model)

    def _emb_read_matrix(self, kind: str, group_id: str | None,
                         model: str) -> tuple[list[str], bytes]:
        """真正去库里把矩阵读出来（缓存逻辑不在这里，见 emb_get_matrix）。"""
        k = str(kind or "")
        sql = "SELECT uid, vec, dim FROM embeddings WHERE kind = ?"
        params: list = [k]
        if group_id is not None:
            sql += " AND group_id = ?"
            params.append(str(group_id))
        if model:
            sql += " AND model = ?"
            params.append(str(model))
        sql += " ORDER BY uid"
        rows = self._emb_fetch_all(sql, params)     # 独立只读连接：不占全局锁
        if not rows:
            return [], b""
        # ⚠️ 只有 message 才按群隔离；knowledge 的 uid 是 "kb:<id>"，本来就没有群前缀
        #    （以前这里对 knowledge 也会误报"读到了 N 个群"—— task-80 修的）
        if group_id is None and k not in ("knowledge", "block"):
            n_groups = len({r[0].split(_EMB_SEP, 1)[0] for r in rows})
            if n_groups > 1:
                log.warning("emb_get_matrix：group_id=None 但读到了 %d 个群的向量，"
                            "向量检索请务必传 group_id（隔离要求）", n_groups)
        dims: dict = {}
        for r in rows:
            dims[r[2]] = dims.get(r[2], 0) + 1
        if len(dims) > 1:
            keep = max(dims.items(), key=lambda kv: kv[1])[0]
            log.warning("emb_get_matrix：库里混着多种维度 %s，本次只用 dim=%s 的 %d 条"
                        "（换模型后请重建索引）", dims, keep, dims[keep])
            rows = [r for r in rows if r[2] == keep]
        uids = [_emb_plain_uid(r[0]) for r in rows]
        blob = b"".join(r[1] for r in rows)
        return uids, blob

    def emb_missing(self, kind: str, uids: list, model: str,
                    group_id: str | None = None) -> list[str]:
        """哪些 uid 还没有向量（增量编码用）。返回缺失的那些，保持输入顺序。

        · model 给了 = 只认这个模型的向量（换模型即视为全缺失，触发重建）
        · model 为空 = 任何模型的向量都算"已有"
        · ⚠️ message 必须传 group_id（表里存的是"群ID|消息uid"）。不传只会
          把已有向量也当成缺失 —— 多编码一遍，不会写错数据。knowledge 不用传。
        """
        want = [str(u) for u in (uids or []) if u]
        if not want:
            return []
        k = str(kind or "")
        keys = [_emb_store_uid(k, group_id or "", u) for u in want]
        found: set = set()
        with self._lock:
            for i in range(0, len(keys), 800):
                chunk = keys[i:i + 800]
                q = "SELECT uid FROM embeddings WHERE kind = ?"
                p: list = [k]
                if model:
                    q += " AND model = ?"
                    p.append(str(model))
                q += " AND uid IN (" + ",".join("?" * len(chunk)) + ")"
                p.extend(chunk)
                found.update(row[0] for row in self._conn.execute(q, p))
        return [u for u, key in zip(want, keys) if key not in found]

    def emb_count(self, kind: str = "", model: str = "") -> int:
        """向量条数（可按 kind / model 过滤）。"""
        sql = "SELECT COUNT(*) FROM embeddings WHERE 1 = 1"
        params: list = []
        if kind:
            sql += " AND kind = ?"
            params.append(str(kind))
        if model:
            sql += " AND model = ?"
            params.append(str(model))
        with self._lock:
            return int(self._conn.execute(sql, params).fetchone()[0])

    def emb_clear(self, kind: str = "", model: str = "", group_id: str = "") -> int:
        """删向量，返回删掉的条数。

        不传参数 = 全清；给了 kind/model/group_id 就只删匹配的那些
        （--rebuild 只重建一个群时传 group_id，别把别的群的向量也清了）。
        """
        sql = "DELETE FROM embeddings WHERE 1 = 1"
        params: list = []
        if kind:
            sql += " AND kind = ?"
            params.append(str(kind))
        if model:
            sql += " AND model = ?"
            params.append(str(model))
        if group_id:
            sql += " AND group_id = ?"
            params.append(str(group_id))
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            n = int(cur.rowcount or 0)
        # 🔴 删了向量 -> 缓存必须跟着失效。按**删除范围**丢：没给过滤条件 = 全清；
        #    给了 kind/group_id/model 就只丢可能含这些行的键（别的群/别的模型保留）。
        if n:
            self._emb_cache_invalidate(
                str(kind) if kind else self._EMB_ANY,
                str(group_id) if group_id else self._EMB_ANY,
                str(model) if model else self._EMB_ANY,
            )
        return n

    def messages_by_uids(self, group_id: str, uids: list) -> list[dict]:
        """按 uid 批量取消息（保持传入顺序，找不到的直接跳过）。

        向量检索拿回来的是 uid + 相似度，要靠这个把正文捞出来拼进上下文。
        """
        want = [str(u) for u in (uids or []) if u]
        if not group_id or not want:
            return []
        got: dict = {}
        with self._lock:
            for i in range(0, len(want), 800):
                chunk = want[i:i + 800]
                rows = self._conn.execute(
                    "SELECT uid, ts, sender, speaker, content, is_own FROM messages "
                    "WHERE group_id = ? AND uid IN (" + ",".join("?" * len(chunk)) + ")",
                    [str(group_id)] + chunk,
                ).fetchall()
                for r in rows:
                    d = _row_to_dict(r)
                    got[d["uid"]] = d
        return [got[u] for u in want if u in got]

    def _index_fingerprint(self, kind: str, group_id: str = "") -> tuple | None:
        """给 index_candidates 用的"库里有没有可能冒出候选"的指纹（微秒~几毫秒）。

        取不到（库关了 / 读失败）返回 None = **不做短路**，照常全量算 —— 指纹只是优化。
        ⚠️ 指纹必须"宁可多算"：任何一处变化都要让它变，否则会把"没有候选"这个结论缓存过头。
           所以它同时盖住三件事：内容表有没有新增/删除、**向量表条数有没有变**（删向量也要
           重新扫，见 _idx_none 的说明）、以及 PRAGMA data_version（别的连接/进程改过库）。
        """
        try:
            if kind == "knowledge":
                # 885 条，怎么查都快
                n, mx = self._emb_fetch_all(
                    "SELECT COUNT(*), IFNULL(MAX(updated_at), 0) FROM knowledge "
                    "WHERE enabled = 1", [])[0]
                e = self._emb_fetch_all(
                    "SELECT COUNT(*) FROM embeddings WHERE kind = 'knowledge'", [])[0][0]
                # 改正文会作废旧向量（kb_upsert/kb_update 里那条 DELETE）-> updated_at 变；
                # 删条目/停用 -> COUNT 变；外部（含测试手写 SQL）删向量 -> e 变
                return ("k", int(n), int(mx), int(e))
            if kind == "block":
                n, mx = self._emb_fetch_all(
                    "SELECT COUNT(*), IFNULL(MAX(id), 0) FROM dialogue_blocks", [])[0]
                e = self._emb_fetch_all(
                    "SELECT COUNT(*) FROM embeddings WHERE kind = 'block'", [])[0][0]
                return ("b", int(n), int(mx), int(e))
            # message：
            #   · 全表 MAX(rowid) 是 O(1)：任何群新增一条消息它就会变（宁可让别的群多算一次）


            rid = self._emb_fetch_all("SELECT IFNULL(MAX(rowid), 0) FROM messages", [])[0][0]
            if group_id:
                ts = self._emb_fetch_all(
                    "SELECT IFNULL(MAX(ts), 0) FROM messages WHERE group_id = ?",
                    [group_id])[0][0]
                e = self._emb_fetch_all(
                    "SELECT COUNT(*) FROM embeddings WHERE kind = 'message' AND group_id = ?",
                    [group_id])[0][0]
            else:
                ts = self._emb_fetch_all(
                    "SELECT IFNULL(MAX(ts), 0) FROM messages", [])[0][0]
                e = self._emb_fetch_all(
                    "SELECT COUNT(*) FROM embeddings WHERE kind = 'message'", [])[0][0]
            return ("m", int(rid), int(ts), int(e), self._emb_data_version())
        except Exception as e:  # noqa: BLE001 - 只是优化，坏了就退回全量算
            log.debug("索引指纹读取失败（退回全量扫）：%s", e)
            return None

    def index_candidates(self, kind: str = "message", group_id: str | None = None,
                         model: str = "", limit: int = 0) -> list[dict]:

        k = str(kind or "message")
        limit = _as_int(limit)
        gsel = str(group_id) if group_id else ""     # ""/None 都是"不按群过滤"（与旧行为一致）
        ckey = (k, gsel, str(model or ""))
        fp = self._index_fingerprint(k, gsel)
        if fp is not None:                           # 常态：上次也是空的，这 120 秒又没人说话
            with self._idx_lock:
                if self._idx_none.get(ckey) == fp:
                    return []

        out: list[dict] = []
        # ⚠️ 消息这一路**不读这份集合**（差集交给 SQL 的 NOT EXISTS，见下面 else 分支）：

        #    而一条 NOT EXISTS 让 SQLite 直接用主键索引 (uid, kind) 探一遍只要 210ms，

        existing: set = set()
        if k != "message":
            esql = "SELECT uid FROM embeddings WHERE kind = ?"
            eparams: list = [k]
            if model:
                esql += " AND model = ?"
                eparams.append(str(model))
            existing = {r[0] for r in self._emb_fetch_all(esql, eparams)}
        if k == "knowledge":
            rows = self._emb_fetch_all(
                "SELECT id, group_id, category, title, content FROM knowledge "
                "WHERE enabled = 1 ORDER BY id", [])
            for rid, gid, cat, title, content in rows:
                if _emb_store_uid("knowledge", gid or "", str(rid)) in existing:
                    continue
                gid = gid or ""
                text = kb_embed.encode_text(cat, title, content)
                out.append({"uid": str(rid), "group_id": gid,
                            "text": text.strip(), "kind": "knowledge"})
                if limit and len(out) >= limit:
                    break
        elif k == "block":
            # 对话块：文本已经在建块时拼好了（dialogue_blocks.text），直接拿来编码
            rows = self._emb_fetch_all(
                "SELECT id, group_id, text FROM dialogue_blocks ORDER BY id", [])
            for rid, gid, text in rows:
                if _emb_store_uid("block", gid or "", "blk:%d" % rid) in existing:
                    continue
                out.append({"uid": "blk:%d" % rid, "group_id": gid or "",
                            "text": (text or "").strip(), "kind": "block"})
                if limit and len(out) >= limit:
                    break
        else:
            # ⭐ 消息：一条 SQL 做差集（NOT EXISTS 探主键索引），不再把 6.3 万 uid 读进内存。
            #    uid 的拼法必须和 _emb_store_uid() **逐字对应**：只有"群非空、uid 里没有 |"的
            #    才加群前缀。对不上就会把"已编码"误判成"没编码" —— 那只是重复编码一遍，
            #    不会丢数据、也不会写错行，所以这里的容错方向是安全的。
            sql = ("SELECT m.uid, m.group_id, m.speaker, m.sender, m.content FROM messages m "
                   "WHERE ")
            p: list = []
            if group_id:
                sql += "m.group_id = ? AND "
                p.append(str(group_id))
            sql += ("NOT EXISTS (SELECT 1 FROM embeddings e WHERE e.uid = "
                    "CASE WHEN m.group_id = '' OR instr(m.uid, '|') > 0 THEN m.uid "
                    "ELSE m.group_id || '|' || m.uid END "
                    "AND e.kind = 'message'")
            if model:
                sql += " AND e.model = ?"
                p.append(str(model))
            sql += ") ORDER BY m.ts ASC, m.rowid ASC"
            if limit > 0:
                sql += " LIMIT ?"
                p.append(limit)
            for uid, gid, speaker, sender, content in self._emb_fetch_all(sql, p):
                gid = gid or ""
                who = (speaker or sender or "").strip()
                text = (who + "：" + (content or "")) if who else (content or "")
                out.append({"uid": uid, "group_id": gid, "text": text, "kind": "message"})
        if fp is not None:                           # 记住"这次是空的"，下次同条件直接短路
            with self._idx_lock:
                if out:
                    self._idx_none.pop(ckey, None)
                else:
                    self._idx_none[ckey] = fp
        return out

    # ------------------------------------------------------------ 收尾
    def close(self) -> None:
        """幂等；出错也不抛（关机路径上不该再炸一次）。"""
        conn = getattr(self, "_conn", None)
        self._conn = None
        # 顺手把常驻矩阵（主群那条 123MB）和只读连接一起放掉：close 之后不该再占内存
        with self._emb_cache_lock:
            self._emb_cache.clear()
            self._emb_epoch.clear()
            self._emb_cache_bytes = 0
        self._emb_reader_close()
        if conn is None:
            return
        try:
            with self._lock:
                conn.commit()
                conn.close()
        except sqlite3.Error as e:
            log.warning("关闭数据库出错（忽略）：%s", e)

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __repr__(self) -> str:
        return "<Store " + repr(self.db_path) + ">"
