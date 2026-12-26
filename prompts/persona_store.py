# -*- coding: utf-8 -*-

import os
import tempfile
import time
from pathlib import Path
from legacy_paths import DATA_DIR, DEFAULTS_DIR, LEGACY_ROOT

TEMPLATE = DEFAULTS_DIR / "persona.md"  # 首次安装模板
KV_KEY = "persona"

#: 切号后的「当前账号」+ 可选的显式路径（runtime 解析结果）。
#: 空账号 = 进程环境（BOT_ACCOUNT）或公共路径；见 persona_path()。
_ACTIVE_ACCOUNT = ""
_ACTIVE_PATH = None


def current_account_id() -> str:

    if _ACTIVE_ACCOUNT:
        return _ACTIVE_ACCOUNT
    return (os.environ.get("BOT_ACCOUNT") or "").strip()


def persona_path(account_id=None, *, for_write: bool = False) -> Path:
    """当前账号的人设路径（**唯一实现**；bot / webapp / brain 都走它）。

    · account_id 缺省 = set_active 的账号 > BOT_ACCOUNT；
    · 无账号 -> data/persona.md（迁移前路径，逐字节不变）；
    · 有账号 -> accounts.paths.resolve("persona", base_dir=旧项目根)：
        读：按号文件存在就用它，否则回落 data/persona.md（legacy=True）；
        写（for_write=True）：永远返回按号路径，避免把公共人设写坏。
    """
    acct = current_account_id() if account_id is None else str(account_id or "").strip()
    if not acct:
        return DATA_DIR / "persona.md"
    try:
        from accounts.paths import resolve
        return Path(resolve(acct, "persona", base_dir=LEGACY_ROOT,
                            prefer_legacy_for_read=not for_write)["path"])
    except Exception:                                            # noqa: BLE001 - 路径解析失败不拖垮页面
        # 与旧实现同形（data/persona.<账号>.md），至少不会写到别的号上
        return DATA_DIR / ("persona.%s.md" % acct)


def set_active(account_id=None, *, path=None) -> Path:
    """切号激活：把「当前活人设」指向 account_id（可带 runtime 解析好的 path）。

    path 优先：AccountRuntime 的人设解析是「私有层 > 旧按号 > 旧公共」，比单纯的
    legacy resolve 更完整；传进来后管理台/ brain 就是同一个文件。
    返回切换后的实际路径。**只改内存状态，不写盘。**
    """
    global _ACTIVE_ACCOUNT, _ACTIVE_PATH
    _ACTIVE_ACCOUNT = str(account_id or "").strip()
    _ACTIVE_PATH = Path(path) if path is not None and str(path).strip() else None
    return active_path()


def clear_active() -> None:
    """回到进程环境（BOT_ACCOUNT）；测试/独立管理台用。"""
    global _ACTIVE_ACCOUNT, _ACTIVE_PATH
    _ACTIVE_ACCOUNT = ""
    _ACTIVE_PATH = None


def active_account_id() -> str:
    return current_account_id()


def active_path() -> Path:
    """当前实际使用的人设路径（显式 path > 按号 resolve > 公共）。"""
    if _ACTIVE_PATH is not None:
        return Path(_ACTIVE_PATH)
    return persona_path(_ACTIVE_ACCOUNT or None)


def _p() -> Path:
    """当前读路径（允许测试 monkeypatch persona_path/active_path）。"""
    return active_path()


def _p_write() -> Path:
    """当前写路径：显式 path > 按号路径（不回落公共）> 公共。"""
    if _ACTIVE_PATH is not None:
        return Path(_ACTIVE_PATH)
    return persona_path(_ACTIVE_ACCOUNT or None, for_write=True)


def exists() -> bool:
    """唯一来源文件在不在。⚠️ 文件**在**就以它为准（哪怕是空的）—— 空的也是用户的决定。"""
    return _p().is_file()


def read_live() -> str:
    """读活人设；文件不存在就返回空串（调用方自己决定兜底）。"""
    try:
        return _p().read_text(encoding="utf-8")
    except OSError:
        return ""


def write_live(text: str, path: Path = None) -> Path:

    target = Path(path if path is not None else _p_write())
    target.parent.mkdir(parents=True, exist_ok=True)
    txt = text if text.endswith("\n") else text + "\n"
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".persona-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(txt)
        last = None
        for i in range(12):                      # 最多 12 次（约 1.3 秒），够躲开短暂的读句柄
            try:
                os.replace(tmp, str(target))
                return target
            except PermissionError as e:         # WinError 5：目标被占用
                last = e
                time.sleep(0.05 * (i + 1))
        try:                                     # 兜底：就地写（不原子，但绝不丢用户的编辑）
            with open(str(target), "w", encoding="utf-8", newline="") as f:
                f.write(txt)
            os.unlink(tmp)
            return target
        except OSError:
            raise last if last else RuntimeError("写人设失败")
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def bootstrap(kv_get=None, kv_set=None, logger=None) -> str:

    def _log(level, msg, *a):
        if logger is not None:
            try:
                getattr(logger, level)(msg, *a)
            except Exception:                                  # noqa: BLE001
                pass

    try:
        target = _p_write()
        # ⚠️ 只看"文件在不在"，**不看内容空不空**：空文件也是用户的决定（故意清空），

        if target.is_file():
            return target.read_text(encoding="utf-8")

        try:
            source = Path(_p())
            if source != Path(target) and source.is_file():
                text = source.read_text(encoding="utf-8")
                write_live(text, path=target)
                _log("info", "📝 人设已迁入账号目录 %s（来源 %s，%d 字符）",
                     target, source, len(text))
                return target.read_text(encoding="utf-8")
        except Exception as e:                                 # noqa: BLE001 - 迁移失败退回后面的顺序
            _log("warning", "人设迁入账号目录失败（继续用旧顺序）：%s: %s",
                 type(e).__name__, e)
        legacy = ""
        if kv_get is not None:
            try:
                legacy = str(kv_get(KV_KEY, "") or "")
            except Exception as e:                             # noqa: BLE001
                _log("warning", "读 kv 里旧人设失败（忽略）：%s", e)
        if legacy.strip():
            write_live(legacy, path=target)
            _log("info", "📝 人设已从数据库迁移到 %s（%d 字符）—— 以后它就是唯一来源",
                 target.name, len(legacy))
            return target.read_text(encoding="utf-8")
        if TEMPLATE.is_file():
            write_live(TEMPLATE.read_text(encoding="utf-8"), path=target)
            _log("info", "📝 人设已从模板 %s 复制到 %s", TEMPLATE.name, target.name)
            return target.read_text(encoding="utf-8")
        _log("warning", "既没有 %s 也没有模板 %s，人设将为空", target, TEMPLATE)
        return ""
    except Exception as e:                                     # noqa: BLE001
        _log("warning", "人设引导失败（不影响机器人）：%s: %s", type(e).__name__, e)
        return ""


def __getattr__(name):
    """兼容旧代码 persona_store.LIVE：返回**当前**路径，不再是 import 期常量。

    阶段 4b 第 3 步已把 LIVE 改成 persona_path(account_id)；保留这个只读别名是为了
    不打断仓库外的脚本/旧测试。新代码请直接用 persona_path()/active_path()。
    """
    if name == "LIVE":
        return active_path()
    raise AttributeError(name)
