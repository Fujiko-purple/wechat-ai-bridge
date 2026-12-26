# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import functools
import inspect
import json
import logging
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Optional

from access.switch import (
    SwitchAborted, SwitchError, SwitchRejected, SwitchUnconfirmed,
    rollback_selection as _rollback_selection, switch as _access_switch,
)
from app import account_paths as _account_paths
# 阶段 4b 第 5 步（依赖表 #20）：补拉游标按账号/群保存（CatchupSession）。
from app import catchup as _catchup_mod
# 阶段 4b 第 1 步：按号配置（config.yaml + config.<alias>.yaml；见 app/config_loader.py）
from app import config_loader as _config_loader
from app import group_names as _group_names_mod
from app import limits as _limits_mod
from app.runtime import DEFAULT_REGISTRY_PATH, BotRuntime, TaskSpec

log = logging.getLogger("bot.account_runtime")

#: 新运行时的默认停止窗口（与 BotRuntime 对齐；可从 config.runtime.stop_timeout 覆盖）
DEFAULT_STOP_TIMEOUT = 10.0
#: 热切结果 status（admin 路由按这个字段分流，见 admin/routers/accounts.py）
STATUS_SWITCHED = "switched"
STATUS_UNAVAILABLE = "unavailable"


# ============================================================
# 小工具
# ============================================================
async def _maybe_await(value):
    """兼容同步/异步：工厂、start()、stop()、激活回调都可能是 async。"""
    if inspect.isawaitable(value):
        return await value
    return value


def _read_text_silent(path) -> str:
    """读文本，失败返回空串（**不抛、不打 INFO**：attach 模式不能让默认启动多一行日志）。"""
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return ""


def _factory_kwargs(factory, base_dir, name) -> dict:
    """按工厂签名决定要不要传 base_dir / name（不捕获 TypeError，避免吞掉工厂内部错误）。"""
    kwargs = {}
    try:
        params = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        return kwargs
    if "base_dir" in params:
        kwargs["base_dir"] = base_dir
    if "name" in params:
        kwargs["name"] = name
    return kwargs


def _bind_brain_settings_context(account_id, base_dir, settings_path=None):

    try:
        from llm import brain as _brain_mod
        _brain_mod.set_active_account(account_id or "", base_dir=base_dir,
                                      settings_path=settings_path)
    except Exception as exc:                                     # noqa: BLE001
        log.debug("绑定模型设置账号上下文失败（模块级读取仍按进程环境）：%s: %s",
                  type(exc).__name__, exc)


def _default_reader_factory(account, config, **kwargs):
    """账号模式的默认读通道（access.build_reader；不在这里猜 kind）。"""
    import access
    return access.build_reader(account, config)


def _default_sender_factory(account, config, **kwargs):

    import access
    bot_name = ""
    try:
        from accounts import resolve_display_name
        bot_name = resolve_display_name(account, config)
    except Exception:                                            # noqa: BLE001 - 名字不能挡建通道
        bot_name = ""
    if not bot_name and isinstance(config, dict):
        bot_name = str((config.get("bot") or {}).get("name") or "")
    if not bot_name:
        bot_name = str(getattr(account, "display_name", "") or "")
    return access.build_sender(account, config, bot_name=bot_name)


