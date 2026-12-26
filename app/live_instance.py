# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

#: v2 项目根（本文件在 app/ 下）
V2_ROOT = Path(__file__).resolve().parents[1]
#: 线上固定端口：8789=launcher 页面入口，8799=bot 内部端口（启动器反代）
PRODUCTION_PORTS = (8789, 8799, 18789, 18799)
#: 活锁文件名
LOCK_FILENAME = ".live-instance.json"
#: 数据根环境变量（与 accounts/paths.py 同源）
DATA_ROOT_ENV = "WXBOT_DATA_ROOT"
#: 测试专用别名（run_all_tests / tests_support 会同时设置两个）
DATA_DIR_ENV_ALIAS = "BOT_DATA_DIR"
#: 测试模式环境变量
TEST_ENV = "WXBOT_TEST"
#: launcher 给子进程打的标记："launcher:<pid>"（bot 据此判断自己是不是被线上启动器拉起）
LAUNCHED_BY_ENV = "BOT_LAUNCHED_BY"
SCHEMA = 1


class TestModeViolation(RuntimeError):
    """WXBOT_TEST=1 下试图碰线上端口 / 线上数据目录（硬性违规，必须退出）。"""


class LiveInstanceError(RuntimeError):
    """线上实例冲突（活锁 pid 还活着 / 端口属于线上实例）。"""


