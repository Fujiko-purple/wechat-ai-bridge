#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SKIP_DIRS = {"__pycache__", ".git", ".venv", "venv", "node_modules", "data", "logs"}
#: 不是测试、只给测试用的帮手模块（不参与「必须 [OK]」的判定）
HELPER_MODULES = {"tests_support"}
CHECK_RE = re.compile(r"共\s*(\d+)\s*项")

ACCOUNTS_DIR = ROOT / "data" / "accounts"
#: 线上端口：测试永远不许绑定（只允许 TCP 探测）
PRODUCTION_PORTS = (8789, 8799, 18789, 18799)

# 🔴 2026-12-06：data/prompts/*.jsonl 是**线上机器人每轮对话都在追加**的提示词归档

# 和 llm_cache / logs 一样必须排除，否则只要测试期间群里有人说一句话，


VOLATILE_DATA_DIRS = {"llm_cache", "logs", "prompts", "__pycache__"}
VOLATILE_DATA_NAMES = {
    ".live-instance.json", ".restart-requested.json", ".bot.lock",
    ".web-heartbeat.json", ".web-state.json",
}


def account_dirs() -> set:
    try:
        return {p.name for p in ACCOUNTS_DIR.iterdir() if p.is_dir()}
    except OSError:
        return set()


def discover() -> list:
    """扫描全部 tests_*.py，返回模块名列表（按路径排序）。"""
    mods = []
    for p in sorted(ROOT.rglob("tests_*.py")):
        rel = p.relative_to(ROOT)
        if any(part in SKIP_DIRS for part in rel.parts[:-1]):
            continue
        if rel.name.startswith("_") or rel.parts[0].startswith("."):
            continue
        if rel.stem in HELPER_MODULES:          # tests_support.py 是帮手，不是测试
            continue
        mod = ".".join(rel.with_suffix("").parts)
        mods.append(mod)
    return mods


# ============================================================
# 测试隔离：端口 / 临时数据目录
# ============================================================
def free_port(exclude=()) -> int:
    """拿一个随机空闲端口（且永远不返回线上端口）。"""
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


def _suite_env(data_dir: Path) -> dict:
    """给一套测试的隔离环境：WXBOT_TEST + 随机端口 + 独立 data 目录。"""
    ext = free_port()
    internal = free_port(exclude={ext})
    env = dict(os.environ)
    env.update({
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "WXBOT_TEST": "1",
        "BOT_PORT": str(ext),
        "BOT_INTERNAL_PORT": str(internal),
        "BOT_DATA_DIR": str(data_dir),
        "WXBOT_DATA_ROOT": str(data_dir),
    })
    return env


# ============================================================

# ============================================================
def _skip_data_file(rel: Path) -> bool:
    name = rel.name
    if rel.parts and rel.parts[0] in VOLATILE_DATA_DIRS:
        return True
    if name in VOLATILE_DATA_NAMES:
        return True
    # pool.db 由运行中的机器人 pool_sync 后台任务每 30 秒增量写（2026-10-18），
    # 不属于测试污染 —— 否则跑全量测试时线上机器人一写就被判 leak。
    if name.startswith(("bot.db", "kb_v2.db", "pool.db")):
        return True
    if name.endswith((".db-wal", ".db-shm", ".log")):
        return True
    # 2026-12-06：data/accounts/<wxid>/stickers/*.json 是**线上机器人的表情计数缓存**

    # 属于"线上运行正常写入"，不是测试污染 —— 否则防回归会随机误报（本项目已踩两次）。
    # ⚠️ 只排除这一条路径；accounts.json / accounts/* 的其它文件仍逐字节比对。
    if (len(rel.parts) >= 4 and rel.parts[0] == "accounts" and "stickers" in rel.parts
            and name.endswith(".json")):
        return True
    return False


def data_snapshot(base=None) -> dict:

    base = Path(base) if base is not None else ROOT / "data"
    snap = {}
    if not base.exists():
        return snap
    for path in base.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(base)
        if _skip_data_file(rel):
            continue
        try:
            stat = path.stat()
            digest = None
            if stat.st_size <= 4 * 1024 * 1024:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            snap[rel.as_posix()] = (int(stat.st_size), int(stat.st_mtime_ns), digest)
        except OSError:
            continue
    return snap


def compare_data_snapshots(before, after) -> tuple:
    """返回 (新增, 修改, 删除) 三个排序后的路径列表。"""
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = []
    for name in sorted(set(before) & set(after)):
        old, new = before[name], after[name]
        if old[0] != new[0]:
            changed.append(name)
        elif old[2] and new[2]:
            if old[2] != new[2]:
                changed.append(name)
        elif old[1] != new[1]:                  # 大文件没有 digest 时才比 mtime
            changed.append(name)
    return added, changed, removed