def sticker_prefer_whale(cfg) -> bool:
    """表情库「只发小助手自设」开关：stickers.prefer_whale > bot.prefer_whale > True。

    ⚠️ **唯一实现**：bot.py 在 import 期建 STICKERS 与 AccountRuntime.reload_stickers 都调这里。
       两边各写一套查找顺序，就会出现「启动看 A 套、热切看 B 套」的两套读者
       （阶段 3 审计 R11 的同一类问题，别再复制一遍）。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    sec = cfg.get("stickers")
    if not isinstance(sec, dict) or sec.get("prefer_whale") is None:
        sec = cfg.get("bot")
    if not isinstance(sec, dict):
        return True
    return bool(sec.get("prefer_whale", True))


def _normalize_account(account, registry=None, config=None):
    """账号入参归一：None / Account / id 字符串（与 BotRuntime._normalize_account 同规则）。"""
    if account is None:
        return None
    if not isinstance(account, str):
        return account
    acct_id = account.strip()
    if not acct_id:
        return None
    reg = registry
    if reg is None:
        from accounts import Registry
        path = DEFAULT_REGISTRY_PATH
        acct_cfg = (config or {}).get("accounts") if isinstance(config, dict) else None
        if isinstance(acct_cfg, dict) and str(acct_cfg.get("registry_path") or "").strip():
            path = Path(str(acct_cfg["registry_path"]).strip())
        reg = Registry(path)
    found = reg.get(acct_id)
    if found is None:
        raise ValueError("账号不存在：%s（注册表：%s）" % (acct_id, getattr(reg, "path", "?")))
    return found


def _describe_component(obj) -> dict:
    """组件摘要（只读属性，任何异常都吞掉 —— describe() 不能因为排障对象而抛）。"""
    if obj is None:
        return {"type": "", "present": False}
    out = {"type": type(obj).__name__, "present": True}
    for attr in ("closed", "mode", "bot_name"):
        try:
            value = getattr(obj, attr)
        except Exception:                                        # noqa: BLE001
            continue
        if isinstance(value, (str, int, float, bool)):
            out[attr] = value
    out["aclose"] = callable(getattr(obj, "aclose", None))
    return out


def _registry_file_data(registry) -> dict:
    """直读磁盘上的 accounts.json（**不信任**内存状态；与 access.switch._read_persisted 同口径）。"""
    path = getattr(registry, "path", None)
    if path is None:
        raise ValueError("registry 没有 path，无法回读磁盘")
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("accounts.json 顶层不是对象")
    return data


def _readback_problems(registry, target_id: str, generation: int, expected_state: str) -> list:
    """二次对账：磁盘 selected / 目标 generation / state；内存 registry 也再核一遍。"""
    problems = []
    data = _registry_file_data(registry)
    accounts = data.get("accounts") or {}
    if not isinstance(accounts, dict):
        accounts = {}
    raw = accounts.get(target_id) or {}
    if not isinstance(raw, dict):
        raw = {}
    if data.get("selected") != target_id:
        problems.append({"check": "persisted_selected", "expected": target_id,
                         "observed": data.get("selected")})
    try:
        persisted_generation = int(raw.get("handle_generation") or 0)
    except (TypeError, ValueError):
        persisted_generation = 0
    if persisted_generation != generation:
        problems.append({"check": "persisted_generation", "expected": generation,
                         "observed": raw.get("handle_generation")})
    if raw.get("state") != expected_state:
        problems.append({"check": "persisted_state", "expected": expected_state,
                         "observed": raw.get("state")})
    if registry.selected_id() != target_id:
        problems.append({"check": "selected", "expected": target_id,
                         "observed": registry.selected_id()})
    fresh = registry.get(target_id)
    if fresh is None:
        problems.append({"check": "account", "expected": "存在", "observed": None})
    else:
        if fresh.handle_generation != generation:
            problems.append({"check": "generation", "expected": generation,
                             "observed": fresh.handle_generation})
        if fresh.state != expected_state:
            problems.append({"check": "state", "expected": expected_state,
                             "observed": fresh.state})
    return problems


async def _close_component(obj) -> None:
    """关闭组件：aclose() 优先，其次 close()；同步/异步都兼容（与 app/runtime.py 同规则）。"""
    for attr in ("aclose", "close"):
        fn = getattr(obj, attr, None)
        if not callable(fn):
            continue
        result = fn()
        if inspect.isawaitable(result):
            await result
        return


async def _safe_stop(runtime, logger) -> Optional[dict]:
    """停一个（可能只是半建好的）运行时：不抛，错误只记日志（失败矩阵要求「保持停止」）。"""
    if runtime is None:
        return None
    stop = getattr(runtime, "stop", None)
    if not callable(stop):
        return None
    try:
        return await _maybe_await(stop())
    except Exception as exc:                                     # noqa: BLE001
        logger.warning("停止新运行时失败（已忽略，生产保持停止）：%s: %s",
                       type(exc).__name__, exc)
        return None


# ============================================================
# 账号运行时
# ============================================================
class AccountRuntime:
    """一个账号的运行时对象（reader + sender + 群名 + 人设 + 私有资产 + 任务）。

    两种构造方式（与 BotRuntime 的两种用法对应）：

    1. **账号模式**（热切时新建）::

           rt = AccountRuntime(account, config=CFG, tasks=[("poll", loop_poll), …])
           await rt.start()      # 建 reader/sender/群名/人设/资产 + 起任务
           await rt.stop()       # 停任务 + aclose reader/sender（BotRuntime.stop）

    2. **attach 模式**（bot.py 默认启动，复用启动期已建好的对象）::

           rt = AccountRuntime(account, reader=wf, sender=sender, group_names=GROUP_NAMES,
                               persona_path=_persona_path, bot_runtime=_RUNTIME)
           await rt.start()      # 只挂引用 + 读人设摘要；**不建任务、不建通道、不打日志**
           await rt.stop()       # 委托给注入的 BotRuntime（同一个 stop 语义）

    生命周期：created --start()--> running --stop()--> stopped。
    start() 只能成功一次（stop 之后再 start 抛 RuntimeError）；stop() 幂等、不抛、不退出进程。
    """

    def __init__(self, account=None, *, config=None, base_dir=None, name="account-runtime",
                 registry=None, reader=None, sender=None, assets=None,
                 persona_path=None, persona_text=None,
                 group_names=None, group_labels=None, group_refresh_sec=None,
                 tasks=None, stoppers=None, reader_factory=None, sender_factory=None,
                 bot_runtime=None, stop_timeout=None, epoch=None,
                 brain=None, stickers=None, store=None, kb_dir=None,
                 ai_settings_path=None, sandbox_groups=None, sticker_prefer_whale=None,
                 states=None, self_wxid=None, start_ts=None,
                 readonly_gate=None, limits=None, digest_worker=None, catchup_session=None,
                 prime_group_names=False, logger=None):
        # base_dir 是「配置/账号路径的解析根」（生产 = 旧项目根）。None 时按当前目录（既有契约），
        # 但**只有显式给了 base_dir 才自动按号加载配置** —— 老调用点（测试/独立台）行为不变。
        self._base_dir_given = base_dir is not None
        self.base_dir = str(base_dir or ".")
        self.name = str(name or "account-runtime")
        self.log = logger or log
        # ⚠️ 先归一账号（字符串 id 需要 config.accounts.registry_path 才能找到注册表），
        #    再决定配置：显式传入的原样用；账号模式没传 -> 按号加载（阶段 4b 第 1 步）。
        self.config = dict(config) if isinstance(config, dict) else {}
        self.account = _normalize_account(account, registry, self.config)
        self.account_id = str(getattr(self.account, "id", "") or "")
        self._registry_path = getattr(registry, "path", None)
        # cfg = **生效配置**（默认启动就是 bot.CFG 本体；按号时是 config.<alias>.yaml 的合并结果）。
        # config = 给 BotRuntime / 通道工厂用的浅拷贝（既有契约：不让它们改到原对象）。
        self.cfg = config if isinstance(config, dict) else {}
        self.config = dict(self.cfg)
        self.config_alias = ""
        self.config_source = ""
        self.bot = {}
        self.bh = {}
        self.names = []
        self.ret = {}
        self._bind_cfg_fields()
        if not isinstance(config, dict) and self.account_id and self._base_dir_given:
            # 账号模式 + 显式给了配置根 + 没给配置：按账号加载（alias -> config.<alias>.yaml）。

            self.reload_config(self.account_id)

        self.reader = reader
        self.sender = sender
        self._reader_factory = reader_factory or _default_reader_factory
        self._sender_factory = sender_factory or _default_sender_factory
        self._assets = assets
        self._assets_error = ""
        self._persona_path = Path(persona_path) if persona_path else None
        self._persona_text = persona_text
        self._persona_info = None
        self._group_names = group_names
        self._group_labels = dict(group_labels or {})
        self._group_refresh_sec = group_refresh_sec
        self._owns_group_names = group_names is None
        self._prime_group_names = bool(prime_group_names)
        self._task_specs = list(tasks or ())
        self._stoppers = list(stoppers or ())
        self._bot_runtime = bot_runtime
        self._attached = bot_runtime is not None
        # ---- 依赖表 #3 / #4：表情库与脑是**账号级对象**（每 runtime 一份）----
        # attach 模式（默认启动）允许直接挂进程已有对象（只存引用，零副作用、零日志）；
        # 账号模式在 _start_owned() 里按号新建（也可由工厂显式调 reload_brain/reload_stickers）。
        self._brain = brain
        self._stickers = stickers
        self._store = store
        self._kb_dir = Path(kb_dir) if kb_dir else None
        self._ai_settings_path = Path(ai_settings_path) if ai_settings_path else None
        self._sandbox_groups = set(sandbox_groups or ())
        self._sticker_prefer_whale = sticker_prefer_whale
        # ---- 依赖表 #8 / #9：群状态与账号身份（每 runtime 一份）----
        # states 由 bot 用 GroupState 按目标号配置（+ 私有 groups.yaml）构建；
        # self_wxid 缺省取 account.subject_id（账号的微信 wxid，不靠消息探测）；
        # start_ts 在账号模式 start() 时落定（attach 模式由调用方传进程基线，绝不改写）。
        self._states = states if isinstance(states, dict) else {}
        subject = str(getattr(self.account, "subject_id", "") or "").strip()
        self._self_wxid = str(self_wxid if self_wxid is not None else subject).strip()
        try:
            self._start_ts = int(start_ts or 0)
        except (TypeError, ValueError):
            self._start_ts = 0
        # ---- 依赖表 #14：只读发送闸（每 runtime 一个；判定源现读本运行时账号） ----
        # attach 模式由 bot 把启动期那个 gate 挂进来；账号模式由工厂/gate 自建（绑定 self）。
        # ---- 依赖表 #15：账号级限频（每 runtime 一份；attach 挂进程原有那份，热切拿新空份） ----
        self._limits = limits if limits is not None else _limits_mod.AccountLimits()
        # ---- 依赖表 #16：群成员动态线程（每 runtime 一个 worker；attach 只挂引用） ----
        # 账号模式：_start_owned 里 start()（可重建）；attach 模式：由 bot 在 main 起完线程后挂进来。
        self._digest = digest_worker
        # ---- 依赖表 #20：补拉游标会话（账号命名空间 + 冻结集合；每 runtime 一份） ----
        self._catchup = (catchup_session if catchup_session is not None
                         else _catchup_mod.CatchupSession(
                             self._store, self.cfg, account_id=self.account_id,
                             logger=self.log))
        self._readonly_gate = readonly_gate
        self._stop_timeout = DEFAULT_STOP_TIMEOUT if stop_timeout is None else max(0.0, float(stop_timeout))
        self.epoch = int(epoch if epoch is not None else
                         (getattr(self.account, "handle_generation", 0) or 0))

        self._state = "created"          # created | starting | running | stopping | stopped
        self._start_called = False
        self._stop_report = None
        self._last_error = ""

    # ---------- 配置（阶段 4b 第 1 步 · 依赖表 #1） ----------
    def _bind_cfg_fields(self) -> None:
        """从 self.cfg 派生 bot / bh / names / ret（取值规则与 bot._bind_config 一致）。

        只读派生；不抛（坏配置在 reload_config/load_config 那一层就 fail-closed 了）。
        """
        cfg = self.cfg if isinstance(self.cfg, dict) else {}
        bot_cfg = cfg.get("bot") if isinstance(cfg.get("bot"), dict) else {}
        bh_cfg = cfg.get("behavior") if isinstance(cfg.get("behavior"), dict) else {}
        names = []
        if bot_cfg:
            names = list(bot_cfg.get("name_aliases") or [bot_cfg.get("name") or ""])
        ret_cfg = cfg.get("retrieve")
        self.bot = bot_cfg
        self.bh = bh_cfg
        self.names = names
        self.ret = ret_cfg if isinstance(ret_cfg, dict) else {}

    def reload_config(self, account_id=None, *, base_dir=None, registry_path=None) -> dict:

        acct = str(account_id if account_id is not None else self.account_id or "").strip()
        if acct and self.account_id and acct != self.account_id:
            raise ValueError(
                "reload_config 只能加载本运行时的账号（%s），拒绝在活对象上换号：%s"
                "（换号请新建 AccountRuntime）" % (self.account_id, acct))
        meta = _config_loader.load_config_with_meta(
            acct, base_dir=base_dir if base_dir is not None else self.base_dir,
            registry_path=registry_path if registry_path is not None else self._registry_path,
            logger=self.log)
        self.cfg = meta["cfg"]
        self.config = dict(meta["cfg"])
        self.config_alias = str(meta.get("alias") or "")
        self.config_source = str(meta.get("overlay_path") or "")
        self._bind_cfg_fields()
        if acct and not self.account_id:
            self.account_id = acct          # 无账号 -> 只是「配置视图」，不假装有 Account
        return self.cfg

    # ---------- 脑（依赖表 #4） ----------
    def reload_brain(self, *, cfg=None, persona_path=None, ai_settings_path=None,
                     kb_dir=None, sandbox_groups=None):

        from llm.brain import Brain
        cfg = cfg if isinstance(cfg, dict) and cfg else self.cfg
        if not isinstance(cfg, dict) or not cfg:
            raise RuntimeError("%s.reload_brain()：没有配置（拒绝拿旧脑给新号）" % self.name)
        ai_cfg = dict(cfg.get("ai") or {})
        if not ai_cfg.get("base_url") or not ai_cfg.get("api_key"):

            raise RuntimeError(
                "%s.reload_brain()：配置缺少 ai.base_url / ai.api_key（建不了模型客户端）"
                % self.name)
        bh_cfg = cfg.get("behavior") if isinstance(cfg.get("behavior"), dict) else {}
        ai_cfg["summary_keep_messages"] = bh_cfg.get("summary_keep_messages", 28)
        persona = Path(persona_path) if persona_path else self._persona_path
        if persona is None:
            self._resolve_persona()
            persona = self._persona_path
        if persona is None:
            raise RuntimeError("%s.reload_brain()：解析不到人设路径" % self.name)
        kb = Path(kb_dir) if kb_dir else (self._kb_dir or self._default_kb_dir())
        # 依赖表 #13：脑自带账号上下文（模块级读取的兜底仍保留，见 llm.brain.set_active_account）
        new_brain = Brain(ai_cfg, persona_path=str(persona), kb_dir=str(kb),
                          account_id=self.account_id or "", base_dir=self.base_dir)
        # ai_settings：按号解析（不信任进程环境；没有按号文件时 = 旧公共文件，值不变）
        settings_path = Path(ai_settings_path) if ai_settings_path else self._ai_settings_path
        if settings_path is None and self.account_id:
            settings_path = _account_paths.read_path(
                "ai_settings", base_dir=self.base_dir, acct_id=self.account_id)
        if settings_path is None:
            settings_path = self._default_ai_settings_path()
        new_brain._settings_path = settings_path
        # 强制重读：Brain.__init__ 已按进程环境 apply 过一次，mtime 可能是同一个文件
        new_brain._settings_mtime = -1.0
        new_brain._apply_ai_settings()
        # #13：把模块级读取（member_digest / web_tools 的兜底）绑到本号；没有账号时清空
        #（默认启动的无账号路径不调用本函数，行为不变）。
        _bind_brain_settings_context(self.account_id, self.base_dir, settings_path)
        new_brain.store = self._store
        groups = set(sandbox_groups) if sandbox_groups is not None else set(self._sandbox_groups)
        new_brain.sandbox_groups = groups
        if self._stickers is not None:
            new_brain._sticker_book = self._stickers
        self._brain = new_brain
        return new_brain

    def _cfg_can_build_brain(self) -> bool:
        """本运行时的配置是否足以建脑（有 ai.base_url + ai.api_key）。只读判断，不抛。"""
        ai = self.cfg.get("ai") if isinstance(self.cfg, dict) else None
        return isinstance(ai, dict) and bool(ai.get("base_url")) and bool(ai.get("api_key"))

    def _default_ai_settings_path(self) -> Path:
        """本号的 ai_settings 旧读路径（无按号文件 -> 旧公共 data/ai_settings.json）。

        依赖表 #13：Brain 的 _settings_path 与 webapp._ai_settings_path 都从这里取，
        避免两个读者各拼一遍。**只解析路径，不建/不写文件**。
        """
        if self.account_id:
            return Path(_account_paths.read_path(
                "ai_settings", base_dir=self.base_dir, acct_id=self.account_id))
        # 无账号：不传 acct_id，继续认 BOT_ACCOUNT（迁移前语义）
        return Path(_account_paths.read_path("ai_settings", base_dir=self.base_dir))

    def _default_kb_dir(self) -> Path:
        """知识库出厂基线（与 bot.py import 期同一个目录：v2 prompts/defaults/knowledge）。"""
        try:
            from legacy_paths import DEFAULTS_DIR
            return Path(DEFAULTS_DIR) / "knowledge"
        except Exception:                                        # noqa: BLE001 - 目录布局兜底
            return Path(self.base_dir) / "defaults" / "knowledge"

    # ---------- 表情库（依赖表 #3） ----------
    def reload_stickers(self, *, path=None, prefer_whale=None):
        """按**本号**路径新建 StickerBook（走 accounts.private 的 stickers 路径），返回它。

        路径优先级：
          1. 参数 path（测试/显式指定）；
          2. 账号私有层 <data root>/accounts/<id>/stickers（accounts.private 的 private_stickers）
             ——有 manifest 就用它；私有库为空且该号是 legacy 继承者时，首次访问
             自动从旧共享库导入一次（.bootstrap.json source=legacy），之后仍是私有层；
          3. 回落 bot.py import 期同一条解析 accounts.paths.resolve("stickers")：
             默认只建/读本号空库；只有该号配置了 accounts.sticker_legacy_fallback 时
             才回落旧按号目录 / 旧共享目录（旧按号只读，不复制）。
        只发小助手自设的开关走 sticker_prefer_whale()（唯一实现，与 import 期一致）。
        """
        from expression.stickers import StickerBook
        folder = Path(path) if path else self._resolve_stickers_dir()
        prefer = prefer_whale if prefer_whale is not None else self._sticker_prefer_whale
        if prefer is None:
            prefer = sticker_prefer_whale(self.cfg)
        self._stickers = StickerBook(folder, prefer_whale=bool(prefer))
        if self._brain is not None:
            # 让脑里的标签表也跟着这本（热切时两边必须同源）
            self._brain._sticker_book = self._stickers
        return self._stickers

    def _resolve_stickers_dir(self) -> Path:
        """表情库目录（见 reload_stickers 的优先级）。

        统一走 accounts.sticker_library.resolve（经 app.account_paths.read_path）：
        · 私有层有 manifest -> 用它（空库也优先，尊重显式清空）；
        · legacy 继承者且私有库为空 + 旧共享库有图 -> 首次访问自动导入一次；
        · 默认新账号 -> 只建/读本号空库（不复制共享库）。
        不自己另拼路径 —— bot / webapp / runtime 必须同一个解析入口。
        """
        return Path(_account_paths.read_path(
            "stickers", base_dir=self.base_dir, acct_id=self.account_id or "",
            legacy_fallback=_account_paths.sticker_legacy_fallback(
                self.cfg, self.account_id or "")))

    # ---------- 属性 ----------
    @property
    def state(self) -> str:
        return self._state

    @property
    def running(self) -> bool:
        return self._state == "running"

    @property
    def started(self) -> bool:
        return self._state in ("starting", "running")

    @property
    def stopped(self) -> bool:
        return self._state == "stopped"

    @property
    def assets(self):
        return self._assets

    @property
    def persona_path(self) -> Optional[Path]:
        return self._persona_path

    @property
    def persona_text(self) -> str:
        return self._persona_text or ""

    @property
    def group_names(self):
        return self._group_names

    @property
    def group_labels(self) -> dict:
        return dict(self._group_labels)

    @property
    def states(self) -> dict:
        """本号的 GroupState 表（依赖表 #8）。热切时由 bot._load_groups(目标 cfg) 新建。"""
        return self._states

    @property
    def self_wxid(self) -> str:
        """本号的微信 wxid（依赖表 #9）：缺省来自 account.subject_id，探测到后也可更新。"""
        return self._self_wxid

    @property
    def start_ts(self) -> int:
        """本号运行时的启动时刻（依赖表 #9；attach 模式沿用进程基线）。"""
        return self._start_ts

    def reload_states(self, states, *, group_labels=None) -> dict:

        if not isinstance(states, dict):
            raise TypeError("%s.reload_states() 需要 dict，收到 %s"
                            % (self.name, type(states).__name__))
        self._states = states
        if group_labels is not None:
            self._group_labels = dict(group_labels)

        try:
            self._sandbox_groups = {gid for gid, st in states.items()
                                    if bool(getattr(st, "sandbox", False))}
            if self._brain is not None:
                self._brain.sandbox_groups = set(self._sandbox_groups)
        except Exception:                                    # noqa: BLE001 - 替身状态对象
            pass
        return self._states

    def bind_identity(self, *, self_wxid=None, start_ts=None) -> dict:
        """更新本号身份（SELF_WXID / START_TS）；None 表示不改。返回当前值。"""
        if self_wxid is not None:
            self._self_wxid = str(self_wxid or "").strip()
        if start_ts is not None:
            try:
                self._start_ts = int(start_ts or 0)
            except (TypeError, ValueError):
                pass
        return {"self_wxid": self._self_wxid, "start_ts": self._start_ts}

    @property
    def brain(self):
        """本号的 Brain（依赖表 #4）。attach 模式 = 进程已有对象；账号模式 = 按号新建。"""
        return self._brain

    @property
    def ai_settings_path(self) -> Path:
        """本号模型设置文件路径（依赖表 #13；webapp 与 brain 共用这个判据）。"""
        if self._ai_settings_path is not None:
            return Path(self._ai_settings_path)
        brain_path = getattr(self._brain, "_settings_path", None) if self._brain is not None else None
        if brain_path:
            return Path(brain_path)
        return self._default_ai_settings_path()

    @property
    def stickers(self):
        """本号的 StickerBook（依赖表 #3）。"""
        return self._stickers

    @property
    def stickers_dir(self) -> Path:
        """本号表情库目录（依赖表 #3/#12；webapp 与发送库共用这个判据）。

        优先用已建好的 StickerBook.dir（私有层 manifest 命中时就是它），否则走
        _resolve_stickers_dir（只读判断，不建目录）。**不自己另拼一套路径。**
        """
        folder = getattr(self._stickers, "dir", None) if self._stickers is not None else None
        if folder:
            return Path(folder)
        return self._resolve_stickers_dir()

    @property
    def limits(self):

        return self._limits

    # ---------- 群成员动态线程（依赖表 #16） ----------
    @property
    def digest(self):
        """本号的群成员动态 worker（可能为 None：没有 store / 默认启动还没起线程）。"""
        return self._digest

    @property
    def store(self):
        """进程记忆库（设计上跨号共享，不随热切换）。"""
        return self._store

    # ---------- 补拉游标（依赖表 #20） ----------
    @property
    def catchup(self):

        return self._catchup

    def bind_catchup(self, session=None):
        """把本运行时绑成**进程当前**补拉会话（激活步骤调用；只换引用，不写盘）。"""
        if session is not None:
            self._catchup = session
        if self._catchup is not None:
            self._catchup.store = self._store
            self._catchup.cfg = self.cfg
            self._catchup.bind()
        return self._catchup

    def attach_digest(self, worker):
        """挂一个已经在跑的 worker（attach 模式：main 里 _start_member_digest_thread 起的那条）。

        只挂引用，不 start/stop —— 默认启动不新增线程、不改日志。
        """
        self._digest = worker
        return worker

    def _default_db_path(self) -> str:
        """本号配置里的 bot.db 路径（绝对化；store.enabled=false -> 空串）。"""
        cfg_store = self.cfg.get("store") if isinstance(self.cfg, dict) else None
        cfg_store = cfg_store if isinstance(cfg_store, dict) else {}
        if not cfg_store.get("enabled", True):
            return ""
        raw = str(cfg_store.get("db_path") or "data/bot.db")
        path = Path(raw)
        if not path.is_absolute():
            path = Path(self.base_dir) / path
        return str(path)

    def ensure_digest_worker(self):
        """按本号配置建 worker（**不启动**）。没有 store -> None（没有记忆库就没有动态）。"""
        if self._digest is not None:
            return self._digest
        if self._store is None:
            return None
        db_path = self._default_db_path()
        if not db_path:
            return None
        from app.digest_thread import DigestWorker
        self._digest = DigestWorker(self.cfg, db_path, account_id=self.account_id,
                                    logger=self.log)
        return self._digest

    def start_digest(self) -> bool:
        """起本号的 digest 线程（幂等；失败只记日志，不影响生产）。返回是否在跑。"""
        worker = self.ensure_digest_worker()
        if worker is None:
            return False
        try:
            worker.start()
        except Exception as exc:                                 # noqa: BLE001 - 线程绝不拖垮启动
            self.log.warning("群成员动态线程启动异常（机器人照常运行）：%s: %s",
                             type(exc).__name__, exc)
            return False
        return worker.running

    @property
    def readonly_gate(self):
        """本号的只读发送闸（依赖表 #14）；None = 本运行时没挂闸（默认启动路径）。

        闸绑定的是**这个运行时对象**（gate.runtime is self），所以判定时现读
        self.account_id —— 热切后同一类对象绑到新运行时即可，不需要重建判定逻辑。
        """
        return self._readonly_gate

    @readonly_gate.setter
    def readonly_gate(self, gate):
        self._readonly_gate = gate
        try:
            bind = getattr(gate, "bind_runtime", None)
            if callable(bind):
                bind(self)
        except Exception:                                    # noqa: BLE001 - 绑定失败不拖垮
            pass

    @property
    def bot_runtime(self):
        """内部/注入的 BotRuntime（任务与通道停止都走它）。"""
        return self._bot_runtime

    @property
    def attached(self) -> bool:
        """True = 复用启动期对象（bot.py 默认路径）；False = 本对象自己建。"""
        return self._attached

    def task_names(self) -> list:
        if self._bot_runtime is not None and hasattr(self._bot_runtime, "task_names"):
            try:
                return list(self._bot_runtime.task_names())
            except Exception:                                    # noqa: BLE001
                return []
        return []

    # ---------- describe ----------
    def describe(self) -> dict:
        """当前账号 / 资产 / 任务摘要（可观测；纯读，任何失败都退化成空字段）。"""
        persona = dict(self._persona_info or {})
        asset_info = None
        if self._assets is not None:
            try:
                asset_info = {"dir": str(self._assets.dir),
                              "exists": bool(self._assets.exists()),
                              "account_id": getattr(self._assets, "account_id", "")}
            except Exception as exc:                             # noqa: BLE001
                asset_info = {"error": "%s: %s" % (type(exc).__name__, exc)}
        elif self._assets_error:
            asset_info = {"error": self._assets_error}
        group_info = {"type": "", "owned": bool(self._owns_group_names)}
        if self._group_names is not None:
            group_info["type"] = type(self._group_names).__name__
            for attr in ("refresh_sec", "periodic"):
                try:
                    value = getattr(self._group_names, attr)
                except Exception:                                # noqa: BLE001
                    continue
                if isinstance(value, (int, float, bool)):
                    group_info[attr] = value
            try:
                group_info["labels"] = len(self._group_labels)
                group_info["names_cached"] = len(self._group_names.snapshot())
            except Exception:                                    # noqa: BLE001
                pass
        runtime_status = None
        if self._bot_runtime is not None and hasattr(self._bot_runtime, "status"):
            try:
                runtime_status = dict(self._bot_runtime.status())
            except Exception as exc:                             # noqa: BLE001
                runtime_status = {"error": "%s: %s" % (type(exc).__name__, exc)}
        # 配置来源（阶段 4b 第 1 步）：切号排障时第一眼要看的就是「这个运行时读的是谁的配置」
        config_info = {"account_id": self.account_id, "alias": self.config_alias or self.account_id,
                       "source": "", "bot_name": "", "keys": 0, "groups": 0}
        try:
            config_info["source"] = Path(self.config_source).name if self.config_source else ""
            config_info["bot_name"] = str(self.bot.get("name") or "")
            config_info["keys"] = len(self.cfg)
            groups = self.bot.get("groups") or []
            config_info["groups"] = len(groups) if isinstance(groups, list) else 0
        except Exception:                                        # noqa: BLE001 - describe 绝不抛
            pass
        # 依赖表 #3 / #4：切号排障第二眼要看的就是「这个运行时用的是谁的脑、谁的表情」
        brain_info = {"present": self._brain is not None, "persona_path": "",
                      "model": "", "settings": "", "sandbox_groups": 0}
        if self._brain is not None:
            try:
                brain_info.update(
                    persona_path=str(getattr(self._brain, "persona_path", "") or ""),
                    model=str(getattr(self._brain, "model", "") or ""),
                    settings=str(getattr(self._brain, "_settings_path", "") or ""),
                    sandbox_groups=len(getattr(self._brain, "sandbox_groups", ()) or ()),
                )
            except Exception as exc:                             # noqa: BLE001 - describe 绝不抛
                brain_info["error"] = "%s: %s" % (type(exc).__name__, exc)
        stickers_info = {"present": self._stickers is not None, "dir": "", "prefer_whale": None}
        if self._stickers is not None:
            try:
                stickers_info.update(
                    dir=str(getattr(self._stickers, "dir", "") or ""),
                    prefer_whale=bool(getattr(self._stickers, "prefer_whale", True)),
                )
            except Exception as exc:                             # noqa: BLE001
                stickers_info["error"] = "%s: %s" % (type(exc).__name__, exc)
        states_info = {"count": 0, "gids": []}
        try:
            states_info = {"count": len(self._states),
                           "gids": sorted(str(g) for g in self._states)[:32]}
        except Exception:                                        # noqa: BLE001 - describe 绝不抛
            pass
        # 依赖表 #20：补拉会话（账号命名空间 + 冻结群；纯读）
        catchup_info = {"present": self._catchup is not None}
        if self._catchup is not None:
            try:
                catchup_info.update(self._catchup.describe())
            except Exception as exc:                             # noqa: BLE001 - describe 绝不抛
                catchup_info["error"] = "%s: %s" % (type(exc).__name__, exc)
        # 依赖表 #16：digest 线程（纯读：在跑/属于哪个号，不探测线程内部）
        digest_info = {"present": self._digest is not None}
        if self._digest is not None:
            try:
                digest_info.update(self._digest.describe())
            except Exception as exc:                             # noqa: BLE001 - describe 绝不抛
                digest_info["error"] = "%s: %s" % (type(exc).__name__, exc)

        limits_info = {"present": True, "counts": {}}
        try:
            limits_info["counts"] = self._limits.describe()
        except Exception:                                        # noqa: BLE001 - describe 绝不抛
            limits_info["present"] = False
        # 依赖表 #14：切号排障第三眼 —— 这个运行时的发送闸绑定的是谁（**纯读，不探测登录**）
        readonly_info = {"present": self._readonly_gate is not None, "expected": ""}
        if self._readonly_gate is not None:
            try:
                readonly_info["expected"] = str(
                    getattr(self._readonly_gate, "expected_account", "") or "")
                readonly_info["bound"] = (
                    getattr(self._readonly_gate, "runtime", None) is self)
            except Exception:                                    # noqa: BLE001
                pass
        return {
            "name": self.name,
            "account_id": self.account_id,
            "identity": {"self_wxid": self._self_wxid, "start_ts": self._start_ts},
            "states": states_info,
            "config": config_info,
            "brain": brain_info,
            "stickers": stickers_info,
            "readonly": readonly_info,
            "limits": limits_info,
            "digest": digest_info,
            "catchup": catchup_info,
            "subject_id": str(getattr(self.account, "subject_id", "") or ""),
            "state": self._state,
            "epoch": self.epoch,
            "attached": self._attached,
            "running": self.running,
            "tasks": self.task_names(),
            "reader": _describe_component(self.reader),
            "sender": _describe_component(self.sender),
            "group_names": group_info,
            "persona": persona,
            "assets": asset_info,
            "bot_runtime": runtime_status,
            "last_error": self._last_error,
        }

    # ---------- 启动 ----------
    async def start(self):
        """建（或挂上）全部账号资产并启动任务；返回 self。"""
        if self._start_called:
            raise RuntimeError("%s.start() 只能调用一次（当前 state=%s）"
                               % (self.name, self._state))
        self._start_called = True
        self._state = "starting"
        try:
            if self._attached:
                self._start_attached()
            else:
                await self._start_owned()
            self._state = "running"
            # attach 模式**不打日志**：默认启动的日志要逐字节不变（硬约束）
            if not self._attached:
                # 依赖表 #9：账号模式的 START_TS = 这个号真正开始跑的时刻
                # （attach 模式沿用调用方传入的进程基线，绝不改写默认启动的语义）。
                if not self._start_ts:
                    self._start_ts = int(time.time())
                self.log.info("账号运行时已启动：account=%s tasks=%s",
                              self.account_id or "-", self.task_names())
            return self
        except BaseException:
            self._state = "starting"          # 让 stop() 正常清理
            if self._attached:
                # attach 模式启动失败时**绝不能**走 stop()：注入的 BotRuntime 是别人的生产，
                # 替它停一次就是「热切对象的失败把正在跑的机器人停掉」。
                self._state = "stopped"
                self._stop_report = self._empty_stop_report()
            else:
                await self.stop()
            raise

    def _start_attached(self) -> None:
        """attach 模式：不建任务、不建通道，只确认引用 + 读人设摘要。"""
        runtime = self._bot_runtime
        if not getattr(runtime, "started", False):
            raise RuntimeError(
                "%s.start()：注入的 bot_runtime 还没启动（attach 模式不负责启动生产任务）"
                % self.name)
        if self.reader is None:
            self.reader = getattr(runtime, "reader", None)
        if self.sender is None:
            self.sender = getattr(runtime, "sender", None)
        if self.reader is None or self.sender is None:
            raise RuntimeError("%s.start()：attach 模式需要 reader/sender（启动期对象缺失）"
                               % self.name)
        self._resolve_persona()
        self._ensure_assets()
        # #13：attach 模式（BOT_USE_SELECTED / BOT_ACCOUNT 启动）把模块级设置读取绑到本号；
        # 无账号（默认启动）不绑、不打日志 —— 行为逐字节不变。
        if self.account_id and self._brain is not None:
            _bind_brain_settings_context(self.account_id, self.base_dir,
                                         self.ai_settings_path)

    async def build_channels(self):
        """按号新建 reader/sender（**幂等**：已注入/已建好的不重建）。

        只建通道，不建任务、不启动、不打日志 —— 所以工厂可以在 start 之前显式调用它，
        让「新运行时用的是不是旧通道」这件事**在 start 之前就能对账**（审计 R1）。
        账号模式默认的 access.build_reader/build_sender 全离线（构造不发请求）。
        """
        if self.reader is None:
            if self.account is None:
                raise RuntimeError("%s.build_channels() 没有 reader，也没有 account 可用于"
                                   " build_reader" % self.name)
            self.reader = await _maybe_await(
                self._reader_factory(self.account, self.config,
                                     **_factory_kwargs(self._reader_factory,
                                                       self.base_dir, self.name)))
        if self.sender is None:
            if self.account is None:
                raise RuntimeError("%s.build_channels() 没有 sender，也没有 account 可用于"
                                   " build_sender" % self.name)
            self.sender = await _maybe_await(
                self._sender_factory(self.account, self.config,
                                     **_factory_kwargs(self._sender_factory,
                                                       self.base_dir, self.name)))
        return self.reader, self.sender

    async def _start_owned(self) -> None:
        """账号模式：按 account 新建 reader/sender/群名 + 人设 + 资产，然后起任务。"""
        await self.build_channels()
        specs = list(self._task_specs)
        if self._group_names is None:
            resolver = _group_names_mod.GroupNameResolver(
                reader=self.reader, labels=self._group_labels,
                refresh_sec=self._refresh_sec_from_config(),
                logger=self.log)
            self._group_names = resolver
            self._owns_group_names = True
            if self._prime_group_names:
                try:
                    await resolver.refresh(reason="account-runtime-start")
                except Exception as exc:                         # noqa: BLE001
                    self.log.warning("预热群名失败（继续启动，回退 label/群 ID）：%s: %s",
                                     type(exc).__name__, exc)
            if resolver.periodic:
                specs.append(TaskSpec("group_names", resolver.run_forever))
        self._resolve_persona()
        self._ensure_assets()
        # 依赖表 #3 / #4：账号模式按号建（attach 模式绝不建 —— 默认启动零副作用）。
        # 顺序：先表情库再脑（脑里注入的标签表与真正发出去的那本是同一个对象）。
        # ⚠️ 只在**显式给了 base_dir**（生产/工厂构造 = 配置与账号路径都能按号解析）时兜底建；
        #    老调用点（测试/独立台，base_dir=None）保持不建 —— 与配置自动按号加载同一条规则。
        #    真工厂会**先显式调** reload_stickers/reload_brain（见 bot 的工厂），这里只补漏。
        if self._base_dir_given:
            if self._stickers is None:
                self.reload_stickers()
            if self._brain is None and self._cfg_can_build_brain():
                self.reload_brain()
        self._bot_runtime = BotRuntime(
            reader=self.reader, sender=self.sender,
            tasks=specs, stoppers=self._stoppers,
            stop_timeout=self._stop_timeout, name=self.name, logger=self.log,
        )
        await self._bot_runtime.start()
        # 依赖表 #16：任务都起来之后才起 digest 线程（与迁移前 main 的顺序一致）。
        # 没有 store / 配置关掉 -> 不启动（只落一行配置日志，行为与迁移前一致）。
        self.start_digest()

    def _refresh_sec_from_config(self):
        if self._group_refresh_sec is not None:
            try:
                return float(self._group_refresh_sec)
            except (TypeError, ValueError):
                pass
        raw = (self.config.get("bot") or {}).get("group_name_refresh_sec", 300)
        try:
            sec = float(raw)
        except (TypeError, ValueError):
            sec = 300.0
        return max(0.0, sec)

    # ---------- 人设 / 私有资产 ----------
    def _resolve_persona(self) -> dict:
        """解析人设路径 + 读内容（全部失败都只记进 describe，不抛、不打 INFO）。"""
        if self._persona_info is not None:
            return self._persona_info
        info = {"path": "", "source": "", "legacy": None, "configured": None,
                "chars": 0, "error": ""}
        try:
            if self._persona_path is not None:
                path = Path(self._persona_path)
                if self._persona_text is None:
                    self._persona_text = _read_text_silent(path)
                info.update(path=str(path), source="explicit",
                            configured=path.is_file(),
                            chars=len(self._persona_text or ""))
            elif self._ensure_assets() is not None:
                data = self._assets.read_persona()
                self._persona_text = data.get("text") or ""
                if data.get("path"):
                    self._persona_path = Path(data["path"])
                info.update(path=str(data.get("path") or ""),
                            source=str(data.get("source") or ""),
                            legacy=data.get("legacy"),
                            configured=data.get("configured"),
                            chars=len(self._persona_text or ""))
            else:
                path = _account_paths.read_path("persona", base_dir=self.base_dir,
                                                acct_id=self.account_id or "")
                self._persona_path = Path(path)
                if self._persona_text is None:
                    self._persona_text = _read_text_silent(path)
                info.update(path=str(path), source="path",
                            configured=Path(path).is_file(),
                            chars=len(self._persona_text or ""))
        except Exception as exc:                                 # noqa: BLE001
            info["error"] = "%s: %s" % (type(exc).__name__, exc)
            self._last_error = info["error"]
            self.log.debug("解析人设失败（%s）：%s", self.name, info["error"])
        self._persona_info = info
        return info

    def _ensure_assets(self):

        if self._assets is not None or not self.account_id:
            return self._assets
        try:
            from accounts.private import AccountAssets
            self._assets = AccountAssets(self.account_id, self.base_dir)
        except Exception as exc:                                 # noqa: BLE001
            self._assets_error = "%s: %s" % (type(exc).__name__, exc)
            self.log.debug("构造账号私有资产入口失败（%s）：%s", self.name, self._assets_error)
        return self._assets

    # ---------- 停止 ----------
    async def stop(self) -> dict:
        """停任务 + aclose reader/sender（经 BotRuntime，语义与现有运行时一致）。

        幂等、不抛。attach 模式委托给注入的 BotRuntime（reader/sender 由它关闭，
        这里**不重复 aclose**）；账号模式由本对象建的 BotRuntime 关闭。
        """
        if self._state == "stopped":
            return self._stop_report or self._empty_stop_report()
        if self._state == "stopping":
            return self._stop_report or self._empty_stop_report()
        if self._state == "created" and self._attached:
            # 从未 start 的 attach 对象不是「生产句柄」：stop 不能替别人停生产
            # （注入的 BotRuntime 可能正在跑别的账号，误停就是一次串号）。
            self._state = "stopped"
            self._stop_report = self._empty_stop_report()
            return self._stop_report
        self._state = "stopping"
        errors = []
        report = None
        runtime = self._bot_runtime
        # attach 模式：注入的 BotRuntime 若还没启动，**不能**替它 stop（那会把别人的通道关掉）；
        # 账号模式：BotRuntime 存在就交给它（它负责 aclose reader/sender，且 start 失败时已自清）。
        should_stop_runtime = runtime is not None and (
            not self._attached or getattr(runtime, "started", False))
        if should_stop_runtime:
            try:
                report = await _maybe_await(runtime.stop())
            except Exception as exc:                             # noqa: BLE001
                errors.append("bot_runtime.stop: %s: %s" % (type(exc).__name__, exc))
        elif (not self._attached) and runtime is None:
            # 通道建到一半就失败（或从未 start）：没有 BotRuntime 来关，这里补一次，
            # 否则「新建 reader 成功、sender 工厂失败」会漏一个连接（热切反复失败会攒句柄）。
            for label, obj in (("reader", self.reader), ("sender", self.sender)):
                if obj is None:
                    continue
                try:
                    await _close_component(obj)
                except Exception as exc:                         # noqa: BLE001
                    errors.append("关闭 %s: %s: %s" % (label, type(exc).__name__, exc))
        # 自己建的群名解析器：补一次 close（任务已由 BotRuntime 取消，这里只置位/收尾）
        if self._owns_group_names and self._group_names is not None:
            try:
                await _maybe_await(self._group_names.stop())
            except Exception as exc:                             # noqa: BLE001
                errors.append("group_names.stop: %s: %s" % (type(exc).__name__, exc))

        # join 有界且放进线程池：一次正在进行的 LLM 刷新不能把热切/关停拖死。
        if self._digest is not None:
            try:
                self._digest.stop()
            except Exception as exc:                             # noqa: BLE001
                errors.append("digest.stop: %s: %s" % (type(exc).__name__, exc))
            try:
                timeout = min(1.0, max(0.0, self._stop_timeout))
                await asyncio.to_thread(self._digest.join, timeout)
            except Exception as exc:                             # noqa: BLE001
                errors.append("digest.join: %s: %s" % (type(exc).__name__, exc))
        self._state = "stopped"
        base = dict(report or {})
        out = {
            "name": self.name,
            "account_id": self.account_id,
            "state": self._state,
            "attached": self._attached,
            "tasks": list(base.get("cancelled") or self.task_names()),
            "cancelled": list(base.get("cancelled") or []),
            "timed_out": list(base.get("timed_out") or []),
            "errors": list(errors) + list(base.get("errors") or []),
            "reader": base.get("reader") or (type(self.reader).__name__ if self.reader is not None else ""),
            "sender": base.get("sender") or (type(self.sender).__name__ if self.sender is not None else ""),
            "stopped_at": time.time(),
        }
        self._stop_report = out
        if out["errors"]:
            self.log.warning("账号运行时 %s 停止时有 %d 个错误（已收进报告）：%s",
                             self.name, len(out["errors"]), out["errors"])
        return out

    def _empty_stop_report(self) -> dict:
        return {"name": self.name, "account_id": self.account_id, "state": self._state,
                "attached": self._attached, "tasks": [], "cancelled": [], "timed_out": [],
                "errors": [], "reader": "", "sender": ""}

    def stops(self) -> list:
        """给 access.switch 的 stop 回调列表（与 BotRuntime.stops 同形）。"""
        return [self.stop]

    async def __aenter__(self):
        return await self.start()

    async def __aexit__(self, exc_type, exc, tb):
        await self.stop()
        return False