# ============================================================
# 环境 / 路径
# ============================================================
def _env_truthy(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


def is_test_mode() -> bool:
    """是否测试模式（WXBOT_TEST=1）。"""
    return _env_truthy(TEST_ENV)


def production_data_root() -> Path:
    """线上写根：**忽略**测试环境变量，永远是 ``<v2>/data``。"""
    return V2_ROOT / "data"


def data_root(root=None) -> Path:
    """当前进程的写根：显式参数 > WXBOT_DATA_ROOT > BOT_DATA_DIR > <v2>/data。"""
    if root is not None:
        path = Path(root)
    else:
        raw = (os.environ.get(DATA_ROOT_ENV) or "").strip()
        if not raw:
            raw = (os.environ.get(DATA_DIR_ENV_ALIAS) or "").strip()
        path = Path(raw) if raw else production_data_root()
        if not path.is_absolute():
            path = V2_ROOT / path
    try:
        return path.resolve()
    except OSError:                                              # pragma: no cover - 极端路径
        return Path(os.path.abspath(str(path)))


def live_lock_path(root=None) -> Path:
    """活锁路径：``<data root>/.live-instance.json``。"""
    return data_root(root) / LOCK_FILENAME


def production_lock_path() -> Path:
    """线上活锁路径（测试守卫读它，不受 WXBOT_DATA_ROOT 影响）。"""
    return production_data_root() / LOCK_FILENAME


def _resolved_same(a: Path, b: Path) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:                                              # pragma: no cover
        return os.path.abspath(str(a)) == os.path.abspath(str(b))


# ============================================================
# 探测
# ============================================================
def port_in_use(port: int, host: str = "127.0.0.1", timeout: float = 0.35) -> bool:
    """端口是否有人监听（只做 TCP connect，不发送请求、不影响对方）。"""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def pid_alive(pid) -> bool:
    """进程是否还活着。

    Windows：tasklist CSV **按字节**匹配 PID（不解码 —— 中文提示在 GBK/UTF-8 下会炸，
    这是 app/bot.py 单实例锁踩过的坑）。探测本身失败时**按占用处理**（fail-closed），
    宁可让用户删锁，也不放第二个实例进来。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            out = subprocess.run(
                ["tasklist", "/FI", "PID eq %d" % pid, "/NH", "/FO", "CSV"],
                capture_output=True, timeout=8,
            ).stdout
        except Exception:                                        # noqa: BLE001 - 探测失败
            return True
        return (b'"%d"' % pid) in out
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _lock_pid(lock) -> int:
    if not isinstance(lock, dict):
        return 0
    try:
        return int(lock.get("launcher_pid") or lock.get("pid") or 0)
    except (TypeError, ValueError):
        return 0


def lock_is_live(lock) -> bool:
    """活锁里的 launcher pid 是否还活着。"""
    return _lock_pid(lock) > 0 and pid_alive(_lock_pid(lock))


def lock_ports(lock) -> set:
    """活锁声明的端口集合（外部 + 内部）。"""
    ports = set()
    if isinstance(lock, dict):
        for key in ("external_port", "internal_port"):
            try:
                value = int(lock.get(key) or 0)
            except (TypeError, ValueError):
                value = 0
            if value > 0:
                ports.add(value)
    return ports


def read_lock(path=None) -> Optional[dict]:
    """读活锁；不存在 / 坏 JSON / 顶层不是对象 -> None（当作死锁处理）。"""
    path = Path(path) if path is not None else live_lock_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, NotADirectoryError):
        return None
    except Exception:                                            # noqa: BLE001 - 坏文件
        return None
    return data if isinstance(data, dict) else None


def write_lock(launcher_pid: int, external_port=None, internal_port=None,
               account: str = "", root=None) -> dict:
    """原子写活锁（同目录临时文件 + os.replace），返回写入的 payload。"""
    path = live_lock_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    payload = {
        "schema": SCHEMA,
        "launcher_pid": int(launcher_pid),
        "external_port": int(external_port) if external_port else None,
        "internal_port": int(internal_port) if internal_port else None,
        "account": str(account or ""),
        "started_at": int(now),
        "started_at_iso": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
        "root": str(V2_ROOT),
    }
    fd, tmp_name = tempfile.mkstemp(prefix=".live-instance.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass
    return payload


def clear_lock(expected_pid=None, root=None) -> bool:
    """删除活锁。给 expected_pid 时只在锁属于该 pid 时删（防止误删别人的锁）。"""
    path = live_lock_path(root)
    lock = read_lock(path)
    if lock is None:
        return False
    if expected_pid is not None and _lock_pid(lock) != int(expected_pid):
        return False
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


# ============================================================
# 线上实例状态 / 启动闸
# ============================================================
def own_lock_state() -> dict:
    """当前 data root 的活锁状态。"""
    path = live_lock_path()
    lock = read_lock(path)
    return {"path": path, "lock": lock, "alive": lock_is_live(lock) if lock else False}


def production_state() -> dict:
    """线上实例状态：线上活锁 + 8789/8799 端口监听（锁缺失时的兜底判据）。"""
    path = production_lock_path()
    lock = read_lock(path)
    ports = {port: port_in_use(port) for port in (18789, 18799)}
    lock_alive = lock_is_live(lock) if lock else False
    running = bool(lock_alive or any(ports.values()))
    if lock_alive:
        source = "lock"
    elif any(ports.values()):
        source = "port"
    else:
        source = "none"
    return {
        "running": running,
        "source": source,
        "lock": lock,
        "lock_alive": bool(lock_alive),
        "lock_path": str(path),
        "ports": ports,
        "test_mode": is_test_mode(),
        "production_data_root": str(production_data_root()),
    }


def check_start_allowed(lock_path=None) -> tuple:
    """launcher 启动闸：返回 ``(ok, lines)``。

    ok=False 表示已有活实例（pid 活着）—— 调用方必须拒绝启动并打印 lines。
    ok=True 且 lines 非空表示发现死锁，调用方应覆盖（write_lock 会原子覆盖）。
    """
    path = Path(lock_path) if lock_path is not None else live_lock_path()
    lock = read_lock(path)
    if lock is None:
        return True, []
    pid = _lock_pid(lock)
    if pid and pid != os.getpid() and lock_is_live(lock):
        ports = sorted(lock_ports(lock))
        port_text = "/".join(str(p) for p in ports) if ports else "未知"
        account = str(lock.get("account") or "").strip() or "-"
        started = str(lock.get("started_at_iso") or lock.get("started_at") or "-")
        return False, [
            "⛔ 已有实例在跑（launcher pid=%d，端口 %s，账号 %s，启动于 %s）" % (
                pid, port_text, account, started),
            "   拒绝启动第二个启动器：两个实例会抢端口 / 争同一个微信账号。",
            "   要换实例：先停掉已有 launcher（页面「停止」或关闭它的窗口）。",
            "   确认那个进程其实已经不在了，再删除锁文件：%s" % path,
        ]
    return True, [
        "[!] 发现死锁（launcher pid=%s 已不存在）：本次启动将覆盖 %s" % (pid or "?", path),
    ]


def assert_test_mode_ports(ports: Iterable, role: str = "") -> None:
    """WXBOT_TEST=1 时拒绝绑定线上端口（硬性断言，防止测试误绑）。"""
    if not is_test_mode():
        return
    bad = []
    for raw in ports:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value in PRODUCTION_PORTS:
            bad.append(value)
    if bad:
        raise TestModeViolation(
            "WXBOT_TEST=1 拒绝绑定线上端口 %s（%s）。测试必须用随机空闲端口："
            "8789=线上 launcher 页面入口，8799=线上 bot 内部端口。"
            "" % ("/".join(str(p) for p in sorted(set(bad))), role or "app")
        )


def assert_test_data_root(role: str = "") -> None:
    """WXBOT_TEST=1 时拒绝把线上 ``data/`` 当测试数据目录。"""
    if not is_test_mode():
        return
    current = data_root()
    if _resolved_same(current, production_data_root()):
        raise TestModeViolation(
            "WXBOT_TEST=1 但数据目录仍是线上目录 %s（%s）。测试必须把 "
            "BOT_DATA_DIR / WXBOT_DATA_ROOT 指到独立临时目录。"
            % (current, role or "app")
        )


def live_locks_in_scope() -> list:
    """与当前进程相关的活锁：线上锁 + 当前 data root 锁（去重，只返回存在的）。"""
    seen = []
    paths = [production_lock_path(), live_lock_path()]
    unique = []
    for path in paths:
        if not any(_resolved_same(path, item) for item in unique):
            unique.append(path)
    for path in unique:
        lock = read_lock(path)
        if lock is not None:
            seen.append({"path": str(path), "lock": lock, "alive": lock_is_live(lock)})
    return seen


def live_guard(ports: Iterable = (), *, require_test_mode: bool = False) -> dict:
    """测试用守卫：**断言测试端口不碰线上**，并返回线上状态。

    · ``ports`` 里的端口无论如何都不能是 8789/8799；
    · 线上实例在跑时，也不能和活锁声明的端口重叠；
    · ``require_test_mode=True`` 时要求 WXBOT_TEST=1（子代理跑测试的硬规范）。
    """
    if require_test_mode and not is_test_mode():
        raise TestModeViolation(
            "测试必须设置 WXBOT_TEST=1（推荐直接跑 run_all_tests.py；"
            "手工跑单套：set WXBOT_TEST=1 并设置 BOT_DATA_DIR 指向临时目录）"
        )
    state = production_state()
    wanted = []
    for raw in ports:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value <= 0:
            continue
        if value in PRODUCTION_PORTS:
            raise LiveInstanceError(
                "测试试图使用线上端口 %d（线上实例状态：%s）。"
                "请用 tests_support.free_port() / spawn_test_bot() 拿随机端口。"
                % (value, "运行中" if state["running"] else "未运行")
            )
        wanted.append(value)
    if state["running"]:
        live_ports = set(PRODUCTION_PORTS)
        if state.get("lock"):
            live_ports |= lock_ports(state["lock"])
        overlap = sorted(set(wanted) & live_ports)
        if overlap:
            raise LiveInstanceError(
                "测试端口 %s 与线上实例端口重叠（线上状态：%s，pid=%s）"
                % ("/".join(str(p) for p in overlap),
                   state.get("source"), _lock_pid(state.get("lock")))
            )
    return state


__all__ = [
    "V2_ROOT", "PRODUCTION_PORTS", "LOCK_FILENAME", "TEST_ENV", "LAUNCHED_BY_ENV",
    "TestModeViolation", "LiveInstanceError",
    "is_test_mode", "production_data_root", "data_root", "live_lock_path",
    "production_lock_path", "port_in_use", "pid_alive", "lock_is_live", "lock_ports",
    "read_lock", "write_lock", "clear_lock", "own_lock_state", "production_state",
    "check_start_allowed", "assert_test_mode_ports", "assert_test_data_root",
    "live_locks_in_scope", "live_guard",
]
