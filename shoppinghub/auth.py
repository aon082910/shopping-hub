"""Sign-in: accounts, first login with a setup code, sessions.

Follows the AoN Sign-In Spec 2.0.1 through the vendored ``aon_signin`` module. Rule IDs such
as ``S-SETUP-9`` point at that spec.

* No password ships with the app (S-ACCT-2). At start the app makes the first account, named by
  ``AUTH_USERNAME`` (default ``aon0829``), with an empty password hash.
* While that account has no password, a one-time setup code is printed to the log (never to a
  page). First login needs the code, a local client (S-SETUP-6) and a new password.
* Browser sessions are random tokens; only their SHA-256 is stored (``auth_sessions``).
* The optional second step (authenticator app, backup codes) and single sign-on are in
  ``aon_signin/one_account.py``; their state is the ``users.security`` column. The secret is sealed with the key
  file ``signin.key`` next to the database (S-2FA-2).
* ``python -m shoppinghub.cli reset-password`` clears the first account's password, its second step
  and its single sign-on link, and ends its sessions. The running server reads the state from the database on each request while
  unclaimed, so it notices and logs a new code (S-SETUP-7).

This module knows nothing about FastAPI; ``api/security.py`` is the web glue.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from sqlalchemy import delete, func, select, update

from .aon_signin import (
    Attempt,
    SESSION_MAX_AGE,
    Limiter,
    SetupBusyError,
    SetupCode,
    check_policy,
    hash_password,
    hash_token,
    limit_key,
    new_token,
    verify,
    verify_dummy,
)
from .config import config_dir, get_settings
from .db.models import AuthSession, User
from .db.session import session_scope
from .aon_signin.one_account import Security, SignIn2
from .aon_signin.seal import Sealer
from .aon_signin.sso import SSO, SSOSettings

log = logging.getLogger("shoppinghub.auth")

DEFAULT_USERNAME = "aon0829"

# check_login results (STEP: the password was right and the second step is on)
OK, WRONG, BLOCKED, STEP = "ok", "wrong", "blocked", "step"
APP_NAME = "Shopping Hub"


class ClaimError(ValueError):
    """The new password was refused during first login. The setup code stays valid (S-SETUP-9)."""


def configured_username() -> str:
    """The first account's name: ``AUTH_USERNAME``, default ``aon0829`` (S-ACCT-1)."""
    return (get_settings().auth_username or "").strip() or DEFAULT_USERNAME


def key_file() -> Path:
    """The key that seals authenticator secrets (S-2FA-2): ``signin.key`` beside the SQLite
    database (``/config/db`` in Docker), else in the config folder. Back it up with the database."""
    url = get_settings().db_url
    if url.startswith("sqlite:///") and url != "sqlite:///:memory:":
        return Path(url[len("sqlite:///"):]).parent / "signin.key"
    return config_dir() / "signin.key"


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


# ---------------------------------------------------------------- accounts


def _first_account(s) -> Optional[User]:
    """The account first login claims: the admin named AUTH_USERNAME, else the lowest-id admin.

    The fallback keeps a claimed install working if AUTH_USERNAME is changed later: a new
    account is made only when the users table is empty, never beside an existing admin.
    """
    name = configured_username()
    u = s.scalar(select(User).where(User.username == name, User.role == "admin"))
    if u is not None:
        return u
    return s.scalar(select(User).where(User.role == "admin").order_by(User.id).limit(1))


def ensure_first_account(s) -> User:
    """Make the first account (no password) when there is none. Idempotent; called by init_db."""
    u = _first_account(s)
    if u is not None:
        return u
    if s.scalar(select(func.count()).select_from(User)):
        # Users exist but no admin (should not happen): promote the oldest, so at least one
        # admin always remains (S-ACCT-3).
        u = s.scalar(select(User).order_by(User.id).limit(1))
        u.role = "admin"
        log.warning("No admin account found; made %r an admin.", u.username)
        return u
    u = User(username=configured_username(), password_hash="", role="admin", active=True)
    s.add(u)
    s.flush()
    log.info("Created the first account %r (no password yet).", u.username)
    return u


