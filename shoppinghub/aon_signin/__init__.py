"""Python reference module for the AoN Sign-In Spec (SPEC.md in the aon-signin repo).

Rule IDs such as S-PASS-1 point at the spec. Same behaviour as the Go module (go/signin) and the
same shared cases (conformance/cases.json). Use relative imports only: apps vendor this folder
under any package name.

Optional parts (2.1) are not imported here, so an app that does not use them loads nothing new: seal.py (secrets
at rest, needs `cryptography`), sso.py (the HTTP side of single sign-on, standard library only) and
one_account.py (the whole flow for an app with one account).
"""

from .limit import Attempt, Limiter, limit_key
from .net import FORWARDING_HEADERS, MACHINE_HEADERS, Proxies, is_machine, peer_ip
from .passwords import (
    ARGON_MEMORY,
    ARGON_THREADS,
    ARGON_TIME,
    MAX_PASSWORD_LEN,
    ArgonCost,
    MIN_PASSWORD_LEN,
    check_policy,
    hash_password,
    verify,
    verify_dummy,
)
from .session import SESSION_MAX_AGE, hash_token, new_token, session_cookie, session_cookie_header
from .setup_code import CROCKFORD, MAX_SETUP_TRIES, SetupBusyError, SetupCode, display_code, normalize_code
from .step import MAX_SECOND_STEP_TRIES, SECOND_STEP_TTL, PendingFullError, SecondStep, StepBusyError, StepEndedError
from .totp import (
    BACKUP_CODE_COUNT,
    TOTP_DIGITS,
    TOTP_PERIOD,
    hash_backup_code,
    new_backup_codes,
    new_totp_secret,
    totp_code,
    totp_step,
    totp_uri,
    totp_verify,
    use_backup_code,
)
from .oidc import (
    OIDC,
    OIDC_STATE_TTL,
    SSO_LIMIT_NAME,
    IDClaims,
    OIDCCallback,
    OIDCError,
    OIDCStart,
    check_discovery,
    check_endpoint,
    check_id_token,
    id_token_from,
    pkce_challenge,
    sso_needs_second_step,
    subject_key,
)

SPEC_VERSION = "2.2.0"

__all__ = [
    "ARGON_MEMORY", "ARGON_THREADS", "ARGON_TIME", "CROCKFORD", "FORWARDING_HEADERS", "Limiter",
    "MAX_PASSWORD_LEN", "MAX_SETUP_TRIES", "MIN_PASSWORD_LEN", "Proxies", "SESSION_MAX_AGE",
    "SPEC_VERSION", "SetupBusyError", "SetupCode", "check_policy", "display_code", "hash_password", "hash_token",
    "limit_key", "new_token", "normalize_code", "peer_ip", "session_cookie", "session_cookie_header",
    "verify", "verify_dummy",
    # 2.0
    "ArgonCost", "BACKUP_CODE_COUNT", "IDClaims", "MACHINE_HEADERS", "MAX_SECOND_STEP_TRIES", "OIDC", "OIDCCallback",
    "OIDCError", "OIDCStart", "OIDC_STATE_TTL", "PendingFullError", "SECOND_STEP_TTL", "SSO_LIMIT_NAME", "SecondStep",
    "StepBusyError", "StepEndedError", "TOTP_DIGITS", "TOTP_PERIOD", "check_discovery", "check_endpoint",
    "check_id_token", "hash_backup_code", "is_machine", "new_backup_codes", "new_totp_secret", "pkce_challenge",
    "subject_key", "totp_code", "totp_step", "totp_uri", "totp_verify", "use_backup_code",
    # 2.0.1
    "id_token_from", "sso_needs_second_step",
    # 2.2
    "Attempt",
]
