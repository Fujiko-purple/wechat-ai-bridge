# -*- coding: utf-8 -*-
"""llm/support/model_limits.py 的回归（全假 HTTP，不联网、不调模型）。

覆盖：读到上限 / 没这个字段 / 字符串数字 / 0 与负数 / 404 / 超时 /
      缓存命中 / 换模型各自查 / clear_cache / 空参数不请求。
"""
import asyncio
import os
import sys
from pathlib import Path

import httpx

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("WXBOT_TEST", "1")

from llm.support import model_limits as ML                       # noqa: E402

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


PAYLOAD = {"object": "list", "data": [
    {"id": "gemini-4-hydrogen", "output_token_limit": 65536},
    {"id": "gemini-4-carbon", "output_token_limit": 32768},
    {"id": "str-limit", "max_output_tokens": "4096"},
    {"id": "zero-limit", "output_token_limit": 0},
    {"id": "neg-limit", "output_token_limit": -5},
    {"id": "no-limit-model", "object": "model"},
]}


def ok_transport(seen):
    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json=PAYLOAD)
    return httpx.MockTransport(handler)


def status_transport(code):
    return httpx.MockTransport(lambda request: httpx.Response(code, json={}))


def timeout_transport():
    def handler(request):
        raise httpx.ConnectTimeout("boom", request=request)
    return httpx.MockTransport(handler)


async def main():
    # 1) 读得到 -> 用厂商的数（不同模型各自不同）
    ML.clear_cache()
    seen = []
    tr = ok_transport(seen)
    v = await ML.output_limit("http://127.0.0.1:2048/v1", "k", "gemini-4-hydrogen", transport=tr)
    check(v == 65536, "读到 output_token_limit = 65536")
    v2 = await ML.output_limit("http://127.0.0.1:2048/v1", "k", "gemini-4-carbon", transport=tr)
    check(v2 == 32768, "同服务商不同模型各自取（4-carbon = 32768）")
    check(len(seen) == 2, "两个模型 -> 查了两次（缓存按 模型 分键）")

    # 2) 缓存命中：同一个模型再问不再请求
    v3 = await ML.output_limit("http://127.0.0.1:2048/v1", "k", "gemini-4-hydrogen", transport=tr)
    check(v3 == 65536 and len(seen) == 2, "缓存命中：第二次不再发请求")

    # 3) 字符串数字 / 0 / 负数 / 没字段
    s1 = await ML.output_limit("http://x/v1", "k", "str-limit", transport=tr)
    check(s1 == 4096, "字符串 \"4096\" 也认")
    check(await ML.output_limit("http://x/v1", "k", "zero-limit", transport=tr) is None, "0 -> None")
    check(await ML.output_limit("http://x/v1", "k", "neg-limit", transport=tr) is None, "负数 -> None")
    check(await ML.output_limit("http://x/v1", "k", "no-limit-model", transport=tr) is None, "没这个字段 -> None")
    check(await ML.output_limit("http://x/v1", "k", "not-exist", transport=tr) is None, "模型不在列表里 -> None")

    # 4) 失败一律 None（绝不抛）
    ML.clear_cache()
    check(await ML.output_limit("http://y/v1", "k", "m", transport=status_transport(404)) is None, "404 -> None")
    check(await ML.output_limit("http://y/v1", "k", "m", transport=status_transport(500)) is None, "500 -> None")
    check(await ML.output_limit("http://y/v1", "k", "m", transport=timeout_transport()) is None, "超时 -> None")

    # 5) 失败结果缓存 60 秒（别一分钟打几十次），成功缓存 10 分钟
    ML.clear_cache()
    seen2 = []
    def boom(request):
        seen2.append(1)
        return httpx.Response(503, json={})
    tr2 = httpx.MockTransport(boom)
    await ML.output_limit("http://z/v1", "k", "m", transport=tr2)
    await ML.output_limit("http://z/v1", "k", "m", transport=tr2)
    check(len(seen2) == 1, "失败也缓存（60 秒内不重复打）")
    ML.clear_cache()
    await ML.output_limit("http://z/v1", "k", "m", transport=tr2)
    check(len(seen2) == 2, "clear_cache 后重新查")

    # 6) 空参数不请求
    ML.clear_cache()
    seen3 = []
    check(await ML.output_limit("", "k", "m", transport=ok_transport(seen3)) is None, "空 base_url -> None")
    check(await ML.output_limit("http://a/v1", "k", "", transport=ok_transport(seen3)) is None, "空 model -> None")
    check(len(seen3) == 0, "空参数一次请求都不发")

    if BAD:
        print("[FAIL] %d/%d" % (len(BAD), len(OK) + len(BAD)))
        for n in BAD:
            print("  -", n)
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
