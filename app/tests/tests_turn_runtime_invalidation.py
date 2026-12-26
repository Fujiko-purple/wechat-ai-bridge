# -*- coding: utf-8 -*-
"""app/tests_turn_runtime_invalidation.py — 热切后 TurnRuntime 必须失效。"""
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("WXBOT_TEST", "1")
os.environ["WXBOT_SELF_CONTAINED"] = "1"
os.environ["WXBOT_DATA_ROOT"] = str(Path(tempfile.mkdtemp(prefix="turnrt-")) / "data")
for _k in ("BOT_USE_SELECTED", "BOT_ACCOUNT"):
    os.environ.pop(_k, None)

import app.bot as bot  # noqa: E402

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


def main():
    bot._TURN_RUNTIME = object()
    bot._invalidate_turn_runtime()
    check(bot._TURN_RUNTIME is None, "invalidate 清空缓存")

    old = bot._turn_runtime()
    check(isinstance(old, bot.TurnRuntime), "_turn_runtime 返回 TurnRuntime")
    bot._TURN_RUNTIME = old
    bot._invalidate_turn_runtime()
    new = bot._turn_runtime()
    check(new is not old, "失效后得到新快照")

    bot._TURN_RUNTIME = object()
    bot._bind_config(bot.CFG)
    check(bot._TURN_RUNTIME is None, "_bind_config 后缓存失效")

    if BAD:
        print("[FAIL] %d/%d" % (len(BAD), len(OK) + len(BAD)))
        for n in BAD:
            print("  -", n)
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
