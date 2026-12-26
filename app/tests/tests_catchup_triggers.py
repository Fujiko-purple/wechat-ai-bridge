# -*- coding: utf-8 -*-
"""重启补拉：旧消息该不该「真回一次」的边界（2026-11-24 改口径）。

历史：2026-10 之前只按 120 秒窗口判断 -> 停机 10 分钟后重启的 @ 会永远只记不回
（用户明确触发过却被静默丢掉）。后来改成「@/引用 一律补答，不看年龄」——
又踩了反方向的坑：19:32 桦那那条 @ 因为全链失败只发了兜底话、没写 reply_done，
重启补拉把它当成「没回过的 @」，**33 分钟后当新消息答了一遍**（群里看到旧话重提）。

现在（用户拍板）：
  · 非 @ 的旧消息：> reply_within_seconds(120s) 只记不回；
  · @/引用：at_max_age_seconds(默认 900s = 15 分钟) 以内补答一次，更旧的只记不回；
  · 已经有 reply_done 的，无论多新多旧都不重复回；
  · at_max_age_seconds=0 -> 不限（回到 2026-11-24 之前的行为）。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from app import catchup  # noqa: E402

RESULTS = {"pass": 0, "fail": 0}


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


class _Store:
    def __init__(self):
        self.kv = {}

    def kv_get(self, key, default=""):
        return self.kv.get(key, default)

    def kv_set(self, key, value):
        self.kv[key] = value


def _sess(store, **ccfg):
    base = {"reply_within_seconds": 120, "at_max_age_seconds": 900}
    base.update(ccfg)
    sess = catchup.CatchupSession(store=store, cfg={"catchup": base}, account_id="acct")
    sess.bind()
    return sess


def case_hold():
    store = _Store()
    _sess(store)
    st = SimpleNamespace(gid="g1", triggered={})
    now = time.time()

    token = catchup._REPLAY.set(True)
    try:
        check(catchup.hold(st, "at-10s", now - 10, trigger="@") is False,
              "@ 10 秒前 -> 真回")
        check(catchup.hold(st, "at-10min", now - 600, trigger="@") is False,
              "@ 10 分钟前 -> 还在 15 分钟上限内，真回一次")
        check(catchup.hold(st, "at-60min", now - 3600, trigger="@") is True,
              "@ 1 小时前 -> 超过上限，只记不回（19:32 那种就是这条）")
        check(catchup.hold(st, "at-quote-60min", now - 3600, trigger="引用") is True,
              "引用 1 小时前 -> 同样只记不回")

        check(catchup.hold(st, "plain-10s", now - 10, trigger="") is False,
              "普通消息 10 秒前 -> 真回")
        check(catchup.hold(st, "plain-10min", now - 600, trigger="") is True,
              "普通消息 10 分钟前 -> 只记不回")

        catchup.mark_replied(store, "g1", "done-newest")
        check(catchup.hold(st, "done-newest", now - 1, trigger="@") is True,
              "已写过 reply_done（哪怕 1 秒前）-> 不重复回")

        check(st.triggered.get("at-60min") is True,
              "拦下的那条也钉住 triggered（防 1 秒后轮询用补判再回一遍）")
    finally:
        catchup._REPLAY.reset(token)

    token = catchup._REPLAY.set(False)
    try:
        check(catchup.hold(st, "at-60min", now - 3600, trigger="@") is False,
              "不在补拉这一趟 -> 永远 False（实时轮询零影响）")
    finally:
        catchup._REPLAY.reset(token)


def case_config():
    store = _Store()
    st = SimpleNamespace(gid="g1", triggered={})
    now = time.time()
    token = catchup._REPLAY.set(True)
    try:
        _sess(store, at_max_age_seconds=0)
        check(catchup.hold(st, "cap0", now - 3600, trigger="@") is False,
              "at_max_age_seconds=0 -> 不限（回到旧行为，1 小时前也补答）")

        _sess(store, at_max_age_seconds=60)
        check(catchup.hold(st, "cap60", now - 120, trigger="@") is True,
              "上限设 60 秒 -> 120 秒前的 @ 只记不回")

        _sess(store, at_max_age_seconds="abc")
        check(catchup.at_max_age(catchup.active_session()) == catchup.AT_MAX_AGE_DEFAULT,
              "上限填脏值 -> 用默认 900，不抛异常")
    finally:
        catchup._REPLAY.reset(token)


def case_advance_from_raw():
    store = _Store()
    _sess(store)
    st = SimpleNamespace(gid="g1", last_id=0, triggered={})

    ok = catchup.advance_from_raw(st, {"localId": 500, "createTime": 1795520000})
    check(ok is True, "轮询消息 -> 推进成功")
    rec = catchup.read_cursor(store, "g1")
    check(bool(rec) and rec.get("lid") == 500,
          "游标**真的落进 kv**（lid=500，这是重启只补停机段的前提）")

    ok = catchup.advance_from_raw(st, {"localId": 501, "createTime": 1795520001})
    rec = catchup.read_cursor(store, "g1")
    check(ok is True and rec.get("lid") == 501, "下一条继续往前推（501）")

    before = dict(rec)
    check(catchup.advance_from_raw(st, {"localId": 501, "createTime": 1795520002}) is False,
          "同一条再送一遍 -> 不重复写库（轮询每 2 秒会重发最近 20 条）")
    check((catchup.read_cursor(store, "g1") or {}).get("at") == before.get("at"), "重复那条没有改动游标记录")

    check(catchup.advance_from_raw(st, {"localId": 0}) is False, "localId=0 -> 不动游标")
    check(catchup.advance_from_raw(st, {}) is False, "没有 localId（SSE 那种）-> 不动游标")

    # 会话没有 store -> 不能静默失败
    catchup.set_active_session(None)
    check(catchup.advance_from_raw(st, {"localId": 502}) is False,
          "会话没 store -> 明确返回 False（并打一次告警），不假装成功")
    _sess(store)


def main():
    print("== hold（补答年龄上限）==");  case_hold()
    print("== 配置覆盖 ==");             case_config()
    print("== 轮询游标落盘 ==");         case_advance_from_raw()
    print("\n[%s] 共 %d 项检查通过，%d 项失败"
          % ("OK" if not RESULTS["fail"] else "FAIL",
             RESULTS["pass"], RESULTS["fail"]))
    return 1 if RESULTS["fail"] else 0


if __name__ == "__main__":
    sys.exit(main())
