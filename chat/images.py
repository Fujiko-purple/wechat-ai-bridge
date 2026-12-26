# -*- coding: utf-8 -*-
"""图片压缩（2026-10-25 从 app/bot.py 下沉）。

为什么单独成模块：压缩是纯字节变换 + 配置，不依赖群状态；放这里能被 bot 调用、也能直接单测。
两条闸门（字节 / 最长边）的理由见函数 docstring；所有失败都退回原图，绝不影响看图。
"""


def compress_image(data: bytes, mime: str = "image/jpeg", *, enabled: bool = True,
                   max_bytes: int = 1024 * 1024, max_dim: int = 1024, quality: int = 75,
                   log=None) -> tuple[bytes, str, bool]:
    """图太大就压一下 -> (bytes, mime, 是否压过)。

    两道闸门，满足任意一条就压：字节 > max_bytes，或最长边 > max_dim。
    硬保证：压缩失败退回原图；压完反而更大退回原图；两道闸门都没超就一个字都不动。
    """
    max_bytes = int(max_bytes)
    max_dim = int(max_dim)
    quality = int(quality)
    if not data or not enabled:
        return data, mime, False
    if max_bytes <= 0 and max_dim <= 0:
        return data, mime, False
    try:
        import io as _io
        from PIL import Image
        with Image.open(_io.BytesIO(data)) as im:
            im.load()
            too_big = max_bytes > 0 and len(data) > max_bytes
            too_wide = max_dim > 0 and max(im.size) > max_dim
            if not (too_big or too_wide):
                return data, mime, False
            if max_dim > 0 and max(im.size) > max_dim:
                im.thumbnail((max_dim, max_dim), Image.LANCZOS)
            # JPEG 不支持透明通道：RGBA/LA/P 先摊到白底再转 RGB（透明区变黑很难看）。
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGBA")
                bg = Image.new("RGB", im.size, (255, 255, 255))
                bg.paste(im, mask=im.split()[-1])
                im = bg
            elif im.mode != "RGB":
                im = im.convert("RGB")
            buf = _io.BytesIO()
            im.save(buf, format="JPEG", quality=quality, optimize=True)
            out = buf.getvalue()
    except Exception as e:
        if log is not None:
            log.warning(f"图片压缩失败（退回原图，不影响看图）：{type(e).__name__}: {e}")
        return data, mime, False
    if len(out) >= len(data):
        if log is not None:
            log.info(f"🗜️ 压完反而更大（{len(data):,} -> {len(out):,} 字节），保留原图")
        return data, mime, False
    return out, "image/jpeg", True


def prepare_image_for_model(data: bytes, mime: str = "image/jpeg", *, enabled: bool = True,
                            max_bytes: int = 1024 * 1024, max_dim: int = 1024, quality: int = 75,
                            log=None) -> tuple[bytes, str]:
    """取到图之后、送模型之前过一道压缩，并把省了多少写进日志。失败原样退回。"""
    out, out_mime, squeezed = compress_image(
        data, mime, enabled=enabled, max_bytes=max_bytes, max_dim=max_dim,
        quality=quality, log=log)
    if squeezed and log is not None:
        saved = (1 - len(out) / max(1, len(data))) * 100
        log.info(f"🗜️ 图片压缩：{len(data):,} -> {len(out):,} 字节（省 {saved:.0f}%，"
                 f"base64 约 {len(out) * 4 // 3:,} 字符）")
    return out, out_mime
