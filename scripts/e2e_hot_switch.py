#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import sys
import tempfile
import time
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

_TMP = Path(tempfile.mkdtemp(prefix="e2e-hot-switch-"))
os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "v2data")
for _k in ("BOT_USE_SELECTED", "BOT_ACCOUNT"):
    os.environ.pop(_k, None)

import app.account_runtime as art                             # noqa: E402
import app.bot as bot                                         # noqa: E402
from accounts import Account, Registry, Source                # noqa: E402
from app import tool_registry as tr                          # noqa: E402

RESULTS = {"pass": 0, "fail": 0, "failed": []}


def check(cond, msg, *, quiet=False):
    if cond:
        RESULTS["pass"] += 1
        if not quiet:
            print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        RESULTS["failed"].append(msg)
        if not quiet:
            print("  [FAIL] " + msg)
    return bool(cond)


# ------------------------------------------------------------------ 假对象
class FakeReader:
    def __init__(self, tag):
        self.tag = tag
        self.closed = 0

    async def aclose(self):
        self.closed += 1


class FakeSender:
    def __init__(self, tag):
        self.tag = tag
        self.closed = 0

    async def aclose(self):
        self.closed += 1


class FakeRuntime:
    """只实现 hot_switch 需要的协议：start/stop + account + 一套**新建**的通道。"""

    def __init__(self, account, tag):
        self.account = account
        self.reader = FakeReader(tag)
        self.sender = FakeSender(tag)
        self.attached = False
        self.running = False
        self.starts = 0
        self.stops = 0

    async def start(self):
        self.starts += 1
        self.running = True
        return self

    async def stop(self):
        self.stops += 1
        self.running = False
        await self.reader.aclose()
        await self.sender.aclose()
        return {"cancelled": [], "errors": []}

    def describe(self):
        return {"account": self.account.id, "running": self.running,
                "reader": self.reader.tag, "sender": self.sender.tag}


# ------------------------------------------------------------------ 夹具
def make_registry(root):
    regpath = root / "accounts.json"
    reg = Registry(regpath)
    for acct_id, subject in (("old", "wxid_old"), ("target", "wxid_target")):
        src = root / ("db_" + acct_id)
        src.mkdir(parents=True, exist_ok=True)
        reg.upsert(Account(
            id=acct_id, subject_id=subject, display_name=acct_id,
            state="locked", handle_generation=1, enabled=True,
            sources=[Source(id="s-" + acct_id, role="session", location=str(src))],
        ))
    reg.select("old")
    reg.save()
    return regpath


