# -*- coding: utf-8 -*-
# TODO(迁移-未拆分): 旧 retrieve 原样搬入 retrieval/legacy/。
#   后续实现 v2 retrieve(plan) 端口适配器，与 retrieval/retrieve_core.mjs 对照后再替换；
#   第 1 步只搬不改逻辑（2026-10-17）。
r"""三层上下文检索 —— 让机器人"听得见群里在聊什么"。

    ① 最近 N 条（时间顺序）             -> store.recent()
    ② 与当前问题相关的历史（相关度排序）  -> store.search()
    ③ 知识库（由 brain.load_knowledge 传进来，本模块不读文件）

纯标准库，不引第三方。

⚠️ 中文没有分词器，这是踩过的坑（项目状态文档 §六.17）：
     re.findall(r"[\w\u4e00-\u9fa5]{2,}", "旮旯给木是什么")
   得到的是**一整个词** "旮旯给木是什么"，拿去 in 匹配永远命中不了 "旮旯给木"。
   本模块统一切 **2-gram**：旮旯 / 旯给 / 给木 / 木是 / 是什 / 什么 -> 再去停用词。
"""

from __future__ import annotations

import logging
import math
import re
import time
from html import unescape as _html_unescape
from pathlib import Path
from legacy_paths import CONFIG_PATH

from prompts import prompt_log  # 只为「检索明细口」KB_HITS（见下）；prompt_log 自己也是纯标准库

log = logging.getLogger("retrieve")

__all__ = ["extract_terms", "score_text", "build_context", "STOPWORDS", "STOP_CHARS",
           "worth_retrieving", "expand_query", "recent_user_texts", "normalize_chapter_refs",
           "KB_HITS", "kb_denoise", "configure_kb_denoise", "kb_filter_terms", "kb_valid_hit",
           "kb_valid_rows", "kb_literal_scores", "is_function_gram", "is_content_term", "FUNC_CHARS",
           "kb_idf_weights", "KB_IDF_CAP_DEFAULT", "kb_drop_fragments", "stopword_spans"]

# 🔴 task-153：知识库**命中明细**口 —— render_kb 写、prompt_log.record 读（写进 data/prompts 每条记录）。
#    ⚠️ 它本体住在 prompt_log（那边是唯一的读口 + 开关），这里只是**别名**，方便本模块/调用方引用。
#    ⚠️ 只记元数据（id/分类/标题/字数/截断/排名），**不存正文、不进 prompt、不占 token**。
KB_HITS = prompt_log.KB_HITS

# 汉字区间：基本区 + 扩展 A + 兼容区
_CJK = "\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff"
_TOKEN_RE = re.compile("[" + _CJK + "]+|[A-Za-z0-9_]+")
_CJK_ONLY_RE = re.compile("^[" + _CJK + "]$")
_WS_RE = re.compile(r"\s+")

# ---------------------------------------------------------------- 停用词
# 只有长度正好等于 2 的词才可能被 2-gram 命中；更长的词用于 ASCII 侧。
STOPWORDS: set[str] = {
    "什么", "怎么", "这个", "那个", "哪个", "哪些", "我们", "你们", "他们",
    "她们", "自己", "然后", "但是", "因为", "所以", "如果", "还是", "只是",
    "已经", "一下", "一个", "不是", "就是", "真的", "可以", "没有", "知道",
    "觉得", "时候", "现在", "这里", "那里", "一样", "一起", "这样", "那样",
    "怎样", "为啥", "多少", "为了", "而且", "或者", "虽然", "不过", "其实",
    "反正", "倒是", "嘛呢", "了吧", "了吗", "的呢", "啊啊", "啊哈",
    "the", "a", "an", "and", "or", "is", "are", "was", "were", "be", "been",
    "to", "of", "in", "on", "at", "for", "it", "its", "this", "that", "these",
    "those", "with", "you", "your", "i", "me", "my", "we", "our", "he", "she",
    "they", "them", "his", "her", "do", "does", "did", "not", "no", "yes",
    "but", "if", "what", "how", "why", "when", "who", "which", "can", "will",
    "would", "should", "could", "just", "about", "from", "get", "got", "have",
    "has", "had", "there", "here", "so", "as", "by", "ok", "okay",
}

# 单字停用词：一个 2-gram 里**每个字**都是停用字时才丢弃。
# 例："什么" -> 丢；"木是" 里 "木" 不是停用字 -> 留；"是我" -> 丢。
# 注意：绝不能把"天/气/吃/饭/蠢/机/器"这类实义字放进来。
STOP_CHARS: set[str] = set(
    "的了呢吗吧啊呀嘛哦嗯我你他她它是在有和就不都一也这那什么怎还么很太更"
    "最真个之其于着过再又只请帮被把让到从对向跟与及或而但因所以虽然然后已"
    "经可没想要会能上下里外中们喂哎唉哈"
)

_ONE_LINE_MAX = 4000  # 每条消息在 prompt 里最多保留多少字符（旧值 300 太容易误伤长诗/长文）
_MIN_ASCII_LEN = 2    # 单个 ASCII 字母没意义（b/a/c 这类），至少 2 个字符


def _is_stop(term: str) -> bool:
    if term in STOPWORDS:
        return True
    # 纯停用字拼出来的 2-gram（是我 / 在吗 / 是什）也没有信息量
    if len(term) >= 2 and all(ch in STOP_CHARS for ch in term):
        return True
    return False


def extract_terms(text: str) -> list[str]:
    r"""中英混合文本 -> 关键词列表。

    中文切 2-gram、ASCII 按 \w+ 切，去停用词、去重，保持出现顺序。

    >>> extract_terms("旮旯给木是什么")
    ['旮旯', '旯给', '给木']          # "什么" 是停用词被丢掉
    >>> extract_terms("Python 脚本")
    ['python', '脚本']
    >>> extract_terms("对8是啥")      # 中英数混排的梗：'对8' 要作为整体留下来
    ['是啥', '对8', '8是']
    """
    if not text:
        return []
    out: list[str] = []
    seen: set[str] = set()

    def push(t: str) -> None:
        if not t or t in seen or _is_stop(t):
            return
        seen.add(t)
        out.append(t)

    s = str(text)
    for m in _TOKEN_RE.finditer(s):
        tok = m.group(0)
        if _CJK_ONLY_RE.match(tok[0]):
            if len(tok) == 1:
                # 单字（"猫"/"蠢"/"明"）要留 —— 不留就彻底搜不到； 但单字停用字（的/是/对/在/我…）只会在全库乱命中，直接丢
                if tok not in STOP_CHARS:
                    push(tok)
            else:
                for i in range(len(tok) - 1):
                    push(tok[i:i + 2])         # 2-gram
        else:
            tok = tok.lower()
            if len(tok) >= _MIN_ASCII_LEN:
                push(tok)

    # 中英数混排：'对8' / '8对' / 'j8对' 这种梗，CJK 串被数字切断后凑不出 2-gram （extract_terms('对8') 以前只剩单字 '对'，永远命中不了含 '对8' 的消息）。
    # 这里把所有"汉字紧挨字母/数字"的相邻对也当 term 收进来（保留原样大小写）。
    for i in range(len(s) - 1):
        a, b = s[i], s[i + 1]
        mix = ((_CJK_ONLY_RE.match(a) and b.isascii() and b.isalnum())
               or (a.isascii() and a.isalnum() and _CJK_ONLY_RE.match(b)))
        if mix:
            push(s[i:i + 2])
    return out


def score_text(text: str, terms: list[str]) -> float:
    """text 命中多少个 term；term 越长权重越高（权重 = len(term)）。

    同一条 term 只计一次（不按出现次数加成）。
    """
    if not text or not terms:
        return 0.0
    low = str(text).lower()
    total = 0.0
    seen: set[str] = set()
    for t in terms:
        key = str(t).lower()
        if not key or key in seen:
            continue
        if key in low:
            seen.add(key)
            total += float(len(key))
    return total


# ---------------------------------------------------------------- 知识库字面腿降噪（task-155，2026-10-03）

#   再回一句「这下不得不选了」——一次**没人问知识**的闲聊，却注入了 18 条（17 条无关：云帆纪行章节 /
#   群成员动态 / 诗词 / 无关梗）。逐条回查**两条腿各出一半**（RRF 交替融合）：
#     · 字面腿前 10 条有 9 条只靠「不得 / 得不 / 得了 / 是每」这四个**纯功能词 2-gram** 凑分；
#     · 向量腿补了 8 条 cos 0.50~0.53 的"群内日常"（这个分档和真命中分不开，见 README §18 边界②）。
#   所以这里只治**字面腿**（向量腿一个字不动）。三条修法各自独立开关：
#     ① kb_stopword_filter   字面腿丢掉纯功能词 2-gram（只换查询词，不动库 / 不动锁头判据）
#     ② kb_content_required  有效命中判据：**≥1 个实词字面命中，或命中落在 title/tags** ——
#                            作用范围 = 字面腿打分 + 融合结果（纯语义、零关键词支撑的不算命中）
#     ③ kb_len_norm          长度先验 off / log / bm25（**默认 off**，理由见下）
#   ⚠️ 三个都关 -> 与本段代码之前**逐字一致**（tests/test_kb_denoise.py 的"逐字一致"那条盯着）。


#      ① 只换掉了字面腿的噪音种类（条数不变）；③ 无论 log 还是 bm25 方向都无正收益 ——

#      不是靠"密度"），长度归一化在 log 方向只会把 2/4/6 这种小分压成一堆平手。
# 🔧 task-156/157（同节）：又加了三个键 idf / gate_casefold / frag_stop —— 口径、A/B、
#    以及"IDF 在这个库上为什么没正收益"见下面「IDF 加权」那一节 + README §18。
# 🔴 task-157：gate_casefold **默认 true** —— bug 修复不是调参：闸门按原样比、score_text 却大小写
#    不敏感 -> 问「edg」时标题写着 "EDG.M" 的 27 条被判"没有有效命中"、**连分带行一起丢掉**。
#    idf 仍 false（这个库上没正收益，见下）；frag_stop **已默认 true**（全量误丢率 0.69% 过线 + 用户 2026-10-03 点头）。
KB_DENOISE_DEFAULTS = {"stopword": True, "content": True, "len_norm": "off",
                     "idf": False, "idf_cap": 6.0, "gate_casefold": True, "frag_stop": True}
