# -*- coding: utf-8 -*-

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

V2_ROOT = Path(__file__).resolve().parent
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

# 测试帮手被 import 即进入测试模式（防止子代理手工跑单套时忘了设 WXBOT_TEST）
os.environ.setdefault("WXBOT_TEST", "1")

from app import live_instance as _live          # noqa: E402

PRODUCTION_PORTS = _live.PRODUCTION_PORTS
LiveInstanceError = _live.LiveInstanceError
TestModeViolation = _live.TestModeViolation
is_test_mode = _live.is_test_mode
production_data_root = _live.production_data_root


# 前端静态契约的读取帮手在 web_bundle.py（纯标准库、无重依赖）——这里只做兼容 re-export。
from web_bundle import (web_asset_paths, web_js_files, web_css_files,  # noqa: F401,E402
                        web_js_text, web_css_text)


# ============================================================
# 端口 / 守卫
# ============================================================
def free_port(exclude=()) -> int:
    """随机空闲端口（永远不返回线上端口）。"""
    exclude = {int(p) for p in exclude}
    for _ in range(200):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        finally:
            sock.close()
        if port in PRODUCTION_PORTS or port in exclude:
            continue
        return port
    raise RuntimeError("拿不到空闲端口（200 次都撞上线上端口/被排除端口）")


def live_guard(ports=(), *, require_test_mode: bool = True) -> dict:
    """断言测试端口不碰线上实例（见 app.live_instance.live_guard）。"""
    return _live.live_guard(ports, require_test_mode=require_test_mode)


def assert_not_live_port(port) -> None:
    """单端口守卫：线上端口直接抛 LiveInstanceError。"""
    live_guard([port], require_test_mode=False)


def _inside(path: Path, parent: Path) -> bool:
    try:
        Path(path).resolve().relative_to(Path(parent).resolve())
        return True
    except (ValueError, OSError):
        return False


