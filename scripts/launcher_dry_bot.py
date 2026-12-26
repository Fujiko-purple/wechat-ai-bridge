# -*- coding: utf-8 -*-

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("BOT_INTERNAL_PORT") or 8799)
HOST = "127.0.0.1"


class Handler(BaseHTTPRequestHandler):
    server_version = "launcher-dry-bot/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):                       # noqa: A003
        sys.stdout.write("[dry-bot] " + (fmt % args) + "\n")
        sys.stdout.flush()

    def _send(self, obj, code: int = 200, ctype: str = "application/json; charset=utf-8",
              extra=None):
        body = obj if isinstance(obj, bytes) else json.dumps(
            obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _path(self) -> str:
        return self.path.split("?", 1)[0]

    def _read_body(self) -> bytes:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        return self.rfile.read(n) if n > 0 else b""

    def do_GET(self):                                        # noqa: N802
        path = self._path()
        if path == "/api/status":
            self._send({
                "ok": True,
                "dry": True,
                "pid": os.getpid(),
                "port": PORT,
                "path": self.path,
                "env": {
                    "BOT_INTERNAL_PORT": os.environ.get("BOT_INTERNAL_PORT"),
                    "BOT_PORT": os.environ.get("BOT_PORT"),
                    "BOT_USE_SELECTED": os.environ.get("BOT_USE_SELECTED"),
                    "BOT_OPEN_BROWSER": os.environ.get("BOT_OPEN_BROWSER"),
                },
            })
            return
        if path == "/api/echo":
            self._send({"ok": True, "method": "GET", "path": self.path,
                        "headers": dict(self.headers)})
            return
        if path == "/api/stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            for i in (1, 2, 3):
                try:
                    self.wfile.write(("data: %d\n\n" % i).encode("utf-8"))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
                time.sleep(0.15)
            try:
                self.wfile.write(b"data: done\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        self._send({"ok": True, "method": "GET", "path": self.path})

    def do_POST(self):                                       # noqa: N802
        body = self._read_body()
        path = self._path()
        if path == "/api/control/stop":

            self._send({"ok": True, "message": "正在停止（dry）"})
            threading.Timer(0.2, self.server.shutdown).start()
            return
        self._send({"ok": True, "method": "POST", "path": self.path,
                    "body": body.decode("utf-8", "replace"),
                    "headers": dict(self.headers)})


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                    # noqa: BLE001
            pass
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True

    def _bye(signum, frame):                                 # noqa: ARG001
        sys.stdout.write("[dry-bot] signal %s -> shutdown\n" % signum)
        sys.stdout.flush()
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _bye)
        except (OSError, ValueError):
            pass
    sys.stdout.write("[dry-bot] listening http://%s:%d/\n" % (HOST, PORT))
    sys.stdout.flush()
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
        sys.stdout.write("[dry-bot] stopped\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
