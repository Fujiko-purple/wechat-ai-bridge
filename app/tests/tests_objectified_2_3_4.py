# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import sys
import tempfile
import types
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

# 隔离：data root 指到临时目录（私有层账号目录只在临时目录里建）
_TMP = Path(tempfile.mkdtemp(prefix="obj234-"))
_OLD_DATA_ROOT = os.environ.get("WXBOT_DATA_ROOT")
os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "v2data")
_SAVED_ENV = {k: os.environ.pop(k, None) for k in ("BOT_USE_SELECTED", "BOT_ACCOUNT")}

import app.account_runtime as art                              # noqa: E402
import app.bot as bot                                          # noqa: E402
from access.switch import SwitchRejected, SwitchUnconfirmed    # noqa: E402
from accounts import Account, Registry, Source                 # noqa: E402

RESULTS = {"pass": 0, "fail": 0}


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def dump(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)


# ------------------------------------------------------------------ 假对象
class FakeReader:
    def __init__(self):
        self.closed = 0

    async def aclose(self):
        self.closed += 1

    def sessions(self):
        return []


class FakeSender:
    def __init__(self):
        self.closed = 0

    async def aclose(self):
        self.closed += 1


class FakeRuntime:
    """hot_switch 用的最小替身：记录 start/stop，可挂任意属性。"""

    def __init__(self, account=None):
        self.account = account
        self.running = False
        self.starts = 0
        self.stops = 0
        self.reader = FakeReader()
        self.sender = FakeSender()

    async def start(self):
        self.starts += 1
        self.running = True
        return self

    async def stop(self):
        self.stops += 1
        self.running = False
        return {"cancelled": [], "errors": []}

    def describe(self):
        return {"account_id": getattr(self.account, "id", "") or ""}


def blocking():
    ev = asyncio.Event()

    async def _run():
        await ev.wait()
    return _run


def make_account(root, acct_id, subject, *, enabled=True, state="locked", generation=1):
    src = Path(root) / ("db_" + acct_id)
    src.mkdir(parents=True, exist_ok=True)
    return Account(
        id=acct_id, subject_id=subject, display_name=acct_id, state=state,
        handle_generation=generation, enabled=enabled,
        sources=[Source(id="s-" + acct_id, role="session", location=str(src))],
    )


def write_registry(path, selected, accounts):
    data = {"schema": "accounts.v1", "selected": selected, "accounts": {}}
    for acct in accounts:
        data["accounts"][acct.id] = {
            "id": acct.id, "subject_id": acct.subject_id,
            "display_name": acct.display_name, "state": acct.state,
            "handle_generation": acct.handle_generation,
            "enabled": bool(acct.enabled), "groups": [],
            "sources": [{"id": s.id, "role": s.role, "location": s.location}
                        for s in acct.sources],
            "secrets": [],
        }
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def new_registry_dir(prefix):
    root = Path(tempfile.mkdtemp(prefix=prefix))
    regpath = root / "accounts.json"
    old = make_account(root, "old", "wxid_old")
    target = make_account(root, "target", "wxid_target")
    write_registry(regpath, "old", [old, target])
    return root, regpath, old, target


#: _bind_config 负责的派生常量（dump 用；少一个都算漏对象化）
DERIVED_NAMES = [
    "BOT", "BH", "BH_REPLY_WITH_AT", "NAMES", "RET", "STARTUP",
    "SU_PARALLEL", "SU_VECTOR_ASYNC", "SU_WEBAPP_EARLY",
    "IMG_CFG", "IMG_MODE", "IMG_HISTORY_N", "IMG_KEEP", "IMG_SELF_EXCLUDE",
    "IMG_BACKFILL", "IMG_COMPRESS", "IMG_COMPRESS_MAX_BYTES",
    "IMG_COMPRESS_MAX_DIM", "IMG_COMPRESS_QUALITY", "IMG_ASKER_WINDOW", "IMG_CUES",
    "ADJ_WINDOW", "ADJ_KEEP", "ADJ_MIN_CHARS", "ADJ_LOOKBACK",
    "_READER_CFG", "_WF_CFG", "_WF_KIND", "CFG_EPOCH",
]


def derived_dump():
    data = {name: getattr(bot, name) for name in DERIVED_NAMES}
    data["_SELF_NAMES"] = sorted(bot._SELF_NAMES)
    return dump(data)


