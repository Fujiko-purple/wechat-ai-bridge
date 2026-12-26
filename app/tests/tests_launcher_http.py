# -*- coding: utf-8 -*-

import http.client
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from app import launcher as L                                    # noqa: E402

DRY_BOT = BASE / "scripts" / "launcher_dry_bot.py"
RESULTS = {"pass": 0, "fail": 0}


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def free_port() -> int:
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def wait_until(fn, timeout: float = 20.0, interval: float = 0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            value = fn()
        except Exception:                                      # noqa: BLE001
            value = None
        if value:
            return value
        time.sleep(interval)
    return None


def http_req(port, method, path, body=None, headers=None, timeout=15.0):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    hdrs = {"Accept": "*/*"}
    if headers:
        hdrs.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
        hdrs["Content-Length"] = str(len(data))
    try:
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, dict(resp.getheaders()), raw
    finally:
        conn.close()


def get_json(port, path, **kw):
    code, _headers, raw = http_req(port, "GET", path, **kw)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        data = None
    return code, data, raw


def wait_status(port, pred, timeout=25.0):
    def _probe():
        try:
            code, data, _ = get_json(port, "/api/launcher/status", timeout=5.0)
        except Exception:                                      # noqa: BLE001
            return None
        if code != 200 or not isinstance(data, dict):
            return None
        return data if pred(data) else None
    return wait_until(_probe, timeout=timeout)


# ------------------------------------------------------------------ 用例外
def case_self_check_and_env():
    print("\n1) self_check 内部端口 / 端口环境变量口径")
    tmp = Path(tempfile.mkdtemp(prefix="wxbot_launcher_http_cfg_"))
    sock = socket.socket()
    try:
        ok, lines = L.self_check(root=BASE, marker_path=tmp / "m.json",
                                 log_dir=tmp / "logs", port=free_port(),
                                 internal_port=free_port(), python=sys.executable)
        check(ok is True, "对外/内部端口都空闲 -> 自检通过")
        check(any("bot 内部端口" in line for line in lines), "自检输出内部端口检查")

        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        busy = int(sock.getsockname()[1])
        ok2, lines2 = L.self_check(root=BASE, marker_path=tmp / "m.json",
                                   log_dir=tmp / "logs", port=free_port(),
                                   internal_port=busy, python=sys.executable)
        check(ok2 is False, "内部端口被占用 -> 自检不通过")
        check(any("内部端口" in line and "占用" in line for line in lines2),
              "自检说明是内部端口被占用")

        old_launcher = os.environ.get("BOT_PORT")
        old_internal = os.environ.get("BOT_INTERNAL_PORT")
        try:
            os.environ["BOT_PORT"] = "19001"
            os.environ["BOT_INTERNAL_PORT"] = "19002"
            check(L.read_launcher_port() == 19001, "BOT_PORT 覆盖启动器对外端口")
            check(L.read_internal_port() == 19002, "BOT_INTERNAL_PORT 覆盖 bot 内部端口")
            os.environ["BOT_PORT"] = "not-a-port"
            check(L.read_launcher_port(8789) == 8789, "非法 BOT_PORT 回默认 8789")
            os.environ.pop("BOT_INTERNAL_PORT", None)
            check(L.read_internal_port() == 18799, "BOT_INTERNAL_PORT 缺省回 18799")
        finally:
            if old_launcher is None:
                os.environ.pop("BOT_PORT", None)
            else:
                os.environ["BOT_PORT"] = old_launcher
            if old_internal is None:
                os.environ.pop("BOT_INTERNAL_PORT", None)
            else:
                os.environ["BOT_INTERNAL_PORT"] = old_internal
    finally:
        try:
            sock.close()
        except OSError:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


def case_http_control():
    print("\n2) 启动器 HTTP：静态页 / status / start 幂等 / 代理 / SSE / stop / restart / 安全")
    tmp = Path(tempfile.mkdtemp(prefix="wxbot_launcher_http_"))
    ext, intp = free_port(), free_port()
    launcher = None
    thread = None
    try:
        check(DRY_BOT.is_file(), "假 bot 脚本存在（scripts/launcher_dry_bot.py）")
        launcher = L.Launcher(
            python=sys.executable,
            child_argv=[sys.executable, str(DRY_BOT)],
            root=BASE,
            marker_path=tmp / "marker.json",
            log_dir=tmp / "logs",
            poll_interval=0.05,
            stop_timeout=5.0,
            backoff_base=0.2,
            backoff_max=0.5,
            max_restarts=2,
            stable_after=3600.0,
            console_log=False,
            external_port=ext,
            internal_port=intp,
            http_autostart=False,
            open_browser=False,
        )
        thread = threading.Thread(target=launcher.run, name="launcher-http-test", daemon=True)
        thread.start()

        ready = wait_until(lambda: True if L.port_in_use(ext) else None, timeout=30.0)
        check(ready is True, "启动器 HTTP 端口已监听")

        # ---- 静态页（bot 没起也要能打开）
        code, _h, raw = http_req(ext, "GET", "/")
        check(code == 200, "GET / -> 200（页面由启动器直出）")
        check("微信群 AI 机器人".encode("utf-8") in raw, "首页是真实的 index.html")
        # 2026-10-19 审计 LOW-2：launcher 入口也要注入资产版本（不只 webapp）
        check(b"?v=" in raw and b'name="asset-version"' in raw,
              "首页注入 ?v= 与 asset-version meta（launcher 直出也生效）")
        # 2026-10-19（结构重构）：前端拆成 /js/**、/css/** —— 启动器必须**自己**直出它们
        # （否则「机器人未运行」时页面 JS/CSS 全拿不到，启动遮罩都出不来）。
        from web_bundle import web_asset_paths
        _web = BASE / "admin" / "web"
        _js = web_asset_paths(_web, "js")
        _css = web_asset_paths(_web, "css")
        check(bool(_js) and bool(_css), "index.html 引用了拆分后的 /js/**、/css/**")
        _bad = []
        for _rel, _p in (_js + _css):
            _c, _h, _raw = http_req(ext, "GET", _rel)
            if _c != 200 or _raw != _p.read_bytes():
                _bad.append(_rel)
        check(not _bad, "launcher 直出全部 js/css：%d 个 js + %d 个 css 内容一致"
              % (len(_js), len(_css)) if not _bad else "launcher 直出失败：%s" % _bad[:3])
        _c, _h, _raw = http_req(ext, "GET", "/js/../index.html")
        check(_c in (403, 404), "GET /js/../index.html 被拒绝（防目录穿越）")

        # ---- status（idle）
        code, st, _ = get_json(ext, "/api/launcher/status")
        check(code == 200 and isinstance(st, dict), "GET /api/launcher/status -> 200 JSON")
        check(st.get("state") == "idle" and st.get("running") is False,
              "初始状态 idle / running=false")
        check(st.get("bot_port") == intp and st.get("external_port") == ext,
              "status 暴露对外端口 %d / 内部端口 %d" % (ext, intp))
        check(st.get("http") is True, "status 标记 HTTP 控制台已启用")

        # ---- bot 没起：代理返回 503（前端据此显示遮罩）
        code, data, _ = get_json(ext, "/api/status", timeout=8.0)
        check(code == 503 and (data or {}).get("error") == "backend_down",
              "bot 未运行时 /api/status 代理返回 503 backend_down")

        # ---- 未知 launcher 路径不转发
        code, data, _ = get_json(ext, "/api/launcher/nope")
        check(code == 404 and (data or {}).get("error") == "not_found",
              "未知 /api/launcher/* -> 404（不转发给 bot）")

        # ---- 坏 Origin / 坏 Host
        code, _h, _ = http_req(ext, "POST", "/api/launcher/start", body={},
                               headers={"Origin": "http://evil.example"})
        check(code == 403, "POST 携带坏 Origin -> 403（防 CSRF）")
        code, _h, _ = http_req(ext, "GET", "/api/launcher/status",
                               headers={"Host": "evil.example"})
        check(code == 400, "Host 不是 127.0.0.1/localhost -> 400（防 DNS rebinding）")

        # ---- start（幂等）
        code, data, _ = http_req(ext, "POST", "/api/launcher/start", body={})
        check(code == 200, "POST /api/launcher/start -> 200")
        st = wait_status(ext, lambda s: s.get("running") and s.get("bot_port_ready"))
        check(st is not None, "start 后 status 变为 running + bot_port_ready")
        pid1 = (st or {}).get("pid")
        check(bool(pid1), "status 返回 bot pid")

        code, _h, raw = http_req(ext, "POST", "/api/launcher/start", body={})
        data = json.loads(raw.decode("utf-8"))
        check(code == 200 and data.get("already_running") is True,
              "重复 start 幂等（already_running=true）")
        check((data.get("status") or {}).get("pid") == pid1, "幂等 start 不会换 pid")

        # ---- 反向代理
        code, data, _ = get_json(ext, "/api/status")
        check(code == 200 and (data or {}).get("dry") is True,
              "代理 GET /api/status -> 200（假 bot 的 dry=true）")
        env = ((data or {}).get("env") or {})
        check(env.get("BOT_INTERNAL_PORT") == str(intp),
              "子进程 env BOT_INTERNAL_PORT=%d" % intp)
        check(env.get("BOT_PORT") is None, "子进程不再继承 BOT_PORT（不抢对外端口）")
        check(env.get("BOT_OPEN_BROWSER") == "0", "子进程 BOT_OPEN_BROWSER=0（由启动器开页面）")

        code, data, _ = get_json(ext, "/api/echo")
        check(code == 200 and (data or {}).get("method") == "GET", "代理 GET 查询/路径保留")
        code, _h, raw = http_req(ext, "POST", "/api/echo", body={"x": 1})
        echo = json.loads(raw.decode("utf-8"))
        check(code == 200 and echo.get("body") == '{"x": 1}',
              "代理 POST 请求体原样转发")

        # ---- SSE：逐条到达
        code, _h, raw = http_req(ext, "GET", "/api/stream")
        text = raw.decode("utf-8", "replace")
        check(code == 200 and "data: 1" in text and "data: done" in text,
              "代理 SSE（/api/stream）内容完整")
        check("text/event-stream" in str(_h.get("content-type", "")),
              "SSE 的 content-type 透传")

        # ---- stop：bot 退出、启动器常驻、页面仍 200
        code, _h, _ = http_req(ext, "POST", "/api/launcher/stop", body={})
        check(code == 200, "POST /api/launcher/stop -> 200")
        st = wait_status(ext, lambda s: (not s.get("running")) and s.get("state") == "idle")
        check(st is not None, "stop 后 status=idle / running=false")
        check((st or {}).get("exit_code") == 0, "优雅停止的退出码是 0")
        code, _h, raw = http_req(ext, "GET", "/")
        check(code == 200, "bot 停止后页面仍然 200（启动器常驻）")

        # ---- restart：从 idle 直接拉起 + 换 pid
        code, data, _ = http_req(ext, "POST", "/api/launcher/start", body={})
        check(code == 200, "stop 之后可以再次 start")
        st = wait_status(ext, lambda s: s.get("running") and s.get("bot_port_ready"))
        check(st is not None, "再次 start 后 running + bot_port_ready")
        pid2 = (st or {}).get("pid")
        code, _h, _ = http_req(ext, "POST", "/api/launcher/restart", body={})
        check(code == 200, "POST /api/launcher/restart -> 200")
        st = wait_status(ext, lambda s: (s.get("running") and s.get("bot_port_ready")
                                         and s.get("pid") not in (None, pid2)), timeout=30.0)
        check(st is not None, "restart 换了一个新 pid")
        code, _h, raw = http_req(ext, "GET", "/")
        check(code == 200, "restart 期间/之后页面一直可打开")

        log = ""
        try:
            log = (tmp / "logs" / "launcher.log").read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
        for needle, label in (
            ("启动器控制台已监听", "launcher.log 记录控制台监听"),
            ("收到启动请求", "launcher.log 记录启动请求"),
            ("收到停止机器人请求", "launcher.log 记录停止请求"),
            ("收到重启机器人请求", "launcher.log 记录重启请求"),
            ("启动器保持常驻", "launcher.log 记录停止后启动器常驻"),
        ):
            check(needle in log, label)
    finally:
        if launcher is not None:
            launcher.request_stop("test-cleanup")
            if thread is not None:
                thread.join(20.0)
            check(thread is None or not thread.is_alive(), "测试结束：启动器线程已退出")
            check(launcher.exit_code == 0, "测试结束：启动器退出码 0")
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                      # noqa: BLE001
            pass
    print("=" * 64)
    print("app/tests_launcher_http.py —— 启动器 HTTP 控制台 / 页面 / 代理回归")
    print("（假 bot；不启动真实机器人、不连微信、不发消息）")
    print("=" * 64)
    case_self_check_and_env()
    case_http_control()
    print()
    total = RESULTS["pass"] + RESULTS["fail"]
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], total))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
