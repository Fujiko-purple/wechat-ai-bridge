# -*- coding: utf-8 -*-
"""admin/tests/tests_img_window.py —— 「图片跟随窗口」网页可调（GET/PUT /api/img_window）

跑法：PYTHONUTF8=1 python -m admin.tests.tests_img_window
背景（2026-12-06 用户）：「这个图片跟随最新消息的时间可不可以我自己在前端调？就好像群聊的
  压缩水位 背景消息 都是我可以自己调的一样」。口径与压缩水位同构：
  kv["img_window"] > behavior.image_asker_window_seconds > 180 秒；机器人**每轮现读**。
钉住：
  ① 纯函数 img_window_seconds：kv 覆盖 cfg、0 保留（= 关闭）、超出范围钳制、脏 kv 不抛；
  ② GET 回当前值 + 配置默认值；
  ③ PUT 落 kv 且 GET 立刻反映；0 合法；负数/超上限/非数字/缺字段 -> 400。
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from fastapi import FastAPI, HTTPException                      # noqa: E402
from fastapi.testclient import TestClient                       # noqa: E402

from admin.routers import _shared, prompts as P                 # noqa: E402
from chat.img_window import DEFAULT_SECONDS, MAX_SECONDS, img_window_seconds  # noqa: E402

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


class FakeDep:
    """够用的依赖包：cfg + kv 内存字典 + log。"""

    def __init__(self, behavior=None):
        self.cfg = {"behavior": dict(behavior or {})}
        self.kv = {}
        self.log = logging.getLogger("imgwin-test")
        self.app = None

    def _fn(self, name):
        return name

    def _call(self, fn, *args):
        if fn == "kv_get":
            return self.kv.get(args[0], args[1] if len(args) > 1 else "")
        if fn == "kv_set":
            self.kv[args[0]] = args[1]
            return True
        raise AssertionError("unexpected fn: %s" % fn)


class FakeStore:
    def __init__(self, raw=None):
        self.raw = raw

    def kv_get(self, key, default=""):
        return self.raw if self.raw is not None else default


def main():
    print("\n1) 纯函数：kv 覆盖 cfg / 0 保留 / 钳制 / 脏数据不抛")
    check(img_window_seconds({}, None) == DEFAULT_SECONDS, "① 没配置 -> 默认 %.0f 秒" % DEFAULT_SECONDS)
    check(img_window_seconds({"image_asker_window_seconds": 45}, None) == 45.0, "① cfg 覆盖默认")
    check(img_window_seconds({"image_asker_window_seconds": 45}, FakeStore('{"asker_seconds": 90}')) == 90.0,
          "① kv 覆盖 cfg（网页优先）")
    check(img_window_seconds({"image_asker_window_seconds": 45}, FakeStore('{"asker_seconds": 0}')) == 0.0,
          "① 0 原样保留（= 关闭自动带图，不能被当成假值吃掉）")
    check(img_window_seconds({}, FakeStore('{"asker_seconds": 999999}')) == MAX_SECONDS, "① 超上限被钳到 %.0f" % MAX_SECONDS)
    check(img_window_seconds({}, FakeStore('{"asker_seconds": -5}')) == 0.0, "① 负数钳到 0")
    check(img_window_seconds({}, FakeStore("{not json")) == DEFAULT_SECONDS, "① 脏 kv -> 回默认，不抛")
    check(img_window_seconds({"image_asker_window_seconds": "bad"}, None) == DEFAULT_SECONDS, "① 配置写坏 -> 回默认")

    print("\n2) GET /api/img_window")
    dep = FakeDep({"image_asker_window_seconds": 180})
    app = FastAPI()
    app.include_router(P.router)
    app.state.router_deps = dep
    dep.app = app
    client = TestClient(app)
    r = client.get("/api/img_window")
    body = r.json()
    check(r.status_code == 200, "② 200")
    check(body.get("asker_seconds") == 180.0, "② 当前值 = 配置 180")
    check(body.get("config_seconds") == 180.0, "② 带出配置默认值，前端能显示「配置默认」")

    print("\n3) PUT /api/img_window")
    r = client.put("/api/img_window", json={"asker_seconds": 90})
    check(r.status_code == 200 and r.json().get("asker_seconds") == 90.0, "③ 写 90 成功")
    check(dep.kv.get("img_window") == '{"asker_seconds": 90.0}', "③ 真的落进 kv（机器人在那边读）")
    check(client.get("/api/img_window").json().get("asker_seconds") == 90.0, "③ 立刻读回 90")
    r = client.put("/api/img_window", json={"asker_seconds": 0})
    check(r.status_code == 200 and r.json().get("asker_seconds") == 0.0, "③ 0（关闭自动带图）合法")
    check(client.get("/api/img_window").json().get("asker_seconds") == 0.0, "③ 读回 0")
    for bad, name in ((({"asker_seconds": -1}), "负数"), ({"asker_seconds": MAX_SECONDS + 1}, "超上限"),
                      ({"asker_seconds": "abc"}, "非数字"), ({}, "缺字段")):
        r = client.put("/api/img_window", json=bad)
        check(r.status_code == 400, "③ %s -> 400（实际 %d）" % (name, r.status_code))

    print("\n4) 张数上限（用户：「最大数量好像写死在代码里面 是 3 张」）")
    from chat.img_window import img_max_count, DEFAULT_KEEP, MIN_KEEP, MAX_KEEP
    check(img_max_count({}, None) == DEFAULT_KEEP, "④ 没配置 -> 默认 %d 张" % DEFAULT_KEEP)
    check(img_max_count({"keep": 5}, None) == 5, "④ cfg 的 img.keep 生效")
    check(img_max_count({"keep": 5}, FakeStore('{"max_count": 7}')) == 7, "④ kv 覆盖 cfg（网页优先）")
    check(img_max_count({}, FakeStore('{"max_count": 99}')) == MAX_KEEP,
          "④ 超上限钳到 %d 张" % MAX_KEEP)
    check(img_max_count({}, FakeStore('{"max_count": 0}')) == MIN_KEEP,
          "④ 0 张钳到下限 %d（带图至少要给一张）" % MIN_KEEP)
    check(img_max_count({}, FakeStore('{"max_count": "x"}')) == DEFAULT_KEEP, "④ 脏值 -> 回默认，不抛")
    check(img_max_count({}, FakeStore('{"asker_seconds": 90}')) == DEFAULT_KEEP,
          "④ 只存了时间窗时张数回默认（两个字段共用一个键，互不干扰）")
    r = client.put("/api/img_window", json={"max_count": 6})
    check(r.status_code == 200 and r.json().get("max_count") == 6, "④ 写 6 张成功")
    check(client.get("/api/img_window").json().get("max_count") == 6, "④ 读回 6 张")
    check(client.get("/api/img_window").json().get("asker_seconds") == 0.0,
          "④ 改张数没把时间窗冲掉（合并写）")
    r = client.put("/api/img_window", json={"asker_seconds": 120})
    check(client.get("/api/img_window").json().get("max_count") == 6,
          "④ 改时间窗也没把张数冲掉")
    for bad, name in (({"max_count": 0}, "0 张"), ({"max_count": MAX_KEEP + 1}, "超上限"),
                      ({"max_count": "x"}, "非整数")):
        r = client.put("/api/img_window", json=bad)
        check(r.status_code == 400, "④ %s -> 400（实际 %d）" % (name, r.status_code))

    print("")
    print("\n".join("  [OK] " + n for n in OK))
    print("\n".join("  [FAIL] " + n for n in BAD))
    print("")
    print("[%s] 共 %d 项检查通过%s" % ("OK" if not BAD else "FAIL", len(OK),
                                   ("" if not BAD else "，%d 项失败" % len(BAD))))
    return 1 if BAD else 0


if __name__ == "__main__":
    sys.exit(main())