# ============================================================
# 同进程热切换
# ============================================================
async def _invoke_runtime_factory(factory, account, generation):
    """调用建运行时工厂：签名里有 generation 才传（避免把 int 当 config 塞给类）。"""
    kwargs = {}
    try:
        params = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        params = {}
    if "generation" in params:
        kwargs["generation"] = generation
    return await _maybe_await(factory(account, **kwargs))


def _runtime_like(runtime) -> bool:
    return callable(getattr(runtime, "start", None)) and callable(getattr(runtime, "stop", None))


def _freshness_problems(new_runtime, old_runtimes) -> list:

    problems = []
    if bool(getattr(new_runtime, "attached", False)):
        problems.append({"check": "runtime_attached", "expected": False, "observed": True})
    old_list = list(old_runtimes or ())
    for index, old in enumerate(old_list):
        for attr in ("reader", "sender", "brain", "stickers"):
            new_obj = getattr(new_runtime, attr, None)
            old_obj = getattr(old, attr, None)
            if new_obj is not None and new_obj is old_obj:
                problems.append({"check": "reused_" + attr, "old_runtime": index,
                                 "type": type(new_obj).__name__})
    return problems


async def _hot_switch_impl(registry, target_id: str, *,
                           old_runtimes: Optional[Iterable] = None,
                           stops=None,
                           runtime_factory: Optional[Callable] = None,
                           logged_in: Optional[str] = None,
                           allow_empty_stops: bool = False,
                           on_activated: Optional[Callable] = None,
                           rollback: bool = False,
                           logger=None) -> dict:
    """同进程热切账号：停旧 → select(gen+1) → 建新 → start → 回读对账 → 激活。

    参数：
      registry        accounts.Registry（交给 access.switch.select/save/回读）
      target_id       目标账号
      old_runtimes    旧运行时（每个都要有 async/sync stop()）；按顺序停，
                      一个失败**仍继续停其余**（access.switch 的既有语义）
      stops           额外 stop 回调（可选，与 old_runtimes 合并）
      runtime_factory 建新运行时的工厂：factory(account[, generation=…]) -> runtime|awaitable
      on_activated    激活回调（重绑进程内模块级引用等）：on_activated(runtime, result)
      allow_empty_stops  显式允许「没有旧运行时」时直接 select（**只用于生产已知停止**）
      rollback   True = select 后 build/start/回读失败（激活前）回滚注册表；
                 激活回调失败**不回滚**（进程内可能已半重绑），在 context 里标
                 rollback_skipped=activation_started。默认 False 保持旧契约。

    返回（成功）::

        {"status": "switched", "account": "<id>", "generation": N, "state": "...",
         "previous": "<旧 id>", "runtime": <新运行时>, "runtime_describe": {...},
         "hot_switched": True, "elapsed_sec": 0.12}

    抛 SwitchRejected / SwitchAborted / SwitchUnconfirmed（与 access.switch 同类，
    不自动重试、不静默回退；失败后生产保持停止）。
    """
    lg = logger or log
    started_at = time.monotonic()

    # ---------- ⓪ 参数前置校验（必须在停任何东西之前） ----------
    if registry is None:
        raise TypeError("hot_switch 需要 accounts.Registry")
    if not target_id:
        raise SwitchRejected("target_missing", "target_id 为空")
    if not callable(runtime_factory):
        # 构建新对象是必要步骤：没有工厂就别停生产（否则只会得到一个「停着的空进程」）
        raise TypeError("hot_switch 需要 runtime_factory（建新运行时的工厂）；"
                        "拒绝在停止生产之后才失败")

    old_list = list(old_runtimes or ())          # R1 对账也要用；生成器只能取一次
    stop_list = []
    for index, runtime in enumerate(old_list):
        stop = getattr(runtime, "stop", None)
        if not callable(stop):
            raise TypeError("old_runtimes[%d] 没有 stop()（%r）" % (index, runtime))
        stop_list.append(stop)
    if stops:
        stop_list.extend([stops] if callable(stops) else list(stops))
    if not stop_list and not allow_empty_stops:
        raise SwitchRejected(
            "no_stops",
            "热切必须先停旧生产：没有 old_runtimes/stops 时拒绝 select"
            "（否则会「旧号还在跑、注册表已切到新号」）",
            target_id=target_id)

    # ---------- ①–④ 校验目标 / 依次 stop / select(gen+1) / 直读磁盘回读 ----------
    # 全部委托给 access.switch（唯一实现；语义未改）。它保证：
    #   · 目标 disabled/不存在 -> SwitchRejected（生产一根手指都不动）；
    #   · stop 失败 -> 继续停其余，然后 SwitchAborted（不 select）；
    #   · select/save/回读失败 -> SwitchUnconfirmed（不重试）。
    # 回滚现场（切换前）：旧 selected、目标旧 generation/state/error
    target_before = registry.get(target_id)
    previous_id = registry.selected_id()
    target_generation = int(getattr(target_before, "handle_generation", 0) or 0)
    target_state = str(getattr(target_before, "state", "") or "")
    target_error = str(getattr(target_before, "last_error_code", "") or "")

    result = await _access_switch(registry, target_id, stop_list, logged_in=logged_in,
                                  rollback=rollback)
    account = result.get("account")
    generation = int(result.get("generation") or 0)
    expected_state = str(result.get("state") or "")
    previous = result.get("previous")

    # ---------- ⑤ 新建目标运行时 ----------
    try:
        new_runtime = await _invoke_runtime_factory(runtime_factory, account, generation)
    except Exception as exc:                                     # noqa: BLE001
        rb = (_rollback_selection(registry, previous_id, target_id, target_generation,
                                  target_state, target_error, "build_failed")
              if rollback else None)
        raise SwitchUnconfirmed(
            "switch_unconfirmed",
            "切换已落盘（selected=%s, generation=%s），但新运行时构建失败：%s: %s"
            "（不自动重试%s；旧生产已停止，请人工处理）"
            % (target_id, generation, type(exc).__name__, exc,
               "；已尝试回滚注册表" if rb else ""),
            reason="build_failed", target_id=target_id, previous=previous,
            generation=generation, rollback=rb,
            production_stopped=True, restart_required=True,
        ) from exc
    if not _runtime_like(new_runtime):
        rb = (_rollback_selection(registry, previous_id, target_id, target_generation,
                                  target_state, target_error, "build_failed")
              if rollback else None)
        raise SwitchUnconfirmed(
            "switch_unconfirmed",
            "新运行时缺少 start()/stop()：%r（不自动重试%s；旧生产已停止）"
            % (new_runtime, "；已尝试回滚注册表" if rb else ""),
            reason="build_failed", target_id=target_id, previous=previous,
            generation=generation, rollback=rb,
            production_stopped=True, restart_required=True)
    # ---------- ⑤.1 R1：新运行时必须是「新建的、自己的一套对象」 ----------
    # 审计 R1：工厂返回 attach 运行时（或复用旧通道）时，二次对账 7 项全会通过 ——

    problems = _freshness_problems(new_runtime, old_list)
    if problems:
        await _safe_stop(new_runtime, lg)
        rb = (_rollback_selection(registry, previous_id, target_id, target_generation,
                                  target_state, target_error, "reused_runtime")
              if rollback else None)
        raise SwitchUnconfirmed(
            "switch_unconfirmed",
            "新运行时复用了旧生产对象/attach 运行时（假热切，拒绝提交；已停新对象，"
            "生产保持停止，不自动重试%s）" % ("；已尝试回滚注册表" if rb else ""),
            reason="reused_runtime", target_id=target_id, previous=previous,
            generation=generation, problems=problems, rollback=rb,
            production_stopped=True, restart_required=True)

    # ---------- ⑥ 启动新运行时（失败 -> 停掉它，保持停止） ----------
    try:
        await _maybe_await(new_runtime.start())
    except Exception as exc:                                     # noqa: BLE001
        await _safe_stop(new_runtime, lg)
        rb = (_rollback_selection(registry, previous_id, target_id, target_generation,
                                  target_state, target_error, "start_failed")
              if rollback else None)
        raise SwitchUnconfirmed(
            "switch_unconfirmed",
            "新运行时启动失败：%s: %s（已停掉新运行时；生产保持停止，不自动重试%s）"
            % (type(exc).__name__, exc, "；已尝试回滚注册表" if rb else ""),
            reason="start_failed", target_id=target_id, previous=previous,
            generation=generation, rollback=rb,
            production_stopped=True, restart_required=True,
        ) from exc

    # ---------- ⑥.1 R1（第二道）：start 里再挂旧对象也算复用 ----------
    problems = _freshness_problems(new_runtime, old_list)
    if problems:
        await _safe_stop(new_runtime, lg)
        rb = (_rollback_selection(registry, previous_id, target_id, target_generation,
                                  target_state, target_error, "reused_runtime")
              if rollback else None)
        raise SwitchUnconfirmed(
            "switch_unconfirmed",
            "新运行时启动后复用了旧生产对象（假热切；已停新对象，生产保持停止%s）"
            % ("；已尝试回滚注册表" if rb else ""),
            reason="reused_runtime", target_id=target_id, previous=previous,
            generation=generation, problems=problems, rollback=rb,
            production_stopped=True, restart_required=True)

    # ---------- ⑦ 二次对账（运行时身份 + 直读磁盘 selected/generation/state） ----------
    problems = []
    runtime_account_id = str(getattr(getattr(new_runtime, "account", None), "id", "") or "")
    if runtime_account_id and runtime_account_id != target_id:
        problems.append({"check": "runtime_account", "expected": target_id,
                         "observed": runtime_account_id})
    runtime_running = getattr(new_runtime, "running", None)
    if runtime_running is not None and not runtime_running:
        problems.append({"check": "runtime_running", "expected": True,
                         "observed": runtime_running})
    try:
        problems.extend(_readback_problems(registry, target_id, generation, expected_state))
    except Exception as exc:                                     # noqa: BLE001
        problems.append({"check": "readback", "error": "%s: %s" % (type(exc).__name__, exc)})
    if problems:
        await _safe_stop(new_runtime, lg)
        rb = (_rollback_selection(registry, previous_id, target_id, target_generation,
                                  target_state, target_error, "post_activate_mismatch")
              if rollback else None)
        raise SwitchUnconfirmed(
            "switch_unconfirmed",
            "切换后回读对账失败（新运行时已停；不自动重试%s）"
            % ("；已尝试回滚注册表" if rb else "，禁止按旧号继续"),
            reason="post_activate_mismatch", target_id=target_id, previous=previous,
            generation=generation, expected_state=expected_state, problems=problems,
            rollback=rb, production_stopped=True, restart_required=True)

    # ---------- ⑧ 激活回调（重绑进程内引用；失败同样 fail-closed） ----------
    if on_activated is not None:
        try:
            await _maybe_await(on_activated(new_runtime, result))
        except Exception as exc:                                 # noqa: BLE001
            await _safe_stop(new_runtime, lg)
            # 激活回调可能已改了一部分进程内引用：**不回滚注册表**（回滚会与半重绑的
            # 进程状态打架），只如实报告 rollback_skipped。
            rb = {"attempted": False, "ok": False, "reason": "activation_started",
                  "skipped": "activation_started", "selected": previous_id,
                  "target": target_id, "target_generation": target_generation,
                  "production_stopped": True, "restart_required": True,
                  "problems": [], "error": ""}
            raise SwitchUnconfirmed(
                "switch_unconfirmed",
                "新运行时已启动但激活回调失败：%s: %s（已停掉新运行时；生产保持停止；"
                "激活已开始，未自动回滚注册表）" % (type(exc).__name__, exc),
                reason="activate_callback_failed", target_id=target_id,
                previous=previous, generation=generation, rollback=rb,
                production_stopped=True, restart_required=True,
            ) from exc

    elapsed = time.monotonic() - started_at
    summary = {}
    try:
        describe = getattr(new_runtime, "describe", None)
        if callable(describe):
            summary = dict(describe())
    except Exception as exc:                                     # noqa: BLE001
        summary = {"error": "%s: %s" % (type(exc).__name__, exc)}
    lg.info("热切换完成：%s -> %s（generation=%s, state=%s, %.2fs）",
            previous or "-", target_id, generation, expected_state, elapsed)
    return {
        "status": STATUS_SWITCHED,
        "account": target_id,
        "account_obj": account,
        "generation": generation,
        "state": expected_state,
        "previous": previous,
        "runtime": new_runtime,
        "runtime_describe": summary,
        "hot_switched": True,
        "elapsed_sec": elapsed,
    }


