# -*- coding: utf-8 -*-

from __future__ import annotations

import os
import queue
import re
import struct
import threading
import time
from pathlib import Path

#: 关心的文件（设计 §4.5.2 的 relevantDataFile）
RELEVANT_RE = re.compile(
    r"^(?:session|(?:biz_)?message_[0-9]+)\.db(?:-(?:wal|shm))?$", re.IGNORECASE)
#: 明确忽略（FTS / 资源库 / kvdb）
IGNORE_RE = re.compile(r"^(?:message_fts.*|.*_resource.*|.*\.kvdb)$", re.IGNORECASE)
#: 单次最多看多少个文件（设计 §4.5.2：≤128）
MAX_FILES = 128
#: 监听失败后连续几次退避（这里只用于选后端时的提示，轮询兜底由调用方选）
FALLBACK_POLL_MS = 15000


def is_relevant(name: str) -> bool:
    """文件名是否是「消息/会话库」相关文件（含 -wal/-shm）。"""
    base = os.path.basename(str(name or ""))
    if not base:
        return False
    if IGNORE_RE.match(base):
        return False
    return bool(RELEVANT_RE.match(base))


def backend_available() -> dict:
    """三个后端各自是否可用（日志/文档用）。"""
    try:
        import watchdog  # noqa: F401
        has_watchdog = True
    except Exception:  # noqa: BLE001
        has_watchdog = False
    return {"watchdog": has_watchdog, "rcdw": os.name == "nt", "poll": True}


def pick_backend(prefer: str = "") -> str:
    """选后端：显式优先 > watchdog > Windows 原生 > 轮询。"""
    if prefer:
        prefer = str(prefer).strip().lower()
        if prefer not in ("watchdog", "rcdw", "poll"):
            raise ValueError("未知 watcher 后端 %r（可选 watchdog/rcdw/poll）" % prefer)
        return prefer
    avail = backend_available()
    if avail["watchdog"]:
        return "watchdog"
    if avail["rcdw"]:
        return "rcdw"
    return "poll"


# ---------------------------------------------------------------- 文件签名
def signature(paths, *, relevant_only: bool = True) -> dict:
    """{绝对路径: (size, mtime_ns)}；目录会被展开成一层文件（不递归）。

    relevant_only=True（默认）只看消息/会话库相关文件，与 watch() 的过滤一致；
    要「所有文件的签名」时传 False。
    """
    out = {}
    for entry in _expand(paths)[0]:
        if relevant_only and not is_relevant(entry):
            continue
        try:
            stat = os.stat(entry)
        except OSError:
            continue
        out[entry] = (int(stat.st_size), int(getattr(stat, "st_mtime_ns",
                                                     stat.st_mtime * 1e9)))
    return out


def _expand(paths):
    """(文件列表, 目录列表)；文件列表已按 MAX_FILES 截断。"""
    files = []
    dirs = []
    for raw in paths or []:
        if not raw:
            continue
        path = os.path.abspath(str(raw))
        if os.path.isdir(path):
            dirs.append(path)
            try:
                names = sorted(os.listdir(path))
            except OSError:
                continue
            for name in names:
                full = os.path.join(path, name)
                if os.path.isfile(full):
                    files.append(full)
        else:
            dirs.append(os.path.dirname(path))
            files.append(path)
    # 去重但保持顺序
    seen = set()
    uniq = []
    for item in files:
        if item in seen:
            continue
        seen.add(item)
        uniq.append(item)
    return uniq[:MAX_FILES], sorted(set(dirs))


def _targets(paths):
    """目录集合 + 允许的文件名集合（None = 不限制）。"""
    files, dirs = _expand(paths)
    allowed = None
    raw = [str(p) for p in (paths or []) if p]
    if raw and all(not os.path.isdir(os.path.abspath(p)) for p in raw):
        allowed = {os.path.basename(os.path.abspath(p)) for p in raw}
    return dirs, allowed


def _accept(path: str, allowed) -> bool:
    name = os.path.basename(path)
    if allowed is not None and name not in allowed:
        return False
    return is_relevant(name)


class _Debouncer:
    """把连续事件压成一个批次：静默 debounce_ms 或首事件满 max_wait_ms 就放行。"""

    def __init__(self, debounce_ms=200, max_wait_ms=1000):
        self.debounce = max(0, int(debounce_ms)) / 1000.0
        self.max_wait = max(0, int(max_wait_ms)) / 1000.0
        self._pending = {}
        self._first = None
        self._last = None

    def add(self, path, now=None):
        now = time.monotonic() if now is None else now
        self._pending[path] = now
        if self._first is None:
            self._first = now
        self._last = now

    def pop_ready(self, now=None):
        if not self._pending:
            return None
        now = time.monotonic() if now is None else now
        quiet = (now - (self._last or now)) >= self.debounce
        too_long = (now - (self._first or now)) >= self.max_wait
        if not (quiet or too_long):
            return None
        batch = sorted(self._pending)
        self._pending = {}
        self._first = None
        self._last = None
        return batch


