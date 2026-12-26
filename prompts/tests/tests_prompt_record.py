# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

# 测试进程：**先**把记录目录钉到临时目录（Brain.__init__ 会 configure 一次）
os.environ.setdefault("WXBOT_TEST", "1")
_ROOT = Path(tempfile.mkdtemp(prefix="pl-record-test-"))
os.environ["WXBOT_PROMPT_LOG_DIR"] = str(_ROOT / "prompts-env")

import llm.brain as brain_mod                      # noqa: E402
from llm.brain import Brain                        # noqa: E402
from prompts import prompt_log                     # noqa: E402

RESULTS = {"pass": 0, "fail": 0}

GID = "10003@chatroom"
SPEAKER = "小明"
REPLY_TEXT = "在的在的，刚看到消息"
PROV = {"name": "假服务商", "base_url": "http://fake.local", "api_key": "sk-test",
        "model": "fake-model"}

# 旧项目 _prompt_log_record 写下的字段（一个都不许少）
OLD_FIELDS = ("ts", "kind", "group", "speaker", "provider", "model", "attempt",
              "attempts", "msgs", "tools", "chars", "max_tokens", "temperature",
              "reply", "ok", "error", "usage", "elapsed", "request_id")


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


# ============================================================
# 假服务商（OpenAI 兼容形状）
# ============================================================
class _FakeMessage:
    def __init__(self, content):
        self.content = content
        self.tool_calls = None
        self.reasoning_content = None


class _FakeChoice:
    def __init__(self, content):
        self.message = _FakeMessage(content)
        self.finish_reason = "stop"


class _FakeUsage:
    prompt_tokens = 123
    completion_tokens = 45
    total_tokens = 168


class _FakeResp:
    def __init__(self, content):
        self.choices = [_FakeChoice(content)]
        self.usage = _FakeUsage()


class _FakeCompletions:
    def __init__(self, *, content=REPLY_TEXT, exc=None):
        self.content = content
        self.exc = exc
        self.calls = []

    async def create(self, **kw):
        self.calls.append(kw)
        if self.exc is not None:
            raise self.exc
        return _FakeResp(self.content)


class FakeClient:
    """最小 OpenAI 客户端：只实现 chat.completions.create。"""

    def __init__(self, *, content=REPLY_TEXT, exc=None):
        self.completions = _FakeCompletions(content=content, exc=exc)
        self.chat = SimpleNamespace(completions=self.completions)

    @property
    def calls(self):
        return self.completions.calls


class _StubRetriever:


    async def retrieve(self, req):
        return SimpleNamespace(text="", items=[], plan=None)


# ============================================================
# 建脑（全部依赖都在临时目录，不读生产 ai_settings）
# ============================================================
def make_brain(root: Path, client: FakeClient) -> Brain:
    cfg = {
        "base_url": PROV["base_url"], "api_key": PROV["api_key"], "model": PROV["model"],
        "log_prompts": True, "stream_reply": False, "max_retries": 0,
        "temperature": 0.7, "max_tokens": 512,
        "learn_enabled": False, "web_tools_enabled": False,
        "prompt_log_dir": str(Path(root) / "prompts"),
    }
    b = Brain(cfg, persona_path=str(Path(root) / "persona.md"),
              kb_dir=str(Path(root) / "kb"),
              settings_path=str(Path(root) / "ai_settings.json"))

    b.persona = lambda group_id="": "你是测试机器人（人设桩）"
    b.sticker_tags = lambda: ""
    b._provider_chain = lambda include_tripped=False: [dict(PROV)]
    b._client_for = lambda *a, **k: client
    b._active_caps = lambda: {"vision": True, "tool_calls": True}
    b.store = None
    return b


def use_dir(path: Path, *, enabled=True, kb_hits=None) -> Path:

    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    prompt_log.flush(2.0)
    os.environ["WXBOT_PROMPT_LOG_DIR"] = str(path)
    prompt_log.configure(enabled=enabled, directory=str(path), keep_days=7, max_mb=500,
                         auto_cleanup=False, kb_hits=kb_hits)
    return path


def day_file(root: Path, ts=None) -> Path:
    return Path(root) / (prompt_log.day_str(ts) + ".jsonl")


def read_records(path: Path) -> list:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def wait_file_lines(path: Path, n: int = 1, timeout: float = 3.0) -> bool:
    """等后台写线程落盘（队列 -> 文件是异步的）。"""
    end = time.time() + timeout
    while time.time() < end:
        try:
            if path.exists() and len(path.read_text(encoding="utf-8").splitlines()) >= n:
                return True
        except OSError:
            pass
        time.sleep(0.05)
    return False


