# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
from typing import Any, Callable, Mapping, Optional

log = logging.getLogger("group_names")

#: 默认刷新间隔（秒）—— 5 分钟。群改名后最多等一个周期。
DEFAULT_REFRESH_SEC = 300.0
#: sessions() 单次等待上限（秒）。启动时最多多等这么久，读不到就回退，不拖死启动。
DEFAULT_TIMEOUT = 5.0

#: sessions() 里可能放群名的字段（按优先级）。legacy AlphaClient 的 name 就是 display_name。
_SESSION_NAME_KEYS = (
    "display_name", "displayName", "room_name", "roomName", "session_name",
    "sessionName", "group_name", "groupName", "chatroom_name", "chatroomName",
    "nickname", "name",
)

#: 消息里可能顺带带上的群名（不收 sender_name，那是说话人不是群）。
_MSG_NAME_KEYS = (
    "room_name", "roomName", "session_name", "sessionName", "group_name",
    "groupName", "chatroom_name", "chatroomName", "conversation_name",
)
_MSG_NESTED_KEYS = ("session", "room", "group", "chatroom", "conversation")


def _s(value: Any) -> str:
    """转字符串并去首尾空白（None -> 空串）。"""
    return str(value or "").strip()


def _group_id_of(item: Mapping) -> str:
    # username 是 WeFlow 会话的 ID 字段（应急兼容通道）；其余是 Alpha / 内部消息同形字段
    return _s(item.get("id") or item.get("talker") or item.get("username")
              or item.get("session_id") or item.get("sessionId")
              or item.get("group_id") or item.get("groupId"))


def _is_group_session(item: Mapping) -> bool:
    """是不是群会话。

    优先看 is_group（access/reader.py 与 legacy AlphaClient 都会算好）；
    没有就按 kind（2 / "group"）；再没有就按 id 是否带 @chatroom。
    全都未知时**不排除**（多缓存一个 id 无害，只有被问到的 id 才会被用到）。
    """
    flag = item.get("is_group")
    if isinstance(flag, bool):
        return flag
    session_type = _s(item.get("sessionType") or item.get("session_type")).lower()
    if session_type:
        if session_type in ("group", "chatroom"):
            return True
        if session_type in ("single", "contact", "friend", "friends"):
            return False
    kind = item.get("kind")
    if kind is not None:
        if kind in (2, "2", "group", "chatroom"):
            return True
        if kind in (1, "1", "contact", "friend", "friends"):
            return False
    return "@chatroom" in _group_id_of(item)


# ============================================================
# 本地来源（contact.db / session.db）—— 不依赖 Alpha
# ============================================================
def _account_of(reader: Any):
    return getattr(reader, "account", None)


def _local_paths_of(reader: Any) -> tuple:
    """从读通道推出 (db_storage 目录, keys 缓存路径)；推不出来返回 ("", "")。

    覆盖三种读通道：
      · LocalReader        —— 自己有 data_dir / keys_json；
      · FallbackReader     —— 降级后 .local_reader 才有；否则看 account；
      · AlphaReader        —— 只有 account，按 account.source("session").location 解析。
    """
    if reader is None:
        return "", ""
    try:
        from access.local_reader import resolve_local_paths
    except Exception:                                    # noqa: BLE001 - 本地来源可选
        return "", ""
    data_dir = _s(getattr(reader, "data_dir", ""))
    keys = _s(getattr(reader, "keys_json", ""))
    if not data_dir:
        local = getattr(reader, "local_reader", None)
        if local is not None:
            data_dir = _s(getattr(local, "data_dir", ""))
            keys = keys or _s(getattr(local, "keys_json", ""))
    account = _account_of(reader)
    if not data_dir and account is not None:
        source = account.source("session") if hasattr(account, "source") else None
        wxid = _s(getattr(account, "subject_id", "")) or _s(getattr(account, "id", ""))
        data_dir, default_keys = resolve_local_paths(
            getattr(source, "location", "") if source is not None else "", wxid)
        keys = keys or default_keys
    return data_dir, keys


