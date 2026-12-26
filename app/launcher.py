# -*- coding: utf-8 -*-

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

if __package__ in (None, ""):                                  # python app/launcher.py 也能跑
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

log = logging.getLogger("bot.launcher")

#: 线上实例活锁 / 测试模式端口守卫（不 import 业务代码，避免循环依赖）
from app import live_instance as _live                    # noqa: E402

#: v2 项目根（本文件在 app/ 下）
V2_ROOT = Path(__file__).resolve().parents[1]
#: 父/子日志目录
DEFAULT_LOG_DIR = V2_ROOT / "logs"
#: 子进程入口（模块名，必须能用 python -m 跑）
DEFAULT_CHILD_MODULE = "app.bot"
#: 管理台默认端口（与 admin/webapp.py 的 DEFAULT_PORT 一致；config.yaml 的 web.port 优先）
DEFAULT_PORT = 8787
#: 启动器对外端口（页面入口；BOT_PORT 可覆盖）—— 启动器常驻，bot 不再占它
DEFAULT_LAUNCHER_PORT = 18789

DEFAULT_INTERNAL_PORT = 18799
#: 退出码：已有活实例（拒绝第二次启动）/ 测试模式试图绑定线上端口
EXIT_LIVE_CONFLICT = 4
EXIT_TEST_MODE = 5

IS_WINDOWS = os.name == "nt"
_LOG_FORMAT = "%(asctime)s %(levelname)-7s %(message)s"
_LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"


# ============================================================
# 路径 / 环境小工具
# ============================================================
def default_marker_path() -> Path:
    """重启标记路径：优先用 app.runtime 的常量，取不到就按约定拼（不 import bot）。"""
    try:
        from app.runtime import DEFAULT_RESTART_MARKER
        return Path(DEFAULT_RESTART_MARKER)
    except Exception:                                          # noqa: BLE001
        return V2_ROOT / "data" / ".restart-requested.json"


def _legacy_config_path() -> Path:
    try:
        from legacy_paths import CONFIG_PATH
        return Path(CONFIG_PATH)
    except Exception:                                          # noqa: BLE001
        return V2_ROOT.parent / "wechat-ai-bot" / "config.yaml"


def read_web_port(config_path=None, default: int = DEFAULT_PORT) -> int:
    """读旧项目 config.yaml 的 web.port（只读，不改）。读不到就回默认 8787。"""
    path = Path(config_path) if config_path else _legacy_config_path()
    try:
        import yaml
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        web = data.get("web") or {}
        return int(web.get("port", default) or default)
    except Exception:                                          # noqa: BLE001
        return int(default)


