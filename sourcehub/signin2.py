"""AoN Sign-In 2.0.1 for an app with one account (the admin): the second step and single sign-on.

App code, not part of the vendored module. The same file is used in List-Hub, Summary-Hub and Model
Vault; only the small Store adapter differs per app. Rule IDs (S-2FA-5, S-OIDC-8, ...) point at
SPEC.md in the aon-signin repo.

Second step (section 12, optional, off until the user turns it on)
  * Turn on: a new authenticator secret, shown once as an otpauth:// address and as text; on only
    after the first right code, whose step becomes the last used step (S-2FA-2). Then 10 backup
    codes are shown once; only their SHA-256 is stored (S-2FA-4).
  * Sign-in: a right password for an account with the second step on makes no session. It counts as
    a limiter try and starts a pending step (5 minutes, cookie). A right code or backup code ends it,
    clears the limiter and makes the session; a wrong one counts (S-2FA-5).
  * Turn off, or a new set of backup codes: the password plus a current code or a backup code
    (S-2FA-3, S-2FA-4). `reset-password` removes the secret, the backup codes and the SSO key.
  * The secret is sealed with AES-256-GCM (`cryptography`), a random 12-byte nonce and the account
    name as associated data. The 32-byte key is in its own file next to the database, made at first
    start, owner-only (S-2FA-2). Lose the key file and the secret cannot be opened: sign in with a
    backup code and turn the second step off and on again, or run `reset-password`.

Single sign-on (section 11, off until OIDC_ISSUER, OIDC_CLIENT_ID and OIDC_REDIRECT_URL are set)
  * With one account, the admin, the only way in by SSO is the admin's hand bind (S-OIDC-8): from a
    session that a password sign-in made, with the password and a current authenticator code (no
    backup code, the second step must be on), the app starts a link round-trip at the provider and
    binds the returned `issuer|sub` key. SSO never makes accounts here and never matches by name.
  * After the bind, "Sign in with single sign-on" works for the admin. The app still asks for its
    own second step unless OIDC_PROVIDER_2FA is on (off by default); with it off and the second step
    off, the SSO sign-in is refused (S-OIDC-8, S-OIDC-10).
  * The module does no HTTP; this file reads the discovery document, posts to the token endpoint and
    never follows redirects (S-OIDC-6). Start and callback count in the limiter under the client
    address and "(single sign-on)" (S-OIDC-10).

Storage. The account's state is one JSON object ("security"), changed only by Store.swap(old, new):
a compare-and-swap that writes only while the stored text is still `old`. Accepting a code (and
saving its step), using a backup code and binding the SSO key are each one swap, so one code or one
step works once even across processes (S-2FA-1, S-OIDC-7). Fields: `secret` (sealed), `pending`
(sealed secret waiting for its first code), `last_step`, `backup` (hashes), `oidc_key`.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from .aon_signin import (
    OIDC,
    SSO_LIMIT_NAME,
    Limiter,
    OIDCError,
    OIDCStart,
    SecondStep,
    StepBusyError,
    StepEndedError,
    check_discovery,
    id_token_from,
    limit_key,
    new_backup_codes,
    new_totp_secret,
    sso_needs_second_step,
    totp_uri,
    totp_verify,
    use_backup_code,
)

KEY_BYTES = 32
DISCOVERY_SECONDS = 3 * 3600   # read the provider's configuration again every few hours


class Store(Protocol):
    """Where the account's security state lives (one JSON text, None when empty)."""

    def load(self) -> str | None: ...

    def swap(self, old: str | None, new: str | None) -> bool:
        """Write `new` only if the stored text is still `old`. True when written."""
        ...


# ---------------------------------------------------------------------------------------- sealing


