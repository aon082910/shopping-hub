"""Single sign-on with OpenID Connect (S-OIDC-1 to S-OIDC-10). Port of go/signin/oidc.go.

The module does no HTTP. The app fetches the discovery document (check it with check_discovery),
posts token_form(...) to the token endpoint, and checks the answer's id_token with check_id_token.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import math
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping
from urllib.parse import urlencode, urlsplit

from .session import hash_token, new_token

OIDC_STATE_TTL = 10 * 60  # seconds (S-OIDC-2)
OIDC_LEEWAY = 60  # seconds (S-OIDC-5)
OIDC_MAX_ID_TOKEN = 16 << 10
OIDC_MAX_PENDING = 1000
OIDC_DEFAULT_SCOPE = "openid profile email"
# Username part of the limiter key for OIDC start and callback (S-OIDC-10): limit_key(client, SSO_LIMIT_NAME).
SSO_LIMIT_NAME = "(single sign-on)"


class OIDCError(Exception):
    """Every OIDC check raises this. kind says which rule failed: "config", "state", "provider",
    "binding", "code", "malformed", "alg", "iss", "aud", "azp", "exp", "iat", "nbf", "nonce", "sub",
    "endpoint", "discovery", "full", "id_token" (2.0.1: the token answer has no id_token, id_token_from),
    "token" (2.1, sso.py: the token endpoint could not be reached or refused).
    The message holds no code, token, state or nonce (S-LOG-1)."""

    def __init__(self, kind: str) -> None:
        super().__init__(f"OIDC sign-in refused ({kind})")
        self.kind = kind


def pkce_challenge(verifier: str) -> str:
    """The S256 code challenge of a code verifier (RFC 7636)."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")


def _loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        a = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped is not None:
        a = a.ipv4_mapped
    return a.is_loopback


def check_endpoint(url: str) -> None:
    """The endpoint rule of S-OIDC-5 and S-OIDC-6: https, or http to a loopback host; a host; no user
    name, password or fragment. Raises OIDCError("endpoint")."""
    try:
        u = urlsplit(str(url))
        host = u.hostname or ""
        bad = not u.netloc or "@" in u.netloc or "#" in str(url) or not host
    except ValueError:
        bad, u, host = True, None, ""
    if not bad:
        if u.scheme == "https":
            return
        if u.scheme == "http" and _loopback_host(host):
            return
    raise OIDCError("endpoint")


def _trim(issuer: str) -> str:
    return issuer.rstrip("/")


def subject_key(issuer: str, sub: str) -> str:
    """The account key of an outside identity: "<issuer>|<sub>", issuer without trailing "/" (S-OIDC-7)."""
    return _trim(issuer) + "|" + sub


def check_discovery(issuer: str, doc: Mapping[str, Any]) -> None:
    """Check a provider's discovery document (S-OIDC-6). Raises OIDCError("discovery")."""
    iss = doc.get("issuer") if isinstance(doc, Mapping) else None
    if not isinstance(iss, str) or _trim(iss) != _trim(issuer):
        raise OIDCError("discovery")
    for k in ("authorization_endpoint", "token_endpoint", "userinfo_endpoint"):
        if k == "userinfo_endpoint" and k not in doc:
            continue
        v = doc.get(k)
        try:
            if not isinstance(v, str):
                raise OIDCError("endpoint")
            check_endpoint(v)
        except OIDCError:
            raise OIDCError("discovery") from None


@dataclass
class IDClaims:
    """The checked claims of an ID token."""

    issuer: str
    subject: str
    claims: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return subject_key(self.issuer, self.subject)


_B64URL = re.compile(r"[A-Za-z0-9_-]*")


def _no_constant(name: str) -> Any:
    raise ValueError(name)  # NaN, Infinity: not JSON


def _part(p: str) -> Any:
    if not _B64URL.fullmatch(p) or len(p) % 4 == 1:
        raise OIDCError("malformed")
    try:
        raw = base64.urlsafe_b64decode(p + "=" * (-len(p) % 4))
        return json.loads(raw.decode("utf-8"), parse_constant=_no_constant)
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise OIDCError("malformed") from None


def _number(c: dict, name: str) -> float | None:
    v = c.get(name)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return None if math.isnan(v) or math.isinf(v) else v