#: 虚词字（功能词）：① 用它判"纯功能词 2-gram"，② 用它判"实词"。
#: ⚠️ 只往 STOP_CHARS 上补高频**虚词/结构词**（得/每/什/么…）—— 别塞实义字（会把真词判成功能词）。
FUNC_CHARS: set[str] = set(STOP_CHARS) | set("得每什么与或但而之其以及等则")
#: 纯数字 2-gram（二十 / 十四）：单独出现区分度太低，**不算实词**（落在 title/tags 的照样算命中）。
_NUM_CHARS: set[str] = set("0123456789零〇一二两三四五六七八九十百千万")
_LEN_REF = 400.0                 # 长度先验的参考长度（3 段合计 400 字的条目系数正好 1.0）

#:   · 短查询（「串题」「5680 是什么」1~3 个词）：向量腿的职责就是"补字面漏掉的"，硬要求字面重叠
#:     = 等于把向量腿关掉（tests/test_kb_hybrid.py 的「语义补充」那条不变量锁着）；
#:   · 长查询（整句话，十几个词以上）：字面腿本来就"什么都能命中一点"，**零字面重叠**才是噪音信号

_MIN_GATE_TERMS = 4
_DENOISE_CFG_PATH = CONFIG_PATH
_DENOISE = dict(KB_DENOISE_DEFAULTS)
_DENOISE_READY = False           # config.yaml 只读一次（和 prompt_log.kb_hits 一致：改配置要重启）


def _as_flag(v, default: bool) -> bool:
    if v is None:
        return bool(default)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on", "y", "t")
    return bool(v)


def _load_denoise_cfg() -> None:
    """从 config.yaml 的 ai.kb_* 读一次（① ② ③ + IDF 加权 + 闸门大小写）。"""
    global _DENOISE_READY
    _DENOISE_READY = True
    try:
        import yaml
        ai = (yaml.safe_load(_DENOISE_CFG_PATH.read_text(encoding="utf-8")) or {}).get("ai") or {}
    except Exception as e:  # noqa: BLE001 - 读不到就用代码默认，绝不因为配置炸检索
        log.warning("读 config.yaml 的检索降噪开关失败（用代码默认 %s）：%s", KB_DENOISE_DEFAULTS, e)
        return
    _DENOISE["stopword"] = _as_flag(ai.get("kb_stopword_filter"), KB_DENOISE_DEFAULTS["stopword"])
    _DENOISE["content"] = _as_flag(ai.get("kb_content_required"), KB_DENOISE_DEFAULTS["content"])
    mode = str(ai.get("kb_len_norm") or KB_DENOISE_DEFAULTS["len_norm"]).strip().lower()
    _DENOISE["len_norm"] = mode if mode in ("off", "log", "bm25") else KB_DENOISE_DEFAULTS["len_norm"]
    _DENOISE["idf"] = _as_flag(ai.get("kb_idf"), KB_DENOISE_DEFAULTS["idf"])
    _DENOISE["gate_casefold"] = _as_flag(ai.get("kb_gate_casefold"), KB_DENOISE_DEFAULTS["gate_casefold"])
    _DENOISE["frag_stop"] = _as_flag(ai.get("kb_frag_stop"), KB_DENOISE_DEFAULTS["frag_stop"])
    try:
        cap = float(ai.get("kb_idf_cap"))
    except (TypeError, ValueError):
        cap = float(KB_DENOISE_DEFAULTS["idf_cap"])
    _DENOISE["idf_cap"] = cap if cap > 0 else float(KB_DENOISE_DEFAULTS["idf_cap"])


def configure_kb_denoise(**kw) -> dict:
    """显式改开关（测试 / 调用方）。返回**改动前**的快照，方便原样还原。

    configure_kb_denoise(stopword=False, content=False, len_norm="off")  = 一键回到改之前。
    """
    old = kb_denoise()
    if "stopword" in kw:
        _DENOISE["stopword"] = _as_flag(kw.get("stopword"), old["stopword"])
    if "content" in kw:
        _DENOISE["content"] = _as_flag(kw.get("content"), old["content"])
    if "len_norm" in kw:
        mode = str(kw.get("len_norm") or "off").strip().lower()
        _DENOISE["len_norm"] = mode if mode in ("off", "log", "bm25") else "off"
    if "idf" in kw:
        _DENOISE["idf"] = _as_flag(kw.get("idf"), old.get("idf", False))
    if "gate_casefold" in kw:
        _DENOISE["gate_casefold"] = _as_flag(kw.get("gate_casefold"), old.get("gate_casefold", False))
    if "frag_stop" in kw:
        _DENOISE["frag_stop"] = _as_flag(kw.get("frag_stop"), old.get("frag_stop", False))
    if "idf_cap" in kw:
        try:
            cap = float(kw.get("idf_cap"))
        except (TypeError, ValueError):
            cap = float(old.get("idf_cap") or KB_DENOISE_DEFAULTS["idf_cap"])
        _DENOISE["idf_cap"] = cap if cap > 0 else float(KB_DENOISE_DEFAULTS["idf_cap"])
    return old


def kb_denoise() -> dict:
    """当前生效的降噪开关（首次调用时读 config.yaml）。"""
    if not _DENOISE_READY:
        _load_denoise_cfg()
    return dict(_DENOISE)


def is_function_gram(term) -> bool:
    """纯功能词 2-gram（每个字都是虚词字）：是我 / 在吗 / 得了 / 不得 / 是每 这种到处命中的串。"""
    t = str(term or "")
    return len(t) == 2 and all(ch in FUNC_CHARS for ch in t)


def is_content_term(term) -> bool:
    """实词：≥2 字、含至少一个实义字、且不是纯数字 gram（二十 / 十四 区分度太低）。"""
    t = str(term or "")
    if len(t) < 2:
        return False
    if all(ch in _NUM_CHARS for ch in t):
        return False
    return any(ch not in FUNC_CHARS for ch in t)


def kb_filter_terms(terms, cfg=None, query: str = "") -> list[str]:
    """① 停用词表 + ④ 切口碎片：从**查询词**里去掉没信息量的 2-gram（不碰库、不碰 _kb_lock_hit）。"""
    cfg = cfg or kb_denoise()
    terms = [t for t in (terms or []) if not (cfg.get("stopword") and is_function_gram(t))]
    return kb_drop_fragments(terms, query, cfg)


def stopword_spans(query: str) -> set:
    """query 里所有**多字停用词**（STOPWORDS 里长度 2 的那些）覆盖的字符位置。

    只认**词**（真的/一样/就是/已经…），**不认单字停用字**（STOP_CHARS 里的 下/中/真/个…）——
    单字太容易出现在真词里（「下场」「中间」「个数」），拿它划边界会把真词一起误伤。
    """
    q = str(query or "")
    spans: set = set()
    if not q:
        return spans
    for w in STOPWORDS:
        if len(w) == 2:
            i = q.find(w)
            while i != -1:
                spans.add(i)
                spans.add(i + 1)
                i = q.find(w, i + 1)
    return spans


def kb_drop_fragments(terms, query: str, cfg=None) -> list[str]:

    if not (cfg or kb_denoise()).get("frag_stop"):
        return list(terms or [])
    q = str(query or "")
    if not q:
        return list(terms or [])
    spans = stopword_spans(q)
    if not spans:
        return list(terms or [])
    out: list = []
    for t in (terms or []):
        k = str(t)
        if len(k) != 2:
            out.append(t)
            continue
        drop = False
        i = q.find(k)
        while i != -1:
            if (i in spans) != ((i + 1) in spans):
                drop = True
                break
            i = q.find(k, i + 1)
        if not drop:
            out.append(t)
    return out


def kb_valid_hit(row, terms, cfg=None) -> bool:

    if not isinstance(row, dict):
        return False
    t = str(row.get("title") or "")
    g = str(row.get("tags") or "")
    c = str(row.get("content") or "")
    if (cfg or kb_denoise()).get("gate_casefold"):
        t, g, c = t.lower(), g.lower(), c.lower()
        terms = [str(x).lower() for x in (terms or []) if x]
    for x in (terms or []):
        if x and (x in t or x in g):
            return True
    return any(x in c and is_content_term(x) for x in (terms or []) if x)


def kb_length_factor(row, avg_len: float = 0.0, cfg=None) -> float:
    """③ 长度先验：off -> 1.0；log -> 1/log(1+L)；bm25 -> 1/(0.25+0.75·L/avg)（b=0.75）。"""
    mode = str((cfg or kb_denoise()).get("len_norm") or "off").strip().lower()
    if mode not in ("log", "bm25") or not isinstance(row, dict):
        return 1.0
    L = (len(str(row.get("content") or "")) + len(str(row.get("title") or ""))
         + len(str(row.get("tags") or "")))
    if mode == "log":
        return 1.0 / math.log(1.0 + L) if L > 0 else 1.0
    avg = float(avg_len or 0.0) or _LEN_REF
    return 1.0 / (0.25 + 0.75 * (L or 1) / avg)


# ---------------------------------------------------------------- IDF 加权（task-156，2026-10-03）
# 🔴 起因：字面腿原来**所有词一视同仁**（每个命中词都只按 len(term) 计分）——
#    「真的」「一样」「今年」这种到处都有的词，和一个真·罕见词（旮旯 / 蓝星遥）给的分一样多，

#    修法：给每个命中词乘上它的 IDF（逆文档频率）—— 在**越少条目**里出现的词，越值钱。
#
# 口径（三条，都写死在代码里，别照抄文档）：
#   ① df(词) = 这次参与打分的**那一批行**（= store.kb_list 给字面腿的全部候选）里，
#      **出现过该词的条数**（title/tags/content 任一命中即算，与 score_text 一样**大小写不敏感**）。
#      ⚠️ 用"这次的行"而不是"全库"：字面腿拿到的 rows 已经过 group/enabled 过滤，

#   ② N = len(rows)（同一批）。
#   ③ idf = min(cap, log((N + 1) / (df + 1)) + 1)  —— 经典平滑式（BM25 的 idf 变体，
#      +1 保证恒 > 0，绝不出现"负权重"把分数往下拉）。df 越大 idf 越小（常见词贬值）。
#      ⚠️ **上限 cap**（kb_idf_cap，默认 6.0）是必须的：罕见词（df=1）算出来 7.3，