def manual_derive(cfg):
    """独立手写一遍（测试侧的对照实现；与 bot._bind_config 分开写，才有鉴别力）。"""
    bot_cfg = cfg["bot"]
    bh = cfg["behavior"]
    startup = cfg.get("startup") or {}
    img = cfg.get("img") or {}
    reader = dict(cfg.get("reader") or {}) or {}
    wf = dict(cfg.get("weflow") or {})
    if reader.get("kind"):
        wf["kind"] = reader["kind"]
    if reader.get("base_url"):
        wf["base_url"] = reader["base_url"]
    return {
        "BOT": bot_cfg,
        "BH": bh,
        "BH_REPLY_WITH_AT": bh.get("reply_with_at", True),
        "NAMES": bot_cfg.get("name_aliases") or [bot_cfg["name"]],
        "RET": cfg.get("retrieve", {}),
        "_SELF_NAMES": sorted(set(bot_cfg.get("name_aliases") or [bot_cfg["name"]])
                              | {bot_cfg["name"]}),
        "STARTUP": startup,
        "SU_PARALLEL": bool(startup.get("parallel_weflow", True)),
        "SU_VECTOR_ASYNC": bool(startup.get("vector_async", True)),
        "SU_WEBAPP_EARLY": bool(startup.get("webapp_early", True)),
        "IMG_CFG": img,
        "IMG_MODE": str(img.get("mode", "message")).strip().lower(),
        "IMG_HISTORY_N": max(1, int(img.get("history_n", 10) or 10)),
        "IMG_KEEP": max(1, int(img.get("keep", 3) or 3)),
        "IMG_SELF_EXCLUDE": bool(img.get("self_exclude", True)),
        "IMG_BACKFILL": bool(img.get("weflow_backfill", True)),
        "IMG_COMPRESS": bool(img.get("compress", True)),
        "IMG_COMPRESS_MAX_BYTES": max(0, int(img.get("compress_max_bytes", 1024 * 1024) or 0)),
        "IMG_COMPRESS_MAX_DIM": max(0, int(img.get("compress_max_dim", 1024) or 0)),
        "IMG_COMPRESS_QUALITY": min(95, max(1, int(img.get("compress_quality", 75) or 75))),
        "IMG_ASKER_WINDOW": float(bh.get("image_asker_window_seconds", 180) or 180),
        "IMG_CUES": list(bh.get("image_cue_words")
                         or ["图", "照片", "截图", "表情", "动图", "视频", "表情包", "看看",
                             "文字", "内容"]),
        "ADJ_WINDOW": float(bh.get("adjacent_text_window_seconds", 300) or 300),
        "ADJ_KEEP": max(1, int(bh.get("adjacent_text_keep", 2) or 2)),
        "ADJ_MIN_CHARS": max(0, int(bh.get("adjacent_text_min_chars", 300) or 300)),
        "ADJ_LOOKBACK": max(1, int(bh.get("adjacent_text_lookback", 3) or 3)),
        "_READER_CFG": reader,
        "_WF_CFG": wf,
        "_WF_KIND": str(wf.get("kind") or "weflow").lower(),
    }


FAKE_CFG = {
    "bot": {"name": "新号", "name_aliases": ["新号", "小新"], "groups": [
        {"id": "g1@chatroom", "label": "一号群"},
        {"id": "g2@chatroom", "label": "实验群", "sandbox": True},
    ]},
    "behavior": {
        "reply_with_at": False, "summary_keep_messages": 11,
        "image_asker_window_seconds": 42, "adjacent_text_window_seconds": 77,
        "adjacent_text_keep": 5, "adjacent_text_min_chars": 0,
        "adjacent_text_lookback": 9, "image_cue_words": ["图", "截图"],
    },
    "startup": {"parallel_weflow": False, "vector_async": False, "webapp_early": False},
    "img": {"mode": "guess", "history_n": 7, "keep": 2, "self_exclude": False,
            "weflow_backfill": False, "compress": False, "compress_max_bytes": 123,
            "compress_max_dim": 456, "compress_quality": 42},
    "reader": {"kind": "alpha", "base_url": "http://127.0.0.1:7777"},
    "weflow": {"base_url": "http://127.0.0.1:8888", "token": "t"},
    "retrieve": {"recent_n": 5},
    "ai": {"base_url": "http://127.0.0.1:1/v1", "api_key": "k", "model": "m"},
    "stickers": {"prefer_whale": False},
}


