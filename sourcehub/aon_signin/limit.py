"""Failed sign-in counter (S-RATE-1, S-RATE-2, S-RATE-4). Port of go/signin/limit.go."""

from __future__ import annotations

import threading
import time
from typing import Callable


def limit_key(client: str, username: str) -> str:
    """Key from the client address (Proxies.client) and the username, case-insensitive. The address cap
    (S-RATE-4) reads the address from it, so build every key with limit_key."""
    return client + "|" + username.lower()


class Limiter:
    """Counts failed tries per key. max failures in window seconds block the key for the rest of
    the window (S-RATE-1). max_per_client failures over all names block the client address (S-RATE-4;
    0: the default 50; negative: no cap; never below max_failures). Safe for use from several threads.
    now is the clock (seconds); tests may replace it."""

    def __init__(self, max_failures: int = 10, window: float = 15 * 60,
                 now: Callable[[], float] = time.monotonic, max_per_client: int = 50) -> None:
        self.max = max_failures if max_failures > 0 else 10
        self.window = window if window > 0 else 15 * 60
        self.now = now
        self.max_per_client = max_per_client if max_per_client < 0 else max(max_per_client or 50, self.max)
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}  # key -> [count, first failure time]
        self._clients: dict[str, dict[str, list[float]]] = {}  # client address -> its keys in _hits

    def _drop(self, key: str) -> None:
        """Forget key. The caller holds the lock."""
        self._hits.pop(key, None)
        client, sep, _ = key.partition("|")
        keys = self._clients.get(client) if sep else None
        if keys is not None:
            keys.pop(key, None)
            if not keys:
                del self._clients[client]

    def blocked(self, key: str) -> bool:
        """True if key has used up its tries in the current window (S-RATE-1), or its client address has
        used up the tries of all names together (S-RATE-4)."""
        with self._lock:
            now = self.now()
            h = self._hits.get(key)
            if h is not None:
                if now - h[1] > self.window:
                    self._drop(key)
                elif h[0] >= self.max:
                    return True
            client, sep, _ = key.partition("|")
            if not sep or self.max_per_client < 0:
                return False
            total = 0
            for k, h in list(self._clients.get(client, {}).items()):
                if now - h[1] > self.window:
                    self._drop(k)
                    continue
                total += h[0]
                if total >= self.max_per_client:
                    return True
            return False

    def fail(self, key: str) -> None:
        """Record one failed try."""
        with self._lock:
            now = self.now()
            h = self._hits.get(key)
            if h is not None and now - h[1] <= self.window:
                h[0] += 1
            else:
                h = self._hits[key] = [1, now]
                client, sep, _ = key.partition("|")
                if sep:
                    self._clients.setdefault(client, {})[key] = h
            if len(self._hits) > 10000:
                for k in [k for k, v in self._hits.items() if now - v[1] > self.window]:
                    self._drop(k)

    def success(self, key: str) -> None:
        """Clear the counter for key (S-RATE-2). The failures of other names from the same address stay
        (S-RATE-4)."""
        with self._lock:
            self._drop(key)
