"""Shared sign-in helpers for the TestClient suites (not a suite itself: no test_ prefix).

Every page now needs a signed-in session (AoN Sign-In Spec 2.0.1). These helpers make a
TestClient that looks like a browser on a plain-HTTP LAN address:

* peer 127.0.0.1 -- TestClient's default peer "testclient" is not an IP, so never local;
* ``Origin: http://testserver`` and no ``Sec-Fetch-Site`` -- a browser sends Sec-Fetch-Site only to
  secure origins (HTTPS or localhost), so on ``http://aon-server.local`` the real Origin is all
  the app gets (S-CSRF-6); without either header a form post is refused (S-CSRF-2);
* a session cookie for the first account, made the same way /login makes one.
"""

from __future__ import annotations

import secrets

from fastapi.testclient import TestClient

TEST_PEER = ("127.0.0.1", 50000)
BROWSER_HEADERS = {"Origin": "http://testserver"}


def ensure_password() -> int:
    """Give the first account a password if it has none; return its id."""
    from shoppinghub.aon_signin import hash_password
    from shoppinghub.auth import ensure_first_account
    from shoppinghub.db.session import init_db, session_scope

    init_db()
    with session_scope() as s:
        u = ensure_first_account(s)
        if not u.password_hash:
            u.password_hash = hash_password(secrets.token_urlsafe(16))
        return u.id


def sign_in(client: TestClient) -> TestClient:
    """Attach a fresh session cookie for the first account to client."""
    from shoppinghub.api.security import COOKIE, auth

    client.cookies.set(COOKIE, auth.start_session(ensure_password()))
    return client


def browser(app, **kw) -> TestClient:
    """A TestClient on 127.0.0.1 that sends the app's own Origin (no Sec-Fetch-Site), not signed in."""
    headers = {**BROWSER_HEADERS, **kw.pop("headers", {})}
    return TestClient(app, client=kw.pop("client", TEST_PEER), headers=headers, **kw)


def signed_in(app, **kw) -> TestClient:
    """browser(app) plus a session cookie."""
    return sign_in(browser(app, **kw))
