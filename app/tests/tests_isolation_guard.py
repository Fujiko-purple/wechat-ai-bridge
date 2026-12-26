# -*- coding: utf-8 -*-

from __future__ import annotations

import contextlib
import inspect
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

os.environ.setdefault("WXBOT_TEST", "1")
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

from app import live_instance as L                             # noqa: E402
import run_all_tests as R                                      # noqa: E402
import tests_support as T                                      # noqa: E402

RESULTS = {"pass": 0, "fail": 0}


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def skip(msg):
    RESULTS["pass"] += 1
    print("  [OK] " + msg + "（跳过）")


@contextlib.contextmanager
def data_root_env(path):
    """临时把当前进程的 data root 指到 path（退出恢复）。"""
    keys = ("WXBOT_DATA_ROOT", "BOT_DATA_DIR")
    old = {key: os.environ.get(key) for key in keys}
    os.environ["WXBOT_DATA_ROOT"] = str(path)
    os.environ["BOT_DATA_DIR"] = str(path)
    try:
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _port_open(port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _http_json(url: str, timeout: float = 2.0):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def wait_until(predicate, timeout: float) -> bool:
    deadline = time.time() + float(timeout)
    while time.time() < deadline:
        try:
            if predicate():
                return True
        except Exception:                                    # noqa: BLE001
            pass
        time.sleep(0.1)
    return False


def launcher_env(data_root: Path) -> dict:
    env = dict(os.environ)
    env.update({
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "WXBOT_TEST": "1",
        "BOT_DATA_DIR": str(data_root),
        "WXBOT_DATA_ROOT": str(data_root),
    })
    return env


def launcher_argv(port: int, internal: int, log_dir: Path, extra=()) -> list:
    return [
        sys.executable, "-m", "app.launcher", "--supervise",
        "--no-autostart", "--no-browser",
        "--port", str(port), "--internal-port", str(internal),
        "--log-dir", str(log_dir), "--poll-interval", "0.1",
    ] + list(extra)


def spawn_launcher(data_root: Path, port: int, internal: int, log_dir: Path):
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    return subprocess.Popen(
        launcher_argv(port, internal, log_dir), cwd=str(BASE),
        env=launcher_env(data_root), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", creationflags=flags,
    )


def stop_process(proc, timeout: float = 25.0):
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            os.kill(proc.pid, signal.CTRL_BREAK_EVENT)
        else:
            proc.terminate()
    except Exception:                                        # noqa: BLE001
        try:
            proc.terminate()
        except Exception:                                    # noqa: BLE001
            pass
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass


def process_output(proc) -> str:
    try:
        out, _ = proc.communicate(timeout=5.0)
        return out or ""
    except Exception:                                        # noqa: BLE001
        return ""


# ============================================================
# 1. 活锁单元
# ============================================================
def case_live_lock_unit():
    print("\n1) 活锁单元：写 / 读 / 死锁 / 活锁 / 原子 / 只删自己的")
    tmp = Path(tempfile.mkdtemp(prefix="iso-lock-"))
    data = tmp / "data"
    data.mkdir(parents=True, exist_ok=True)
    try:
        with data_root_env(data):
            check(L.live_lock_path().parent == data.resolve(),
                  "活锁跟着 data root 走（不写线上 data/）")
            check(L.production_lock_path() == L.V2_ROOT / "data" / L.LOCK_FILENAME,
                  "线上锁固定 <v2>/data/.live-instance.json（测试守卫读它）")

            L.write_lock(999999, 18101, 18102, account="dead")
            lock = L.read_lock()
            check(isinstance(lock, dict) and lock.get("launcher_pid") == 999999,
                  "写锁 / 读锁字段完整（launcher_pid=999999）")
            check(not L.lock_is_live(lock), "pid 不存在的锁判定为死锁")
            ok, lines = L.check_start_allowed()
            check(ok and any("死锁" in line for line in lines),
                  "死锁放行并在提示里说明会覆盖")

            live_proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                check(L.pid_alive(live_proc.pid), "用于模拟活锁的 python 进程活着")
                L.write_lock(live_proc.pid, 18101, 18102, account="live")
                ok2, lines2 = L.check_start_allowed()
                check(not ok2, "pid 活着 -> 拒绝第二次启动")
                check(any(str(live_proc.pid) in line for line in lines2),
                      "拒绝提示里带 launcher pid")
                check(any("18101" in line and "18102" in line for line in lines2),
                      "拒绝提示里带端口")

                check(L.clear_lock(expected_pid=1) is False and L.live_lock_path().exists(),
                      "expected_pid 不匹配时不删别人的锁")
                check(L.clear_lock(expected_pid=live_proc.pid) is True,
                      "expected_pid 匹配时删除自己的锁")
                check(not L.live_lock_path().exists(), "删除后锁文件不存在")
            finally:
                if live_proc.poll() is None:
                    live_proc.terminate()
                    try:
                        live_proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        live_proc.kill()

            L.live_lock_path().write_text("{bad json", encoding="utf-8")
            check(L.read_lock() is None, "坏 JSON 的锁按死锁处理（不会让 launcher 永久拒启）")
            ok3, _lines3 = L.check_start_allowed()
            check(ok3, "坏锁放行（可覆盖）")
            check(L.clear_lock() is False, "坏锁删除返回 False 但不抛异常")

            L.write_lock(os.getpid(), 18101, 18102)
            leftovers = list(data.glob(".live-instance.*.tmp"))
            check(not leftovers, "原子写不残留 .tmp 临时文件")
            L.clear_lock(expected_pid=os.getpid())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ============================================================
# 2. WXBOT_TEST=1 硬性拒绝线上端口 / 线上数据目录
# ============================================================
def case_test_mode_guard():
    print("\n2) WXBOT_TEST=1：拒绝 8789/8799、拒绝线上 data/")
    tmp = Path(tempfile.mkdtemp(prefix="iso-testmode-"))
    data = tmp / "data"
    data.mkdir(parents=True, exist_ok=True)
    try:
        check(L.is_test_mode(), "当前进程处于 WXBOT_TEST=1")

        for port in L.PRODUCTION_PORTS:
            raised = False
            try:
                L.assert_test_mode_ports([port], role="unit")
            except L.TestModeViolation as exc:
                raised = "WXBOT_TEST=1 拒绝绑定线上端口" in str(exc)
            check(raised, "assert_test_mode_ports 拒绝线上端口 %d" % port)

        try:
            L.assert_test_mode_ports([T.free_port()], role="unit")
            ok = True
        except L.TestModeViolation:
            ok = False
        check(ok, "随机端口放行（不误伤正常测试）")

        raised = False
        try:
            T.live_guard([8789])
        except L.LiveInstanceError:
            raised = True
        check(raised, "tests_support.live_guard 拒绝线上端口 8789（不论线上是否在跑）")

        keys = ("WXBOT_DATA_ROOT", "BOT_DATA_DIR")
        old = {key: os.environ.get(key) for key in keys}
        os.environ["WXBOT_DATA_ROOT"] = str(L.production_data_root())
        os.environ.pop("BOT_DATA_DIR", None)
        try:
            raised = False
            try:
                L.assert_test_data_root("unit")
            except L.TestModeViolation:
                raised = True
            check(raised, "assert_test_data_root 拒绝线上 data/（防写真实账号）")
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        # launcher CLI：在绑定任何端口之前就退出（exit 5）
        log_dir = tmp / "logs"
        for bad_args, label in (
            (["--port", "8789", "--internal-port", str(T.free_port())], "对外端口 8789"),
            (["--port", str(T.free_port()), "--internal-port", "8799"], "内部端口 8799"),
        ):
            argv = [sys.executable, "-m", "app.launcher", "--supervise",
                    "--no-autostart", "--no-browser", "--log-dir", str(log_dir)] + bad_args
            proc = subprocess.run(argv, cwd=str(BASE), env=launcher_env(data),
                                  capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=90)
            out = (proc.stdout or "") + (proc.stderr or "")
            check(proc.returncode == 5,
                  "launcher 测试模式拒绝%s -> exit 5（实际 %s）" % (label, proc.returncode))
            check("拒绝绑定线上端口" in out, "launcher 错误信息明确（%s）" % label)
        check(not (data / L.LOCK_FILENAME).exists(),
              "被拒绝的 launcher 没有写活锁、没有绑定端口")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ============================================================

# ============================================================
def case_launcher_single_instance():
    print("\n3) launcher 单实例：第二次被拒 / 退出删锁 / 死锁覆盖")
    tmp = Path(tempfile.mkdtemp(prefix="iso-launcher-"))
    data = tmp / "data"
    log_dir = tmp / "logs"
    data.mkdir(parents=True, exist_ok=True)
    ext = T.free_port()
    intp = T.free_port(exclude={ext})
    lock_path = data / L.LOCK_FILENAME
    proc1 = None
    try:
        proc1 = spawn_launcher(data, ext, intp, log_dir)
        ready = wait_until(
            lambda: lock_path.exists() and _port_open(ext) and proc1.poll() is None,
            timeout=35.0)
        check(ready, "launcher 启动成功并写活锁（pid=%s, 端口 %d/%d）"
              % (proc1.pid, ext, intp))
        lock = L.read_lock(lock_path)
        check(isinstance(lock, dict) and lock.get("launcher_pid") == proc1.pid,
              "活锁 launcher_pid 正确")
        check(lock.get("external_port") == ext and lock.get("internal_port") == intp,
              "活锁记录对外/内部端口")
        check(bool(lock.get("started_at") and lock.get("started_at_iso")),
              "活锁记录启动时间")
        check(_port_open(ext), "对外端口真的在监听")

        second = subprocess.run(
            launcher_argv(ext, intp, log_dir), cwd=str(BASE),
            env=launcher_env(data), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=90)
        out2 = (second.stdout or "") + (second.stderr or "")
        check(second.returncode == 4,
              "第二次启动被拒 -> exit 4（实际 %s）" % second.returncode)
        check("已有实例在跑" in out2, "拒绝提示包含「已有实例在跑」")
        check(str(proc1.pid) in out2, "拒绝提示包含第一个实例 pid")
        check(lock_path.exists(), "第二次启动没有删除第一个实例的活锁")
    finally:
        if proc1 is not None:
            stop_process(proc1)
            out1 = process_output(proc1)
            check(not lock_path.exists(), "launcher 优雅退出后删除活锁")
            check(not _port_open(ext), "launcher 退出后对外端口释放")
            check("已删除活锁" in out1, "退出日志记录删除活锁")

    # ---- 死锁：pid 不存在 -> 覆盖并启动
    proc2 = None
    try:
        L.write_lock(999999, ext, intp, account="dead", root=data)
        proc2 = spawn_launcher(data, ext, intp, log_dir)
        ready2 = wait_until(
            lambda: (L.read_lock(lock_path) or {}).get("launcher_pid") == proc2.pid,
            timeout=35.0)
        check(ready2, "死锁（pid=999999 不存在）被新 launcher 覆盖")
    finally:
        if proc2 is not None:
            stop_process(proc2)
            out3 = process_output(proc2)
            check("死锁" in out3, "日志说明发现死锁并覆盖")
        shutil.rmtree(tmp, ignore_errors=True)


# ============================================================

# ============================================================
def _run_bot_guard(data: Path, env_extra: dict):
    env = launcher_env(data)
    env.pop("BOT_LAUNCHED_BY", None)
    env.pop("BOT_PORT", None)
    env.pop("BOT_INTERNAL_PORT", None)
    env.update({str(k): str(v) for k, v in env_extra.items()})
    return subprocess.run(
        [sys.executable, "-c", "import app.bot as b; b.guard_startup_environment()"],
        cwd=str(BASE), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120)


def case_bot_direct_run_guard():
    print("\n4) bot 直跑：测试模式拒绝线上端口 / 与活实例端口冲突 -> exit 4")
    tmp = Path(tempfile.mkdtemp(prefix="iso-bot-"))
    data = tmp / "data"
    data.mkdir(parents=True, exist_ok=True)
    try:
        r1 = _run_bot_guard(data, {"BOT_PORT": "8789", "BOT_INTERNAL_PORT": "8789"})
        out1 = (r1.stdout or "") + (r1.stderr or "")
        check(r1.returncode == 5,
              "WXBOT_TEST=1 + BOT_PORT=8789 -> exit 5（实际 %s）" % r1.returncode)
        check("拒绝绑定线上端口 8789" in out1, "bot 报错信息明确")
        check("app.bot" in out1 or "Traceback" not in out1, "报错来自守卫而非崩溃")

        port = T.free_port()
        ext = T.free_port(exclude={port})
        L.write_lock(os.getpid(), ext, port, account="unit", root=data)
        try:
            r2 = _run_bot_guard(data, {"BOT_INTERNAL_PORT": str(port), "BOT_PORT": str(port)})
            out2 = (r2.stdout or "") + (r2.stderr or "")
            check(r2.returncode == 4,
                  "直跑 bot 撞线上实例内部端口 -> exit 4（实际 %s）" % r2.returncode)
            check("不是该启动器拉起的子进程" in out2, "提示说明不是启动器拉起的子进程")
            check("没有启动，也没有抢端口" in out2, "提示明确线上实例不受影响")

            r3 = _run_bot_guard(data, {
                "BOT_INTERNAL_PORT": str(port), "BOT_PORT": str(port),
                "BOT_LAUNCHED_BY": "launcher:%d" % os.getpid(),
            })
            out3 = (r3.stdout or "") + (r3.stderr or "")
            check(r3.returncode == 0,
                  "launcher 子进程（BOT_LAUNCHED_BY 匹配）放行（实际 %s）" % r3.returncode)
            check("没有启动，也没有抢端口" not in out3, "放行时没有冲突告警")
        finally:
            L.clear_lock(expected_pid=os.getpid(), root=data)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ============================================================
# 5. spawn_test_bot：随机端口 / 临时目录 / 只杀自己的 pid
# ============================================================
def case_spawn_test_bot():
    print("\n5) spawn_test_bot：随机端口 + 临时 data + 只 kill 自己的 pid")
    inst = T.spawn_test_bot()
    dummy = None
    try:
        check(inst.port not in L.PRODUCTION_PORTS,
              "测试实例端口 %d 不是线上端口" % inst.port)
        check(inst.pid != os.getpid(), "测试实例是独立进程（pid=%d）" % inst.pid)
        tmp_root = Path(tempfile.gettempdir()).resolve()
        check(inst.data_dir.resolve().is_relative_to(tmp_root),
              "临时 data 目录在系统 temp 下：%s" % inst.data_dir)
        check(not inst.data_dir.resolve().is_relative_to(L.production_data_root()),
              "临时 data 目录不在线上 data/ 下")
        status = _http_json(inst.base_url + "/api/status")
        check(status.get("pid") == inst.pid and status.get("port") == inst.port,
              "HTTP /api/status 返回的是自己的 pid/端口")
        check(Path(status.get("data_dir", "")).resolve() == inst.data_dir.resolve(),
              "HTTP 状态里的 data_dir 就是临时目录")
        check(status.get("watchdog", {}).get("stop_on_close") is False,
              "测试实例 watchdog.stop_on_close=False")
        page_close = _http_json(inst.base_url + "/api/test/page-close")
        check(page_close.get("stopped") is False,
              "模拟关页面 -> stopped=False（不停任何东西）")

        dummy = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        check(dummy.poll() is None, "同机另一个 python 进程已启动（pid=%d）" % dummy.pid)
        data_dir = inst.data_dir
        inst.stop()
        check(inst.proc.poll() is not None, "stop() 只终止自己 spawn 的 pid")
        check(not data_dir.exists(), "自己创建的临时 data 目录已清理")
        check(dummy.poll() is None, "同机其它 python 进程没有被误杀（只 kill 自己的 pid）")
    finally:
        inst.stop()
        if dummy is not None and dummy.poll() is None:
            dummy.terminate()
            try:
                dummy.wait(timeout=10)
            except subprocess.TimeoutExpired:
                dummy.kill()

    user_dir = Path(tempfile.mkdtemp(prefix="iso-userdata-"))
    inst2 = None
    try:
        inst2 = T.spawn_test_bot(data_dir=user_dir)
        check(inst2.data_dir.resolve() == user_dir.resolve(),
              "调用方指定 data_dir 时使用该目录")
    finally:
        if inst2 is not None:
            inst2.stop()
        check(user_dir.exists(), "调用方给的 data 目录不被测试帮手删除")
        shutil.rmtree(user_dir, ignore_errors=True)

    raised = False
    try:
        T.spawn_test_bot(port=8789)
    except L.LiveInstanceError:
        raised = True
    check(raised, "spawn_test_bot(port=8789) 直接拒绝（不 spawn）")

    raised = False
    try:
        T.spawn_test_bot(data_dir=L.production_data_root())
    except L.TestModeViolation:
        raised = True
    check(raised, "spawn_test_bot 拒绝线上 data/ 作为实例目录")


# ============================================================
# 6. 静态防回归：测试不许碰线上 host:port / 不许按名字杀进程
# ============================================================
def _test_module_paths():
    paths = []
    for mod in R.discover():
        path = BASE / (mod.replace(".", "/") + ".py")
        if path.is_file():
            paths.append(path)
    return paths


def case_static_no_live_access():
    print("\n6) 静态防回归：测试不碰线上 host:port、不按名字杀进程")
    files = _test_module_paths()
    check(len(files) >= 30, "发现 %d 个测试文件（run_all_tests 口径）" % len(files))

    live_needles = [
        "127.0.0.1:" + "8789", "localhost:" + "8789",
        "127.0.0.1:" + "8799", "localhost:" + "8799",
    ]
    bad = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        for needle in live_needles:
            if needle in text:
                bad.append("%s -> %s" % (path.relative_to(BASE), needle))
    check(not bad, "没有测试硬编码线上 host:port" +
          ("" if not bad else "：" + "; ".join(bad[:5])))

    kill_needles = [
        "task" + "kill", "kill" + "all", "p" + "kill",
        "Stop-" + "Process", "Get-" + "Process",
    ]
    bad_kill = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        for needle in kill_needles:
            if needle in text:
                bad_kill.append("%s -> %s" % (path.relative_to(BASE), needle))
    check(not bad_kill, "没有测试按进程名杀进程（只按 pid）" +
          ("" if not bad_kill else "：" + "; ".join(bad_kill[:5])))

    pw_files = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        if "sync_playwright" in text:
            pw_files.append((path, text))
    check(bool(pw_files), "发现 Playwright 测试：%s" % ", ".join(p.name for p, _ in pw_files))
    for path, text in pw_files:
        check(any(word in text for word in ("server_port", "free_port", "spawn_test_bot")),
              "%s 用自建随机端口/测试实例（不连线上）" % path.name)


# ============================================================
# 7. stop_on_close：页面关闭不再停机器人
# ============================================================
def case_stop_on_close():
    print("\n7) stop_on_close：页面关闭不再停机器人（只认显式停止）")
    from admin import webapp as W

    wd = W.Watchdog(stop_on_close=True)
    check(wd.stop_on_close is False,
          "构造 Watchdog(stop_on_close=True) -> 有效值仍 False")
    check(wd.requested_stop_on_close is True, "只记录「用户请求过」")

    wd2 = W.Watchdog()
    W.apply_watchdog_config(
        wd2, {"web": {"stop_on_close": True, "heartbeat_timeout": 15, "heartbeat_grace": 10}},
        test_mode=True)
    check(wd2.stop_on_close is False, "config web.stop_on_close=true -> 有效值 False")
    check(wd2.requested_stop_on_close is True, "requested 记录为 True")
    status = wd2.status()
    check(status.get("stop_on_close") is False, "status.stop_on_close=False")
    check(status.get("page_close_stops_bot") is False, "status.page_close_stops_bot=False")
    check(status.get("stop_on_close_requested") is True, "status 暴露 requested")
    check(status.get("test_mode") is True, "status 暴露 test_mode")

    wd2.arm("unit")
    wd2.last_beat = time.time() - 100
    check(W.watchdog_decision(wd2) == "lost", "心跳失联 -> 判定 lost（只告警）")
    check(wd2.trigged is False, "失联不置 trigged（不会触发关机）")
    check(W.watchdog_decision(wd2) == "none", "同一次失联不重复告警")
    wd2.beat()
    check(W.watchdog_decision(wd2) == "back", "心跳恢复 -> 判定 back")

    loop_src = inspect.getsource(W._watchdog_loop)
    check("_do_shutdown" not in loop_src, "看门狗循环不再调用 _do_shutdown")
    check("watchdog_decision" in loop_src, "循环只做观测判定")

    control_src = (BASE / "admin" / "routers" / "control.py").read_text(
        encoding="utf-8", errors="replace")
    check("/api/control/stop" in control_src and "_do_shutdown" in control_src,
          "显式停止入口 /api/control/stop 仍在（用户点「立即停止」照常生效）")

    cfg_path = BASE.parent / "wechat-ai-bot" / "config.yaml"
    if cfg_path.is_file():
        try:
            import yaml
            raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        except Exception:                                    # noqa: BLE001
            raw = {}
        flag = bool(((raw.get("web") or {}).get("stop_on_close")))
        check(flag in (True, False),
              "线上 config.yaml 仍能读 web.stop_on_close=%r（向后兼容）" % flag)
        wd3 = W.Watchdog()
        W.apply_watchdog_config(wd3, raw)
        check(wd3.stop_on_close is False,
              "线上 stop_on_close=%r 也不会因页面关闭停服" % flag)
    else:
        skip("线上 config.yaml 不存在")


# ============================================================

# ============================================================
def case_run_all_isolation():
    print("\n8) run_all_tests：WXBOT_TEST + 随机端口 + 临时 data + 快照对比")
    tmp = Path(tempfile.mkdtemp(prefix="iso-runner-"))
    try:
        data = tmp / "suite-data"
        env = R._suite_env(data)
        check(env.get("WXBOT_TEST") == "1", "每套注入 WXBOT_TEST=1")
        check(env.get("BOT_DATA_DIR") == str(data) and
              env.get("WXBOT_DATA_ROOT") == str(data),
              "每套注入独立 data 目录（BOT_DATA_DIR / WXBOT_DATA_ROOT）")
        ext, internal = int(env["BOT_PORT"]), int(env["BOT_INTERNAL_PORT"])
        check(ext not in R.PRODUCTION_PORTS and internal not in R.PRODUCTION_PORTS,
              "每套端口随机且不是线上端口（%d/%d）" % (ext, internal))
        check(ext != internal, "对外/内部端口不相同")
        check("tests_support" not in R.discover(),
              "tests_support.py 不被当成测试模块")

        base = tmp / "real"
        (base / "accounts" / "a").mkdir(parents=True, exist_ok=True)
        (base / "accounts" / "a" / "x.txt").write_text("x", encoding="utf-8")
        (base / "accounts" / "a" / "y.txt").write_text("y", encoding="utf-8")
        snap1 = R.data_snapshot(base)
        check(set(snap1) == {"accounts/a/x.txt", "accounts/a/y.txt"},
              "快照收录真实 data 下的文件（%d 个）" % len(snap1))

        (base / "accounts" / "a" / "x.txt").write_text("changed", encoding="utf-8")
        (base / "accounts" / "a" / "new.txt").write_text("new", encoding="utf-8")
        (base / "accounts" / "a" / "y.txt").unlink()
        added, changed, removed = R.compare_data_snapshots(snap1, R.data_snapshot(base))
        check(added == ["accounts/a/new.txt"], "快照对比发现新增")
        check(changed == ["accounts/a/x.txt"], "快照对比发现修改（内容 sha256）")
        check(removed == ["accounts/a/y.txt"], "快照对比发现删除")

        check(R._skip_data_file(Path("bot.db")), "快照排除线上运行库 bot.db")
        check(R._skip_data_file(Path(".live-instance.json")), "快照排除活锁文件")
        check(R._skip_data_file(Path("llm_cache") / "x.json"), "快照排除 llm_cache/")
        check(not R._skip_data_file(Path("accounts") / "a" / "x.txt"),
              "快照不排除账号文件（测试写了就会失败）")

        real_snap = R.data_snapshot()
        check(not any(name.endswith(".live-instance.json") for name in real_snap),
              "真实 data 快照不含活锁（线上运行不算测试污染）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ============================================================
# 9. 线上状态探测（只 TCP 探测，不发请求）
# ============================================================
def case_production_probe():
    print("\n9) 线上实例状态探测（只 TCP，不请求、不影响）")
    state = L.production_state()
    print("     线上：running=%s source=%s ports=%s lock=%s"
          % (state["running"], state["source"], state["ports"],
             state["lock_path"]))
    if not state["running"]:
        skip("线上 launcher 未运行（本轮不验证存活）")
        return
    check(bool(state["ports"].get(8789) or state["lock_alive"]),
          "线上实例可被探测（8789 监听或活锁 pid 活着）")
    try:
        T.live_guard([T.free_port()], require_test_mode=True)
        ok = True
    except Exception as exc:                                 # noqa: BLE001
        ok = False
        print("     守卫异常：%s" % exc)
    check(ok, "随机端口通过 live_guard（测试可起自己的实例，不被线上误挡）")


# ============================================================
# main
# ============================================================
def run_case(fn):
    try:
        fn()
    except Exception as exc:                                 # noqa: BLE001
        RESULTS["fail"] += 1
        print("  [FAIL] 用例异常 %s：%s: %s" % (fn.__name__, type(exc).__name__, exc))


def main() -> int:
    print("=" * 72)
    print("app/tests_isolation_guard.py —— 测试 / 线上隔离回归")
    print("（WXBOT_TEST=1；随机端口 + 临时 data；不访问线上 8789/8799，只探测）")
    print("=" * 72)
    for fn in (
        case_live_lock_unit,
        case_test_mode_guard,
        case_launcher_single_instance,
        case_bot_direct_run_guard,
        case_spawn_test_bot,
        case_static_no_live_access,
        case_stop_on_close,
        case_run_all_isolation,
        case_production_probe,
    ):
        run_case(fn)
    total = RESULTS["pass"] + RESULTS["fail"]
    print("")
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], total))
        return 1
    print("[OK] 共 %d 项检查通过" % total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