# ------------------------------------------------------------------ 1. #2 派生
def case_derived_binding():
    print("\n1) #2 配置派生常量：_bind_config 一次算全 + 可重复绑定")
    original = bot.CFG
    try:
        fake = copy.deepcopy(FAKE_CFG)
        bot._bind_config(fake)
        expect = manual_derive(fake)
        got = {name: getattr(bot, name) for name in DERIVED_NAMES if name != "CFG_EPOCH"}
        got["_SELF_NAMES"] = sorted(bot._SELF_NAMES)
        check(dump(got) == dump(expect), "假配置：_bind_config 与手写推导逐键相同")
        check(bot.CFG is fake and bot.BOT is fake["bot"] and bot.BH is fake["behavior"],
              "CFG/BOT/BH 指向新配置（is 关系）")
        check(bot.IMG_MODE == "guess" and bot.IMG_HISTORY_N == 7 and bot.IMG_KEEP == 2,
              "IMG_* 跟着配置换（#2 不再是 import 期常量）")
        check(bot.ADJ_WINDOW == 77.0 and bot.ADJ_KEEP == 5 and bot.ADJ_LOOKBACK == 9,
              "ADJ_* 跟着配置换")
        check(bot.SU_PARALLEL is False and bot.SU_VECTOR_ASYNC is False
              and bot.SU_WEBAPP_EARLY is False, "SU_* 跟着 startup 换")
        check(bot._WF_KIND == "alpha"
              and bot._WF_CFG["base_url"] == "http://127.0.0.1:7777",
              "reader.* 覆盖 weflow.*（_WF_CFG/_WF_KIND 跟着换）")
        check(bot._WF_CFG["token"] == "t" and bot._WF_CFG["kind"] == "alpha",
              "_WF_CFG 是完整合并结果（kind 被 reader 覆盖、token 保留）")
        check(bot.get_config() is fake, "get_config() 跟 CFG 一致")
        epoch_after_fake = bot.CFG_EPOCH
        check(epoch_after_fake == 2, "CFG_EPOCH import 期 1 -> 绑定一次 2")

        # 再绑一次同一份：值不变、只增 epoch（幂等，证明 import 与热切共用一条路径）
        before = derived_dump()
        bot._bind_config(fake)
        check(derived_dump().replace('"CFG_EPOCH": 3', '"CFG_EPOCH": 2') == before,
              "重复绑定同一份配置：派生值不变（只增 epoch）")
        check(bot.CFG_EPOCH == 3, "重复绑定 -> CFG_EPOCH +1")
    finally:
        bot._bind_config(original)
    check(bot.CFG is original and bot.CFG_EPOCH >= 4, "测试后恢复 import 期配置")
    check(bot.SU_PARALLEL == bool((original.get("startup") or {}).get("parallel_weflow", True)),
          "恢复后 SU_PARALLEL 与 import 期一致")


# ------------------------------------------------------------------ 2. #2 fail-closed
def case_derived_fail_closed():
    print("\n2) #2 fail-closed：坏配置抛在改状态之前（一个字节都不改）")
    before = derived_dump()
    cfg_before = bot.CFG
    epoch_before = bot.CFG_EPOCH
    try:
        bot._bind_config({"bot": {"name": "缺 behavior"}})
        check(False, "缺 behavior 应抛 KeyError")
    except KeyError:
        check(True, "缺 behavior -> KeyError（与迁移前一致）")
    check(derived_dump() == before, "派生值一个都没变（先算后落）")
    check(bot.CFG is cfg_before and bot.CFG_EPOCH == epoch_before,
          "CFG / CFG_EPOCH 没被改（不会半绑定）")

    # 缺 bot 段同样 fail-closed
    try:
        bot._bind_config({"behavior": {}})
        check(False, "缺 bot 应抛 KeyError")
    except KeyError:
        check(True, "缺 bot -> KeyError")
    check(derived_dump() == before and bot.CFG is cfg_before,
          "第二次失败也没有脏写")