def run_reply(b: Brain, *, question="在吗", rid="r-test-1", window=41):
    """模拟 bot.py 的一轮：先建 request_id / 水位，再走 reply 链路。"""
    prompt_log.set_request_id(rid)
    prompt_log.set_window(window)
    return asyncio.run(b.reply(question, SPEAKER, group_id=GID,
                               history=[{"role": "user", "content": "上一句"},
                                        {"role": "assistant", "content": "上一句的回复"}]))


# ============================================================
# 1) reply 链路 -> 今天文件，字段完整
# ============================================================
def case_reply_writes_record():
    print("\n1) reply 链路写入今天的文件（字段完整 / JSON 可解析）")
    root = use_dir(_ROOT / "case1")
    client = FakeClient()
    b = make_brain(root, client)

    text = run_reply(b)
    ok(text == REPLY_TEXT, "reply 返回模型正文（%r）" % text)
    ok(len(client.calls) == 1, "只发了一次模型请求")

    f = day_file(root)
    ok(wait_file_lines(f, 1), "今天的 %s 出现且非空" % f.name)
    recs = read_records(f)
    ok(len(recs) == 1, "恰好 1 条记录（每次模型调用一条，不重复）")
    if not recs:
        return
    rec = recs[0]
    missing = [k for k in OLD_FIELDS if k not in rec]
    ok(not missing, "旧项目字段齐全（缺：%s）" % (missing or "无"))
    ok(rec.get("kind") == "reply", "kind=reply")
    ok(rec.get("group") == GID, "group=群 ID")
    ok(rec.get("speaker") == SPEAKER, "speaker=说话人")
    ok(rec.get("provider") == PROV["name"], "provider=实际服务商")
    ok(rec.get("model") == PROV["model"], "model=实际模型")
    ok(rec.get("ok") is True, "ok=True")
    ok(rec.get("error") == "", "error 为空")
    ok(rec.get("request_id") == "r-test-1", "request_id 与 bot.py 那一轮一致")
    ok(rec.get("window") == 41, "window=真水位（v2 新增字段）")
    ok(rec.get("attempt") == 1 and len(rec.get("attempts") or []) == 1,
       "attempt/attempts=1 次尝试轨迹")
    ok(rec.get("chars", 0) > 0, "chars>0（prompt 字符数）")
    ok(rec.get("max_tokens") == 512 and rec.get("temperature") == 0.7,
       "max_tokens / temperature 与请求一致")
    ok((rec.get("reply") or "").startswith(REPLY_TEXT), "reply 存了模型正文")
    ok(isinstance(rec.get("usage"), dict) and rec["usage"].get("total") == 168,
       "usage 带 prompt/completion/total")
    msgs = rec.get("msgs") or []
    ok(len(msgs) >= 3, "msgs 是完整 messages（系统段 + 历史 + 本轮，实际 %d 条）" % len(msgs))
    ok(any("人设桩" in str(m.get("content")) for m in msgs), "msgs 里有人设（system 段）")
    ok(any(("小明" in str(m.get("content"))) for m in msgs), "msgs 里有本轮用户消息")
    ok(isinstance(rec.get("ts"), (int, float)) and rec["ts"] > 0, "ts 是时间戳")
    ok(isinstance(rec.get("elapsed"), (int, float)) and rec["elapsed"] >= 0, "elapsed 有耗时")


# ============================================================
# 2) v2 新增字段：kb 命中明细 / 检索规划
# ============================================================
def case_v2_extra_fields():
    print("\n2) v2 新增字段（kb_hits / kb_dropped / kb_budget / kb_plan）能带出来")
    root = use_dir(_ROOT / "case2", kb_hits=True)
    b = make_brain(root, FakeClient())

    prompt_log.set_request_id("r-test-kb")
    prompt_log.set_window(33)

    prompt_log.KB_HITS.set({"hits": [{"id": 7, "title": "知识一条"}], "dropped": 2,
                            "dropped_ids": [8], "budget": 5000})
    prompt_log.KB_PLAN.set({"need": "查一下", "queries": ["q1"], "ms": 12})
    asyncio.run(b.reply("知识库里有啥", SPEAKER, group_id=GID))

    f = day_file(root)
    ok(wait_file_lines(f, 1), "记录已落盘")
    recs = read_records(f)
    ok(len(recs) == 1, "恰好 1 条")
    if not recs:
        return
    rec = recs[0]
    ok(rec.get("kb_hits") == [{"id": 7, "title": "知识一条"}], "kb_hits 命中明细")
    ok(rec.get("kb_dropped") == 2, "kb_dropped 丢弃条数")
    ok(rec.get("kb_dropped_ids") == [8], "kb_dropped_ids 丢弃 id")
    ok(rec.get("kb_budget") == 5000, "kb_budget 当轮预算")
    ok(isinstance(rec.get("kb_plan"), dict) and rec["kb_plan"].get("need") == "查一下",
       "kb_plan 检索规划")
    ok("kb_hits" not in (read_records(f)[0].get("msgs") or [{}])[0], "kb 明细不进 msgs（不占 token）")


