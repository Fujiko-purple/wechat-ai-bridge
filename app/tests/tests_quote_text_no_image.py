# -*- coding: utf-8 -*-

from __future__ import annotations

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

_TMP = Path(tempfile.mkdtemp(prefix="quote-text-no-image-"))
os.environ.setdefault("WXBOT_TEST", "1")
os.environ["BOT_DATA_DIR"] = str(_TMP / "data")
os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "data")
os.environ.pop("BOT_USE_SELECTED", None)
os.environ.pop("BOT_ACCOUNT", None)

import app.bot as B  # noqa: E402  （必须在隔离环境变量之后 import）

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


def main():
    bot_cues = tuple(B._IMG_STRONG_CUES)

    # 1) 宽词不再命中；强图词仍命中
    for word in ("这个", "什么", "文字", "内容", "看到", "里面"):
        check(B._cue_hit("这个我不是跟你说过了吗" if word == "这个" else word) is False,
              f"1 宽词「{word}」不触发问图")
    for word in ("图", "照片", "截图", "表情", "动图", "视频", "表情包", "这张"):
        check(B._cue_hit(f"你看看{word}") is True, f"1 强图词「{word}」仍触发")
    check("图" in bot_cues and "这个" not in bot_cues, "1 强表只含图类词（不含「这个」）")

    # 构造：提问人 20 秒前发过一张图（在提问人时间窗内；⚠️ 别写死「300 秒」——
    #       时间窗来自 config 的 image_asker_window_seconds，v3 现在是 30 秒）
    raw_img = {"localId": 7, "serverId": "s7", "localType": 3,
               "sender": "wxid_a", "content": "[图片]"}
    st = SimpleNamespace(names={}, image_by_id={"wf:7": (900.0, raw_img, "wxid_a")})

    bot_file_text = "1. 卷总览（给每一卷定个死规矩）…… 卷末爆点事件：拿什么大高潮收尾"
    typed = "这个我不是跟你说过了吗"
    q_full = f"【引用 小助手 的话：{bot_file_text}】{chr(10)}{typed}"

    picked, why = B.pick_images_for_turn(
        st, q_full, asker="成员甲一", asker_wxid="wxid_a",
        quote_text=bot_file_text, cue_text=typed, now=1000.0)
    check(picked == [], "2 引用文字 + 泛泛一句 -> 不带旧图（用户报的 bug）")
    check("引用的是文字" in why, "2 理由说明是引用文字")

    # 3) 引用文字 -> 即使说“这张图”也不自动带旧图；要看图请引用图/直接发图
    picked, why = B.pick_images_for_turn(
        st, q_full, asker="成员甲一", asker_wxid="wxid_a",
        quote_text=bot_file_text, cue_text="这张图你看看", now=920.0)
    check(picked == [], "3 引用文字 -> 不自动带旧图")
    check("引用的是文字" in why, "3 理由说明是引用文字")

    # 4) 引用的是图片占位符 -> 照常取图
    picked, _why = B.pick_images_for_turn(
        st, "【引用：图片】", asker="成员甲一", asker_wxid="wxid_a",
        quote_text="[图片]", cue_text="", now=920.0)
    check(len(picked) == 1, "4 引用图片占位符 -> 照常取图")

    # 5) explicit 优先级不变
    explicit = [{"localId": 9, "localType": 3, "sender": "wxid_a"}]
    picked, why = B.pick_images_for_turn(
        st, "随便", quote_text=bot_file_text, cue_text="", explicit=explicit, now=1000.0)
    check(picked == explicit, "5 explicit 参数优先")

    print("\n".join("  [OK] " + n for n in OK))
    print("\n".join("  [FAIL] " + n for n in BAD))
    print("\n[OK] 共 %d 项检查通过" % len(OK) if not BAD
          else "\n[FAIL] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)))
    return 1 if BAD else 0


if __name__ == "__main__":
    sys.exit(main())
