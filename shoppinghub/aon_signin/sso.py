"""Optional part (2.1): the HTTP side of single sign-on (S-OIDC-11). Port of go/signin/sso.go.

Not imported by the package itself: an app with single sign-on writes `from .aon_signin.sso import SSO,
SSOSettings`. Standard library only. It reads the provider's discovery document, gives the binding cookie,
posts to the token endpoint and checks the ID token. It knows no accounts and no limiter: the app decides
which account a key belongs to (S-OIDC-7, S-OIDC-8) and counts tries (S-OIDC-10), or, with one account,
uses SignIn2 from one_account.py.

Every failure is an OIDCError; its kind is safe to log (S-LOG-1). Kind "discovery": the provider's
configuration could not be read or does not fit. Kind "token": the token endpoint could not be reached,
refused the code or gave an unusable answer.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol

from .oidc import OIDC, OIDC_STATE_TTL, IDClaims, OIDCError, OIDCStart, check_discovery, check_endpoint, id_token_from
from .session import session_cookie

# Default name of the binding cookie (S-OIDC-3). Browsers share cookies between ports of one host, so apps on
# one server SHOULD each set their own.
SSO_COOKIE = "aon_oidc"
SSO_TIMEOUT = 15.0         # seconds one provider request may take
SSO_REFRESH = 6 * 3600     # how long a discovery document is used before it is read again
SSO_RETRY = 60             # how long the last good document is used after a refresh failed
SSO_MAX_ANSWER = 64 << 10  # longest provider answer that is read, in bytes


@dataclass
class SSOSettings:
    """The OIDC_* settings (section 11). enabled is False while single sign-on is off or unusable."""

    issuer: str = ""
    client_id: str = ""
    client_secret: str = field(default="", repr=False)  # "" for a public client; never in a log (S-OIDC-9)
    redirect_url: str = ""
    provider_2fa: bool = False  # OIDC_PROVIDER_2FA (off by default): second argument of sso_needs_second_step
    scopes: list[str] = field(default_factory=list)  # empty: openid profile email

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "SSOSettings":
        e = os.environ if env is None else env

        def get(name: str) -> str:
            return (e.get(name) or "").strip()

        return cls(issuer=get("OIDC_ISSUER"), client_id=get("OIDC_CLIENT_ID"), client_secret=get("OIDC_CLIENT_SECRET"),
                   redirect_url=get("OIDC_REDIRECT_URL"),
                   provider_2fa=get("OIDC_PROVIDER_2FA").lower() in ("1", "true", "yes", "on"),
                   scopes=get("OIDC_SCOPES").replace(",", " ").split())

    @property
    def problem(self) -> str:
        """Why the settings cannot be used, or "". Log it at start: single sign-on is off until it is fixed."""
        if not (self.issuer and self.client_id and self.redirect_url):
            return ""
        try:
            check_endpoint(self.issuer)
        except OIDCError:
            return "OIDC_ISSUER must be an https address (http only to this machine)"
        try:
            u = urllib.parse.urlsplit(self.redirect_url)
            good = u.scheme in ("https", "http") and bool(u.hostname) and "#" not in self.redirect_url
        except ValueError:
            good = False
        if not good:
            return "OIDC_REDIRECT_URL must be the full callback address registered at the provider"
        if self.scopes and "openid" not in self.scopes:
            return "OIDC_SCOPES must contain openid"
        return ""

    @property
    def enabled(self) -> bool:
        """Offer single sign-on only when this is True; else show no button and answer 404."""
        return bool(self.issuer and self.client_id and self.redirect_url) and not self.problem


class HTTP(Protocol):
    """The two provider requests. Both return (status, decoded JSON or None), never follow a redirect, and
    raise OSError when the provider cannot be reached. Tests give SSO their own."""

    def get_json(self, url: str) -> tuple[int, Any]: ...

    def post_form(self, url: str, form: Mapping[str, str]) -> tuple[int, Any]: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # S-OIDC-6
        return None


class UrllibHTTP:
    """HTTP with the standard library. The whole request has timeout seconds, name lookup and headers
    included. urllib's own timeout holds for each socket read only, so the request runs in a helper thread and
    the caller stops waiting for it at the deadline."""

    def __init__(self, timeout: float = SSO_TIMEOUT) -> None:
        self.timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirect)

    def _json(self, req: urllib.request.Request) -> tuple[int, Any]:
        done: list[tuple[int, Any]] = []
        failed: list[Exception] = []

        def run() -> None:
            try:
                done.append(self._request(req))
            except Exception as e:
                failed.append(e)

        t = threading.Thread(target=run, name="sso-request", daemon=True)
        t.start()
        t.join(self.timeout)
        if failed:
            raise failed[0]
        if not done:
            raise TimeoutError("the provider answers too slowly")
        return done[0]

    def _request(self, req: urllib.request.Request) -> tuple[int, Any]:
        req.add_header("Accept", "application/json")
        end = time.monotonic() + self.timeout
        try:
            with self._opener.open(req, timeout=self.timeout) as r:
                status, body = r.status, b""
                while len(body) <= SSO_MAX_ANSWER and (part := r.read1(SSO_MAX_ANSWER + 1 - len(body))):
                    body += part
                    if time.monotonic() > end:
                        raise TimeoutError("the provider answers too slowly")
        except urllib.error.HTTPError as e:  # any status that is not 2xx, redirects included
            with e:
                return e.code, None
        if len(body) > SSO_MAX_ANSWER:
            return status, None
        try:
            return status, json.loads(body.decode("utf-8"))
        except (ValueError, RecursionError):
            return status, None

    def get_json(self, url: str) -> tuple[int, Any]:
        return self._json(urllib.request.Request(url))

    def post_form(self, url: str, form: Mapping[str, str]) -> tuple[int, Any]:
        data = urllib.parse.urlencode(form).encode("ascii")
        return self._json(urllib.request.Request(url, data=data, method="POST", headers={
            "Content-Type": "application/x-www-form-urlencoded"}))


@dataclass
class SSOResult:
    """A checked sign-in. link is the account a link round-trip was started for ("" for a sign-in): bind key
    only if the request's session is that account, and make no session (S-OIDC-8)."""

    claims: IDClaims
    link: str

    @property
    def key(self) -> str:
        """The account key issuer|sub (S-OIDC-7)."""
        return self.claims.key

    @property
    def username(self) -> str:
        """preferred_username, for the log and the link-by-name path (S-OIDC-7); "" if there is none."""
        name = self.claims.claims.get("preferred_username")
        return name if isinstance(name, str) else ""