def reset_password() -> str:
    """``reset-password``: clear the first account's password and end all of its sessions.

    Prints no code (S-SETUP-7): the code lives only in the running server, which notices the
    empty password on its next request (the Docker health check makes one every 60 s) and logs a
    new code. Returns the account name.
    """
    with session_scope() as s:
        u = ensure_first_account(s)
        u.password_hash = ""
        u.security = None  # the second step and the SSO link go too (S-SETUP-7)
        u.active = True
        s.execute(delete(AuthSession).where(AuthSession.user_id == u.id))
        return u.username


class _UserStore:
    """one_account.Store for the users.security column: load, and compare-and-swap (S-2FA-1)."""

    def __init__(self, username: str) -> None:
        self.username = username

    def load(self) -> Optional[str]:
        with session_scope() as s:
            return s.scalar(select(User.security).where(User.username == self.username))

    def swap(self, old: Optional[str], new: Optional[str]) -> bool:
        same = User.security.is_(None) if old is None else User.security == old
        with session_scope() as s:
            return s.execute(update(User).where(User.username == self.username, same)
                             .values(security=new)).rowcount == 1


# ---------------------------------------------------------------- the service


@contextmanager
def given_back_on_error(attempt: Attempt) -> Iterator[None]:
    """For the check of a password or code. An exception in it is no answer about them, so the counted try is taken
    back (S-RATE-5)."""
    try:
        yield
    except Exception:
        attempt.give_back()
        raise