def _env_port(name: str, default: int) -> int:
    """读环境变量里的端口；没设 / 非法就回默认（只打一次警告）。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return int(default)
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if not 0 < value < 65536:
        log.warning("%s=%r 不是合法端口，忽略（用默认 %d）", name, raw, default)
        return int(default)
    return value


def read_launcher_port(default: int = DEFAULT_LAUNCHER_PORT) -> int:
    """启动器**对外**端口：BOT_PORT（兼容旧启动脚本）> 默认 8789。"""
    return _env_port("BOT_PORT", default)


def read_internal_port(default: int = DEFAULT_INTERNAL_PORT) -> int:

    return _env_port("BOT_INTERNAL_PORT", default)


def port_in_use(port: int, host: str = "127.0.0.1", timeout: float = 0.6) -> bool:
    """端口是否有人监听（和 app/preflight.py 同样的探测口径，不装 netstat 依赖）。"""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _port_owner_pid(port: int, host: str = "127.0.0.1") -> Optional[int]:

    try:
        if os.name == "nt":
            out = subprocess.run(["netstat", "-ano", "-p", "tcp"], capture_output=True,
                                 text=True, encoding="utf-8", errors="replace",
                                 timeout=5).stdout
            for line in out.splitlines():
                if "LISTENING" not in line.upper():
                    continue
                parts = line.split()
                if len(parts) >= 5 and parts[1].rsplit(":", 1)[-1] == str(int(port)):
                    try:
                        return int(parts[-1])
                    except ValueError:
                        return None
            return None
        out = subprocess.run(["ss", "-ltnp"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=5).stdout
        for line in out.splitlines():
            if (":%d " % int(port)) not in line and (":%d\t" % int(port)) not in line:
                continue
            m = re.search(r"pid=(\d+)", line)
            if m:
                return int(m.group(1))
        return None
    except Exception:                                          # noqa: BLE001
        return None


def read_registry_selected(registry_path=None) -> tuple:

    path = Path(registry_path) if registry_path else _live.data_root() / "accounts.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", []
    if not isinstance(data, dict):
        return "", []
    accounts = data.get("accounts") or {}
    ids = sorted(accounts.keys()) if isinstance(accounts, dict) else []
    return str(data.get("selected") or ""), ids


# ============================================================
# 重启标记：只在"内容指纹变化"时触发
# ============================================================
class RestartMarker:
    """轮询 data/.restart-requested.json，返回"比上次新"的标记 payload。

    为什么用**内容指纹**（mtime_ns + 长度 + sha256 前缀）而不是只比 mtime：
      · 标记是 runtime.write_restart_marker 原子替换写的，mtime 精度在 NTFS 够用，
        但如果同一秒内连续切两次号，只看 mtime 可能漏掉第二次；
      · 内容里带 requested_at / generation / account，两次写必然不同 -> 指纹不同；
      · 指纹相同 = 同一份请求，重复轮询不会重复重启（防重启风暴）。

    旧标记在启动时由 prime() 记为"已消费"：新子进程本来就带 BOT_USE_SELECTED
    启动，已经按 selected 选号，没必要刚拉起就再杀一次。
    """

    def __init__(self, path=None, logger: Optional[logging.Logger] = None):
        self.path = Path(path) if path else default_marker_path()
        self.log = logger or log
        self._last_fingerprint = None
        self._last_error = ""
        self._last_error_at = 0.0

    def fingerprint(self) -> tuple:
        """返回 ((mtime_ns, size, sha256[:32]), payload|None)；文件不存在返回 (None, None)。"""
        try:
            st = self.path.stat()
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return None, None
        except OSError as exc:                                 # 被占用/权限：本轮忽略，60 秒内不刷屏
            now = time.time()
            if str(exc) != self._last_error or now - self._last_error_at > 60:
                self.log.warning("读重启标记失败（%s），本轮忽略：%s", self.path, exc)
                self._last_error, self._last_error_at = str(exc), now
            return None, None
        digest = hashlib.sha256(raw).hexdigest()[:32]
        payload: Optional[dict] = None
        try:
            data = json.loads(raw.decode("utf-8"))
            payload = data if isinstance(data, dict) else None
        except (UnicodeDecodeError, ValueError):
            payload = None                                     # 坏 JSON 不致命：照样按"有标记"重启
        return (st.st_mtime_ns, len(raw), digest), payload

    def prime(self) -> Optional[dict]:
        """启动时把已存在的标记记为"已消费"，返回其 payload（供日志说明）。"""
        fingerprint, payload = self.fingerprint()
        self._last_fingerprint = fingerprint
        return payload

    @property
    def last_fingerprint(self):
        """最近一次见到的标记指纹（None=没见过）；prime 后据此判断"启动前是否有标记"。"""
        return self._last_fingerprint

    def poll(self) -> Optional[dict]:
        """有新标记返回 payload（dict，可能是 {}），没有返回 None。"""
        fingerprint, payload = self.fingerprint()
        if fingerprint is None:
            return None
        if self._last_fingerprint is not None and fingerprint == self._last_fingerprint:
            return None
        self._last_fingerprint = fingerprint
        return payload if payload is not None else {}

    def consume(self) -> bool:
        """删除标记。删除前再看一眼指纹：期间又被写新请求的话留给下一轮，别误删。"""
        fingerprint, _ = self.fingerprint()
        if (fingerprint is not None and self._last_fingerprint is not None
                and fingerprint != self._last_fingerprint):
            self.log.info("重启标记在消费前又更新了，保留给下一轮")
            return False
        try:
            self.path.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError as exc:
            self.log.warning("删除重启标记失败（%s）：%s（指纹已记录，不会重复触发）",
                             self.path, exc)
            return False


# ============================================================
# 自检（--check / --supervise 启动前都会跑）
# ============================================================
def self_check(*, root=None, marker_path=None, log_dir=None, port=None,
               config_path=None, python=None, internal_port=None) -> tuple:
    """只读自检：入口/端口/注册表/标记/日志目录。返回 (ok, [行...])。"""
    root = Path(root) if root else V2_ROOT
    marker = Path(marker_path) if marker_path else default_marker_path()
    log_dir = Path(log_dir) if log_dir else DEFAULT_LOG_DIR
    py = str(python or sys.executable)

    lines: list = []
    ok = True

    lines.append("[自检] 项目根：%s" % root)
    lines.append("[自检] Python：%s（%s）" % (sys.version.split()[0], py))
    if not (root / "app" / "bot.py").is_file():
        ok = False
        lines.append("[自检] [X] 找不到 app/bot.py —— 请从 v2 根目录运行")
    else:
        lines.append("[自检] [OK] 入口存在：app/bot.py（子进程 python -m %s）"
                     % DEFAULT_CHILD_MODULE)

    if port is None:
        port = read_web_port(config_path)
    if port:
        if port_in_use(port):
            ok = False
            lines.append("[自检] [X] 管理台端口 %d 已被占用 —— 先关掉旧的机器人/启动器"
                         "（netstat -ano | findstr :%d）" % (port, port))
        else:
            lines.append("[自检] [OK] 管理台端口 %d 空闲" % port)

    if internal_port:
        if port_in_use(int(internal_port)):
            ok = False
            lines.append("[自检] [X] bot 内部端口 %d 已被占用 —— 可能已有一个 bot 在跑；"
                         "先停掉旧进程（netstat -ano | findstr :%d）"
                         % (int(internal_port), int(internal_port)))
        else:
            lines.append("[自检] [OK] bot 内部端口 %d 空闲（页面由启动器 %s 反代）"
                         % (int(internal_port), port or "对外端口"))

    selected, ids = read_registry_selected(root / "data" / "accounts.json")
    if selected:
        suffix = ("（可选：%s）" % ", ".join(ids)) if ids else ""
        lines.append("[自检] [OK] accounts.json selected=%s%s" % (selected, suffix))
    else:
        lines.append("[自检] [!] accounts.json 没有 selected —— 子进程将按公共配置启动")

    if marker.exists():
        lines.append("[自检] [!] 发现遗留重启标记 %s —— 守护启动时会消费（按 selected 选号）"
                     % marker)
    else:
        lines.append("[自检] [OK] 没有待处理的重启标记：%s" % marker)

    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        lines.append("[自检] [OK] 日志目录：%s" % log_dir)
    except OSError as exc:
        ok = False
        lines.append("[自检] [X] 日志目录不可用：%s（%s）" % (log_dir, exc))

    lines.append("")
    lines.append("[提示] 只自检：python -m app.launcher --check")
    lines.append("[提示] 守护启动：python -m app.launcher --supervise"
                 "（也可以运行 python start.py）")
    lines.append("[提示] 守护模式下启动器常驻并监听页面端口；bot 退出后页面仍可打开，"
                 "可点「启动机器人」重新拉起")
    lines.append("[提示] 不加 --supervise 时本模块只自检，不拉起任何进程（既有启动方式不变）")
    return ok, lines


# ============================================================
# 启动器
# ============================================================
class Launcher:
    """子进程守护：拉起 / 轮询标记 / 退避重启 / 停止清理。

    所有进程操作都在 run() 所在线程里做；request_stop() 只置事件，
    因此信号处理（主线程）和测试（工作线程）都能安全调用。
    """

    def __init__(self, *, python=None, child_argv=None, root=None, env=None,
                 marker_path=None, log_dir=None, poll_interval: float = 1.0,
                 stop_timeout: float = 10.0, backoff_base: float = 2.0,
                 backoff_max: float = 60.0, max_restarts: int = 5,
                 stable_after: float = 120.0, max_rapid_restarts: int = 5,
                 use_selected: bool = True, console_log: bool = False,
                 logger: Optional[logging.Logger] = None,
                 external_port: Optional[int] = None,
                 internal_port: Optional[int] = None,
                 http_autostart: bool = True,
                 http_host: str = "127.0.0.1",
                 open_browser: bool = False):
        self.python = str(python or sys.executable)
        self.root = Path(root) if root else V2_ROOT
        self.child_args = list(child_argv) if child_argv else None
        self.env = dict(env) if env is not None else None
        self.marker = RestartMarker(marker_path or default_marker_path(), logger=logger)
        self.log_dir = Path(log_dir) if log_dir else DEFAULT_LOG_DIR
        self.poll_interval = max(0.02, float(poll_interval))
        self.stop_timeout = max(0.5, float(stop_timeout))
        self.backoff_base = max(0.0, float(backoff_base))
        self.backoff_max = max(self.backoff_base, float(backoff_max))
        self.max_restarts = max(0, int(max_restarts))
        self.stable_after = max(0.0, float(stable_after))
        self.max_rapid_restarts = max(0, int(max_rapid_restarts))
        self.use_selected = bool(use_selected)
        self.console_log = bool(console_log)
        self.log = logger or log

        # 页面入口 / 内部端口：external_port=None 时不起 HTTP（单元测试的老用法）
        self.external_port = int(external_port) if external_port else None
        # 2026-10-19：不传时**读环境变量**（BOT_INTERNAL_PORT）再回默认 ——
        # run_all_tests 会给每套测试注入随机端口；以前写死 DEFAULT=8799，
        # 测试里会误把线上 bot 的内部端口当成「自己的子进程」发停止请求。
        _ip = read_internal_port() if internal_port is None else int(internal_port or DEFAULT_INTERNAL_PORT)
        self.internal_port = max(1, _ip)
        self.http_autostart = bool(http_autostart)
        self.http_host = str(http_host or "127.0.0.1")
        self.open_browser = bool(open_browser)

        self._stop_event = threading.Event()
        self._child: Optional[subprocess.Popen] = None
        self._child_started_at = 0.0
        self._out_fh = None
        self._err_fh = None
        self._crash_count = 0
        self._rapid_restarts = 0
        self._starts = 0
        self._prev_handlers: dict = {}
        self._logging_ready = False
        self.exit_code: Optional[int] = None

        # 常驻状态机 / 控制面命令（HTTP 线程与守护线程之间只走这两个原语）
        self._state_lock = threading.RLock()
        self._cmd_lock = threading.Lock()
        self._wake = threading.Event()
        self._pending_start = False
        self._pending_stop = False
        self._pending_restart = False
        self._state = "idle"
        self._state_since = time.time()
        self._launcher_started_at = time.time()
        self._last_exit_code: Optional[int] = None
        self._last_reason = "not_started"
        self._idle_reason = "not_started"
        self._auto_restart_at = 0.0
        self._control = None
        #: 本进程是否写过活锁（退出时只删自己写的那份，见 _release_live_lock）
        self._live_lock_written = False

    # -------------------------------------------------- 配置
    def build_env(self) -> dict:
        """子进程环境：继承父进程，默认补 BOT_USE_SELECTED=1（已有值不覆盖）。"""
        env = dict(os.environ) if self.env is None else dict(self.env)
        if self.use_selected:
            env.setdefault("BOT_USE_SELECTED", "1")
        env.setdefault("PYTHONUNBUFFERED", "1")     # 子进程输出及时落到 bot.stdout.log
        env.setdefault("PYTHONIOENCODING", "utf-8")
        # 启动器拥有对外端口：子进程只绑内部端口（config_loader 优先读 BOT_INTERNAL_PORT）；
        # BOT_PORT 留在父进程给启动器用，别让子进程再抢 8789。
        env["BOT_INTERNAL_PORT"] = str(self.internal_port)
        env.pop("BOT_PORT", None)
        # bot 直跑守卫据此判断「我是被线上启动器拉起的子进程」（见 app/live_instance.py）
        env[_live.LAUNCHED_BY_ENV] = "launcher:%d" % os.getpid()
        if self.external_port is not None:
            # 页面由启动器打开一次；bot 每次重启别再弹新标签页
            env["BOT_OPEN_BROWSER"] = "0"
        return env

    def build_child_argv(self) -> list:
        if self.child_args:
            return list(self.child_args)
        return [self.python, "-m", DEFAULT_CHILD_MODULE]

    def _creationflags(self) -> int:
        """Windows：给子进程独立进程组，控制台 Ctrl+C 只到启动器 -> 由启动器统一收尾。"""
        if IS_WINDOWS:
            return int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        return 0

    # -------------------------------------------------- 日志
    def _configure_logging(self) -> None:
        if self._logging_ready:
            return
        logger = self.log
        logger.setLevel(logging.INFO)
        logger.propagate = False
        for handler in list(logger.handlers):
            if getattr(handler, "_wxbot_launcher", False):
                logger.removeHandler(handler)
                try:
                    handler.close()
                except Exception:                              # noqa: BLE001
                    pass
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            file_handler = logging.FileHandler(self.log_dir / "launcher.log", encoding="utf-8")
            file_handler.setFormatter(logging.Formatter(_LOG_FORMAT, _LOG_DATEFMT))
            file_handler._wxbot_launcher = True                # type: ignore[attr-defined]
            logger.addHandler(file_handler)
        except OSError as exc:
            print("[launcher] 创建日志文件失败：%s（只打控制台）" % exc, file=sys.stderr)
        if self.console_log:
            stream_handler = logging.StreamHandler(stream=sys.stderr)
            stream_handler.setFormatter(logging.Formatter(_LOG_FORMAT, _LOG_DATEFMT))
            stream_handler._wxbot_launcher = True              # type: ignore[attr-defined]
            logger.addHandler(stream_handler)
        self._logging_ready = True

    def _teardown_logging(self) -> None:
        """退出时摘掉自己加的 handler（否则 Windows 上日志文件一直占着，测试临时目录删不掉）。"""
        for handler in list(self.log.handlers):
            if getattr(handler, "_wxbot_launcher", False):
                self.log.removeHandler(handler)
                try:
                    handler.close()
                except Exception:                              # noqa: BLE001
                    pass
        self._logging_ready = False

    # -------------------------------------------------- 信号
    def request_stop(self, reason: str = "request") -> None:
        """请求启动器停止（信号处理 / 测试 / 外部调用都用这个）。只置事件，不碰进程。"""
        if not self._stop_event.is_set():
            self.log.info("收到停止请求（%s）：准备停子进程并退出", reason)
        with self._state_lock:
            if self._state != "exiting":
                self._state = "exiting"
                self._state_since = time.time()
        self._stop_event.set()
        self._wake.set()

    # -------------------------------------------------- 控制面（HTTP / 测试）
    def _set_state(self, state: str, reason: str = "") -> None:
        """写运行状态（只做展示与控制判断；进程操作仍只在守护线程里做）。"""
        with self._state_lock:
            if state != self._state:
                self.log.debug("启动器状态：%s -> %s（%s）", self._state, state, reason or "-")
            self._state = state
            self._state_since = time.time()
            if reason:
                self._last_reason = reason
            if state in ("idle", "gave_up"):
                self._idle_reason = reason or state

    def _child_alive(self) -> bool:
        child = self._child
        if child is None:
            return False
        try:
            return child.poll() is None
        except Exception:                                      # noqa: BLE001
            return False

    def request_start(self, reason: str = "request") -> dict:
        """页面「启动机器人」：幂等（已在跑就返回 already_running）。"""
        if self._child_alive():
            return {"already_running": True, "state": self._state,
                    "pid": self._child.pid if self._child else None}
        with self._cmd_lock:
            self._pending_start = True
            self._pending_stop = False
            self._pending_restart = False
            self._auto_restart_at = 0.0
            self._crash_count = 0          # 人工启动 = 用户介入，重置崩溃防抖
            self._wake.set()
        self.log.info("收到启动请求（%s）：拉起子进程（若在退避则立即重试）", reason)
        return {"already_running": False, "state": "starting"}

    def request_stop_bot(self, reason: str = "request") -> dict:
        """页面「停止机器人」：只停子进程，启动器继续常驻。"""
        was_running = self._child_alive()
        with self._cmd_lock:
            self._pending_stop = True
            self._pending_start = False
            self._pending_restart = False
            self._auto_restart_at = 0.0
            self._wake.set()
        self.log.info("收到停止机器人请求（%s）：停子进程，启动器保持常驻", reason)
        return {"was_running": was_running,
                "state": "stopping" if was_running else self._state}

    def request_restart_bot(self, reason: str = "request") -> dict:
        """页面「重启后端」：先停再拉（启动器与页面端口全程不退出）。"""
        was_running = self._child_alive()
        with self._cmd_lock:
            self._pending_restart = True
            self._pending_start = False
            self._pending_stop = False
            self._auto_restart_at = 0.0
            self._wake.set()
        self.log.info("收到重启机器人请求（%s）：先停再拉", reason)
        return {"was_running": was_running,
                "state": "restarting" if was_running else "starting"}

    def status_snapshot(self) -> dict:
        """给 /api/launcher/status 的只读快照（不碰进程，不阻塞超过端口探测超时）。"""
        now = time.time()
        child = self._child
        pid = child.pid if child is not None else None
        exit_code = None
        if child is not None:
            try:
                exit_code = child.poll()
            except Exception:                                  # noqa: BLE001
                exit_code = None
        alive = child is not None and exit_code is None
        with self._state_lock:
            state = self._state
            last_reason = self._last_reason
            idle_reason = self._idle_reason
            auto_at = self._auto_restart_at
            child_started = self._child_started_at
            crash_count = self._crash_count
        ready = bool(alive and self.internal_port
                     and port_in_use(self.internal_port, timeout=0.25))
        return {
            "ok": True,
            "state": state,
            "running": alive,
            "pid": pid if alive else None,
            "child_pid": pid,
            "exit_code": self._last_exit_code if self._last_exit_code is not None else exit_code,
            "starts": self._starts,
            "crash_count": crash_count,
            "max_restarts": self.max_restarts,
            "bot_port": self.internal_port,
            "bot_port_ready": ready,
            "external_port": self.external_port,
            "launcher_pid": os.getpid(),
            "launcher_uptime_sec": round(now - self._launcher_started_at, 1),
            "child_uptime_sec": round(now - child_started, 1) if alive and child_started else 0.0,
            "last_reason": last_reason,
            "idle_reason": idle_reason,
            "auto_restart_in_sec": (round(max(0.0, auto_at - now), 1) if auto_at else None),
            "http": self._control is not None,
            "stop_requested": self._stop_event.is_set(),
        }

    def _consume_commands(self) -> tuple:
        """取出页面/测试发来的命令；**在锁内清 wake**，避免丢事件。"""
        with self._cmd_lock:
            self._wake.clear()
            stop_bot = self._pending_stop
            restart = self._pending_restart
            start = self._pending_start
            self._pending_stop = self._pending_restart = self._pending_start = False
        return stop_bot, restart, start

    def _apply_commands(self) -> bool:
        """处理控制面命令。返回 False = 启动器该退出了。"""
        if self._stop_event.is_set():
            return False
        stop_bot, restart, start = self._consume_commands()
        alive = self._child_alive()
        if alive and (stop_bot or restart):
            why = "http-restart" if restart else "http-stop"
            self._set_state("stopping", why)
            code = self._stop_child(why)
            self._last_exit_code = code if code is not None else self._last_exit_code
            alive = False
            if restart:
                start = True
            else:
                self.log.info("机器人已停止（启动器保持常驻，等待页面「启动机器人」命令）")
                self._set_state("idle", "user_stop")
        if (start or restart) and not alive:
            self._spawn_once(manual=True)
        return True

    def _spawn_once(self, manual: bool = False) -> bool:
        """拉起一次子进程；失败时进入退避 / 放弃（但不退出启动器）。"""
        if self._stop_event.is_set():
            return False
        if manual:
            self._crash_count = 0
            self._auto_restart_at = 0.0
        self._set_state("starting", "manual-start" if manual else "auto-start")
        self._idle_reason = ""
        if not self._spawn_child():
            self._after_spawn_failure()
            return False
        self._set_state("running", "spawned")
        return True

    def _wait_for_work(self) -> None:
        """等命令 / 标记轮询 / 退避到点；不自己清事件（由 _consume_commands 在锁内清）。"""
        timeout = self.poll_interval
        if self._child is None and self._auto_restart_at:
            timeout = min(timeout, max(0.05, self._auto_restart_at - time.time()))
        self._wake.wait(max(0.02, timeout))

    def _open_browser_soon(self) -> None:
        """启动器就绪后开一次页面（bot 子进程不再自己开浏览器）。"""
        time.sleep(0.4)
        if self._stop_event.is_set() or self._control is None:
            return
        try:
            import webbrowser
            url = getattr(self._control, "url", "http://127.0.0.1:%d/" % self.external_port)
            webbrowser.open(url)
            self.log.info("已打开管理页面：%s", url)
        except Exception as exc:                               # noqa: BLE001
            self.log.warning("自动开浏览器失败（手动访问页面即可）：%s", exc)

    def _handle_signal(self, signum, frame) -> None:           # noqa: ARG002
        try:
            name = signal.Signals(signum).name
        except Exception:                                      # noqa: BLE001
            name = str(signum)
        self.log.warning("收到信号 %s（Ctrl+C/SIGTERM/SIGBREAK）：优雅停止子进程", name)
        self.request_stop("signal %s" % name)

    def _install_signal_handlers(self) -> dict:
        previous: dict = {}
        if threading.current_thread() is not threading.main_thread():
            self.log.debug("当前不是主线程，跳过信号安装（测试/嵌入场景）")
            return previous
        signals = [signal.SIGINT, signal.SIGTERM]
        if IS_WINDOWS and hasattr(signal, "SIGBREAK"):
            signals.append(signal.SIGBREAK)
        for sig in signals:
            try:
                previous[sig] = signal.signal(sig, self._handle_signal)
            except (OSError, ValueError):                      # 某些环境装不了，不致命
                pass
        return previous

    def _restore_signal_handlers(self) -> None:
        for sig, handler in (self._prev_handlers or {}).items():
            try:
                signal.signal(sig, handler)
            except (OSError, ValueError, TypeError):
                pass
        self._prev_handlers = {}

    # -------------------------------------------------- 子进程
    def _spawn_child(self) -> bool:
        argv = self.build_child_argv()
        env = self.build_env()
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            out_fh = open(self.log_dir / "bot.stdout.log", "ab", buffering=0)
            err_fh = open(self.log_dir / "bot.stderr.log", "ab", buffering=0)
        except OSError as exc:
            self.log.critical("打开子进程日志失败：%s", exc)
            return False
        try:
            child = subprocess.Popen(
                argv,
                cwd=str(self.root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out_fh,
                stderr=err_fh,
                creationflags=self._creationflags(),
            )
        except Exception as exc:                               # noqa: BLE001
            self.log.critical("拉起子进程失败：%s: %s", type(exc).__name__, exc)
            for fh in (out_fh, err_fh):
                try:
                    fh.close()
                except OSError:
                    pass
            return False
        self._child = child
        self._out_fh, self._err_fh = out_fh, err_fh
        self._child_started_at = time.time()
        self._starts += 1
        self.log.info("已拉起子进程 pid=%s（第 %d 次）：%s",
                      child.pid, self._starts, " ".join(argv))
        return True

    def _close_child_files(self) -> None:
        for fh in (self._out_fh, self._err_fh):
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
        self._out_fh = self._err_fh = None

    def _ask_child_graceful_stop(self, timeout: float = 2.0) -> bool:

        child = self._child
        if child is None:
            return False                       # 没有自己拉起的子进程：绝不向任何端口发停止请求
        if not self.internal_port or not port_in_use(self.internal_port, timeout=0.3):
            return False

        owner = _port_owner_pid(self.internal_port)
        if owner is not None and int(getattr(child, "pid", 0) or 0) != owner:
            self.log.warning(
                "内部端口 %d 的监听者(pid=%s)不是本次拉起的子进程(pid=%s) -> **拒绝**发停止请求",
                self.internal_port, owner, getattr(child, "pid", "?"))
            return False
        try:
            import urllib.request
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(
                "http://127.0.0.1:%d/api/control/stop" % self.internal_port,
                data=b"{}", method="POST",
                headers={"Content-Type": "application/json"},
            )
            with opener.open(req, timeout=timeout) as resp:   # noqa: S310 - 固定本机回环
                resp.read()
            self.log.info("已请求 bot 优雅停止（POST /api/control/stop）")
            return True
        except Exception as exc:                               # noqa: BLE001
            self.log.warning("请求 bot 优雅停止失败（%s），改用控制台终止", exc)
            return False

    def _request_child_stop(self, child: subprocess.Popen) -> None:
        """先发控制台 CTRL_BREAK（Windows 子进程独立进程组才能定向），不行再 terminate。

        注意（诚实说明）：Windows 的 CTRL_BREAK 对应 SIGBREAK，Python 默认**不会**把它
        转成 KeyboardInterrupt，所以 bot 的 finally 清理不会执行 —— 这是"控制台级终止"，
        和 terminate 一样属于硬停；本函数的价值是"先给控制台事件、再给 TerminateProcess"。
        """
        if IS_WINDOWS and hasattr(signal, "CTRL_BREAK_EVENT"):
            try:
                child.send_signal(signal.CTRL_BREAK_EVENT)
                self.log.info("已向子进程 pid=%s 发送 CTRL_BREAK（控制台级终止）", child.pid)
                return
            except (OSError, ValueError) as exc:
                self.log.warning("CTRL_BREAK 发送失败（%s），改用 terminate", exc)
        child.terminate()

    def _stop_child(self, reason: str) -> Optional[int]:
        """优雅停子进程：请求退出 -> stop_timeout -> terminate -> 5 秒 -> kill。"""
        child = self._child
        if child is None:
            self._close_child_files()
            return None
        code = child.poll()
        if code is not None:
            self.log.info("子进程 pid=%s 已自行退出（退出码 %s，原因：%s）",
                          child.pid, code, reason)
            self._child = None
            self._close_child_files()
            return code
        self.log.info("停止子进程 pid=%s（%s）", child.pid, reason)
        # 先优雅：让 bot 走自己的 /api/control/stop（正常退出码 0、finally 清理），
        # 等 stop_timeout；没退再走 CTRL_BREAK / terminate / kill。
        if self._ask_child_graceful_stop():
            try:
                code = child.wait(timeout=self.stop_timeout)
                self.log.info("子进程 pid=%s 已优雅退出（退出码 %s）", child.pid, code)
                self._child = None
                self._close_child_files()
                return code
            except subprocess.TimeoutExpired:
                self.log.warning("bot %.1f 秒内没有优雅退出，改用控制台终止", self.stop_timeout)
        try:
            self._request_child_stop(child)
            code = child.wait(timeout=self.stop_timeout)
            self.log.info("子进程 pid=%s 已退出（退出码 %s）", child.pid, code)
        except subprocess.TimeoutExpired:
            self.log.warning("子进程 %.1f 秒内未退出，terminate", self.stop_timeout)
            try:
                child.terminate()
                code = child.wait(timeout=5.0)
                self.log.info("terminate 后子进程 pid=%s 已退出（退出码 %s）", child.pid, code)
            except subprocess.TimeoutExpired:
                self.log.warning("terminate 无效，kill")
                try:
                    child.kill()
                    code = child.wait(timeout=5.0)
                    self.log.info("kill 后子进程 pid=%s 已退出（退出码 %s）", child.pid, code)
                except (subprocess.TimeoutExpired, OSError) as exc:
                    self.log.critical("kill 后仍未确认子进程退出：%s", exc)
                    code = None
            except OSError as exc:
                self.log.warning("terminate 失败：%s", exc)
                code = child.poll()
        except OSError as exc:
            self.log.warning("请求子进程停止失败：%s", exc)
            code = child.poll()
        self._child = None
        self._close_child_files()
        return code

    # -------------------------------------------------- 重启 / 退出处理
    def _backoff_delay(self, attempt: int) -> float:
        if self.backoff_base <= 0:
            return 0.0
        delay = self.backoff_base * (2 ** max(0, int(attempt) - 1))
        return min(delay, self.backoff_max)

    def _handle_marker_restart(self, payload: dict) -> Optional[int]:
        """消费重启标记：停子进程 -> 删标记 -> 让主循环重新拉起。

        返回 None=继续（主循环会立即 _spawn_once）；返回 1=重启风暴，**放弃自动重启但
        启动器仍常驻**（用户可在页面手动启动/重启）。
        """
        lifetime = (time.time() - self._child_started_at) if self._child else 0.0
        self.log.info("收到重启请求：account=%r generation=%r reason=%r requested_at=%r pid=%r",
                      payload.get("account"), payload.get("generation"),
                      payload.get("reason"), payload.get("requested_at"), payload.get("pid"))
        self._set_state("stopping", "restart-requested")
        self._stop_child("restart-requested")
        if not self.marker.consume():
            self.log.warning("重启标记清理失败：下一次轮询可能再次触发（指纹已记录，不会重试同一份）")
        if lifetime < self.stable_after:
            self._rapid_restarts += 1
        else:
            self._rapid_restarts = 0
        if self._rapid_restarts > self.max_rapid_restarts:
            self.log.critical(
                "连续 %d 次「启动后 %.0f 秒内又要求重启」，判定为重启风暴；"
                "启动器保持常驻但放弃自动重启（可在页面手动重试）",
                self._rapid_restarts, self.stable_after)
            self._set_state("gave_up", "restart_storm")
            return 1
        self._crash_count = 0                                  # 主动软重启不算崩溃
        self.log.info("软重启：按 BOT_USE_SELECTED 重新拉起子进程（新进程会加载 selected 账号）")
        return None

    def _handle_child_exit(self, code: int) -> Optional[int]:
        """子进程退出分类：0=正常退出（idle）；非 0=退避重启，超上限 gave_up。

        ⚠️ 三种情况启动器都**不退出**：用户显式 stop / 正常退出 / 崩溃放弃 —— 页面
           永远能再点「启动机器人」。返回 1 只表示「放弃自动重启」，不是进程退出。
        """
        lifetime = (time.time() - self._child_started_at) if self._child_started_at else 0.0
        self.log.info("子进程退出（退出码 %s，存活 %.1f 秒）", code, lifetime)
        self._child = None
        self._close_child_files()
        self._last_exit_code = int(code)
        if self._stop_event.is_set():
            self._set_state("exiting", "child-exit")
            return 0
        if code == 0:
            self.log.info("子进程正常退出（退出码 0）—— 启动器保持常驻，"
                          "等待页面「启动机器人」/「重启后端」命令")
            self._auto_restart_at = 0.0
            self._set_state("idle", "normal_exit")
            return None
        if lifetime >= self.stable_after:
            self._crash_count = 0
        self._crash_count += 1
        if self._crash_count > self.max_restarts:
            self.log.critical(
                "子进程连续异常退出 %d 次（上限 %d），启动器放弃自动重启；"
                "保持常驻，可在页面点「启动机器人」重试；请看 logs/bot.stderr.log",
                self._crash_count, self.max_restarts)
            self._auto_restart_at = 0.0
            self._set_state("gave_up", "crashed")
            return 1
        delay = self._backoff_delay(self._crash_count)
        self.log.warning("子进程异常退出（退出码 %s），第 %d/%d 次；%.1f 秒后重启",
                         code, self._crash_count, self.max_restarts, delay)
        self._auto_restart_at = time.time() + delay
        self._set_state("backoff", "crashed")
        return None

    def _after_spawn_failure(self) -> Optional[int]:
        """拉不起子进程：退避重试；超上限 gave_up（启动器仍常驻，可手动重试）。"""
        self._crash_count += 1
        if self._crash_count > self.max_restarts:
            self.log.critical("连续 %d 次拉不起子进程（上限 %d），启动器放弃自动重启；"
                              "保持常驻，可在页面点「启动机器人」重试",
                              self._crash_count, self.max_restarts)
            self._auto_restart_at = 0.0
            self._set_state("gave_up", "spawn_failed")
            return 1
        delay = self._backoff_delay(self._crash_count)
        self.log.warning("拉起子进程失败，第 %d/%d 次；%.1f 秒后重试",
                         self._crash_count, self.max_restarts, delay)
        self._auto_restart_at = time.time() + delay
        self._set_state("backoff", "spawn_failed")
        return None

    # -------------------------------------------------- 主循环
    def _log_startup(self) -> None:
        env_selected = self.build_env().get("BOT_USE_SELECTED", "")
        self.log.info("=" * 64)
        self.log.info("启动器 pid=%s python=%s cwd=%s", os.getpid(), self.python, self.root)
        self.log.info("  子进程命令：%s", " ".join(self.build_child_argv()))
        self.log.info("  重启标记：%s（轮询 %.2f 秒）", self.marker.path, self.poll_interval)
        self.log.info("  日志：%s", self.log_dir)
        if self.external_port:
            self.log.info("  页面入口：http://%s:%d/（启动器常驻；/api/launcher/* 自己处理，"
                          "其余请求反代到 127.0.0.1:%d）",
                          self.http_host, self.external_port, self.internal_port)
            self.log.info("  自动拉起：%s；自动开浏览器：%s",
                          "是" if self.http_autostart else "否（等页面命令）",
                          "是" if self.open_browser else "否")
        self.log.info("  env BOT_USE_SELECTED=%r（显式 BOT_ACCOUNT 优先）；"
                      "停止超时 %.1f 秒；退避 %.1f~%.1f 秒；最多连续重启 %d 次",
                      env_selected, self.stop_timeout, self.backoff_base,
                      self.backoff_max, self.max_restarts)
        self.log.info("=" * 64)

    def _start_control_server(self) -> None:
        """起页面控制台（后台线程）；失败只记日志，机器人仍可运行。"""
        if not self.external_port:
            return
        try:
            from app import launcher_http
        except Exception as exc:                               # noqa: BLE001
            self.log.critical("加载 launcher_http 失败（页面不可用，机器人仍可运行）：%s: %s",
                              type(exc).__name__, exc)
            return
        try:
            control = launcher_http.ControlServer(
                self,
                web_dir=self.root / "admin" / "web",
                external_port=self.external_port,
                internal_port=self.internal_port,
                host=self.http_host,
                logger=self.log,
            )
            if control.start():
                self._control = control
                if self.open_browser:
                    threading.Thread(target=self._open_browser_soon,
                                     name="launcher-browser", daemon=True).start()
            else:
                self.log.critical("页面控制台启动失败（机器人仍可运行；检查端口 %d 是否被占用）",
                                  self.external_port)
        except Exception as exc:                               # noqa: BLE001
            self.log.critical("页面控制台异常（机器人仍可运行）：%s: %s",
                              type(exc).__name__, exc)

    # -------------------------------------------------- 活锁 / 测试模式
    def _selected_account(self) -> str:
        """活锁里记录当前账号（只读 accounts.json，不 import 业务代码）。"""
        selected, _ids = read_registry_selected(_live.data_root() / "accounts.json")
        return selected or (os.environ.get("BOT_ACCOUNT") or "").strip()

    def _live_guard(self) -> int:

        if not self.external_port:
            return 0
        try:
            _live.assert_test_mode_ports(
                [self.external_port, self.internal_port], role="app.launcher")
            _live.assert_test_data_root(role="app.launcher")
        except _live.TestModeViolation as exc:
            self.log.critical("%s", exc)
            print("[X] %s" % exc)
            return EXIT_TEST_MODE

        ok, lines = _live.check_start_allowed()
        if not ok:
            for line in lines:
                self.log.critical("%s", line)
            print("")
            for line in lines:
                print(line)
            return EXIT_LIVE_CONFLICT
        for line in lines:
            self.log.warning("%s", line)
            print(line)

        try:
            account = self._selected_account()
            _live.write_lock(os.getpid(), self.external_port, self.internal_port,
                             account=account)
            self._live_lock_written = True
            self.log.info("已写活锁：%s（launcher pid=%d，端口 %d/%d，账号=%s）",
                          _live.live_lock_path(), os.getpid(),
                          self.external_port, self.internal_port, account or "-")
        except Exception as exc:                               # noqa: BLE001
            self.log.critical("写活锁失败（拒绝启动，避免两个实例抢端口）：%s: %s",
                              type(exc).__name__, exc)
            print("[X] 写活锁失败：%s: %s" % (type(exc).__name__, exc))
            return EXIT_LIVE_CONFLICT
        return 0

    def _release_live_lock(self) -> None:
        """退出时删除**自己写的**活锁（别的实例覆盖过就不动）。"""
        if not self._live_lock_written:
            return
        try:
            removed = _live.clear_lock(expected_pid=os.getpid())
            if removed:
                self.log.info("已删除活锁 %s", _live.live_lock_path())
            else:
                self.log.warning("活锁未删除（文件已不在 / 已被别的实例覆盖）：%s",
                                 _live.live_lock_path())
        except Exception as exc:                               # noqa: BLE001
            self.log.warning("删除活锁失败（%s）：%s", type(exc).__name__, exc)
        self._live_lock_written = False

    def run(self) -> int:
        """跑守护循环（阻塞）。返回退出码：0=正常停止，1=启动器自身异常。

        ⚠️ 子进程正常退出 / 崩溃超上限 / 重启风暴都**不会**让本循环退出：启动器保持
           常驻（idle / gave_up），等页面或测试发 start/restart 命令。
        """
        self._configure_logging()
        self._prev_handlers = self._install_signal_handlers()
        exit_code = 0
        try:
            live_code = self._live_guard()
            if live_code:
                return live_code
            self._log_startup()
            self._start_control_server()
            stale = self.marker.prime()
            if self.marker.last_fingerprint is not None:
                account = (stale or {}).get("account")
                self.log.info("启动前发现遗留重启标记（account=%r）：本次启动已按 selected 生效，清理标记",
                              account)
                self.marker.consume()
            if self.http_autostart:
                with self._cmd_lock:
                    self._pending_start = True
                    self._wake.set()
            while not self._stop_event.is_set():
                if not self._apply_commands():
                    break
                if self._child is None:
                    pending = self.marker.poll()
                    if pending is not None:
                        self.log.info("拉起子进程前发现待消费重启标记（account=%r）："
                                      "直接按 selected 启动，不再多杀一次", pending.get("account"))
                        self.marker.consume()
                    if self._stop_event.is_set():
                        break
                    if self._auto_restart_at and time.time() >= self._auto_restart_at:
                        self._auto_restart_at = 0.0
                        self._spawn_once()
                        continue
                    self._wait_for_work()
                    continue
                payload = self.marker.poll()
                if payload is not None:
                    if self._handle_marker_restart(payload) is None:
                        self._spawn_once()
                    continue
                child_code = self._child.poll()
                if child_code is not None:
                    self._handle_child_exit(child_code)
                    continue
                self._wait_for_work()
        except Exception as exc:                               # noqa: BLE001
            self.log.critical("启动器异常退出：%s: %s", type(exc).__name__, exc, exc_info=True)
            exit_code = 1
        finally:
            if self._control is not None:
                try:
                    self._control.stop()
                except Exception:                              # noqa: BLE001
                    pass
                self._control = None
            if self._child is not None:
                self._stop_child("launcher-exit")
            self._release_live_lock()
            self._restore_signal_handlers()
            self.exit_code = exit_code
            self.log.info("启动器退出（exit_code=%s，累计拉起 %d 次子进程）", exit_code, self._starts)
            self._teardown_logging()
        return exit_code

    # -------------------------------------------------- 自检
    def preflight(self, port: Optional[int] = None,
                  internal_port: Optional[int] = None) -> tuple:
        return self_check(root=self.root, marker_path=self.marker.path,
                          log_dir=self.log_dir, port=port,
                          internal_port=internal_port, python=self.python)


# ============================================================
# CLI
# ============================================================
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.launcher",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=("v2 启动器守护：常驻监听页面端口（默认 8789），拉起 python -m app.bot\n"
                     "（内部端口默认 8799），消费 data/.restart-requested.json 实现切号软重启。\n"
                     "bot 退出后启动器不退出：页面仍能打开，可点「启动机器人」重新拉起。\n"
                     "不加 --supervise 时只自检，不拉进程。"),
        epilog=("示例：\n"
                "  python -m app.launcher --check\n"
                "  python -m app.launcher --supervise\n"
                "  python -m app.launcher --supervise --max-restarts 8 --poll-interval 0.5\n"
                "  python -m app.launcher --supervise --no-autostart --no-browser"),
    )
    parser.add_argument("--supervise", action="store_true",
                        help="真正守护子进程（不加则只做自检并退出）")
    parser.add_argument("--check", action="store_true", help="只做启动前自检（默认行为）")
    parser.add_argument("--marker", default=None, help="重启标记路径（默认 data/.restart-requested.json）")
    parser.add_argument("--log-dir", default=None, help="日志目录（默认 v2/logs）")
    parser.add_argument("--port", type=int, default=None,
                        help="启动器对外端口（页面入口；默认 BOT_PORT，回退 8789）")
    parser.add_argument("--internal-port", type=int, default=None,
                        help="bot 内部端口（默认 BOT_INTERNAL_PORT，回退 8799）")
    parser.add_argument("--no-autostart", action="store_true",
                        help="启动后不自动拉起 bot，等页面 /api/launcher/start（自测用）")
    parser.add_argument("--no-browser", action="store_true", help="启动器不自动打开浏览器")
    parser.add_argument("--child-script", default=None,
                        help="调试/自测：用这个脚本替代 python -m app.bot（不连微信）")
    parser.add_argument("--python", default=sys.executable, help="子进程解释器（默认当前解释器）")
    parser.add_argument("--poll-interval", type=float, default=1.0, help="标记轮询间隔（秒）")
    parser.add_argument("--stop-timeout", type=float, default=10.0,
                        help="优雅停止子进程的等待上限（秒）")
    parser.add_argument("--backoff-base", type=float, default=2.0,
                        help="崩溃重启退避基数（秒，指数增长）")
    parser.add_argument("--backoff-max", type=float, default=60.0, help="退避上限（秒）")
    parser.add_argument("--max-restarts", type=int, default=5, help="连续崩溃最多重启次数")
    parser.add_argument("--stable-after", type=float, default=120.0,
                        help="子进程活过这么多秒算稳定，崩溃计数清零（秒）")
    parser.add_argument("--max-rapid-restarts", type=int, default=5,
                        help="启动后 stable-after 内反复被要求重启的上限（防重启风暴）")
    parser.add_argument("--no-use-selected", action="store_true",
                        help="不注入 BOT_USE_SELECTED（恢复按公共配置启动的口径）")
    parser.add_argument("--allow-busy-port", action="store_true",
                        help="自检发现端口被占用时仍然启动（默认拦下）")
    parser.add_argument("--quiet", action="store_true", help="不往控制台打父进程日志")
    return parser


def _print_lines(lines) -> None:
    for line in lines:
        print(line)


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):                    # 控制台编码兜底（中文不炸）
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                      # noqa: BLE001
            pass
    args = build_parser().parse_args(argv)
    marker = Path(args.marker) if args.marker else default_marker_path()
    log_dir = Path(args.log_dir) if args.log_dir else DEFAULT_LOG_DIR
    external_port = int(args.port) if args.port is not None else read_launcher_port()
    internal_port = int(args.internal_port) if args.internal_port is not None else read_internal_port()

    # ---- 测试模式硬断言（先于任何绑定 / 自检）：WXBOT_TEST=1 绝不碰 8789/8799 ----
    try:
        _live.assert_test_mode_ports([external_port, internal_port], role="app.launcher")
        _live.assert_test_data_root(role="app.launcher")
    except _live.TestModeViolation as exc:
        print("[X] %s" % exc)
        return EXIT_TEST_MODE

    if {external_port, internal_port} & {8789, 8799}:
        print("These ports are reserved. Choose another pair.")
        return 2
    if args.check or not args.supervise:
        ok, lines = self_check(marker_path=marker, log_dir=log_dir,
                               port=external_port, internal_port=internal_port,
                               python=args.python)
        _print_lines(lines)
        print("")
        print("[结果] %s" % ("自检通过；默认不参与，未拉起任何进程"
                            if ok else "自检未通过（见上面的 [X]）"))
        return 0 if ok else 1

    # ---- 单实例活锁：已有实例在跑 -> 拒绝（先于 preflight，给出 pid/端口而不是"端口被占"）----
    ok_live, live_lines = _live.check_start_allowed()
    if not ok_live:
        print("")
        _print_lines(live_lines)
        return EXIT_LIVE_CONFLICT

    child_argv = None
    if args.child_script:
        script = Path(args.child_script).resolve()
        if not script.is_file():
            print("[X] --child-script 不存在：%s" % script)
            return 2
        child_argv = [args.python, str(script)]

    launcher = Launcher(
        python=args.python,
        child_argv=child_argv,
        marker_path=marker,
        log_dir=log_dir,
        poll_interval=args.poll_interval,
        stop_timeout=args.stop_timeout,
        backoff_base=args.backoff_base,
        backoff_max=args.backoff_max,
        max_restarts=args.max_restarts,
        stable_after=args.stable_after,
        max_rapid_restarts=args.max_rapid_restarts,
        use_selected=not args.no_use_selected,
        console_log=not args.quiet,
        external_port=external_port,
        internal_port=internal_port,
        http_autostart=not args.no_autostart,
        open_browser=not args.no_browser,
    )
    ok, lines = launcher.preflight(port=external_port, internal_port=internal_port)
    _print_lines(lines)
    if not ok:
        if not args.allow_busy_port:
            print("")
            print("[!] 自检未通过：未启动子进程（确需继续请加 --allow-busy-port）")
            return 2
        print("")
        print("[!] 自检未通过，但已指定 --allow-busy-port：继续启动")
    print("")
    return launcher.run()


__all__ = [
    "Launcher", "RestartMarker", "self_check", "main", "build_parser",
    "read_web_port", "read_launcher_port", "read_internal_port",
    "port_in_use", "read_registry_selected", "default_marker_path",
    "DEFAULT_CHILD_MODULE", "DEFAULT_LOG_DIR", "DEFAULT_PORT",
    "DEFAULT_LAUNCHER_PORT", "DEFAULT_INTERNAL_PORT", "V2_ROOT",
    "EXIT_LIVE_CONFLICT", "EXIT_TEST_MODE",
]


if __name__ == "__main__":
    sys.exit(main())
