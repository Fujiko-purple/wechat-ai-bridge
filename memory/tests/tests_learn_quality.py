# -*- coding: utf-8 -*-

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("WXBOT_TEST", "1")
_TMP = tempfile.mkdtemp(prefix="wxb-memquality-")
os.environ.setdefault("WXBOT_DATA_ROOT", str(Path(_TMP) / "data"))

from memory import learn                                            # noqa: E402
from storage.store import Store                                     # noqa: E402

OK, BAD = [], []


def ok(cond, name):
    (OK if cond else BAD).append(name)


async def one(store, *, subject="小明", kind="人物事实", content="小明喜欢猫",
              action="add", request_id="r-q"):
    payload = json.dumps({"subject": subject, "kind": kind, "content": content,
                          "action": action}, ensure_ascii=False)
    return await learn.execute(store, "", "alice", payload, request_id=request_id)


async def main():
    store = Store(str(Path(_TMP) / "bot.db"))

    print("\n1) is_low_value：纯函数判据")
    for text, want in (("", "empty"), ("   ", "empty"), ("。。。", "no_text"),
                       ("😂😂", "no_text"), ("无", "placeholder"), ("null", "placeholder"),
                       ("哈哈哈", "casual_chat"), ("收到", "casual_chat"),
                       ("好的", "casual_chat"), ("上道", ""), ("小明喜欢猫", ""),
                       ("调整活动计划", ""), ("KPL 2026 春季赛", "")):
        got = learn.is_low_value(text)
        ok(got == want, "1 %r -> %r（实际 %r）" % (text, want, got))

    print("\n2) execute：空/占位/寒暄 -> rejected（不写库）")
    for content, label in (("。。。", "纯标点"), ("哈哈哈", "纯寒暄"), ("无", "占位符"),
                           ("", "空内容")):
        r = await one(store, content=content, request_id="r-low-%s" % label)
        ok(r["success"] is False and r["action"] == "rejected",
           "2 %s 被拒收（%s）" % (label, r["message"][:24]))
    ok(not (store.kb_list(group_id="", category=learn.CATEGORY, enabled_only=False) or []),
       "2 一条都没写进库")

    print("\n3) execute：真事实照样写（含 2 字群梗）")
    r = await one(store, subject="上道", kind="群梗", content="上道", request_id="r-ok-1")
    ok(r["success"] is True and r["action"] == "added", "3 2 字群梗能写（没被误杀）")
    r = await one(store, content="小明喜欢猫", request_id="r-ok-2")
    ok(r["success"] is True and r["action"] == "added", "3 普通事实能写")
    r = await one(store, content="小明喜欢猫", request_id="r-ok-3")
    ok(r["action"] == "duplicate", "3 重复内容 -> duplicate（原有去重不变）")

    print("\n4) execute：原有校验不变（空 subject / 屏蔽词）")
    r = await one(store, subject="", content="小明喜欢猫")
    ok(r["success"] is False and "subject" in r["message"], "4 空 subject 仍然拒绝")
    r = await one(store, subject="小明", content="小明电话" + "138" + "0" * 8)
    ok(r["success"] is False and "手机号" in r["message"], "4 屏蔽词仍然拒绝")

    print("\n".join("  [OK] " + n for n in OK))
    if BAD:
        print("\n".join("  [FAIL] " + n for n in BAD))
        print("\n[FAIL] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)))
        return 1
    print("\n[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