#      重新读 rows，df 自动跟着变（缓存反而要接一套失效钩子，而 store.py 被体积棘轮盯着）。
KB_IDF_CAP_DEFAULT = 6.0


def kb_idf_weights(rows, terms, cap: float = KB_IDF_CAP_DEFAULT) -> dict:
    """算本次查询词的 IDF 权重，返回 {小写词: 权重}（纯函数，好单测）。

    ⚠️ df 按**整行**（title+tags+content）出现与否统计，一条只计一次；大小写不敏感
      （和 score_text 一个口径 —— 否则 "EDG.M" 会因为大小写被算成 df=0 的"罕见词"）。
    """
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    n = len(rows)
    keys = []
    seen: set = set()
    for t in (terms or []):
        k = str(t or "").lower()
        if k and k not in seen:
            seen.add(k)
            keys.append(k)
    df: dict = {k: 0 for k in keys}
    for r in rows:
        low = (str(r.get("title") or "") + "\x00" + str(r.get("tags") or "")
               + "\x00" + str(r.get("content") or "")).lower()
        for k in keys:
            if k in low:
                df[k] += 1
    try:
        cap = float(cap)
    except (TypeError, ValueError):
        cap = KB_IDF_CAP_DEFAULT
    if cap <= 0:
        cap = KB_IDF_CAP_DEFAULT
    return {k: min(cap, math.log((n + 1) / (df[k] + 1)) + 1.0) for k in keys}


def _idf_score(row, terms, idf) -> float:
    """带 IDF 的字面打分：Σ len(词) × 字段权重(title×3/tags×2/content×1) × idf(词)。

    ⚠️ 只在 kb_idf 打开时走这里；关掉时 kb_literal_scores 用**原来那一行**表达式（逐字一致）。
    """
    t = str(row.get("title") or "").lower()
    g = str(row.get("tags") or "").lower()
    c = str(row.get("content") or "").lower()
    total = 0.0
    for x in terms:
        k = str(x).lower()
        w = idf.get(k)
        if not w:
            continue
        f = (3.0 if k in t else 0.0) + (2.0 if k in g else 0.0) + (1.0 if k in c else 0.0)
        if f:
            total += float(len(k)) * f * w
    return total


def kb_literal_scores(rows, terms, query: str = "") -> list:
    """知识库**字面腿**：打分 + 降噪 + 排序。返回 [(分数, id, row)] 降序（store.kb_search 用它）。

    ⚠️ 所有开关关掉时，结果与旧实现（title×3 + tags×2 + content×1、>0、同分 id 升序）**逐字一致**。
    ⚠️ ① 之后一个词都不剩（查询整句都是功能词）-> 字面腿**空**，不做"拿整串当词"的兜底猜测。
    ⚠️ query 只给 ④ 切口碎片用（判"这个 2-gram 是不是跨了停用词边界"）；不传 = 老行为。
    """
    cfg = kb_denoise()
    terms = kb_filter_terms(terms, cfg, query)
    if not terms:
        return []
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    avg = 0.0
    if cfg.get("len_norm") == "bm25" and rows:
        avg = sum(len(str(r.get("content") or "")) + len(str(r.get("title") or ""))
                  + len(str(r.get("tags") or "")) for r in rows) / float(len(rows))
    idf = kb_idf_weights(rows, terms, cfg.get("idf_cap")) if cfg.get("idf") else None
    out: list = []
    for r in rows:
        if cfg.get("content") and not kb_valid_hit(r, terms, cfg):
            continue
        if idf is None:
            s = (score_text(r.get("title"), terms) * 3 + score_text(r.get("tags"), terms) * 2
                 + score_text(r.get("content"), terms))
        else:
            s = _idf_score(r, terms, idf)
        if s > 0:
            out.append((s * kb_length_factor(r, avg, cfg), r.get("id"), r))
    out.sort(key=lambda x: (-x[0], x[1]))
    return out


def kb_valid_rows(rows, terms, cfg=None) -> list:
    """② 融合之后的闸门：纯语义、零关键词支撑的条目**不算有效命中**（原顺序不变，只做筛除）。

    ⚠️ 过滤后一个词都不剩 -> **不筛**（宁可留着，也不让整条检索静默变空）。
    """
    try:
        cfg = cfg or kb_denoise()
        rows = [r for r in (rows or []) if isinstance(r, dict)]
        if not cfg.get("content"):
            return rows
        terms = kb_filter_terms(terms, cfg)
        if len(terms) < _MIN_GATE_TERMS:
            return rows
        return [r for r in rows if kb_valid_hit(r, terms, cfg)]
    except Exception as e:  # noqa: BLE001 - 降噪绝不能把检索搞挂
        log.warning("kb_valid_rows 失败（本次不筛）：%s", e)
        return [r for r in (rows or []) if isinstance(r, dict)]


# ---------------------------------------------------------------- markdown 解析
# 从 brain.py 挪过来的（那边会改成 from retrieve import parse_markdown），
# 逻辑与 brain.py 的已验证版本一致，只多做一件事：拼章节路径时跳过空的层级。
def parse_markdown(stem: str, text: str) -> list[tuple[str, str]]:
    """把 markdown 拆成 [(章节路径, 段落文本), ...]

    ⚠️ 旧实现（brain.py 修复前）用 re.split 按空行切段，然后跳过所有以 "#"
       开头的段落 —— 结果是 "## 成员丙\n- 外号：无\n- 特征：..." 这种
       "标题+内容连在一起"的小节被整段丢掉，群成员.md / 群里的梗.md
       一条都没进知识库（9 段只进 2 段，静默失效 80%）。
       现在：标题作为"章节路径"记录下来，拼到它下面的段落上。
    """
    out: list[tuple[str, str]] = []
    headings: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if not buf:
            return
        para = "\n".join(buf).strip()
        buf.clear()
        if not para:
            return
        path = " > ".join(h for h in headings if h)
        label = f"{stem} · {path}" if path else stem
        out.append((label, para))

    for raw in text.splitlines():
        line = raw.rstrip()
        m = re.match(r"^(#{1,6})\s+(.*)$", line.strip())
        if m:
            flush()
            lvl = len(m.group(1))
            title = m.group(2).strip()
            if len(headings) < lvl:                 # 跳级（如 # 直接跟 ###）
                headings.extend([""] * (lvl - len(headings)))
            headings[lvl - 1:] = [title]
            continue
        if not line.strip():
            flush()
            continue
        buf.append(line)
    flush()
    return out


# ---------------------------------------------------------------- 上下文拼装
def _as_int(v, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        try:
            return int(float(str(v).strip()))
        except (TypeError, ValueError):
            return default


# 🔴 task-123：截断**必须让模型一眼看出"这是我们截的，不是原文没发完"**。
#    以前是 t[:max_len] + "…" —— 模型看到那个「…」就以为**用户的消息没打完**，
#    真的回了一句「你上一条被系统截断了，卡在「不入尘间叹心孤」后面，把剩下那半截发出来」

#    做法：**保留首尾 + 明确标注省略了多少字**。
#      · 为什么保留**尾巴**：长消息的关键信息常在末尾（诗的后半、结论、@ 谁），
#        只留头的话模型更容易脑补"后面还有"；
#      · 为什么写明字数：模型知道"这是被省略的 N 字"，就不会去追问"剩下的半截"；
#      · token 成本：只有超过 _ONE_LINE_MAX(4000) 的超长消息才多花 marker+尾巴，
#        而且尾巴是**替换**掉被省略的中间部分，不是额外追加。

#   它读到了标记，但把"我们省的"理解成"用户/微信没发完"。所以文案要**点名是系统省的**。
_OMIT_MARK = "……〔系统为省空间省略 {n} 字（是系统省的，不是原文没发完）〕……"
# 🔴 task-129：**紧邻上文**（提问人自己刚发的那条）的上限 —— 要"完整带上"，
#    但仍然有个兜底（真有人贴 2 万字也不能把 token 打爆）；超了照旧打省略标记。
_KEEP_FULL_MAX = 12000
_TAIL_KEEP = 60          # 截断时额外保留的尾部长（0 = 只留头）


def clip_marked(text: str, limit: int, *, tail: int = 40) -> str:

    t = str(text or "")
    if limit <= 0 or len(t) <= limit:
        return t
    _mark = _OMIT_MARK.format(n=len(t))
    if int(limit) <= len(_mark):
        return ""                       # 装不下标记 -> 放弃这一块（调用方跳过空串）
    room = int(limit) - len(_mark) - (tail if tail > 0 else 0)
    if room <= 0:
        # 🔴 task-135：余量连「正文头」都放不下 -> **放弃这一块**。
        #    以前这里 max(0, ...) 夹到 0，然后照样拼「标记 + 40 字尾巴」——

        #    宁可少注入一块，也不给模型半句话。
        return ""
    head = t[:room]
    tail_txt = t[-tail:] if (tail and tail > 0 and len(t) > room + tail) else ""
    out = head + _OMIT_MARK.format(n=len(t) - len(head) - len(tail_txt)) + tail_txt
    return out if len(out) <= int(limit) else out[:int(limit)]     # 兜底：硬保证不超额度


_XML_HEAD_RE = re.compile(r"^\s*(?:<\?xml[^>]*\?>\s*)?<msg[\s>]", re.I)
_XML_EMOJI_RE = re.compile(r"<emoji\b", re.I)
_XML_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.I | re.S)
_XML_DES_RE = re.compile(r"<des>(.*?)</des>", re.I | re.S)
_XML_TYPE_RE = re.compile(r"<type>(\d+)</type>", re.I)

#: appmsg 的 type -> 人话标签（只收常见的；没登记的按「分享」）
_APPMSG_KIND = {"3": "音乐", "4": "链接", "5": "链接", "6": "文件", "24": "分享",
                "33": "小程序", "36": "小程序", "49": "应用", "51": "直播",
                "57": "分享", "62": "拍一拍", "63": "直播", "2000": "转账",
                "2001": "红包", "2003": "红包"}


