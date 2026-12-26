# -*- coding: utf-8 -*-

from __future__ import annotations

import ctypes
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from app import launcher as L                                    # noqa: E402
from app.runtime import write_restart_marker                     # noqa: E402

#: 测试里不接 FileHandler 的用例（如风暴保护单元）不该把日志打到 stderr
logging.getLogger("bot.launcher").addHandler(logging.NullHandler())

RESULTS = {"pass": 0, "fail": 0}

#: 假子进程：启动时写一行 (pid, 时间戳) 到 runs 文件；按 mode 决定活着/退出码。
CHILD_SCRIPT = '''# -*- coding: utf-8 -*-
import os, sys, time
record, mode = sys.argv[1], sys.argv[2]
with open(record, "a", encoding="utf-8") as fh:
    fh.write("%d %.6f\\n" % (os.getpid(), time.time()))
print("FAKE-CHILD-STDOUT pid=%d" % os.getpid(), flush=True)
sys.stderr.write("FAKE-CHILD-STDERR pid=%d\\n" % os.getpid())
sys.stderr.flush()
if mode == "sleep":
    time.sleep(120)
elif mode == "exit0":
    time.sleep(0.05)
    sys.exit(0)
else:
    time.sleep(0.05)
    sys.exit(int(mode))
'''


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


# ------------------------------------------------------------------ 工具
def free_port() -> int:
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def read_runs(path) -> list:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    rows = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2:
            try:
                rows.append((int(parts[0]), float(parts[1])))
            except ValueError:
                pass
    return rows


