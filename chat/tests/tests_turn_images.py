# -*- coding: utf-8 -*-
"""chat/turn_images.py 的图片准备测试（fake 取图/压缩/说明，不联网）。"""
import asyncio
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from chat.turn_images import TurnImageDeps, fetch_turn_images

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


class Logger:
    def __init__(self):
        self.infos = []
        self.warnings = []

    def info(self, msg, *args):
        self.infos.append((msg, args))

    def warning(self, msg, *args):
        self.warnings.append((msg, args))


def make_deps(*, valid=True, exc=False):
    async def fetch(wf, raw):
        if exc:
            raise RuntimeError("net")
        return (b"img" * 40, "image/jpeg") if valid else (b"x", "image/jpeg")

    deps = TurnImageDeps(
        fetch_image=fetch,
        wf=object(),
        prepare_image=lambda b, m: (b"prepared" + b, m),
        describe_sources=lambda raws, names, **kw: "图里有猫",
        plausible=lambda b: len(b) > 10,
        cue_hit=lambda q: "图" in q,
        logger=Logger(),
    )
    return deps


def main():
    async def cases():
        deps = make_deps()
        r = await fetch_turn_images(
            names={"a": "A"}, msg={"localType": 1}, raw_msg={}, speaker="A",
            sender_raw="a", quoted_ids=[], qtext="", image_raw=[{"raw": 1}],
            img_note="旧说明", question="问", question_placeholder=False, deps=deps)
        check(len(r.images) == 1, "取到一张图")
        check(r.note == "旧说明", "说明未改写")
        check(bool(deps.logger.infos), "取图成功写 info")

        deps = make_deps(valid=False)
        r = await fetch_turn_images(
            names={"a": "A"}, msg={"localType": 3}, raw_msg={}, speaker="A",
            sender_raw="a", quoted_ids=[], qtext="", image_raw=[{"raw": 1}],
            img_note="旧说明", question="问", question_placeholder=False, deps=deps)
        check(r.images == [], "假图不送模型")
        check(r.note == "", "无真图 -> 撤销说明")
        check("图没看到" in r.question, "明确问图 -> 加看不到提示")
        check(any("不可用" in str(x[0]) for x in deps.logger.warnings), "假图写 warning")

        deps = make_deps(valid=False)
        r = await fetch_turn_images(
            names={"a": "A"}, msg={"localType": 1}, raw_msg={}, speaker="A",
            sender_raw="a", quoted_ids=[], qtext="", image_raw=[{"raw": 1}],
            img_note="旧说明", question="问", question_placeholder=False, deps=deps)
        check("图没看到" not in r.question, "自动挑图失败 -> 静默")

        deps = make_deps()
        r = await fetch_turn_images(
            names={"a": "A"}, msg={"localType": 1}, raw_msg={}, speaker="A",
            sender_raw="a", quoted_ids=[], qtext="", image_raw=[{"raw": 1}],
            img_note="", question="（对方 @ 了你但没打字）",
            question_placeholder=True, deps=deps)
        check("只发了/引用了这张图" in r.question, "占位 + 有图 -> 看图回应")

        deps = make_deps(valid=False)
        r = await fetch_turn_images(
            names={"a": "A"}, msg={"localType": 1},
            raw_msg={"quote": {"content": "x"}}, speaker="A", sender_raw="a",
            quoted_ids=[], qtext="", image_raw=[{"raw": 1}], img_note="",
            question="（对方 @ 了你但没打字）", question_placeholder=True, deps=deps)
        check("引用了某条消息" in r.question, "占位 + 引用无图 -> 引用提示")

        deps = make_deps(valid=False)
        r = await fetch_turn_images(
            names={"a": "A"}, msg={"localType": 1}, raw_msg={}, speaker="A",
            sender_raw="a", quoted_ids=[], qtext="", image_raw=[],
            img_note="", question="（对方 @ 了你但没打字）",
            question_placeholder=True, deps=deps)
        check("自然回应" in r.question, "单纯 @ -> 自然回应提示")

        deps = make_deps(exc=True)
        r = await fetch_turn_images(
            names={"a": "A"}, msg={"localType": 3}, raw_msg={}, speaker="A",
            sender_raw="a", quoted_ids=[], qtext="", image_raw=[{"raw": 1}],
            img_note="旧说明", question="问", question_placeholder=False, deps=deps)
        check(r.images == [], "取图异常 -> 跳过")
        check(r.note == "", "取图异常 -> 撤销说明")
        check(any("取图失败" in str(x[0]) for x in deps.logger.warnings), "取图异常写 warning")

    asyncio.run(cases())
    if BAD:
        print("[FAIL] %d/%d 项失败" % (len(BAD), len(OK) + len(BAD)))
        for n in BAD:
            print("  -", n)
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
