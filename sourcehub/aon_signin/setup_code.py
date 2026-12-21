# Vendored from aon-signin v2.0.1 (9910205), AoN Sign-In Spec 2.0.1. Do not edit here: fix it in aon-signin and copy again.
"""One-time first-login setup code (S-SETUP-2..5). Port of go/signin/setup.go."""

from __future__ import annotations

import hmac
import secrets
import threading
from typing import Callable

# Crockford base32 alphabet: no I, L, O, U.
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

# How many wrong codes are allowed before a new code is made (S-SETUP-5).
MAX_SETUP_TRIES = 5

_NORMALIZE = str.maketrans({" ": None, "-": None, "\t": None, "O": "0", "I": "1", "L": "1"})


def normalize_code(text: str) -> str:
    """Apply S-SETUP-4: upper case, drop spaces and dashes, O->0, I/L->1."""
    return text.upper().translate(_NORMALIZE)


def display_code(code: str) -> str:
    """Format a normalized code as XXXX-XXXX-XXXX-XXXX."""
    if len(code) != 16:
        return code
    return f"{code[0:4]}-{code[4:8]}-{code[8:12]}-{code[12:16]}"


class SetupBusyError(RuntimeError):
    """Raised by SetupCode.use while another claim with the correct code is running (S-SETUP-9).
    It is not a wrong try: do not count it in the rate limiter."""


class SetupCode:
    """Holds the one-time first-login code (S-SETUP-2..9). Safe for use from several threads.

    announce is called with the display form (XXXX-XXXX-XXXX-XXXX) whenever a new code is made.
    It must write the code to the log or console only, never to a web page (S-SETUP-3). Tests
    capture the code here: no method returns it (S-SETUP-8).

    With start=False no code is made until ensure() is called.
    """

    def __init__(self, announce: Callable[[str], None] | None = None, *, start: bool = True) -> None:
        self.announce = announce
        self._lock = threading.Lock()
        self._code = ""  # normalized, 16 chars; "" when used up or not made yet
        self._tries = 0
        self._reserved = False  # a use() call with the correct code is running its fn
        if start:
            self.ensure()

    def _renew(self) -> str:
        # 16 random bytes, 5 bits each: 80 bits total (S-SETUP-2). Caller holds the lock.
        self._code = "".join(CROCKFORD[b & 31] for b in secrets.token_bytes(16))
        self._tries = 0
        self._reserved = False
        return display_code(self._code)

    def _announce(self, shown: str | None) -> None:
        # Called outside the lock so the callback may use this object.
        if shown is not None and self.announce is not None:
            self.announce(shown)

    def renew(self) -> None:
        """Make and announce a new code at once, even if one is waiting. Does nothing while a
        use() call is running its fn. Kept for older callers: prefer ensure() (S-SETUP-7)."""
        with self._lock:
            if self._reserved:
                return
            shown = self._renew()
        self._announce(shown)

    def ensure(self) -> None:
        """Make and announce a new code if none is waiting (S-SETUP-7). Call it at start and on each
        request while the first account has no password, so a reset-password run by another process
        gets a new code in this server's log."""
        shown = None
        with self._lock:
            if not self._code:
                shown = self._renew()
        self._announce(shown)

    def use(self, text: str, fn: Callable[[], object] | None = None) -> bool:
        """Claim the first account with the code (S-SETUP-9).

        For the right code, runs fn, which must check the new password (check_policy, the repeat
        field), hash it and save it. The code is used up only if fn returns; if fn raises, the code
        stays valid, the try is not counted, and the exception propagates.

        Returns True when claimed, False for a wrong code or no code waiting (count it in the
        limiter). Raises SetupBusyError while another claim is running. fn runs without the lock
        held; it must not call use() or check(). After MAX_SETUP_TRIES wrong tries a new code is
        made and announced (S-SETUP-5).
        """
        got = normalize_code(text).encode("utf-8", "surrogatepass")
        shown = None
        matched = False
        with self._lock:
            if not self._code:
                return False
            if self._reserved:
                raise SetupBusyError("another first-login claim is running")
            want = self._code.encode("ascii")
            # Constant-time compare on bytes (S-SETUP-4); str input may hold non-ASCII text.
            if len(got) == len(want) and hmac.compare_digest(got, want):
                matched = self._reserved = True
            else:
                self._tries += 1
                if self._tries >= MAX_SETUP_TRIES:
                    shown = self._renew()
        if not matched:
            self._announce(shown)
            return False
        done = False
        try:
            if fn is not None:
                fn()
            done = True
        finally:
            with self._lock:
                self._reserved = False
                if done:
                    self._code = ""
        return True

    def check(self, text: str) -> bool:
        """Test input and use up a correct code at once. After MAX_SETUP_TRIES wrong tries a new
        code is made and announced. Prefer use(), which keeps the code if saving the password
        fails (S-SETUP-9)."""
        try:
            return self.use(text)
        except SetupBusyError:
            return False

    @property
    def active(self) -> bool:
        """True while a code is waiting to be used."""
        with self._lock:
            return bool(self._code)
