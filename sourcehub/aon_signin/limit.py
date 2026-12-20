# Vendored from aon-signin v1.0.1 (92eb229), AoN Sign-In Spec 1.0.1. Do not edit here: fix it in aon-signin and copy again.
"""Failed sign-in counter (S-RATE-1, S-RATE-2). Port of go/signin/limit.go."""

from __future__ import annotations

import threading
import time
from typing import Callable


def limit_key(client: str, username: str) -> str:
    """Key from the client address (Proxies.client) and the username, case-insensitive."""
    return client + "|" + username.lower()


class Limiter:
    """Counts failed tries per key. max failures in window seconds block the key for the rest of
    the window. Safe for use from several threads. now is the clock (seconds); tests may replace it."""

    def __init__(self, max_failures: int = 10, window: float = 15 * 60,
                 now: Callable[[], float] = time.monotonic) -> None:
        self.max = max_failures if max_failures > 0 else 10
        self.window = window if window > 0 else 15 * 60
        self.now = now
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}  # key -> [count, first failure time]

    def blocked(self, key: str) -> bool:
        """True if key has used up its tries in the current window."""
        with self._lock:
            h = self._hits.get(key)
            if h is None:
                return False
            if self.now() - h[1] > self.window:
                del self._hits[key]
                return False
            return h[0] >= self.max

    def fail(self, key: str) -> None:
        """Record one failed try."""
        with self._lock:
            now = self.now()
            h = self._hits.get(key)
            if h is not None and now - h[1] <= self.window:
                h[0] += 1
            else:
                self._hits[key] = [1, now]
            if len(self._hits) > 10000:
                for k in [k for k, v in self._hits.items() if now - v[1] > self.window]:
                    del self._hits[k]

    def success(self, key: str) -> None:
        """Clear the counter for key (S-RATE-2)."""
        with self._lock:
            self._hits.pop(key, None)