#: 热切防重入：同一个注册表文件同时只允许一次 hot_switch（router 的 busy 是第一道，
#: 这里是第二道 —— 直接调用 hot_switch 的测试/脚本也不能把生产停两次）。
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT = {}


def _inflight_key(registry) -> str:
    path = getattr(registry, "path", None)
    return str(path) if path else ("id:%s" % id(registry))


async def hot_switch(registry, target_id: str, *,
                     old_runtimes: Optional[Iterable] = None,
                     stops=None,
                     runtime_factory: Optional[Callable] = None,
                     logged_in: Optional[str] = None,
                     allow_empty_stops: bool = False,
                     on_activated: Optional[Callable] = None,
                     rollback: bool = False,
                     logger=None) -> dict:
    """`_hot_switch_impl` 的防重入包装（签名/返回值/异常语义完全一致）。"""
    key = _inflight_key(registry)
    with _INFLIGHT_LOCK:
        if key in _INFLIGHT:
            current = dict(_INFLIGHT.get(key) or {})
            raise SwitchRejected(
                "switch_busy",
                "已有热切正在进行（目标 %s，已 %.1f 秒）；本次拒绝，不排队、不重试"
                % (current.get("target") or "?",
                   max(0.0, time.time() - float(current.get("at") or 0.0))),
                reason="switch_busy", target_id=target_id, current=current)
        _INFLIGHT[key] = {"target": str(target_id or ""), "at": time.time()}
    try:
        return await _hot_switch_impl(
            registry, target_id, old_runtimes=old_runtimes, stops=stops,
            runtime_factory=runtime_factory, logged_in=logged_in,
            allow_empty_stops=allow_empty_stops, on_activated=on_activated,
            rollback=rollback, logger=logger)
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT.pop(key, None)