# ------------------------------------------------------------------ 3. #3 STICKERS
def case_stickers_objectified():
    print("\n3) #3 STICKERS：按号建（私有层 manifest 优先 / legacy 回落）+ prefer_whale")
    legacy = Path(tempfile.mkdtemp(prefix="obj234-legacy-"))
    (legacy / "stickers").mkdir(parents=True)
    persona = legacy / "persona.md"
    persona.write_text("人设\n", encoding="utf-8")
    acct = make_account(legacy, "acct_stk", "wxid_stk")

    # 私有层有 manifest -> 用私有层（accounts.private 的 private_stickers）
    private = (Path(os.environ["WXBOT_DATA_ROOT"]) / "accounts" / "acct_stk" / "stickers").resolve()
    private.mkdir(parents=True, exist_ok=True)
    (private / "index.json").write_text(
        json.dumps([{"file": "a.jpg", "count": 3, "tags": ["开心"], "desc": "测试"}],
                   ensure_ascii=False), encoding="utf-8")
    (private / "a.jpg").write_bytes(b"jpg")

    rt = art.AccountRuntime(acct, config=copy.deepcopy(FAKE_CFG), base_dir=str(legacy),
                            persona_path=persona, reader=FakeReader(), sender=FakeSender(),
                            group_refresh_sec=0)
    stickers = rt.reload_stickers()
    check(stickers is rt.stickers, "reload_stickers 返回并挂到 rt.stickers")
    check(Path(stickers.dir) == private, "私有层有 manifest -> 用 accounts/<id>/stickers")
    check(stickers.prefer_whale is False, "prefer_whale=False 随 stickers 段（不再是 import 常量）")

    # 私有层没有 manifest：默认（accounts.sticker_legacy_fallback=false）建/读本号空库
    acct2 = make_account(legacy, "acct_legacy", "wxid_legacy")
    rt2 = art.AccountRuntime(acct2, config=copy.deepcopy(FAKE_CFG), base_dir=str(legacy),
                             persona_path=persona, reader=FakeReader(), sender=FakeSender(),
                             group_refresh_sec=0)
    st2 = rt2.reload_stickers()
    expect_empty = (Path(os.environ["WXBOT_DATA_ROOT"]) / "accounts" / "acct_legacy"
                    / "stickers").resolve()
    check(Path(st2.dir).resolve() == expect_empty,
          "默认不回退 legacy -> 本号空库（accounts/<id>/stickers）")
    check(str(rt2._resolve_stickers_dir()).endswith("stickers"),
          "_resolve_stickers_dir 只读判断（不抛）")

    # 迁移期开关 true：才回落到旧项目共享 stickers/（只读、不复制）
    (legacy / "stickers" / "whale.json").write_text("[]", encoding="utf-8")
    acct2b = make_account(legacy, "acct_legacy_fb", "wxid_legacy_fb")
    cfg_fb = copy.deepcopy(FAKE_CFG)
    cfg_fb["accounts"] = {"sticker_legacy_fallback": True}
    rt2b = art.AccountRuntime(acct2b, config=cfg_fb, base_dir=str(legacy),
                              persona_path=persona, reader=FakeReader(), sender=FakeSender(),
                              group_refresh_sec=0)
    st2b = rt2b.reload_stickers()
    check(Path(st2b.dir) == legacy / "stickers",
          "开关 true -> 回落 legacy 共享目录（不复制、不建私有目录）")
    check(not (Path(os.environ["WXBOT_DATA_ROOT"]) / "accounts" / "acct_legacy_fb"
               / "stickers").exists(), "开关 true 时不建本号私有目录")

    # prefer_whale 唯一实现：stickers > bot > True
    check(art.sticker_prefer_whale({"stickers": {"prefer_whale": False}}) is False,
          "sticker_prefer_whale: stickers.prefer_whale 优先")
    check(art.sticker_prefer_whale({"stickers": {}, "bot": {"prefer_whale": False}}) is False,
          "sticker_prefer_whale: 回退 bot.prefer_whale")
    check(art.sticker_prefer_whale({}) is True, "sticker_prefer_whale: 默认 True")
    check(art.sticker_prefer_whale(None) is True, "sticker_prefer_whale: None 安全")
    check(bot.STICKERS.prefer_whale is art.sticker_prefer_whale(bot.CFG),
          "import 期 STICKERS 与唯一实现同源（默认路径逐字节不变）")

    # brain 的标签表必须与发送库同源（同一个对象）
    rt.reload_stickers()
    brain = rt.reload_brain()
    check(getattr(brain, "_sticker_book", None) is rt.stickers,
          "reload_brain 注入同一本表情库（标签表 == 发送库）")

    # describe 暴露表情库（排障：切号后页面/日志能看到用的是谁的）
    desc = rt.describe()
    check(desc["stickers"]["present"] is True
          and Path(desc["stickers"]["dir"]) == private, "describe 暴露 stickers 目录")