def _xml_msg_label(text: str) -> str:

    t = str(text or "")
    # 历史消息偶尔会把说话人前缀和 XML 拼在一起（「某某：<msg>…」）；
    # 先拆前缀再识别，否则整段英文字符会漏进 prompt。
    _x = t.lower().find("<msg")
    if _x > 0:
        _prefix = t[:_x].rstrip()
        _label = _xml_msg_label(t[_x:])
        if not _label:
            return ""
        # XML 声明（<?xml ...?>）不是说话人前缀，不能拼回去
        if _prefix and "<" not in _prefix:
            return _prefix + _label
        return _label
    if not _XML_HEAD_RE.search(t):
        return ""
    low = t.lower()
    if _XML_EMOJI_RE.search(low):
        # 微信 4.x 的表情/图片消息都走 <emoji ...>（带 md5/len）：一条 5KB~2MB 的 XML，
        # 对模型没有任何信息量，压成一个标签就够。
        return "[表情]"
    if "<voicemsg" in low:
        return "[语音]"
    if "<videomsg" in low:
        return "[视频]"
    if "<img" in low:
        return "[图片]"
    if "<location" in low:
        return "[位置]"
    if "<card" in low:
        return "[名片]"
    if "<sysmsg" in low:
        return "[系统消息]"
    # appmsg（分享/文件/拍一拍/引用…）—— 优先 title，其次 des
    m = _XML_TITLE_RE.search(t)
    title = _html_unescape(m.group(1)).strip() if m else ""
    typ = ""
    mt = _XML_TYPE_RE.search(t)
    if mt:
        typ = mt.group(1)
    kind = _APPMSG_KIND.get(typ, "分享")
    if title:
        title = _WS_RE.sub(" ", title)[:120]
        return ("[%s] %s" % (kind, title)) if kind != "拍一拍" else ("[拍一拍] " + title)
    md = _XML_DES_RE.search(t)
    des = _WS_RE.sub(" ", _html_unescape(md.group(1))).strip() if md else ""
    if des:
        # des 常以「[图片] / [链接]」开头 —— 已经有标签就不重复
        des = re.sub(r"^\[(图片|链接|视频|文件|表情)\]\s*", "", des)
        if des:
            return "[%s] %s" % (kind, des[:120])
    if "<refermsg" in low:
        return "[引用消息]"
    # 认不出的 XML：至少把标签剥掉，别把标签本身喂给模型
    stripped = _WS_RE.sub(" ", re.sub(r"<[^>]+>", " ", t)).strip()
    return ("[消息] " + stripped[:120]) if stripped else "[消息]"


def _one_line(text, max_len: int = _ONE_LINE_MAX, *, tail: int = _TAIL_KEEP,
              keep_full: bool = False, full: bool = False) -> str:

    t = _WS_RE.sub(" ", str(text or "")).strip()
    # 🔴 2026-10-19：微信 XML 消息先压成短标签（表情/文件/分享…）——
    #    否则 <msg><emoji md5=...> 这种几千字的 XML 会整段进群聊背景，污染上下文。
    _lbl = _xml_msg_label(t)
    if _lbl:
        return _lbl
    # 🔴 task-129：**紧邻上文**要完整带上 —— 把上限抬到 _KEEP_FULL_MAX（防爆 token 的兜底）。
    #    仍然是"超了就按 _OMIT_MARK 打标记"，绝不静默丢字。
    limit = 0 if full else (max(int(max_len or 0), _KEEP_FULL_MAX) if keep_full else max_len)
    if keep_full:
        tail = max(int(tail or 0), _TAIL_KEEP)
    if limit <= 0 or len(t) <= limit:
        return t
    head = t[:limit]
    tail_txt = t[-tail:] if (tail > 0 and len(t) > limit + tail) else ""
    omitted = len(t) - len(head) - len(tail_txt)
    return head + _OMIT_MARK.format(n=omitted) + tail_txt


def _fmt(msg: dict, bot_set: set, *, keep_full: bool = False, full: bool = False) -> str:
    who = str(msg.get("speaker") or msg.get("sender") or "某人").strip() or "某人"
    if msg.get("is_own") or who in bot_set:
        who += "(你自己)"
    ts = _as_int(msg.get("ts"))
    when = time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts > 0 else "--:--"
    # 🔴 task-129：**紧邻上文**（提问人自己刚发的长消息）要**完整带上** ——

    #    -> 机器人真的看不到全文，只能说「中间跳过」（用户明确要求「不要省略，每一句都解析」）。
    return f"[{when}] {who}：{_one_line(msg.get('content'), keep_full=keep_full, full=full)}"


def _safe_list(store, method: str, *args, **kwargs) -> list:
    """调用 store 的检索方法；任何异常都降级成空列表 —— 聊天不能因为检索挂掉。"""
    if store is None:
        return []
    fn = getattr(store, method, None)
    if not callable(fn):
        return []
    try:
        res = fn(*args, **kwargs)
    except Exception as e:  # noqa: BLE001
        log.warning("store.%s() 调用失败（本次降级为空）：%s", method, e)
        return []
    return list(res or [])


def _search(store, group_id: str, query: str, limit: int,
            exclude_uids: set) -> list[dict]:
    """带 exclude_uids 的检索；store 若不支持该参数，取回后在 Python 里过滤。"""
    if store is None or not query or limit <= 0:
        return []
    fn = getattr(store, "search", None)
    if not callable(fn):
        return []
    try:
        return list(fn(group_id, query, limit=limit, exclude_uids=exclude_uids) or [])
    except TypeError:
        pass
    except Exception as e:  # noqa: BLE001
        log.warning("store.search() 调用失败（本次降级为空）：%s", e)
        return []
    hits = _safe_list(store, "search", group_id, query, limit=limit)
    return [m for m in hits if m.get("uid") not in exclude_uids]


# ---------------------------------------------------------------- 混合检索（2-gram + 向量）
_RRF_K = 60        # RRF 平滑常数，业界常用 60（免调参：只看排名，不看两路分数量纲）
_RRF_POOL = 30     # 每路各取多少条进融合池

# ---------------- 精确匹配加权 / 窗口回填（task-52 ②③，借参照项目）----------------
# 参照项目（Odysseia-Guidance）在 RRF 分上直接加 EXACT_MATCH_BOOST = 1000：
#   SQL 里 CASE WHEN content ILIKE '%query%' THEN 1000 ELSE 0 END
# 群里问梗/黑话基本都是**原文提问**（「少人是谁」「大红是哪个队」），所以这一路几乎白捡。
_EXACT_MATCH_BOOST = 1000.0   # 精确子串命中的加分（RRF 单路最高才 ~0.016，1000 是压倒性的）
_EXACT_PHRASE_MAX = 24        # 精确短语最长多少个字（太长永远匹配不到，白查一次）
# 问题尾部的疑问词：剥掉后剩下的「核心词」才是真会在历史消息里原样出现的那一串。
# 「少人是谁」整句几乎不可能原样出现，但「少人」会。
_QUESTION_TAILS = ("是谁", "是什么", "是啥", "啥意思", "什么意思", "是哪个队", "是哪个",
                   "咋来的", "怎么来的", "是什么梗", "是啥梗", "的由来", "怎么回事")

# 窗口回填（Small-to-Big 的轻量版）：参照项目的记忆单元本身就是 10 条消息的块，
# 命中后回填父文档；我们检索到的是单条消息，上下文经常不够。
_BACKFILL_TOP = 3             # 只对 RRF 前 N 条回填（12 条全做会让 ② 层从 12 行涨到 60+ 行，prompt 爆）
_BACKFILL_BEFORE = 2          # 往前回填几条
_BACKFILL_AFTER = 2           # 往后回填几条
_HIT_MAX_CHARS = 24000        # ② 层字符预算（旧值 2400 太小，长对话会被大量省略）
_CONTEXT_PREFIX = "· "        # 回填出来的上下文行前缀：和「命中行」区分开，也不被当成命中统计


def _rrf_merge(lists: list, limit: int, *, boost_uids: set | None = None,
               boost: float = _EXACT_MATCH_BOOST) -> list[dict]:
    """Reciprocal Rank Fusion：score(uid) = Σ 1 / (k + rank)。

    rank 从 1 开始；同一个 uid 在多路命中会累加，最终只保留一条（第一次出现的那个 dict）。
    好处是免调参 —— 2-gram 打的是"命中词长度和"、向量打的是余弦，量纲完全不同，
    直接相加需要调权重，按排名融合就不需要。

    boost_uids（task-52 ②，借参照项目的 EXACT_MATCH_BOOST）：
        命中「整串子串」的那几条，直接在 RRF 分上加一个远大于任何 RRF 项的大分数
        （单路最高才 1/(60+1) ≈ 0.016，所以 1000 是压倒性的），保证它们**稳进第一**。
        为什么不「多给一路排名」：单加一路的话得分还是 1/61 ≈ 0.016，
        会被「两路都命中」的条目（≈0.032）压住 —— 达不到"精确提问排第一"的目的。
        精确命中的消息**必然也在 2-gram 池里**（它原样包含 query 的连续片段，
        2-gram 一定命中），所以不存在"只在这条路上出现"的情况，不需要额外加池子。
        默认 None = 行为与加这个参数之前**完全一致**（向后兼容，老调用点不用改）。
    """
    if not lists or limit <= 0:
        return []
    total: dict = {}
    keep: dict = {}
    seq: dict = {}
    n = 0
    for lst in lists:
        for rank, m in enumerate(lst or []):
            if not isinstance(m, dict):
                continue
            uid = m.get("uid")
            if not uid:
                continue
            total[uid] = total.get(uid, 0.0) + 1.0 / (_RRF_K + rank + 1)
            if uid not in keep:
                keep[uid] = m
                seq[uid] = n
                n += 1
    def _final(uid: str) -> float:
        s = total[uid]
        if boost_uids and uid in boost_uids:
            s += boost
        return s

    ranked = sorted(total.items(), key=lambda kv: (-_final(kv[0]), seq[kv[0]]))
    return [keep[uid] for uid, _ in ranked[:limit]]


def _vector_hits(vector_search, group_id: str, question: str, limit: int,
                 exclude_uids: set) -> list[dict]:
    """调向量召回；**任何异常都降级成空列表** —— 向量挂了绝不能把回复搞挂。"""
    if vector_search is None or not question or limit <= 0:
        return []
    try:
        res = vector_search(group_id, question, limit)
    except Exception as e:  # noqa: BLE001
        log.warning("vector_search 调用失败（本次退回纯 2-gram）：%s", e)
        return []
    out: list[dict] = []
    for m in (res or []):
        if not isinstance(m, dict):
            continue
        uid = m.get("uid")
        # 只认"真的消息行"：必须有 uid 且有 content。
        # 否则一个只有 uid 的半截 dict 会占住 ② 层的名额，还会把真身从补强里挤掉。
        if not uid or not str(m.get("content") or "").strip():
            continue
        if uid in exclude_uids:
            continue
        out.append(m)
    return out


