# -*- coding: utf-8 -*-
"""chat/turn_send.py 的文字发送段测试（sleep/send/usage 全 fake）。"""
import asyncio
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from chat.turn_send import TurnSendDeps, send_text_parts

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


class Rng:
    def uniform(self, a, b):
        return (a + b) / 2


class Store:
    def __init__(self):
        self.usage = []

    def usage_add(self, *args, **kwargs):
        self.usage.append((args, kwargs))


def make_deps(responses, *, store=None):
    sent = []
    sleeps = []

    async def send(part):
        sent.append(part)
        return responses.pop(0) if responses else True

    async def sleep(sec):
        sleeps.append(sec)

    deps = TurnSendDeps(
        cfg={"reply_max_parts": 20, "reply_burst_total_cap": 15,
             "reply_delay_min": 0.0, "reply_delay_max": 0.0,
             "reply_typing_cps": 100, "reply_delay_cap": 1.0},
        reply_with_at=True,
        send_text=send,
        usage_store=store,

        # 桩只收位置参数会把「挂指标」当成 bug。
        logger=type("L", (), {"info": lambda *a, **k: None, "warning": lambda *a, **k: None,
                              "error": lambda *a, **k: None})(),
        sleep=sleep,
        rng=Rng(),
    )
    return deps, sent, sleeps


def main():
    async def cases():
        deps, sent, sleeps = make_deps([True, True])
        r = await send_text_parts(label="群", group_id="g1", speaker="A",
                                  reply="第一段\n\n第二段", deps=deps)
        check(r.parts == ["第一段", "第二段"], "按空行分段")
        check(sent == ["@A 第一段", "第二段"], "第一条 @ 提问人")
        check(len(sleeps) == 2, "每段等一次")
        check(r.sent_ok is True, "全部成功")

        deps, sent, sleeps = make_deps([False, True])
        r = await send_text_parts(label="群", group_id="g1", speaker="A",
                                  reply="一段", deps=deps)
        check(sent == ["@A 一段", "@A 一段"], "失败后重试一次")
        check(r.sent_ok is True, "重试成功")

        store = Store()
        deps, sent, sleeps = make_deps([False, False], store=store)
        r = await send_text_parts(label="群", group_id="g1", speaker="A",
                                  reply="一段", deps=deps)
        check(r.sent_ok is False, "两次失败 -> false")
        check(len(store.usage) == 1, "失败记 usage")
        check(store.usage[0][1]["group_id"] == "g1", "usage 用 group_id")
        check(store.usage[0][0][1] == "send_fail", "usage 类型 send_fail")

        deps, sent, sleeps = make_deps([])
        r = await send_text_parts(label="群", group_id="g1", speaker="A",
                                  reply="", deps=deps)
        check(r.parts == [] and sent == [], "空回复不发")
        check(r.sent_ok is True, "空回复视为成功")

        a = "第一段：这是足够长的正常回复内容，用来模拟模型生成的段落。"
        b = "第二段：这是另一段足够长的正常回复内容，用来模拟模型生成的段落。"
        deps, sent, sleeps = make_deps([])
        r = await send_text_parts(label="群", group_id="g1", speaker="A",
                                  reply="\n\n".join([a, b, a, b]), deps=deps)
        check(r.parts == [a, b], "发送层合并整块重复回复")
        check(sent == ["@A " + a, b], "重复块不会被发送两次")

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