class LocalNameSource:
    """群名/群成员本地来源（只读 contact.db + session.db；带 TTL 缓存）。

    为什么单独一层：群名解析器只依赖「能给我 {群ID: 群名}」这一个契约，
    这样测试可以直接注入假来源，生产也可以显式指定路径（不必依赖 reader）。
    """

    kind = "local"

    def __init__(self, data_dir: str, keys_json: str = "", ttl: Optional[float] = None):
        self.data_dir = _s(data_dir)
        self.keys_json = _s(keys_json)
        self._ttl = ttl
        self._info = None

    @classmethod
    def from_reader(cls, reader: Any, *, ttl: Optional[float] = None,
                    require_keys: bool = True) -> Optional["LocalNameSource"]:
        """按读通道造来源；没有数据目录 / 没有 key 缓存 -> None（不猜、不扫内存）。"""
        data_dir, keys = _local_paths_of(reader)
        if not data_dir or not os.path.isdir(data_dir):
            return None
        if require_keys and not (keys and os.path.isfile(keys)):
            return None
        return cls(data_dir, keys, ttl=ttl)

    def _reader(self):
        if self._info is None:
            from access.local_reader import get_local_info
            self._info = get_local_info(self.data_dir, self.keys_json or None,
                                        ttl=self._ttl)
        return self._info

    def names(self) -> dict:
        return dict(self._reader().group_names() or {})

    def members(self, group_id: str) -> list:
        return list(self._reader().group_members(group_id) or [])

    def member_counts(self) -> dict:
        return dict(self._reader().member_counts() or {})

    def status(self) -> dict:
        try:
            return dict(self._reader().status())
        except Exception as exc:                         # noqa: BLE001
            return {"data_dir": self.data_dir, "error": "%s: %s"
                    % (type(exc).__name__, exc)}

    def close(self) -> None:
        # 实例是进程级共享（get_local_info），这里不销毁，只断开引用
        self._info = None

    def __repr__(self):
        return "<LocalNameSource data_dir=%s>" % self.data_dir


