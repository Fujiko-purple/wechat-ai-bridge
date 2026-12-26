# -*- coding: utf-8 -*-
"""app/tests_catchup_bounds.py —— catchup 翻页边界（hit / unreached / hole）。"""
import asyncio
import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("WXBOT_TEST", "1")

from app.catchup import _walk_back, _with_media_placeholder

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


class _WF:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    async def messages(self, gid, limit=100, offset=0):
        self.calls.append((gid, limit, offset))
        page = self.pages[offset // limit] if offset // limit < len(self.pages) else []
        return {"messages": page, "hasMore": offset // limit + 1 < len(self.pages)}


def msg(lid):
    return {"localId": lid, "createTime": lid, "content": "x", "isSend": 0,
            "senderUsername": "u"}


def main():
    async def cases():
        wf = _WF([[msg(10), msg(9)], [msg(8), msg(6)]])
        r = await _walk_back(wf, "g", 6, 2, 10)
        check(r["hit"] is True, "碰到游标 hit")
        check(len(r["fetched"]) == 3, "拉到游标前一条")
        check(r["has_more"] is False, "服务端已到底")

        wf = _WF([[msg(10), msg(9)], [msg(8), msg(7)]])
        r = await _walk_back(wf, "g", 1, 2, 2)
        check(r["hit"] is False, "预算用完没碰到")
        check(r["has_more"] is True, "预算用完 -> has_more 真")
        check(len(r["fetched"]) == 2, "预算限制条数")

        wf = _WF([[msg(10), msg(9)]])
        r = await _walk_back(wf, "g", 1, 2, 10)
        check(r["has_more"] is False, "没有更早的 -> hole")
        check(r["hit"] is False, "没碰到游标")
        check(len(r["fetched"]) == 2, "只拉到现有消息")

    check(_with_media_placeholder({"localType": 3, "content": ""})["content"] == "[图片]",
          "图片占位")
    check(_with_media_placeholder({"localType": 47, "content": ""})["content"] == "[动画表情]",
          "表情占位")
    check(_with_media_placeholder({"localType": 1, "content": "你好"})["content"] == "你好",
          "文本不覆盖")

    asyncio.run(cases())
    if BAD:
        print("[FAIL] %d/%d" % (len(BAD), len(OK) + len(BAD)))
        for n in BAD:
            print("  -", n)
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