def make_vector_search(store, model_dir: str | None = None, model_name: str = "",
                       kind: str = "message", min_score: float = 0.0,
                       query_instruction: bool = True):

    if str(kind) != "message":
        raise ValueError("make_vector_search 目前只支持 kind='message'"
                         "（knowledge 向量只做索引，留给以后的 KB 混合检索）")
    try:
        import retrieval.legacy.embed as embed_mod
    except Exception as e:  # noqa: BLE001
        log.warning("embed 模块不可用，向量检索关闭：%s", e)
        return None
    if not embed_mod.available(model_dir):
        log.info("向量模型不存在（%s），向量检索关闭，本次只用 2-gram",
                 model_dir or embed_mod.DEFAULT_MODEL_DIR)
        return None
    try:
        emb = embed_mod.get_embedder(model_dir, query_instruction=query_instruction)
    except Exception as e:  # noqa: BLE001
        log.warning("向量模型加载失败，向量检索关闭：%s", e)
        return None
    if store is None or not hasattr(store, "emb_get_matrix"):
        log.warning("store 没有向量表方法（emb_get_matrix），向量检索关闭")
        return None
    mdl = str(model_name or getattr(emb, "model_name", ""))

    try:
        import numpy as np
    except Exception as e:  # noqa: BLE001
        log.warning("numpy 不可用，向量检索关闭：%s", e)
        return None

    def _search(group_id: str, question: str, limit: int = _RRF_POOL) -> list[dict]:
        limit = max(1, _as_int(limit) or _RRF_POOL)
        # ⚠️ 「每次调用都拿一次矩阵」是**故意的**，别在这里再缓存一层、也别改成增量读：
        #    矩阵在 store 层按 (kind, group_id, model) 缓存（store.emb_get_matrix），

        #    2026-09-27 之前这里没有任何缓存 —— 一次 build_context 要重读 123MB / 2.7 秒，
        #    而矩阵已在内存时整个向量检索只要 2.6~2.9ms（审计 perf.md 严重 1）。
        try:
            uids, blob = store.emb_get_matrix(kind, group_id=group_id, model=mdl)
        except TypeError:      # 老实现没有 model 参数
            uids, blob = store.emb_get_matrix(kind, group_id)
        if not uids or not blob:
            return []
        qv = np.frombuffer(emb.encode([question], is_query=True)[0], dtype="<f4")
        dim = int(qv.shape[0])
        if len(blob) % (dim * 4) != 0:
            log.warning("向量矩阵长度 %d 与维度 %d 不匹配，本次跳过向量检索",
                        len(blob), dim)
            return []
        mat = np.frombuffer(blob, dtype="<f4").reshape(-1, dim)
        n = min(len(uids), int(mat.shape[0]))
        if n <= 0:
            return []
        scores = mat[:n] @ qv              # 两边都归一化过 -> 点积就是余弦
        need = limit if min_score <= 0 else min(limit * 3, n)
        order = list(np.argsort(-scores)[:need])
        picked = [(uids[i], float(scores[i])) for i in order
                  if min_score <= 0 or float(scores[i]) >= min_score][:limit]
        if not picked:
            return []
        msgs = store.messages_by_uids(group_id, [u for u, _ in picked])
        by_uid = {m.get("uid"): m for m in (msgs or []) if isinstance(m, dict)}
        return [by_uid[u] for u, _ in picked if u in by_uid]

    return _search


def _name_hit(question: str, name: str) -> bool:
    """问题里是否出现了这个名字（用于"给被点名的人加权"，属于加分项）。

    ASCII 名字要求词边界（否则名字叫 a 会命中任何含 a 的句子）；
    单个汉字要求左右不是汉字（否则"明"会命中"明天"）。
    """
    q = str(question or "")
    n = str(name or "").strip()
    if not q or not n:
        return False
    if n.isascii():
        pat = r"(?<![A-Za-z0-9_])" + re.escape(n) + r"(?![A-Za-z0-9_])"
        return re.search(pat, q, re.IGNORECASE) is not None
    if len(n) == 1:
        pat = "(?:^|[^" + _CJK + "])" + re.escape(n) + "(?:$|[^" + _CJK + "])"
        return re.search(pat, q) is not None
    return n in q


# ---------------------------------------------------------------- 精确匹配 / 窗口回填（task-52 ②③）

def _exact_phrases(question: str) -> list[str]:
    """question -> 值得做「整串子串匹配」的短语（最多 3 个）。

    群里问梗/黑话基本都是**原文提问**（「少人是谁」「大红是哪个队」）。
    除了整句本身，再把尾部疑问词剥掉取**核心词** ——
    「少人是谁」->「少人」，这才是真会在历史消息里原样出现的那一串。
    """
    q = re.sub(r"\s+", "", str(question or ""))
    cand: list[str] = []
    if len(q) >= 2:
        cand.append(q)
    for tail in _QUESTION_TAILS:
        if q.endswith(tail) and len(q) - len(tail) >= 2:
            cand.append(q[: -len(tail)])
    out: list[str] = []
    for p in cand:
        p = p[:_EXACT_PHRASE_MAX]
        if len(p) >= 2 and p not in out:
            out.append(p)
    return out[:3]


def _exact_hits(store, group_id: str, question: str, limit: int,
                exclude_uids: set) -> list[dict]:
    """整串子串命中的消息。

    store 没有 search_exact（老实现 / 测试替身）时**返回空** —— 精确加权静默关闭，
    行为退回加这个功能之前。任何异常也只降级成空，绝不让回复挂掉。
    """
    fn = getattr(store, "search_exact", None)
    if store is None or not callable(fn) or not question or limit <= 0:
        return []
    out: list[dict] = []
    seen: set = set()
    for phrase in _exact_phrases(question):
        try:
            rows = fn(group_id, phrase, limit=limit, exclude_uids=exclude_uids)
        except TypeError:                      # 老签名没有 exclude_uids
            try:
                rows = fn(group_id, phrase, limit)
            except Exception as e:  # noqa: BLE001
                log.debug("search_exact 降级调用失败：%s", e)
                rows = []
        except Exception as e:  # noqa: BLE001
            log.debug("search_exact 调用失败（本次不做精确加权）：%s", e)
            rows = []
        for m in (rows or []):
            if not isinstance(m, dict):
                continue
            uid = m.get("uid")
            if not uid or uid in seen or uid in exclude_uids:
                continue
            if not str(m.get("content") or "").strip():
                continue           # 半截 dict 不许占位（和 _vector_hits 同一条纪律）
            seen.add(uid)
            out.append(m)
    return out[:limit]


def _backfill_blocks(store, group_id: str, hits: list,
                     top: int = _BACKFILL_TOP) -> list[tuple[dict, bool]]:
    """给 RRF 前 top 条各回填一段前后文（Small-to-Big 的轻量版，task-52 ③）。

    返回 [(消息, 是不是"回填出来的上下文"), ...]，顺序 = 「命中顺序 -> 窗口内时间」，
    uid 全局去重（一条消息既是命中又落在别人的窗口里时，保留**命中**那个身份 ——
    已进过结果的消息不会因为被回填而重复出现）。

    ⚠️ 只回填前 top 条：12 条全回填会让 ② 层从 12 行涨到 60+ 行，prompt 直接爆。
    ⚠️ store 没有 window()、或这条没有 ts 时，**原样按单条返回**（向后兼容不崩）。
    """
    fn = getattr(store, "window", None)
    # 命中集合：**命中行必须保持"命中"身份**。
    # 否则会出现这种退化 —— hit#2 正好落在 hit#1 的窗口里，如果按"上下文"先输出，

    # test_vector 的「退回后与纯 2-gram 完全一致」直接被这条打挂）。
    hit_uids = {m.get("uid") for m in (hits or [])
                if isinstance(m, dict) and m.get("uid")}
    out: list[tuple[dict, bool]] = []
    seen: set = set()
    for idx, m in enumerate(hits or []):
        if not isinstance(m, dict):
            continue
        uid = m.get("uid")
        if not uid or uid in seen:
            continue
        win: list = []
        if idx < top and callable(fn) and _as_int(m.get("ts")) > 0:
            try:
                win = [w for w in (fn(group_id, m.get("ts"),
                                      _BACKFILL_BEFORE, _BACKFILL_AFTER) or [])
                       if isinstance(w, dict)]
            except Exception as e:  # noqa: BLE001
                log.debug("窗口回填失败（这条按单条渲染）：%s", e)
                win = []
        # 只拿"非命中的邻居"做上下文：别的命中会在它自己的位置上以命中行出现
        neighbors: list = []
        for w in win:
            wu = w.get("uid")
            if not wu or wu == uid or wu in seen or wu in hit_uids:
                continue
            neighbors.append(w)
        if not neighbors:
            # 没有可回填的邻居（或 store 没 window）—— 原样单条输出。
            # ⚠️ 这里同时兜住了「中心那条不在 window 里」：命中**永远不会**因为
            #    window() 没圈到它而丢掉（同 ts 多消息、命中来自向量回调都会发生）。
            seen.add(uid)
            out.append((m, False))
            continue
        # 把中心那条按 ts 插回它自己的位置（window 已按 ts 升序）
        ordered: list = []
        placed = False
        for w in neighbors:
            if not placed and _as_int(w.get("ts")) > _as_int(m.get("ts")):
                ordered.append(m)
                placed = True
            ordered.append(w)
        if not placed:
            ordered.append(m)
        for w in ordered:
            wu = w.get("uid")
            if not wu or wu in seen:
                continue
            seen.add(wu)
            out.append((w, wu != uid))          # 中心那条用命中自身的身份
    return out


#: 这些是"行为/寒暄"，不是提问 —— 查了也只会召回到无关条目
_NOT_QUESTION = ("戳一戳", "拍一拍", "拍了拍", "在吗", "在么", "干嘛呢", "哈喽", "hello", "hi")
#: 短查询下限：<= 3 字基本没有检索价值（「猪咪」「这是啥」），真要紧的短问句很少
_MIN_QUERY_CHARS = 4