# ------------------------------------------------------------------ 4. #4 brain
def case_brain_objectified():
    print("\n4) #4 brain：按号建（ai/summary_keep/人设/按号 ai_settings/store/sandbox）")
    legacy = Path(tempfile.mkdtemp(prefix="obj234-brain-"))
    (legacy / "data").mkdir(parents=True)
    settings = legacy / "data" / "ai_settings.acct_br.json"
    settings.write_text(json.dumps({"active_model": "按号模型", "temperature": 0.33},
                                   ensure_ascii=False), encoding="utf-8")
    persona = legacy / "data" / "persona.acct_br.md"
    persona.write_text("我是按号人设\n", encoding="utf-8")
    acct = make_account(legacy, "acct_br", "wxid_br")

    store = types.SimpleNamespace(name="store-sentinel")
    rt = art.AccountRuntime(acct, config=copy.deepcopy(FAKE_CFG), base_dir=str(legacy),
                            persona_path=persona, store=store,
                            sandbox_groups={"g2@chatroom"},
                            reader=FakeReader(), sender=FakeSender(), group_refresh_sec=0)
    brain = rt.reload_brain()
    check(brain is rt.brain, "reload_brain 返回并挂到 rt.brain")
    check(str(brain.persona_path) == str(persona), "brain 人设路径 = 本号人设")
    check(brain.history_keep == 11,
          "summary_keep_messages=11 注入 brain（与压缩保留条数同源）")
    check(brain._cfg.get("summary_keep_messages") == 11, "ai 段带上 summary_keep_messages")
    check(Path(brain._settings_path) == settings,
          "ai_settings 按号解析（data/ai_settings.<id>.json）")
    check(brain.model == "按号模型", "模型客户端按按号 ai_settings 重建（model 生效）")
    check(abs(float(brain.temperature) - 0.33) < 1e-9, "温度来自按号 ai_settings")
    check(brain.store is store, "store 注入（新脑不能丢记忆库）")
    check(brain.sandbox_groups == {"g2@chatroom"}, "sandbox_groups 来自目标号 groups")
    check(rt.describe()["brain"]["present"] is True
          and rt.describe()["brain"]["model"] == "按号模型", "describe 暴露脑（模型/人设）")

    # 缺 ai 段：必须抛，且不能留下半成品
    rt_bad = art.AccountRuntime(acct, config={"bot": {"name": "无 ai"}},
                                base_dir=str(legacy), persona_path=persona,
                                reader=FakeReader(), sender=FakeSender(), group_refresh_sec=0)
    try:
        rt_bad.reload_brain()
        check(False, "缺 ai.base_url/api_key 应抛")
    except RuntimeError:
        check(True, "缺 ai 配置 -> RuntimeError（建不出模型客户端就 fail-closed）")
    check(rt_bad.brain is None, "失败后 rt.brain 仍是 None（没有半成品）")

    # 没有 ai 的配置：start() 不得自动建脑（老调用点/最小构造行为不变）
    check(rt_bad._cfg_can_build_brain() is False, "_cfg_can_build_brain: 缺 ai -> False")
    check(rt._cfg_can_build_brain() is True, "_cfg_can_build_brain: 有 ai -> True")


