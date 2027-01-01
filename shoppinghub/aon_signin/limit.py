"""Failed sign-in counter (S-RATE-1, S-RATE-2, S-RATE-4, S-RATE-5). Port of go/signin/limit.go."""

from __future__ import annotations

import threading
import time
from typing import Callable


def limit_key(client: str, username: str) -> str:
    """Key from the client address (Proxies.client) and the username, case-insensitive. The address cap
    (S-RATE-4) reads the address from it, so build every key with limit_key."""
    return client + "|" + username.lower()


class Attempt:
    """A try that Limiter.attempt counted."""

    def __init__(self, limiter: Limiter, key: str, hit: list[float]) -> None:
        self._limiter, self._key = limiter, key
        self._hit: list[float] | None = hit

    def give_back(self) -> None:
        """Take this try out of the count, once. After a success for the key or the end of the window it does
        nothing, so it never takes back another request's try."""
        lim = self._limiter
        with lim._lock:
            h, self._hit = self._hit, None
            if h is not None and lim._hits.get(self._key) is h:
                h[0] -= 1
                if h[0] == 0:
                    lim._drop(self._key)


class Limiter:
    """Counts failed tries per key. max failures in window seconds block the key for the rest of
    the window (S-RATE-1). max_per_client failures over all names block the client address (S-RATE-4;
    0: the default 50; negative: no cap; never below max_failures). Use attempt before the password check, so
    tries that arrive together cannot all pass (S-RATE-5). Safe for use from several threads.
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
        used up the tries of all names together (S-RATE-4). It counts nothing: before a password or code check
        use attempt."""
        with self._lock:
            return self._blocked(key, self.now())

    def _blocked(self, key: str, now: float) -> bool:
        """blocked. The caller holds the lock."""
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

    def attempt(self, key: str) -> Attempt | None:
        """Check key as blocked does and count the try, in one step (S-RATE-5). None: blocked, nothing is
        counted, answer "too many tries". Call it before the password hash. Then:
        - wrong password or code: nothing, the try is counted;
        - signed in: success(key);
        - right password, second step still to come: nothing, the try stays counted (S-2FA-5);
        - no answer about the password or code (an internal error, busy): give_back() on the result."""
        with self._lock:
            now = self.now()
            return None if self._blocked(key, now) else Attempt(self, key, self._count(key, now))

    def fail(self, key: str) -> None:
        """Record one failed try. Do not call it for a try that attempt counted."""
        with self._lock:
            self._count(key, self.now())

    def _count(self, key: str, now: float) -> list[float]:
        """Add one try to key. The caller holds the lock."""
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
        return h

    def success(self, key: str) -> None:
        """Clear the counter for key (S-RATE-2). The failures of other names from the same address stay
        (S-RATE-4)."""
        with self._lock:
            self._drop(key)
