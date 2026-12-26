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
except Exception:  # noqa: BLE001
    pass

_TMP = Path(tempfile.mkdtemp(prefix="image-after-reply-"))
os.environ.setdefault("WXBOT_TEST", "1")
os.environ["WXBOT_SELF_CONTAINED"] = "1"   # 让本测试读 v3 config（30 秒窗口），不读 v1 legacy 配置
os.environ["BOT_DATA_DIR"] = str(_TMP / "data")
os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "data")
os.environ.pop("BOT_USE_SELECTED", None)
os.environ.pop("BOT_ACCOUNT", None)

import app.bot as B  # noqa: E402

OK, BAD = [], []


def check(cond, name):
    (OK if cond else BAD).append(name)


def img(local_id: int, sender: str = "wxid_a") -> dict:
    return {"localId": local_id, "serverId": f"s{local_id}", "localType": 3,
            "sender": sender, "content": "[图片]"}


def main():
    old = img(1)
    new = img(2)
    # 旧图 970，机器人 980 回复过；新图 990，1000 提问 -> 只应带新图
    st = SimpleNamespace(names={}, image_by_id={"wf:1": (970.0, old, "wxid_a"),
                                                "wf:2": (990.0, new, "wxid_a")})
    picked, why = B.pick_images_for_turn(
        st, "识别新的这张", asker="群友", asker_wxid="wxid_a",
        now=1000.0, since=980.0)
    check([x.get("serverId") for x in picked] == ["s2"], "1 上一回复后的新图只带新图")
    check("上一回复" in why or "边界" in why, "1 理由说明跨轮边界")

    # 同一批连发（机器人在 900 回复过，两张都在之后）-> 两张都带
    picked, _ = B.pick_images_for_turn(
        st, "这两张都看看", asker="群友", asker_wxid="wxid_a",
        now=1000.0, since=900.0)
    check([x.get("serverId") for x in picked] == ["s1", "s2"], "2 同一批连发两张都带")

    # 兼容旧调用：不传 since 时保持原行为（两张都在窗口内）
    picked, _ = B.pick_images_for_turn(
        st, "看看图", asker="群友", asker_wxid="wxid_a", now=1000.0)
    check(len(picked) == 2, "3 旧调用默认不带 since，行为不变")


    #    15:37:45 连发 3 张 -> 15:38:22 提问，只差 36 秒就被全丢。现在默认 180 秒：

    #    · 181 秒前发的图：仍然不带（"宁可少带也别乱带"这条不许破）
    just_now = SimpleNamespace(names={}, image_by_id={"wf:4": (964.0, img(4), "wxid_a")})
    picked, _ = B.pick_images_for_turn(
        st=just_now, question="这套好看吗", asker="群友", asker_wxid="wxid_a", now=1000.0,
        window=180.0)
    check([x.get("serverId") for x in picked] == ["s4"], "4a 36 秒前发的图要带（真实复现的间隔）")
    stale = SimpleNamespace(names={}, image_by_id={"wf:3": (819.0, img(3), "wxid_a")})
    picked, _ = B.pick_images_for_turn(
        st=stale, question="识别一下", asker="群友", asker_wxid="wxid_a", now=1000.0,
        window=180.0)
    check(picked == [], "4b 超过 180 秒的图不自动带")
    # 窗口 0 = 关闭「自动带提问人的图」（只剩当前图/引用图那两条路）
    picked, why = B.pick_images_for_turn(
        st=just_now, question="这套好看吗", asker="群友", asker_wxid="wxid_a", now=1000.0,
        window=0)
    check(picked == [], "4c 窗口=0 -> 不自动带图")

    sticker = img(3)
    sticker["localType"] = 47
    sst = SimpleNamespace(names={}, image_by_id={"wf:3": (995.0, sticker, "wxid_a")})
    picked, _ = B.pick_images_for_turn(
        sst, "在吗", asker="群友", asker_wxid="wxid_a", now=1000.0)
    check(picked == [], "5 表情包默认不自动带")
    picked, _ = B.pick_images_for_turn(
        sst, "这个表情啥意思", asker="群友", asker_wxid="wxid_a", now=1000.0,
        allow_stickers=True)
    check([x.get("serverId") for x in picked] == ["s3"], "5 明确问表情才带表情包")
    picked, _ = B.pick_images_for_turn(
        sst, "在吗", explicit=[sticker], asker="群友", asker_wxid="wxid_a", now=1000.0)
    check([x.get("serverId") for x in picked] == ["s3"], "5 当前/引用表情包仍可显式带")

    # 🔴 2026-12-06（用户：「最大数量好像写死在代码里面 是 3 张 多的就不能一起带过去了」）：
    #    张数现在跟时间窗一样**每轮现读**网页设置（kv['img_window'].max_count）。
    five = [img(i) for i in range(1, 6)]
    st5 = SimpleNamespace(names={}, image_by_id={
        "wf:%d" % i: (990.0 + i, five[i - 1], "wxid_a") for i in range(1, 6)})

    class _KV:
        def kv_get(self, key, default=""):
            return '{"max_count": 2}'

    _old_store, _old_cfg = getattr(B, "store", None), getattr(B, "IMG_CFG", None)
    try:
        B.store, B.IMG_CFG = _KV(), {}
        picked, _ = B.pick_images_for_turn(
            st5, "这几张都看看", asker="群友", asker_wxid="wxid_a", now=1000.0)
        check([x.get("serverId") for x in picked] == ["s4", "s5"],
              "6a 网页设 2 张 -> 只带最近 2 张（原来是写死的 3）")
        B.store = None
        picked, _ = B.pick_images_for_turn(
            st5, "这几张都看看", asker="群友", asker_wxid="wxid_a", now=1000.0)
        check([x.get("serverId") for x in picked] == ["s3", "s4", "s5"],
              "6b 没设置时默认还是 3 张（老行为不变）")
    finally:
        B.store, B.IMG_CFG = _old_store, _old_cfg

    print("\n".join("  [OK] " + n for n in OK))
    print("\n".join("  [FAIL] " + n for n in BAD))
    print("\n[OK] 共 %d 项检查通过" % len(OK) if not BAD
          else "\n[FAIL] 共 %d 项检查通过，%d 项失败" % (len(OK), len(BAD)))
    return 1 if BAD else 0


if __name__ == "__main__":
    sys.exit(main())