def worth_retrieving(question: str) -> bool:

    t = (question or "").strip()
    # 🔴 唯一窄口（2026-10-03）：**3 字**且是「第 X 章/节/回/话」（「第三章」「第3章」）才放行 ——
    #    这类查询经 normalize_chapter_refs 归一后能直接命中 KB；其余 3 字（「在吗」「哈哈」「好的」）照旧不检索。
    if len(t) < _MIN_QUERY_CHARS and not (len(t) == 3 and _CHAPTER_RE.search(t)):
        return False
    if len(t) <= 8 and any(w in t.lower() for w in _NOT_QUESTION):
        return False
    return True


# ---------------------------------------------------------------- 追问补全（2026-10-03）
#: 出现这些词 = 这句话可能**依赖上一轮**（「那第三章呢」「他后来怎么了」「你再仔细看看呢」）。
#: 判据是**子串**（和 ai.block_trigger_words 一个套路）：宁可多补一句，也别漏掉追问。

#:   **呢 / 还有 / 继续 / 再说**。它们在中文里多是**语气词 / 普通连词**而不是指代
#:   （「白饭都给你了怎么能算打白工呢」「hhhc怎么还有鱼塘」「说正经的，假如我真的死了呢」），
#:   命中它们就补全 = 把上一轮的话题硬拖进本轮的检索 query。
#:   真·追问「还有呢」「继续」「再说说」都 **< 10 字**，靠下面的短句规则照样补得到。
#:   —— 单这一项就少补 23 条长消息（占 @机器人长消息 6.5%）。
_EXPAND_PRONOUNS = ("这", "那", "他", "她", "它", "然后", "后来",
                    "上面", "前面")

#: 正常提问 ≥10 字（「群规和暗号分别是什么」11 字）—— 这条线划在 10，正常短问句不被误补。
_EXPAND_SHORT_CHARS = 10
#: 🔴 2026-10-03 晚新增：**指代词分支的字数上限**（只卡上面 9 个指代词；短句分支不受它限制）。
#: 为什么：长句里的「这/那/他」通常是**正常行文**（诗、长文、自带实体的提问），不是指代上一轮。


#: 拼上一轮问句 = 跨话题把语义带偏（用户实报的 ② 号弱点）。

#:   · @机器人 且 >=10 字 = 355 条：改前触发 154(43.4%) -> 改后 117(33.0%)，相对 -24%；
#:   · 全部 >=10 字消息 = 667 条：改前 328(49.2%) -> 改后 226(33.9%)，相对 -31%。
#: 上限为什么取 40：30/40/50/60 四个值都测了 —— 30 更狠（29.9%，但会把中等长度的真追问也砍掉），
#: 50/60 相对 40 只多补 8/9 条、收窄几乎没作用。40 落在拐点上。
_EXPAND_PRONOUN_MAX = 40
#: 上一轮问句最多带这么多字（别把一整段提问塞进检索 query，把语义重心带偏）
_EXPAND_PREV_MAX = 60


def recent_user_texts(history) -> list[str]:
    r"""对话历史 -> 只要**用户**问句（机器人自己的回复**绝不**进来）。

    为什么单独一个函数：补全用的历史必须**逐条筛 role**。踩过的坑：机器人自己的错误回复被
    回灌进检索 -> 「蓝星遥在云桥镇」这种它自己编的话被当成用户说的，越补越错。

    条目形状是 bot.py 写的 {"role": "user"/"assistant", "content": "说话人：问题"} ——
    「说话人：」是系统拼的前缀（不是用户写的内容），去掉再进检索；没有「：」就整条留。
    """
    return [str(m.get("content") or "").split("：", 1)[-1]
            for m in (history or []) if isinstance(m, dict) and m.get("role") == "user"]


def expand_query(current: str, recent_user_msgs: list[str]) -> str:
    r"""追问补全（纯函数）：当前句是**追问**时，把**上一轮用户问句**拼在前面，当前句保持在后。

    规则（就四条，别的什么都不做）：
      · 当前句**不满足下面任一条** -> **原样返回**（= 正常提问，检索 query 一个字都不改）：
          a) 短于 _EXPAND_SHORT_CHARS(10)                       —— 短追问
          b) **不超过** _EXPAND_PRONOUN_MAX(40) **且含指代词**   —— 中短句里的「这/那/他」
        （b 的字数上限是 2026-10-03 晚加的：长句里的指代词是正常行文，不是指代上一轮）
      · 命中 a 或 b = 追问 -> `上一轮用户问句 + " " + 当前句`（**当前句在后**，它才是语义主体）
      · 没有历史 / 历史里没用户问句 / 上一句就是当前句 -> 原样返回（不硬编）
      · 上一轮问句只取最近一条非空的，且**截到 _EXPAND_PREV_MAX 字**

    ⚠️ 调用约定（别在别处破）：
      · **只喂向量腿**补召回；字面腿 + `store._kb_lock_hit` 锁头判据**仍只用当前句**
        （扩展部分不许参与锁头，否则上一轮的问句能把条目锁到最前）；
      · 历史必须来自 `recent_user_texts()`（只有用户说的），绝不能带上机器人自己的回复。
    """
    cur = str(current or "").strip()
    if not cur:
        return current                                # 空句：原样
    prev = ""
    for m in reversed(list(recent_user_msgs or [])):  # 取**最近**一条非空用户问句
        t = str(m or "").strip()
        if t:
            prev = t[:_EXPAND_PREV_MAX]
            break
    if not prev or cur.startswith(prev):
        return current                                # 没得补 / 上一句和当前句是同一句 -> 不动
    # 追问 = 短句（< _EXPAND_SHORT_CHARS）**或** 「够短的句子里出现指代词」。
    # 🔴 指代词分支有**字数上限**（_EXPAND_PRONOUN_MAX）：长句里的「这/那/他」是正常行文，
    #    不是指代上一轮 —— 那类句子一律原样返回（返回的是**同一个对象**，调用方可以 is 判等）。
    if len(cur) >= _EXPAND_SHORT_CHARS and not (
            len(cur) <= _EXPAND_PRONOUN_MAX
            and any(w in cur for w in _EXPAND_PRONOUNS)):
        return current                                # 正常提问：一个字都不改
    return prev + " " + cur


# ---------------------------------------------------------------- 章号归一化（2026-10-03）

_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100}
_CN_NUM = "零〇一二两三四五六七八九十百"
#: 🔴 **只在「第 X 章/节/回/话」这个封闭模式里转**（2026-10-03）：
#:   · 必须先有「第」——「三国」「一木惊堂」「一心」前面没有「第」，一个字符都不动；
#:   · X 只允许阿拉伯数字或汉字数字（支持 三 / 十三 / 二十三 / 一百零三）；
#:   · 后面必须紧跟 章/节/回/话；

#:     章回体的「第一回」，被改写成「第01回合」。
#:   · X 里允许夹空格（「第 03 章」「第 三 章」）—— 解析前统一把空格去掉。
_CHAPTER_RE = re.compile(
    "第\\s*([0-9" + _CN_NUM + "][0-9" + _CN_NUM + "\\s]{0,10})([章节回话])(?![合])")


def _chapter_number(raw: str):
    """「三」/「十三」/「二十三」/「一百零三」/「03」/「36」-> int；解析不了返回 None。"""
    s = "".join(str(raw or "").split())          # 去掉「第 三 章」这种中间空格
    if not s:
        return None
    if s.isdigit():
        return int(s)
    total, cur = 0, 0
    for ch in s:
        if ch in _CN_DIGITS:
            cur = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            total += (cur or 1) * unit           # 「十三」= 十(1×10) + 三；「二十三」= 2×10 + 3
            cur = 0
        else:
            return None                          # 出现非数字字符 -> 不猜，原样返回
    return total + cur


def normalize_chapter_refs(query: str) -> str:

    s = str(query or "")
    if not s or "第" not in s:
        return s

    def _sub(m):
        n = _chapter_number(m.group(1))
        if n is None:
            return m.group(0)                    # 解析不了 -> 原样（绝不猜）
        num = "%02d" % n if 0 <= n < 100 else str(n)
        return "第" + num + m.group(2)

    return _CHAPTER_RE.sub(_sub, s)


# ---------------------------------------------------------------- 原始上下文检索 trace（task-24）
# 只读 trace：不改检索/排序/注入；正文一律 bounded snippet（<=180 字），不复制整段原文。
_TRACE_SNIPPET_CHARS = 180


def _trace_snippet(text, limit: int = _TRACE_SNIPPET_CHARS) -> str:
    """trace 用短摘要：拍平空白、XML 消息压成标签，再截到上限。"""
    t = _WS_RE.sub(" ", str(text or "")).strip()
    label = _xml_msg_label(t)
    if label:
        return label[:max(0, int(limit))]
    return t[:max(0, int(limit))]


def _trace_recent(m: dict) -> dict:
    return {
        "uid": str(m.get("uid") or ""),
        "ts": _as_int(m.get("ts")),
        "speaker": str(m.get("speaker") or m.get("sender") or "").strip(),
        "snippet": _trace_snippet(m.get("content")),
    }


def _trace_candidate(m: dict, rank: int, score: float, source: str) -> dict:
    return {
        "uid": str(m.get("uid") or ""),
        "ts": _as_int(m.get("ts")),
        "speaker": str(m.get("speaker") or m.get("sender") or "").strip(),
        "rank": int(rank),
        "score": round(float(score), 6),
        "sources": [str(source)],
        "snippet": _trace_snippet(m.get("content")),
    }


def _trace_rrf(pools: list) -> tuple[dict, dict]:
    """重算 RRF 贡献（只读，不参与选行）：uid -> 分数 / 来源列表。"""
    totals: dict = {}
    sources: dict = {}
    for source, pool in (pools or []):
        for rank, m in enumerate(pool or []):
            if not isinstance(m, dict):
                continue
            uid = str(m.get("uid") or "")
            if not uid:
                continue
            totals[uid] = totals.get(uid, 0.0) + 1.0 / (_RRF_K + rank + 1)
            bucket = sources.setdefault(uid, [])
            if source not in bucket:
                bucket.append(source)
    return totals, sources


