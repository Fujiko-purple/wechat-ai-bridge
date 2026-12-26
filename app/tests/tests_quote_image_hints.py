# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

_TMP = Path(tempfile.mkdtemp(prefix="quote-image-hints-"))
os.environ.setdefault("WXBOT_TEST", "1")
os.environ["BOT_DATA_DIR"] = str(_TMP / "data")
os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "data")
os.environ.pop("BOT_USE_SELECTED", None)
os.environ.pop("BOT_ACCOUNT", None)

import app.bot as B  # noqa: E402
from access.local_media import LocalMediaError  # noqa: E402
from llm.tools_extra import fetch_image  # noqa: E402

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


XML = ('&lt;msg&gt;&lt;img aeskey="k" md5="abcdef00300000000000000000000000" '
       'hevc_mid_size="104089" length="273850" /&gt;&lt;/msg&gt;')
QUOTE = {"sender": "wxid_a", "accountName": "成员丙", "content": XML,
         "platformMessageId": "9000163569003449493"}


class FakeWf:
    def __init__(self, messages):
        self._messages = messages
        self.gid = ""

    async def messages(self, talker, limit=50, offset=0):
        return {"success": True, "messages": self._messages}


async def case_quoted_image_synthetic():
    raw = {"quote": QUOTE}
    st = SimpleNamespace(gid="g@chatroom", names={})
    old = getattr(B, "wf", None)
    B.wf = FakeWf([])                      # 找不到原消息 -> 走合成消息
    try:
        img = await B.quoted_image(st, raw)
    finally:
        B.wf = old
    check(img is not None and img.get("md5") == "abcdef00300000000000000000000000",
          "1 合成消息带 md5")
    check(img.get("hevc_mid_size") == 104089, "1 合成消息带 hevc_mid_size（尺寸兜底关键）")
    check(img.get("serverId") == "9000163569003449493", "1 合成消息带 serverId")
    check(int(img.get("localType") or 0) == 3, "1 合成消息是图片类型")
    check(img.get("talker") == "g@chatroom", "1 合成消息带群 ID（media=1 回查不靠猜）")


APPMSG = """<?xml version="1.0"?>
<msg><appmsg><title>@小助手</title><type>57</type>
<refermsg><type>3</type><svrid>9000020758055532251</svrid>
<fromusr>10003@chatroom</fromusr><chatusr>wxid_a</chatusr>
<displayname>成员甲一</displayname>
<content>&lt;msg&gt;&lt;img md5="abcdef00400000000000000000000000"
hevc_mid_size="151567" /&gt;&lt;/msg&gt;</content>
<createtime>1793890653</createtime></refermsg></appmsg></msg>"""


async def case_appmsg_nested_quote():
    raw = {"content": APPMSG}
    st = SimpleNamespace(gid="g@chatroom", names={})
    old = getattr(B, "wf", None)
    B.wf = FakeWf([])
    try:
        img = await B.quoted_image(st, raw)
    finally:
        B.wf = old
    check(img is not None, "6 appmsg refermsg 图片能归一成 quote")
    check(img.get("md5") == "abcdef00400000000000000000000000", "6 提取嵌套图片 md5")
    check(img.get("hevc_mid_size") == 151567, "6 提取嵌套 hevc_mid_size")
    check(img.get("serverId") == "9000020758055532251", "6 提取嵌套 serverId")


async def case_quoted_image_found():
    raw = {"quote": QUOTE}
    st = SimpleNamespace(gid="g@chatroom", names={})
    found = {"serverId": "9000163569003449493", "localId": 18788, "localType": 3,
             "md5": "abcdef00300000000000000000000000", "senderUsername": "wxid_a"}
    old = getattr(B, "wf", None)
    B.wf = FakeWf([found])
    try:
        img = await B.quoted_image(st, raw)
    finally:
        B.wf = old
    check(img.get("localId") == 18788, "2 找到原消息 -> 带 localId（WeFlow media=1 兜底可用）")
    check(img.get("serverId") == "9000163569003449493", "2 保留 serverId")
    check(img.get("hevc_mid_size") == 104089, "2 找到原消息也合并尺寸提示")
    check(img.get("md5") == "abcdef00300000000000000000000000", "2 md5 以引用 XML 为准")
    check(img.get("talker") == "g@chatroom", "2 找到原消息也带群 ID（media=1 回查不靠猜）")


class FakeSource:
    def __init__(self):
        self.by_size = None

    def media_bytes(self, ref):
        if ref == "dat-path":
            return (b"\x89PNG\r\n\x1a\n" + b"0" * 100, "image/png")
        raise LocalMediaError("索引里没有", reason="index_miss")

    def find_recent_dat_by_size(self, size):
        self.by_size = size
        return "dat-path"


class FakeLocalWf:
    def __init__(self):
        self.source = FakeSource()

    def local_media(self):
        return self.source


async def case_fetch_by_size():
    wf = FakeLocalWf()
    msg = {"md5": "a" * 32, "hevc_mid_size": 104089, "localType": 3}
    got = await fetch_image(wf, msg)
    check(got is not None and len(got[0]) > 100 and got[1] == "image/png",
          "3 md5 未命中 -> 尺寸兜底返回图片")
    check(wf.source.by_size == 104089, "3 用 hevc_mid_size 做尺寸提示")


async def case_no_size_hint():
    wf = FakeLocalWf()
    msg = {"md5": "a" * 32, "localType": 3}
    got = await fetch_image(wf, msg)
    check(got is None, "4 没有尺寸提示 -> 不猜（仍返回 None）")
    check(wf.source.by_size is None, "4 没触发尺寸扫描")

    class _LocalNoRest(FakeLocalWf):
        kind = "local"

        async def sessions(self):
            raise AssertionError("本地只读不应再走 WeFlow media=1 的会话猜测")

    wf2 = _LocalNoRest()
    got = await fetch_image(wf2, {"md5": "a" * 32, "localType": 3, "localId": 123})
    check(got is None, "5 本地取不到图 -> 不偷偷回退 WeFlow")


def main():
    asyncio.run(case_quoted_image_synthetic())
    asyncio.run(case_appmsg_nested_quote())
    asyncio.run(case_quoted_image_found())
    asyncio.run(case_fetch_by_size())
    asyncio.run(case_no_size_hint())
    print("\n".join("  [OK] " + n for n in OK))
    print("\n".join("  [FAIL] " + n for n in BAD))
    print("\n[OK] 共 %d 项检查通过" % len(OK) if not BAD
          else "\n[FAIL] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)))
    return 1 if BAD else 0


if __name__ == "__main__":
    sys.exit(main())
