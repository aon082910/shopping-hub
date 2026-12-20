# Vendored from aon-signin v2.0.1 (9910205), AoN Sign-In Spec 2.0.1. Do not edit here: fix it in aon-signin and copy again.
"""Pending second steps between a correct password and a right code (S-2FA-5). Port of go/signin/step.go."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable

from .session import hash_token, new_token

# Second-step settings (S-2FA-5).
SECOND_STEP_TTL = 5 * 60  # seconds
MAX_SECOND_STEP_TRIES = 5


class StepEndedError(Exception):
    """The pending second step is unknown, used, expired or ended after too many wrong codes.
    The user must enter the password again."""


class StepBusyError(Exception):
    """Another check with the same token is running. Not a wrong try."""


class PendingFullError(Exception):
    """Too many pending sign-ins; try again later."""


@dataclass
class _Entry:
    user: str
    expires: float
    tries: int = 0
    busy: bool = False


class SecondStep:
    """Pending second steps (S-2FA-5). Thread-safe.

    For S-2FA-6 (enrolment required) use a second SecondStep, so its tokens cannot pass the code step.
    """

    def __init__(self, ttl: float = SECOND_STEP_TTL, max_tries: int = MAX_SECOND_STEP_TRIES, max_entries: int = 10000,
                 now: Callable[[], float] | None = None) -> None:
        self.ttl, self.max_tries, self.max_entries = ttl, max_tries, max_entries
        self._now = now or time.time
        self._lock = threading.Lock()
        self._m: dict[str, _Entry] = {}

    def begin(self, user: str) -> str:
        """Start a pending second step for user and return its token. Send the token in an HttpOnly
        cookie (session_cookie with SECOND_STEP_TTL) or a hidden form field, never in the address."""
        with self._lock:
            now = self._now()
            if len(self._m) >= self.max_entries:
                for k in [k for k, e in self._m.items() if now >= e.expires and not e.busy]:
                    del self._m[k]
                if len(self._m) >= self.max_entries:
                    raise PendingFullError("too many sign-ins are waiting")
            tok = new_token()
            self._m[hash_token(tok)] = _Entry(user, now + self.ttl)
            return tok

    def _live(self, token: str) -> tuple[str, _Entry | None]:
        k = hash_token(str(token or ""))
        e = self._m.get(k)
        if e is not None and self._now() >= e.expires:
            del self._m[k]
            e = None
        return k, e

    def peek(self, token: str) -> str | None:
        """The user of a live pending step, without using it (for an enrolment page); None if none."""
        with self._lock:
            _, e = self._live(token)
            return e.user if e else None

    def check(self, token: str, fn: Callable[[str], bool]) -> tuple[str, bool]:
        """Run fn(user) for the pending step of token. fn verifies the code (totp_verify or
        use_backup_code) and saves the new last step or the remaining backup codes.

        Returns (user, True) for a right code: the step is used up, make the session.
        Returns (user, False) for a wrong code: count it in the limiter; after max_tries the step ends.
        Raises StepEndedError (ask for the password again) or StepBusyError (not a wrong try). An
        exception from fn is passed on; it is not a wrong try and the step stays.
        """
        with self._lock:
            k, e = self._live(token)
            if e is None:
                raise StepEndedError("the second step ended; sign in again")
            if e.busy:
                raise StepBusyError("the second step is being checked")
            e.busy = True
        try:
            ok = bool(fn(e.user))
        finally:
            with self._lock:
                e.busy = False
        with self._lock:
            if ok:
                self._m.pop(k, None)
                return e.user, True
            e.tries += 1
            if e.tries >= self.max_tries:
                self._m.pop(k, None)
            return e.user, False

    def end(self, token: str) -> None:
        """Remove a pending step (for example on "cancel")."""
        with self._lock:
            self._m.pop(hash_token(str(token or "")), None)