# ============================================================
# 3) 全失败也记一条
# ============================================================
def case_failure_recorded():
    print("\n3) 模型调用全失败 -> 也记一条（ok=False + error）")
    root = use_dir(_ROOT / "case3")
    b = make_brain(root, FakeClient(exc=RuntimeError("boom 服务商挂了")))
    raised = False
    try:
        run_reply(b, rid="r-test-fail")
    except Exception as e:                                   # noqa: BLE001
        raised = True
        ok("boom" in str(e), "reply 把异常抛给上层（bot.py 会回兜底文案）：%s" % str(e)[:40])
    ok(raised, "失败路径确实抛了异常")
    f = day_file(root)
    ok(wait_file_lines(f, 1), "失败也落盘了")
    recs = read_records(f)
    ok(len(recs) == 1, "恰好 1 条")
    if not recs:
        return
    rec = recs[0]
    ok(rec.get("ok") is False, "ok=False")
    ok(bool(rec.get("error")), "error 非空（能查为什么没回）")
    ok(rec.get("provider") == "", "全失败时 provider 为空（旧项目语义）")
    ok(len(rec.get("attempts") or []) >= 1, "attempts 记下了失败轨迹")


# ============================================================
# 4) 记录失败不影响回复
# ============================================================
def case_record_failure_does_not_break_reply():
    print("\n4) 记录本身失败 -> 回复照常（记录永远不能拖垮对话）")
    root = use_dir(_ROOT / "case4")
    b = make_brain(root, FakeClient())
    original = prompt_log.record
    calls = {"n": 0}

    def _boom(**kw):
        calls["n"] += 1
        raise RuntimeError("模拟磁盘满 / 记录炸了")

    prompt_log.record = _boom
    try:
        text = run_reply(b, rid="r-test-boom")
    finally:
        prompt_log.record = original
    ok(calls["n"] == 1, "链路确实调了 record（证明有调用点）")
    ok(text == REPLY_TEXT, "record 抛异常时 reply 仍然返回正文")
    ok(not day_file(root).exists() or read_records(day_file(root)) == [],
       "没有写坏的半条记录")


# ============================================================
# 5) 按天轮转
# ============================================================
def case_day_rotation():
    print("\n5) 按天轮转：不同 ts 落不同 YYYY-MM-DD.jsonl")
    root = use_dir(_ROOT / "case5")
    now = time.time()
    yesterday = now - 86400
    prompt_log.record(kind="reply", group=GID, speaker=SPEAKER, provider="p", model="m",
                      msgs=[{"role": "user", "content": "昨天"}], ok=True, reply="昨",
                      ts=yesterday)
    prompt_log.record(kind="reply", group=GID, speaker=SPEAKER, provider="p", model="m",
                      msgs=[{"role": "user", "content": "昨天2"}], ok=True, reply="昨2",
                      ts=yesterday + 60)
    prompt_log.record(kind="reply", group=GID, speaker=SPEAKER, provider="p", model="m",
                      msgs=[{"role": "user", "content": "今天"}], ok=True, reply="今", ts=now)
    prompt_log.flush(3.0)
    f_old, f_new = day_file(root, yesterday), day_file(root, now)
    ok(f_old.name != f_new.name, "两个日期文件名不同（%s / %s）" % (f_old.name, f_new.name))
    ok(wait_file_lines(f_old, 2) and wait_file_lines(f_new, 1), "两个文件都写到了")
    old, new = read_records(f_old), read_records(f_new)
    ok(len(old) == 2 and len(new) == 1, "行数按天分开（昨天 2 条 / 今天 1 条）")
    ok(all(prompt_log.day_str(r["ts"]) == f_old.stem for r in old), "昨天文件里的 ts 都属于昨天")
    ok(new and new[0].get("reply") == "今", "今天文件里是今天那条")


