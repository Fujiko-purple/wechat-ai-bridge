# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
SCRIPT = BASE / "scripts" / "e2e_hot_switch.py"

RESULTS = {"pass": 0, "fail": 0}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def _run(args, timeout=120):
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("BOT_USE_SELECTED", None)
    env.pop("BOT_ACCOUNT", None)
    return subprocess.run(
        [sys.executable, str(SCRIPT)] + list(args),
        cwd=str(BASE), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )


def main():
    print("=" * 72)
    print("阶段 6 热切验收脚本回归：dry-run / available / 工具注册表不变量")
    print("=" * 72)

    print("\n1) 脚本存在 / --help")
    ok(SCRIPT.is_file(), "scripts/e2e_hot_switch.py 存在")
    src = SCRIPT.read_text(encoding="utf-8")
    ok("_hot_switch_report" in src, "脚本真的读 bot._hot_switch_report()")
    ok("hot_switch(" in src and "old_runtimes=[old_rt]" in src,
       "脚本真的调 art.hot_switch(old_runtimes=...)")
    ok("fingerprint" in src and "tool_registry" in src,
       "脚本断言工具注册表指纹（D4）")
    r = _run(["--help"], timeout=60)
    ok(r.returncode == 0 and "dry-run" in (r.stdout or ""),
       "--help 退出 0 且说明 dry-run")
    ok("--real" in (r.stdout or ""), "--help 列出 --real（并说明本阶段拒绝）")

    print("\n2) --json dry-run")
    r = _run(["--json"])
    ok(r.returncode == 0, "退出码 0（实际 %d）" % r.returncode)
    lines = [ln for ln in (r.stdout or "").splitlines() if ln.strip()]
    ok(bool(lines), "stdout 非空")
    payload = {}
    try:
        payload = json.loads(lines[-1])
    except Exception as e:                                     # noqa: BLE001
        print("    最后一行不是 JSON：%r（%s）" % (lines[-1][:120] if lines else "", e))
    ok(isinstance(payload, dict) and payload.get("mode") == "dry",
       "最后一行是 dry-run JSON")
    ok(payload.get("ok") is True and payload.get("failed") == 0,
       "ok=true / failed=0")
    ok(payload.get("checks") == payload.get("passed"),
       "checks == passed（%r）" % payload.get("checks"))
    ok(payload.get("checks", 0) >= 25, "至少 25 项断言（实际 %r）" % payload.get("checks"))

    print("\n3) 热切结果")
    ok(payload.get("available") is True, "available=True")
    ok(payload.get("account") == "target", "切到 target")
    ok(payload.get("generation") == 2, "generation=2")
    ok(payload.get("old_stopped") is True, "旧运行时已停")
    ok(payload.get("new_running") is True, "新运行时在跑")
    ok(payload.get("fingerprint_unchanged") is True,
       "工具注册表热切前后指纹一致")
    ok(payload.get("tool_public") == 4 and payload.get("tool_account") == 2,
       "public 4 / account 2")
    fp = str(payload.get("tool_fingerprint") or "")
    ok(len(fp) == 64, "tool_fingerprint 是 64 位 sha256")

    print("\n4) --real 安全闸")
    r2 = _run(["--real"], timeout=60)
    ok(r2.returncode == 2, "--real 退出 2（拒绝真启动）")
    combined = (r2.stdout or "") + (r2.stderr or "")
    ok("拒绝 --real" in combined, "--real 明确说明拒绝原因")
    ok("不连微信" in combined or "不启动真实机器人" in combined,
       "--real 提示硬约束（不启动真机器人/不连微信）")

    print("")
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
