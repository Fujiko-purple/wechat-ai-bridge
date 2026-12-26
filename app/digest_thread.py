# -*- coding: utf-8 -*-

from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger("bot.digest_thread")

#: 停止后等待线程退出调度循环的上限（秒）—— join 用，不能拖死热切/关停
JOIN_TIMEOUT = 1.0

__all__ = ["DigestWorker", "JOIN_TIMEOUT"]


class DigestWorker:


    def __init__(self, cfg, db_path: str = "", *, account_id: str = "",
                 name: str = "member-digest", logger=None, stop_event=None,
                 target=None, announce_account: bool = True):
        self.cfg = cfg if isinstance(cfg, dict) else {}
        self.db_path = str(db_path or "")
        self.account_id = str(account_id or "")
        self.name = str(name or "member-digest")
        self.log = logger or log
        self._external_stop = stop_event is not None
        self._stop = stop_event if stop_event is not None else threading.Event()
        self._target = target
        self._announce_account = bool(announce_account)
        self._thread = None
        self._started_at = 0.0
        self._finished = False
        self._error = ""
        self._lock = threading.Lock()

    # ---------- 只读 ----------
    @property
    def stop_event(self):

        return self._stop

    @property
    def running(self) -> bool:
        th = self._thread
        return bool(th is not None and th.is_alive())

    @property
    def started(self) -> bool:
        return self._thread is not None

    @property
    def error(self) -> str:
        return self._error

    def describe(self) -> dict:
        """纯读快照（不探测线程内部；json 可序列化）。"""
        return {
            "account_id": self.account_id,
            "name": self.name,
            "running": self.running,
            "started": self.started,
            "stopped": bool(self._stop.is_set()),
            "db_path": self.db_path,
            "started_at": self._started_at,
            "error": self._error,
        }

    # ---------- 生命周期 ----------
    def start(self) -> bool:
        """起线程（幂等：已在跑直接 True；配置关掉/没有库/import 失败返回 False，不抛）。"""
        with self._lock:
            if self.running:
                return True
            md = self.cfg.get("member_digest") or {}
            if not isinstance(md, dict):
                md = {}
            if not md.get("enabled", True):
                self.log.info("📝 群成员动态自动刷新：配置里关掉了（member_digest.enabled=false）")
                return False
            if not self.db_path:
                self.log.info("📝 群成员动态自动刷新：没有记忆库路径，不启动")
                return False
            target = self._target
            if target is None:
                try:
                    import memory.member_digest as digest
                except Exception as e:                       # noqa: BLE001
                    self.log.warning(f"群成员动态自动刷新不可用（import member_digest 失败）：{e}")
                    return False
                target = digest.run_scheduler
            # stop 过的 worker 若要复用必须能重新起：
            #   · 外部事件（默认启动的 _DIGEST_STOP）-> 清位（main finally 的契约不换对象）；

            if self._stop.is_set():
                if self._external_stop:
                    self._stop.clear()
                else:
                    self._stop = threading.Event()
            self._finished = False
            try:
                th = threading.Thread(target=self._run, args=(target,),
                                      name=self.name, daemon=True)
                th.start()
            except Exception as e:                           # noqa: BLE001
                self.log.warning(f"群成员动态自动刷新启动失败（机器人照常运行）：{e}")
                return False
            self._thread = th
            self._started_at = time.time()
            if self.account_id and self._announce_account:
                self.log.info("📝 群成员动态自动刷新已启动（账号 %s，后台线程，"
                              "每 %s 天一次，启动 %s 秒后第一次检查）",
                              self.account_id, md.get("refresh_days", 7),
                              md.get("startup_delay", 60))
            else:
                # 默认启动：与迁移前**逐字节相同**的一行
                self.log.info(f"📝 群成员动态自动刷新已启动（后台线程，每 {md.get('refresh_days', 7)} 天一次，"
                              f"启动 {md.get('startup_delay', 60)} 秒后第一次检查）")
            return True

    def _run(self, target) -> None:
        try:
            target(self.cfg, db_path=self.db_path,
                   log=lambda m: self.log.info(str(m)), stop=self._stop)
        except BaseException as e:                           # noqa: BLE001 - 守护线程绝不冒泡
            self._error = f"{type(e).__name__}: {e}"
            self.log.warning("群成员动态线程异常退出（不影响机器人）：%s", self._error)
        finally:
            self._finished = True

    def stop(self) -> bool:
        """置停止信号（不 join；调用方需要时再 join）。幂等、不抛。返回是否已置位。"""
        try:
            self._stop.set()
            return True
        except Exception as e:                               # noqa: BLE001
            self._error = f"{type(e).__name__}: {e}"
            return False

    def join(self, timeout=None) -> bool:
        """等线程退出（有界）。返回 True = 已经不在跑。

        ⚠️ 只应在停止信号已置位之后调用；默认启动/热切 stop 用 JOIN_TIMEOUT 上限，
        绝不让一次 LLM 刷新把切换/关停拖死。
        """
        th = self._thread
        if th is None:
            return True
        try:
            th.join(timeout)
        except Exception:                                    # noqa: BLE001
            return False
        return not th.is_alive()

    def reset(self) -> None:
        """完全复位（测试/复用）：停 -> 有界 join -> 清线程与信号，可再次 start。"""
        self.stop()
        self.join(JOIN_TIMEOUT)
        with self._lock:
            self._thread = None
            self._stop = threading.Event()
            self._finished = False
            self._error = ""
            self._started_at = 0.0