async def run_dry(quiet=False):
    def say(msg=""):
        if not quiet:
            print(msg)

    say("=" * 72)
    say("阶段 6 端到端热切 dry-run（假 reader/sender；不连微信、不发消息）")
    say("=" * 72)

    # ---------- 1. 热切报告 ----------
    say("\n1) 热切依赖报告")
    report = bot._hot_switch_report()
    check(report.get("status") == "ready", "status=ready（实际 %r）" % report.get("status"),
          quiet=quiet)
    check(report.get("available") is True, "available=True（热切真正可用）", quiet=quiet)
    check(report.get("blockers") == [], "blockers 为空（22 项依赖全清零）", quiet=quiet)

    regpath = make_registry(_TMP)
    reg = Registry(regpath)
    check(reg.selected_id() == "old", "初始 selected=old", quiet=quiet)

    # ---------- 2. 工具注册表基线 ----------
    say("\n2) 工具注册表基线（切号前）")
    fp_before = tr.fingerprint()
    pub_before = json.dumps(tr.groups("old")["public"], ensure_ascii=False, sort_keys=True)
    check(len(fp_before) == 64, "工具注册表 fingerprint 是 64 位 sha256", quiet=quiet)
    check(len(tr.groups("old")["public"]) == 4, "public 工具 4 个", quiet=quiet)

    # ---------- 3. 旧运行时 ----------
    say("\n3) 旧运行时 old（假通道）")
    old_account = reg.get("old")
    old_rt = FakeRuntime(old_account, "old")
    await old_rt.start()
    check(old_rt.running is True, "旧运行时 running=True", quiet=quiet)

    built = []
    activated = []

    def factory(account, generation=None):
        rt = FakeRuntime(account, "target")
        built.append((rt, generation))
        return rt

    def on_activated(runtime, result=None):
        activated.append(runtime)
        return None

    # ---------- 4. 真热切 ----------
    say("\n4) 真热切：停旧 -> select -> 建新 -> start -> 回读 -> 激活")
    t0 = time.monotonic()
    result = await art.hot_switch(
        Registry(regpath), "target", old_runtimes=[old_rt],
        runtime_factory=factory, on_activated=on_activated,
        logger=logging.getLogger("e2e.hot_switch"),
    )
    elapsed = time.monotonic() - t0
    check(result.get("status") == "switched", "返回 status=switched", quiet=quiet)
    check(result.get("hot_switched") is True, "hot_switched=True", quiet=quiet)
    check(result.get("account") == "target", "目标账号 target", quiet=quiet)
    check(result.get("generation") == 2, "generation 1->2（实际 %r）" % result.get("generation"),
          quiet=quiet)
    check(result.get("previous") == "old", "previous=old", quiet=quiet)
    check(len(built) == 1, "工厂只调用一次（不重试）", quiet=quiet)
    check(activated == [result.get("runtime")], "激活回调收到新运行时（一次）", quiet=quiet)
    check(old_rt.running is False and old_rt.stops == 1, "旧运行时已停（stop 一次）", quiet=quiet)
    check(old_rt.reader.closed == 1 and old_rt.sender.closed == 1,
          "旧 reader/sender 各关一次", quiet=quiet)
    new_rt = result.get("runtime")
    check(new_rt is built[0][0], "返回的新运行时就是工厂建的那个", quiet=quiet)
    check(new_rt.running is True and new_rt.starts == 1, "新运行时已启动", quiet=quiet)
    check(new_rt.reader is not old_rt.reader and new_rt.sender is not old_rt.sender,
          "新通道不是旧对象（防假热切）", quiet=quiet)
    check(new_rt.account.id == "target", "新运行时 account.id=target", quiet=quiet)

    # ---------- 5. 磁盘回读 ----------
    say("\n5) 注册表直读回读（不信任内存）")
    disk = json.loads(Path(regpath).read_text(encoding="utf-8"))
    check(disk.get("selected") == "target", "磁盘 selected=target", quiet=quiet)
    check(int(disk["accounts"]["target"]["handle_generation"]) == 2,
          "磁盘 target.generation=2", quiet=quiet)
    check(disk["accounts"]["target"]["state"] == "locked",
          "磁盘 target.state 保持 locked（状态机没被热切篡改）", quiet=quiet)
    check(Registry(regpath).selected_id() == "target", "重新加载注册表仍选中 target", quiet=quiet)

    # ---------- 6. 工具注册表不切换（D4） ----------
    say("\n6) 工具注册表不变量：切号前后一个字节都不变")
    fp_after = tr.fingerprint()
    pub_after = json.dumps(tr.groups("target")["public"], ensure_ascii=False, sort_keys=True)
    check(fp_after == fp_before, "热切前后 fingerprint 完全一致", quiet=quiet)
    check(pub_after == pub_before, "old/target 下 public 工具描述逐字节一致", quiet=quiet)
    check(tr.describe("target")["counts"]["account"] == 2,
          "target 有 2 个账号工具", quiet=quiet)
    check(tr.describe("target")["groups"]["account"][0]["available"] is True,
          "account 工具对 target 可用", quiet=quiet)
    check(len(tr.groups("old")["public"]) == len(tr.groups("target")["public"]),
          "换账号不改变 public 工具数量", quiet=quiet)

    # ---------- 7. 报告仍然可用 ----------
    say("\n7) 收尾")
    check(bot._hot_switch_report().get("available") is True,
          "热切后 available 仍为 True", quiet=quiet)
    say("  用时 %.3fs" % elapsed)
    payload = {
        "ok": RESULTS["fail"] == 0,
        "mode": "dry",
        "checks": RESULTS["pass"] + RESULTS["fail"],
        "passed": RESULTS["pass"],
        "failed": RESULTS["fail"],
        "failed_checks": list(RESULTS["failed"]),
        "available": report.get("available") is True,
        "account": result.get("account"),
        "generation": result.get("generation"),
        "fingerprint_unchanged": fp_after == fp_before,
        "tool_fingerprint": fp_after,
        "tool_public": len(tr.groups("target")["public"]),
        "tool_account": len(tr.groups("target")["account"]),
        "old_stopped": old_rt.running is False,
        "new_running": bool(new_rt and new_rt.running),
        "elapsed_sec": round(elapsed, 4),
    }
    return payload


def main(argv=None):
    ap = argparse.ArgumentParser(description="阶段 6 热切端到端验证（默认 dry-run）")
    ap.add_argument("--json", action="store_true", help="只输出一行 JSON（给脚本/CI 用）")
    ap.add_argument("--real", action="store_true",
                    help="真启动（本阶段拒绝：硬约束禁止启动真实机器人/连微信）")
    args = ap.parse_args(argv)
    if args.real:
        print("拒绝 --real：本阶段硬约束是「不启动真实机器人 / 不连微信 / 不发消息」。\n"
              "脚本只做 dry-run（假 reader/sender），真实热切请在 staging 环境人工执行。",
              file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.CRITICAL)
    try:
        payload = asyncio.run(run_dry(quiet=args.json))
    except Exception as exc:                                  # noqa: BLE001
        if args.json:
            print(json.dumps({"ok": False, "mode": "dry", "error": "%s: %s"
                              % (type(exc).__name__, exc)}, ensure_ascii=False))
        else:
            print("[FAIL] 未捕获异常：%s: %s" % (type(exc).__name__, exc))
        return 1
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print("")
        if payload["ok"]:
            print("[OK] 共 %d 项检查通过（dry-run；available=%s）"
                  % (payload["passed"], payload["available"]))
        else:
            print("[FAIL] %d/%d 项失败" % (payload["failed"], payload["checks"]))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
