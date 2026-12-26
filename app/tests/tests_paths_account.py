# -*- coding: utf-8 -*-

from __future__ import annotations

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

_TMP = Path(tempfile.mkdtemp(prefix="paths4a-"))
_LEGACY = _TMP / "legacy"
_DATA_ROOT = _TMP / "v2data"
(_LEGACY / "data").mkdir(parents=True, exist_ok=True)
(_LEGACY / "stickers").mkdir(parents=True, exist_ok=True)
_DATA_ROOT.mkdir(parents=True, exist_ok=True)
_OLD_DATA_ROOT = os.environ.get("WXBOT_DATA_ROOT")
os.environ["WXBOT_DATA_ROOT"] = str(_DATA_ROOT)
_SAVED_ENV = {k: os.environ.pop(k, None) for k in ("BOT_USE_SELECTED", "BOT_ACCOUNT")}

import admin.webapp as webapp                                  # noqa: E402
import app.account_runtime as art                              # noqa: E402
import app.bot as bot                                          # noqa: E402
import llm.brain as brain                                      # noqa: E402
from accounts.private import resolve_ai_settings                # noqa: E402

RESULTS = {"pass": 0, "fail": 0}

#: 建 Brain 的最小 ai 段（离线；不写 prompt 日志）
AI_CFG = {
    "base_url": "http://127.0.0.1:9/v1", "api_key": "test-key", "model": "cfg-model",
    "temperature": 0.8, "max_tokens": 300, "ttfb_timeout": 15.0,
    "request_timeout": 5.0, "log_prompts": False, "summary_keep_messages": 11,
}

#: AccountRuntime.reload_brain 吃的是**整份 config**（ai 段在其中），不是 ai 段本身
FULL_CFG = {"ai": dict(AI_CFG), "behavior": {"summary_keep_messages": 11},
            "bot": {"name": "paths-test", "groups": []},
            # 本套测的是“旧按号路径仍能被解析”，用迁移期开关保留旧读取顺序
            "accounts": {"sticker_legacy_fallback": True}}


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def dump(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)