# ------------------------------------------------------------------ 5. 派发表/依赖表
def case_dispatch_and_table():
    print("\n5) 派发表 / 依赖表：#2/#3/#4/#8/#9/#10/#11 = objectified，activation 全部有实现")
    steps = bot._hot_switch_activation_steps()
    check(set(steps) == {"cfg", "brain", "stickers", "states", "identity", "persona",
                         "reader", "sender", "group_names", "webapp",
                         "readonly", "limits", "digest", "catchup", "channels"},
          "派发表 15 步（含 #14/#15/#16/#20/#22 的新步骤）")
    check(list(steps) == ["cfg", "brain", "stickers", "states", "identity", "persona",
                          "reader", "sender", "group_names", "webapp",
                          "readonly", "limits", "digest", "catchup", "channels"],
          "执行顺序固定（配置->脑->表情->群状态->身份->人设->通道->群名->webapp->闸/限频/线程/游标）")
    check(bot._HOT_SWITCH_ACTIVATED == frozenset(steps), "白名单 == 派发表键（唯一声明处）")

    deps = {d["id"]: d for d in bot._HOT_SWITCH_DEPENDENCIES}
    check(len(deps) == 22, "依赖表仍是 22 项")
    for dep_id, activation in ((2, "cfg"), (3, "stickers"), (4, "brain"),
                               (8, "states"), (9, "identity"), (10, "persona"),
                               (11, "webapp")):
        check(deps[dep_id]["status"] == "objectified"
              and deps[dep_id]["activation"] == activation,
              "依赖表 #%d = objectified / activation=%s" % (dep_id, activation))
    blockers = bot._hot_switch_blockers()
    check(blockers == [], "blocker 清零（阶段 4b 第 5 步：22 项全部 objectified/not_switched）")
    check(all(d["activation"] in bot._HOT_SWITCH_ACTIVATED
              for d in bot._HOT_SWITCH_DEPENDENCIES if d["status"] == "objectified"),
          "每个 objectified 项的 activation 都在派发表里（没有假声明）")
    report = bot._hot_switch_report()
    check(report["status"] == "ready" and report["restart_reasons"] == [],
          "热切报告 ready（可用；restart_reasons 空）")


# ------------------------------------------------------------------ 6. R1
async def case_r1_freshness():
    print("\n6) R1：hot_switch 拒绝 attach 运行时 / 复用旧 reader / 复用旧 brain")
    # 6.1 工厂返回 attach 运行时（attached=True）
    root, regpath, old, target = new_registry_dir("obj234-r1a-")
    old_rt = FakeRuntime(old)
    old_rt.attached = False
    reused = FakeRuntime(old)
    reused.attached = True
    try:
        await art.hot_switch(Registry(regpath), "target", old_runtimes=[old_rt],
                             runtime_factory=lambda account, generation=None: reused)
        check(False, "attach 运行时应被拒")
    except SwitchUnconfirmed as exc:
        check(getattr(exc, "reason", "") == "reused_runtime",
              "attach 运行时 -> SwitchUnconfirmed(reason=reused_runtime)")
        check(exc.context.get("reason") == "reused_runtime", "context 带 reason=reused_runtime")
        checks = [p.get("check") for p in exc.context.get("problems") or []]
        check("runtime_attached" in checks, "problems 指出 runtime_attached")
    check(read_json(regpath)["selected"] == "target",
          "已 select（失败矩阵如实：注册表已切、生产保持停止）")
    check(reused.stops == 1, "被拒的运行时已停（不留句柄）")

    # 6.2 工厂复用旧 reader
    root2, regpath2, old2, target2 = new_registry_dir("obj234-r1b-")
    old_rt2 = FakeRuntime(old2)
    shared_reader = old_rt2.reader
    bad = FakeRuntime(target2)
    bad.reader = shared_reader
    try:
        await art.hot_switch(Registry(regpath2), "target", old_runtimes=[old_rt2],
                             runtime_factory=lambda account, generation=None: bad)
        check(False, "复用旧 reader 应被拒")
    except SwitchUnconfirmed as exc:
        checks = [p.get("check") for p in exc.context.get("problems") or []]
        check(exc.context.get("reason") == "reused_runtime", "复用旧 reader -> reused_runtime")
        check("reused_reader" in checks, "problems 指出 reused_reader")
    check(bad.stops == 1, "复用旧 reader 的新对象已停")

    # 6.3 工厂复用旧 brain
    root3, regpath3, old3, target3 = new_registry_dir("obj234-r1c-")
    old_rt3 = FakeRuntime(old3)
    old_rt3.brain = types.SimpleNamespace(name="old-brain")
    bad3 = FakeRuntime(target3)
    bad3.brain = old_rt3.brain
    try:
        await art.hot_switch(Registry(regpath3), "target", old_runtimes=[old_rt3],
                             runtime_factory=lambda account, generation=None: bad3)
        check(False, "复用旧 brain 应被拒")
    except SwitchUnconfirmed as exc:
        checks = [p.get("check") for p in exc.context.get("problems") or []]
        check("reused_brain" in checks, "problems 指出 reused_brain（#4 的假成功也被拦）")
    check(bad3.starts == 0, "假运行时从未 start（在 start 之前就拦住）")

    # 6.4 全新的一套对象：正常通过（对照，证明上面不是「一律拒绝」）
    root4, regpath4, old4, target4 = new_registry_dir("obj234-r1d-")
    old_rt4 = FakeRuntime(old4)
    good = FakeRuntime(target4)
    result = await art.hot_switch(Registry(regpath4), "target", old_runtimes=[old_rt4],
                                  runtime_factory=lambda account, generation=None: good)
    check(result["status"] == "switched" and good.starts == 1,
          "全新对象 -> 正常热切（R1 不是假阳性）")


