"""Optional part (2.1): the second step and single sign-on for an app with ONE account, the admin.

Not imported by the package itself: an app writes `from .aon_signin.one_account import Security, SignIn2`.
It needs `cryptography` (through seal.py) and, for the QR picture only, `segno`. An app with several accounts
uses the parts below it instead: SecondStep, totp_verify, seal.Sealer and sso.SSO.

Until 2.1 this was signin2.py, copied into List-Hub, Model Vault, Summary-Hub, SourceHub and Build-Hub. The
names and the stored text are the same, so those apps change imports only (README, "Upgrading apps from 2.0.2").

Security keeps the account's state as one JSON text, changed only by Store.swap(old, new): a compare-and-swap
that writes only while the stored text is still `old`. Accepting a code (and saving its step), using a backup
code and binding the SSO key are each one swap, so one code or one step works once even across processes
(S-2FA-1, S-OIDC-7). Fields: `secret` (sealed), `pending` (sealed secret waiting for its first code),
`last_step`, `backup` (hashes), `oidc_key`.

SignIn2 is the limiter flow around it (S-2FA-5, S-OIDC-8, S-OIDC-10). SSO never makes an account here and
never matches one by name: the only way in by SSO is the admin's hand bind.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol

from .limit import Attempt, Limiter, limit_key
from .oidc import SSO_LIMIT_NAME, OIDCError, OIDCStart, sso_needs_second_step
from .seal import Sealer
from .sso import SSO
from .step import PendingFullError, SecondStep, StepBusyError, StepEndedError
from .totp import new_backup_codes, new_totp_secret, totp_uri, totp_verify, use_backup_code


class Store(Protocol):
    """Where the account's security state lives (one JSON text, None when empty)."""

    def load(self) -> str | None: ...

    def swap(self, old: str | None, new: str | None) -> bool:
        """Write `new` only if the stored text is still `old`. True when written."""
        ...


def qr_data_uri(text: str) -> str:
    """The otpauth:// address as an SVG QR code (data: address) for the enrolment page; "" if the
    `segno` package is missing (the page then shows the key as text only)."""
    try:
        import segno
    except ImportError:
        return ""
    return segno.make(text, error="m").svg_data_uri(scale=5, border=2)


class SecondStepError(ValueError):
    """A refused change to the second step; the message is for the page."""


