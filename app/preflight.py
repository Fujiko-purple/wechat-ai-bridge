# -*- coding: utf-8 -*-


import io
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from legacy_paths import LEGACY_ROOT, V2_ROOT

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

# ⚠️ 2026-09-20 本文件从 wechat-ai-bot/ 根目录挪到了 tools/ —— 所以 BASE_DIR
#    不能再写 Path(__file__).parent（那会变成 tools/，导致 config.yaml / .bot.lock /
#    data/bot.db 全部找不到）。这里做**两种位置都认**：在 tools/ 下就回上一级。
BASE_DIR = LEGACY_ROOT
LOCK_FILE = BASE_DIR / ".bot.lock"


def proc_running(exe: str) -> bool:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {exe}", "/NH"],
            capture_output=True, text=True, timeout=15,
        ).stdout
        return exe.lower() in out.lower()
    except Exception:
        return False


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def weflow_account() -> str:
    cfg = Path(os.environ.get("APPDATA", "")) / "weflow" / "WeFlow-config.json"
    if not cfg.exists():
        return ""
    try:
        return (json.loads(cfg.read_text(encoding="utf-8")).get("myWxid") or "").strip()
    except Exception:
        return ""


def bot_pid() -> int:
    if not LOCK_FILE.exists():
        return 0
    try:
        return int(LOCK_FILE.read_text().strip())
    except Exception:
        return 0


def pid_alive(pid: int) -> bool:
    """PID 是否**就是我们的机器人**。

    ⚠️ 踩过的坑：以前只查「这个 PID 还在不在」——
    结果 PID 被系统回收给别的进程后，会误报「机器人已在运行」，
    但网页其实是死的、机器人也没在跑。所以必须核对命令行。
    """
    if not pid:
        return False
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter \"ProcessId={pid}\").CommandLine"],
            capture_output=True, text=True, timeout=20,
        ).stdout or ""
        return "bot.py" in out
    except Exception:
        return False


def web_alive(port: int) -> bool:
    """管理页面是否真的在响应（光看进程活着不够）"""
    try:
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=4) as r:
            return r.status == 200
    except Exception:
        return False