# ============================================================
# 6) 开关关掉 -> 零写入
# ============================================================
def case_disabled_writes_nothing():
    print("\n6) 记录开关关掉 -> 一条都不写")
    root = use_dir(_ROOT / "case6", enabled=False)
    before = prompt_log.stats()["written"]
    prompt_log.record(kind="reply", group=GID, speaker=SPEAKER, msgs=[], ok=True, reply="x")
    prompt_log.flush(1.0)
    files = list(Path(root).glob("*.jsonl"))
    ok(files == [], "目录里没有 jsonl 文件")
    ok(prompt_log.stats()["written"] == before, "written 计数没变（连队列都没入）")


# ============================================================
# 7) 管理台接口能看到今天这条
# ============================================================
def case_admin_api():
    print("\n7) 管理台 /api/prompts/dates + /api/prompts 能看到今天这条")
    root = use_dir(_ROOT / "case7")
    b = make_brain(root, FakeClient())
    run_reply(b, rid="r-test-admin", window=41)
    f = day_file(root)
    ok(wait_file_lines(f, 1), "先确保记录落盘")

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from admin.routers import _shared, prompts as prompts_router

    app = FastAPI()
    app.include_router(prompts_router.router)
    app.state.router_deps = _shared.make_deps(
        store=None, cfg={"ai": {"prompt_log_dir": str(root)}, "behavior": {}},
        log=logging.getLogger("test.prompts"), app=app)
    client = TestClient(app)

    r = client.get("/api/prompts/dates")
    ok(r.status_code == 200, "GET /api/prompts/dates -> 200")
    data = r.json()
    today = time.strftime("%Y-%m-%d")
    ok(data.get("dir") == str(root), "dates.dir 指向记录目录")
    ok(today in [x["date"] for x in data.get("items") or []], "日期列表里有今天")
    ok(data.get("has_today") is True, "has_today=true")
    ok(data.get("latest") == today, "latest=今天")

    r = client.get("/api/prompts", params={"date": today, "kind": "reply"})
    ok(r.status_code == 200, "GET /api/prompts?date=今天 -> 200")
    body = r.json()
    ok(body.get("total", 0) >= 1 and body.get("count", 0) >= 1, "能列出这条记录")
    row = (body.get("items") or [{}])[0]
    ok(row.get("kind") == "reply", "列表行 kind=reply")
    ok(row.get("group") == GID and row.get("speaker") == SPEAKER, "列表行 群/说话人 正确")
    ok(row.get("model") == PROV["model"], "列表行 model 正确")
    ok(row.get("request_id") == "r-test-admin", "列表行 request_id 正确")
    ok(row.get("window") == 41, "列表行 水位 正确")

    # 明细接口：msgs 只在 detail 里返回
    r = client.get("/api/prompts/detail", params={"date": today, "line": row.get("line") or 1})
    ok(r.status_code == 200, "GET /api/prompts/detail -> 200")
    detail = r.json()
    ok(isinstance(detail.get("msgs"), list) and detail["msgs"], "detail 能拿到完整 msgs")


# ============================================================
# 8) 读写同目录守卫（「两个源」类 bug 的回归）
# ============================================================
def case_same_dir():
    print("\n8) 守卫：管理台读的目录 == prompt_log 写的目录（默认配置）")
    from admin.routers import _shared, prompts as prompts_router

    deps = _shared.make_deps(store=None, cfg={"ai": {}}, log=logging.getLogger("test.prompts"))
    read_dir = Path(prompts_router._prompts_dir(deps)).resolve()
    write_dir = Path(prompt_log.production_dir()).resolve()
    ok(read_dir == write_dir, "两边都是 %s" % write_dir)
    ok(read_dir.name == "prompts" and read_dir.parent.name == "data",
       "布局是 data/prompts（按天文件 YYYY-MM-DD.jsonl）")


# ============================================================
# main
# ============================================================
def main():
    logging.getLogger("brain").setLevel(logging.CRITICAL)   # 假服务商的告警不用刷屏
    brain_mod.build_retriever = lambda **kw: _StubRetriever()
    print("临时根目录：%s" % _ROOT)
    case_reply_writes_record()
    case_v2_extra_fields()
    case_failure_recorded()
    case_record_failure_does_not_break_reply()
    case_day_rotation()
    case_disabled_writes_nothing()
    case_admin_api()
    case_same_dir()
    print("\n共 %d 项" % (RESULTS["pass"] + RESULTS["fail"]))
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