# ------------------------------------------------------------------ 7. R2
async def case_r2_latch():
    print("\n7) R2 闩锁：失败后同目标冷却期内拒绝、不降级；Rejected 不闩锁；成功清闩锁")
    bot._clear_hot_switch_latch()
    saved_report = bot._hot_switch_report
    saved_runtime = bot._ACCOUNT_RUNTIME
    saved_hot = art.hot_switch
    root, regpath, old, target = new_registry_dir("obj234-r2-")
    old_rt = FakeRuntime(old)
    old_rt.running = True
    bot._hot_switch_report = lambda: {"status": "ready", "reason": "", "blockers": [],
                                      "restart_reasons": []}
    bot._ACCOUNT_RUNTIME = old_rt
    calls = []

    async def boom(*args, **kwargs):
        calls.append(1)
        raise art.SwitchUnconfirmed("switch_unconfirmed", "假失败",
                                    reason="build_failed", generation=2)

    art.hot_switch = boom
    try:
        try:
            await bot._account_hot_switch(Registry(regpath), "target")
            check(False, "假失败应抛 SwitchUnconfirmed")
        except SwitchUnconfirmed as exc:
            check(exc.code == "switch_unconfirmed", "首次失败原样抛 SwitchUnconfirmed")
        check(len(calls) == 1, "首次尝试调用了一次 hot_switch")
        latch = bot._hot_switch_latch_state()
        check(latch["active"] is True and latch["account"] == "target",
              "失败后闩锁 active，记录目标")
        check(latch["code"] == "switch_unconfirmed" and latch["reason"] == "build_failed",
              "闩锁记录 code/reason（排障可定位）")
        check(latch["cooldown_sec"] == bot._hot_switch_latch_sec(),
              "闩锁冷却来自 config.runtime.hot_switch_latch_sec")

        # 第二次同一目标：闩锁直接拒绝，**不进 hot_switch**（不再半切换一次）
        try:
            await bot._account_hot_switch(Registry(regpath), "target")
            check(False, "闩锁期内同目标应抛")
        except SwitchUnconfirmed as exc:
            check(exc.code == "hot_switch_latched", "闩锁期内同目标 -> hot_switch_latched")
            check(exc.context.get("reason") == "hot_switch_latched", "context.reason 一致")
        check(len(calls) == 1, "闩锁期内没有再次调用 hot_switch（不自动重试）")

        # 生产已停时，换一个目标也一样拒绝（不假装「换一个号就没事」）
        old_rt.running = False
        try:
            await bot._account_hot_switch(Registry(regpath), "old")
            check(False, "生产已停 + 闩锁 -> 任何目标都应抛")
        except SwitchUnconfirmed as exc:
            check(exc.code == "hot_switch_latched", "生产已停 -> 换目标也 hot_switch_latched")
        check(len(calls) == 1, "换目标也没有调用 hot_switch")

        # 冷却到期（latch_sec=0）：闩锁不再 active
        saved_sec = bot._hot_switch_latch_sec
        bot._hot_switch_latch_sec = lambda: 0.0
        try:
            check(bot._hot_switch_latch_state()["active"] is False,
                  "冷却 0 秒 -> 闩锁不再 active（冷却语义可配）")
            # 冷却过期后再次失败必须能**重新上锁**（不能因为旧记录还在就跳过）
            bot._latch_hot_switch("second", SwitchUnconfirmed("y", "假", reason="start_failed"))
            state = bot._hot_switch_latch_state()
            check(state["account"] == "second" and state["reason"] == "start_failed",
                  "冷却过期后的新失败会重新上锁（不沿用旧记录）")
        finally:
            bot._hot_switch_latch_sec = saved_sec

        # SwitchRejected（校验阶段，生产没动）不闩锁
        bot._clear_hot_switch_latch()
        old_rt.running = True

        async def reject(*args, **kwargs):
            calls.append(1)
            raise SwitchRejected("account_disabled", "假拒绝")

        art.hot_switch = reject
        try:
            await bot._account_hot_switch(Registry(regpath), "target")
            check(False, "SwitchRejected 应原样抛")
        except SwitchRejected:
            check(True, "SwitchRejected 原样抛")
        check(bot._hot_switch_latch_state()["active"] is False,
              "SwitchRejected 不闩锁（生产没动，改好配置可重试）")

        # 成功 -> 清闩锁
        bot._latch_hot_switch("other", SwitchUnconfirmed("x", "假", reason="build_failed"))
        check(bot._hot_switch_latch_state()["active"] is True, "预先放一个闩锁")

        async def ok(*args, **kwargs):
            return {"status": "switched", "account": "target", "generation": 2,
                    "state": "locked", "previous": "old", "hot_switched": True,
                    "elapsed_sec": 0.01, "runtime_describe": {}}

        art.hot_switch = ok
        out = await bot._account_hot_switch(Registry(regpath), "target")
        check(out["status"] == "switched" and out["hot_switched"] is True,
              "不同目标 + 生产在跑 -> 允许尝试（闩锁只锁同一目标/生产已停）")
        check(bot._hot_switch_latch_state()["active"] is False, "成功 -> 清闩锁")

        # 运行时在但没在跑（无闩锁）：直接 500 语义，不返回 unavailable（不静默降级）
        bot._clear_hot_switch_latch()
        old_rt.running = False
        try:
            await bot._account_hot_switch(Registry(regpath), "target")
            check(False, "生产已停应抛")
        except SwitchUnconfirmed as exc:
            check(exc.code == "runtime_not_running",
                  "生产已停 -> runtime_not_running（不再 unavailable -> 软重启）")

        # 运行时还没建（None）：保持既有 unavailable（main 没走完，软重启是唯一路）
        bot._ACCOUNT_RUNTIME = None
        outcome = await bot._account_hot_switch(Registry(regpath), "target")
        check(outcome["status"] == "unavailable", "运行时不存在的既有语义未改（unavailable）")
    finally:
        art.hot_switch = saved_hot
        bot._hot_switch_report = saved_report
        bot._ACCOUNT_RUNTIME = saved_runtime
        bot._clear_hot_switch_latch()


