# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

try:                                    # Windows 控制台默认 GBK，中文会炸
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:                       # noqa: BLE001
    pass

from prompts import prompt_log                                   # noqa: E402
from retrieval import (KINDS, build_retriever, reset_config_cache,  # noqa: E402
                       resolve_kind)
from retrieval import legacy_adapter                              # noqa: E402
from retrieval.contract import (ITEM_KEYS, PLAN_KEYS, SCOPE_CONTEXT,  # noqa: E402
                                SCOPE_KB, RetrieveRequest, RetrieveResult,
                                Retriever)
from retrieval.legacy import kb_plan, retrieve                    # noqa: E402
from llm.brain import Brain                                       # noqa: E402

RESULTS = {"pass": 0, "fail": 0}
FAILS: list[str] = []


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        FAILS.append(msg)
        print("  [FAIL] " + msg)
    return bool(cond)


def same(a, b, msg):
    good = a == b
    ok(good, msg)
    if not good:
        print("        left  = %r" % (a,))
        print("        right = %r" % (b,))
    return good


def sha(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ 假数据
GID = "demo@chatroom"
PLAN_NORMAL = '{"need": true, "queries": ["云帆纪行", "蓝星遥 林舟远"]}'
PLAN_FALSE = '{"need": false, "queries": []}'


def _row(rid, category, title, content, tags="", group_id=""):
    return {
        "id": rid, "group_id": group_id, "category": category, "title": title,
        "content": content, "tags": tags, "source": "test", "enabled": True,
        "created_at": 0, "updated_at": 0,
    }


def make_rows():
    rows = [
        _row(101, "作品设定", "云帆纪行 · 人物",
             "蓝星遥是《云帆纪行》的主角，林舟远是他的师兄；两人在第三章重逢。", "云帆纪行,人物"),
        _row(102, "作品设定", "云帆纪行 · 第一章",
             "第一章：蓝星遥离开云桥镇，路上遇到林舟远。", "云帆纪行,第01章"),
        _row(103, "作品设定", "云帆纪行 · 第三章",
             "第三章：云桥镇下雪，蓝星遥与林舟远谈感情线。", "云帆纪行,第03章"),
        _row(104, "作品设定", "云帆纪行 · 修炼设定",
             "修炼体系分九境，蓝星遥目前第七境。", "云帆纪行,设定"),
        _row(105, "群里的梗", "串题", "串题的意思是把两道题串在一起答。", "梗"),
        _row(106, "群成员", "成员丙", "成员丙，群友，喜欢发长诗；外号桦桦。", "", GID),
        _row(107, "赛事", "EDG 战队", "EDG.M 是 KPL 战队，拿过冠军。", "EDG,KPL"),
        _row(108, "作品设定", "云帆纪行 · 结局",
             "结局：蓝星遥把剑留在云桥镇，独自离开。", "云帆纪行,结局"),
        _row(109, "作品设定", "云帆纪行 · 番外",
             "番外：蓝星遥小时候在云桥镇长大。", "云帆纪行,番外"),
        _row(110, "作品设定", "云帆纪行 · 人物志",
             "人物志：林舟远与木遥是旧识，周川掌刑律。", "云帆纪行,人物志"),
        _row(111, "作品设定", "云帆纪行 · 第四章",
             "第四章：周川出场，清风在旁观战。", "云帆纪行,第04章"),
    ]
    # 60 条填充：确保 kb_list 数量 > top_n（默认 60），
    # 否则 load_knowledge 的「小库全给」兜底会把整库塞进来，覆盖掉要验证的分支。
    for i in range(60):
        rows.append(_row(200 + i, "填充", "填充锌镉-%03d" % i,
                         "锌镉铋锑占位条目，不含任何检索词。"))
    return rows


class FakeStore:
    """只实现旧检索用到的那几个方法（形状与 storage.store 的冻结契约一致）。"""

    def __init__(self, rows=None, msgs=None):
        self.rows = [dict(r) for r in (rows if rows is not None else make_rows())]
        self.msgs = [dict(m) for m in (msgs or [])]
        self.calls: list[str] = []

    # ---- 知识库 ----
    def kb_clean_query(self, query):
        return " ".join(str(query or "").split())

    def kb_list(self, group_id="", category=None, enabled_only=False):
        out = [dict(r) for r in self.rows
               if (not enabled_only or r.get("enabled", True))]
        gid = str(group_id or "")
        if gid:
            out = [r for r in out if (r.get("group_id") or "") in ("", gid)]
        else:
            out = [r for r in out if not (r.get("group_id") or "")]
        if category is not None:
            out = [r for r in out if r.get("category") == category]
        out.sort(key=lambda r: (r.get("category") or "", r.get("id") or 0))
        return out

    def kb_search(self, query, limit=20, group_id="", enabled_only=True):
        rows = self.kb_list(group_id=group_id, enabled_only=enabled_only)
        terms = retrieve.extract_terms(query)
        if not terms:
            return []
        scored = retrieve.kb_literal_scores(rows, terms, query)
        return [r for _, _, r in scored[:max(0, int(limit))]]

    def kb_search_hybrid(self, query, limit=20, group_id="", query_vec=None,
                         enabled_only=True, model="", **kw):
        self.calls.append("kb_search_hybrid")
        rows = self.kb_search(query, limit=limit, group_id=group_id,
                              enabled_only=enabled_only)
        # 模拟 store.kb_marks.attach 的旁路标记（_cos/_exact）：分数下限与「精确锁定豁免」

        q = self.kb_clean_query(query)
        out = []
        for i, r in enumerate(rows):
            rr = dict(r)
            blob = " ".join(str(rr.get(k) or "") for k in ("title", "tags", "content"))
            rr["_cos"] = max(0.0, 0.99 - 0.01 * i)
            rr["_exact"] = bool(q) and q in blob
            out.append(rr)
        return out

    def kb_by_uids(self, uids, enabled_only=True):
        ids = []
        for u in (uids or []):
            s = str(u or "").strip()
            if s.startswith("kb:"):
                s = s[3:]
            try:
                ids.append(int(s))
            except (TypeError, ValueError):
                continue
        got = {r["id"]: r for r in self.rows
               if int(r["id"]) in ids and (not enabled_only or r.get("enabled"))}
        out, seen = [], set()
        for i in ids:
            if i in got and i not in seen:
                seen.add(i)
                out.append(dict(got[i]))
        return out

    # ---- 消息（scope=context 用） ----
    def recent(self, group_id, n=30):
        rows = [m for m in self.msgs if m.get("group_id", group_id) == group_id]
        rows.sort(key=lambda m: (int(m.get("ts") or 0), str(m.get("uid") or "")))
        return rows[-max(0, int(n)):] if n else []

    def search(self, group_id, query, limit=20, exclude_uids=None):
        terms = retrieve.extract_terms(query)
        excl = {str(x) for x in (exclude_uids or ())}
        scored = []
        for m in self.msgs:
            if m.get("group_id", group_id) != group_id or str(m.get("uid")) in excl:
                continue
            s = sum(len(t) for t in terms if t in str(m.get("content") or ""))
            if s > 0:
                scored.append((s, str(m.get("uid") or ""), m))
        scored.sort(key=lambda x: (-x[0], x[1]))
        return [dict(m) for _, _, m in scored[:max(0, int(limit))]]


class FakeBrain(Brain):
    """真 Brain.load_knowledge / focus_rows，但 store / 向量 / 画像全换成假数据。

    ⚠️ **不调 Brain.__init__**（它会建 OpenAI client、读账号目录）—— 只补
    load_knowledge 真正会碰到的属性，保证跑的是**旧代码本体**而不是复制品。
    """

    def __init__(self, store, cfg, top_n=60, max_chars=7000):
        self.store = store
        self._cfg = dict(cfg)
        self.kb_top_n = int(top_n)
        self.kb_max_chars = int(max_chars)
        self._kb_model = "fake-embed"

    def _kb_query_vec(self, query):
        return None                      # 假数据不加载向量模型（纯字面腿）

    def kb_retrieve(self, query, top_n, group_id="", recent_users=None, kb_queries=None):
        # 与 llm/brain.py::kb_retrieve **同序**，只把向量腿固定成 None
        q = retrieve.normalize_chapter_refs(self.store.kb_clean_query(query))
        recall = retrieve.expand_query(q, recent_users) if recent_users else q
        return kb_plan.search_dual(self, q, recall, top_n, group_id, None, kb_queries)

    def mentioned_names(self, text, group_id=""):
        return []

    def member_profiles(self, group_id=""):
        return {}

    def member_digests(self, group_id=""):
        return {}

    def block_retrieve(self, query, group_id=""):
        return ""

    def _load_knowledge_from_files(self, query, top_n):
        return "[FILE-FALLBACK]"


class PatchedLegacy:
    """把旧链路里会碰网络/真库/真配置的三个口子换掉（用完恢复）。"""

    def __init__(self, plan_json=PLAN_NORMAL, fail=False):
        self.plan_json = plan_json
        self.fail = fail
        self.ask_calls = 0
        self._saved = {}

    async def _ask(self, messages, cfg):
        self.ask_calls += 1
        assert isinstance(messages, list) and messages, "规划器输入为空"
        if self.fail:
            raise RuntimeError("假规划器故障")
        return self.plan_json

    def __enter__(self):
        self._saved = {
            "_ask": kb_plan._ask,
            "_endpoint": kb_plan._endpoint,
            "_provider_label": kb_plan._provider_label,
            "_record_usage": kb_plan._record_usage,
        }
        kb_plan._ask = self._ask
        kb_plan._endpoint = lambda cfg: ("http://fake.local", "sk-fake", "fake-plan-model")
        kb_plan._provider_label = lambda cfg: "fake-provider"
        kb_plan._record_usage = lambda *a, **kw: None    # 绝不开生产库
        return self

    def __exit__(self, *exc):
        for k, v in self._saved.items():
            setattr(kb_plan, k, v)
        return False


def clear_ctx():
    prompt_log.KB_HITS.set(None)
    prompt_log.KB_PLAN.set(None)


CFG_ON = {"kb_plan": True, "kb_coarse": True, "expand_query": True,
          "kb_min_cos": 0, "retrieval": {"impl": "legacy"}}
CFG_OFF = dict(CFG_ON, kb_plan=False)
CFG_GATE = dict(CFG_ON, kb_plan_gate="need")


# ------------------------------------------------------------------ 运行器
async def run_direct(question, cfg, *, history=None, summary="", top_n=60,
                     plan_json=PLAN_NORMAL, fail=False):
    """直接调旧函数（= 改造前的调用方式），返回文本 + 两个旁路记录口。"""
    store = FakeStore()
    brain = FakeBrain(store, cfg, top_n=top_n)
    clear_ctx()
    with PatchedLegacy(plan_json=plan_json, fail=fail) as patched:
        text = await kb_plan.plan_and_load(
            brain, question, group_id=GID, speaker="成员丙",
            history=history, summary=summary)
        bp = prompt_log.KB_PLAN.get()
        bh = prompt_log.KB_HITS.get()
    return {"text": str(text or ""), "brain": brain, "store": store,
            "bp": dict(bp) if isinstance(bp, dict) else None,
            "bh": dict(bh) if isinstance(bh, dict) else None,
            "ask_calls": patched.ask_calls}


async def run_adapter(question, cfg, *, top_k=0, history=None, summary="",
                      plan_json=PLAN_NORMAL, fail=False, top_n=60):
    """走 legacy adapter（= 改造后的调用方式）。"""
    store = FakeStore()
    brain = FakeBrain(store, cfg, top_n=top_n)
    clear_ctx()
    with PatchedLegacy(plan_json=plan_json, fail=fail) as patched:
        retriever = build_retriever(brain=brain, cfg=cfg)
        res = await retriever.retrieve(RetrieveRequest(
            query=question, group_id=GID, speaker="成员丙", top_k=top_k,
            history=history, summary=summary))
    return {"res": res, "brain": brain, "store": store, "ask_calls": patched.ask_calls}


async def compare_scene(name, question, cfg, *, history=None, summary="",
                        top_k=0, plan_json=PLAN_NORMAL, fail=False):
    """对照：adapter vs 直接调旧函数（文本逐字节 + plan 映射 + items 顺序）。"""
    d = await run_direct(question, cfg, history=history, summary=summary,
                         plan_json=plan_json, fail=fail)
    a = await run_adapter(question, cfg, top_k=top_k, history=history,
                          summary=summary, plan_json=plan_json, fail=fail)
    res = a["res"]
    tag = "[%s]" % name
    same(res.text, d["text"], "%s 注入文本逐字节一致（sha=%s）" % (tag, sha(d["text"])[:12]))
    ok(isinstance(res, RetrieveResult), "%s 返回 RetrieveResult" % tag)
    same(set(res.plan), set(PLAN_KEYS), "%s plan 恰好五个契约键" % tag)
    bp = d["bp"] or {}
    same(res.plan.get("need"), bp.get("need") if isinstance(bp.get("need"), bool) else None,
         "%s plan.need == 旧 KB_PLAN.need" % tag)
    same(res.plan.get("keywords"), [str(x) for x in (bp.get("queries") or [])],
         "%s plan.keywords == 旧 queries" % tag)
    same(res.plan.get("entities"), [str(x) for x in (bp.get("hard") or [])],
         "%s plan.entities == 旧硬命中" % tag)
    same(res.plan.get("domains"), [], "%s plan.domains 为空（旧实现无此维度）" % tag)
    same(res.plan.get("classes"), [], "%s plan.classes 为空（旧实现无此维度）" % tag)
    bh = d["bh"] or {}
    want_ids = [h.get("id") for h in (bh.get("hits") or []) if isinstance(h, dict)]
    same([i.get("entry_id") for i in res.items], want_ids,
         "%s items 的 id/顺序 == 旧 KB_HITS" % tag)
    if res.items:
        row_by_id = {r["id"]: r for r in d["store"].rows}
        same([i.get("text") for i in res.items],
             [row_by_id.get(i.get("entry_id"), {}).get("content", "") for i in res.items],
             "%s items[].text == 库内正文" % tag)
        ok(all(isinstance(i.get("score"), float) for i in res.items),
           "%s items[].score 是 float" % tag)
        ok(all(set(i) == set(ITEM_KEYS) for i in res.items),
           "%s items 恰好五个契约键" % tag)
    return {"direct": d, "adapter": a}


# ------------------------------------------------------------------ 用例
def test_contract():
    print("1) 契约字段/默认值")
    req = RetrieveRequest("蓝星遥后来和谁结婚了")
    same(req.group_id, "", "group_id 默认空")
    same(req.speaker, "", "speaker 默认空")
    same(req.top_k, 0, "top_k 默认 0（= 实现默认预算）")
    same(req.need_hint, None, "need_hint 默认 None")
    same(req.deadline_ms, None, "deadline_ms 默认 None")
    same(req.scope, SCOPE_KB, "scope 默认 kb")
    same(req.history, None, "history 扩展字段默认 None")
    same(req.summary, "", "summary 扩展字段默认空")
    req2 = RetrieveRequest(query="x", group_id=GID, speaker="成员丙", top_k=5,
                           need_hint=False, deadline_ms=800)
    same((req2.group_id, req2.speaker, req2.top_k, req2.need_hint, req2.deadline_ms),
         (GID, "成员丙", 5, False, 800), "显式字段原样保存")
    same(RetrieveRequest("x", scope="").scope, SCOPE_KB, "空 scope -> 默认 kb")
    for bad_scope in ("kb2", "contexts"):
        try:
            RetrieveRequest("x", scope=bad_scope)
            ok(False, "非法 scope 应该抛 ValueError：%r" % (bad_scope,))
        except ValueError:
            ok(True, "非法 scope 抛 ValueError：%r" % (bad_scope,))
    same(RetrieveRequest("x", scope=" CONTEXT ").scope, SCOPE_CONTEXT,
         "scope 大小写/空格归一")
    for bad in (dict(top_k=-1), dict(top_k="abc"), dict(deadline_ms=0),
                dict(deadline_ms="abc")):
        try:
            RetrieveRequest("x", **bad)
            ok(False, "非法参数应该抛 ValueError：%r" % (bad,))
        except ValueError:
            ok(True, "非法参数抛 ValueError：%r" % (bad,))

    res = RetrieveResult()
    same(set(res.plan), set(PLAN_KEYS), "空结果 plan 五键齐全")
    same(res.items, [], "空结果 items 为空")
    same((res.degraded, res.error_code, res.text), (False, "", ""), "空结果默认值")
    ok(res.ok, "空结果 ok=True")
    res2 = RetrieveResult(text="T", items=[{"text": "a", "score": 1.0, "source": "kb",
                                            "entry_id": 1, "meta": {}}],
                          plan=dict(res.plan, need=True, keywords=["k"]),
                          trace={"impl": "x"}, degraded=False, error_code="")
    blob = json.dumps(res2.to_dict(), ensure_ascii=False, sort_keys=True)
    ok("T" in blob and "keywords" in blob, "to_dict 可 JSON 序列化")
    ok(legacy_adapter is not None, "legacy_adapter 可导入")


def test_factory():
    print("2) 工厂选择（legacy 默认 / 配置覆盖 / v2 占位）")
    reset_config_cache()
    same(resolve_kind(cfg={}), "legacy", "空配置 -> legacy")
    ok(resolve_kind() in KINDS, "不传 cfg 时读 config.yaml 并给出合法实现名（%r）" % resolve_kind())
    same(resolve_kind(cfg={"retrieval": {"impl": "legacy"}}), "legacy",
         "配置 retrieval.impl=legacy")
    same(resolve_kind(cfg={"retrieval": {"impl": "v2"}}), "v2",
         "配置 retrieval.impl=v2 能解析（由 build 抛 NotImplementedError）")
    same(resolve_kind("legacy", cfg={"retrieval": {"impl": "v2"}}), "legacy",
         "显式 kind 优先于配置")
    same(resolve_kind(cfg={"retrieval": {"impl": "  LEGACY  "}}), "legacy",
         "配置值 strip/lower")
    same(resolve_kind(scope=SCOPE_CONTEXT, cfg={"retrieval": {"impl": "v2"}}), "legacy",
         "context 用 retrieval.context_impl（未配 -> legacy，不被 kb 的 v2 连坐）")
    same(resolve_kind(scope=SCOPE_CONTEXT,
                      cfg={"retrieval": {"context_impl": "legacy"}}), "legacy",
         "配置 retrieval.context_impl=legacy")
    try:
        build_retriever(kind="v2", brain=None, cfg=CFG_ON)
        ok(False, "kind=v2 应该抛 NotImplementedError")
    except NotImplementedError as e:
        msg = str(e)
        ok("Node" in msg and "Retriever" in msg and "legacy" in msg,
           "v2 占位异常说明了原因与接入方式")
    try:
        build_retriever(kind="nope", cfg=CFG_ON)
        ok(False, "未知实现应该抛 ValueError")
    except ValueError as e:
        ok("未知检索实现" in str(e) and "legacy" in str(e), "未知实现 ValueError 信息完整")
    try:
        build_retriever(scope="nope")
        ok(False, "非法 scope 应该抛 ValueError")
    except ValueError:
        ok(True, "非法 scope 抛 ValueError")
    kb_ret = build_retriever(brain=FakeBrain(FakeStore(), CFG_ON), cfg=CFG_ON)
    ok(isinstance(kb_ret, legacy_adapter.LegacyRetriever), "默认工厂返回 LegacyRetriever")
    ok(isinstance(kb_ret, Retriever), "LegacyRetriever 满足 Retriever 协议")
    ctx_ret = build_retriever(scope=SCOPE_CONTEXT, store=FakeStore(), cfg=CFG_ON)
    ok(isinstance(ctx_ret, legacy_adapter.LegacyContextRetriever),
       "scope=context 返回 LegacyContextRetriever")
    same(KINDS, ("legacy", "v2"), "KINDS 只注册 legacy/v2")


async def test_structure():
    print("3) legacy adapter 在假数据上的输出结构")
    out = await compare_scene("正常双路", "蓝星遥后来和谁结婚了", CFG_ON)
    res = out["adapter"]["res"]
    ok(res.text != "", "正常场景有注入文本")
    ok(len(res.items) >= 8, "items 条数 = 实际注入条数（%d）" % len(res.items))
    same(res.degraded, False, "正常场景 degraded=False")
    same(res.error_code, "", "正常场景 error_code 为空")
    ok(res.trace.get("impl") == "legacy" and res.trace.get("scope") == SCOPE_KB,
       "trace 记录 impl/scope")
    same(res.trace.get("items_source"), "kb_hits", "items 来自 KB_HITS 明细")
    ok(isinstance(res.trace.get("elapsed_ms"), float), "trace.elapsed_ms 是数字")
    ok("legacy_plan" in res.trace and isinstance(res.trace["legacy_plan"], dict),
       "trace 带旧 KB_PLAN 瘦身快照")
    ok("input" not in res.trace["legacy_plan"] and "sys" not in res.trace["legacy_plan"],
       "trace 不带完整提示词（不泄 prompt）")
    same(res.trace.get("need_hint_honored"), False, "need_hint 如实标注未遵守")
    same(res.trace.get("deadline_honored"), False, "deadline_ms 如实标注未遵守")
    ok(all(i.get("entry_id") is not None for i in res.items), "items 都有 entry_id")
    ok(all(i["meta"].get("text_available") for i in res.items), "items 正文已补齐")


async def test_equivalence():
    print("4) 回归对照：adapter vs 直接调旧函数")
    scenes = [
        ("正常双路（硬命中+规划词）", "蓝星遥后来和谁结婚了", CFG_ON, {}),
        ("规划器判 need=false（有硬命中兜底）", "蓝星遥最后去了哪里", CFG_ON,
         {"plan_json": PLAN_FALSE}),
        ("规划器判 need=false + gate=need（无硬命中）", "今天想你了呢", CFG_GATE,
         {"plan_json": PLAN_FALSE}),
        ("规划器关闭（老闸兜底）", "蓝星遥后来和谁结婚了", CFG_OFF, {}),
        ("规划器关闭 + 不值得检索（早退）", "戳一戳", CFG_OFF, {}),
        ("规划器异常（退回原句检索）", "蓝星遥后来和谁结婚了", CFG_ON,
         {"fail": True}),
    ]
    for name, q, cfg, kw in scenes:
        out = await compare_scene(name, q, cfg, **kw)
        a, d = out["adapter"], out["direct"]
        if name.startswith("规划器判 need=false（有"):
            same(a["res"].plan["need"], True, "[%s] 硬命中把 need 强制成 True" % name)
            same(a["res"].plan["keywords"], ["蓝星遥"],
                 "[%s] 硬命中兜底词 = 命中的专名" % name)
            ok(a["res"].text != "", "[%s] 兜底后仍然注入（没被 need=false 早退挡掉）" % name)
        if name.startswith("规划器判 need=false + gate"):
            same(a["res"].plan["need"], False, "[%s] need=false 如实反映" % name)
            ok("（没想起相关的事" in a["res"].text,
               "[%s] gate 跳过检索 -> 只留「没想起」兜底句" % name)
        if name.startswith("规划器关闭（老闸兜底）"):
            same(a["res"].plan["need"], None, "[%s] 没规划 -> need=None" % name)
            ok(a["res"].text != "", "[%s] 老闸（worth_retrieving）兜底仍检索" % name)
        if name.startswith("规划器关闭 + 不值得检索"):
            same(a["res"].text, "", "[%s] 文本为空（早退，不注入）" % name)
            same(a["res"].items, [], "[%s] items 为空" % name)
            same(a["res"].trace.get("items_source"), "no_render",
                 "[%s] 没有 render -> items_source=no_render" % name)
        if name.startswith("规划器异常"):
            same(a["res"].degraded, True, "[%s] 降级标记" % name)
            same(a["res"].error_code, "legacy_plan_failed", "[%s] 错误码" % name)
            ok(a["res"].text != "", "[%s] 规划挂了仍能注入（原句检索）" % name)

    print("5) 显式 top_k（>0 才走透明代理；0 = 旧默认）")
    base = await run_adapter("蓝星遥后来和谁结婚了", CFG_ON, top_k=0)
    five = await run_adapter("蓝星遥后来和谁结婚了", CFG_ON, top_k=5)
    same(base["res"].trace.get("top_k_source"), "impl_default", "top_k=0 -> impl_default")
    same(five["res"].trace.get("top_k_source"), "request", "top_k=5 -> request")
    ok(len(base["res"].items) > 5, "top_k=0 时注入 > 5 条（%d）" % len(base["res"].items))
    ok(len(five["res"].items) <= 5, "top_k=5 时注入 <= 5 条（%d）" % len(five["res"].items))
    ok(five["res"].text != base["res"].text, "top_k 真的改变了注入集（不是被忽略）")

    print("5b) 同一任务连续两次检索（旁路口子不许串轮/不许把第二轮误判成没渲染）")
    brain = FakeBrain(FakeStore(), CFG_ON)
    clear_ctx()
    ret = build_retriever(brain=brain, cfg=CFG_ON)
    with PatchedLegacy() as patched_two:
        r1 = await ret.retrieve(RetrieveRequest(query="蓝星遥后来和谁结婚了", group_id=GID,
                                                speaker="成员丙"))
        r2 = await ret.retrieve(RetrieveRequest(query="蓝星遥后来和谁结婚了", group_id=GID,
                                                speaker="成员丙"))
    same(patched_two.ask_calls, 2, "[连续两次] 假规划器被调用两次（没有走真网络）")
    same(r2.text, r1.text, "[连续两次] 注入文本一致")
    same([i["entry_id"] for i in r2.items], [i["entry_id"] for i in r1.items],
         "[连续两次] items 的 id/顺序一致（第二轮不是空）")
    ok(len(r2.items) > 0, "[连续两次] 第二轮仍拿到 items（只认本轮新写入）")
    same(r2.plan.get("keywords"), r1.plan.get("keywords"), "[连续两次] plan 一致")


async def test_context_scope():
    print("6) 消息上下文检索（scope=context）与直接调 build_context 一致")
    msgs = [
        {"uid": "m1", "ts": 1, "sender": "s1", "speaker": "成员丙",
         "content": "今天群里有人问蓝星遥是谁", "is_own": False, "group_id": GID},
        {"uid": "m2", "ts": 2, "sender": "s2", "speaker": "阿虎",
         "content": "蓝星遥是云帆纪行的主角啊", "is_own": False, "group_id": GID},
    ]
    # ② 层只放「不在最近 recent_n 条里」的消息（recent 会进 seen_uids 被排除），
    # 所以先铺 50 条新消息，把上面两条相关历史挤出 recent 窗口。
    for i in range(50):
        msgs.append({"uid": "f%02d" % i, "ts": 10 + i, "sender": "s3",
                     "speaker": "阿虎", "content": "锌镉铋锑占位闲聊 %d" % i,
                     "is_own": False, "group_id": GID})
    direct = retrieve.build_context(
        FakeStore(msgs=msgs), GID, "蓝星遥是谁", recent_n=40, hit_n=12, kb="",
        bot_names=["小助手"], member_names={"s1": "成员丙"}, vector_search=None,
        keep_full_uids=set())
    ret = build_retriever(scope=SCOPE_CONTEXT, store=FakeStore(msgs=msgs),
                          recent_n=40, hit_n=12, bot_names=["小助手"],
                          member_names={"s1": "成员丙"}, vector_search=None,
                          keep_full_uids=set(), cfg=CFG_ON)
    res = await ret.retrieve(RetrieveRequest(query="蓝星遥是谁", group_id=GID,
                                             speaker="成员丙", scope=SCOPE_CONTEXT))
    same(res.text, direct, "context 文本逐字节一致（sha=%s）" % sha(direct)[:12])
    same(res.items, [], "context 不产出 items（不是知识库命中）")
    same(res.trace.get("scope"), SCOPE_CONTEXT, "trace.scope=context")
    ok(res.text != "" and "第二部分" in res.text, "context 真的召回了相关历史")


async def test_golden():
    print("7) 逐字节金标（固定假数据 + 固定规划器）")
    out = await run_adapter("蓝星遥后来和谁结婚了", CFG_ON)
    text = out["res"].text
    golden = "ef2714cc665d202f8b52f75b27fb5b41ced00ed8eccb60ae6d827fa915cad2d6"
    same(sha(text), golden, "正常场景注入文本 sha256 == 提交时冻结值")
    same(len(out["res"].items), 8, "金标：注入 8 条")
    same([i["entry_id"] for i in out["res"].items],
         [101, 102, 103, 104, 108, 109, 110, 111], "金标：items 的 id/顺序")


async def main():
    prompt_log.configure(enabled=False, directory=tempfile.mkdtemp(prefix="pl-test-"),
                         auto_cleanup=False, kb_hits=True)
    test_contract()
    test_factory()
    await test_structure()
    await test_equivalence()
    await test_context_scope()
    await test_golden()
    print("\n[%s] 共 %d 项检查通过，%d 项失败"
          % ("OK" if not RESULTS["fail"] else "FAIL",
             RESULTS["pass"], RESULTS["fail"]))
    if FAILS:
        print("失败项：")
        for f in FAILS:
            print("  - " + f)
    return 0 if not RESULTS["fail"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