def write_json(path, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def make_account(acct_id="acct_a"):
    return types.SimpleNamespace(id=acct_id, subject_id="wxid_" + acct_id)


def make_persona(name="p.md"):
    p = _TMP / name
    if not p.is_file():
        p.write_text("人设\n", encoding="utf-8")
    return p


def make_brain(**kwargs):
    kwargs.setdefault("persona_path", str(make_persona()))
    kwargs.setdefault("kb_dir", str(_TMP / "kb"))
    return brain.Brain(dict(AI_CFG), **kwargs)


# ------------------------------------------------------------------ 1. 默认等价
def case_default_equivalence():
    print("\n1) #12/#13 默认等价：无账号 = 迁移前路径/内容（不合并）")
    brain.set_active_account("")
    webapp._ACTIVE_APP = None
    public = write_json(_LEGACY / "data" / "ai_settings.json",
                        {"active_model": "PUBLIC", "temperature": 0.5,
                         "providers": [{"id": "legacy"}]})
    old_base, old_data_dir = webapp.BASE_DIR, brain.DATA_DIR
    webapp.BASE_DIR = _LEGACY
    brain.DATA_DIR = _LEGACY / "data"
    try:
        check(webapp._ai_settings_path({}) == public,
              "webapp._ai_settings_path(无账号) == data/ai_settings.json（逐字节同路径）")
        check(webapp._stickers_dir({}) == _LEGACY / "stickers",
              "webapp._stickers_dir(无账号) == stickers/（逐字节同路径）")
        custom = _TMP / "custom-ai.json"
        check(webapp._ai_settings_path({"web": {"ai_settings_file": str(custom)}}) == custom,
              "web.ai_settings_file 仍然最优先（测试/多实例隔离）")
        custom2 = _TMP / "custom-stickers"
        check(webapp._stickers_dir({"web": {"stickers_dir": str(custom2)}}) == custom2,
              "web.stickers_dir 仍然最优先")

        check(brain.ai_settings_path() == public,
              "brain.ai_settings_path(无账号) == 迁移前 data/ai_settings.json")
        raw = read_json(public)
        check(brain.read_ai_settings() == raw,
              "brain.read_ai_settings(无账号) 与直接 json.load 完全相同（不合并、不加内置键）")

        b = make_brain()
        check(b.account_id == "" and Path(b._settings_path) == public,
              "Brain(无账号)._settings_path == 迁移前路径")
        check(b.model == "PUBLIC" and abs(float(b.temperature) - 0.5) < 1e-9,
              "Brain(无账号) 读的是同一份文件（模型/温度）")
        check(brain.active_account_id() == "",
              "模块级没有绑定账号（默认启动不绑）")
    finally:
        webapp.BASE_DIR, brain.DATA_DIR = old_base, old_data_dir


# ------------------------------------------------------------------ 2. 按号路径
def case_per_account_paths():
    print("\n2) #12 按号：account_id / BOT_ACCOUNT 两条入口一致（webapp == brain）")
    brain.set_active_account("")
    webapp._ACTIVE_APP = None
    per_ai = write_json(_LEGACY / "data" / "ai_settings.acct_a.json",
                        {"active_model": "PER", "temperature": 0.11})
    per_dir = _LEGACY / "data" / "stickers" / "acct_a"
    per_dir.mkdir(parents=True, exist_ok=True)
    write_json(per_dir / "index.json", [{"file": "a.jpg", "md5": "m1", "count": 1}])
    cfg_fb = {"accounts": {"sticker_legacy_fallback": True}}
    old_base, old_data_dir = webapp.BASE_DIR, brain.DATA_DIR
    webapp.BASE_DIR = _LEGACY
    brain.DATA_DIR = _LEGACY / "data"
    try:
        check(webapp._ai_settings_path({}, account_id="acct_a") == per_ai,
              "webapp._ai_settings_path(account_id) == data/ai_settings.acct_a.json")
        check(webapp._stickers_dir(cfg_fb, account_id="acct_a") == per_dir,
              "开关 true：webapp._stickers_dir(account_id) == data/stickers/acct_a")
        check(webapp._stickers_dir({}, account_id="acct_a_default") != per_dir,
              "默认 false：同一入口不回落旧按号目录（走本号空库）")
        check(brain.ai_settings_path("acct_a") == per_ai,
              "brain.ai_settings_path(account_id) 与 webapp 同一路径")
        check(brain.read_ai_settings(account_id="acct_a") == read_json(per_ai),
              "brain.read_ai_settings(account_id) 无共享池/override 时 = 旧按号文件原样")

        os.environ["BOT_ACCOUNT"] = "acct_a"
        check(webapp._ai_settings_path({}) == per_ai,
              "BOT_ACCOUNT 环境仍被 webapp 认（迁移期入口）")
        check(webapp._stickers_dir(cfg_fb) == per_dir,
              "BOT_ACCOUNT 环境 + 开关 true 仍认旧按号表情库")
        check(brain.ai_settings_path() == per_ai,
              "BOT_ACCOUNT 环境仍被 brain 认（默认没绑上下文）")
        check(brain.read_ai_settings() == read_json(per_ai),
              "BOT_ACCOUNT 环境读取不合并（与迁移前同值）")
    finally:
        os.environ.pop("BOT_ACCOUNT", None)
        webapp.BASE_DIR, brain.DATA_DIR = old_base, old_data_dir


# ------------------------------------------------------------------ 3. runtime / app.state
def case_runtime_and_app_state():
    print("\n3) #12 运行时/app.state：路径从 runtime 取；重绑后页面跟新号；不串 app")
    brain.set_active_account("")
    webapp._ACTIVE_APP = None
    per_ai = write_json(_LEGACY / "data" / "ai_settings.acct_rt.json",
                        {"active_model": "RT", "temperature": 0.22})
    per_dir = _LEGACY / "data" / "stickers" / "acct_rt"
    per_dir.mkdir(parents=True, exist_ok=True)
    write_json(per_dir / "index.json", [{"file": "a.jpg", "md5": "m2", "count": 1}])
    old_base, old_data_dir = webapp.BASE_DIR, brain.DATA_DIR
    webapp.BASE_DIR = _LEGACY
    brain.DATA_DIR = _LEGACY / "data"
    try:
        rt = art.AccountRuntime(make_account("acct_rt"), config=dict(FULL_CFG),
                                base_dir=str(_LEGACY), persona_path=str(make_persona()))
        rt.reload_stickers()
        check(Path(rt.stickers.dir) == per_dir and rt.stickers_dir == per_dir,
              "AccountRuntime.stickers_dir == 按号表情库（与 StickerBook 同一个值）")
        check(rt.ai_settings_path == per_ai,
              "AccountRuntime.ai_settings_path == 按号模型设置")
        check(webapp._ai_settings_path({}, runtime=rt) == per_ai,
              "webapp._ai_settings_path(runtime) 用 runtime 的解析结果")
        check(webapp._stickers_dir({}, runtime=rt) == per_dir,
              "webapp._stickers_dir(runtime) 用 runtime 的表情库对象")

        b = rt.reload_brain()
        check(b.account_id == "acct_rt" and Path(b._settings_path) == per_ai,
              "reload_brain：脑自带账号 + 按号设置路径")
        check(b.model == "RT",
              "reload_brain：模型来自按号设置文件")
        check(brain.active_account_id() == "acct_rt",
              "reload_brain：模块级读取已绑到本号（member_digest 等读者同源）")
        check(brain.read_ai_settings() == read_json(per_ai),
              "模块级 read_ai_settings 读到同一份按号设置")

        cfg = dict(FULL_CFG)
        deps = types.SimpleNamespace(cfg=cfg)
        app = types.SimpleNamespace(state=types.SimpleNamespace(
            cfg=cfg, runtime=None, account_id="", router_deps=deps))
        webapp._ACTIVE_APP = app
        check(webapp._ai_settings_path(cfg) == _LEGACY / "data" / "ai_settings.json",
              "绑定前：页面仍走无账号路径（不猜 selected）")
        summary = webapp.rebind_account_state(app, cfg=cfg, brain=b, runtime=rt,
                                              generation=7)
        check(app.state.runtime is rt and app.state.account_id == "acct_rt",
              "rebind_account_state(runtime=) 写入 app.state（account_id 跟随）")
        check("runtime" in summary["changed"] and summary["ok"] is True,
              "rebind 摘要包含 runtime")
        check(webapp._ai_settings_path(cfg) == per_ai,
              "绑定后：页面模型设置 = 新号（不自己按进程环境拼）")
        check(webapp._stickers_dir(cfg) == per_dir,
              "绑定后：页面表情库 = 新号")
        other_cfg = {"web": {}}
        check(webapp._ai_settings_path(other_cfg) == _LEGACY / "data" / "ai_settings.json",
              "别的 cfg 不套用本 app 的账号（同进程多 app 不串号）")
        check(deps.cfg is cfg,
              "router_deps.cfg 仍是同一份配置（#11 契约不变）")
    finally:
        webapp._ACTIVE_APP = None
        brain.set_active_account("")
        webapp.BASE_DIR, brain.DATA_DIR = old_base, old_data_dir


# ------------------------------------------------------------------ 4. 合并优先级
def case_merge_priority():
    print("\n4) #13 合并：旧按号文件为底稿 + 共享池 + override；builtin 不覆盖")
    brain.set_active_account("")
    legacy = _TMP / "merge-legacy"
    root = _TMP / "merge-data"
    (legacy / "data").mkdir(parents=True, exist_ok=True)
    (root / "shared").mkdir(parents=True, exist_ok=True)
    (root / "accounts" / "acct_m").mkdir(parents=True, exist_ok=True)
    per = write_json(legacy / "data" / "ai_settings.acct_m.json",
                     {"active_model": "LEGACY", "temperature": 0.1,
                      "providers": [{"id": "legacy"}]})
    write_json(root / "shared" / "ai_settings.json",
               {"active_model": "SHARED", "providers": [{"id": "shared"}],
                "search": {"enabled": False}})
    write_json(root / "accounts" / "acct_m" / "ai_settings.override.json",
               {"temperature": 0.77})
    old_root = os.environ.get("WXBOT_DATA_ROOT")
    os.environ["WXBOT_DATA_ROOT"] = str(root)
    old_data_dir = brain.DATA_DIR
    brain.DATA_DIR = legacy / "data"
    try:
        res = resolve_ai_settings("acct_m", base_dir=legacy)
        check(res["_resolve"]["sources"].get("active_model") == "global"
              and res["_resolve"]["sources"].get("temperature") == "override",
              "前置：合并器判定 active_model=global / temperature=override")
        data = brain.read_ai_settings(account_id="acct_m", base_dir=legacy)
        check(data.get("active_model") == "SHARED",
              "共享池显式键覆盖旧按号文件")
        check(abs(float(data.get("temperature")) - 0.77) < 1e-9,
              "账号 override 最高（温度 0.77）")
        check(data.get("providers") == [{"id": "shared"}],
              "共享池 providers 生效（模型池共享）")
        check("image_temperature" not in data,
              "builtin 默认**不**覆盖底稿（没配过的键不凭空出现）")

        # 没文件的账号：仍是 {}（不是内置默认）—— 用一个连公共文件都没有的读根
        empty_legacy = _TMP / "merge-empty"
        empty_root = _TMP / "merge-empty-data"
        (empty_legacy / "data").mkdir(parents=True, exist_ok=True)
        empty_root.mkdir(parents=True, exist_ok=True)
        _keep_root = os.environ.get("WXBOT_DATA_ROOT")
        os.environ["WXBOT_DATA_ROOT"] = str(empty_root)
        try:
            empty = brain.read_ai_settings(account_id="acct_empty", base_dir=empty_legacy)
        finally:
            if _keep_root is None:
                os.environ.pop("WXBOT_DATA_ROOT", None)
            else:
                os.environ["WXBOT_DATA_ROOT"] = _keep_root
        check(empty == {},
              "账号一份文件都没有 -> {}（绝不把 builtin 当成用户配置）")

        # 坏 override：不抛，底稿照读
        (root / "accounts" / "acct_bad").mkdir(parents=True, exist_ok=True)
        bad = root / "accounts" / "acct_bad" / "ai_settings.override.json"
        bad.write_text("{not json", encoding="utf-8")
        write_json(legacy / "data" / "ai_settings.acct_bad.json",
                   {"active_model": "BAD-BASE"})
        bad_data = brain.read_ai_settings(account_id="acct_bad", base_dir=legacy)
        check(bad_data.get("active_model") == "BAD-BASE",
              "坏 override 不抛、底稿照读（read_ai_settings 的绝不抛契约）")

        # Brain 实例：合并结果驱动模型/温度；共享池改动可热加载
        b = make_brain(account_id="acct_m", base_dir=str(legacy), settings_path=str(per))
        check(b.model == "SHARED" and abs(float(b.temperature) - 0.77) < 1e-9,
              "Brain(按号) 应用合并结果（共享池模型 + override 温度）")
        write_json(root / "shared" / "ai_settings.json",
                   {"active_model": "SHARED-2", "providers": [{"id": "shared"}]})
        try:
            st = (root / "shared" / "ai_settings.json").stat()
            os.utime(root / "shared" / "ai_settings.json", (st.st_atime, st.st_mtime + 2))
        except OSError:
            pass
        b._apply_ai_settings()
        check(b.model == "SHARED-2",
              "共享池文件改动 -> mtime 门控命中、热加载（不再只看旧按号文件）")

        # 默认（无账号）：即使共享池存在也不合并
        write_json(legacy / "data" / "ai_settings.json", {"active_model": "PUBLIC"})
        b0 = make_brain()
        check(b0.model == "PUBLIC",
              "Brain(无账号) 不读共享池/override（默认行为与旧一致）")
        check(brain.read_ai_settings() == {"active_model": "PUBLIC"},
              "模块级无账号读取 = 公共文件原样")
    finally:
        brain.set_active_account("")
        brain.DATA_DIR = old_data_dir
        if old_root is None:
            os.environ.pop("WXBOT_DATA_ROOT", None)
        else:
            os.environ["WXBOT_DATA_ROOT"] = old_root


# ------------------------------------------------------------------ 5. 依赖表/激活
def case_dependency_and_activation():
    print("\n5) 依赖表/激活：#12/#13 objectified；激活绑定模块级/传 runtime；缺路径先抛")
    brain.set_active_account("")
    deps = {d["id"]: d for d in bot._HOT_SWITCH_DEPENDENCIES}
    check(deps[12]["status"] == "objectified" and deps[12]["activation"] == "webapp",
          "依赖表 #12 = objectified / activation=webapp")
    check(deps[13]["status"] == "objectified" and deps[13]["activation"] == "brain",
          "依赖表 #13 = objectified / activation=brain")
    blockers = sorted(b["id"] for b in bot._hot_switch_blockers())
    check(blockers == [],
          "blocker 清零（第 5 步已清 #14/#15/#16/#20/#22）")
    report = bot._hot_switch_report()
    check(report["status"] == "ready" and report["restart_reasons"] == [],
          "热切报告 ready（可用；restart_reasons 空）")

    per = _TMP / "act-ai.json"
    fake_brain = types.SimpleNamespace(_settings_path=per, sandbox_groups=set())
    saved_brain = bot.brain
    try:
        rt = types.SimpleNamespace(account_id="acct_act", base_dir=str(_LEGACY),
                                   brain=fake_brain)
        bot._activate_brain_step(rt)
        check(bot.brain is fake_brain,
              "_activate_brain_step：全局脑换成新号的")
        check(brain.active_account_id() == "acct_act",
              "_activate_brain_step：模块级读取绑到新号（#13）")
        check(brain.ai_settings_path() == per,
              "绑定后模块级 ai_settings_path 用脑的设置路径")
    finally:
        bot.brain = saved_brain
        brain.set_active_account("")

    # #12：_activate_webapp_step 把 runtime 传给 rebind_account_state
    saved_app = getattr(bot, "_WEBAPP_APP", None)
    saved_active = webapp._ACTIVE_APP
    cfg = {"web": {}}
    app = types.SimpleNamespace(state=types.SimpleNamespace(
        cfg={}, runtime=None, account_id="", router_deps=None))
    stickers = types.SimpleNamespace(dir=str(_LEGACY / "stickers" / "acct_act"))
    rt2 = types.SimpleNamespace(account_id="acct_act", cfg=cfg, brain=fake_brain,
                                stickers=stickers, base_dir=str(_LEGACY))
    try:
        bot._WEBAPP_APP = app
        bot._activate_webapp_step(rt2, {"generation": 3})
        check(app.state.runtime is rt2,
              "_activate_webapp_step：app.state.runtime = 新运行时（#12）")
        check(app.state.cfg is cfg and app.state.account_id == "acct_act",
              "_activate_webapp_step：cfg/账号 id 一并重绑")
    finally:
        bot._WEBAPP_APP = saved_app
        webapp._ACTIVE_APP = saved_active

    # 激活前校验：有账号的脑缺 _settings_path -> 改状态之前抛
    saved = (bot.wf, bot.sender, bot._ACCOUNT_RUNTIME, bot.STATES)
    try:
        broken = types.SimpleNamespace(
            reader=object(), sender=object(), cfg={"bot": {}, "behavior": {}},
            brain=types.SimpleNamespace(sandbox_groups=set()), stickers=object(),
            states={"g": types.SimpleNamespace(alias="g", sandbox=False)},
            account_id="acct_act", persona_path=_TMP / "p.md")
        try:
            bot._activate_hot_switch_runtime(broken, {})
            check(False, "缺模型设置路径应抛")
        except RuntimeError as exc:
            check("#13" in str(exc) or "模型设置路径" in str(exc),
                  "缺设置路径 -> RuntimeError（#13 激活前校验）")
        check(bot.wf is saved[0] and bot.sender is saved[1],
              "校验失败时通道一个字节都没换（不半切换）")
    finally:
        bot.wf, bot.sender, bot._ACCOUNT_RUNTIME, bot.STATES = saved


# ------------------------------------------------------------------ main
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


def main():
    logging.basicConfig(level=logging.CRITICAL)
    try:
        case_default_equivalence()
        case_per_account_paths()
        case_runtime_and_app_state()
        case_merge_priority()
        case_dependency_and_activation()
    finally:
        _restore_env()
    print()
    total = RESULTS["pass"] + RESULTS["fail"]
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], total))
        return 1
    print("[OK] 共 %d 项全部通过" % total)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