def wait_until(fn, timeout: float = 15.0, interval: float = 0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            value = fn()
        except Exception:                                        # noqa: BLE001
            value = None
        if value:
            return value
        time.sleep(interval)
    return None


def wait_runs(path, count: int, timeout: float = 15.0):
    def _enough():
        rows = read_runs(path)
        return rows if len(rows) >= count else None
    return wait_until(_enough, timeout=timeout)


def pid_alive(pid: int) -> bool:
    pid = int(pid)
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(          # type: ignore[attr-defined]
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and int(code.value) == 259          # STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)        # type: ignore[attr-defined]
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def wait_dead(pid: int, timeout: float = 15.0) -> bool:
    return wait_until(lambda: True if not pid_alive(pid) else None, timeout) is True


def read_log(path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _free_port() -> int:
    """随机空闲端口（**绝不返回线上 8789/8799**）—— 给 Launcher 的 internal_port 用。"""
    for _ in range(20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])
        if port not in (8789, 8799):
            return port
    raise RuntimeError("拿不到非生产端口")


def make_case_dir(name: str) -> Path:
    path = Path(tempfile.mkdtemp(prefix="wxbot_launcher_%s_" % name))
    (path / "child.py").write_text(CHILD_SCRIPT, encoding="utf-8")
    return path


def make_launcher(tmp: Path, mode: str, **overrides):
    """临时目录里起一个守护线程；返回 (launcher, thread, runs_path)。"""
    params = dict(
        python=sys.executable,
        child_argv=[sys.executable, str(tmp / "child.py"), str(tmp / "runs.txt"), mode],
        root=BASE,
        marker_path=tmp / "marker.json",
        log_dir=tmp / "logs",

        #    以前不传 -> Launcher 用默认 8799 = **线上 bot 的端口**；切号闭环/停止用例
        #    会向「8799 上的监听者」发 /api/control/stop，把生产机器人停掉（一夜误停 3 次）。
        internal_port=_free_port(),
        poll_interval=0.05,
        stop_timeout=5.0,
        backoff_base=0.3,
        backoff_max=1.0,
        max_restarts=2,
        stable_after=3600.0,
        max_rapid_restarts=5,
        console_log=False,
    )
    params.update(overrides)
    launcher = L.Launcher(**params)
    thread = threading.Thread(target=launcher.run, name="launcher-test", daemon=True)
    thread.start()
    return launcher, thread, tmp / "runs.txt"


def stop_launcher(launcher, thread, timeout: float = 20.0) -> bool:
    launcher.request_stop("test-cleanup")
    thread.join(timeout)
    if thread.is_alive():
        try:
            launcher._stop_child("test-force-stop")            # noqa: SLF001
        except Exception:                                      # noqa: BLE001
            pass
        thread.join(5.0)
    return not thread.is_alive()


# ------------------------------------------------------------------ 1. 默认值
def case_defaults():
    print("\n1) 默认值 / env / 信号安装 / 默认不守护")
    tmp = make_case_dir("defaults")
    try:
        lc = L.Launcher(python=sys.executable,
                        marker_path=tmp / "marker.json", log_dir=tmp / "logs")
        check(lc.build_child_argv() == [sys.executable, "-m", "app.bot"],
              "默认子进程命令是 python -m app.bot")
        check("app.bot" not in sys.modules,
              "import app.launcher 不会 import app.bot（默认启动方式不变）")
        check(lc.marker.path == tmp / "marker.json", "标记路径可注入")
        env = lc.build_env()
        check(env.get("BOT_USE_SELECTED") == "1", "默认给子进程补 BOT_USE_SELECTED=1")
        check(env.get("PYTHONUNBUFFERED") == "1", "子进程输出不缓冲（日志及时落盘）")
        env2 = L.Launcher(use_selected=False, env={"BOT_ACCOUNT": "brother"}).build_env()
        check("BOT_USE_SELECTED" not in env2, "use_selected=False 不注入 BOT_USE_SELECTED")
        check(env2.get("BOT_ACCOUNT") == "brother", "继承调用方传入的 env")
        env3 = L.Launcher(env={"BOT_USE_SELECTED": "0"}).build_env()
        check(env3.get("BOT_USE_SELECTED") == "0", "父进程显式 BOT_USE_SELECTED 不被覆盖")
        if os.name == "nt":
            check(lc._creationflags() & subprocess.CREATE_NEW_PROCESS_GROUP,
                  "Windows 子进程用独立进程组（启动器统一收尾）")
        args = L.build_parser().parse_args([])
        check(args.supervise is False, "不加 --supervise 默认不守护")
        check(L.build_parser().parse_args(["--supervise"]).supervise is True,
              "--supervise 才打开守护")
        check(L.build_parser().parse_args(["--no-use-selected"]).no_use_selected is True
              and L.build_parser().parse_args(["--supervise"]).no_use_selected is False,
              "--no-use-selected 可关掉选号注入")
        previous = lc._install_signal_handlers()
        check(signal.getsignal(signal.SIGINT) == lc._handle_signal,
              "主线程里安装了 SIGINT 处理器")
        lc._prev_handlers = previous
        lc._restore_signal_handlers()
        check(signal.getsignal(signal.SIGINT) == previous.get(signal.SIGINT),
              "退出时信号处理器已还原")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ 2. CLI 只自检
def case_cli_check_only():
    print("\n2) python -m app.launcher（不加 --supervise）只自检，不拉进程")
    tmp = make_case_dir("cli")
    try:
        marker = tmp / "cli-marker.json"
        logs = tmp / "cli-logs"
        proc = subprocess.run(
            [sys.executable, "-m", "app.launcher", "--check",
             "--port", str(free_port()), "--marker", str(marker), "--log-dir", str(logs)],
            cwd=str(BASE), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120,
        )
        out = proc.stdout or ""
        check(proc.returncode == 0, "自检模式退出码 0")
        check("[自检]" in out, "输出包含自检结果")
        check("--supervise" in out, "输出包含守护模式提示")
        check(not (logs / "bot.stdout.log").exists(), "没有拉起子进程（无 bot.stdout.log）")
        check(not (logs / "launcher.log").exists(), "没有写 launcher.log（默认不参与）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ 3. self_check
def case_self_check():
    print("\n3) self_check：端口占用拦截 / 端口空闲通过")
    tmp = make_case_dir("check")
    server = socket.socket()
    try:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        busy_port = int(server.getsockname()[1])
        ok, lines = L.self_check(root=BASE, marker_path=tmp / "m.json",
                                 log_dir=tmp / "logs", port=busy_port,
                                 python=sys.executable)
        check(ok is False, "端口被占用 -> 自检不通过")
        check(any("已被占用" in line for line in lines), "自检报告端口占用")
        server.close()
        (tmp / "app").mkdir(exist_ok=True)
        (tmp / "app/bot.py").touch()
        (tmp / "data").mkdir(exist_ok=True)
        (tmp / "data/accounts.json").write_text('{"selected":"demo","accounts":{}}', encoding="utf-8")
        ok2, lines2 = L.self_check(root=tmp, marker_path=tmp / "m.json",
                                   log_dir=tmp / "logs", port=free_port(),
                                   python=sys.executable)
        check(ok2 is True, "端口空闲 -> 自检通过")
        check(any("accounts.json selected=" in line for line in lines2),
              "自检读到了 accounts.json.selected")
    finally:
        try:
            server.close()
        except OSError:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ 4. 标记单元
def case_marker_unit():
    print("\n4) RestartMarker：指纹变化才触发 / 同一份不重复 / 坏 JSON / 不误删")
    tmp = make_case_dir("marker")
    try:
        path = tmp / "m.json"
        marker = L.RestartMarker(path)
        check(marker.poll() is None, "标记不存在 -> 无事件")
        path.write_text(json.dumps({"schema": "bot.restart.v1", "requested_at": 1.0,
                                    "account": "a"}), encoding="utf-8")
        first = marker.poll()
        check(bool(first) and first.get("account") == "a", "出现标记 -> 读到 payload")
        check(marker.poll() is None, "同一份标记不会重复触发（指纹相同）")
        path.write_text(json.dumps({"schema": "bot.restart.v1", "requested_at": 2.0,
                                    "account": "b"}), encoding="utf-8")
        second = marker.poll()
        check(bool(second) and second.get("account") == "b", "标记内容更新 -> 再次触发")
        path.write_text(json.dumps({"schema": "bot.restart.v1", "requested_at": 3.0,
                                    "account": "c"}), encoding="utf-8")
        check(marker.consume() is False and path.exists(),
              "poll 之后又来了新标记 -> consume 不误删")
        third = marker.poll()
        check(bool(third) and third.get("account") == "c", "留下的新标记下一轮仍能读到")
        check(marker.consume() is True and not path.exists(), "consume 删除标记")
        path.write_text("{not json", encoding="utf-8")
        check(L.RestartMarker(path).poll() is not None, "坏 JSON 也按「有标记」处理（不崩）")
        path.unlink()
        path.write_text(json.dumps({"account": "stale"}), encoding="utf-8")
        primed = L.RestartMarker(path)
        stale = primed.prime()
        check(bool(stale) and stale.get("account") == "stale", "prime 读到启动前遗留标记")
        check(primed.poll() is None, "prime 之后同一份标记不再触发")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ 5. 遗留标记
def case_stale_marker():
    print("\n5) 启动前遗留标记：消费一次，不额外重启")
    tmp = make_case_dir("stale")
    launcher = thread = None
    try:
        write_restart_marker("new", 1, reason="leftover",
                             marker_path=tmp / "marker.json")
        launcher, thread, runs_path = make_launcher(tmp, "sleep")
        check(wait_runs(runs_path, 1) is not None, "启动器拉起子进程")
        time.sleep(0.5)
        check(len(read_runs(runs_path)) == 1, "遗留标记只消费一次，没有多杀一次子进程")
        check(not (tmp / "marker.json").exists(), "遗留标记已清理")
        log = read_log(tmp / "logs" / "launcher.log")
        check("遗留重启标记" in log, "日志说明消费了遗留标记")
    finally:
        if launcher is not None:
            stop_launcher(launcher, thread)
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ 6. 切号闭环
def case_marker_restart():
    print("\n6) 切号闭环：写标记 -> 停旧子进程 -> 删标记 -> 拉起新子进程")
    tmp = make_case_dir("restart")
    launcher = thread = None
    try:
        marker_path = tmp / "marker.json"
        launcher, thread, runs_path = make_launcher(tmp, "sleep")
        runs = wait_runs(runs_path, 1)
        check(runs is not None, "子进程已启动（第 1 次）")
        first_pid = runs[0][0]

        write_restart_marker("new", 2, reason="test-switch", marker_path=marker_path)
        runs2 = wait_runs(runs_path, 2, timeout=20.0)
        check(runs2 is not None and len(runs2) >= 2, "检测到标记 -> 重新拉起子进程（第 2 次）")
        second_pid = runs2[1][0]
        check(second_pid != first_pid, "重启后是新 pid")
        check(wait_dead(first_pid), "旧子进程已退出（不残留）")
        check(wait_until(lambda: True if not marker_path.exists() else None) is True,
              "重启标记已被消费删除")
        time.sleep(0.5)
        check(len(read_runs(runs_path)) == 2, "同一份标记只重启一次（不会连环重启）")

        log = read_log(tmp / "logs" / "launcher.log")
        check("收到重启请求" in log, "launcher.log 记录重启请求")
        check("account='new'" in log, "launcher.log 记录新账号")
        check("软重启" in log, "launcher.log 记录软重启")
        stdout = read_log(tmp / "logs" / "bot.stdout.log")
        stderr = read_log(tmp / "logs" / "bot.stderr.log")
        check("FAKE-CHILD-STDOUT" in stdout, "子进程 stdout 落到 bot.stdout.log")
        check("FAKE-CHILD-STDERR" in stderr, "子进程 stderr 落到 bot.stderr.log")
        check(stdout.count("FAKE-CHILD-STDOUT") >= 2, "两次子进程的 stdout 都追加进同一日志")
        check(thread.is_alive(), "重启后启动器继续守护")

        check(stop_launcher(launcher, thread), "停止请求后启动器退出")
        check(launcher.exit_code == 0, "Ctrl+C/停止请求退出码 0")
        check(wait_dead(second_pid), "退出时把子进程一起停掉（不残留）")
    finally:
        if launcher is not None:
            stop_launcher(launcher, thread)
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ 7. 崩溃退避
def case_crash_backoff():
    print("\n7) 子进程崩溃：指数退避重启，超上限 gave_up（启动器仍常驻）")
    tmp = make_case_dir("crash")
    launcher = thread = None
    try:
        launcher, thread, runs_path = make_launcher(
            tmp, "3", backoff_base=0.3, backoff_max=1.0, max_restarts=2)

        def _gave_up():
            snap = launcher.status_snapshot()
            return snap if snap.get("state") == "gave_up" else None

        snap = wait_until(_gave_up, timeout=25.0)
        check(snap is not None, "连续崩溃超上限后进入 gave_up")
        check(thread.is_alive(), "启动器仍常驻（不再退出）")
        check(launcher.status_snapshot().get("running") is False, "gave_up 时没有子进程在跑")
        runs = read_runs(runs_path)
        check(len(runs) == 3, "共拉起 3 次（初始 1 + 退避重启 2）")
        if len(runs) == 3:
            gap1 = runs[1][1] - runs[0][1]
            gap2 = runs[2][1] - runs[1][1]
            check(gap1 >= 0.25, "第一次退避 >= 0.3 秒（实测 %.2f）" % gap1)
            check(gap2 >= 0.5, "第二次退避翻倍 >= 0.6 秒（实测 %.2f）" % gap2)
        log = read_log(tmp / "logs" / "launcher.log")
        check("异常退出" in log, "launcher.log 记录异常退出")
        check("启动器放弃自动重启" in log, "launcher.log 记录放弃自动重启（保持常驻）")
        stderr = read_log(tmp / "logs" / "bot.stderr.log")
        check("FAKE-CHILD-STDERR" in stderr, "崩溃子进程的 stderr 保留在日志里")

        # 页面/测试手动 start：重置崩溃防抖，再拉起一次
        launcher.request_start("test-retry")
        runs2 = wait_runs(runs_path, 4, timeout=20.0)
        check(runs2 is not None and len(runs2) >= 4, "gave_up 后手动 start 能再次拉起子进程")
        check(wait_until(lambda: launcher.status_snapshot().get("starts", 0) >= 4) is not None,
              "状态里的 starts 计数递增")
    finally:
        if launcher is not None:
            check(stop_launcher(launcher, thread), "最终停止请求能让启动器退出")
            check(launcher.exit_code == 0, "常驻启动器正常退出码 0")
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ 8. 正常退出
def case_normal_exit():
    print("\n8) 子进程正常退出（0）：启动器保持常驻（idle），可再次启动")
    tmp = make_case_dir("exit0")
    launcher = thread = None
    try:
        launcher, thread, runs_path = make_launcher(tmp, "exit0")
        check(wait_runs(runs_path, 1, timeout=20.0) is not None, "子进程已启动（第 1 次）")

        def _idle():
            snap = launcher.status_snapshot()
            return snap if (not snap.get("running") and snap.get("state") == "idle") else None

        snap = wait_until(_idle, timeout=20.0)
        check(snap is not None, "子进程正常退出后进入 idle")
        check(thread.is_alive(), "启动器仍常驻（不再退出）")
        check(len(read_runs(runs_path)) == 1, "正常退出不会自动重启")
        log = read_log(tmp / "logs" / "launcher.log")
        check("正常退出" in log, "日志说明是正常退出")
        check("启动器保持常驻" in log, "日志说明启动器保持常驻")

        launcher.request_start("test-manual")
        check(wait_runs(runs_path, 2, timeout=20.0) is not None,
              "idle 后手动 start 能再次拉起")
        check(wait_until(lambda: launcher.status_snapshot().get("state") in ("running", "idle"))
              is not None, "启动后状态回到 running/idle")
    finally:
        if launcher is not None:
            stop_launcher(launcher, thread)
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ 9. SIGINT
def case_sigint_cleanup():
    print("\n9) Ctrl+C（SIGINT 处理器）：停子进程并退出，不残留")
    tmp = make_case_dir("sigint")
    launcher = thread = None
    try:
        launcher, thread, runs_path = make_launcher(tmp, "sleep")
        runs = wait_runs(runs_path, 1)
        check(runs is not None, "子进程已启动")
        pid = runs[0][0]
        launcher._handle_signal(signal.SIGINT, None)           # noqa: SLF001
        thread.join(20.0)
        check(not thread.is_alive(), "收到 SIGINT 后启动器退出")
        check(launcher.exit_code == 0, "SIGINT 退出码 0")
        check(wait_dead(pid), "子进程已清理（不残留）")
        log = read_log(tmp / "logs" / "launcher.log")
        check("收到信号 SIGINT" in log, "日志记录收到 SIGINT")
        check("停止子进程" in log, "日志记录停止子进程")
    finally:
        if launcher is not None:
            stop_launcher(launcher, thread)
        shutil.rmtree(tmp, ignore_errors=True)


def case_real_ctrl_break():
    print("\n10) 真实控制台 CTRL_BREAK：启动器优雅退出")
    if os.name != "nt" or not hasattr(signal, "CTRL_BREAK_EVENT"):
        check(True, "非 Windows / 无 CTRL_BREAK：跳过（不影响其它用例）")
        return
    tmp = make_case_dir("ctrlc")
    proc = None
    try:
        wrapper = tmp / "wrapper.py"
        wrapper.write_text(
            "import sys\n"
            "sys.path.insert(0, %r)\n"
            "from app.launcher import Launcher\n"
            "lc = Launcher(python=sys.executable,\n"
            "              child_argv=[sys.executable, %r, %r, 'sleep'],\n"
            "              root=%r, marker_path=%r, log_dir=%r,\n"
            "              poll_interval=0.05, stop_timeout=5.0, console_log=False)\n"
            "sys.exit(lc.run())\n" % (
                str(BASE), str(tmp / "child.py"), str(tmp / "runs.txt"),
                str(BASE), str(tmp / "marker.json"), str(tmp / "logs")),
            encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, str(wrapper)],
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(BASE),
        )
        runs = wait_runs(tmp / "runs.txt", 1, timeout=25.0)
        check(runs is not None, "拉起子进程（真实信号测试）")
        pid = runs[0][0]
        os.kill(proc.pid, signal.CTRL_BREAK_EVENT)
        try:
            code = proc.wait(timeout=25.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            code = None
        check(code == 0, "CTRL_BREAK 后启动器退出码 0（优雅收尾）")
        check(wait_dead(pid), "CTRL_BREAK 后子进程不残留")
        log = read_log(tmp / "logs" / "launcher.log")
        check("收到信号 SIGBREAK" in log, "日志记录收到 SIGBREAK")
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(10)
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ 11. 端口
def case_web_port():
    print("\n11) read_web_port：配置优先、缺省回 8787")
    tmp = make_case_dir("port")
    try:
        cfg = tmp / "config.yaml"
        cfg.write_text("web:\n  port: 9123\n", encoding="utf-8")
        check(L.read_web_port(cfg) == 9123, "读到 config.yaml 的 web.port=9123")
        check(L.read_web_port(tmp / "nope.yaml") == 8787, "配置不存在 -> 回默认 8787")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ 12. 风暴保护
def case_rapid_guard():
    print("\n12) 重启风暴保护：启动后很快又要求重启，超上限放弃")
    tmp = make_case_dir("storm")
    try:
        marker_path = tmp / "marker.json"
        write_restart_marker("new", 9, reason="storm", marker_path=marker_path)
        lc = L.Launcher(python=sys.executable,
                        child_argv=[sys.executable, "-c", "pass"],
                        root=BASE, marker_path=marker_path, log_dir=tmp / "logs",
                        max_rapid_restarts=1, stable_after=3600.0)
        lc._rapid_restarts = 1                                 # noqa: SLF001
        code = lc._handle_marker_restart({"account": "new", "reason": "storm"})  # noqa: SLF001
        check(code == 1, "快速重复重启超上限 -> 返回 1（放弃）")
        check(not marker_path.exists(), "判定风暴时标记已消费（不会再来一次）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ 13. 防误杀
def case_no_foreign_stop():
    print("\n13) 内部端口被别人占用 -> 拒绝发停止请求（防止误杀线上机器人）")
    tmp = make_case_dir("foreign")
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    real_port = int(srv.getsockname()[1])
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(8)"])
    try:
        lc = L.Launcher(python=sys.executable,
                        child_argv=[sys.executable, "-c", "pass"],
                        root=BASE, marker_path=tmp / "marker.json",
                        log_dir=tmp / "logs", internal_port=real_port)
        lc._child = child                                      # noqa: SLF001
        got = lc._ask_child_graceful_stop()                    # noqa: SLF001
        check(got is False, "监听者 pid != child.pid -> 拒绝发停止请求（返回 False）")
        # 探活（port_in_use）会建立一次 TCP 连接 —— 这是预期的；关键是**没有 HTTP 请求体**
        # （真正的停止请求是 POST + JSON）。所以收下连接、读数据，断言读到 0 字节。
        srv.settimeout(0.8)
        got_bytes = b""
        try:
            conn, _ = srv.accept()
            conn.settimeout(0.8)
            try:
                got_bytes = conn.recv(4096)
            except socket.timeout:
                got_bytes = b""
            conn.close()
        except socket.timeout:
            got_bytes = b""
        check(not got_bytes, "被占端口上**没有** HTTP 请求体（只有探活 TCP 连接，未 POST 停止）")
        check(real_port not in (8789, 8799), "测试端口不是线上端口")
    finally:
        try:
            child.terminate()
            child.wait(timeout=5)
        except Exception:                                      # noqa: BLE001
            pass
        srv.close()
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ main
def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                      # noqa: BLE001
            pass
    print("=" * 64)
    print("app/tests_launcher.py —— 启动器守护回归")
    print("（假子进程；不启动真实机器人、不连微信、不发消息）")
    print("=" * 64)
    case_defaults()
    case_cli_check_only()
    case_self_check()
    case_marker_unit()
    case_stale_marker()
    case_marker_restart()
    case_crash_backoff()
    case_normal_exit()
    case_sigint_cleanup()
    case_real_ctrl_break()
    case_web_port()
    case_rapid_guard()
    case_no_foreign_stop()
    print()
    total = RESULTS["pass"] + RESULTS["fail"]
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], total))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
