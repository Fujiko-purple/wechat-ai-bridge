# -*- coding: utf-8 -*-
"""chat/images.py 压缩纯函数回归（2026-10-25 下沉）。"""
import io
import os
import sys

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from PIL import Image

from chat.images import compress_image, prepare_image_for_model

RESULTS = {"pass": 0, "fail": 0}


def check(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def make_jpeg(w=64, h=64):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (200, 30, 30)).save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def case_compress():
    data = make_jpeg(64, 64)
    out, mime, squeezed = compress_image(data, "image/jpeg", enabled=True,
                                         max_bytes=100, max_dim=32, quality=60)
    check(squeezed is True, "超阈值 -> 压缩")
    check(mime == "image/jpeg", "输出 mime 为 jpeg")
    check(len(out) < len(data), "输出比原图小")
    with Image.open(io.BytesIO(out)) as im:
        check(max(im.size) <= 32, "最长边压到 <= 32")


def case_noop():
    data = make_jpeg(16, 16)
    out, mime, squeezed = compress_image(data, "image/jpeg", enabled=False)
    check(out == data and mime == "image/jpeg" and squeezed is False, "关闭 -> 原样返回")
    out2, _, sq2 = compress_image(data, "image/jpeg", enabled=True, max_bytes=0, max_dim=0)
    check(out2 == data and sq2 is False, "两道闸门都关 -> 原样返回")


def case_bad_bytes():
    bad = b"not-an-image" * 10
    out, mime, squeezed = compress_image(bad, "image/jpeg", enabled=True,
                                         max_bytes=1, max_dim=1)
    check(out == bad and mime == "image/jpeg" and squeezed is False, "坏数据 -> 退回原图")


def case_prepare():
    data = make_jpeg(64, 64)
    out, mime = prepare_image_for_model(data, "image/jpeg", enabled=True,
                                        max_bytes=100, max_dim=32, quality=60)
    check(mime == "image/jpeg" and len(out) < len(data), "prepare 也压缩")


def main():
    case_compress()
    case_noop()
    case_bad_bytes()
    case_prepare()
    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败" % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
