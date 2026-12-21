# Vendored from aon-signin v2.0.1 (9910205), AoN Sign-In Spec 2.0.1. Do not edit here: fix it in aon-signin and copy again.
"""Password hashing and checking (S-PASS-1..5). Port of go/signin/hash.go."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from typing import NamedTuple

import bcrypt
from argon2.low_level import Type, hash_secret_raw

# Argon2id settings for new hashes (S-PASS-1): OWASP minimum, fits a Raspberry Pi.
ARGON_MEMORY = 19456  # KiB
ARGON_TIME = 2
ARGON_THREADS = 1
_ARGON_SALT_LEN = 16
_ARGON_KEY_LEN = 32

# Password limits (S-PASS-4).
MIN_PASSWORD_LEN = 12  # characters (code points)
MAX_PASSWORD_LEN = 256  # bytes (UTF-8)

PASSWORD_SHORT = f"use at least {MIN_PASSWORD_LEN} characters"
PASSWORD_LONG = f"use at most {MAX_PASSWORD_LEN} bytes"


def _utf8(s: str) -> bytes:
    return s.encode("utf-8", "surrogatepass")


def check_policy(pw: str) -> str | None:
    """Return None if pw may be used as a new password, else the reason (S-PASS-4)."""
    if len(pw) < MIN_PASSWORD_LEN:
        return PASSWORD_SHORT
    if len(_utf8(pw)) > MAX_PASSWORD_LEN:
        return PASSWORD_LONG
    return None


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii").rstrip("=")


def _decode_b64(s: str) -> bytes:
    """Read standard or passlib "adapted" base64 ('.' for '+'), with or without padding."""
    s = s.replace(".", "+").rstrip("=")
    if len(s) % 4 == 1:
        raise ValueError("bad base64 length")
    return base64.b64decode(s + "=" * (-len(s) % 4), validate=True)


def hash_password(pw: str) -> str:
    """Return an argon2id PHC string for pw (S-PASS-1)."""
    salt = secrets.token_bytes(_ARGON_SALT_LEN)
    key = hash_secret_raw(_utf8(pw), salt, ARGON_TIME, ARGON_MEMORY, ARGON_THREADS, _ARGON_KEY_LEN, Type.ID, 19)
    return f"$argon2id$v=19$m={ARGON_MEMORY},t={ARGON_TIME},p={ARGON_THREADS}${_b64(salt)}${_b64(key)}"


class ArgonCost(NamedTuple):
    """An argon2id cost: memory in KiB, time (passes) and threads (S-PASS-7)."""

    memory: int
    time: int
    threads: int


def verify(pw: str, stored: str, max_cost: ArgonCost | None = None) -> tuple[bool, bool]:
    """Check pw against a stored hash in any supported format (S-PASS-2).

    Returns (ok, needs_rehash). needs_rehash is True when the hash should be replaced with
    hash_password(pw) after a successful sign-in (S-PASS-3). Never raises on a bad hash.

    With max_cost (S-PASS-6, S-PASS-7: the stored hash may come from code the app does not trust), only
    argon2id is accepted, and a hash whose memory, time or threads is above max_cost, or whose salt or
    key is longer than 64 bytes, gives (False, False) before any cost is spent.
    """
    try:
        p = _utf8(pw)
    except Exception:
        return False, False
    if len(p) > MAX_PASSWORD_LEN * 4:
        return False, False
    if max_cost is not None:
        try:
            if not _within(stored, max_cost):
                return False, False
        except Exception:
            return False, False
    try:
        if stored.startswith("$argon2id$"):
            return _verify_argon(p, stored)
        if stored.startswith(("$2a$", "$2b$", "$2y$")):
            # Same as Go's bcrypt compare: only the first 72 bytes count (C bcrypt behaviour).
            return bcrypt.checkpw(p[:72], stored.encode("ascii")), True
        if stored.startswith("$scrypt$"):
            return _verify_scrypt(p, stored), True
        if stored.startswith(("$pbkdf2-sha256$", "$pbkdf2-sha512$")):
            return _verify_pbkdf2(p, stored), True
    except Exception:
        return False, False
    return False, False


def _within(stored: str, max_cost: ArgonCost) -> bool:
    parts = stored.split("$")
    if not stored.startswith("$argon2id$") or len(parts) != 6:
        return False
    mt = _ARGON_PARAMS.fullmatch(parts[3])
    if not mt:
        return False
    m, t, p = (int(x) for x in mt.groups())
    if m > max_cost.memory or t > max_cost.time or p > max_cost.threads:
        return False
    return len(_decode_b64(parts[4])) <= 64 and len(_decode_b64(parts[5])) <= 64


_DUMMY_HASH = hash_password("aon-signin dummy password")


def verify_dummy(pw: str) -> None:
    """Spend the same time as a real argon2id check. Call it when the user does not exist (S-PASS-5)."""
    verify(pw, _DUMMY_HASH)


_ARGON_PARAMS = re.compile(r"m=(\d+),t=(\d+),p=(\d+)")
_SCRYPT_PARAMS = re.compile(r"ln=(\d+),r=(\d+),p=(\d+)")


def _verify_argon(pw: bytes, stored: str) -> tuple[bool, bool]:
    # $argon2id$v=19$m=..,t=..,p=..$salt$key
    parts = stored.split("$")
    if len(parts) != 6 or parts[2] != "v=19":
        return False, False
    mt = _ARGON_PARAMS.fullmatch(parts[3])
    if not mt:
        return False, False
    m, t, p = (int(x) for x in mt.groups())
    if m == 0 or t == 0 or p == 0 or p > 255:
        return False, False
    salt, want = _decode_b64(parts[4]), _decode_b64(parts[5])
    if not want:
        return False, False
    got = hash_secret_raw(pw, salt, t, m, p, len(want), Type.ID, 19)
    ok = hmac.compare_digest(got, want)
    weak = m < ARGON_MEMORY or t < ARGON_TIME or p < ARGON_THREADS or len(want) < _ARGON_KEY_LEN
    return ok, ok and weak


def _verify_scrypt(pw: bytes, stored: str) -> bool:
    # $scrypt$ln=16,r=8,p=1$salt$key
    parts = stored.split("$")
    if len(parts) != 5:
        return False
    mt = _SCRYPT_PARAMS.fullmatch(parts[2])
    if not mt:
        return False
    ln, r, p = (int(x) for x in mt.groups())
    if ln < 1 or ln > 30 or r < 1 or p < 1:
        return False
    salt, want = _decode_b64(parts[3]), _decode_b64(parts[4])
    if not want:
        return False
    n = 1 << ln
    # hashlib's default maxmem (32 MiB) is too small for ln=16,r=8 (64 MiB).
    maxmem = 128 * r * (n + p + 2) + (1 << 20)
    got = hashlib.scrypt(pw, salt=salt, n=n, r=r, p=p, maxmem=maxmem, dklen=len(want))
    return hmac.compare_digest(got, want)


def _verify_pbkdf2(pw: bytes, stored: str) -> bool:
    # $pbkdf2-sha512$310000$salt$key (passlib adapted base64)
    parts = stored.split("$")
    if len(parts) != 5:
        return False
    digest = {"pbkdf2-sha256": "sha256", "pbkdf2-sha512": "sha512"}.get(parts[1])
    if digest is None or not parts[2].isdigit():
        return False
    iterations = int(parts[2])
    if iterations < 1 or iterations > 10_000_000:
        return False
    salt, want = _decode_b64(parts[3]), _decode_b64(parts[4])
    if not want:
        return False
    got = hashlib.pbkdf2_hmac(digest, pw, salt, iterations, dklen=len(want))
    return hmac.compare_digest(got, want)