def main() -> int:
    try:
        import yaml
        cfg = yaml.safe_load((BASE_DIR / "config.yaml").read_text(encoding="utf-8"))
    except Exception as e:
        print(f"  [X] 读不到 config.yaml：{e}")
        return 1

    bot = cfg.get("bot", {})
    expected = (bot.get("expected_wxid") or "").strip()
    groups = bot.get("groups") or []
    if not groups and bot.get("group_id"):
        groups = [{"id": bot["group_id"], "label": "默认群", "sandbox": False}]

    print("  " + "-" * 44)
    print("   启动前自检")
    print("  " + "-" * 44)

    problems: list[str] = []

    # 🔴 2026-10-05：**未定义名的静态检查**（pyflakes，只挑 undefined）。

    #    网页新增知识 500、收录日志 500；集成测试能抓到，但那是**提交之后**才知道。
    #    这里提前拦一道（装了 pyflakes 才跑；没装就跳过 —— 不因为缺个开发依赖就把启动卡住）。
    try:
        import subprocess
        _files = [str(BASE_DIR / f) for f in ("store.py", "learn.py", "brain.py", "bot.py", "webapp.py")]
        _r = subprocess.run([sys.executable, "-m", "pyflakes", *_files],
                            capture_output=True, text=True, timeout=60)
        _bad = [ln for ln in (_r.stdout or "").splitlines() if "undefined name" in ln]
        if _bad:
            print("  ⚠️ pyflakes 发现未定义名（这类错**只在运行时炸**，务必先修）：")
            for ln in _bad[:6]:
                print("     " + ln.strip())
            problems.append("未定义名 %d 处（见上）" % len(_bad))
        else:
            print("  静态检查：没有未定义名（pyflakes）")
    except FileNotFoundError:
        print("  静态检查：跳过（没装 pyflakes：pip install pyflakes）")
    except Exception as e:                   # noqa: BLE001
        print(f"  静态检查：跳过（{type(e).__name__}: {e}）")

    # ---- 机器人是否已在跑 ----
    web_port = int((cfg.get("web") or {}).get("port", 8787))
    pid = bot_pid()
    if pid_alive(pid):
        if web_alive(web_port):
            print(f"  [*] 机器人      已在运行（PID={pid}），管理页面正常")
            print()
            print("  机器人已经在跑了，不用重复启动。")
            print(f"  管理页面：http://127.0.0.1:{web_port}")
            print("  要停止：在管理页面点【停止机器人】。")
            return 2
        # 进程活着但网页死了 —— 半死状态，必须重启
        print(f"  [!] 机器人      进程在（PID={pid}）但管理页面没响应 —— 卡住了")
        print()
        print("  " + "=" * 52)
        print("  [!] 发现一个卡住的机器人实例：")
        print(f"      进程 {pid} 还活着，但管理页面 http://127.0.0.1:{web_port} 没响应。")
        print("      这通常是启动过程中被打断（比如代码正在改、或外部服务抖了一下）。")
        print()
        print("      处理：先手动结束那个进程，再重新双击本程序。")
        print(f"        任务管理器 -> 找 pythonw.exe / python.exe -> 结束进程 {pid}")
        print(f"        或者在本窗口敲：  taskkill /PID {pid} /F")
        print("  " + "=" * 52)
        return 1
    if pid:
        print(f"  [ ] 机器人      未运行（锁文件 PID={pid} 已失效，会清掉）")
    else:
        print("  [ ] 机器人      未运行")

    # ---- 微信 ----
    wx = proc_running("Weixin.exe")
    print(f"  [{'*' if wx else ' '}] 微信        {'运行中' if wx else '未运行'}")
    if not wx:
        problems.append("微信没有运行。请先打开微信，确认登录的是指定的测试账号。")

    # ---- WeFlow ----
    wf = proc_running("WeFlow.exe")
    print(f"  [{'*' if wf else ' '}] WeFlow      {'运行中' if wf else '未运行'}")
    if not wf:
        problems.append("WeFlow 没有运行。先启动它（本脚本不会自动拉起，避免误开）。")

    # ---- 端口 ----
    for label, port, why in (
        ("WeFlow 5031", 5031, "WeFlow 的接口没起来，机器人读不到群消息。"),
        ("hook 30001", 30001, "hook 没监听，通常是微信还没登录或 version.dll 没加载 —— 请先在微信里点『进入微信』。"),
    ):
        ok = port_open(port)
        print(f"  [{'*' if ok else ' '}] {label:<11} {'监听中' if ok else '未监听'}")
        if not ok:
            problems.append(why)

    # ---- AI 端点：**不显示、不探测**（2026-10-04 用户：「没必要留一行监视厂商的…只有用的时候出问题才知道」）----
    #      只管自己这条链路（WeFlow 读 / hook 发）；厂商挂没挂由故障转移链在**真用时**兜，换家也不用改这里。

    # ---- WeFlow 读的是哪个账号（这个最关键）----
    acc = weflow_account()
    print(f"  [ ] WeFlow 账号  {acc or '（读不到）'}")
    if not acc:
        problems.append("读不到 WeFlow 正在用的账号，无法确认是不是小号。")
    elif expected and not acc.startswith(expected):
        problems.append(
            f"WeFlow 现在读的是【{acc}】，不是机器人小号【{expected}】。\n"
            f"      微信登录哪个号，hook 就以哪个号发消息 —— 必须切回小号再启动。\n"
            f"      在 WeFlow 里切换账号到「示例名」。"
        )

    # ---- 群配置 ----
    # 这里只是启动前的静态检查（还没有读通道），显示配置 label（缺省回退群 ID）；

    print()
    print("  要盯的群（配置别名，启动后显示微信真实群名）：")
    for g in groups:
        tag = "🧪" if g.get("sandbox") else "🏠"
        print(f"     {tag}  {g.get('label') or g.get('id') or ''}  {g.get('id')}")

    db = BASE_DIR / (cfg.get("store", {}).get("db_path") or "data/bot.db")
    print(f"  记忆库：{db}")
    if db.exists():
        print(f"     {db.stat().st_size / 1024 / 1024:.1f} MB")


    # 🔴 2026-10-04：**装配级冒烟** —— routers/_shared 在 import 时会校验「别名单里的名字在 webapp 里都存在」。

    #    （8787 起不来、管理台全挂）。把这类「装配期才暴露」的问题拦在启动前。
    try:
        if str(V2_ROOT) not in sys.path:
            sys.path.insert(0, str(V2_ROOT))
        from admin import webapp  # noqa: F401
        from admin.routers import _shared  # noqa: F401  （import 即校验别名齐全）
        print("  管理台装配：OK（webapp + routers 别名齐全）")
    except Exception as e:                   # noqa: BLE001
        problems.append(f"管理台装配失败（{type(e).__name__}: {e}）—— 启动后 8787 会起不来")

    print()
    if problems:
        print("  " + "=" * 52)
        print("  [X] 还有问题，先别启动：")
        for i, p in enumerate(problems, 1):
            print(f"     {i}. {p}")
        print("  " + "=" * 52)
        return 1

    print("  [OK] 一切就绪，可以启动。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
