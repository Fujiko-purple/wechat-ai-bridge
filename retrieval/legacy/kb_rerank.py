# -*- coding: utf-8 -*-

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from legacy_paths import LEGACY_ROOT

os.environ.setdefault("USE_TF", "0")
os.environ.setdefault("TRANSFORMERS_NO_TF", "1")

log = logging.getLogger("kb_rerank")

#: 默认模型目录（相对本文件解析，不受 cwd 影响）—— 和 models/bge-small-zh-v1.5 并排
DEFAULT_MODEL_DIR = "models/bge-reranker-base"
DEFAULT_POOL = 30            # 候选池：召回 top 30 -> rerank -> 取 top_n(20)（config.yaml 同值）


#: 调用直接判超时并熔断，等于这个功能白装）。模型**加载**（~6s）不在这个预算里，见 preload()。
DEFAULT_TIMEOUT = 5.0

DEFAULT_DOC_CHARS = 384
DEFAULT_BATCH = 16

_lock = threading.Lock()
_cache: dict = {}            # model_dir -> CrossEncoder | None（None = 加载失败，别反复试）
_broken = [False]            # 进程级熔断：超时/异常过一次就不再尝试


# ---------------------------------------------------------------- 配置
def _as_bool(v, default=False) -> bool:
    if v is None:
        return bool(default)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on", "y", "t")
    return bool(v)