class Security:
    """The account's authenticator secret, backup codes and SSO key (one JSON object in a Store)."""

    def __init__(self, store: Store, sealer: Sealer, account: str, app_name: str) -> None:
        """account is the account's user name: it is shown in the authenticator app and is the associated
        data of the sealed secret (S-2FA-9), so changing it later needs a new authenticator secret."""
        self.store, self.sealer, self.account, self.app_name = store, sealer, account, app_name

    # -- state --
    def _read(self) -> tuple[str | None, dict]:
        text = self.store.load()
        try:
            state = json.loads(text) if text else {}
        except ValueError:
            state = None
        if not isinstance(state, dict):  # never read a damaged state as "the second step is off"
            raise SecondStepError("The saved sign-in settings are damaged. Run reset-password on the server.")
        return text, state

    def _write(self, old: str | None, state: dict) -> bool:
        state = {k: v for k, v in state.items() if v not in (None, "", [])}
        new = json.dumps(state, sort_keys=True) if state else None
        return old == new or self.store.swap(old, new)

    def _change(self, fn: Callable[[dict], dict]) -> dict:
        """Read, change, swap; again on a lost race (a few times)."""
        for _ in range(5):
            old, state = self._read()
            new = fn(dict(state))
            if self._write(old, new):
                return new
        raise SecondStepError("Someone else changed the sign-in settings at the same time. Try again.")

    def is_on(self) -> bool:
        return bool(self._read()[1].get("secret"))

    def backup_left(self) -> int:
        return len(self._read()[1].get("backup") or [])

    def oidc_key(self) -> str:
        return str(self._read()[1].get("oidc_key") or "")

    # -- turning it on (S-2FA-2) --
    def begin(self) -> tuple[str, str]:
        """A new secret to put in the authenticator app: (secret as text, otpauth:// address). Not in
        force until a code from it is confirmed. Shown once; only the sealed form is stored."""
        secret = new_totp_secret()
        sealed = self.sealer.seal(secret, self.account)

        def put(st: dict) -> dict:
            if st.get("secret"):
                raise SecondStepError("The second step is already on.")
            st["pending"] = sealed
            return st

        self._change(put)
        return secret, totp_uri(self.app_name, self.account, secret)

    def confirm(self, code: str) -> list[str] | None:
        """Turn it on with the first right code. Returns the backup codes (shown once), or None for a
        wrong code."""
        old, st = self._read()
        secret = self.sealer.open(st.get("pending") or "", self.account)
        if st.get("secret") or not secret:
            raise SecondStepError("Start again: the new secret is no longer waiting.")
        step = totp_verify(secret, str(code or ""), 0)
        if step is None:
            return None
        codes, hashes = new_backup_codes()
        new = dict(st, secret=st["pending"], pending=None, last_step=step, backup=hashes)
        if not self._write(old, new):
            return None
        return codes

    def cancel(self) -> None:
        self._change(lambda st: dict(st, pending=None))

    # -- codes (S-2FA-1, S-2FA-4) --
    def check(self, code: str, backup_ok: bool = True) -> str | None:
        """Check and use up a code. Returns "code" or "backup code", or None for a wrong, used or
        replayed code. One swap: the new step (or the rest of the backup codes) is saved in the same
        write that accepts the code."""
        old, st = self._read()
        if not st.get("secret") or not isinstance(code, str):
            return None
        secret = self.sealer.open(st["secret"], self.account)
        if secret is not None:
            step = totp_verify(secret, code, int(st.get("last_step") or 0))
            if step is not None:
                return "code" if self._write(old, dict(st, last_step=step)) else None
        if backup_ok:
            remaining, ok = use_backup_code(code, list(st.get("backup") or []))
            if ok:
                return "backup code" if self._write(old, dict(st, backup=remaining)) else None
        return None

    def new_backup_codes(self) -> list[str]:
        """A new set replaces the old one (S-2FA-4). Call after checking the password and a code."""
        codes, hashes = new_backup_codes()

        def put(st: dict) -> dict:
            if not st.get("secret"):
                raise SecondStepError("The second step is not on.")
            st["backup"] = hashes
            return st

        self._change(put)
        return codes

    def turn_off(self) -> None:
        """Remove the secret and the backup codes. Refused while single sign-on is linked (S-2FA-3)."""

        def off(st: dict) -> dict:
            if st.get("oidc_key"):
                raise SecondStepError("Remove the single sign-on link first.")
            return {}

        self._change(off)

    def reset(self) -> None:
        """`reset-password`: remove the secret, the backup codes and the SSO key (S-SETUP-7), readable or not."""
        for _ in range(5):
            old = self.store.load()
            if old is None or self.store.swap(old, None):
                return
        raise SecondStepError("Someone else changed the sign-in settings at the same time. Try again.")

    # -- the SSO key (S-OIDC-7, S-OIDC-8) --
    def bind(self, key: str) -> bool:
        """Bind the key if none is bound and the second step is on (compare-and-swap)."""
        old, st = self._read()
        if st.get("oidc_key") or not st.get("secret") or not key:
            return False
        return self._write(old, dict(st, oidc_key=key))

    def unbind(self) -> None:
        self._change(lambda st: dict(st, oidc_key=None))


# Outcomes of SignIn2 steps.
DONE, WRONG, BLOCKED, ENDED, BUSY, STEP, REFUSED, LINKED = (
    "done", "wrong", "blocked", "ended", "busy", "step", "refused", "linked")


@dataclass
class Outcome:
    result: str
    message: str = ""
    token: str = ""        # the pending second step's token (STEP)
    via: str = "password"  # how the sign-in began: "password" or "sso" (only a password session may hand-bind)


