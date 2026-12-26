# -*- coding: utf-8 -*-
"""发送适配器 —— 读/写分离，写这一侧可替换

mode:
  manual : 只打印（并复制到剪贴板），由你手动发进群 —— 零风险
  uia    : 用 UIA 模拟操作微信窗口（需 pip install uiautomation pyperclip）
  hook   : WeChat-Hook POST /SendTextMsg（注入方案，风险高）
"""

import asyncio
import logging
from pathlib import Path
from typing import Protocol

import httpx

from net import egress as _egress

log = logging.getLogger("sender")


class Sender(Protocol):
    async def send_text(self, group_id: str, text: str) -> bool: ...
    async def send_image(self, group_id: str, path: str) -> bool: ...


class ManualSender:
    """零风险：把回复打印出来 + 复制到剪贴板，你手动粘贴发送"""

    def __init__(self, bot_name: str):
        self.bot_name = bot_name

    async def send_text(self, group_id: str, text: str) -> bool:
        print("\n" + "=" * 60)
        print(f"  【待发送】{self.bot_name}: {text}")
        print("=" * 60 + "\n")
        try:
            import os
            if os.getenv("BRIDGE_COPY_REPLY") != "1":
                return True
            import pyperclip  # 可选
            pyperclip.copy(text)
            log.info("已复制到剪贴板，直接去群里 Ctrl+V 发送")
        except Exception:
            log.info("（装 pyperclip 可自动复制到剪贴板）")
        return True

    async def send_image(self, group_id: str, path: str) -> bool:
        print(f"  【待发送表情】{path}（请手动拖进群里）")
        return True


class UiaSender:
    """UIA 路线：定位微信输入框 → 粘贴 → 回车（不注入进程）"""

    def __init__(self, group_display_name: str, bot_name: str):
        self.group_display_name = group_display_name
        self.bot_name = bot_name

    async def send_text(self, group_id: str, text: str) -> bool:
        if is_test_process():
            log.warning("[TEST] 拦下真发送（测试进程绝不发群）：%s <- %s", group_id, str(text)[:50])
            return False
        try:
            import uiautomation as auto
            import pyperclip
        except ImportError:
            log.error("需要 pip install uiautomation pyperclip")
            return False

        import time
        try:
            wx = auto.WindowControl(searchDepth=1, ClassName="WeChatMainWndForPC")
            if not wx.Exists(3, 1):
                # 微信4.x 窗口类名可能不同，退化为按名字找
                wx = auto.WindowControl(searchDepth=1, Name="微信")
            if not wx.Exists(3, 1):
                log.error("找不到微信窗口")
                return False

            wx.SetActive()
            time.sleep(0.4)

            # 在会话列表里点开目标群
            session = wx.ListItemControl(Name=self.group_display_name)
            if session.Exists(3, 1):
                session.Click(simulateMove=False)
                time.sleep(0.5)

            pyperclip.copy(text)
            time.sleep(0.2)
            # Ctrl+V 粘贴
            wx.SendKeys("{Ctrl}v", waitTime=0.1)
            time.sleep(0.4)
            wx.SendKeys("{Enter}", waitTime=0.1)
            log.info("UIA 发送完成")
            return True
        except Exception as e:
            log.error(f"UIA 发送失败: {e}", exc_info=True)
            return False

    async def send_image(self, group_id: str, path: str) -> bool:
        # 微信 4.x 控件树是空的，UIA 定位不到输入框的图片按钮 —— 不支持
        log.warning("UIA 模式不支持发表情（微信 4.x 控件树为空）")
        return False


def is_test_process() -> bool:

    try:
        from prompts import prompt_log
        return bool(prompt_log._is_test_run())
    except Exception:                                          # noqa: BLE001
        return False


def _ascii_stage(path: str) -> "Path | None":
    """把文件复制到一个纯 ASCII 路径，返回新路径；不需要时就返回 None。

    hook 的 SendImage 在路径含非 ASCII 字符时会 500（见 send_image 的说明）。
    文件名本身是 md5（ASCII），只有上级目录带中文 —— 所以拷到 C:/wbstickers/ 就行。
    """
    try:
        from pathlib import Path as _P
        src = _P(path)
        if src.as_posix().isascii():
            return None                      # 本来就是纯 ASCII，不用折腾
        import os as _os
        import shutil as _sh
        base = _os.environ.get("WB_STICKER_STAGE") or "C:/wbstickers"
        dst_dir = _P(base)
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / src.name
        # 内容没变就不重复拷
        if not dst.exists() or dst.stat().st_size != src.stat().st_size:
            _sh.copy2(src, dst)
        if dst.as_posix().isascii():
            return dst
    except Exception as e:
        log.warning(f"暂存到 ASCII 路径失败（将直接用原路径试）：{e}")
    return None


