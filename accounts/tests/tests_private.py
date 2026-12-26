# -*- coding: utf-8 -*-

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from accounts import memory_scope as ms
from accounts import paths as P
from accounts.paths import (
    KINDS, PRIVATE_KINDS, group_paths, private_paths, resolve, shared_paths,
)
from accounts.private import (
    BUILTIN_AI_SETTINGS, DEFAULT_PERSONA_TEMPLATE, DEFAULT_STICKER_SELECTION,
    MAX_TOKENS_MAX, MAX_TOKENS_MIN, OVERRIDE_KEYS, PUSH_KEYS, SHARED_AI_SETTINGS_ENV,
    TEMPERATURE_MAX, TEMPERATURE_MIN,
    AccountAssets, AssetError, account_ids, ensure_account_layout,
    load_global_ai_settings, mask_secret, push_ai_settings_to_all, redact_secrets,
    resolve_ai_settings, shared_ai_settings_path,
)
from accounts.private import _atomic_write_text
from accounts.private import main as cli_main
from accounts.registry import Account, Registry

FAIL = []
COUNT = 0


def ok(cond, msg):
    global COUNT
    COUNT += 1
    print(("  OK  " if cond else "  FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


def raises(fn, exc, msg):
    try:
        fn()
    except exc:
        ok(True, msg)
        return True
    except Exception as e:                                     # noqa: BLE001
        ok(False, msg + "（抛了意外的 %r）" % (e,))
        return False
    ok(False, msg + "（没有抛异常）")
    return False


#: 写根环境变量（与 accounts.paths 同源）。测试里每个 tmpdir 都把写根指到自己的 data/：

DATA_ROOT_ENV = P.DATA_ROOT_ENV
_ORIG_DATA_ROOT = os.environ.get(DATA_ROOT_ENV)


def tmpdir(prefix="acct-private-"):
    """新建临时项目根，并把写根（WXBOT_DATA_ROOT）指到 <root>/data。

    `.resolve()` 把 Windows 的 8.3 短名（ADMINI~1）规整成长名 —— data_root() 内部会
    resolve，若不规整，`tmp / "data" / ...` 与解析结果字符串不同（同一目录两种写法）。
    """
    root = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
    os.environ[DATA_ROOT_ENV] = str(root / "data")
    return root


def use_root(root):
    """把写根切到 <root>/data（同一测试里要回到旧目录时用）。"""
    os.environ[DATA_ROOT_ENV] = str(Path(root) / "data")
    return Path(root)


def restore_env():
    """还原调用方的 WXBOT_DATA_ROOT（测试不污染外部进程环境）。"""
    if _ORIG_DATA_ROOT is None:
        os.environ.pop(DATA_ROOT_ENV, None)
    else:
        os.environ[DATA_ROOT_ENV] = _ORIG_DATA_ROOT


def files_of(root):
    """root 下所有文件（相对路径，排序）—— 用于「旧根零文件」断言。"""
    root = Path(root)
    if not root.is_dir():
        return []
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def tree_state(root):
    """文件树指纹（相对路径 -> (sha256, size, mtime_ns)）—— 用于「零写入」断言。"""
    root = Path(root)
    out = {}
    if not root.is_dir():
        return out
    for p in sorted(root.rglob("*")):
        if p.is_file():
            st = p.stat()
            out[p.relative_to(root).as_posix()] = (
                hashlib.sha256(p.read_bytes()).hexdigest(), st.st_size, st.st_mtime_ns)
    return out


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def write_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli_main(argv)
    return code, out.getvalue(), err.getvalue()


def main():
    # ================================================================== 1 路径
    print("1) 路径与账号 id 校验")
    tmp = tmpdir()
    pp = private_paths("wxid_a", tmp)
    ok(set(PRIVATE_KINDS) == {
        "private_persona", "private_ai_override", "private_stickers",
        "private_stickers_selection", "private_groups", "private_memory",
    }, "私有层有 6 个路径 kind")
    ok(all(k in KINDS for k in PRIVATE_KINDS), "私有 kind 全部进 KINDS")
    ok(all(k in KINDS for k in ("persona", "stickers", "ai_settings", "logs", "data_dir", "avatar")),
       "旧 kind 一个没少（默认行为不变）")
    ok(pp["private_persona"] == tmp / "data" / "accounts" / "wxid_a" / "persona.md",
       "persona 落 data/accounts/<id>/persona.md")
    ok(pp["private_ai_override"].name == "ai_settings.override.json", "override 文件名")
    ok(pp["private_stickers"].name == "stickers", "stickers 是目录")
    ok(pp["private_stickers_selection"].parent.name == "stickers", "selection.json 在 stickers/ 下")
    ok(pp["private_groups"].name == "groups.yaml", "群列表文件名")
    ok(pp["private_memory"].name == "memory.db", "记忆库文件名")
    r = resolve("wxid_a", "private_persona", base_dir=tmp)
    ok(r["path"] == pp["private_persona"] and r["legacy"] is False, "resolve 支持私有 kind")
    ok(P.data_root() == tmp / "data", "写根 = <WXBOT_DATA_ROOT>/data（测试指向临时根）")
    ok(private_paths("wxid_a", tmp / "another-root") == pp,
       "私有层路径与 base_dir 无关（审计 P1：base_dir 只是 legacy 读根）")
    write_text(tmp / "data" / "persona.md", "old public")
    ok(resolve("wxid_a", "private_persona", base_dir=tmp)["legacy"] is False,
       "私有 kind 不回落旧公共文件（不借别的号）")
    ok(resolve("wxid_a", "persona", base_dir=tmp)["legacy"] is True,
       "旧 kind 仍回落 data/persona.md（迁移期不变）")
    ok(resolve("wxid_a", "persona", base_dir=tmp)["path"].name == "persona.md", "旧回落路径不变")
    for bad in ("", "   ", ".", "..", "../x", "a/b", "a\\b", "C:\\x", "C:x", "a b",
                "x" * 129, "..."):
        raises(lambda b=bad: private_paths(b, tmp), ValueError, "非法账号 id 被拒: %r" % (bad,))
    for good in ("wxid_a", "a@b", "a.b-c_1", "x" * 128):
        ok(private_paths(good, tmp)["private_persona"].parent.name == good,
           "合法账号 id 接受: %r" % (good,))
    ok(group_paths("1@chatroom", tmp)["memory"] == tmp / "data" / "groups" / "1@chatroom" / "memory.db",
       "群级 memory.db 路径")
    ok(shared_paths(tmp)["ai_settings"] == tmp / "data" / "shared" / "ai_settings.json",
       "共享模型池路径")

    # ================================================================== 2 初始化
    print("2) 首次初始化（目录/默认资产/幂等）")
    tmp = tmpdir()
    a = AccountAssets("wxid_a", tmp)
    ok(a.exists() is False, "构造 AccountAssets 不建目录")
    rep = a.ensure()
    ok(a.exists() and a.dir == tmp / "data" / "accounts" / "wxid_a", "ensure 建出账号目录")
    ok(rep["created"] == ["persona", "ai_override", "stickers", "groups"], "首次创建 4 项资产")
    ok((a.path("private_persona")).is_file(), "persona.md 已创建")
    ok((a.path("private_ai_override")).read_text(encoding="utf-8").strip() == "{}", "override 是空对象")
    ok((a.path("private_stickers")).is_dir(), "stickers/ 目录已创建")
    ok(a.read_stickers() == DEFAULT_STICKER_SELECTION, "表情选择默认空")
    ok(a.read_groups() == [], "群列表默认空")
    a.write_groups([{"id": "1@chatroom", "alias": "一群"}, "2@chatroom"])
    ok(a.read_groups() == [{"group_id": "1@chatroom", "alias": "一群"},
                           {"group_id": "2@chatroom"}], "群列表 id 归一为 group_id、字符串简写可用")
    raises(lambda: a.write_groups([{"group_id": "1@chatroom", "id": "2@chatroom"}]),
           AssetError, "group_id 与 id 不一致 -> 报错")
    raises(lambda: a.write_groups(["1@chatroom", "1@chatroom"]), AssetError, "重复群 id 报错")
    a.write_groups([])
    ok(a.path("private_memory").exists() is False, "memory.db 不自动创建（可选资产）")
    p = a.read_persona()
    ok(p["source"] == "private" and p["configured"] is True, "首次人设 source=private")
    ok(p["text"] == DEFAULT_PERSONA_TEMPLATE, "首次人设来自内置模板")
    a.write_persona("我自己的人设")
    rep2 = a.ensure()
    ok(rep2["created"] == [] and rep2["kept"] == ["persona", "ai_override", "stickers", "groups"],
       "重复 ensure 幂等（4 项都 kept）")
    ok(a.read_persona()["text"] == "我自己的人设\n", "重复 ensure 不覆盖用户人设")
    rep3 = a.ensure(overwrite=True)
    ok(rep3["created"] == ["persona", "ai_override", "stickers", "groups"], "overwrite=True 重写默认资产")
    ok(a.read_persona()["text"] == DEFAULT_PERSONA_TEMPLATE, "overwrite 后人设回模板")
    tpl = write_text(tmp / "my-template.md", "自定义模板\n")
    a2 = AccountAssets("wxid_tpl", tmp)
    rep4 = a2.ensure(template_path=str(tpl))
    ok(rep4["template"] == str(tpl), "显式模板被采用")
    ok(a2.read_persona()["text"] == "自定义模板\n", "显式模板内容写入 persona")
    shared_tpl = write_text(shared_paths(tmp)["persona_templates"] / "default.md", "共享模板\n")
    a3 = AccountAssets("wxid_shared_tpl", tmp)
    a3.ensure()
    ok(a3.read_persona()["text"] == "共享模板\n", "data/shared/templates/persona/default.md 优先于内置模板")
    ok(shared_tpl.is_file(), "共享模板未被删除")
    snap = a3.snapshot()
    ok(snap["account_id"] == "wxid_shared_tpl" and snap["exists"] is True, "snapshot 有账号与目录状态")
    ok(set(snap["assets"]) == {"persona", "ai_override", "stickers", "groups", "memory_db"},
       "snapshot 覆盖 5 类资产")
    ok(snap["assets"]["memory_db"]["exists"] is False, "snapshot 显示 memory.db 不存在")
    ok(snap["assets"]["persona"]["source"] == "private", "snapshot 人设来源")

    # ================================================================== 3 人设
    print("3) 人设读写与迁移期回落")
    tmp = tmpdir()
    a = AccountAssets("wxid_a", tmp)
    a.ensure()
    ok(a.read_persona()["source"] == "private", "有私有文件 -> source=private")
    a.write_persona("hello")
    ok(a.read_persona()["text"] == "hello\n", "write_persona 自动补尾换行")
    a.write_persona("hello\n")
    ok(a.read_persona()["text"] == "hello\n", "已有尾换行不重复加")
    raises(lambda: a.write_persona(123), AssetError, "write_persona 非 str 报错")
    ok(a.read_persona(allow_legacy=False)["source"] == "private", "allow_legacy=False 仍有私有文件")

    tmp_l = tmpdir()
    write_text(tmp_l / "data" / "persona.wxid_l.md", "旧按号人设\n")
    lp = AccountAssets("wxid_l", tmp_l).read_persona()
    ok(lp["source"] == "legacy_account" and lp["legacy"] is True and lp["configured"] is True,
       "旧按号人设 -> legacy_account + legacy=True")
    ok(lp["text"] == "旧按号人设\n", "旧按号人设内容读到")
    lp2 = AccountAssets("wxid_l", tmp_l).read_persona(allow_legacy=False)
    ok(lp2["source"] == "template" and lp2["configured"] is False,
       "allow_legacy=False 不读旧按号文件 -> template/未配置")
    tmp_d = tmpdir()
    d = AccountAssets("wxid_d", tmp_d)
    d.path("private_persona").mkdir(parents=True)
    raises(lambda: d.read_persona(), AssetError, "persona 路径被目录占用 -> 显式报错")

    tmp_p = tmpdir()
    write_text(tmp_p / "data" / "persona.md", "旧公共人设\n")
    pp2 = AccountAssets("wxid_p", tmp_p).read_persona()
    ok(pp2["source"] == "legacy_public" and pp2["legacy"] is True, "旧公共人设 -> legacy_public + legacy=True")
    ok(pp2["text"] == "旧公共人设\n", "旧公共人设内容读到")

    tmp_pri = tmpdir()
    write_text(tmp_pri / "data" / "persona.md", "公共\n")
    write_text(tmp_pri / "data" / "persona.wxid_pri.md", "按号\n")
    pri = AccountAssets("wxid_pri", tmp_pri)
    pri.write_persona("私有")
    ok(pri.read_persona()["source"] == "private" and pri.read_persona()["text"] == "私有\n",
       "私有层优先级最高（压过旧按号/旧公共）")

    tmp_iso = tmpdir()
    aa = AccountAssets("wxid_aa", tmp_iso)
    aa.ensure()
    aa.write_persona("A 的人设")
    bb = AccountAssets("wxid_bb", tmp_iso)
    bp = bb.read_persona()
    ok(bp["source"] == "template" and bp["configured"] is False, "B 不会借 A 的私有 persona")
    ok("A 的人设" not in bp["text"], "B 读不到 A 的内容")

    # ================================================================== 4 override
    print("4) 账号模型 override 读写与校验")
    tmp = tmpdir()
    a = AccountAssets("wxid_a", tmp)
    a.ensure()
    ok(a.read_ai_override() == {}, "缺文件 -> {}")
    write_text(a.path("private_ai_override"), "")
    ok(a.read_ai_override() == {}, "空文件 -> {}（完全继承）")
    clean = a.write_ai_override({
        "active_provider": "p1", "active_model": "m1", "temperature": 0.7,
        "max_tokens": 4096, "reasoning_effort": "high",
    })
    ok(clean == {"active_provider": "p1", "active_model": "m1", "temperature": 0.7,
                 "max_tokens": 4096, "reasoning_effort": "high"}, "写 override 归一化")
    ok(a.read_ai_override() == clean, "override 读回一致")
    ok(json.loads(a.path("private_ai_override").read_text(encoding="utf-8")) == clean,
       "落盘是合法 JSON")
    raises(lambda: a.write_ai_override({"model": "m2"}), AssetError, "未知键拒绝（model 不是合法键）")
    a.write_ai_override({"bogus": 1, "active_model": "m3"}, allow_unknown=True)
    ok(a.read_ai_override() == {"active_model": "m3"}, "allow_unknown=True 只写白名单键")
    for key, value in (("temperature", True), ("temperature", "0.5"), ("temperature", float("nan")),
                       ("max_tokens", 1.5), ("max_tokens", True), ("max_tokens", -1),
                       ("active_model", 3), ("active_provider", []), ("reasoning_effort", None)):
        if key == "reasoning_effort" and value is None:
            ok(a.write_ai_override({key: value}) == {}, "None 视为删除而不是错误")
            continue
        raises(lambda k=key, v=value: a.write_ai_override({k: v}), AssetError,
               "非法值被拒: %s=%r" % (key, value))
    a.write_ai_override({"active_model": "m1", "temperature": 0.8})
    a.update_ai_override({"temperature": 1.1, "max_tokens": 100})
    ok(a.read_ai_override() == {"active_model": "m1", "temperature": 1.1, "max_tokens": 100},
       "update_ai_override 增量合并")
    a.update_ai_override({"temperature": None})
    ok("temperature" not in a.read_ai_override(), "update 用 None 删除键")
    write_json(a.path("private_ai_override"), {"active_model": "m1", "future_key": 9})
    a.update_ai_override({"max_tokens": 7})
    ok(a.read_ai_override().get("future_key") == 9, "update 保留文件里的未知键（不丢用户数据）")
    raises(lambda: a.update_ai_override({"bogus": 1}), AssetError, "update 拒绝未知键")
    a.clear_ai_override()
    ok(a.read_ai_override() == {}, "clear_ai_override 写回 {}")
    write_text(a.path("private_ai_override"), "{not json")
    raises(lambda: a.read_ai_override(), AssetError, "坏 JSON 显式报错（不静默继承）")
    write_json(a.path("private_ai_override"), [1, 2])
    raises(lambda: a.read_ai_override(), AssetError, "顶层不是对象的 JSON 报错")

    # ================================================================== 5 合并
    print("5) resolve_ai_settings 优先级（override > 全局 > 内置）")
    tmp = tmpdir()
    a = AccountAssets("wxid_a", tmp)
    a.ensure()
    global_path = shared_paths(tmp)["ai_settings"]
    write_json(global_path, {
        "providers": [{"id": "p1", "models": [{"id": "G"}]}],
        "active_provider": "p1", "active_model": "G", "temperature": 0.5,
        "max_tokens": 8000, "search": {"enabled": True}, "x_extra": 42,
    })
    a.write_ai_override({"active_model": "A", "temperature": 0.9})
    res = resolve_ai_settings("wxid_a", base_dir=tmp)
    ok(res["active_model"] == "A" and res["temperature"] == 0.9, "override 覆盖模型/温度")
    ok(res["max_tokens"] == 8000, "未覆盖的 max_tokens 继承全局")
    ok(res["providers"] == [{"id": "p1", "models": [{"id": "G"}]}], "providers 原样继承")
    ok(res["search"] == {"enabled": True}, "search 原样继承")
    ok(res["x_extra"] == 42, "未知全局键也保留（共享池不被裁剪）")
    meta = res["_resolve"]
    ok(meta["inherited"] is False, "有 override -> inherited=False")
    ok(meta["sources"]["active_model"] == "override", "来源标注 active_model=override")
    ok(meta["sources"]["max_tokens"] == "global", "来源标注 max_tokens=global")
    ok(meta["sources"]["image_max_tokens"] == "builtin", "来源标注未设键=builtin")
    ok(meta["override_keys"] == ["active_model", "temperature"], "生效覆盖键列表")
    ok(meta["global"]["source"] == "shared" and meta["global"]["legacy"] is False,
       "全局来源 shared")
    ok(meta["ignored_override_keys"] == [], "没有未知覆盖键")

    b = AccountAssets("wxid_b", tmp)
    b.ensure()
    rb = resolve_ai_settings("wxid_b", base_dir=tmp)
    ok(rb["_resolve"]["inherited"] is True, "无 override -> inherited=True（跟随全局）")
    ok(rb["active_model"] == "G" and rb["_resolve"]["sources"]["active_model"] == "global",
       "无 override 时模型来自全局")

    write_json(a.path("private_ai_override"), {"active_model": "A", "future_key": 1, "temperature": None})
    r2 = resolve_ai_settings("wxid_a", base_dir=tmp)
    ok(r2["_resolve"]["ignored_override_keys"] == ["future_key"], "未知覆盖键被列出（不静默）")
    ok(r2["_resolve"]["sources"]["temperature"] == "global", "null 覆盖不生效 -> 继承全局")
    ok(r2["active_model"] == "A", "已知覆盖键仍生效")

    tmp_b = tmpdir()
    rbin = resolve_ai_settings("wxid_x", base_dir=tmp_b)
    ok(rbin["active_model"] == "" and rbin["temperature"] == 0.8,
       "无全局/无 override -> 内置默认")
    ok(rbin["_resolve"]["global"]["source"] == "builtin", "全局来源 builtin")

    tmp_l = tmpdir()
    write_json(tmp_l / "data" / "ai_settings.json", {"active_model": "L", "providers": [{"id": "lp"}]})
    rl = resolve_ai_settings("wxid_x", base_dir=tmp_l)
    ok(rl["active_model"] == "L" and rl["_resolve"]["global"]["source"] == "legacy",
       "共享池缺失 -> 回落旧 data/ai_settings.json（legacy）")
    ok(rl["_resolve"]["global"]["legacy"] is True, "legacy=True")
    write_json(shared_paths(tmp_l)["ai_settings"], {"active_model": "S"})
    rs = resolve_ai_settings("wxid_x", base_dir=tmp_l)
    ok(rs["active_model"] == "S" and rs["_resolve"]["global"]["source"] == "shared",
       "共享池优先于旧文件")

    tmp_e = tmpdir()
    write_json(tmp_e / "data" / "ai_settings.json", {"active_model": "L"})
    re = resolve_ai_settings("wxid_x", base_dir=tmp_e, global_path=str(tmp_e / "nope.json"))
    ok(re["_resolve"]["global"]["source"] == "builtin" and re["active_model"] == "",
       "显式 global_path 不存在时不回落 legacy")
    write_json(tmp_e / "explicit.json", {"active_model": "E"})
    re2 = resolve_ai_settings("wxid_x", base_dir=tmp_e, global_path=str(tmp_e / "explicit.json"))
    ok(re2["active_model"] == "E", "显式 global_path 被采用")

    tmp_o = tmpdir()
    write_json(tmp_o / "override.json", {"active_model": "OVER"})
    write_json(shared_paths(tmp_o)["ai_settings"], {"active_model": "G"})
    ro = resolve_ai_settings("wxid_x", base_dir=tmp_o, override_path=str(tmp_o / "override.json"))
    ok(ro["active_model"] == "OVER" and ro["_resolve"]["inherited"] is False,
       "显式 override_path 优先")

    tmp_bad = tmpdir()
    write_text(shared_paths(tmp_bad)["ai_settings"], "{oops")
    raises(lambda: resolve_ai_settings("wxid_x", base_dir=tmp_bad), AssetError, "坏全局文件报错")

    res["providers"].append({"id": "mutated"})
    ok(BUILTIN_AI_SETTINGS["providers"] == [], "返回的是深拷贝（不污染内置默认）")
    ok("_resolve" not in BUILTIN_AI_SETTINGS, "内置默认没有 _resolve 元键")

    tmp_u = tmpdir()
    write_json(shared_paths(tmp_u)["ai_settings"], {"_resolve": {"poison": True}, "active_model": "U"})
    ru = resolve_ai_settings("wxid_x", base_dir=tmp_u)
    ok(ru["active_model"] == "U" and ru["_resolve"].get("poison") is None,
       "全局文件里的 _resolve 不会污染元信息")

    tmp_env = tmpdir()
    env_path = tmp_env / "env-ai.json"
    write_json(env_path, {"active_model": "ENV"})
    old_env = os.environ.get(SHARED_AI_SETTINGS_ENV)
    os.environ[SHARED_AI_SETTINGS_ENV] = str(env_path)
    try:
        ok(shared_ai_settings_path(tmp_env) == env_path, "环境变量覆盖共享池路径")
        renv = resolve_ai_settings("wxid_x", base_dir=tmp_env)
        ok(renv["active_model"] == "ENV", "环境变量共享池被读取")
    finally:
        if old_env is None:
            os.environ.pop(SHARED_AI_SETTINGS_ENV, None)
        else:
            os.environ[SHARED_AI_SETTINGS_ENV] = old_env

    # ================================================================== 6 一键共享
    print("6) push_ai_settings_to_all（一键全部账号共享）")
    tmp = tmpdir()
    global_path = shared_paths(tmp)["ai_settings"]
    write_json(global_path, {
        "providers": [{"id": "p1"}], "active_provider": "p1", "active_model": "G",
        "temperature": 0.5, "max_tokens": 8000, "search": {"enabled": True},
    })
    reg = Registry(tmp / "data" / "accounts.json")
    for aid in ("wxid_a", "wxid_b", "wxid_c"):
        reg.upsert(Account(id=aid, display_name=aid))
    reg.save()
    a = AccountAssets("wxid_a", tmp); a.ensure()
    b = AccountAssets("wxid_b", tmp); b.ensure()
    c = AccountAssets("wxid_c", tmp); c.ensure()
    a.write_ai_override({"active_model": "A", "temperature": 1.0})
    b.write_ai_override({"active_model": "B", "temperature": 0.2})

    rep = push_ai_settings_to_all("wxid_a", base_dir=tmp)
    g = json.loads(global_path.read_text(encoding="utf-8"))
    ok(rep["global"]["written"] is True, "push 写了全局层")
    ok(g["active_model"] == "A" and g["temperature"] == 1.0, "当前号选择写入全局")
    ok(g["providers"] == [{"id": "p1"}] and g["search"] == {"enabled": True},
       "服务商/搜索等全局配置原样保留")
    ok(set(rep["pushed"]) == set(PUSH_KEYS), "pushed 键覆盖 PUSH_KEYS")
    ok(b.read_ai_override()["active_model"] == "B", "未清空时 B 的微调保留")
    ok(resolve_ai_settings("wxid_b", base_dir=tmp)["active_model"] == "B",
       "B 仍按自己的 override 生效")
    ok(set(rep["kept"]) == {"wxid_a", "wxid_b", "wxid_c"}, "kept 列出全部账号")
    ok(rep["cleared"] == [], "未带 clear_overrides -> 不清")
    g_meta = json.loads(global_path.read_text(encoding="utf-8"))
    g_meta["_resolve"] = {"poison": True}
    write_json(global_path, g_meta)
    push_ai_settings_to_all("wxid_a", base_dir=tmp)
    ok("_resolve" not in json.loads(global_path.read_text(encoding="utf-8")),
       "push 不会把 _resolve 元信息写进全局")

    c.path("private_ai_override").unlink()                      # 模拟「没初始化过」的号
    rep2 = push_ai_settings_to_all("wxid_a", base_dir=tmp, clear_overrides=True)
    ok(a.read_ai_override() == {} and b.read_ai_override() == {}, "clear_overrides 清空已有 override")
    ok(sorted(rep2["cleared"]) == ["wxid_a", "wxid_b"], "cleared 只列真正有文件的号")
    ok(rep2["missing_overrides"] == ["wxid_c"], "没有 override 文件的号进 missing（不新建文件）")
    ok(c.read_ai_override() == {} and not c.path("private_ai_override").exists(),
       "c 仍无 override 文件")
    ok(resolve_ai_settings("wxid_b", base_dir=tmp)["active_model"] == "A",
       "清空后 B 跟随新全局（=A 的选择）")

    a.write_ai_override({"active_model": "D"})
    before_global = global_path.read_text(encoding="utf-8")
    rep3 = push_ai_settings_to_all("wxid_a", base_dir=tmp, clear_overrides=True,
                                   dry_run=True, only=["wxid_a"])
    ok(rep3["dry_run"] is True and rep3["global"]["written"] is False, "dry_run 不写全局")
    ok(global_path.read_text(encoding="utf-8") == before_global, "dry_run 全局文件未变")
    ok(a.read_ai_override()["active_model"] == "D", "dry_run 不清 override")
    ok(rep3["cleared"] == ["wxid_a"], "dry_run 仍报告将要清空的号")

    tmp_l = tmpdir()
    legacy_path = write_json(tmp_l / "data" / "ai_settings.json", {
        "providers": [{"id": "old"}], "active_model": "L", "search": {"enabled": True},
    })
    legacy_before = legacy_path.read_text(encoding="utf-8")
    aa = AccountAssets("wxid_a", tmp_l); aa.ensure()
    aa.write_ai_override({"active_model": "A"})
    rep4 = push_ai_settings_to_all("wxid_a", base_dir=tmp_l)
    shared_new = shared_paths(tmp_l)["ai_settings"]
    g4 = json.loads(shared_new.read_text(encoding="utf-8"))
    ok(rep4["global"]["base_source"] == "legacy", "共享池不存在时以旧文件为底稿")
    ok(g4["active_model"] == "A" and g4["providers"] == [{"id": "old"}], "旧 providers 被带进共享池")
    ok(legacy_path.read_text(encoding="utf-8") == legacy_before, "旧 data/ai_settings.json 一个字节没改")

    tmp_x = tmpdir()
    exp = tmp_x / "custom.json"
    write_json(exp, {"active_model": "OLD"})
    ax = AccountAssets("wxid_a", tmp_x); ax.ensure()
    ax.write_ai_override({"active_model": "NEW"})
    push_ai_settings_to_all("wxid_a", base_dir=tmp_x, global_path=str(exp))
    ok(json.loads(exp.read_text(encoding="utf-8"))["active_model"] == "NEW",
       "显式 global_path 被写入")

    tmp_o = tmpdir()
    reg_o = Registry(tmp_o / "data" / "accounts.json")
    for aid in ("wxid_a", "wxid_b"):
        reg_o.upsert(Account(id=aid))
    reg_o.save()
    (tmp_o / "data" / "accounts" / "wxid_orphan").mkdir(parents=True)
    (tmp_o / "data" / "accounts" / ".hidden").mkdir(parents=True)
    ids = account_ids(tmp_o)
    ok(ids == ["wxid_a", "wxid_b", "wxid_orphan"], "account_ids = 注册表 + 孤儿目录（跳过隐藏）")
    rep5 = push_ai_settings_to_all("wxid_a", base_dir=tmp_o, only=["wxid_orphan"])
    ok(rep5["accounts"] == ["wxid_orphan"], "only 过滤账号")
    ok(rep5["global"]["written"] is True, "only 只影响清理范围，不影响写全局")

    # ================================================================== 7 记忆 scope
    print("7) 记忆作用域接口（Q1：群共享 + 账号隔离）")
    gs = ms.group_scope("10003@chatroom")
    as_ = ms.account_scope("wxid_a")
    ags = ms.account_group_scope("wxid_a", "10003@chatroom")
    gl = ms.global_scope()
    ok(gs.memory_key() == "group:10003@chatroom", "group key 前缀")
    ok(as_.memory_key() == "account:wxid_a", "account key 前缀")
    ok(ags.memory_key() == "account_group:wxid_a/10003@chatroom", "account_group key")
    ok(gl.memory_key() == "global:", "global key")
    ok(gs.as_dict() == {"kind": "group", "value": "10003@chatroom"}, "as_dict")
    ok(ms.parse_memory_key(gs.memory_key()) == gs, "parse group 往返")
    ok(ms.parse_memory_key(as_.memory_key()) == as_, "parse account 往返")
    ok(ms.parse_memory_key(ags.memory_key()) == ags, "parse account_group 往返")
    ok(ms.parse_memory_key(gl.memory_key()) == gl, "parse global 往返")
    ok(len(as_.scope_key()) == 64 and all(c in "0123456789abcdef" for c in as_.scope_key()),
       "scope_key 是 64 位小写 hex")
    ok(as_.scope_key() == ms.account_scope("wxid_a").scope_key(), "scope_key 稳定")
    ok(gs.scope_key() != as_.scope_key(), "同值不同 kind 的 scope_key 不同")
    ok(gs.scope_key() != ms.group_scope("other@chatroom").scope_key(), "不同群的 scope_key 不同")
    manual = __import__("hashlib").sha256(
        json.dumps({"profile": ms.PROFILE, "kind": "account", "value": "wxid_a"},
                   sort_keys=True, ensure_ascii=True, separators=(", ", ": ")).encode("utf-8")
    ).hexdigest()
    ok(as_.scope_key() == manual, "scope_key 与设计公式一致（sha256(PROFILE+scope)）")
    ok(as_.account_id == "wxid_a" and as_.group_id == "", "account 的 account_id/group_id")
    ok(gs.group_id == "10003@chatroom" and gs.account_id == "", "group 的 account_id/group_id")
    ok(ags.account_id == "wxid_a" and ags.group_id == "10003@chatroom", "account_group 拆出两个 id")
    ok(str(as_) == "account:wxid_a", "str(scope) = memory_key")

    for bad in (lambda: ms.MemoryScope("nope", "x"),
                lambda: ms.MemoryScope("global", "x"),
                lambda: ms.group_scope(""),
                lambda: ms.account_scope("a/b"),
                lambda: ms.account_scope(".."),
                lambda: ms.account_group_scope("", "g"),
                lambda: ms.account_group_scope("a", ""),
                lambda: ms.MemoryScope("account_group", "a"),
                lambda: ms.MemoryScope("account_group", "a/b/c")):
        raises(bad, ValueError, "非法 scope 被拒")
    for bad_key in ("", "group", "nope:x", "account:", "account_group:a"):
        raises(lambda k=bad_key: ms.parse_memory_key(k), ValueError, "非法 memory key 被拒: %r" % (bad_key,))

    ok(gs.db_kind() == ms.STORE_GROUP, "group -> group 库")
    ok(as_.db_kind() == ms.STORE_ACCOUNT and ags.db_kind() == ms.STORE_ACCOUNT,
       "account/account_group -> account 库")
    ok(gl.db_kind() == ms.STORE_SHARED, "global -> shared 库")
    ok(gs.db_relative() == "data/groups/10003@chatroom/memory.db", "group 相对路径")
    ok(as_.db_relative() == "data/accounts/wxid_a/memory.db", "account 相对路径")
    ok(ags.db_relative() == "data/accounts/wxid_a/memory.db", "account_group 跟号走（同一账号库）")
    ok(gl.db_relative() == "data/shared/memory.db", "global 相对路径")
    tmp_m = tmpdir()
    ok(gs.db_path(tmp_m) == tmp_m / "data" / "groups" / "10003@chatroom" / "memory.db",
       "group db_path")
    ok(as_.db_path(tmp_m) == tmp_m / "data" / "accounts" / "wxid_a" / "memory.db", "account db_path")
    ok(gl.db_path(tmp_m) == tmp_m / "data" / "shared" / "memory.db", "global db_path")
    ok(not gs.db_path(tmp_m).exists() and not as_.db_path(tmp_m).exists(),
       "db_path 只算路径不建文件")
    cols = ags.scope_columns()
    ok(set(cols) == {"scope_kind", "scope_value", "scope_key"}, "scope_columns 三列")
    ok(cols["scope_kind"] == "account_group"
       and cols["scope_value"] == "wxid_a/10003@chatroom", "scope_columns 值")
    ok(ms.STORAGE_PLAN[ms.KIND_GROUP]["store"] == ms.STORE_GROUP,
       "STORAGE_PLAN 说明群记忆独立库（不是 pool.db）")
    ok(ms.STORAGE_PLAN[ms.KIND_ACCOUNT_GROUP]["store"] == ms.STORE_ACCOUNT,
       "STORAGE_PLAN：account_group 落账号库")

    # ================================================================== 8 便捷入口 & CLI
    print("8) 函数式入口与 CLI")
    tmp = tmpdir()
    r = ensure_account_layout("wxid_cli", base_dir=tmp)
    ok(r["created"] == ["persona", "ai_override", "stickers", "groups"], "ensure_account_layout 可用")
    ok(resolve_ai_settings("wxid_cli", base_dir=tmp)["_resolve"]["account_id"] == "wxid_cli",
       "resolve_ai_settings 可用")
    lg = load_global_ai_settings(base_dir=tmp)
    ok(lg["source"] == "builtin" and lg["exists"] is False, "load_global_ai_settings 缺省 builtin")

    code, out, err = run_cli(["show", "--account", "wxid_cli", "--base-dir", str(tmp)])
    ok(code == 0 and err == "", "CLI show 退出 0")
    payload = json.loads(out)
    ok(payload["_resolve"]["account_id"] == "wxid_cli", "CLI show 输出合并配置 JSON")

    code, out, err = run_cli(["init", "--account", "wxid_cli2", "--base-dir", str(tmp)])
    ok(code == 0 and json.loads(out)["account_id"] == "wxid_cli2", "CLI init 输出报告")
    ok(AccountAssets("wxid_cli2", tmp).exists(), "CLI init 真建目录")

    code, out, err = run_cli(["accounts", "--base-dir", str(tmp)])
    ok(code == 0 and "wxid_cli" in json.loads(out)["accounts"], "CLI accounts 列账号")

    code, out, err = run_cli(["push", "--account", "wxid_cli", "--base-dir", str(tmp),
                             "--dry-run"])
    ok(code == 0 and json.loads(out)["dry_run"] is True, "CLI push --dry-run")
    ok(not shared_paths(tmp)["ai_settings"].exists(), "CLI push --dry-run 未写全局文件")

    code, out, err = run_cli(["show", "--account", "../bad", "--base-dir", str(tmp)])
    ok(code == 1 and "[ERROR]" in err, "CLI 非法账号 -> 退出 1 且 stderr 有错误")

    # ================================================================== 9 回归保护
    print("9) 回归保护")
    import accounts
    ok(hasattr(accounts, "AccountAssets") and hasattr(accounts, "MemoryScope"),
       "accounts 包导出新入口")
    ok(accounts.KINDS == KINDS, "包级 KINDS 与 paths 一致")
    ok(OVERRIDE_KEYS == ("active_provider", "active_model", "temperature", "max_tokens",
                         "reasoning_effort"), "覆盖白名单固定（模型/温度/max token/推理档位）")
    ok(PUSH_KEYS == OVERRIDE_KEYS, "一键共享推的键 = 覆盖白名单")

    # ================================================================== 10 P1 读写分离
    print("10) 审计 P1：base_dir 只读 legacy，写只落 data root")
    tmp = tmpdir()
    data_root = P.data_root()
    ok(data_root == tmp / "data", "写根固定到临时 data root（不是旧根）")
    saved_default = os.environ.pop(DATA_ROOT_ENV, None)
    try:
        ok(P.data_root() == P.V2_ROOT / "data", "未设 WXBOT_DATA_ROOT -> 默认写根 <v2>/data")
        ok(P.accounts_root() == P.V2_ROOT / "data" / "accounts",
           "默认账号根 <v2>/data/accounts（默认调用仍正常）")
    finally:
        os.environ[DATA_ROOT_ENV] = saved_default
    ok(private_paths("wxid_a", tmp / "any") == private_paths("wxid_a", tmp),
       "私有层路径与 base_dir 无关")
    ok(private_paths("wxid_a")["private_persona"] == data_root / "accounts" / "wxid_a" / "persona.md",
       "私有层路径固定 <data root>/accounts/<id>/")

    old = Path(tempfile.mkdtemp(prefix="acct-old-root-"))
    write_json(old / "data" / "ai_settings.json", {"active_model": "OLD"})
    write_text(old / "data" / "persona.md", "旧公共人设\n")
    before = tree_state(old)
    ok(files_of(old) == ["data/ai_settings.json", "data/persona.md"], "假旧根初始只有 2 个文件")

    rep = AccountAssets("wxid_p1", old).ensure()
    ok(rep["data_root"] == str(data_root) and rep["base_dir"] == str(old),
       "ensure 报告 data_root / legacy base_dir 分离")
    ok(tree_state(old) == before,
       "AccountAssets.ensure(base_dir=旧根) -> 旧根零文件（哈希/size/mtime 全同）")
    ok((data_root / "accounts" / "wxid_p1" / "persona.md").is_file(), "私有资产落在 data root")
    ok(resolve_ai_settings("wxid_p1", base_dir=old)["_resolve"]["global"]["source"] == "legacy",
       "同一次调用仍只读 legacy（旧 ai_settings 作全局兜底）")

    code, out, err = run_cli(["init", "--account", "wxid_p1_cli", "--base-dir", str(old)])
    ok(code == 0, "CLI init --base-dir 旧根 -> 退出 0（忽略写，不报错）")
    ok(tree_state(old) == before, "CLI init --base-dir 旧根 -> 旧根零文件")
    ok("[WARN]" in err and "--base-dir" in err, "CLI 明确提示 --base-dir 只读、写固定 data root")
    ok((data_root / "accounts" / "wxid_p1_cli").is_dir(), "CLI 写到 data root")

    legacy = old / "data" / "ai_settings.json"
    legacy_bytes, legacy_mtime = legacy.read_bytes(), legacy.stat().st_mtime_ns
    rep_push = push_ai_settings_to_all("wxid_p1", base_dir=old)
    ok(rep_push["global"]["base_source"] == "legacy" and rep_push["global"]["explicit"] is False,
       "push 以旧文件为底稿，但目标仍是 data root 的 shared")
    ok(rep_push["global"]["path"] == str(shared_ai_settings_path()),
       "push 目标 = <data root>/shared/ai_settings.json")
    ok(legacy.read_bytes() == legacy_bytes and legacy.stat().st_mtime_ns == legacy_mtime,
       "旧 ai_settings.json 字节/mtime 都没变")

    outside = old / "data" / "accounts" / "escape" / "persona.md"
    raises(lambda: _atomic_write_text(outside, "x"), AssetError, "写旧根 -> AssetError")
    ok(not outside.exists(), "写守卫拒绝后旧根文件未创建")
    raises(lambda: _atomic_write_text(tmp / "outside.txt", "x"), AssetError,
           "写 data root 外 -> AssetError")
    ok(not (tmp / "outside.txt").exists(), "写守卫拒绝后（data root 外）未创建")
    try:
        P.assert_writable(tmp / "outside.txt")
        ok(False, "assert_writable 出界应抛错")
    except AssetError as e:
        ok("写路径越界" in str(e), "写守卫错误信息含「写路径越界」")
    raises(lambda: P.assert_writable(P.legacy_root() / "data" / "ai_settings.json"),
           AssetError, "assert_writable 拒绝真实旧项目里的 legacy 文件")
    # 🔴 路径统一（任务 A，2026-10-17）后的语义：base kind 的**写路径也在账号目录**，
    #    所以这里不再抛「写路径越界」——但旧项目根必须**一个文件都不建**（旧项目只读铁律不变）。
    guard_path = P.ensure("wxid_guard", "persona", base_dir=P.legacy_root())
    ok(P.is_within(P.data_root() / "accounts" / "wxid_guard", guard_path)
       and guard_path.parent.is_dir(),
       "base kind 的 ensure 写账号目录（<data root>/accounts/<id>/persona.md）")
    ok(not (P.legacy_root() / "data" / "persona.wxid_guard.md").exists()
       and not (P.legacy_root() / "data" / "accounts").exists(),
       "旧项目根里一个文件都没建（旧项目只读）")
    saved_root = os.environ.get(DATA_ROOT_ENV)
    os.environ[DATA_ROOT_ENV] = str(P.legacy_root())
    try:
        raises(lambda: P.data_root(), AssetError, "显式写根落在旧项目下 -> 拒绝")
    finally:
        os.environ[DATA_ROOT_ENV] = saved_root

    # ================================================================== 11 P2 密钥出口
    print("11) 审计 P2：show 默认掩码，--show-secret 才明文")
    tmp = tmpdir()
    a = AccountAssets("wxid_secret")
    a.ensure()
    full = "sk-" + "x" * 16 + "9876"
    write_json(shared_ai_settings_path(), {
        "providers": [{"id": "p1", "api_key": full, "base_url": "https://x"},
                      {"id": "p2", "api_key": "env:MY_KEY"},
                      {"id": "p3", "api_key": "tok-SHORT"}],
        "search": {"api_key": "sk-" + "x" * 16 + "0001"},
        "active_model": "G", "temperature": 0.5, "max_tokens": 8000,
    })
    code, out, err = run_cli(["show", "--account", "wxid_secret"])
    payload = json.loads(out)
    ok(code == 0 and err == "", "show 默认退出 0 且无警告")
    ok(full not in out, "默认 show 不含完整 api_key")
    ok(payload["providers"][0]["api_key"] == "sk-****9876", "默认掩码形如 sk-****abcd")
    ok(payload["providers"][1]["api_key"] == "env:MY_KEY", "env: 引用原样保留")
    ok(payload["providers"][2]["api_key"] == "****RT", "短密钥只留末 2 位")
    ok(payload["search"]["api_key"] == "sk-****0001", "search.api_key 也脱敏")
    ok(payload["max_tokens"] == 8000, "max_tokens 不被误判成密钥")
    ok(payload["_resolve"]["redacted"] == ["providers[0].api_key", "providers[2].api_key",
                                           "search.api_key"], "redacted 只列真正被脱敏的字段")

    code, out, err = run_cli(["show", "--account", "wxid_secret", "--show-secret"])
    ok(code == 0 and full in out, "--show-secret 才输出明文")
    ok("[WARN]" in err and "明文" in err, "--show-secret 先打警告（stderr，不污染 JSON）")
    ok(json.loads(out)["providers"][0]["api_key"] == full, "--show-secret JSON 里是真实值")

    ok(mask_secret(full) == "sk-****9876", "mask_secret 形状")
    ok(mask_secret("env:ABC") == "env:ABC" and mask_secret("vault://x/y") == "vault://x/y",
       "mask_secret 保留 env:/vault: 引用")
    ok(mask_secret("abc") == "****", "mask_secret 极短值全掩")
    ok(mask_secret("sk-12345678") == "****78", "mask_secret 中等长度只留末 2 位")
    red, red_paths = redact_secrets({"a": 1, "providers": [{"api_key": full}],
                                     "_resolve": {"x": 1}})
    ok(red["_resolve"] == {"x": 1} and red["providers"][0]["api_key"] == "sk-****9876",
       "redact_secrets 保留 _resolve 元信息")
    ok(red_paths == ["providers[0].api_key"], "redact_secrets 返回字段路径")

    old = Path(tempfile.mkdtemp(prefix="acct-secret-old-"))
    write_json(old / "data" / "ai_settings.json", {"providers": [{"id": "old", "api_key": full}]})
    push_ai_settings_to_all("wxid_secret", base_dir=old)
    disk = shared_ai_settings_path().read_text(encoding="utf-8")
    ok(full in disk, "push 底稿复制：密钥仍明文落盘（用户已确认可接受，阶段 4 改 vault/env）")
    code, out, err = run_cli(["show", "--account", "wxid_secret", "--no-legacy"])
    ok(full not in out, "push 之后 show 默认仍不打印完整密钥")

    # ================================================================== 12 P3 私有 id 校验
    print("12) 审计 P3：resolve/ensure 对私有 kind 强制校验账号 id")
    tmp = tmpdir()
    data_root = P.data_root()
    bad_ids = ["", "   ", ".", "..", "...", "../evil", r"..\evil", "a/b", r"a\b",
               r"C:\x", "C:x", "a b", "x" * 129]
    for bad in bad_ids:
        raises(lambda b=bad: resolve(b, "private_persona"), AssetError,
               "resolve 拒绝私有 kind 非法 id: %r" % (bad,))
        raises(lambda b=bad: P.ensure(b, "private_persona"), AssetError,
               "ensure 拒绝私有 kind 非法 id: %r" % (bad,))
    ok(not (tmp / "evil").exists() and not (tmp.parent / "evil").exists(),
       "ensure 非法 id 没有在 data/accounts 外建目录")
    for kind in PRIVATE_KINDS:
        raises(lambda k=kind: resolve("../../escape", k), AssetError,
               "resolve 拒绝穿越（%s）" % kind)
        raises(lambda k=kind: P.ensure("../../escape", k), AssetError,
               "ensure 拒绝穿越（%s）" % kind)
    ok(resolve("wxid_a", "private_persona")["path"]
       == data_root / "accounts" / "wxid_a" / "persona.md", "合法 id 路径落在 data/accounts/<id>/")
    for good in ("wxid_a", "a@b", "a.b-c_1", "x" * 128):
        ok(P.is_valid_account_id(good), "合法 id 接受: %r" % (good,))
    ok(not P.is_valid_account_id("x" * 129) and not P.is_valid_account_id("a/b")
       and not P.is_valid_account_id(r"C:\x"), "超长/分隔符/盘符 -> 非法")
    p = P.ensure("wxid_ok", "private_stickers")
    ok(p == data_root / "accounts" / "wxid_ok" / "stickers" and p.is_dir(),
       "ensure 私有目录落在 data/accounts/<id>/")
    ok(P.is_within(data_root / "accounts" / "wxid_ok", p), "ensure 路径在 accounts/<id>/ 之下")

    # ================================================================== 13 次要项
    print("13) 审计次要项：legacy 只读守卫 / 事务化 / 坏编码 / 路径统一 / 范围校验")
    tmp = tmpdir()
    data_root = P.data_root()
    a = AccountAssets("wxid_r2")
    a.ensure()

    old = Path(tempfile.mkdtemp(prefix="acct-r2-old-"))
    legacy = write_json(old / "data" / "ai_settings.json", {"active_model": "OLD"})
    before = tree_state(old)
    saved_shared_env = os.environ.get(SHARED_AI_SETTINGS_ENV)
    os.environ[SHARED_AI_SETTINGS_ENV] = str(legacy)
    try:
        raises(lambda: push_ai_settings_to_all("wxid_r2", base_dir=old), AssetError,
               "WXBOT_SHARED_AI_SETTINGS 指向 legacy -> push 拒绝（R2）")
        ok(tree_state(old) == before, "被拒绝后 legacy 文件零改动")
        ok(not (data_root / "shared" / "ai_settings.json").exists(),
           "被拒绝后也没写默认共享池")
    finally:
        if saved_shared_env is None:
            os.environ.pop(SHARED_AI_SETTINGS_ENV, None)
        else:
            os.environ[SHARED_AI_SETTINGS_ENV] = saved_shared_env
    raises(lambda: push_ai_settings_to_all("wxid_r2", base_dir=old, global_path=str(legacy)),
           AssetError, "显式 --global-path 指向 legacy -> 拒绝")
    raises(lambda: push_ai_settings_to_all(
        "wxid_r2", base_dir=old,
        global_path=str(P.legacy_root() / "data" / "custom-secret-test.json")),
        AssetError, "显式 global_path 落在真实旧项目根 -> 拒绝")
    rep_rel = push_ai_settings_to_all("wxid_r2", base_dir=old, global_path="rel/ai.json")
    ok((data_root / "rel" / "ai.json").is_file(), "相对 --global-path 按 data root 解析（不按 CWD）")
    ok(rep_rel["global"]["explicit"] is True, "显式目标标记 explicit=True")

    # P6：坏 registry id 不产生半完成状态
    tmp = tmpdir()
    data_root = P.data_root()
    reg = Registry(P.accounts_registry_path())
    reg.upsert(Account(id="wxid_ok"))
    reg.upsert(Account(id="wxid_ok2"))
    reg._data["accounts"]["../evil"] = {"id": "../evil"}       # 手工坏数据（默认不会出现）
    reg.save()
    for aid in ("wxid_ok", "wxid_ok2"):
        AccountAssets(aid).ensure()
        AccountAssets(aid).write_ai_override({"active_model": "A-" + aid})
    shared = write_json(shared_ai_settings_path(),
                        {"active_model": "G", "providers": [{"id": "p"}]})
    ok(shared == data_root / "shared" / "ai_settings.json", "共享池在 data root 下")
    rep_bad = push_ai_settings_to_all("wxid_ok", clear_overrides=True)
    ok(rep_bad["invalid_ids"] == ["../evil"], "坏 registry id 进 invalid_ids（不静默）")
    ok(rep_bad["cleared"] == ["wxid_ok", "wxid_ok2"], "合法号全部清空（没有只清一半）")
    ok(not (data_root.parent / "evil").exists(), "坏 id 没有在 data root 外建目录")
    ok(json.loads(shared.read_text(encoding="utf-8"))["active_model"] == "A-wxid_ok",
       "全局只写一次且写完（不是写一半再抛错）")
    ok(AccountAssets("wxid_ok2").read_ai_override() == {}, "第二个合法号也清了（没有半完成状态）")
    raises(lambda: push_ai_settings_to_all("../evil", clear_overrides=True), AssetError,
           "当前号 id 非法 -> 在任何写之前报错（事务化）")

    # P7：坏 UTF-8 -> AssetError
    tmp = tmpdir()
    a = AccountAssets("wxid_badutf")
    a.ensure()
    a.path("private_persona").write_bytes(b"\xff\xfe\x00bad")
    raises(lambda: a.read_persona(), AssetError, "persona 非法 UTF-8 -> AssetError（P7）")
    a.path("private_ai_override").write_bytes(b"\xff\xfe{}")
    raises(lambda: a.read_ai_override(), AssetError, "override 非法 UTF-8 -> AssetError")
    a.path("private_groups").write_bytes(b"\xff\xfe")
    raises(lambda: a.read_groups(), AssetError, "groups 非法 UTF-8 -> AssetError")
    a.path("private_stickers_selection").write_bytes(b"\xff\xfe{}")
    raises(lambda: a.read_stickers(), AssetError, "stickers 非法 UTF-8 -> AssetError")

    # P8：路径统一走 accounts.paths
    tmp = tmpdir()
    data_root = P.data_root()
    ok(P.accounts_root() == data_root / "accounts", "accounts_root() 来自 paths（P8）")
    ok(P.accounts_registry_path() == data_root / "accounts.json", "注册表路径来自 paths")
    AccountAssets("wxid_paths").ensure()
    ok(account_ids() == ["wxid_paths"], "account_ids 用 data root 的注册表/目录")

    # P9：数值范围
    tmp = tmpdir()
    a = AccountAssets("wxid_range")
    a.ensure()
    for key, value in (("temperature", -0.1), ("temperature", 2.1), ("temperature", -1),
                       ("max_tokens", 0), ("max_tokens", MAX_TOKENS_MAX + 1)):
        raises(lambda k=key, v=value: a.write_ai_override({k: v}), AssetError,
               "范围外被拒（P9）: %s=%r" % (key, value))
    ok(a.write_ai_override({"temperature": TEMPERATURE_MIN}) == {"temperature": TEMPERATURE_MIN},
       "temperature 下限接受")
    ok(a.write_ai_override({"temperature": TEMPERATURE_MAX}) == {"temperature": TEMPERATURE_MAX},
       "temperature 上限接受")
    ok(a.write_ai_override({"max_tokens": MAX_TOKENS_MIN}) == {"max_tokens": MAX_TOKENS_MIN},
       "max_tokens 下限接受")
    ok(a.write_ai_override({"max_tokens": MAX_TOKENS_MAX}) == {"max_tokens": MAX_TOKENS_MAX},
       "max_tokens 上限接受")

    # 测试缺口 3/4：dry-run 全树零写入；clear 不碰 persona/groups/stickers
    tmp = tmpdir()
    data_root = P.data_root()
    write_json(shared_ai_settings_path(), {"active_model": "G", "providers": [{"id": "p"}]})
    a = AccountAssets("wxid_dry")
    a.ensure()
    b = AccountAssets("wxid_dry_b")
    b.ensure()
    a.write_persona("P-A")
    b.write_persona("P-B")
    a.write_groups(["1@chatroom"])
    b.write_groups(["2@chatroom"])
    a.write_stickers({"ids": ["s1"]})
    a.write_ai_override({"active_model": "A"})
    b.write_ai_override({"active_model": "B"})
    before = tree_state(data_root)
    rep_dry = push_ai_settings_to_all("wxid_dry", base_dir=tmp, clear_overrides=True, dry_run=True)
    ok(tree_state(data_root) == before, "dry-run 全树零写入（哈希/size/mtime 全同）")
    ok(sorted(rep_dry["cleared"]) == ["wxid_dry", "wxid_dry_b"], "dry-run 报告 cleared")
    ok(rep_dry["global"]["written"] is False, "dry-run 报告未写全局")

    before = tree_state(data_root)
    push_ai_settings_to_all("wxid_dry", base_dir=tmp, clear_overrides=True)
    after = tree_state(data_root)
    changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
    ok(changed == {"shared/ai_settings.json",
                   "accounts/wxid_dry/ai_settings.override.json",
                   "accounts/wxid_dry_b/ai_settings.override.json"},
       "clear_overrides 只改全局 + override（persona/groups/stickers 零改动）")
    ok(a.read_persona()["text"] == "P-A\n" and a.read_groups() == [{"group_id": "1@chatroom"}]
       and a.read_stickers()["ids"] == ["s1"], "persona/groups/stickers 内容未变")

    restore_env()

    print()
    print("共 %d 项断言" % COUNT)
    if FAIL:
        print("[FAIL] %d 项:" % len(FAIL))
        for f in FAIL:
            print("  - " + f)
        return 1
    print("[OK] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