def check_id_token(id_token: str, issuer: str, client_id: str, nonce: str, now: float | None = None) -> IDClaims:
    """Check an ID token from the token endpoint (S-OIDC-5). Raises OIDCError.

    Its signature is not checked: the token came straight from the token endpoint over TLS (OIDC Core
    3.1.3.7), so that endpoint must pass check_endpoint. nonce is the pending sign-in's nonce.
    """
    if not isinstance(id_token, str) or not id_token or len(id_token) > OIDC_MAX_ID_TOKEN:
        raise OIDCError("malformed")
    parts = id_token.split(".")
    if len(parts) != 3:
        raise OIDCError("malformed")
    header, c = _part(parts[0]), _part(parts[1])
    if not isinstance(header, dict) or not isinstance(c, dict):
        raise OIDCError("malformed")
    alg = header.get("alg")
    if not isinstance(alg, str) or not alg or alg.lower() == "none":
        raise OIDCError("alg")
    iss = c.get("iss")
    if not isinstance(iss, str) or _trim(iss) != _trim(issuer):
        raise OIDCError("iss")
    aud = c.get("aud")
    if isinstance(aud, str):
        auds = [aud]
    elif isinstance(aud, list) and all(isinstance(a, str) for a in aud):
        auds = aud
    else:
        raise OIDCError("aud")
    if not client_id or client_id not in auds:
        raise OIDCError("aud")
    if len(auds) > 1 and "azp" not in c:
        raise OIDCError("azp")
    if "azp" in c and c["azp"] != client_id:
        raise OIDCError("azp")
    t = float(time.time() if now is None else now)
    exp = _number(c, "exp")
    if exp is None or t > exp + OIDC_LEEWAY:
        raise OIDCError("exp")
    iat = _number(c, "iat")
    if iat is None or iat > t + OIDC_LEEWAY:
        raise OIDCError("iat")
    if "nbf" in c:
        nbf = _number(c, "nbf")
        if nbf is None or nbf > t + OIDC_LEEWAY:
            raise OIDCError("nbf")
    got = c.get("nonce")
    got = got if isinstance(got, str) else ""
    if not nonce or not hmac.compare_digest(got.encode("utf-8"), nonce.encode("utf-8")):
        raise OIDCError("nonce")
    sub = c.get("sub")
    if not isinstance(sub, str) or not sub or len(sub) > 255:
        raise OIDCError("sub")
    return IDClaims(_trim(issuer), sub, c)


def id_token_from(answer: Mapping[str, Any] | None) -> str:
    """The id_token of the token endpoint's decoded JSON answer (S-OIDC-5). A missing, empty or non-string
    id_token raises OIDCError("id_token"): the sign-in fails. Pass the result to check_id_token."""
    v = answer.get("id_token") if isinstance(answer, Mapping) else None
    if not isinstance(v, str) or not v:
        raise OIDCError("id_token")
    return v


def sso_needs_second_step(admin: bool, provider_two_factor: bool) -> bool:
    """Whether an SSO sign-in must still pass the app's own second step (S-OIDC-8, S-OIDC-10, 2.0.1). Only a
    hand-bound admin account does, and only while the app setting OIDC_PROVIDER_2FA (provider_two_factor; off
    by default) is off. Turn that setting on only when the app's client at the provider requires the
    provider's second factor (Authelia: authorization_policy: two_factor). Other SSO accounts never do. admin
    means "this key was bound by hand" (2.0.2), not "the account is an admin now": pass True for every hand-bound
    key, so a demoted admin keeps the second step."""
    return bool(admin) and not bool(provider_two_factor)


@dataclass
class OIDCStart:
    """Send the browser to url, and put binding in a cookie: session_cookie(name, binding, secure,
    OIDC_STATE_TTL), a name other than the session cookie (S-OIDC-3)."""

    url: str
    binding: str


@dataclass
class OIDCCallback:
    """A good callback: post token_form(cb) to the token endpoint, then check_id_token(..., cb.nonce).
    link is the account given to start_link, or "" for a sign-in started with start (S-OIDC-8)."""

    code: str
    verifier: str
    nonce: str
    redirect_url: str
    link: str = ""


@dataclass
class _Pending:
    verifier: str
    nonce: str
    binding: str  # hash_token of the cookie value
    expires: float
    link: str = ""  # start_link's account; "" for a sign-in


def _header_value(query: Mapping[str, Any], name: str) -> str:
    v = query.get(name) if query is not None else None
    if isinstance(v, (list, tuple)):  # parse_qs style
        v = v[0] if v else ""
    return "" if v is None else str(v)


