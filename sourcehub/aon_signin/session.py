# Vendored from aon-signin v1.0.1 (92eb229), AoN Sign-In Spec 1.0.1. Do not edit here: fix it in aon-signin and copy again.
"""Session and API tokens, session cookie (S-SESS-*, S-TOK-1). Port of go/signin/session.go."""

from __future__ import annotations

import base64
import hashlib
import secrets
from datetime import timedelta
from typing import Any

# Longest a browser session may last (S-SESS-4), in seconds.
SESSION_MAX_AGE = 30 * 24 * 3600


def new_token(prefix: str = "") -> str:
    """Random 32-byte token, base64url without padding (S-SESS-1, S-TOK-1).

    prefix is prepended as is, for API tokens ("hh_"); use "" for sessions.
    """
    return prefix + base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")


def hash_token(token: str) -> str:
    """What the server stores instead of the token: SHA-256, hex (S-SESS-3)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def session_cookie(name: str, token: str, secure: bool, max_age: int | float | timedelta) -> dict[str, Any]:
    """Session cookie settings (S-SESS-1, S-SESS-2), as keyword arguments for
    response.set_cookie(**kw) in Flask, Werkzeug, Starlette and FastAPI.

    secure comes from Proxies.is_https. max_age is seconds or a timedelta; max_age <= 0 deletes the cookie.
    """
    seconds = int(max_age.total_seconds() if isinstance(max_age, timedelta) else max_age)
    if seconds <= 0:
        token, seconds = "", 0
    return {
        "key": name,
        "value": token,
        "max_age": seconds,
        "path": "/",
        "httponly": True,
        "secure": secure,
        "samesite": "lax",
    }


def session_cookie_header(name: str, token: str, secure: bool, max_age: int | float | timedelta) -> str:
    """The same cookie as a Set-Cookie header value, for servers without a set_cookie helper."""
    c = session_cookie(name, token, secure, max_age)
    parts = [f"{c['key']}={c['value']}", "Path=/", f"Max-Age={c['max_age']}", "HttpOnly", "SameSite=Lax"]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)
