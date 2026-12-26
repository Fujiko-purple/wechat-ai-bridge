# -*- coding: utf-8 -*-
"""一轮对话的图片准备（chat/turn_images.py）。

从 app/bot.py 的 _fetch_turn_images 抽出：取图、压缩、图片说明校准、
“看不到图”提示、@ 占位文案收尾。行为与原实现逐字一致；网络/压缩/说明
全部通过显式依赖注入，模块不读 bot 全局。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable


@dataclass(frozen=True)
class TurnImageDeps:
    """取图链的显式依赖。"""

    fetch_image: Callable[[Any, Any], Awaitable[Any]]
    wf: Any
    prepare_image: Callable[..., Any]
    describe_sources: Callable[..., str]
    plausible: Callable[[bytes], bool]
    cue_hit: Callable[[str], bool]
    logger: logging.Logger


@dataclass(frozen=True)
class TurnImages:
    """取图结果：真正要送的图、可能被改写的问题、只描述真图的说明。"""

    images: list
    question: str
    note: str


async def fetch_turn_images(*, names: dict, msg: dict, raw_msg: Any, speaker: str,
                            sender_raw: str, quoted_ids: Any, qtext: str,
                            image_raw: Any, img_note: str, question: str,
                            question_placeholder: bool, typed_question: str = "",
                            deps: TurnImageDeps) -> TurnImages:
    images: list = []
    _ok_raws: list = []          # 真正取到并会送出去的那几张（说明只按它们写）
    _raw_bytes = 0
    for _raw in (image_raw or []):
        try:
            got = await deps.fetch_image(deps.wf, _raw)
            if got and deps.plausible(got[0]):
                _raw_bytes += len(got[0])
                images.append(deps.prepare_image(*got))   # 太大就压（省 token）
                _ok_raws.append(_raw)
            elif got:
                deps.logger.warning(
                    f"🖼️ 取到的图片数据不可用（只有 {len(got[0])} 字节）-> 当没图"
                    f"（task-121：8 字节假图就是这么混进来的）")
        except Exception as e:                                    # noqa: BLE001
            deps.logger.warning(f"取图失败（跳过这张）：{e}")
    if images:
        _sent = sum(len(b) for b, _ in images)
        deps.logger.info(
            f"🖼️  取到 {len(images)} 张图：原始 {_raw_bytes:,} 字节 -> 送模型 {_sent:,} 字节"
            f"（base64 约 {_sent * 4 // 3:,} 字符）")
    elif image_raw:
        deps.logger.warning("一张图都没取到，只按文字回")

    # 图片说明必须与真正送出的图一致；没有真图就撤销说明，避免模型幻觉。
    if image_raw and len(_ok_raws) != len(image_raw):
        _before = img_note
        img_note = (deps.describe_sources(_ok_raws, names, asker=speaker,
                                          asker_wxid=sender_raw, quoted_ids=quoted_ids)
                    if _ok_raws else "")
        if _before != img_note:
            deps.logger.warning(
                f"🖼️ 实际只取到 {len(_ok_raws)}/{len(image_raw)} 张 -> "
                + ("改写成：" + img_note if img_note
                   else "**撤销【图片说明】**（只按文字回，不让 AI 以为有图）"))

    # 只有用户明确提到图/本条就是图/引用了图时，才说“看不到图”；自动挑图失败保持静默。
    _explicit_img = (msg.get("localType") in (3, 47) or bool(quoted_ids)
                     or bool(qtext and deps.cue_hit(typed_question)))
    if image_raw and not _ok_raws and _explicit_img:
        _no_img_hint = ("（这一轮用户引用了/发了图片，但系统没能取到图片 —— 你看不到这张图。"
                        "如果问题涉及图片内容，就直说「图没看到/看不清，重发一下或描述下」，"
                        "不要猜图里是什么、也不要用检索到的其它文章硬套。）")
        question = (_no_img_hint + chr(10) + question) if question else _no_img_hint

    # @ 没打字的占位文案，等取图结果出来再定。
    if question_placeholder:
        if _ok_raws:
            question = question.replace(
                "（对方 @ 了你但没打字）",
                "（对方 @ 了你但没打字，只发了/引用了这张图 —— 看图自然回应）")
        elif (raw_msg or {}).get("quote"):
            question = question.replace(
                "（对方 @ 了你但没打字）",
                "（对方 @ 了你但没打字，似乎引用了某条消息但系统拿不到内容 —— 可以让对方直接说/重发）")
        else:
            question = question.replace(
                "（对方 @ 了你但没打字）",
                "（对方 @ 了你但没打字 —— 可能只是叫你一下或想让你接话，自然回应就好）")
    return TurnImages(images=images, question=question, note=img_note)