class Sealer:
    """AES-256-GCM with a key in its own file (S-2FA-2). Never a home-made cipher."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._key: bytes | None = None
        self._lock = threading.Lock()

    def ensure(self) -> None:
        """Make the key file if it is missing (at start, so a key exists before the first secret)."""
        self._get(create=True)

    def _get(self, create: bool) -> bytes | None:
        with self._lock:
            if self._key is not None:
                return self._key
            try:
                data = self.path.read_bytes()
            except FileNotFoundError:
                if not create:
                    return None
                self.path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
                except FileExistsError:
                    data = self.path.read_bytes()
                else:
                    with os.fdopen(fd, "wb") as f:
                        f.write(secrets.token_bytes(KEY_BYTES))
                    data = self.path.read_bytes()
            if len(data) != KEY_BYTES:
                raise ValueError(f"{self.path} is not a {KEY_BYTES}-byte key file")
            self._key = data
            return data

    def seal(self, text: str, account: str) -> str:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        key = self._get(create=True)
        nonce = secrets.token_bytes(12)
        sealed = AESGCM(key).encrypt(nonce, text.encode("utf-8"), account.encode("utf-8"))
        return base64.b64encode(nonce + sealed).decode("ascii")

    def open(self, blob: str, account: str) -> str | None:
        """The secret, or None when the key file is missing or does not fit."""
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        key = self._get(create=False)
        if key is None or not blob:
            return None
        try:
            raw = base64.b64decode(blob)
            return AESGCM(key).decrypt(raw[:12], raw[12:], account.encode("utf-8")).decode("utf-8")
        except (InvalidTag, ValueError):
            return None


# ---------------------------------------------------------------------------------- second step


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

    def __init__(self, store: Store, sealer: Sealer, account: str, app_name: str):
        self.store, self.sealer, self.account, self.app_name = store, sealer, account, app_name

    # -- state --
    def _read(self) -> tuple[str | None, dict]:
        text = self.store.load()
        try:
            state = json.loads(text) if text else {}
        except ValueError:
            state = {}
        return text, state if isinstance(state, dict) else {}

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
        """Remove the secret and the backup codes (S-2FA-3). A bound SSO key stays."""
        self._change(lambda st: {"oidc_key": st.get("oidc_key")})

    def reset(self) -> None:
        """`reset-password`: remove the secret, the backup codes and the SSO key (S-SETUP-7)."""
        self._change(lambda st: {})

    # -- the SSO key (S-OIDC-7, S-OIDC-8) --
    def bind(self, key: str) -> bool:
        """Bind the key if none is bound (compare-and-swap)."""
        old, st = self._read()
        if st.get("oidc_key") or not key:
            return False
        return self._write(old, dict(st, oidc_key=key))

    def unbind(self) -> None:
        self._change(lambda st: dict(st, oidc_key=None))


# --------------------------------------------------------------------------------- single sign-on


@dataclass
class SSOSettings:
    issuer: str = ""
    client_id: str = ""
    client_secret: str = ""
    redirect_url: str = ""
    provider_2fa: bool = False         # OIDC_PROVIDER_2FA: the provider's second factor stands in for the app's
    scopes: list[str] = field(default_factory=list)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "SSOSettings":
        e = os.environ if env is None else env
        g = lambda k: (e.get(k) or "").strip()
        return cls(issuer=g("OIDC_ISSUER"), client_id=g("OIDC_CLIENT_ID"), client_secret=g("OIDC_CLIENT_SECRET"),
                   redirect_url=g("OIDC_REDIRECT_URL"),
                   provider_2fa=g("OIDC_PROVIDER_2FA").lower() in ("1", "true", "yes", "on"),
                   scopes=[s for s in g("OIDC_SCOPES").replace(",", " ").split() if s])

    @property
    def enabled(self) -> bool:
        """SSO is offered only when issuer, client ID and redirect address are all set (section 11)."""
        return bool(self.issuer and self.client_id and self.redirect_url)


class SSOError(Exception):
    """A failed single sign-on; the message is safe to show and to log (no code, token or state)."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # never follow a redirect (S-OIDC-6)
        return None


class UrllibHTTP:
    """The three provider requests, with the standard library, never following redirects."""

    def __init__(self, timeout: float = 15.0):
        self.timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirect)

    def _json(self, req: urllib.request.Request) -> tuple[int, Any]:
        try:
            with self._opener.open(req, timeout=self.timeout) as r:
                status, body = r.status, r.read(1 << 20)
        except urllib.error.HTTPError as e:
            status, body = e.code, e.read(1 << 20)
        try:
            return status, json.loads(body.decode("utf-8"))
        except ValueError:
            return status, None

    def get_json(self, url: str) -> tuple[int, Any]:
        return self._json(urllib.request.Request(url, headers={"Accept": "application/json"}))

    def post_form(self, url: str, form: Mapping[str, str]) -> tuple[int, Any]:
        data = urllib.parse.urlencode(form).encode("ascii")
        return self._json(urllib.request.Request(url, data=data, method="POST", headers={
            "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"}))