def _as_int(v, default: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return int(default)
    return n if n > 0 else int(default)


def _as_float(v, default: float) -> float:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return float(default)
    return n if n > 0 else float(default)


def enabled(cfg) -> bool:
    """开关：**默认 false**（ai.rerank 缺失/坏值 -> 关）。"""
    return _as_bool((cfg or {}).get("rerank"), False)


def resolve_model_dir(model_dir=None) -> Path:
    """相对路径优先按**本文件所在目录**解析（和 embed.resolve_model_dir 同一套）。"""
    raw = str(model_dir or DEFAULT_MODEL_DIR)
    p = Path(raw)
    if p.is_absolute():
        return p
    here = LEGACY_ROOT / raw
    return here if here.exists() else Path.cwd() / raw


def available(model_dir=None) -> bool:
    """模型在不在（只看权重文件，不加载、不抛异常）—— 和 embed.available 同一套判据。"""
    try:
        d = resolve_model_dir(model_dir)
    except Exception:                                       # noqa: BLE001
        return False
    if not d.is_dir():
        return False
    return any((d / f).exists() for f in ("model.safetensors", "pytorch_model.bin"))


def candidate_pool(cfg, top_n: int) -> int:
    """候选池大小：至少 top_n（否则等于没 rerank），默认 60。"""
    top_n = _as_int(top_n, 20)
    return max(top_n, _as_int((cfg or {}).get("rerank_pool"), DEFAULT_POOL))


# ---------------------------------------------------------------- 纯函数（可单测，不碰模型）
def doc_text(row: dict, chars: int = DEFAULT_DOC_CHARS) -> str:
    """一条知识 -> 喂给 cross-encoder 的文本 = 标题 + 正文前 N 字（按字符截）。"""
    if not isinstance(row, dict):
        return ""
    title = str(row.get("title") or "").strip()
    body = str(row.get("content") or "").strip()
    n = _as_int(chars, DEFAULT_DOC_CHARS)
    if len(body) > n:
        body = body[:n]
    return (title + " " + body).strip()


def rank_by_scores(rows: list, scores, top_n: int) -> list[dict]:
    """把候选按分数**降序稳定**排好，取前 top_n（纯函数，好单测）。

    · scores 长度对不上 / 有 None / 空 -> **原样返回 rows[:top_n]**（这次不重排，不是报错）
    · 分数打平 -> 保持**原来的召回顺序**（stable sort），别让同分项随机翻
    · 只截取，不新增：返回值永远是 rows 的子序列（**不新增召回**）
    """
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    top_n = _as_int(top_n, 20)
    if not rows:
        return []
    if not scores or len(scores) != len(rows) or any(s is None for s in scores):
        return rows[:top_n]
    order = sorted(range(len(rows)), key=lambda i: (-float(scores[i]), i))
    return [rows[i] for i in order[:top_n]]


# ---------------------------------------------------------------- 模型（懒加载 + 缓存）
def _load(model_dir=None):
    """加载 CrossEncoder（同一模型只加载一次）。失败 -> 缓存 None 并返回 None。"""
    key = str(resolve_model_dir(model_dir))
    with _lock:
        if key in _cache:
            return _cache[key]
        try:
            from sentence_transformers import CrossEncoder      # noqa: PLC0415
            m = CrossEncoder(key, device="cpu", max_length=512)
            log.info("🔁 reranker 已加载：%s", key)
            _cache[key] = m
        except Exception as e:                                  # noqa: BLE001
            log.warning("reranker 加载失败（本次起知识库不重排）：%s", e)
            _cache[key] = None
        return _cache[key]


def preload(cfg=None) -> bool:
    """把模型**提前**加载好（可选）。第一次用到 reranker 的进程会为加载付 ~6s（CPU/1GB 权重）。

    调用方（bot 启动流程 / 一次性脚本）可以在空闲时调它，把这份开销从"第一条群消息"挪走。
    失败返回 False（静默，不影响任何东西）。
    """
    model_dir = (cfg or {}).get("rerank_model") or DEFAULT_MODEL_DIR
    if not available(model_dir):
        return False
    return _load(model_dir) is not None


def clear_cache() -> None:
    """释放缓存的模型 / 熔断状态（测试用）。"""
    with _lock:
        _cache.clear()
        _broken[0] = False


def score_rows(scorer, query: str, docs: list, timeout: float,
               batch: int = DEFAULT_BATCH):
    """在**独立线程**里打分，超过 timeout 就放弃（返回 None）。

    为什么要线程：CrossEncoder.predict 没有超时参数，跑起来就拦不住；而这里**必须**能拦
    （用户明确：绝不能让回复慢到不可用）。超时后线程是 daemon，不会拖住进程退出。
    """
    box = {}

    def _work():
        try:
            box["s"] = [float(x) for x in scorer.predict([[query, d] for d in docs],
                                                         batch_size=batch)]
        except Exception as e:                                  # noqa: BLE001
            box["e"] = e

    t = threading.Thread(target=_work, daemon=True)
    t.start()
    t.join(float(timeout))
    if t.is_alive():
        return None                                             # 超时：本次放弃
    if "e" in box:
        raise box["e"]
    return box.get("s")


# ---------------------------------------------------------------- 对外的两个入口
def apply(rows: list, query: str, cfg, top_n: int) -> list[dict]:
    """给**已经召回好的**候选重新排序，返回前 top_n（任何问题都回落到原排序）。"""
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    top_n = _as_int(top_n, 20)
    if len(rows) <= 1 or _broken[0]:
        return rows[:top_n]
    model_dir = (cfg or {}).get("rerank_model") or DEFAULT_MODEL_DIR
    if not available(model_dir):
        return rows[:top_n]                                     # 模型不在：静默不重排（不报错）
    sc = _load(model_dir)
    if sc is None:
        _broken[0] = True
        return rows[:top_n]
    docs = [doc_text(r, _as_int((cfg or {}).get("rerank_doc_chars"), DEFAULT_DOC_CHARS))
            for r in rows]
    t0 = time.time()
    try:
        scores = score_rows(sc, str(query or ""), docs,
                            _as_float((cfg or {}).get("rerank_timeout"), DEFAULT_TIMEOUT))
    except Exception as e:                                      # noqa: BLE001
        _broken[0] = True
        log.warning("rerank 打分失败（本次熔断，退回原排序）：%s", e)
        return rows[:top_n]
    if scores is None:
        _broken[0] = True
        log.warning("rerank 打分超时（本次熔断，退回原排序）：>%.1fs",
                    _as_float((cfg or {}).get("rerank_timeout"), DEFAULT_TIMEOUT))
        return rows[:top_n]
    log.debug("rerank 完成：%d 条 / %.0f ms", len(rows), (time.time() - t0) * 1000)
    return rank_by_scores(rows, scores, top_n)


def search(store, query: str, recall: str, top_n: int, group_id: str,
           query_vec, model: str = "", cfg=None) -> list[dict]:
    """`brain.kb_retrieve` 的唯一入口：**关闭时与老调用逐字一致**。

    关：store.kb_search_hybrid(query, limit=top_n, group_id=..., query_vec=..., model=...)
    开：同样的调用但 limit 放大到 ai.rerank_pool -> apply() 重排 -> 取 top_n
    """
    if not enabled(cfg):
        return store.kb_search_hybrid(query, limit=top_n, group_id=group_id,
                                      query_vec=query_vec, model=model)
    pool = candidate_pool(cfg, top_n)
    rows = store.kb_search_hybrid(query, limit=pool, group_id=group_id,
                                  query_vec=query_vec, model=model)
    return apply(rows, recall or query, cfg, top_n)