def _trace_candidates(pools: list, exact: list | None = None) -> dict:
    out: dict = {"gram": [], "vector": [], "exact": [], "mention": []}
    for source, pool in (pools or []):
        out.setdefault(source, [])
        for rank, m in enumerate(pool or [], 1):
            if not isinstance(m, dict) or not m.get("uid"):
                continue
            out[source].append(_trace_candidate(
                m, rank, 1.0 / (_RRF_K + rank + 1), source))
    for rank, m in enumerate(exact or [], 1):
        if not isinstance(m, dict) or not m.get("uid"):
            continue
        out["exact"].append(_trace_candidate(
            m, rank, _EXACT_MATCH_BOOST, "exact"))
    return out


def _trace_selected(hits: list, totals: dict, sources: dict,
                    exact_uids: set | None = None) -> list:
    exact_uids = exact_uids or set()
    out: list = []
    for rank, m in enumerate(hits or [], 1):
        if not isinstance(m, dict):
            continue
        uid = str(m.get("uid") or "")
        src = list(sources.get(uid) or [])
        score = float(totals.get(uid, 0.0))
        if uid in exact_uids:
            if "exact" not in src:
                src.append("exact")
            score += _EXACT_MATCH_BOOST
        out.append({
            "uid": uid,
            "ts": _as_int(m.get("ts")),
            "speaker": str(m.get("speaker") or m.get("sender") or "").strip(),
            "rank": int(rank),
            "score": round(score, 6),
            "sources": src,
            "snippet": _trace_snippet(m.get("content")),
        })
    return out


def _new_context_trace(*, question: str, group_id: str, recent_n: int,
                       hit_n: int, hit_max_chars: int, vector: bool) -> dict:
    """context scope trace 的初始形状（键与 contract.CONTEXT_TRACE_KEYS 对齐）。"""
    return {
        "query": str(question or ""),
        "scope": "context",
        "stage": "context_retrieval",
        "invoked_by": "system",
        "group_id": str(group_id or ""),
        "strategy": "hybrid" if vector else "gram",
        "recent_n": int(recent_n),
        "hit_n": int(hit_n),
        "hit_max_chars": int(hit_max_chars),
        "budget": {"hit_n": int(hit_n), "hit_max_chars": int(hit_max_chars)},
        "vector": bool(vector),
        "recent": [],
        "candidates": {"gram": [], "vector": [], "exact": [], "mention": []},
        "selected": [],
        "dropped": [],
        "injection": {"chars": 0, "sections": {"recent": 0, "hits": 0, "kb": 0}},
        "degraded": False,
        "error_code": "",
    }


def build_context(store, group_id: str, question: str, *,
                  recent_n: int = 30, hit_n: int = 12,
                  kb: str = "", bot_names: list[str] | None = None,
                  member_names: dict[str, str] | None = None,
                  vector_search=None,
                  hit_max_chars: int = _HIT_MAX_CHARS,
                  keep_full_uids: set | None = None,
                  return_full: bool = False,
                  return_trace: bool = False):

    parts: list[str] = []
    names = [str(n).strip() for n in (bot_names or []) if str(n).strip()]
    bot_set = set(names)

    recent_n = _as_int(recent_n)
    hit_n = _as_int(hit_n)
    # 🔴 task-129：**紧邻上文**的 uid 集合 —— 这些消息**完整带上**（不截断）。
    #    由调用方（bot.py）算好：提问人自己刚发的、紧邻的那 1-2 条（见 pick_adjacent_full_text）。
    #    ⚠️ 空集合 = 行为与以前**逐字一致**（普通情况不受影响）。
    keep_uids = {str(u) for u in (keep_full_uids or set()) if u}

    # 只读 trace：默认返回值不受影响；正文一律 bounded snippet（task-24）
    trace = _new_context_trace(
        question=question, group_id=group_id, recent_n=recent_n,
        hit_n=hit_n, hit_max_chars=hit_max_chars,
        vector=vector_search is not None)

    # ---------- ① 最近的聊天（背景） ----------
    recent: list[dict] = []
    if recent_n > 0:
        recent = [m for m in _safe_list(store, "recent", group_id, recent_n)
                  if isinstance(m, dict)]
    lines = [ln for ln in (_fmt(m, bot_set,
                               keep_full=str(m.get("uid") or "") in keep_uids)
                           for m in recent) if ln]
    trace["recent"] = [_trace_recent(m) for m in recent]
    if lines:
        head = ("【第一部分 · 群里最近的聊天（按时间顺序）】\n"
                "说明：这只是背景，可能和你没关系；不要为了接话硬扯这些内容。")
        _recent_part = head + "\n" + "\n".join(lines)
        parts.append(_recent_part)
        trace["injection"]["sections"]["recent"] = len(_recent_part)

    # ---------- ② 与问题相关的历史（重点） ----------
    seen_uids = {m.get("uid") for m in recent if m.get("uid")}
    hits: list[dict] = []
    trace_pools: list = []
    exact_for_trace: list = []

    # 补强召回的检索词（两个信号，都是为了"问题本身切不出关键词"的情况）：
    #   信号① 问题里点到了机器人的名字 -> 用"名字本身"单独查一次。
    #     单字名字会被并进更长的 CJK 串（extract_terms('明你怎么看') = ['明你','么看']，
    #     里面没有「示例名」），不额外查一次就永远召不回「今天明在群里冒泡了吗」。
    #   信号② 问题里没提机器人 -> 泛查一次"谁提到过你"（b说你蠢 与 机器人好蠢 零重叠）。
    mentioned = [n for n in names if n in question]
    hint = (" ".join(mentioned) if mentioned else " ".join(names)) if names else ""

    if hit_n > 0 and question:
        if vector_search is None:
            # ---------- 老路径（向后兼容：与不接向量时逐字一致，回归测试锁着） ----------
            gram_hits = [m for m in _search(store, group_id, question, hit_n, seen_uids)
                         if isinstance(m, dict)]
            hits = list(gram_hits)
            for m in hits:
                if m.get("uid"):
                    seen_uids.add(m["uid"])
            mention_added: list = []
            # 条件是 len(hits) < hit_n，**不能**收紧成 == 0：
            #   问题是"b说你蠢，今天天气真好"时，主检索会被"天气/真好"命中 d 那条，
            #   按 ==0 就完全不补强，b/c 反而全丢。
            if len(hits) < hit_n and hint:
                extra = [m for m in _search(store, group_id, hint, hit_n, seen_uids)
                         if isinstance(m, dict)]
                # ⚠️ 不要按 ts 倒序重排：store.search 已按相关度排好（缺陷 2 就是这么来的）
                for m in extra:
                    if len(hits) >= hit_n:
                        break
                    uid = m.get("uid")
                    if uid in seen_uids:
                        continue
                    if uid:
                        seen_uids.add(uid)
                    hits.append(m)
                    mention_added.append(m)
            trace_pools = [("gram", gram_hits), ("mention", mention_added)]
        else:
            # ---------- 混合路径：三路候选池 -> RRF 融合 ----------
            # ① 主检索 2-gram   ② 主检索 向量（问题有语义，向量在这一路才是有效的）
            main_gram = [m for m in _search(store, group_id, question, _RRF_POOL, seen_uids)
                         if isinstance(m, dict)]
            main_vec = _vector_hits(vector_search, group_id, question, _RRF_POOL, seen_uids)
            pools = [main_gram, main_vec]
            # ③ 精确池（task-52 ②）：整串子串命中的消息。它的结果**不加进 pools**
            #    （这些消息必然已被 2-gram 路召回），只把 uid 交给 _rrf_merge 做加分 ——
            #    这样既能让「原文提问」稳进第一，又不改变候选集合本身（对 80% 基线最小扰动）。
            exact = _exact_hits(store, group_id, question, _RRF_POOL, seen_uids)
            exact_uids = {m.get("uid") for m in exact if m.get("uid")}
            trace_pools = [("gram", main_gram), ("vector", main_vec)]
            exact_for_trace = exact
            # ④ 补强召回那一路**永远参与融合**，不能被向量那一路把名额占满而整条跳过
            #    （向量路每次都能凑满 30 条，老写法 len(hits)<hit_n 会被它填死，
            #      "谁提到过你"就整个失效了）。
            #    ⚠️ 这一路**只用 2-gram，不走向量**：它的检索词就是机器人名字本身，

            #    12 条 ② 区里能塞进 8 条无关内容，直接违反用户"该忽略的忽略"的要求。
            if hint:
                mention = [m for m in _search(store, group_id, hint, _RRF_POOL, seen_uids)
                           if isinstance(m, dict)]
                pools.append(mention)
                trace_pools.append(("mention", mention))
            hits = _rrf_merge(pools, hit_n, boost_uids=exact_uids)

    # 点名加权（可选）：问题里提到谁，就把谁的发言排到 ② 层前面。
    # 只做稳定排序 —— 同组内保持原来的相关度顺序，不会把无关的顶上来。
    if member_names and hits and question:
        focus: set[str] = set()
        for wxid, disp in member_names.items():
            disp = str(disp or "").strip()
            wx = str(wxid or "").strip()
            if not disp:
                continue
            if _name_hit(question, disp) or (wx and _name_hit(question, wx)):
                focus.add(disp)
                if wx:
                    focus.add(wx)
        if focus:
            hits.sort(key=lambda m: 0 if (str(m.get("speaker") or "") in focus
                                          or str(m.get("sender") or "") in focus) else 1)

    # trace：RRF 候选/选中（只读重算，不参与选行；老路径用同样形状记录）
    trace_totals, trace_sources = _trace_rrf(trace_pools)
    trace_exact_uids = {str(m.get("uid") or "") for m in exact_for_trace if m.get("uid")}
    trace["candidates"] = _trace_candidates(trace_pools, exact_for_trace)
    trace["selected"] = _trace_selected(hits, trace_totals, trace_sources,
                                        trace_exact_uids)

    # ② 层渲染：先按「命中 + 窗口回填」铺成行，再走字符预算（task-52 ③）。
    # ⚠️ 回填只在**混合路径**开（vector_search 不为 None）—— 老路径的 ② 层与旧算法
    #    **逐字一致**是写进 test_vector.py 的回归契约，不动它。
    if vector_search is not None:
        blocks = _backfill_blocks(store, group_id, hits)
    else:
        blocks = [(m, False) for m in hits if isinstance(m, dict)]
    rendered: list[tuple[str, bool, dict]] = []
    for m, is_ctx in blocks:
        ln = _fmt(m, bot_set, keep_full=str(m.get("uid") or "") in keep_uids)
        if ln:
            rendered.append((ln, is_ctx, m))

    def _used(items: list) -> int:
        return sum(len(ln) + 1 for ln, _, _ in items)

    # 字符预算：**上下文行是可选的、命中行不是**。
    # ⚠️ 不能简单地「从前往后累加、超了就 break」—— 上下文行排在命中行前面，

    #    所以超预算时从**后往前丢上下文**，命中行一条都不丢；实在只剩命中还超，才截尾。
    dropped_trace: list = []
    while rendered and _used(rendered) > hit_max_chars:
        drop = next((i for i in range(len(rendered) - 1, -1, -1) if rendered[i][1]), None)
        idx = len(rendered) - 1 if drop is None else drop
        _ln, _is_ctx, _m = rendered.pop(idx)
        dropped_trace.append({
            "uid": str(_m.get("uid") or ""),
            "reason": "budget",
            "is_context": bool(_is_ctx),
            "chars": len(_ln),
            "snippet": _trace_snippet(_m.get("content")),
        })
    trace["dropped"] = dropped_trace
    lines = [(_CONTEXT_PREFIX + ln) if is_ctx else ln for ln, is_ctx, _m in rendered]
    if len(rendered) < len(blocks):
        log.debug("② 层触到字符预算 %d：实际注入 %d 条（候选 %d 条），丢的是上下文行",
                  hit_max_chars, len(rendered), len(blocks))
    if lines:
        head = ("【第二部分 · 和当前问题相关的历史记录（按相关度排序，优先参考；"
                "其中可能包含群里最近提到你的话）】")
        ctx_n = sum(1 for _, is_ctx, _m in rendered if is_ctx)
        if ctx_n:
            # 只在实际回填了上下文时追加说明：老路径没有上下文行，head 保持逐字不变
            head += (f"（带 · 的 {ctx_n} 条是命中消息的前后文，只为补上下文，"
                     f"不必逐条回应）")
        tail = "（以上才是和问题有关的历史；无关就不要硬扯）"
        _hits_part = head + "\n" + "\n".join(lines) + "\n" + tail
        parts.append(_hits_part)
        trace["injection"]["sections"]["hits"] = len(_hits_part)

    # ---------- ③ 知识库 ----------
    kb_text = str(kb or "").strip()
    if kb_text:
        _kb_part = "【你记得的事】\n" + kb_text
        parts.append(_kb_part)
        trace["injection"]["sections"]["kb"] = len(_kb_part)

    text = "\n\n".join(parts)
    trace["injection"]["chars"] = len(text)
    if not return_full:
        if return_trace:
            return text, trace
        return text
    # 2026-10-31：额外产出一份**不截断**的上下文，只给 prompt 记录/网页查看用；
    # 模型实际收到的仍是上面的预算内文本。
    full_parts: list[str] = []
    _frecent = [ln for ln in (_fmt(m, bot_set, full=True) for m in recent) if ln]
    if _frecent:
        full_parts.append("【第一部分 · 群里最近的聊天（按时间顺序）】\n"
                          "说明：这只是背景，可能和你没关系；不要为了接话硬扯这些内容。\n"
                          + "\n".join(_frecent))
    _fhits = []
    for m in hits:
        if isinstance(m, dict):
            _ln = _fmt(m, bot_set, full=True)
            if _ln:
                _fhits.append(_ln)
    if _fhits:
        full_parts.append("【第二部分 · 和当前问题相关的历史记录（按相关度排序，优先参考）】\n"
                          + "\n".join(_fhits)
                          + "\n（以上才是和问题有关的历史；无关就不要硬扯）")
    if kb_text:
        full_parts.append("【你记得的事】\n" + kb_text)
    full_text = "\n\n".join(full_parts)
    trace["injection"]["full_chars"] = len(full_text)
    if return_trace:
        return text, full_text, trace
    return text, full_text