# ---------------------------------------------------------------- 轮询后端
def _watch_poll(dirs, allowed, debounce_ms, max_wait_ms, poll_ms, stop_event):
    debounce = _Debouncer(debounce_ms, max_wait_ms)
    prev = {}
    for entry in _snapshot(dirs, allowed):
        prev[entry] = _stat(entry)
    interval = max(0.02, float(poll_ms) / 1000.0)
    while not stop_event.is_set():
        stop_event.wait(interval)
        if stop_event.is_set():
            break
        now = time.monotonic()
        current = {}
        for entry in _snapshot(dirs, allowed):
            current[entry] = _stat(entry)
        for path, meta in current.items():
            if prev.get(path) != meta:
                debounce.add(path, now)
        for path in list(prev):
            if path not in current:
                debounce.add(path, now)
        prev = current
        batch = debounce.pop_ready(now)
        if batch:
            yield batch


def _snapshot(dirs, allowed):
    out = []
    for folder in dirs:
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            if allowed is not None and name not in allowed:
                continue
            if not is_relevant(name):
                continue
            full = os.path.join(folder, name)
            if os.path.isfile(full):
                out.append(full)
    return out[:MAX_FILES]


def _stat(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (int(st.st_size), int(getattr(st, "st_mtime_ns", st.st_mtime * 1e9)))


# ---------------------------------------------------------------- Windows RDCW
def _parse_notify(data: bytes):
    """解析 FILE_NOTIFY_INFORMATION 链，返回文件名列表。"""
    names = []
    offset = 0
    total = len(data)
    while offset + 12 <= total:
        next_off, _action, name_len = struct.unpack_from("<III", data, offset)
        raw = data[offset + 12: offset + 12 + name_len]
        if raw:
            names.append(raw.decode("utf-16-le", "replace"))
        if not next_off:
            break
        offset += next_off
        if offset <= 0 or offset >= total:
            break
    return names


def _rcdw_thread(folder, sink, stop_event):
    """一个目录一个线程：overlapped ReadDirectoryChangesW + 事件等待。"""
    import ctypes
    import ctypes.wintypes as wt

    class _Overlapped(ctypes.Structure):
        # ctypes 没有现成的 OVERLAPPED（只在 C 头里）；64 位用两个 size_t 占住联合体
        _fields_ = [("Internal", ctypes.c_size_t),
                    ("InternalHigh", ctypes.c_size_t),
                    ("Offset", wt.DWORD),
                    ("OffsetHigh", wt.DWORD),
                    ("hEvent", wt.HANDLE)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wt.HANDLE
    kernel32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD,
                                     ctypes.c_void_p, wt.DWORD, wt.DWORD,
                                     wt.HANDLE]
    kernel32.ReadDirectoryChangesW.argtypes = [
        wt.HANDLE, ctypes.c_void_p, wt.DWORD, wt.BOOL, wt.DWORD, wt.LPDWORD,
        ctypes.POINTER(_Overlapped), ctypes.c_void_p]
    kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel32.GetOverlappedResult.argtypes = [wt.HANDLE,
                                             ctypes.POINTER(_Overlapped),
                                             ctypes.POINTER(wt.DWORD), wt.BOOL]
    kernel32.CloseHandle.argtypes = [wt.HANDLE]

    FILE_LIST_DIRECTORY = 0x0001
    FILE_SHARE_ALL = 0x0001 | 0x0002 | 0x0004
    OPEN_EXISTING = 3
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    FILE_FLAG_OVERLAPPED = 0x40000000
    NOTIFY = (0x00000001 | 0x00000002 | 0x00000004 | 0x00000008 | 0x00000010 | 0x00000040)
    WAIT_TIMEOUT = 0x00000102
    WAIT_OBJECT_0 = 0

    handle = kernel32.CreateFileW(
        folder, FILE_LIST_DIRECTORY, FILE_SHARE_ALL, None, OPEN_EXISTING,
        FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OVERLAPPED, None)
    invalid = (1 << (8 * ctypes.sizeof(ctypes.c_void_p))) - 1
    if not handle or (int(handle) & invalid) == invalid:
        sink.put(("error", folder))
        return
    buf = ctypes.create_string_buffer(64 * 1024)
    event = kernel32.CreateEventW(None, True, False, None)
    overlapped = _Overlapped()
    overlapped.hEvent = event
    written = wt.DWORD(0)
    try:
        issued = bool(kernel32.ReadDirectoryChangesW(
            handle, buf, len(buf), False, NOTIFY, None,
            ctypes.byref(overlapped), None))
        if not issued:
            sink.put(("error", folder))
            return
        try:
            while not stop_event.is_set():
                rc = kernel32.WaitForSingleObject(event, 100)
                if rc == WAIT_TIMEOUT:
                    continue
                if rc != WAIT_OBJECT_0:
                    break
                if not kernel32.GetOverlappedResult(handle, ctypes.byref(overlapped),
                                                    ctypes.byref(written), False):
                    break
                for name in _parse_notify(buf.raw[:max(0, written.value)]):
                    sink.put(("file", os.path.join(folder, name)))
                kernel32.ResetEvent(event)
                if not kernel32.ReadDirectoryChangesW(
                        handle, buf, len(buf), False, NOTIFY, None,
                        ctypes.byref(overlapped), None):
                    break
        except Exception:                    # noqa: BLE001 - 线程绝不能静默死掉
            # 线程内异常（ctypes 调用失败/目录被删）必须报给消费者：
            # 否则 watch() 永远等不到事件，调用方以为「没消息」而不是「监听坏了」。
            sink.put(("error", folder))
    finally:
        try:
            kernel32.CancelIoEx(handle, ctypes.byref(overlapped))
        except Exception:  # noqa: BLE001 - CancelIoEx 失败不影响 CloseHandle
            pass
        kernel32.CloseHandle(handle)
        if event:
            kernel32.CloseHandle(event)


# ---------------------------------------------------------------- watchdog
def _watchdog_observer(dirs, sink, observers):
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer

    class _Handler(FileSystemEventHandler):
        def on_any_event(self, event):
            path = getattr(event, "dest_path", "") or getattr(event, "src_path", "")
            if path:
                sink.put(("file", str(path)))

    observer = Observer()
    handler = _Handler()
    for folder in dirs:
        if os.path.isdir(folder):
            observer.schedule(handler, folder, recursive=False)
    observer.daemon = True
    observer.start()
    observers.append(observer)


# ---------------------------------------------------------------- 队列汇总
class _BackendError(RuntimeError):
    """监听后端起不来（CreateFileW/ReadDirectoryChangesW 失败）——降级轮询。"""


def _watch_queue(allowed, sink, debounce_ms, max_wait_ms, stop_event):
    debounce = _Debouncer(debounce_ms, max_wait_ms)
    while not stop_event.is_set():
        try:
            kind, path = sink.get(timeout=0.1)
        except queue.Empty:
            batch = debounce.pop_ready()
            if batch:
                yield batch
            continue
        if kind == "error":
            raise _BackendError("无法监听目录 %s" % path)
        if kind == "file" and _accept(path, allowed):
            debounce.add(path)
        batch = debounce.pop_ready()
        if batch:
            yield batch
    batch = debounce.pop_ready(time.monotonic() + max(1.0, max_wait_ms / 1000.0))
    if batch:
        yield batch


def watch(paths, debounce_ms: int = 200, *, backend: str = "",
          stop_event=None, poll_ms: int = 1000,
          max_wait_ms: int = 1000):
    """监听若干目录/文件的变更，产出**防抖后的路径批次**（生成器）。

    - paths：目录（一层，不递归）或具体文件；
    - debounce_ms：静默多久算一批（默认 200ms，设计 §4.5.2）；
    - max_wait_ms：持续写入时的最长等待（默认 1s）；
    - backend：""=自动；watchdog / rcdw / poll 可强制；
    - poll_ms：轮询后端的探测间隔（默认 1s，设计 §4.5.2）；
    - stop_event：threading.Event，置位后生成器在 ≤100ms（轮询后端是 poll_ms）内退出。

    用法：
        stop = threading.Event()
        for batch in watch([msg_dir], stop_event=stop):
            ingest(batch)
        # 另一个线程 stop.set()
    """
    dirs, allowed = _targets(paths)
    if not dirs and not allowed:
        return
    stop_event = stop_event or threading.Event()
    impl = pick_backend(backend)
    if impl == "poll":
        yield from _watch_poll(dirs, allowed, debounce_ms, max_wait_ms,
                               poll_ms, stop_event)
        return

    sink = queue.Queue()
    threads = []
    observers = []
    try:
        if impl == "watchdog":
            _watchdog_observer(dirs, sink, observers)
        else:
            for folder in dirs:
                thread = threading.Thread(
                    target=_rcdw_thread, args=(folder, sink, stop_event),
                    daemon=True, name="pool-watch-%s" % os.path.basename(folder))
                thread.start()
                threads.append(thread)
        try:
            yield from _watch_queue(allowed, sink, debounce_ms, max_wait_ms,
                                    stop_event)
        except _BackendError:
            # 监听起不来 -> 退回轮询（设计 §4.5.2：监听失败 15s 兜底）
            yield from _watch_poll(dirs, allowed, debounce_ms, max_wait_ms,
                                   max(poll_ms, FALLBACK_POLL_MS), stop_event)
    finally:
        stop_event.set()
        for observer in observers:
            try:
                observer.stop()
                observer.join(timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
        for thread in threads:
            thread.join(timeout=2.0)


# ---------------------------------------------------------------- 线程化封装
class Watcher:
    """把 watch() 包成「后台线程 + 回调」，给 LocalReader.stream() 之类的调用方用。

    为什么需要：直接迭代 watch() 必须自己起线程、自己收队列、自己保证 stop 幂等；
    调用方（读通道）只关心「文件变了」和「监听挂了」两件事，这里替它兜住：
      · on_change(batch) —— 防抖后的路径批次（在监听线程里调用，必须短、不许阻塞）；
      · on_error(exc)    —— 监听线程异常/目录打不开（调用方据此继续轮询兜底）；
      · alive / stats    —— 可观测；stop() 可重复调用，join 有超时。

    ⚠️ 监听失败**不会**让进程崩：on_error 之后 alive=False，调用方按自己的轮询
       间隔继续读库（LocalReader.stream 就是这么做的）。
    """

    def __init__(self, paths, *, debounce_ms: int = 200, backend: str = "",
                 poll_ms: int = 1000, max_wait_ms: int = 1000,
                 on_change=None, on_error=None, name: str = "watcher"):
        self.paths = [str(p) for p in (paths or []) if p]
        self.debounce_ms = int(debounce_ms)
        self.poll_ms = int(poll_ms)
        self.max_wait_ms = int(max_wait_ms)
        self.on_change = on_change
        self.on_error = on_error
        self.name = name or "watcher"
        #: 显式请求的后端（""=自动）；实际生效的见 backend_name
        self.requested_backend = str(backend or "").strip().lower()
        self.backend_name = pick_backend(self.requested_backend)
        self._stop = threading.Event()
        self._thread = None
        self._alive = False
        self.stats = {"batches": 0, "files": 0, "errors": 0,
                      "last_batch": [], "last_event_at": 0.0, "error": ""}

    # ---------------- 生命周期 ----------------
    def start(self) -> bool:
        """起监听线程。已在跑 -> False（幂等）；后端非法 -> ValueError。"""
        if self._thread is not None and self._thread.is_alive():
            return False
        self._stop = threading.Event()
        self._alive = True
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="pool-%s" % self.name)
        self._thread.start()
        return True

    def _run(self):
        try:
            for batch in watch(self.paths, self.debounce_ms,
                               backend=self.requested_backend,
                               stop_event=self._stop, poll_ms=self.poll_ms,
                               max_wait_ms=self.max_wait_ms):
                if self._stop.is_set():
                    break
                self.stats["batches"] += 1
                self.stats["files"] += len(batch)
                self.stats["last_batch"] = list(batch)
                self.stats["last_event_at"] = time.time()
                if self.on_change is not None:
                    try:
                        self.on_change(batch)
                    except Exception:        # noqa: BLE001 - 回调炸了不能拖垮监听
                        pass
        except Exception as exc:             # noqa: BLE001 - 监听失败 -> 交给轮询兜底
            self.stats["errors"] += 1
            self.stats["error"] = "%s: %s" % (type(exc).__name__, exc)
            if self.on_error is not None:
                try:
                    self.on_error(exc)
                except Exception:            # noqa: BLE001
                    pass
        finally:
            self._alive = False

    def stop(self, timeout: float = 2.0) -> bool:
        """置停止位并等线程退出（可重复调用）。返回线程是否已退出。"""
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():
            thread.join(timeout)
        self._alive = False
        return not (thread is not None and thread.is_alive())

    @property
    def alive(self) -> bool:
        thread = self._thread
        return bool(self._alive and thread is not None and thread.is_alive())

    def describe(self) -> dict:
        return {"name": self.name, "alive": self.alive,
                "backend": self.backend_name, "paths": list(self.paths),
                "debounce_ms": self.debounce_ms, "poll_ms": self.poll_ms,
                **{k: v for k, v in self.stats.items() if k != "last_batch"},
                "last_batch": list(self.stats.get("last_batch") or [])[:8]}

    def __repr__(self):
        return "<Watcher %s backend=%s alive=%s>" % (
            self.name, self.backend_name, self.alive)


__all__ = ["RELEVANT_RE", "IGNORE_RE", "MAX_FILES", "FALLBACK_POLL_MS",
           "is_relevant", "backend_available", "pick_backend", "signature",
           "watch", "Watcher", "_Debouncer", "_parse_notify", "_BackendError"]