class Auth:
    """First login, sign-in and sessions. One per process; safe for use from several threads."""

    def __init__(self, announce: Callable[[str], None] | None = None) -> None:
        self._hook = announce
        self.setup = SetupCode(self._announce, start=False)
        self.limiter = Limiter()  # S-RATE-1: 10 failures in 15 minutes per client + username
        self._two: Optional[SignIn2] = None
        # Tests replace these before the first use (or call configure_sso).
        self.sso_settings: Optional[SSOSettings] = None
        self.sso_http: Any = None

    # ---- the second step and single sign-on (aon_signin/one_account.py) -----------------
    def configure_sso(self, settings: Optional[SSOSettings] = None, http: Any = None) -> None:
        """Use these SSO settings (default: OIDC_* from the environment) from the next request on."""
        self.sso_settings, self.sso_http, self._two = settings, http, None

    @property
    def two(self) -> SignIn2:
        """Built at first use: the account name and key file come from the database and settings."""
        if self._two is None:
            name = self.account_name()
            security = Security(_UserStore(name), Sealer(key_file()), name, APP_NAME)
            sso = SSO(self.sso_settings or SSOSettings.from_env(os.environ), self.sso_http)
            self._two = SignIn2(security, self.limiter, sso, log.info)
        return self._two

    @property
    def security(self) -> Security:
        return self.two.security

    @property
    def sso(self) -> SSOSettings:
        return self.two.sso.settings

    # ---- first login -----------------------------------------------------
    def _announce(self, code: str) -> None:
        # S-SETUP-3: the log only. Never put the code on a page or in an HTTP answer.
        msg = (f"First login: open Shopping Hub from your local network, and use setup code "
               f"{code} to choose the password for '{configured_username()}'.")
        if logging.getLogger().handlers:
            log.warning(msg)
        else:  # no logging set up (bare uvicorn): still reach docker logs
            print(f"[shopping-hub] {msg}", file=sys.stderr, flush=True)
        if self._hook is not None:
            self._hook(code)

    def account_name(self) -> str:
        with session_scope() as s:
            return ensure_first_account(s).username

    def needs_setup(self) -> bool:
        """True while the first account has no password. Read from the database every time
        (S-SETUP-7), so a reset-password run by another process is noticed."""
        with session_scope() as s:
            return not ensure_first_account(s).password_hash

    def ensure_setup(self) -> bool:
        """While setup is needed, make and log a code if none is waiting. Returns needs_setup."""
        if self.needs_setup():
            self.setup.ensure()
            return True
        return False

    def claim(self, client: str, code: str, password: str, confirm: str) -> tuple[int, Optional[str], Optional[int]]:
        """First login. Returns (HTTP status, error message, user id).

        The code is used up only when the password is saved (S-SETUP-9). Only a wrong code counts
        in the limiter, never a refused password or a busy claim."""
        name = self.account_name()
        key = limit_key(client, name)
        attempt = self.limiter.attempt(key)
        if attempt is None:
            log.warning("First login refused: user=%r client=%s reason=too many failures", name, client)
            return 429, "Too many tries. Wait 15 minutes.", None
        saved: dict[str, int] = {}

        def save() -> None:
            if password != confirm:
                raise ClaimError("The two passwords do not match.")
            err = check_policy(password)  # S-PASS-4
            if err is not None:
                raise ClaimError(f"Password: {err}.")
            pw_hash = hash_password(password)
            with session_scope() as s:
                u = ensure_first_account(s)
                done = s.execute(
                    update(User)
                    .where(User.id == u.id, User.password_hash == "")
                    .values(password_hash=pw_hash, active=True)
                ).rowcount
                if done != 1:
                    raise ClaimError("Setup is already done. Sign in instead.")
                saved["id"] = u.id

        try:
            with given_back_on_error(attempt):
                claimed = self.setup.use(code, save)
        except SetupBusyError:
            return 409, "Another first login is running. Try again in a moment.", None
        except ClaimError as e:
            return 400, str(e), None
        if not claimed:
            log.warning("First login failed: user=%r client=%s reason=wrong setup code", name, client)
            return 400, "The setup code is wrong. Check the Shopping Hub log for the current code.", None
        self.limiter.success(key)
        log.info("First login: password set for user=%r client=%s. The setup code is used up.", name, client)
        return 200, None, saved.get("id")

    # ---- sign-in -----------------------------------------------------------
    def check_login(self, client: str, username: str,
                    password: str) -> tuple[str, Optional[int], Optional[Attempt]]:
        """Returns (OK | STEP | WRONG | BLOCKED, user id, the counted try). The try is counted before the
        slow check (S-RATE-5). Re-hashes older hashes (S-PASS-3). STEP: call
        self.two.begin_step(client, counted=True) next, and give the try back when it answers BUSY."""
        name = username.strip()
        key = limit_key(client, name)
        attempt = self.limiter.attempt(key)
        if attempt is None:
            log.warning("Sign-in refused: user=%r client=%s reason=too many failures", name, client)
            return BLOCKED, None, None
        uid, uname = None, ""
        with given_back_on_error(attempt), session_scope() as s:
            u = None
            if name:
                u = s.scalar(select(User).where(func.lower(User.username) == name.lower()))
            stored = u.password_hash if (u is not None and u.active) else ""
            if not stored:
                verify_dummy(password)  # same time as a real check (S-PASS-5)
                ok, rehash = False, False
            else:
                ok, rehash = verify(password, stored)
            if ok:
                if rehash:
                    u.password_hash = hash_password(password)
                    log.info("Password hash upgraded for user=%r", u.username)
                uid, uname = u.id, u.username
        if not ok:
            log.warning("Sign-in failed: user=%r client=%s reason=wrong username or password",
                        name, client)
            return WRONG, None, attempt
        with given_back_on_error(attempt):
            second_step = uname == self.security.account and self.security.is_on()
        if second_step:
            # S-2FA-5: no session, and the try stays counted, until the code is right.
            return STEP, uid, attempt
        self.limiter.success(key)
        log.info("Sign-in: user=%r client=%s", uname, client)
        return OK, uid, attempt

    def confirm_owner(self, client: str, user_id: int, password: str, code: str,
                      backup_ok: bool = True) -> Optional[str]:
        """Password plus a current code (or a backup code when backup_ok) for a change to the second
        step or the SSO link. Returns an error message, or None when both are right. Wrong tries
        count in the limiter (S-2FA-3, S-2FA-4); a right answer neither counts nor clears it."""
        with session_scope() as s:
            u = s.get(User, user_id)
            name, stored = (u.username, u.password_hash) if u is not None else ("", "")
        key = limit_key(client, name)
        attempt = self.limiter.attempt(key)
        if attempt is None:
            return "Too many tries. Wait 15 minutes."
        with given_back_on_error(attempt):
            right = name == self.security.account and bool(stored) and verify(password, stored)[0]
            second_step = right and self.security.is_on()
            kind = self.security.check(code, backup_ok=backup_ok) if second_step else ""
        if not right:
            log.warning("Security change refused: user=%r client=%s reason=wrong password", name, client)
            return "The password is wrong."
        if second_step:
            if not kind:
                log.warning("Security change refused: user=%r client=%s reason=wrong code", name, client)
                return ("That code is not right." if backup_ok
                        else "That authenticator code is not right (a backup code does not work here).")
            if kind == "backup code":
                log.info("Backup code used: user=%r client=%s", name, client)
        attempt.give_back()
        return None

    def change_password(self, client: str, user_id: int, keep_token: Optional[str],
                        current: str, new: str, confirm: str) -> tuple[int, Optional[str]]:
        """Change a signed-in user's password. Ends every other session of that user (S-SESS-4)."""
        with session_scope() as s:
            u = s.get(User, user_id)
            if u is None or not u.password_hash:
                return 400, "No such account."
            name = u.username
        key = limit_key(client, name)
        attempt = self.limiter.attempt(key)
        if attempt is None:
            return 429, "Too many tries. Wait 15 minutes."
        with given_back_on_error(attempt), session_scope() as s:
            u = s.get(User, user_id)
            ok, _ = verify(current, u.password_hash)
        if not ok:
            log.warning("Password change failed: user=%r client=%s reason=wrong current password",
                        name, client)
            return 400, "The current password is wrong."
        attempt.give_back()  # the current password is right: whatever follows is not a wrong try
        if new != confirm:
            return 400, "The two new passwords do not match."
        err = check_policy(new)
        if err is not None:
            return 400, f"New password: {err}."
        pw_hash = hash_password(new)
        keep = hash_token(keep_token) if keep_token else ""
        with session_scope() as s:
            s.execute(update(User).where(User.id == user_id).values(password_hash=pw_hash))
            s.execute(delete(AuthSession).where(AuthSession.user_id == user_id,
                                                AuthSession.token_hash != keep))
        self.limiter.success(key)
        log.info("Password changed: user=%r client=%s; other sessions ended", name, client)
        return 200, None

    # ---- sessions (S-SESS-1..6) -----------------------------------------
    def start_session(self, user_id: int, method: str = "password") -> str:
        """New token at every sign-in (S-SESS-5); only its SHA-256 is stored (S-SESS-3). method is
        how it was made ("password" or "sso"): only a password session may link SSO (S-OIDC-8)."""
        token = new_token()
        now = _utcnow()
        with session_scope() as s:
            s.execute(delete(AuthSession).where(AuthSession.expires_at < now))
            s.add(AuthSession(token_hash=hash_token(token), user_id=user_id, created_at=now,
                              expires_at=now + dt.timedelta(seconds=SESSION_MAX_AGE), method=method))
        return token

    def session_user(self, token: Optional[str]) -> Optional[dict]:
        """{"id", "username", "role", "method"} for a live session cookie, else None."""
        if not token or len(token) > 200:
            return None
        with session_scope() as s:
            row = s.execute(
                select(User.id, User.username, User.role, User.active, AuthSession.expires_at,
                       AuthSession.method)
                .join(AuthSession, AuthSession.user_id == User.id)
                .where(AuthSession.token_hash == hash_token(token))
            ).first()
        if row is None or not row.active or not row.username:
            return None
        if row.expires_at <= _utcnow():
            return None
        return {"id": row.id, "username": row.username, "role": row.role,
                "method": row.method or "password"}

    def end_session(self, token: Optional[str]) -> None:
        if token and len(token) <= 200:
            with session_scope() as s:
                s.execute(delete(AuthSession).where(AuthSession.token_hash == hash_token(token)))