# ============================================================
# 单套运行
# ============================================================
def run_one(mod: str, timeout: int, keep_temp: bool = False) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="wxbot-suite-"))
    data_dir = tmp / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    env = _suite_env(data_dir)
    t0 = time.time()
    try:
        r = subprocess.run(
            [sys.executable, "-m", mod],
            cwd=str(ROOT), env=env, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
        out = (r.stdout or "") + (r.stderr or "")
        rc = r.returncode
        timed_out = False
    except subprocess.TimeoutExpired as e:
        out = ((e.stdout or b"").decode("utf-8", "replace") + (e.stderr or b"").decode("utf-8", "replace")) if isinstance(e.stdout, bytes) else str(e.stdout or "")
        rc = -9
        timed_out = True
    finally:
        if not keep_temp:
            shutil.rmtree(tmp, ignore_errors=True)
    elapsed = time.time() - t0
    has_ok = "[OK]" in out
    has_fail = "[FAIL]" in out
    m = CHECK_RE.search(out)
    if m:
        checks = int(m.group(1))
    else:
        # 退路：没有「共 N 项」就数 [OK] 行（去掉最后一行总结）
        lines_ok = [ln for ln in out.splitlines() if "[OK]" in ln]
        checks = max(0, len(lines_ok) - 1) if len(lines_ok) > 1 else len(lines_ok)
    passed = (rc == 0) and has_ok and not has_fail
    tail = [ln for ln in out.strip().splitlines() if ln.strip()][-3:]
    return {
        "module": mod, "rc": rc, "elapsed": elapsed,
        "checks": checks, "passed": passed,
        "timed_out": timed_out, "tail": tail, "out": out,
        "temp_dir": str(tmp) if keep_temp else None,
        "ports": (env["BOT_PORT"], env["BOT_INTERNAL_PORT"]),
    }


def main(argv=None) -> int:
    # 🔴 2026-12-02：Windows 控制台默认 GBK，而测试输出里常带 emoji（🧭 / ✅ 那种）——
    #    原来只要某套测试失败、这里打印它的尾部就会 UnicodeEncodeError，
    #    整个套件中断、后面的模块**一条都不跑**（还看不到真正失败的是哪几项）。
    #    统一改成 utf-8 + replace：打不出来的字符变问号，绝不中断汇总。
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                    # noqa: BLE001
            pass
    ap = argparse.ArgumentParser(description="v2 统一测试入口（自带线上隔离）")
    ap.add_argument("filters", nargs="*", help="只跑模块名包含这些词的（可多个）")
    ap.add_argument("--list", action="store_true", help="只列出发现的测试模块")
    ap.add_argument("-j", "--jobs", type=int, default=1, help="并行数（默认 1 串行）")
    ap.add_argument("--timeout", type=int, default=600, help="单套超时秒数")
    ap.add_argument("--fail-fast", action="store_true", help="第一个失败就停")
    ap.add_argument("-v", "--verbose", action="store_true", help="失败时打印完整输出")
    ap.add_argument("--keep-temp", action="store_true", help="保留每套的临时 data 目录")
    args = ap.parse_args(argv)

    mods = discover()
    if args.filters:
        mods = [m for m in mods if any(f.lower() in m.lower() for f in args.filters)]
    if not mods:
        print("没有发现 tests_*.py（用 --list 检查）")
        return 2
    if args.list:
        print("发现 %d 个测试模块：" % len(mods))
        for m in mods:
            print("  " + m)
        return 0

    print("=" * 78)
    print("v2 统一测试：%d 个模块（jobs=%d, timeout=%ds）" % (len(mods), args.jobs, args.timeout))
    print("测试隔离：WXBOT_TEST=1 · 每套随机端口 · 每套独立临时 data 目录 · 隔离端口与本地数据")
    print("=" * 78)

    accounts_before = account_dirs()
    data_before = data_snapshot()
    results = []
    t_all = time.time()

    def handle(res):
        results.append(res)
        mark = "OK  " if res["passed"] else "FAIL"
        line = "  [%s] %-46s %6.1fs %5d项" % (mark, res["module"], res["elapsed"], res["checks"])
        print(line, flush=True)
        if not res["passed"]:
            if args.verbose:
                print("    ---- 输出尾部 ----")
                for ln in res["out"].splitlines():
                    print("    " + ln[:200])
            else:
                print("    尾部: " + " | ".join(x[:120] for x in res["tail"]))
        if res.get("temp_dir"):
            print("    临时 data（--keep-temp 保留）：%s" % res["temp_dir"])

    if args.jobs <= 1:
        for m in mods:
            res = run_one(m, args.timeout, args.keep_temp)
            handle(res)
            if args.fail_fast and not res["passed"]:
                print("  [fail-fast] 停止后续")
                break
    else:
        with cf.ThreadPoolExecutor(max_workers=max(1, args.jobs)) as ex:
            futs = {ex.submit(run_one, m, args.timeout, args.keep_temp): m for m in mods}
            for fut in cf.as_completed(futs):
                handle(fut.result())

    elapsed = time.time() - t_all
    bad = [r for r in results if not r["passed"]]

    leaked = sorted(account_dirs() - accounts_before)
    if leaked:
        print("  [FAIL] 测试在真实 data/accounts 下留下新目录：%s" % ", ".join(leaked))
        bad.append({"module": "<data/accounts 防回归>", "rc": "leak", "timed_out": False})

    added, changed, removed = compare_data_snapshots(data_before, data_snapshot())
    if added or changed or removed:
        print("  [FAIL] 测试改动了真实 data/（只允许写临时目录）")
        if added:
            print("    新增: " + ", ".join(added[:10]) + (" ..." if len(added) > 10 else ""))
        if changed:
            print("    修改: " + ", ".join(changed[:10]) + (" ..." if len(changed) > 10 else ""))
        if removed:
            print("    删除: " + ", ".join(removed[:10]) + (" ..." if len(removed) > 10 else ""))
        bad.append({"module": "<真实 data/ 防回归>", "rc": "leak", "timed_out": False})
    total_checks = sum(r["checks"] for r in results)
    print("-" * 78)
    print("汇总：%d/%d 套通过，%d 项断言，耗时 %.1fs" % (len(results) - len(bad), len(results), total_checks, elapsed))
    if bad:
        print("失败模块：")
        for r in bad:
            print("  - %s (rc=%s%s)" % (r["module"], r["rc"], ", 超时" if r["timed_out"] else ""))
        return 1
    print("[OK] 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