def unavailable_report(blockers, *, total=None, reason="") -> dict:
    """热切不可用（**无副作用**）：给 bot 的 hot provider / admin 路由统一结构。"""
    items = [dict(item) for item in (blockers or ())]
    if not reason:
        reason = ("热切需要全部账号相关依赖对象化；当前仍有 %d 项是启动期单例/未实现激活步骤，"
                  "需要重启进程才真正生效" % len(items))
        if total:
            reason = ("热切需要全部 %d 项依赖对象化；当前仍有 %d 项是启动期单例/未实现激活步骤，"
                      "需要重启进程才真正生效" % (int(total), len(items)))
    return {
        "status": STATUS_UNAVAILABLE,
        "available": False,
        "reason": reason,
        "blockers": items,
        "restart_reasons": ["#%s %s：%s" % (item.get("id", "?"), item.get("item", "?"),
                                            item.get("reason", "")) for item in items],
    }


# ============================================================
# webapp 挂接：把热切 provider 挂到 app.state.account_hot_switch
# ============================================================
def install_hot_switch_provider(webapp_module, provider):
    """包一层 admin.webapp.create_app，给每个新 app 挂 account_hot_switch。

    为什么不改 admin/webapp.py 的 create_app 本体：和 install_stops_provider 同样理由 ——
    只加「一个可选属性」，路由契约（路径/状态码/既有字段）不变；没挂 provider 的 app
    （测试 / 独立管理台）继续走原来的软重启路径。

    返回的包装保留原函数的一切（functools.wraps）；重复调用只更新 provider，不套娃。
    注意：与 install_stops_provider 各自套一层，互不覆盖（两个 app.state 属性独立）。
    """
    if not callable(provider):
        raise TypeError("hot switch provider 必须可调用（返回热切结果/不可用报告）")
    original = getattr(webapp_module, "create_app", None)
    if not callable(original):
        raise TypeError("webapp 模块没有 create_app()")

    if getattr(original, "_runtime_hot_switch_installed", False):
        original._runtime_hot_switch_provider = provider
        return original

    @functools.wraps(original)
    def create_app_with_hot_switch(*args, **kwargs):
        app = original(*args, **kwargs)
        try:
            app.state.account_hot_switch = create_app_with_hot_switch._runtime_hot_switch_provider
        except Exception as exc:                                 # noqa: BLE001
            log.warning("给 webapp 挂 account_hot_switch 失败（切号会继续走软重启）：%s", exc)
        return app

    create_app_with_hot_switch._runtime_hot_switch_installed = True
    create_app_with_hot_switch._runtime_hot_switch_provider = provider
    create_app_with_hot_switch.__wrapped__ = original
    webapp_module.create_app = create_app_with_hot_switch
    # 注意：这里用 debug（默认启动的日志必须逐字节不变，见模块文档）
    log.debug("已给 webapp.create_app 挂上热切 provider")
    return create_app_with_hot_switch


__all__ = [
    "AccountRuntime", "hot_switch", "unavailable_report", "sticker_prefer_whale",
    "install_hot_switch_provider",
    "STATUS_SWITCHED", "STATUS_UNAVAILABLE", "DEFAULT_STOP_TIMEOUT",
    "SwitchRejected", "SwitchAborted", "SwitchUnconfirmed", "SwitchError",
]
