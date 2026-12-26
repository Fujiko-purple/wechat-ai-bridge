"""v2/accounts —— 多账号模块（数据模型 / 路径映射 / 状态推导 / 账号私有层）。

对外只暴露这几个入口，其它模块直接用它们，禁止自己拼路径。
阶段 3 新增：private.py（账号私有资产 + 共享模型池）与 memory_scope.py（记忆作用域接口）。

private / memory_scope 用 PEP 562 懒加载导出（不在包 import 时立刻导入）：
  · 避免 accounts.private 依赖 yaml 把 accounts 包的导入变重；
  · 关键：让 python -m accounts.private 不被包 __init__ 预导入（否则 runpy 会警告
    「found in sys.modules before execution」，模块被加载两份，类身份不一致）。
"""
from .registry import (  # noqa: F401
    SCHEMA, STATES, Account, SecretRef, Source, Registry,
)
from .paths import (  # noqa: F401
    KINDS, PRIVATE_KINDS, account_paths, ensure, group_paths,
    legacy_public_paths, private_paths, resolve, shared_paths,
)
from .state import (  # noqa: F401
    ERR_DISABLED, ERR_NEEDS_KEY, ERR_NOT_LOGGED_IN, ERR_SOURCE_MISSING,
    REASON_ALPHA_ACCOUNT_MISSING, REASON_ALPHA_HANDLE_NOT_OPEN,
    REASON_ALPHA_NOT_READY, REASON_ALPHA_NOT_SELECTED, REASON_ALPHA_UNREACHABLE,
    REASON_DISABLED, REASON_NO_KEYS, REASON_PRIORITY, REASON_SOURCE_MISSING,
    REASON_TEXT, REASON_WECHAT_LOGGED_IN_AS_OTHER, REASON_WECHAT_NOT_LOGGED_IN,
    active, derive_access, derive_state, detect_logged_in, match, refresh,
)


#: ⚠️ 路径统一（任务 A）的布局入口也走懒加载：`python -m accounts.layout` 时
#:    包 __init__ 不能预先 import 它（runpy 会把模块加载两份，见模块文档）。
_LAZY_EXPORTS = {
    "LAYOUT_KINDS": (".layout", "ALL_KINDS"),
    "account_dir": ".layout",
    "layout_path": (".layout", "path"),
    "layout_paths": (".layout", "paths"),
    "migrate_layout": (".layout", "migrate"),
    "migrate_account_files": (".layout", "migrate_account"),
    # 账户改名（任务 B）：显示名唯一来源解析/写入
    "resolve_display_name": ".identity",
    "set_display_name": ".identity",
    "validate_display_name": ".identity",
    "config_bot_name": ".identity",
    "list_display_names": ".identity",
    "display_name_source": ".identity",
    "DISPLAY_NAME_MAX": ".identity",
    "AccountAssets": ".private",
    "AssetError": ".private",
    "OVERRIDE_KEYS": ".private",
    "PUSH_KEYS": ".private",
    "account_ids": ".private",
    "ensure_account_layout": ".private",
    "load_global_ai_settings": ".private",
    "push_ai_settings_to_all": ".private",
    "read_ai_settings_file": ".private",
    "resolve_ai_settings": ".private",
    "MemoryScope": ".memory_scope",
    "SCOPE_KINDS": ".memory_scope",
    "account_group_scope": ".memory_scope",
    "account_scope": ".memory_scope",
    "global_scope": ".memory_scope",
    "group_scope": ".memory_scope",
    "make_scope": ".memory_scope",
    "parse_memory_key": ".memory_scope",
}

__all__ = [
    "SCHEMA", "STATES", "Account", "SecretRef", "Source", "Registry",
    "KINDS", "PRIVATE_KINDS", "account_paths", "ensure", "resolve",
    "private_paths", "group_paths", "shared_paths", "legacy_public_paths",
    "LAYOUT_KINDS", "account_dir", "layout_path", "layout_paths", "migrate_layout",
    "migrate_account_files",
    "resolve_display_name", "set_display_name", "validate_display_name",
    "config_bot_name", "list_display_names", "display_name_source",
    "DISPLAY_NAME_MAX",
    "active", "derive_state", "derive_access", "detect_logged_in", "match", "refresh",
    "ERR_DISABLED", "ERR_NEEDS_KEY", "ERR_NOT_LOGGED_IN", "ERR_SOURCE_MISSING",
    "REASON_DISABLED", "REASON_SOURCE_MISSING", "REASON_NO_KEYS",
    "REASON_ALPHA_UNREACHABLE", "REASON_ALPHA_ACCOUNT_MISSING",
    "REASON_ALPHA_NOT_READY", "REASON_ALPHA_HANDLE_NOT_OPEN",
    "REASON_ALPHA_NOT_SELECTED", "REASON_WECHAT_NOT_LOGGED_IN",
    "REASON_WECHAT_LOGGED_IN_AS_OTHER", "REASON_PRIORITY", "REASON_TEXT",
    "AccountAssets", "AssetError", "OVERRIDE_KEYS", "PUSH_KEYS",
    "account_ids", "ensure_account_layout", "load_global_ai_settings",
    "push_ai_settings_to_all", "read_ai_settings_file", "resolve_ai_settings",
    "MemoryScope", "SCOPE_KINDS", "account_group_scope", "account_scope",
    "global_scope", "group_scope", "make_scope", "parse_memory_key",
]


def __getattr__(name):

    target = _LAZY_EXPORTS.get(name)
    if not target:
        raise AttributeError("module %r has no attribute %r" % (__name__, name))
    import importlib

    module_name, attr = target if isinstance(target, tuple) else (target, name)
    mod = importlib.import_module(module_name, __name__)
    value = getattr(mod, attr)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_LAZY_EXPORTS))
