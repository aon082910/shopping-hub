"""A fake OpenID Connect provider for the single sign-on tests (pattern from Model-Hub's tests/oidc_fake.py).

It stands in for aon_signin.sso.UrllibHTTP: get_json for discovery, post_form for the token endpoint. The ID token it
returns is built from the nonce of the last started sign-in, as a real provider would.
"""

from __future__ import annotations

import base64
import json
import time
from urllib.parse import parse_qs, urlparse

ISSUER = "https://idp.example"
CLIENT_ID = "app"
REDIRECT = "http://testserver/auth/oidc/callback"
DISCOVERY = {"issuer": ISSUER, "authorization_endpoint": f"{ISSUER}/authorize", "token_endpoint": f"{ISSUER}/token"}


def jwt(claims: dict, header: dict | None = None) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{enc(header or {'alg': 'RS256', 'typ': 'JWT'})}.{enc(claims)}.c2lnbmF0dXJl"


class FakeProvider:
    def __init__(self, sub: str = "u-123", username: str = "aon0829"):
        self.sub, self.username = sub, username
        self.id_claims: dict = {}            # changes to the ID token's claims (None removes one)
        self.send_id_token = True
        self.nonce = ""
        self.token_calls: list[dict] = []
        self.discovery_calls = 0

    def get_json(self, url):
        assert url == ISSUER + "/.well-known/openid-configuration"
        self.discovery_calls += 1
        return 200, dict(DISCOVERY)

    def post_form(self, url, form):
        assert url == DISCOVERY["token_endpoint"]
        self.token_calls.append(dict(form))
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": CLIENT_ID, "sub": self.sub, "nonce": self.nonce, "iat": now, "exp": now + 300,
                  "preferred_username": self.username}
        for k, v in self.id_claims.items():
            if v is None:
                claims.pop(k, None)
            else:
                claims[k] = v
        body = {"access_token": "at-123", "token_type": "Bearer"}
        if self.send_id_token:
            body["id_token"] = jwt(claims)
        return 200, body


def sso_env() -> dict:
    return {"OIDC_ISSUER": ISSUER + "/", "OIDC_CLIENT_ID": CLIENT_ID, "OIDC_REDIRECT_URL": REDIRECT}


def begin(client, provider: FakeProvider, path: str = "/auth/oidc/start") -> dict:
    """Start a sign-in (or link) with the client; the provider learns the nonce. Returns the callback query."""
    r = client.get(path, follow_redirects=False)
    assert r.status_code == 302, (r.status_code, r.text)
    q = {k: v[0] for k, v in parse_qs(urlparse(r.headers["location"]).query).items()}
    assert q["redirect_uri"] == REDIRECT and q["code_challenge_method"] == "S256"
    provider.nonce = q["nonce"]
    return {"state": q["state"], "code": "auth-code-1"}
