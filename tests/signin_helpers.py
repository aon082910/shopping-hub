"""Shared sign-in helpers for the TestClient suites (not a suite itself: no test_ prefix).

Every page now needs a signed-in session (AoN Sign-In Spec 1.0.2). These helpers make a
TestClient that looks like a browser on the LAN:

* peer 127.0.0.1 -- TestClient's default peer "testclient" is not an IP, so never local;
* ``Sec-Fetch-Site: same-origin`` -- browsers send it on every request, and without it a
  form post with no Origin is refused (S-CSRF-2);
* a session cookie for the first account, made the same way /login makes one.
"""

from __future__ import annotations

import secrets

from fastapi.testclient import TestClient

TEST_PEER = ("127.0.0.1", 50000)
BROWSER_HEADERS = {"Sec-Fetch-Site": "same-origin"}


def ensure_password() -> int:
    """Give the first account a password if it has none; return its id."""
    from sourcehub.aon_signin import hash_password
    from sourcehub.auth import ensure_first_account
    from sourcehub.db.session import init_db, session_scope

    init_db()
    with session_scope() as s:
        u = ensure_first_account(s)
        if not u.password_hash:
            u.password_hash = hash_password(secrets.token_urlsafe(16))
        return u.id


def sign_in(client: TestClient) -> TestClient:
    """Attach a fresh session cookie for the first account to client."""
    from sourcehub.api.security import COOKIE, auth

    client.cookies.set(COOKIE, auth.start_session(ensure_password()))
    return client


def browser(app, **kw) -> TestClient:
    """A TestClient on 127.0.0.1 that sends Sec-Fetch-Site: same-origin, not signed in."""
    headers = {**BROWSER_HEADERS, **kw.pop("headers", {})}
    return TestClient(app, client=kw.pop("client", TEST_PEER), headers=headers, **kw)


def signed_in(app, **kw) -> TestClient:
    """browser(app) plus a session cookie."""
    return sign_in(browser(app, **kw))
