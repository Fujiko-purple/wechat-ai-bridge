# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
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

_TMP = Path(tempfile.mkdtemp(prefix="cfg-layer-"))
_OLD_DATA_ROOT = os.environ.get("WXBOT_DATA_ROOT")
os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "v2data")
_SAVED_ENV = {k: os.environ.pop(k, None)
              for k in ("BOT_USE_SELECTED", "BOT_ACCOUNT", "BOT_PORT",
                        "BOT_INTERNAL_PORT")}

import yaml                                                  # noqa: E402

import access                                                # noqa: E402
import app.account_runtime as art                            # noqa: E402
import app.bot as bot                                        # noqa: E402
from app import config_loader as cl                          # noqa: E402
from accounts import Account, Registry, Source               # noqa: E402
from accounts import aliases as al                           # noqa: E402

RESULTS = {"pass": 0, "fail": 0}


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


# ------------------------------------------------------------------ 假配置 / 假注册表
def make_fake_base():

    base = Path(tempfile.mkdtemp(prefix="cfg-base-"))
    common = {
        "bot": {"name": "公共机器人", "groups": [{"id": "g0@chatroom", "label": "公共群"}]},
        "behavior": {"history_turns": 10, "reply_with_at": True,
                     "nested": {"a": 1, "b": 2}, "max_replies_per_day": 200},
        "retrieve": {"recent_n": 40, "hit_n": 12},
        "weflow": {"kind": "weflow", "base_url": "http://127.0.0.1:9999", "token": "x"},
        "sender": {"mode": "manual"},
        "web": {"port": 8787, "enabled": True},
        "list_key": [1, 2, 3],
    }
    brother = {
        "bot": {"name": "账号甲", "expected_wxid": "wxid_demo001",
                "groups": [{"id": "g1@chatroom", "label": "实验群"}]},
        "behavior": {"nested": {"b": 99}, "max_replies_per_day": 50},
        "list_key": [9],
    }
    new = {
        "bot": {"name": "新号", "expected_wxid": "wxid_demo002",
                "groups": [{"id": "g2@chatroom", "label": "正式群"}]},
        "behavior": {"nested": {"a": 7}},
    }
    (base / "config.yaml").write_text(
        yaml.safe_dump(common, allow_unicode=True, sort_keys=False), encoding="utf-8")
    (base / "config.brother.yaml").write_text(
        yaml.safe_dump(brother, allow_unicode=True, sort_keys=False), encoding="utf-8")
    (base / "config.new.yaml").write_text(
        yaml.safe_dump(new, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return base


def make_registry(accounts, selected=None):
    path = Path(tempfile.mkdtemp(prefix="cfg-reg-")) / "accounts.json"
    data = {"schema": "accounts.v1", "selected": selected, "accounts": accounts}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def acct_json(subject, alias=None, state="locked", generation=1):
    item = {"subject_id": subject, "display_name": subject, "state": state,
            "handle_generation": generation, "enabled": True, "groups": [],
            "sources": [{"id": "s-" + subject, "role": "session", "location": ""}],
            "secrets": []}
    if alias is not None:
        item["alias"] = alias
    return item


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


def make_account(root, acct_id, subject, *, state="locked", generation=1):
    src = Path(root) / ("db_" + acct_id)
    src.mkdir(parents=True, exist_ok=True)
    return Account(id=acct_id, subject_id=subject, display_name=acct_id, state=state,
                   handle_generation=generation, enabled=True,
                   sources=[Source(id="s-" + acct_id, role="session", location=str(src))])


# ------------------------------------------------------------------ 1. load_config 本身
def case_load_config():
    print("\n1) load_config：公共 / 账号覆盖 / 深合并 / 缺文件 / 坏配置")
    base = make_fake_base()
    cfg = cl.load_config("", base_dir=base)
    check(cfg["bot"]["name"] == "公共机器人", "无账号 -> 只读 config.yaml")
    check(cfg["behavior"]["nested"] == {"a": 1, "b": 2}, "公共配置原样读出")

    merged = cl.load_config("brother", base_dir=base)
    check(merged["bot"]["name"] == "账号甲", "账号覆盖：同名标量被覆盖")
    check(merged["bot"]["expected_wxid"] == "wxid_demo001", "账号覆盖：新增键生效")
    check(merged["behavior"]["history_turns"] == 10, "深合并：公共键保留")
    check(merged["behavior"]["nested"] == {"a": 1, "b": 99}, "深合并：嵌套 dict 逐键合并")
    check(merged["behavior"]["max_replies_per_day"] == 50, "深合并：嵌套标量被覆盖")
    check(merged["list_key"] == [9], "list 是整体替换（不做元素合并）")
    check(merged["retrieve"] == {"recent_n": 40, "hit_n": 12}, "没覆盖的段原样继承")

    meta = cl.load_config_with_meta("brother", base_dir=base)
    check(meta["merged"] is True and meta["alias"] == "brother", "meta: merged/alias")
    check(meta["overlay_path"].endswith("config.brother.yaml"), "meta: 记录用了哪个覆盖文件")

    # 深合并函数本身（与迁移前内联版同语义）
    dst = {"a": {"x": 1, "y": 2}, "b": 5, "c": [1]}
    ret = cl.deep_merge(dst, {"a": {"y": 3, "z": 4}, "b": 6, "c": [7]})
    check(ret is dst, "deep_merge 原地修改并返回 dst")
    check(dst == {"a": {"x": 1, "y": 3, "z": 4}, "b": 6, "c": [7]}, "deep_merge 语义正确")

    missing = Path(tempfile.mkdtemp(prefix="cfg-empty-"))
    (missing / "config.yaml").write_text("bot:\n  name: 只有公共\n", encoding="utf-8")
    cfg2 = cl.load_config("brother", base_dir=missing)
    check(cfg2["bot"]["name"] == "只有公共", "覆盖文件不存在 -> 按公共配置继续")

    empty = Path(tempfile.mkdtemp(prefix="cfg-broken-"))
    try:
        cl.load_config("", base_dir=empty)
        check(False, "config.yaml 不存在应当抛 ConfigError")
    except cl.ConfigError:
        check(True, "config.yaml 不存在 -> ConfigError（fail-closed）")
    (empty / "config.yaml").write_text("- 1\n- 2\n", encoding="utf-8")
    try:
        cl.load_config("", base_dir=empty)
        check(False, "顶层不是对象应当抛")
    except cl.ConfigError:
        check(True, "顶层不是对象 -> ConfigError")


# ------------------------------------------------------------------ 2. alias 映射
def case_aliases():
    print("\n2) alias 映射：显式字段 / subject_id / 目录名 / 未知 / 非法名")
    reg = make_registry({
        "wxid_aaa_1111": acct_json("wxid_aaa", alias="brother"),
        "wxid_bbb_2222": acct_json("wxid_bbb", alias="new"),
        "plain_id": acct_json("wxid_ccc"),                      # 没 alias：id 就是短名
    })
    check(al.alias_for("wxid_aaa_1111", registry_path=reg) == "brother",
          "显式 alias 字段：id -> brother")
    check(al.alias_for("plain_id", registry_path=reg) == "plain_id",
          "没有 alias：id 本身就是短名")
    check(al.alias_for("wxid_aaa", registry_path=reg) == "brother",
          "subject_id 反查：wxid -> brother")
    check(al.alias_for("wxid_aaa_1111_abcd", registry_path=reg) == "brother",
          "微信目录名前缀（wxid_xxx_xxxx）-> brother")
    check(al.alias_for("完全不认识", registry_path=reg) == "完全不认识",
          "未知账号 -> 回落 id 本身（等价迁移前行为）")
    check(al.alias_for("", registry_path=reg) == "", "空 id -> 空")
    check(al.alias_for("wxid_aaa_1111", registry_path=Path("/nonexistent/accounts.json"))
          == "wxid_aaa_1111", "注册表不存在 -> 回落 id（不抛、不拦截启动）")
    bad = Path(tempfile.mkdtemp(prefix="cfg-badreg-")) / "accounts.json"
    bad.write_text("{不是 json", encoding="utf-8")
    check(al.alias_for("whatever", registry_path=bad) == "whatever",
          "坏注册表 -> 回落 id（绝不让映射拖挂启动）")

    check(al.is_safe_alias("brother") and al.is_safe_alias("账号甲"), "正常短名安全")
    for unsafe in ("", "../x", "a/b", "a\\b", "a\x00b", " x", "x ", "a" * 200):
        check(not al.is_safe_alias(unsafe), "非法短名被拒：%r" % (unsafe[:12],))

    mapping = al.aliases_map(reg)
    check(mapping["wxid_aaa_1111"] == "brother" and mapping["plain_id"] == "plain_id",
          "aliases_map 汇总正确")


# ------------------------------------------------------------------ 3. 映射生效
def case_alias_to_config():
    print("\n3) 映射生效：wxid 形态的账号 id 也能读到 config.<alias>.yaml")
    base = make_fake_base()
    reg = make_registry({
        "wxid_aaa_1111": acct_json("wxid_aaa", alias="brother"),
        "wxid_bbb_2222": acct_json("wxid_bbb", alias="new"),
    })
    meta = cl.load_config_with_meta("wxid_aaa_1111", base_dir=base, registry_path=reg)
    check(meta["cfg"]["bot"]["name"] == "账号甲", "按 alias 读到 brother 的配置")
    check(meta["alias"] == "brother", "meta.alias = brother")
    check(meta["overlay_path"].endswith("config.brother.yaml"), "实际文件 = config.brother.yaml")
    meta2 = cl.load_config_with_meta("wxid_bbb", base_dir=base, registry_path=reg)
    check(meta2["cfg"]["bot"]["name"] == "新号", "subject_id 形态也能命中 new")
    # 直接命中优先于映射（迁移前行为：BOT_ACCOUNT 是短名 -> 直接拼）
    direct = base / "config.wxid_aaa_1111.yaml"
    direct.write_text("bot:\n  name: 直接命中\n", encoding="utf-8")
    try:
        meta3 = cl.load_config_with_meta("wxid_aaa_1111", base_dir=base, registry_path=reg)
        check(meta3["cfg"]["bot"]["name"] == "直接命中",
              "config.<id>.yaml 直接存在时优先（不查映射）")
    finally:
        direct.unlink()


# ------------------------------------------------------------------ 4. 端口覆盖
def case_env_overrides():
    print("\n4) BOT_PORT 覆盖：顺序 = 公共 -> 端口 -> 账号覆盖")
    base = make_fake_base()
    os.environ["BOT_PORT"] = "18080"
    try:
        cfg = cl.load_config("", base_dir=base)
        check(cfg["web"]["port"] == 18080, "BOT_PORT 生效（无账号）")
        cfg2 = cl.load_config("brother", base_dir=base)
        check(cfg2["web"]["port"] == 18080, "BOT_PORT 对账号配置同样生效")
        os.environ["BOT_PORT"] = "not-a-port"
        cfg3 = cl.load_config("", base_dir=base)
        check(cfg3["web"]["port"] == 8787, "非法 BOT_PORT 忽略（保持 config.yaml 的值）")
    finally:
        os.environ.pop("BOT_PORT", None)
    check(cl.load_config("", base_dir=base)["web"]["port"] == 8787,
          "不设 BOT_PORT -> 与配置文件一致")

    # 启动器常驻后：bot 子进程只认 BOT_INTERNAL_PORT（优先于旧 BOT_PORT）
    os.environ["BOT_INTERNAL_PORT"] = "19090"
    try:
        cfg4 = cl.load_config("", base_dir=base)
        check(cfg4["web"]["port"] == 19090, "BOT_INTERNAL_PORT 覆盖生效")
        os.environ["BOT_PORT"] = "18080"
        cfg5 = cl.load_config("", base_dir=base)
        check(cfg5["web"]["port"] == 19090, "BOT_INTERNAL_PORT 优先于 BOT_PORT")
        os.environ["BOT_INTERNAL_PORT"] = "bad"
        cfg6 = cl.load_config("", base_dir=base)
        check(cfg6["web"]["port"] == 18080, "非法 BOT_INTERNAL_PORT 回落到 BOT_PORT")
    finally:
        os.environ.pop("BOT_INTERNAL_PORT", None)
        os.environ.pop("BOT_PORT", None)


# ------------------------------------------------------------------ 5. 默认行为等价
def case_default_equivalence():
    print("\n5) 默认行为等价：import app.bot 后 CFG 与手写「yaml + 深合并」逐键相同")
    legacy = Path(bot.BASE_DIR)
    manual = yaml.safe_load((legacy / "config.yaml").read_text(encoding="utf-8"))
    # 迁移前的内联合并逻辑（原样照抄用于对照）
    def _old_deep_merge(dst, src):
        for _k, _v in (src or {}).items():
            if isinstance(_v, dict) and isinstance(dst.get(_k), dict):
                _old_deep_merge(dst[_k], _v)
            else:
                dst[_k] = _v
        return dst
    _acct = (os.environ.get("BOT_ACCOUNT") or "").strip()
    if _acct:
        ovf = legacy / ("config.%s.yaml" % _acct)
        if ovf.exists():
            _old_deep_merge(manual, yaml.safe_load(ovf.read_text(encoding="utf-8")) or {})

    dump = lambda obj: json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
    check(bot._ACCT == "", "测试进程 import 时没有 BOT_ACCOUNT（默认路径）")
    check(dump(bot.CFG) == dump(manual),
          "bot.CFG == 手写 yaml+深合并（%d 字节 dump 完全一致）" % len(dump(bot.CFG)))
    check(dump(bot.CFG) == dump(cl.load_config("", base_dir=legacy)),
          "bot.CFG == config_loader.load_config('')（函数化没改语义）")
    check(bot.BOT is bot.CFG["bot"], "BOT is CFG['bot']（同一个对象，不是拷贝）")
    check(bot.BH is bot.CFG["behavior"], "BH is CFG['behavior']")
    check(bot.RET is bot.CFG.get("retrieve", {}), "RET is CFG.get('retrieve')")
    expect_names = bot.BOT.get("name_aliases") or [bot.BOT["name"]]
    check(bot.NAMES == expect_names, "NAMES 取值规则未变")
    check(bot._SELF_NAMES == set(bot.NAMES) | {bot.BOT["name"]}, "_SELF_NAMES 派生未变")
    check(bot.get_config() is bot.CFG, "get_config() 默认就是 CFG 本体")
    check(bot.get_cfg is bot.get_config, "get_cfg 是 get_config 的别名")
    check(bot.CFG_EPOCH >= 1, "CFG_EPOCH 在 import 期 +1（配置版本可观测）")

    # 账号路径的等价：BOT_ACCOUNT=brother 时，「手写合并」与 load_config('brother') 相同
    for alias in ("brother", "new"):
        ovf = legacy / ("config.%s.yaml" % alias)
        if not ovf.exists():
            continue
        expect = yaml.safe_load((legacy / "config.yaml").read_text(encoding="utf-8"))
        _old_deep_merge(expect, yaml.safe_load(ovf.read_text(encoding="utf-8")) or {})
        got = cl.load_config(alias, base_dir=legacy)
        check(dump(got) == dump(expect),
              "load_config(%r) == 手写合并（真实 config.%s.yaml）" % (alias, alias))


# ------------------------------------------------------------------ 6. AccountRuntime 字段
def case_runtime_fields():
    print("\n6) AccountRuntime：cfg/bot/bh/names/ret 字段 + 账号模式按号加载")
    base = make_fake_base()
    reg = make_registry({
        "wxid_aaa_1111": acct_json("wxid_aaa", alias="brother", state="ready"),
        "wxid_bbb_2222": acct_json("wxid_bbb", alias="new", state="ready"),
    })
    cfg = {"bot": {"name": "显式"}, "behavior": {"history_turns": 3},
           "retrieve": {"recent_n": 5}}
    rt = art.AccountRuntime(None, config=cfg)
    check(rt.cfg is cfg and rt.config is not cfg, "显式 config：cfg 原对象 / config 浅拷贝")
    check(rt.bot is cfg["bot"] and rt.bh is cfg["behavior"] and rt.ret is cfg["retrieve"],
          "bot/bh/ret 指向 cfg 的对应段")
    check(rt.names == ["显式"], "names 从 bot.name 派生")

    account = make_account(_TMP, "wxid_aaa_1111", "wxid_aaa")
    rt2 = art.AccountRuntime(account, base_dir=base, registry=Registry(reg))
    check(rt2.cfg["bot"]["name"] == "账号甲", "账号模式（base_dir+account，无 config）按号加载")
    check(rt2.config_alias == "brother", "config_alias 记录映射到的短名")
    check(rt2.config_source.endswith("config.brother.yaml"), "config_source 记录实际文件")
    check(rt2.config is not rt2.cfg, "config 是 cfg 的浅拷贝（给 BotRuntime/工厂用）")
    desc = rt2.describe()
    check(desc["config"]["alias"] == "brother" and desc["config"]["bot_name"] == "账号甲",
          "describe 暴露配置来源（排障：这个运行时读的是谁的配置）")
    json.dumps(desc, ensure_ascii=False)
    check(True, "describe（含 config 段）可 JSON 序列化")

    # reload_config：重载**本号**配置（配置改了/工厂建对象时用）
    rt2.reload_config()
    check(rt2.cfg["bot"]["name"] == "账号甲" and rt2.config_alias == "brother",
          "reload_config(默认=自己) 重载本号配置")

    other = make_account(_TMP, "wxid_bbb_2222", "wxid_bbb")
    try:
        rt2.reload_config(other.id)
        check(False, "reload_config 换号应当抛 ValueError")
    except ValueError:
        check(True, "reload_config 换号 -> ValueError（禁止半切换）")
    check(rt2.cfg["bot"]["name"] == "账号甲" and rt2.account_id == "wxid_aaa_1111",
          "被拒绝后配置与身份都没被改")
    # 无账号对象：reload_config 仅当「配置视图」（不假装有 Account）
    blank = art.AccountRuntime(None)
    blank.reload_config("brother", base_dir=base)
    check(blank.cfg["bot"]["name"] == "账号甲" and blank.account_id == "brother",
          "无账号对象 reload_config -> 只加载配置 + 记住 id（无 Account 对象）")

    # 账号模式没给 base_dir：不自动读配置（老调用点行为不变）
    rt3 = art.AccountRuntime(account)
    check(rt3.cfg == {}, "没给 base_dir -> 不自动加载（既有调用点行为不变）")


# ------------------------------------------------------------------ 7. hot_switch 按号 cfg
async def case_hot_switch_cfg():
    print("\n7) hot_switch：工厂按号建运行时 -> 切号后 cfg 变成目标账号的")
    base = make_fake_base()
    root = Path(tempfile.mkdtemp(prefix="cfg-hot-"))
    regpath = root / "accounts.json"
    old = make_account(root, "wxid_aaa_1111", "wxid_aaa", state="locked")
    target = make_account(root, "wxid_bbb_2222", "wxid_bbb", state="locked")
    regpath.write_text(json.dumps({
        "schema": "accounts.v1", "selected": "wxid_aaa_1111",
        "accounts": {"wxid_aaa_1111": acct_json("wxid_aaa", alias="brother"),
                     "wxid_bbb_2222": acct_json("wxid_bbb", alias="new")},
    }), encoding="utf-8")
    registry = Registry(regpath)

    old_rt = art.AccountRuntime(old, base_dir=base, registry=registry,
                                reader=FakeReader(), sender=FakeSender(), tasks=[])
    await old_rt.start()
    check(old_rt.cfg["bot"]["name"] == "账号甲", "旧运行时读的是账号甲配置")

    def factory(account, generation=None):
        # 4b 第 2 步的真工厂将来就长这样：**按号**加载配置，而不是拿进程 CFG
        return art.AccountRuntime(account, base_dir=base, registry=registry,
                                  reader=FakeReader(), sender=FakeSender(), tasks=[])

    result = await art.hot_switch(registry, "wxid_bbb_2222", old_runtimes=[old_rt],
                                  runtime_factory=factory, logged_in="wxid_bbb")
    new_rt = result["runtime"]
    check(result["status"] == "switched", "热切成功")
    check(new_rt.cfg["bot"]["name"] == "新号", "切号后新运行时 cfg = 目标账号（new）")
    check(new_rt.config_alias == "new", "新运行时 config_alias = new")
    check(old_rt.stopped, "旧运行时已停")
    check(new_rt.cfg is not old_rt.cfg, "新运行时没有复用旧配置对象")
    await new_rt.stop()


# ------------------------------------------------------------------ 8. 激活 cfg + 派发表
def case_activation_and_dispatch():
    print("\n8) 激活步骤 cfg + 派发表（白名单从派发表派生，声明=实现）")
    steps = bot._hot_switch_activation_steps()
    # 阶段 4b 第 5 步：再 +readonly(#14)/limits(#15)/digest(#16)/catchup(#20) -> 15 个步骤
    check(set(steps) == {"cfg", "brain", "stickers", "states", "identity", "persona",
                         "reader", "sender", "group_names", "webapp",
                         "readonly", "limits", "digest", "catchup", "channels"},
          "派发表 15 个步骤（含 #14/#15/#16/#20 的新步骤）")
    check(list(steps)[:2] == ["cfg", "brain"], "执行顺序：先配置、再脑（其它步骤的输入）")
    check(isinstance(bot._HOT_SWITCH_ACTIVATED, frozenset), "白名单是 frozenset（不可运行期加项）")
    check(bot._HOT_SWITCH_ACTIVATED == frozenset(steps), "白名单 == 派发表键（没有第二份清单）")
    objectified = [d for d in bot._HOT_SWITCH_DEPENDENCIES if d["status"] == "objectified"]
    check(all(d["activation"] in bot._HOT_SWITCH_ACTIVATED for d in objectified),
          "每个 objectified 项的 activation 都能在派发表里找到")

    base = make_fake_base()
    new_cfg = cl.load_config("new", base_dir=base)
    from prompts import persona_store
    saved = {"cfg": bot.CFG, "bot": bot.BOT, "bh": bot.BH, "names": list(bot.NAMES),
             "ret": bot.RET, "reply": bot.BH_REPLY_WITH_AT,
             "self": set(bot._SELF_NAMES), "acct_rt": bot._ACCOUNT_RUNTIME,
             "wf": bot.wf, "sender": bot.sender,
             "states": bot.STATES, "self_wxid": bot.SELF_WXID, "start_ts": bot.START_TS,
             "gn_reader": bot.GROUP_NAMES.reader,
             "gn_labels": dict(getattr(bot.GROUP_NAMES, "_labels", {}))}
    fake_reader, fake_sender = FakeReader(), FakeSender()
    fake_brain = types.SimpleNamespace(name="new-brain", _settings_path="fake-ai.json")
    fake_stickers = object()
    saved_brain, saved_stickers = bot.brain, bot.STICKERS
    fake_states = {"new-g@chatroom": types.SimpleNamespace(alias="新群", sandbox=False,
                                                          pending={}, last_id=0)}
    fake = types.SimpleNamespace(reader=fake_reader, sender=fake_sender, cfg=new_cfg,
                                 brain=fake_brain, stickers=fake_stickers,
                                 bot_runtime=None, group_labels={"new-g@chatroom": "新群"},
                                 account_id="wxid_bbb", states=fake_states,
                                 self_wxid="wxid_bbb", start_ts=123456,
                                 persona_path=Path(tempfile.mkdtemp(prefix="cfg-persona-")) / "p.md")
    try:
        bot._activate_hot_switch_runtime(fake, {"generation": 9})
        check(bot.CFG is new_cfg, "激活：CFG 换成新账号的（同一个对象）")
        check(bot.BOT is new_cfg["bot"] and bot.BH is new_cfg["behavior"],
              "激活：BOT/BH 跟着换")
        check(bot.NAMES == ["新号"], "激活：NAMES 跟着换")
        check(bot._SELF_NAMES == {"新号"}, "激活：_SELF_NAMES 跟着换")
        check(bot.get_config() is new_cfg, "激活：get_config() 返回新配置")
        check(bot.wf is fake_reader and bot.sender is fake_sender, "激活：通道也换了")
        check(bot.brain is fake_brain and bot.STICKERS is fake_stickers,
              "激活：brain(#4) / 表情库(#3) 也换成新号的")
    finally:
        bot._bind_config(saved["cfg"])                 # 恢复 import 期的配置
        bot.brain, bot.STICKERS = saved_brain, saved_stickers
        bot.wf, bot.sender = saved["wf"], saved["sender"]
        bot._ACCOUNT_RUNTIME = saved["acct_rt"]
        bot.STATES = saved["states"]
        bot.SELF_WXID, bot.START_TS = saved["self_wxid"], saved["start_ts"]
        from prompts import persona_store
        persona_store.clear_active()
        try:
            import llm.brain as _brain_mod
            _brain_mod.set_active_account("")
        except Exception:                                  # noqa: BLE001
            pass
        bot.GROUP_NAMES.set_reader(saved["gn_reader"])
        bot.GROUP_NAMES.set_labels(saved["gn_labels"])
    check(bot.CFG is saved["cfg"] and bot.NAMES == saved["names"], "测试后配置已恢复")

    # 依赖表：#1 已 objectified 且不再阻塞
    dep1 = [d for d in bot._HOT_SWITCH_DEPENDENCIES if d["id"] == 1][0]
    check(dep1["status"] == "objectified" and dep1["activation"] == "cfg",
          "依赖表 #1 = objectified / activation=cfg")
    check(1 not in [b["id"] for b in bot._hot_switch_blockers()], "#1 不再出现在 blocker 里")

    # 缺 brain/stickers 必须在**改任何状态之前**抛（fail-closed，拒绝半切换）
    saved_wf, saved_sender, saved_cfg = bot.wf, bot.sender, bot.CFG
    try:
        bot._activate_hot_switch_runtime(
            types.SimpleNamespace(reader=FakeReader(), sender=FakeSender(), cfg=new_cfg,
                                  brain=None, stickers=object()),
            {"generation": 10})
        check(False, "缺 brain 应抛")
    except RuntimeError:
        check(True, "缺 brain -> RuntimeError")
    try:
        bot._activate_hot_switch_runtime(
            types.SimpleNamespace(reader=FakeReader(), sender=FakeSender(), cfg=new_cfg,
                                  brain=object(), stickers=None),
            {"generation": 11})
        check(False, "缺 stickers 应抛")
    except RuntimeError:
        check(True, "缺 stickers -> RuntimeError")
    check(bot.wf is saved_wf and bot.sender is saved_sender and bot.CFG is saved_cfg,
          "校验失败时一个字节都没改（wf/sender/CFG 原样）")


# ------------------------------------------------------------------ main
async def main_async():
    logging.basicConfig(level=logging.CRITICAL)
    case_load_config()
    case_aliases()
    case_alias_to_config()
    case_env_overrides()
    case_default_equivalence()
    case_runtime_fields()
    await case_hot_switch_cfg()
    case_activation_and_dispatch()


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
