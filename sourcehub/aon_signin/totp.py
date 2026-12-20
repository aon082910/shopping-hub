# Vendored from aon-signin v2.0.1 (9910205), AoN Sign-In Spec 2.0.1. Do not edit here: fix it in aon-signin and copy again.
"""Authenticator codes (RFC 6238 TOTP) and backup codes (S-2FA-1, S-2FA-2, S-2FA-4). Port of go/signin/totp.go."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
import struct
import time

from .setup_code import CROCKFORD, display_code, normalize_code

# TOTP settings (S-2FA-1): HMAC-SHA-1, 6 digits, 30-second steps, one step of drift each way.
TOTP_DIGITS = 6
TOTP_PERIOD = 30
TOTP_SKEW = 1
TOTP_SECRET_BYTES = 20

# How many backup codes one set has (S-2FA-4).
BACKUP_CODE_COUNT = 10


def new_totp_secret() -> str:
    """A new random secret, base32 without padding (S-2FA-1). Show it once (S-2FA-2)."""
    return base64.b32encode(secrets.token_bytes(TOTP_SECRET_BYTES)).decode("ascii").rstrip("=")


def _decode_secret(secret: str) -> bytes | None:
    s = secret.replace(" ", "").upper().rstrip("=")
    if not s:
        return None
    try:
        return base64.b32decode(s + "=" * (-len(s) % 8))
    except (binascii.Error, ValueError):
        return None


def _hotp(key: bytes, counter: int, digits: int = TOTP_DIGITS, alg: str = "sha1") -> str:
    """RFC 4226 with a choice of hash and digits (RFC 6238 appendix B uses 8 digits and SHA-256/512 too)."""
    mac = hmac.new(key, struct.pack(">Q", counter), getattr(hashlib, alg)).digest()
    off = mac[-1] & 0x0F
    n = (struct.unpack(">I", mac[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(n).zfill(digits)


def totp_step(at: float | None = None) -> int:
    """The RFC 6238 time step of a Unix time (now if None)."""
    return int((time.time() if at is None else at) // TOTP_PERIOD)


def totp_code(secret: str, at: float | None = None) -> str:
    """The 6-digit code of secret at a Unix time (now if None); "" if the secret is not base32."""
    key = _decode_secret(secret)
    return "" if key is None else _hotp(key, totp_step(at))


def totp_verify(secret: str, code: str, last_step: int = 0, now: float | None = None) -> int | None:
    """Check code against secret (S-2FA-1).

    Accepts the current step and one step before or after, but only a step later than last_step (the
    step of the last accepted code, 0 if none), so a code works once. Returns the code's step (save it as
    the new last_step in the same write that accepts the code), or None.
    """
    code = str(code or "").replace(" ", "")
    if len(code) != TOTP_DIGITS or not all("0" <= ch <= "9" for ch in code):
        return None
    key = _decode_secret(secret)
    if key is None:
        return None
    cur = totp_step(now)
    found = None
    for s in range(cur - TOTP_SKEW, cur + TOTP_SKEW + 1):
        if s <= last_step or s < 0:
            continue
        if hmac.compare_digest(_hotp(key, s), code) and found is None:
            found = s
    return found


def _pct(s: str) -> str:
    """Percent-encode everything except RFC 3986 unreserved characters (same output in every module)."""
    out = []
    for b in s.encode("utf-8"):
        c = chr(b)
        if c.isascii() and (c.isalnum() or c in "-._~"):
            out.append(c)
        else:
            out.append(f"%{b:02X}")
    return "".join(out)


def totp_uri(issuer: str, account: str, secret: str) -> str:
    """The otpauth:// address for an authenticator app (S-2FA-2), usually shown as a QR code."""
    return (f"otpauth://totp/{_pct(issuer)}:{_pct(account)}?secret={_pct(secret)}&issuer={_pct(issuer)}"
            "&algorithm=SHA1&digits=6&period=30")


def hash_backup_code(code: str) -> str:
    """What the app stores for a backup code: SHA-256 (hex) after normalize_code (S-2FA-4)."""
    return hashlib.sha256(normalize_code(code).encode("ascii", "replace")).hexdigest()


def new_backup_codes() -> tuple[list[str], list[str]]:
    """A set of BACKUP_CODE_COUNT codes (S-2FA-4): (codes to show once, hashes to store)."""
    codes, hashes = [], []
    for _ in range(BACKUP_CODE_COUNT):
        raw = "".join(CROCKFORD[b & 31] for b in secrets.token_bytes(16))  # 80 bits
        codes.append(display_code(raw))
        hashes.append(hash_backup_code(raw))
    return codes, hashes


def use_backup_code(code: str, hashes: list[str]) -> tuple[list[str], bool]:
    """Check code against the stored hashes in constant time (S-2FA-4).

    Returns (remaining hashes, ok). On success save the remaining hashes in the same write. The input
    list is not changed.
    """
    n = normalize_code(str(code or ""))
    if len(n) != 16 or any(ch not in CROCKFORD for ch in n):
        return list(hashes), False
    h = hash_backup_code(n)
    hit = -1
    for i, s in enumerate(hashes):
        if hmac.compare_digest(h.encode(), str(s).encode()) and hit < 0:
            hit = i
    if hit < 0:
        return list(hashes), False
    return list(hashes[:hit]) + list(hashes[hit + 1:]), True