# ============================================================
# 测试实例（spawn / 停止）
# ============================================================
class TestInstance:
    """一个自己 spawn 的测试实例：记录 pid/端口/临时目录，只 kill 自己这个 pid。"""

    def __init__(self, proc, port: int, data_dir: Path, own_data_dir: bool,
                 log_path: Path):
        self.proc = proc
        self.pid = int(proc.pid)
        self.port = int(port)
        self.data_dir = Path(data_dir)
        self.own_data_dir = bool(own_data_dir)
        self.log_path = Path(log_path)
        self._stopped = False

    @property
    def base_url(self) -> str:
        return "http://127.0.0.1:%d" % self.port

    def is_alive(self) -> bool:
        return (not self._stopped) and self.proc.poll() is None

    def log_text(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def stop(self, timeout: float = 10.0) -> None:
        """只终止本实例 spawn 的那个 pid（绝不按名字杀进程）。"""
        if self._stopped:
            return
        self._stopped = True
        if self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    pass
            except Exception:                                # noqa: BLE001 - 已退出/句柄异常
                pass
        if self.own_data_dir:
            shutil.rmtree(self.data_dir, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False

    def __repr__(self) -> str:
        return "TestInstance(pid=%d, port=%d, data_dir=%r)" % (
            self.pid, self.port, str(self.data_dir))


def _http_json(url: str, timeout: float = 1.0):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _wait_until(predicate, timeout: float) -> bool:
    deadline = time.time() + float(timeout)
    while time.time() < deadline:
        try:
            if predicate():
                return True
        except Exception:                                    # noqa: BLE001 - 还没起来
            pass
        time.sleep(0.1)
    return False


def spawn_test_bot(*, port=None, data_dir=None, script=None, timeout: float = 25.0,
                   env_extra=None) -> TestInstance:
    """起一个**自己的**测试实例：随机端口 + 临时 data 目录 + 只 kill 自己的 pid。

    · port 省略时用 free_port()；
    · data_dir 省略时用 tempfile.mkdtemp()（stop() 时删除；调用方给的不删）；
    · 默认用本文件的 --serve 模式（轻量 HTTP 测试实例，不连微信）。
    """
    if not is_test_mode():
        raise TestModeViolation("spawn_test_bot 必须在 WXBOT_TEST=1 下使用")
    port = int(port) if port else free_port()
    live_guard([port], require_test_mode=True)
    own_data = data_dir is None
    data_dir = Path(data_dir) if data_dir is not None else Path(
        tempfile.mkdtemp(prefix="wxbot-test-instance-"))
    data_dir.mkdir(parents=True, exist_ok=True)
    if _inside(data_dir, production_data_root()):
        raise TestModeViolation("测试实例的数据目录不能是线上 data/：%s" % data_dir)

    env = dict(os.environ)
    env.update({
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "WXBOT_TEST": "1",
        "BOT_PORT": str(port),
        "BOT_INTERNAL_PORT": str(port),
        "BOT_DATA_DIR": str(data_dir),
        "WXBOT_DATA_ROOT": str(data_dir),
    })
    if env_extra:
        env.update({str(k): str(v) for k, v in env_extra.items()})

    script_path = Path(script) if script else Path(__file__).resolve()
    args = [sys.executable, str(script_path)]
    if not script:
        args += ["--serve", "--port", str(port), "--data-dir", str(data_dir)]
    log_path = data_dir / "test-instance.log"
    log_fh = open(log_path, "ab")
    try:
        proc = subprocess.Popen(
            args, cwd=str(V2_ROOT), env=env,
            stdout=log_fh, stderr=subprocess.STDOUT,
        )
    finally:
        log_fh.close()

    inst = TestInstance(proc, port, data_dir, own_data, log_path)
    ready = _wait_until(
        lambda: (_http_json(inst.base_url + "/api/status").get("pid") == inst.pid),
        timeout)
    if not ready:
        tail = inst.log_text().strip().splitlines()[-8:]
        inst.stop()
        raise RuntimeError(
            "测试实例 %.1f 秒内没就绪（port=%d, pid=%s）\n%s"
            % (timeout, port, proc.pid, "\n".join(tail))
        )
    return inst


# ============================================================

# ============================================================
def _make_handler(port: int, data_dir: str):
    class Handler(BaseHTTPRequestHandler):
        server_version = "wxbot-test-instance/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):                   # noqa: A003
            sys.stdout.write("[test-instance] " + (fmt % args) + "\n")
            sys.stdout.flush()

        def _send(self, obj, code: int = 200, ctype: str = "application/json; charset=utf-8"):
            body = obj if isinstance(obj, bytes) else json.dumps(
                obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _read_body(self) -> bytes:
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            return self.rfile.read(n) if n > 0 else b""

        def _path(self) -> str:
            return self.path.split("?", 1)[0]

        def do_GET(self):                                    # noqa: N802
            path = self._path()
            if path == "/api/status":
                self._send({
                    "ok": True,
                    "test_instance": True,
                    "dry": True,
                    "pid": os.getpid(),
                    "port": port,
                    "data_dir": data_dir,
                    "watchdog": {
                        "stop_on_close": False,
                        "page_close_stops_bot": False,
                        "test_mode": True,
                    },
                })
            elif path == "/api/echo":
                self._send({"ok": True, "method": "GET", "path": self.path,
                            "headers": dict(self.headers)})
            elif path == "/api/test/page-close":
                # 模拟 Playwright 关页面：新语义下**不应**停任何东西
                self._send({"ok": True, "stopped": False,
                            "message": "页面关闭不再停机器人（stop_on_close 已弃用）"})
            elif path in ("/", "/index.html"):
                self._send(
                    "<!doctype html><html><head><meta charset='utf-8'>"
                    "<title>wxbot test instance</title></head>"
                    "<body><h1>wxbot test instance</h1>"
                    "<p>pid=%d port=%d</p></body></html>" % (os.getpid(), port),
                    ctype="text/html; charset=utf-8")
            else:
                self._send({"ok": True, "path": self.path})

        def do_POST(self):                                   # noqa: N802
            path = self._path()
            body = self._read_body()
            if path == "/api/heartbeat":
                self._send({"ok": True, "watchdog": {
                    "stop_on_close": False, "page_close_stops_bot": False}})
            elif path == "/api/echo":
                self._send({"ok": True, "method": "POST", "path": self.path,
                            "body": body.decode("utf-8", "replace")})
            else:
                self._send({"ok": True, "path": self.path})

    return Handler


def _serve(port: int, data_dir: str) -> int:
    if int(port) in PRODUCTION_PORTS:
        print("[X] 测试实例拒绝线上端口 %d" % int(port))
        return 5
    server = ThreadingHTTPServer(("127.0.0.1", int(port)), _make_handler(int(port), data_dir))
    print("TEST_INSTANCE_READY port=%d pid=%d data_dir=%s"
          % (int(port), os.getpid(), data_dir), flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="wxbot 测试实例（--serve 模式）")
    parser.add_argument("--serve", action="store_true", help="作为轻量测试实例运行")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--data-dir", default="")
    args = parser.parse_args(argv)
    if not args.serve:
        parser.print_help()
        return 2
    if not args.port:
        print("[X] --serve 必须给 --port")
        return 2
    data_dir = args.data_dir or tempfile.mkdtemp(prefix="wxbot-test-instance-")
    return _serve(args.port, data_dir)


if __name__ == "__main__":
    raise SystemExit(_main())