class OIDC:
    """One provider configuration plus its pending sign-ins (S-OIDC-1 to S-OIDC-4). Thread-safe."""

    def __init__(self, issuer: str, client_id: str, redirect_url: str, authorization_endpoint: str,
                 scopes: list[str] | None = None, max_pending: int = OIDC_MAX_PENDING,
                 now: Callable[[], float] | None = None) -> None:
        self.issuer, self.client_id, self.redirect_url = issuer, client_id, redirect_url
        self.authorization_endpoint, self.scopes, self.max_pending = authorization_endpoint, scopes, max_pending
        self._now = now or time.time
        self._lock = threading.Lock()
        self._pending: dict[str, _Pending] = {}

    def _scope(self) -> str | None:
        if not self.scopes:
            return OIDC_DEFAULT_SCOPE
        return " ".join(self.scopes) if "openid" in self.scopes else None

    def start(self) -> OIDCStart:
        """Make a new sign-in (S-OIDC-1 to S-OIDC-3). Raises OIDCError("config") or OIDCError("full")."""
        return self._start("")

    def start_link(self, account: str) -> OIDCStart:
        """Start a link round-trip for a signed-in account (S-OIDC-8 hand bind): the same flow as start, but
        the callback returns link = account. The app binds the ID token's key to that account only if the
        session making the callback is still that account; it makes no new session. An empty account
        raises OIDCError("config")."""
        if not isinstance(account, str) or not account:
            raise OIDCError("config")
        return self._start(account)

    def _start(self, link: str) -> OIDCStart:
        scope = self._scope()
        try:
            ru = urlsplit(self.redirect_url or "")
            check_endpoint(self.issuer)
            check_endpoint(self.authorization_endpoint)
        except (ValueError, OIDCError):
            raise OIDCError("config") from None
        if scope is None or not self.client_id or not ru.scheme or not ru.netloc:
            raise OIDCError("config")
        state, nonce, verifier, binding = new_token(), new_token(), new_token(), new_token()
        with self._lock:
            now = self._now()
            if len(self._pending) >= self.max_pending:
                for k in [k for k, p in self._pending.items() if now >= p.expires]:
                    del self._pending[k]
                if len(self._pending) >= self.max_pending:
                    raise OIDCError("full")
            self._pending[state] = _Pending(verifier, nonce, hash_token(binding), now + OIDC_STATE_TTL, link)
        q = urlencode({"response_type": "code", "client_id": self.client_id, "redirect_uri": self.redirect_url,
                       "scope": scope, "state": state, "nonce": nonce, "code_challenge": pkce_challenge(verifier),
                       "code_challenge_method": "S256"})
        sep = "&" if "?" in self.authorization_endpoint else "?"
        return OIDCStart(self.authorization_endpoint + sep + q, binding)

    def callback(self, query: Mapping[str, Any], binding: str) -> OIDCCallback:
        """Check the provider's return (S-OIDC-4). query is the callback's query (a mapping of str or of
        lists, as parse_qs gives); binding is the binding cookie's value ("" if missing). The pending
        sign-in is used up whatever the outcome. Raises OIDCError."""
        state = _header_value(query, "state")
        with self._lock:
            p = self._pending.pop(state, None) if state else None
            now = self._now()
        if p is None or now >= p.expires:
            raise OIDCError("state")
        if _header_value(query, "error"):
            raise OIDCError("provider")
        b = str(binding or "")
        if not b or not hmac.compare_digest(hash_token(b).encode(), p.binding.encode()):
            raise OIDCError("binding")
        code = _header_value(query, "code")
        if not code:
            raise OIDCError("code")
        return OIDCCallback(code, p.verifier, p.nonce, self.redirect_url, p.link)

    def token_form(self, cb: OIDCCallback) -> dict[str, str]:
        """The body of the token request (S-OIDC-4). A confidential client adds its secret from settings."""
        return {"grant_type": "authorization_code", "code": cb.code, "redirect_uri": cb.redirect_url,
                "client_id": self.client_id, "code_verifier": cb.verifier}

    def check_id_token(self, id_token: str, cb: OIDCCallback) -> IDClaims:
        """check_id_token with this provider's issuer and client ID."""
        return check_id_token(id_token, self.issuer, self.client_id, cb.nonce, self._now())