class HookSender:
    """WeChat-Hook：POST /SendTextMsg，group_id 传 xxx@chatroom"""

    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")
        self._http: "httpx.AsyncClient | None" = None
        self._http_loop_key = 0

    def _client(self, timeout: float) -> httpx.AsyncClient:
        """复用同一个 AsyncClient（理由同 weflow_client._client）。

        🔴 原来每次发送都 new 一个 client -> 每次都要 create_default_context()，
           这台机器上单次要好几秒 —— 也就是说**每一条回复都被硬生生拖慢几秒**。
           发送是低频操作，但"低频"不等于"可以每次重建"。
        ⚠️ 按事件循环缓存：测试脚本反复 asyncio.run 时不会踩 "Event loop is closed"。
        """
        # 🔴 task-134（审计发现）：线上出现过一次「name 'asyncio' is not defined」，
        #    导致**整条回复没发出去**（用户 @ 了收不到）。全文件明明 import 了 asyncio ——
        #    最可能是「模块被半初始化时被另一个线程用到」（当时测试/机器人混跑）。

        import asyncio as _asyncio
        loop = _asyncio.get_running_loop()
        key = id(loop)
        if self._http is None or self._http_loop_key != key or self._http.is_closed:
            # Hook 地址默认是 127.0.0.1:30001。统一由 egress 判断：

            self._http = _egress.async_client(self.base, timeout=timeout)
            self._http_loop_key = key
        return self._http

    async def aclose(self) -> None:
        """关掉复用的 client（测试用）。不调也没关系。"""
        c, self._http = self._http, None
        self._http_loop_key = 0
        if c is not None and not c.is_closed:
            try:
                await c.aclose()
            except Exception:                                    # noqa: BLE001
                pass

    async def send_text(self, group_id: str, text: str) -> bool:
        if is_test_process():
            log.warning("[TEST] 拦下真发送（测试进程绝不发群）：%s <- %s", group_id, str(text)[:50])
            return False
        try:
            r = await self._client(30).post(
                f"{self.base}/SendTextMsg",
                json={"wxidorgid": group_id, "msg": text},
            )
            raw = r.text or ""
            try:
                data = r.json()
            except Exception as e:  # noqa: BLE001
                # 空 body / HTML / 网关错误页都走这里；必须把 HTTP 状态和原始
                # body 带出来，否则只看到 JSONDecodeError 无法判断是 Hook 还是
                # 微信侧失败。
                log.error(
                    "Hook 发送失败（%s）: HTTP %s，body_len=%d，body=%r",
                    type(e).__name__, r.status_code, len(raw), raw[:300],
                )
                return False
            ok = data.get("ret") == 0
            if ok:
                log.info("Hook 发送成功: %s", data)
            else:
                log.warning(
                    "Hook 发送失败: HTTP %s，body_len=%d，body=%r",
                    r.status_code, len(raw), raw[:300],
                )
            return ok
        except Exception as e:
            # ⚠️ 带上异常类型：以前只打 message，「name 'asyncio' is not defined」这种
            #    看不出是哪一类错（task-134 排查时就被这个绊了一下）。
            log.error(f"Hook 发送失败（{type(e).__name__}）: {e}")
            return False

    async def send_image(self, group_id: str, path: str) -> bool:

        if is_test_process():
            log.warning("[TEST] 拦下真发图（测试进程绝不发群）：%s <- %s", group_id, path)
            return False
        stage = _ascii_stage(path)
        if stage is not None:
            path = str(stage)
        try:
            r = await self._client(60).post(
                f"{self.base}/SendImgMsg",
                json={"wxidorgid": group_id, "path": str(path)},
            )
            raw = r.text or ""
            try:
                data = r.json()
            except Exception as e:  # noqa: BLE001
                log.error(
                    "Hook 发表情失败（%s）: HTTP %s，body_len=%d，body=%r",
                    type(e).__name__, r.status_code, len(raw), raw[:300],
                )
                return False
            ok = data.get("ret") == 0
            if ok:
                log.info("Hook 发表情成功: %s", data)
            else:
                log.warning(
                    "Hook 发表情失败: HTTP %s，body_len=%d，body=%r",
                    r.status_code, len(raw), raw[:300],
                )
            return ok
        except Exception as e:
            log.error(f"Hook 发表情失败（{type(e).__name__}）: {e}")
            return False


def build_sender(cfg: dict, group_display_name: str):
    mode = (cfg.get("mode") or "manual").lower()
    if mode == "uia":
        log.info("发送方式：UIA")
        return UiaSender(group_display_name, cfg.get("bot_name", ""))
    if mode == "hook":
        log.info("发送方式：WeChat-Hook（注入，风险高）")
        return HookSender(cfg.get("hook_base_url", "http://127.0.0.1:30001"))
    log.info("发送方式：manual（零风险，需人工发送）")
    return ManualSender(cfg.get("bot_name", "AI"))