@dataclass
class SSOResult:
    key: str              # issuer|sub (S-OIDC-7)
    link: str             # the account a link round-trip was started for, "" for a sign-in
    username: str         # preferred_username, for the log only


class SSO:
    """The provider: discovery, start, link start and callback (S-OIDC-1 to S-OIDC-6)."""

    def __init__(self, settings: SSOSettings, http: Any = None):
        self.settings = settings
        self.http = http or UrllibHTTP()
        self._lock = threading.Lock()
        self._doc: dict | None = None
        self._doc_until = 0.0
        self._oidc: OIDC | None = None

    @property
    def enabled(self) -> bool:
        return self.settings.enabled

    def _provider(self) -> tuple[OIDC, dict]:
        s = self.settings
        with self._lock:
            if self._doc is None or time.time() >= self._doc_until:
                url = s.issuer.rstrip("/") + "/.well-known/openid-configuration"
                try:
                    status, doc = self.http.get_json(url)
                except Exception as e:
                    raise SSOError(f"could not read the provider's configuration ({e.__class__.__name__})") from None
                if status != 200 or not isinstance(doc, dict):
                    raise SSOError(f"the provider's configuration answered {status}")
                try:
                    check_discovery(s.issuer, doc)
                except OIDCError:
                    raise SSOError("the provider's configuration does not match OIDC_ISSUER, "
                                   "or one of its addresses is not https") from None
                self._doc, self._doc_until = doc, time.time() + DISCOVERY_SECONDS
            doc = self._doc
            if self._oidc is None or self._oidc.authorization_endpoint != doc["authorization_endpoint"]:
                self._oidc = OIDC(s.issuer, s.client_id, s.redirect_url, doc["authorization_endpoint"],
                                  scopes=s.scopes or None)
            return self._oidc, doc

    def start(self) -> OIDCStart:
        return self._provider()[0].start()

    def start_link(self, account: str) -> OIDCStart:
        return self._provider()[0].start_link(account)

    def finish(self, query: Mapping[str, Any], binding: str) -> SSOResult:
        """Check the callback, trade the code at the token endpoint and check the ID token. Raises
        OIDCError (log its kind) or SSOError."""
        oidc, doc = self._provider()
        cb = oidc.callback(query, binding)
        form = oidc.token_form(cb)
        if self.settings.client_secret:
            form["client_secret"] = self.settings.client_secret    # client_secret_post
        try:
            status, answer = self.http.post_form(doc["token_endpoint"], form)
        except Exception as e:
            raise SSOError(f"the provider could not be reached ({e.__class__.__name__})") from None
        if status != 200 or not isinstance(answer, dict):
            raise SSOError(f"the provider refused the code ({status})")
        claims = oidc.check_id_token(id_token_from(answer), cb)
        name = claims.claims.get("preferred_username")
        return SSOResult(claims.key, cb.link, name if isinstance(name, str) else "")