class SignIn2:
    """The limiter flow of the second step (S-2FA-5) and of single sign-on (S-OIDC-8, S-OIDC-10)."""

    def __init__(self, security: Security, limiter: Limiter, sso: SSO, log: Callable[[str], None]) -> None:
        self.security, self.limiter, self.sso, self.log = security, limiter, sso, log
        self.steps = SecondStep()
        self._via: dict[str, str] = {}   # pending steps started by SSO (token -> "sso"), memory only
        self._link_grants: dict[str, float] = {}
        self._grant_lock = threading.Lock()

    @property
    def account(self) -> str:
        return self.security.account

    # -- after a right password --
    def begin_step(self, client: str, via: str = "password", counted: bool = False) -> Outcome:
        """The password (or a hand-bound SSO sign-in) was right and the second step is on. Count the
        try (no limiter success until the code is right, S-2FA-5) and start a pending step. counted=True:
        limiter.attempt already counted it (S-RATE-5). STEP: send the token in an HttpOnly cookie. BUSY: too
        many sign-ins are waiting."""
        if not counted:
            self.limiter.fail(limit_key(client, self.account))
        try:
            token = self.steps.begin(self.account)
        except PendingFullError:
            return Outcome(BUSY, "Too many sign-ins are waiting. Try again in a few minutes.")
        if via != "password":
            with self._grant_lock:
                self._via = {k: v for k, v in self._via.items() if self.steps.peek(k)}
                self._via[token] = via
        self.log(f"Sign-in: {via} right, waiting for the second step: user={self.account!r} client={client}")
        return Outcome(STEP, token=token, via=via)

    def finish_step(self, client: str, token: str, code: str) -> Outcome:
        """The code page. DONE: make the session. WRONG: show the page again. ENDED: back to the
        password. BUSY and BLOCKED: show the message (BUSY is not a wrong try)."""
        user = self.steps.peek(token or "")
        if not user:
            return Outcome(ENDED, "The sign-in timed out. Sign in again.")
        key = limit_key(client, user)
        attempt = self.limiter.attempt(key)      # counted until the code is right (S-RATE-5)
        if attempt is None:
            self.log(f"Second step refused: user={user!r} client={client} reason=too many failures")
            return Outcome(BLOCKED, "Too many tries. Wait 15 minutes.")
        kind: list[str] = []

        def check(_user: str) -> bool:
            k = self.security.check(code)
            if k:
                kind.append(k)
            return bool(k)

        try:
            _, ok = self.steps.check(token, check)
        except StepEndedError:
            attempt.give_back()
            return Outcome(ENDED, "The sign-in timed out. Sign in again.")
        except StepBusyError:
            attempt.give_back()
            return Outcome(BUSY, "That code is being checked. Wait a moment.")
        except Exception:                        # no answer about the code: not a wrong try
            attempt.give_back()
            raise
        if ok:
            self.limiter.success(key)
            with self._grant_lock:
                via = self._via.pop(token, "password")
            self.log(f"Second step passed with a {kind[0]}: user={user!r} client={client}")
            return Outcome(DONE, via=via)
        self.log(f"Second step failed: user={user!r} client={client} reason=wrong code")
        if self.steps.peek(token) is None:
            return Outcome(ENDED, "Too many wrong codes. Sign in again.")
        return Outcome(WRONG, "That code is not right.")

    def cancel_step(self, token: str) -> None:
        self.steps.end(token or "")

    # -- single sign-on --
    def sso_start(self, client: str) -> tuple[Outcome, OIDCStart | None]:
        key = limit_key(client, SSO_LIMIT_NAME)
        if self.limiter.attempt(key) is None:    # counted until a sign-in finishes (S-OIDC-10)
            self.log(f"Single sign-on refused: client={client} reason=too many failures")
            return Outcome(BLOCKED, "Too many tries. Wait 15 minutes."), None
        try:
            return Outcome(DONE), self.sso.start()
        except OIDCError as e:
            self.log(f"Single sign-on start failed: client={client} reason={e.kind}")
            return Outcome(REFUSED, "Single sign-on is not available right now."), None

    def grant_link(self, session_hash: str) -> None:
        """The password and a current code were confirmed for a hand bind: allow one link start
        from that session for 2 minutes."""
        with self._grant_lock:
            now = time.time()
            for k in [k for k, t in self._link_grants.items() if t <= now]:
                del self._link_grants[k]
            self._link_grants[session_hash] = now + 120

    def link_start(self, client: str, session_hash: str) -> tuple[Outcome, OIDCStart | None]:
        with self._grant_lock:
            ok = self._link_grants.pop(session_hash, 0) > time.time()
        if not ok:
            return Outcome(REFUSED, "Confirm with your password and a code first."), None
        key = limit_key(client, SSO_LIMIT_NAME)
        if self.limiter.attempt(key) is None:
            return Outcome(BLOCKED, "Too many tries. Wait 15 minutes."), None
        try:
            return Outcome(DONE), self.sso.start_link(self.account)
        except OIDCError as e:
            self.log(f"Single sign-on link start failed: client={client} reason={e.kind}")
            return Outcome(REFUSED, "Single sign-on is not available right now."), None

    def sso_finish(self, client: str, query: Mapping[str, Any], binding: str,
                   session_user: str | None, password_session: bool) -> Outcome:
        """The callback. DONE: make a session for the account. STEP: a pending second step (token).
        LINKED: the hand bind is saved (make no session). REFUSED, BLOCKED, BUSY: show the message.
        Delete the binding cookie in every case (sso.binding_cookie("", secure)). session_user is the
        account of the request's session, password_session whether a password sign-in made it."""
        skey = limit_key(client, SSO_LIMIT_NAME)
        attempt = self.limiter.attempt(skey)     # counted until the sign-in or the link is right (S-RATE-5)
        if attempt is None:
            return Outcome(BLOCKED, "Too many tries. Wait 15 minutes.")
        try:
            return self._sso_finish(client, query, binding, session_user, password_session, skey, attempt)
        except Exception:                        # no answer about the sign-in: not a wrong try
            attempt.give_back()
            raise

    def _sso_finish(self, client: str, query: Mapping[str, Any], binding: str, session_user: str | None,
                    password_session: bool, skey: str, attempt: Attempt) -> Outcome:
        try:
            res = self.sso.finish(query, binding)
        except OIDCError as e:
            self.log(f"Single sign-on failed: client={client} reason={e.kind}")
            return Outcome(REFUSED, "Single sign-on failed. Try again.")
        if res.link:                                           # hand bind round-trip (S-OIDC-8)
            if res.link != self.account or session_user != self.account or not password_session:
                self.log(f"Single sign-on link refused: user={res.link!r} client={client} reason=not the same session")
                return Outcome(REFUSED, "Linking needs the same signed-in session that started it.")
            bound = self.security.oidc_key()
            if bound and bound != res.key:
                attempt.give_back()
                self.log(f"Single sign-on link refused: user={self.account!r} client={client} reason=already linked")
                return Outcome(REFUSED, "Single sign-on is already linked. Remove that link first.")
            if not bound and not self.security.bind(res.key):
                attempt.give_back()
                self.log(f"Single sign-on link refused: user={self.account!r} client={client} "
                         "reason=second step is off, or changed meanwhile")
                return Outcome(REFUSED, "Turn the second step on, then link again.")
            self.limiter.success(skey)
            self.log(f"Single sign-on linked by hand: user={self.account!r} "
                     f"provider_user={res.username!r} client={client}")
            return Outcome(LINKED)
        bound = self.security.oidc_key()
        if not bound or not secrets.compare_digest(bound.encode(), res.key.encode()):
            # One account, the admin: SSO never makes accounts and never matches a name (S-OIDC-7, S-OIDC-8).
            self.log(f"Single sign-on refused: provider_user={res.username!r} client={client} "
                     "reason=no account linked to this sign-in")
            return Outcome(REFUSED, "No account here is linked to that sign-in.")
        self.limiter.success(skey)
        if sso_needs_second_step(True, self.sso.settings.provider_2fa):
            if not self.security.is_on():
                self.log(f"Single sign-on refused: user={self.account!r} client={client} reason=second step is off")
                return Outcome(REFUSED, "Turn the second step on first, or sign in with your password.")
            if self.limiter.attempt(limit_key(client, self.account)) is None:
                self.log(f"Single sign-on refused: user={self.account!r} client={client} reason=too many failures")
                return Outcome(BLOCKED, "Too many tries. Wait 15 minutes.")
            return self.begin_step(client, via="sso", counted=True)
        self.log(f"Sign-in by single sign-on: user={self.account!r} client={client}")
        return Outcome(DONE, via="sso")