# ------------------------------------------------------------------ 8. 默认等价
async def case_default_equivalence():
    print("\n8) 默认启动等价：#2/#3/#4 的对象化不影响 import 期的派生值")
    check(bot._ACCT == "", "测试进程没有 BOT_ACCOUNT（默认路径）")
    expect = manual_derive(bot.CFG)
    got = {name: getattr(bot, name) for name in DERIVED_NAMES if name != "CFG_EPOCH"}
    got["_SELF_NAMES"] = sorted(bot._SELF_NAMES)
    check(dump(got) == dump(expect), "import 期派生值 == 手写推导（真实 config.yaml）")
    check(bot.STICKERS.prefer_whale is art.sticker_prefer_whale(bot.CFG),
          "import 期表情库开关 == 唯一实现")

    # attach 模式：不建脑/表情库（零副作用），只挂引用
    from app.runtime import BotRuntime, TaskSpec
    inner_reader, inner_sender = FakeReader(), FakeSender()
    inner = BotRuntime(reader=inner_reader, sender=inner_sender,
                       tasks=[TaskSpec("poll", blocking())], name="inner")
    await inner.start()
    try:
        rt = await bot._attach_account_runtime(inner)
        check(rt.attached is True, "attach 运行时 attached=True")
        check(rt.brain is bot.brain and rt.stickers is bot.STICKERS,
              "attach 只挂进程已有 brain/表情库的引用（不新建对象 = 零副作用）")
    finally:
        await inner.stop()


# ------------------------------------------------------------------ main
async def main_async():
    logging.basicConfig(level=logging.CRITICAL)
    case_derived_binding()
    case_derived_fail_closed()
    case_stickers_objectified()
    case_brain_objectified()
    case_dispatch_and_table()
    await case_r1_freshness()
    await case_default_equivalence()
    await case_r2_latch()


def _restore_env():
    for key, value in _SAVED_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    if _OLD_DATA_ROOT is None:
        os.environ.pop("WXBOT_DATA_ROOT", None)
    else:
        os.environ["WXBOT_DATA_ROOT"] = _OLD_DATA_ROOT
    os.environ.pop("BOT_PORT", None)


def main():
    logging.basicConfig(level=logging.CRITICAL)
    try:
        asyncio.run(main_async())
    finally:
        _restore_env()
    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败"
              % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