class GroupNameResolver:
    """群名缓存 + 刷新器。一个进程一个（bot 与 webapp 同进程共享 get_resolver()）。"""

    def __init__(self, reader: Any = None, labels: Optional[Mapping[str, str]] = None,
                 *, refresh_sec: float = DEFAULT_REFRESH_SEC,
                 timeout: float = DEFAULT_TIMEOUT,
                 on_change: Optional[Callable[[str, str], None]] = None,
                 logger: Optional[logging.Logger] = None,
                 local_source: Any = None, local_auto: bool = True) -> None:
        self._reader = reader
        self._labels: dict[str, str] = {}
        self._names: dict[str, str] = {}
        self._lock = asyncio.Lock()               # refresh 串行
        self._task: Optional[asyncio.Task] = None
        self._closed = False
        self._on_change = on_change
        self.log = logger or log
        self._refresh_sec = DEFAULT_REFRESH_SEC
        self._timeout = DEFAULT_TIMEOUT
        self._last_refresh_at = 0.0
        self._last_error = ""
        #: 群名/别名版本号：**任何**展示名变化 +1（前端据此重拉群列表；见 version 属性）
        self._version = 0
        self.refresh_ok = 0
        self.refresh_err = 0
        # ---- 本地来源（contact.db / session.db）：不依赖 Alpha ----
        self._local_auto = bool(local_auto)
        self._local_source = local_source
        self._local_names: dict[str, str] = {}
        self._local_error = ""
        if self._local_source is None and self._local_auto:
            self._local_source = LocalNameSource.from_reader(reader)
        self.set_refresh_sec(refresh_sec)
        self.set_timeout(timeout)
        self.set_labels(labels)

    # ------------------------------------------------------------ 配置/注入
    @property
    def reader(self) -> Any:
        return self._reader

    def set_reader(self, reader: Any) -> None:
        """注入读通道（有 sessions() 即可）。传 None = 暂时没有数据源（回退别名）。

        同时按新 reader 重新解析**本地来源**（换号后 data_dir/keys 跟着换）：
        群名不再依赖 Alpha —— 只要本地库和 key 缓存可读，Alpha 挂了也能显示真名。
        """
        self._reader = reader
        if self._local_auto:
            self._local_source = LocalNameSource.from_reader(reader)
            self._local_names = {}
            self._local_error = ""

    def set_local_source(self, source: Any) -> None:
        """显式注入本地群名来源（None = 关闭本地来源；测试/特殊部署用）。"""
        self._local_source = source
        self._local_auto = False
        self._local_names = {}
        self._local_error = ""

    @property
    def local_source(self) -> Any:
        return self._local_source

    @property
    def local_names(self) -> dict:
        return dict(self._local_names)

    @property
    def local_error(self) -> str:
        return self._local_error

    def set_labels(self, labels: Optional[Mapping[str, str]]) -> None:

        clean: dict[str, str] = {}
        for gid, name in dict(labels or {}).items():
            gid, name = _s(gid), _s(name)
            if gid and name and name != gid:
                clean[gid] = name
        if clean != self._labels:
            self._labels = clean
            self._bump_version()

    def set_label(self, group_id: str, label: str) -> None:
        gid, name = _s(group_id), _s(label)
        if not gid:
            return
        labels = dict(self._labels)
        if name and name != gid:
            labels[gid] = name
        else:
            labels.pop(gid, None)
        if labels != self._labels:
            self._labels = labels
            self._bump_version()

    def set_refresh_sec(self, value: Any) -> None:
        """定期刷新间隔（秒）。< 0 按 0 处理；0 = 关闭定期；非法值 -> 默认 300。"""
        try:
            sec = float(value)
        except (TypeError, ValueError):
            sec = DEFAULT_REFRESH_SEC
        self._refresh_sec = max(0.0, sec)

    def set_timeout(self, value: Any) -> None:
        try:
            timeout = float(value)
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT
        self._timeout = max(0.0, timeout)

    def set_on_change(self, callback: Optional[Callable[[str, str], None]]) -> None:
        """群名变化回调（同步；异常被吞掉，绝不影响刷新/回复）。"""
        self._on_change = callback

    @property
    def refresh_sec(self) -> float:
        return self._refresh_sec

    @property
    def periodic(self) -> bool:
        """是否启用后台定期刷新（refresh_sec > 0）。"""
        return self._refresh_sec > 0

    @property
    def task(self) -> Optional[asyncio.Task]:
        return self._task

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def version(self) -> int:

        return self._version

    def _bump_version(self) -> None:
        self._version += 1

    @property
    def last_refresh_at(self) -> float:
        return self._last_refresh_at

    # ------------------------------------------------------------ 读（同步，任何线程）
    def real_name(self, group_id: str) -> str:

        return self._names.get(_s(group_id), "")

    def resolve(self, group_id: str, fallback: str = "") -> str:

        gid = _s(group_id)
        if not gid:
            return _s(fallback)
        name = self._names.get(gid)
        if name:
            return name
        alias = _s(self._labels.get(gid)) or _s(fallback)
        if alias and alias != gid:
            return alias
        return gid

    def snapshot(self) -> dict[str, str]:
        return dict(self._names)

    # ------------------------------------------------------------ 写（同步，copy-on-write）
    def note_name(self, group_id: str, name: str) -> bool:

        gid, name = _s(group_id), _s(name)
        if not gid or not name or name == gid:
            return False
        if self._names.get(gid) == name:
            return False
        names = dict(self._names)          # 整份替换：读线程不会看到半写状态
        names[gid] = name
        self._names = names
        self._bump_version()
        self._fire_change(gid, name)
        return True

    def note_message(self, msg: Any, group_id: str = "") -> str:
        """消息里若带群名就顺手更新（轮询/SSE 路径调用）。返回更新用的名字（没有 -> 空串）。"""
        if not isinstance(msg, Mapping):
            return ""
        gid = _s(msg.get("sessionId") or msg.get("session_id") or msg.get("talker")
                  or msg.get("room_id") or msg.get("roomId") or group_id)
        for key in _MSG_NAME_KEYS:
            name = _s(msg.get(key))
            if name and self.note_name(gid, name):
                return name
        for key in _MSG_NESTED_KEYS:
            sub = msg.get(key)
            if not isinstance(sub, Mapping):
                continue
            sub_gid = _group_id_of(sub) or gid
            for name_key in _SESSION_NAME_KEYS:
                name = _s(sub.get(name_key))
                if name and self.note_name(sub_gid, name):
                    return name
        return ""

    def _fire_change(self, gid: str, name: str) -> None:
        if self._on_change is None:
            return
        try:
            self._on_change(gid, name)
        except Exception as exc:                      # noqa: BLE001 - 回调失败不能反噬刷新
            self.log.warning("群名变化回调失败（忽略）：%s: %s", type(exc).__name__, exc)

    # ------------------------------------------------------------ 刷新（异步）
    @staticmethod
    def extract_names(sessions: Any) -> dict[str, str]:

        out: dict[str, str] = {}
        for item in sessions or ():
            if not isinstance(item, Mapping):
                continue
            if not _is_group_session(item):
                continue
            gid = _group_id_of(item)
            if not gid:
                continue
            for key in _SESSION_NAME_KEYS:
                name = _s(item.get(key))
                if name and name != gid:
                    out[gid] = name
                    break
        return out

    async def _fetch(self) -> Any:
        reader = self._reader
        if reader is None:
            return None
        sessions = getattr(reader, "sessions", None)
        if not callable(sessions):
            return None
        result = sessions()
        if inspect.isawaitable(result):
            if self._timeout and self._timeout > 0:
                result = await asyncio.wait_for(result, timeout=self._timeout)
            else:
                result = await result
        return result

    async def _fetch_local(self) -> dict:
        """本地来源的群名（同步读库 -> to_thread，不阻塞事件循环）。"""
        source = self._local_source
        if source is None:
            return {}
        names = getattr(source, "names", None)
        if not callable(names):
            return {}
        result = await asyncio.to_thread(names)
        if not isinstance(result, Mapping):
            return {}
        out = {}
        for gid, name in result.items():
            gid, name = _s(gid), _s(name)
            if gid and name and name != gid:
                out[gid] = name
        return out

    async def refresh(self, *, reason: str = "") -> dict[str, str]:

        async with self._lock:
            local_names: dict = {}
            local_error = ""
            if self._local_source is not None:
                try:
                    local_names = await self._fetch_local()
                except Exception as exc:              # noqa: BLE001 - 本地读失败不致命
                    local_error = "%s: %s" % (type(exc).__name__, exc)
            reader_names: dict = {}
            reader_error = ""
            try:
                sessions = await self._fetch()
                reader_names = self.extract_names(sessions)
            except Exception as exc:                  # noqa: BLE001 - 读失败不影响主流程
                reader_error = "%s: %s" % (type(exc).__name__, exc)
            self._local_names = dict(local_names)
            self._local_error = local_error
            if not local_names and reader_error and not reader_names:
                self.refresh_err += 1
                self._last_error = reader_error or local_error or "no source"
                self.log.warning("刷新群名失败（%s），沿用缓存/配置别名：%s",
                                 reason or "refresh", self._last_error)
                return dict(self._names)

            found = dict(reader_names)
            found.update(local_names)
            names = dict(self._names)                  # 合并：偶发缺群时不清掉旧名
            changed: list[tuple[str, str]] = []
            for gid, name in found.items():
                if names.get(gid) != name:
                    names[gid] = name
                    changed.append((gid, name))
            if changed:
                self._version += 1          # 一次刷新只 bump 一次（前端只重拉一次）
            self._names = names
            self.refresh_ok += 1
            self._last_refresh_at = time.time()
            self._last_error = reader_error or local_error
            for gid, name in changed:
                self._fire_change(gid, name)
            if changed:
                self.log.info("群名已更新：%s", "、".join(
                    "%s(%s)" % (name, gid) for gid, name in changed))
            return dict(names)

    # ------------------------------------------------------------ 后台定期刷新
    async def run_forever(self) -> None:
        """定期 refresh。由 bot 的运行时任务（或测试）启动；refresh_sec=0 时直接返回。"""
        if self._refresh_sec <= 0:                 # 防止误用成 sleep(0) 死循环
            return
        while not self._closed:
            await asyncio.sleep(self._refresh_sec)
            if self._closed:
                break
            await self.refresh(reason="periodic")

    async def start(self, *, refresh_first: bool = True) -> bool:
        """启动后台定期刷新。返回是否真的起了任务（refresh_sec=0 -> False）。"""
        if not self.periodic:
            return False
        if self._task is not None and not self._task.done():
            return False
        if refresh_first:
            await self.refresh(reason="start")
        self._closed = False
        self._task = asyncio.create_task(self.run_forever(), name="group-names")
        return True

    async def stop(self) -> None:
        """停掉后台任务（可重复调用）。"""
        self._closed = True
        task, self._task = self._task, None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


# ============================================================
# 进程级单例：bot.main 注入 reader；webapp/routers 直接读缓存
# ============================================================
_DEFAULT = GroupNameResolver()


def get_resolver() -> GroupNameResolver:
    return _DEFAULT


def resolve(group_id: str, fallback: str = "") -> str:
    """模块级便捷入口（webapp/routers 用；未注入 reader 时就是 label -> id）。"""
    return _DEFAULT.resolve(group_id, fallback=fallback)


def get_version() -> int:
    """进程级群名版本号（= /api/status.group_names_version 的来源）。"""
    return _DEFAULT.version


def note_message(msg: Any, group_id: str = "") -> str:
    return _DEFAULT.note_message(msg, group_id)


__all__ = [
    "DEFAULT_REFRESH_SEC", "DEFAULT_TIMEOUT", "GroupNameResolver",
    "get_resolver", "get_version", "resolve", "note_message",
]