class SSO:
    """One provider: discovery, start, link start and callback (S-OIDC-1 to S-OIDC-6). Thread-safe. The calls
    block for up to 15 seconds per provider request: in an async app use a plain `def` route or a thread."""

    def __init__(self, settings: SSOSettings, http: HTTP | None = None, *, cookie: str = SSO_COOKIE,
                 now: Callable[[], float] | None = None) -> None:
        self.settings, self.cookie = settings, cookie
        self.http: HTTP = http or UrllibHTTP()
        self._now = now or time.time
        self._oidc = OIDC(settings.issuer, settings.client_id, settings.redirect_url, "", settings.scopes or None,
                          now=self._now)
        self._lock = threading.Lock()  # one discovery request at a time
        self._token = ""               # token endpoint; "" until the first good document
        self._until = 0.0
        self._tries = 0                # finished discovery requests

    @property
    def enabled(self) -> bool:
        return self.settings.enabled

    def discover(self) -> None:
        """Read the discovery document if there is none yet or it is older than SSO_REFRESH. start and
        start_link call it, so an app needs it only to log at start whether the provider can be reached. A
        failed refresh keeps the last good document. Without one it raises OIDCError("discovery"). Calls that
        wait for a running request share its answer, so a provider that does not answer makes them wait once
        and not one after the other."""
        if not self.enabled:
            raise OIDCError("config")
        seen = self._tries
        with self._lock:
            if self._token and self._now() < self._until:
                return
            if self._tries != seen and not self._token:  # another request failed meanwhile
                raise OIDCError("discovery")
            try:
                status, doc = self.http.get_json(self.settings.issuer.rstrip("/") + "/.well-known/openid-configuration")
                if status != 200 or not isinstance(doc, dict):
                    raise OIDCError("discovery")
                check_discovery(self.settings.issuer, doc)
            except Exception as e:
                if not self._token:
                    raise OIDCError("discovery") from e
                self._until = self._now() + SSO_RETRY
                return
            finally:
                self._tries += 1
            self._oidc.authorization_endpoint = doc["authorization_endpoint"]
            self._token = doc["token_endpoint"]
            self._until = self._now() + SSO_REFRESH

    def start(self) -> OIDCStart:
        """Start a sign-in: redirect to url and set binding_cookie(start.binding, secure). Check the limiter
        first (S-OIDC-10)."""
        self.discover()
        return self._oidc.start()

    def start_link(self, account: str) -> OIDCStart:
        """Start a link round-trip for a signed-in account (S-OIDC-8 hand bind)."""
        self.discover()
        return self._oidc.start_link(account)

    def binding_cookie(self, binding: str, secure: bool) -> dict[str, Any]:
        """The binding cookie as arguments for response.set_cookie(**kw) (S-OIDC-3). binding "" deletes it: do
        that in every answer of the callback route. secure is Proxies.is_https (S-SESS-2)."""
        return session_cookie(self.cookie, binding, secure, OIDC_STATE_TTL if binding else 0)

    def finish(self, query: Mapping[str, Any], binding: str) -> SSOResult:
        """Check the callback, trade the code at the token endpoint and check the ID token (S-OIDC-4,
        S-OIDC-5). query is the callback's query, binding the binding cookie's value."""
        cb = self._oidc.callback(query, binding)
        form = self._oidc.token_form(cb)
        if self.settings.client_secret:
            form["client_secret"] = self.settings.client_secret  # client_secret_post
        try:
            status, answer = self.http.post_form(self._token, form)
        except Exception as e:
            raise OIDCError("token") from e
        if status != 200 or not isinstance(answer, dict):
            raise OIDCError("token")
        return SSOResult(self._oidc.check_id_token(id_token_from(answer), cb), cb.link)
