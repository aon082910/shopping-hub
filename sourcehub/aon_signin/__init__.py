# Vendored from aon-signin v1.0.1 (92eb229), AoN Sign-In Spec 1.0.1. Do not edit here: fix it in aon-signin and copy again.
"""Python reference module for the AoN Sign-In Spec (SPEC.md in the aon-signin repo).

Rule IDs such as S-PASS-1 point at the spec. Same behaviour as the Go module (go/signin) and the
same shared cases (conformance/cases.json). Use relative imports only: apps vendor this folder
under any package name.
"""

from .limit import Limiter, limit_key
from .net import FORWARDING_HEADERS, Proxies, peer_ip
from .passwords import (
    ARGON_MEMORY,
    ARGON_THREADS,
    ARGON_TIME,
    MAX_PASSWORD_LEN,
    MIN_PASSWORD_LEN,
    check_policy,
    hash_password,
    verify,
    verify_dummy,
)
from .session import SESSION_MAX_AGE, hash_token, new_token, session_cookie, session_cookie_header
from .setup_code import CROCKFORD, MAX_SETUP_TRIES, SetupBusyError, SetupCode, display_code, normalize_code

SPEC_VERSION = "1.0.1"

__all__ = [
    "ARGON_MEMORY", "ARGON_THREADS", "ARGON_TIME", "CROCKFORD", "FORWARDING_HEADERS", "Limiter",
    "MAX_PASSWORD_LEN", "MAX_SETUP_TRIES", "MIN_PASSWORD_LEN", "Proxies", "SESSION_MAX_AGE",
    "SPEC_VERSION", "SetupBusyError", "SetupCode", "check_policy", "display_code", "hash_password", "hash_token",
    "limit_key", "new_token", "normalize_code", "peer_ip", "session_cookie", "session_cookie_header",
    "verify", "verify_dummy",
]
