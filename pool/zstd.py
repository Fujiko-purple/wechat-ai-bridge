# -*- coding: utf-8 -*-

from __future__ import annotations

import shutil
import subprocess

#: zstd 帧魔数（设计 §4.5.3）
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
#: 解压输出上限（1 MiB）
DEFAULT_MAX_OUTPUT = 1 << 20
#: 命令行兜底的超时（秒）
CLI_TIMEOUT = 10

_BACKENDS = ("zstandard", "pyzstd", "zstd-cli")


def _module(name):
    try:
        return __import__(name)
    except Exception:  # noqa: BLE001 - 没装/装坏了都当不可用
        return None


def backend() -> str:
    """当前可用的解码后端：zstandard / pyzstd / zstd-cli / ""（都没有）。"""
    if _module("zstandard") is not None:
        return "zstandard"
    if _module("pyzstd") is not None:
        return "pyzstd"
    if shutil.which("zstd"):
        return "zstd-cli"
    return ""


def available() -> bool:
    """有没有任何可用的 zstd 解码途径。"""
    return bool(backend())


def probe() -> dict:
    """自检（启动日志/文档用）：每个后端的可用性 + 版本/路径。"""
    zstandard = _module("zstandard")
    pyzstd = _module("pyzstd")
    cli = shutil.which("zstd") or ""
    return {
        "zstandard": bool(zstandard),
        "zstandard_version": str(getattr(zstandard, "__version__", "")) if zstandard else "",
        "pyzstd": bool(pyzstd),
        "zstd_cli": cli,
        "backend": backend(),
        "available": available(),
        "magic": ZSTD_MAGIC.hex(),
        "max_output_size": DEFAULT_MAX_OUTPUT,
        "install_hint": install_hint(),
    }


def install_hint() -> str:
    return ("缺少 zstd 解码库：请执行 pip install zstandard"
            "（或 pip install pyzstd；也可把 zstd 命令行放进 PATH）。"
            "本模块不会自动安装任何包。")


def is_zstd(blob) -> bool:
    """按魔数判断是不是 zstd 帧（ctype 不可靠时用这个兜底）。"""
    if not isinstance(blob, (bytes, bytearray)):
        return False
    return bytes(blob[:4]) == ZSTD_MAGIC


def _decompress(blob: bytes, max_output_size: int) -> bytes:
    name = backend()
    if name == "zstandard":
        import zstandard
        # 帧头声明的大小先看一眼，明显超限就不解（省内存也防炸）
        try:
            declared = zstandard.frame_content_size(blob)
        except Exception:  # noqa: BLE001 - 未知大小交给 max_output_size 兜
            declared = -1
        if declared and declared > max_output_size:
            raise ValueError("zstd 声明输出 %d 字节，超过上限 %d"
                             % (declared, max_output_size))
        return zstandard.ZstdDecompressor().decompress(
            blob, max_output_size=max_output_size)
    if name == "pyzstd":
        import pyzstd
        out = pyzstd.decompress(blob)
        if len(out) > max_output_size:
            raise ValueError("zstd 输出 %d 字节，超过上限 %d"
                             % (len(out), max_output_size))
        return out
    if name == "zstd-cli":
        proc = subprocess.run([shutil.which("zstd"), "-d", "-c", "-q"],
                              input=blob, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=CLI_TIMEOUT)
        if proc.returncode != 0:
            raise ValueError("zstd 命令行解压失败：%s"
                             % proc.stderr.decode("utf-8", "replace")[:200])
        if len(proc.stdout) > max_output_size:
            raise ValueError("zstd 输出超过上限 %d" % max_output_size)
        return proc.stdout
    raise RuntimeError(install_hint())


def decode_with_status(blob, ctype=0, *, max_output_size: int = DEFAULT_MAX_OUTPUT) -> dict:
    """返回 {"text", "status", "backend"}，给日志/指标用。

    status: empty / text / plain / zstd / zstd_failed / too_large / no_backend
    """
    if blob is None:
        return {"text": "", "status": "empty", "backend": backend()}
    if isinstance(blob, str):
        return {"text": blob, "status": "text", "backend": backend()}
    payload = bytes(blob)
    if not payload:
        return {"text": "", "status": "empty", "backend": backend()}
    compressed = int(ctype or 0) == 4 or is_zstd(payload)
    if not compressed:
        return {"text": payload.decode("utf-8", "replace"), "status": "plain",
                "backend": backend()}
    if not available():
        return {"text": "", "status": "no_backend", "backend": ""}
    try:
        raw = _decompress(payload, int(max_output_size))
    except Exception as exc:  # noqa: BLE001 - 畸形/超限都不许抛给调用方
        status = "too_large" if "超过上限" in str(exc) else "zstd_failed"
        return {"text": "", "status": status, "backend": backend()}
    return {"text": raw.decode("utf-8", "replace"), "status": "zstd",
            "backend": backend()}


def decode_content(blob, ctype=0, *, max_output_size: int = DEFAULT_MAX_OUTPUT) -> str:
    """同 design §4.5.3 的 decode_content：解不出来就空串，不抛异常。"""
    return decode_with_status(blob, ctype,
                              max_output_size=max_output_size)["text"]


__all__ = ["ZSTD_MAGIC", "DEFAULT_MAX_OUTPUT", "CLI_TIMEOUT", "backend",
           "available", "probe", "install_hint", "is_zstd", "decode_content",
           "decode_with_status"]