def _kb_render_meta(rows: list[dict], max_chars: int,
                    max_item_chars: int | None) -> dict:
    r"""算出这次 render_kb 的**命中明细**（task-153：日志里的 kb_hits / kb_dropped / kb_dropped_ids）。

    返回 {"hits": [...], "dropped": N, "dropped_ids": [...], "dropped_items": [...]}：
      · rank 从 **1** 计 = 渲染顺序（就是模型看到的那一份顺序）；
      · chars = 这次**真正注入**的正文字数（被单条上限截断后）；
      · truncated = 走了单条上限截断；dropped = 撞总预算被**整块**丢掉的条数。
    ⚠️ **不存正文**（前端点进去现拉）；**不进 prompt**（不占 token）。
    ⚠️ 这里把 render_kb 的「块拼装 + 预算」规则**照抄了一遍** —— 改那边必须同步改这里，否则明细和实际注入会对不上。
    """
    hits: list[dict] = []
    dropped: list = []
    used = 0
    cap = int(max_item_chars) if max_item_chars else 0
    for r in (rows or []):
        if not isinstance(r, dict):
            continue
        cat = str(r.get("category") or "").strip()
        title = str(r.get("title") or "").strip()
        label = " · ".join(x for x in (cat, title) if x) or "你记得的"
        body = str(r.get("content") or "").strip()
        cut = bool(cap and len(body) > cap)
        if cut:
            body = body[:cap]
        block = f"[{label}] {body}"
        tags = str(r.get("tags") or "").strip()
        if tags:
            block += f"（标签：{tags}）"
        if cut:
            block += f"（注：这条太长，只列了前 {cap} 字，是系统截断的）"
        if max_chars > 0 and used + len(block) > max_chars:
            # 同一个判据：丢**整块**。🔴 2026-10-04 连元数据一起记（只存 id 面板只能显示裸编号）
            dropped.append({"id": r.get("id"), "category": cat, "title": title, "chars": len(body),
                            "truncated": cut, "cos": r.get("_cos")})
            continue
        used += len(block)
        hits.append({"id": r.get("id"), "group_id": r.get("group_id"), "category": cat, "title": title,
                     "chars": len(body), "truncated": cut, "rank": len(hits) + 1,
                     # 🔴 cos/exact 只进记录、不进 prompt（模型看不到分数、token 不涨）
                     "cos": (round(float(r["_cos"]), 4) if r.get("_cos") is not None else None), "exact": bool(r.get("_exact"))})
    # 🔴 2026-10-04：把**这一轮实际用的总预算**也带出去 —— 面板「预算上限 N 字」原来写死 14000，

    _dids = [d.get("id") if isinstance(d, dict) else d for d in dropped]
    return {"hits": hits, "dropped": len(dropped),
            "dropped_ids": [i for i in _dids if i not in (None, "")],
            "dropped_items": [d for d in dropped if isinstance(d, dict)],
            "budget": int(max_chars or 0), "used": used}


def render_kb(rows: list[dict], max_chars: int = 3000, *, mark: bool = True,
              max_item_chars: int | None = None) -> str:
    """把 store.kb_search()/kb_list() 的行渲染成塞给 build_context(kb=...) 的文本。

    便利函数（非契约，可不用）：标题做来源标签，超过 max_chars 就截断，
    避免把 prompt 撑爆。

    🔴 task-150：`max_item_chars`（**默认 None = 行为逐字不变**）——
    单条超过它时**截断 + 标注**，而不是整块丢。
    为什么需要：炼库进来的《云帆纪行》正文条有 3600~4000 字，
    max_chars=3000 一撞就把**整块**丢掉 -> 问「第一章讲啥」时注入里**一个字正文都没有**，
    还挤掉了本来有用的短条。截断成 800 字后：正文开头能进去 + 能多放几条。
    ⚠️ 总预算 max_chars **仍然守**（截断只是让单条变小，不改总闸门）。
    """
    # 🔴 task-153：顺手把这次的**命中明细**写进口子（prompt 日志用）——**不改变任何输出**。
    if prompt_log.kb_hits_enabled():
        if mark:                                  # 画像/动态段传 False：不覆盖「检索明细」的记录
            KB_HITS.set(_kb_render_meta(rows, max_chars, max_item_chars))
    if not rows:
        return ""
    blocks: list[str] = []
    used = 0
    skipped = 0
    for r in rows:
        if not isinstance(r, dict):
            continue
        cat = str(r.get("category") or "").strip()
        title = str(r.get("title") or "").strip()
        label = " · ".join(x for x in (cat, title) if x) or "你记得的"
        body = str(r.get("content") or "").strip()
        tags = str(r.get("tags") or "").strip()
        cut = False
        if max_item_chars and len(body) > int(max_item_chars):
            body = body[:int(max_item_chars)]
            cut = True
        block = f"[{label}] {body}"
        if tags:
            block += f"（标签：{tags}）"
        if cut:
            # ⭐ 标注放在**块内**：模型看到的是「这条只列了前 N 字」，
            #    而不是「内容就这么短」（否则它会以为正文只有 800 字）
            block += f"（注：这条太长，只列了前 {int(max_item_chars)} 字，是系统截断的）"
        if max_chars > 0 and used + len(block) > max_chars:
            skipped += 1                      # 🔴 task-123：丢的是**整块**（不切半句），
            continue                          #    但要让模型知道"是省略，不是没有"
        blocks.append(block)
        used += len(block)
    out = "\n\n".join(blocks)
    # 🔴 task-123：知识库整块被预算丢掉时**明说**（否则模型会以为"这就是全部"）。
    #    只在真丢了的时候加 —— 正常情况逐字不变（不惊动现有断言）。
    if skipped and out:
        # 模型侧保持原有措辞（不为了管理台样式改动 prompt 字节）；
        # 管理台会识别这行并渲染成醒目的“系统省略”提示。
        out += (f"\n\n（注：还有 {skipped} 条相关知识因为长度预算没列出来，"
                f"是系统省略的，不是不存在）")
    return out

if __name__ == "__main__":  # 手动瞄一眼切词效果：python retrieve.py
    for s in ("旮旯给木是什么", "b说你蠢", "Python 脚本怎么写", "今天天气真好呀", "在吗"):
        print(f"{s!r} -> {extract_terms(s)}")
    print("score_text('机器人好蠢', extract_terms('机器人 说你蠢')):",
          score_text("机器人好蠢", extract_terms("机器人 说你蠢")))
    print("parse_markdown 自检:", parse_markdown("群成员", "## 成员丙\n- 外号：无\n\n正文段"))
