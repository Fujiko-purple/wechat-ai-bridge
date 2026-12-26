"""Single-threaded conversation state. No network or filesystem access."""
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable


def segments(text, limit=3):
    """Drop long repeats and distribute paragraphs over a bounded message count."""
    if limit < 1:
        raise ValueError("limit must be positive")
    parts, seen = [], set()
    for part in re.split(r"\n\s*\n", text.strip()):
        key = " ".join(part.split())
        if not key or (len(key) >= 20 and key in seen):
            continue
        parts.append(part.strip())
        seen.add(key)
    n = len(parts)
    count = min(limit, n)
    return ["\n\n".join(parts[i*n//count:(i+1)*n//count]) for i in range(count)]


@dataclass
class Route:
    generate: Callable
    failures: int = 0
    retry_at: float = 0

    def attempt(self, messages, now):
        if now < self.retry_at:
            return None
        try:
            result = self.generate([item.copy() for item in messages])
            if not isinstance(result, str) or not result.strip():
                raise ValueError("empty reply")
        except (OSError, ValueError, RuntimeError):
            self.failures += 1
            if self.failures >= 2:
                self.retry_at = now + min(300, 30 * 2**min(4, self.failures - 2))
            return None
        self.failures = self.retry_at = 0
        return result


class Conversation:
    def __init__(self, persona, providers, clock=time.monotonic):
        self.persona = persona
        self.routes = [Route(fn) for fn in providers]
        self.clock = clock
        self.history = {}

    def turn(self, peer, text, send):
        if text.strip() == "/reset":
            self.history.pop(peer, None)
            send("已清除当前会话的本地记忆。")
            return
        history = self.history.setdefault(peer, deque(maxlen=12))
        user = {"role": "user", "content": text}
        messages = [{"role": "system", "content": self.persona}, *history, user]
        for route in self.routes:
            reply = route.attempt(messages, self.clock())
            if reply:
                parts = segments(reply)
                for part in parts:
                    send(part)
                history.extend([user, {"role": "assistant", "content": "\n\n".join(parts)}])
                return
        raise RuntimeError("no model available")