# -------------------------------------------------------------------------------- the sign-in flow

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

    def __init__(self, security: Security, limiter: Limiter, sso: SSO, log: Callable[[str], None]):
        self.security, self.limiter, self.sso, self.log = security, limiter, sso, log
        self.steps = SecondStep()
        self._via: dict[str, str] = {}   # pending steps started by SSO (token -> "sso"), memory only
        self._link_grants: dict[str, float] = {}
        self._grant_lock = threading.Lock()

    @property
    def account(self) -> str:
        return self.security.account

    # -- after a right password --
    def begin_step(self, client: str, via: str = "password") -> Outcome:
        """The password (or a hand-bound SSO sign-in) was right and the second step is on. Count the
        try (no limiter success until the code is right, S-2FA-5) and start a pending step."""
        self.limiter.fail(limit_key(client, self.account))
        token = self.steps.begin(self.account)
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
        if self.limiter.blocked(key):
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
            return Outcome(ENDED, "The sign-in timed out. Sign in again.")
        except StepBusyError:
            return Outcome(BUSY, "That code is being checked. Wait a moment.")
        if ok:
            self.limiter.success(key)
            with self._grant_lock:
                via = self._via.pop(token, "password")
            self.log(f"Second step passed with a {kind[0]}: user={user!r} client={client}")
            return Outcome(DONE, via=via)
        self.limiter.fail(key)
        self.log(f"Second step failed: user={user!r} client={client} reason=wrong code")
        if self.steps.peek(token) is None:
            return Outcome(ENDED, "Too many wrong codes. Sign in again.")
        return Outcome(WRONG, "That code is not right.")

    def cancel_step(self, token: str) -> None:
        self.steps.end(token or "")

    # -- single sign-on --
    def sso_start(self, client: str) -> tuple[Outcome, OIDCStart | None]:
        key = limit_key(client, SSO_LIMIT_NAME)
        if self.limiter.blocked(key):
            self.log(f"Single sign-on refused: client={client} reason=too many failures")
            return Outcome(BLOCKED, "Too many tries. Wait 15 minutes."), None
        self.limiter.fail(key)       # counted until a sign-in finishes (S-OIDC-10)
        try:
            return Outcome(DONE), self.sso.start()
        except (OIDCError, SSOError) as e:
            self.log(f"Single sign-on start failed: client={client} reason={getattr(e, 'kind', e)}")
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
        if self.limiter.blocked(key):
            return Outcome(BLOCKED, "Too many tries. Wait 15 minutes."), None
        self.limiter.fail(key)
        try:
            return Outcome(DONE), self.sso.start_link(self.account)
        except (OIDCError, SSOError) as e:
            self.log(f"Single sign-on link start failed: client={client} reason={getattr(e, 'kind', e)}")
            return Outcome(REFUSED, "Single sign-on is not available right now."), None

    def sso_finish(self, client: str, query: Mapping[str, Any], binding: str,
                   session_user: str | None, password_session: bool) -> Outcome:
        """The callback. DONE: make a session for the account. STEP: a pending second step (token).
        LINKED: the hand bind is saved (make no session). REFUSED/BLOCKED: show the message."""
        skey = limit_key(client, SSO_LIMIT_NAME)
        if self.limiter.blocked(skey):
            return Outcome(BLOCKED, "Too many tries. Wait 15 minutes.")
        try:
            res = self.sso.finish(query, binding)
        except OIDCError as e:
            self.limiter.fail(skey)
            self.log(f"Single sign-on failed: client={client} reason={e.kind}")
            return Outcome(REFUSED, "Single sign-on failed. Try again.")
        except SSOError as e:
            self.limiter.fail(skey)
            self.log(f"Single sign-on failed: client={client} reason={e}")
            return Outcome(REFUSED, "Single sign-on failed. Try again.")
        if res.link:                                           # hand bind round-trip (S-OIDC-8)
            if res.link != self.account or session_user != self.account or not password_session:
                self.limiter.fail(skey)
                self.log(f"Single sign-on link refused: user={res.link!r} client={client} reason=not the same session")
                return Outcome(REFUSED, "Linking needs the same signed-in session that started it.")
            bound = self.security.oidc_key()
            if bound and bound != res.key:
                self.log(f"Single sign-on link refused: user={self.account!r} client={client} reason=already linked")
                return Outcome(REFUSED, "Single sign-on is already linked. Remove that link first.")
            if not bound and not self.security.bind(res.key):
                return Outcome(REFUSED, "The link changed at the same time. Try again.")
            self.limiter.success(skey)
            self.log(f"Single sign-on linked by hand: user={self.account!r} provider_user={res.username!r} client={client}")
            return Outcome(LINKED)
        bound = self.security.oidc_key()
        if not bound or not secrets.compare_digest(bound.encode(), res.key.encode()):
            # One account, the admin: SSO never makes accounts and never matches a name (S-OIDC-7, S-OIDC-8).
            self.limiter.fail(skey)
            self.log(f"Single sign-on refused: provider_user={res.username!r} client={client} reason=no account linked to this sign-in")
            return Outcome(REFUSED, "No account here is linked to that sign-in.")
        self.limiter.success(skey)
        if sso_needs_second_step(True, self.sso.settings.provider_2fa):
            if not self.security.is_on():
                self.log(f"Single sign-on refused: user={self.account!r} client={client} reason=second step is off")
                return Outcome(REFUSED, "Turn the second step on first, or sign in with your password.")
            return self.begin_step(client, via="sso")
        self.log(f"Sign-in by single sign-on: user={self.account!r} client={client}")
        return Outcome(DONE, via="sso")
