# -*- coding: utf-8 -*-
"""错误文案归类回归（2026-11-25）：403 不再一律是「密钥无效」。

起因：2026-11-25 12:11 起 ais2api 全挂，日志写着「密钥无效」，我照着查了半天密钥，
      实际是 Google 的 403 Region not supported；另一批 403 是 Cloudflare 的 error code 1010。
      这两种跟密钥一点关系没有，归类错了会把排查方向带偏。
"""
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from llm.support.errors import _brief_error, _TTFBTimeout, error_record  # noqa: E402

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


class FakeErr(Exception):
    """带 status_code 的假异常（对齐 openai 的 APIStatusError）。"""

    def __init__(self, msg, status=None):
        super().__init__(msg)
        if status is not None:
            self.status_code = status


class ConnErr(Exception):
    def __init__(self, msg="connection reset"):
        super().__init__(msg)


def main():
    got = _brief_error(FakeErr("Error code: 403 - Region not supported.", 403))
    check(got.startswith("地区不支持"), "403 Region not supported -> 地区不支持（不是密钥）")

    got = _brief_error(FakeErr("error code: 1010", 403))
    check(got.startswith("被 Cloudflare 拦"), "403 1010 -> 被 Cloudflare 拦")

    got = _brief_error(FakeErr("Forbidden", 403))
    check(got.startswith("被拒（403"), "403 其它 -> 被拒（留 body 自己看）")

    got = _brief_error(FakeErr("AuthenticationError: invalid api key", 401))
    check(got.startswith("密钥无效"), "401 -> 密钥无效")

    got = _brief_error(FakeErr("rate limit exceeded", 429))
    check(got == "被限流", "429 -> 被限流")

    got = _brief_error(FakeErr("bad gateway", 502))
    check(got == "服务端错误", "502 -> 服务端错误")

    # 正文里带 403、但异常没有 status_code（老写法）也要认得
    got = _brief_error(FakeErr("HTTP 403 Forbidden"))
    check("密钥无效" not in got, "无 status_code 的纯文本 403 不再说成密钥无效")

    got = _brief_error(_TTFBTimeout("首字节超时"))
    check(got.startswith("首字节超时"), "首字节超时归类不变")

    got = _brief_error(ConnErr())
    check(got.startswith("连不上"), "连接错误归类不变")

    # ---- error_record：分类 + 上游原文（记录/日志的唯一出口）----
    rec = error_record(FakeErr("Error code: 403 - {'error': {'message': 'Region not supported.'}}", 403))
    check(rec.startswith("地区不支持") and "Region not supported" in rec,
          "error_record 带上游原文（今天缺的就是这句）")
    check("APIStatusError" not in rec, "类名取自真实异常类型，不乱写")

    rec = error_record(FakeErr("boom\n\n  多行  文本"))
    check("\n" not in rec, "error_record 把换行压平（日志/JSON 不被撑爆）")

    longmsg = "x" * 500
    rec = error_record(FakeErr(longmsg))
    check(len(rec) <= 260 and rec.endswith("…"), "error_record 默认截断 200 字")
    rec_log = error_record(FakeErr(longmsg), log=True)
    check(len(rec_log) < len(rec), "log=True 更短（给日志行用）")

    check(error_record(FakeErr("")), "空消息也能给出分类，不返回空串")

    if BAD:
        print("[FAIL] %d/%d 项失败" % (len(BAD), len(OK) + len(BAD)))
        for n in BAD:
            print("  -", n)
        return 1
    print("[OK] 共 %d 项检查通过" % len(OK))
    return 0


if __name__ == "__main__":
    sys.exit(main())
