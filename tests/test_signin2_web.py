"""The second step and single sign-on through Shopping Hub's pages (AoN Sign-In 2.1.0, aon_signin/one_account.py).

Every client posts like a browser on a plain-HTTP LAN address: a real Origin, no Sec-Fetch-Site.
CI runs each tests/test_*.py as a script; this file hands itself to pytest (see the end).
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# pytest imports this file a second time when it runs as a script: keep one folder.
_TMP = Path(os.environ.get("SHOPPINGHUB_SIGNIN2_TMP") or tempfile.mkdtemp(prefix="shoppinghub_signin2_"))
os.environ["SHOPPINGHUB_SIGNIN2_TMP"] = str(_TMP)
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"
os.environ["AUTH_USERNAME"] = "aon0829"
os.environ["TRUSTED_PROXIES"] = ""
for _k in [k for k in os.environ if k.startswith("OIDC_")]:
    del os.environ[_k]

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, delete, select  # noqa: E402

import oidc_fake  # noqa: E402
from shoppinghub.aon_signin import Limiter, hash_password, totp_code  # noqa: E402
from shoppinghub.api import security as sec  # noqa: E402
from shoppinghub.api.main import app  # noqa: E402
from shoppinghub.auth import _UserStore, ensure_first_account, key_file, reset_password  # noqa: E402
from shoppinghub.db.models import AuthSession, User  # noqa: E402
from shoppinghub.db.session import _ensure_columns, init_db, session_scope  # noqa: E402
from shoppinghub.aon_signin.sso import SSOSettings  # noqa: E402

PASSWORD = "correct horse battery staple"
WRONG_CODE = "12345a"
COOKIE, STEP_COOKIE, OIDC_COOKIE = sec.COOKIE, sec.STEP_COOKIE, sec.OIDC_COOKIE
auth = sec.auth


@pytest.fixture(autouse=True)
def fresh():
    """Every test starts with a claimed account, no second step, no sessions, a new limiter, SSO off."""
    init_db()
    with session_scope() as s:
        u = ensure_first_account(s)
        u.password_hash = hash_password(PASSWORD)
        u.security = None
        s.execute(delete(AuthSession))
    auth.limiter = Limiter()
    auth.configure_sso()
    yield


def browser(port: int = 50000) -> TestClient:
    return TestClient(app, client=("192.168.1.21", port), headers={"Origin": "http://testserver"},
                      follow_redirects=False)


def login(c: TestClient, password: str = PASSWORD):
    return c.post("/login", data={"username": "aon0829", "password": password, "next": "/"})


@pytest.fixture
def logged_in():
    c = browser()
    assert login(c).status_code == 303
    return c


def sign_out(c: TestClient) -> None:
    c.post("/logout")


def code_step(c: TestClient, code: str):
    return c.post("/login/code", data={"code": code, "next": "/"})


def stored_security():
    with session_scope() as s:
        return s.scalar(select(User.security).where(User.username == "aon0829"))


def enrol(c: TestClient) -> tuple[str, list[str]]:
    r = c.post("/account/security/on", data={"password": PASSWORD})
    assert r.status_code == 200, r.text
    secret = re.search(r'<code class="break">([A-Z2-7]{32})</code>', r.text).group(1)
    assert "data:image/svg+xml" in r.text                       # QR code
    r = c.post("/account/security/confirm", data={"code": totp_code(secret, time.time() - 30)})
    codes = re.findall(r"<li><code>([0-9A-Z]{4}-[0-9A-Z]{4}-[0-9A-Z]{4}-[0-9A-Z]{4})</code></li>", r.text)
    assert len(codes) == 10, r.text
    return secret, codes


def test_security_page_posts_like_a_lan_browser(logged_in):
    """The form pages keep the real Origin (S-CSRF-6) and their posts pass without Sec-Fetch-Site."""
    for path in ("/account/security", "/account", "/"):
        r = logged_in.get(path)
        assert r.status_code == 200 and r.headers["referrer-policy"] == "same-origin", path
    assert "sec-fetch-site" not in {k.lower() for k in logged_in.headers}
    secret, _ = enrol(logged_in)
    assert secret


def test_cross_site_security_post_is_refused(logged_in):
    r = logged_in.post("/account/security/on", data={"password": PASSWORD}, headers={"Origin": "http://evil.test"})
    assert r.status_code == 403
    assert stored_security() is None


def test_security_page_needs_sign_in():
    c = browser()
    assert c.get("/account/security").headers["location"].startswith("/login")
    assert c.post("/account/security/on", data={"password": PASSWORD}).status_code == 401


def test_sign_in_with_the_second_step(logged_in):
    secret, codes = enrol(logged_in)
    sign_out(logged_in)
    r = login(logged_in)
    assert r.status_code == 303 and r.headers["location"].startswith("/login/code")
    assert COOKIE not in r.cookies                              # no session before the code (S-2FA-5)
    cookie = r.headers["set-cookie"]
    assert STEP_COOKIE in cookie and "httponly" in cookie.lower() and "Max-Age=300" in cookie
    assert logged_in.get("/").status_code == 303                # still signed out
    assert logged_in.get("/login/code").status_code == 200
    assert code_step(logged_in, WRONG_CODE).status_code == 401
    code = totp_code(secret)
    r = code_step(logged_in, code)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert logged_in.get("/").status_code == 200
    # the same code does not open a second sign-in (S-2FA-1)
    sign_out(logged_in)
    login(logged_in)
    assert code_step(logged_in, code).status_code == 401        # the same code string, even in a later step
    r = code_step(logged_in, codes[0])                          # a backup code works once
    assert r.status_code == 303
    assert auth.security.backup_left() == 9


def test_code_post_from_another_site_is_refused(logged_in):
    secret, _ = enrol(logged_in)
    sign_out(logged_in)
    login(logged_in)
    r = logged_in.post("/login/code", data={"code": totp_code(secret)}, headers={"Origin": "http://evil.test"})
    assert r.status_code == 403 and COOKIE not in r.cookies


def test_cancel_the_second_step(logged_in):
    enrol(logged_in)
    sign_out(logged_in)
    login(logged_in)
    r = logged_in.post("/login/code", data={"cancel": "1"})
    assert r.headers["location"] == "/login"
    assert logged_in.get("/login/code").headers["location"] == "/login"


def test_wrong_password_with_second_step_shows_no_code_page(logged_in):
    enrol(logged_in)
    sign_out(logged_in)
    r = login(logged_in, password="wrong password here")
    assert r.status_code == 401 and STEP_COOKIE not in r.headers.get("set-cookie", "")
    assert "Wrong username or password" in r.text


def test_code_page_without_a_pending_step(logged_in):
    sign_out(logged_in)
    assert logged_in.get("/login/code").headers["location"] == "/login"


def test_limiter_counts_password_and_codes(logged_in):
    """Two rounds of a right password plus four wrong codes block the next password (S-2FA-5)."""
    enrol(logged_in)
    sign_out(logged_in)
    for _ in range(2):
        assert login(logged_in).status_code == 303
        for _ in range(4):
            code_step(logged_in, WRONG_CODE)
    assert login(logged_in).status_code == 429


def test_turn_off_and_new_backup_codes_need_password_and_code(logged_in):
    secret, codes = enrol(logged_in)
    r = logged_in.post("/account/security/backup", data={"password": PASSWORD, "code": WRONG_CODE})
    assert r.status_code == 400
    r = logged_in.post("/account/security/backup", data={"password": PASSWORD, "code": codes[1]})
    new = re.findall(r"<li><code>([0-9A-Z-]{19})</code></li>", r.text)
    assert len(new) == 10 and auth.security.backup_left() == 10
    r = logged_in.post("/account/security/off", data={"password": "not the password", "code": new[0]})
    assert r.status_code == 400 and auth.security.is_on()
    r = logged_in.post("/account/security/off", data={"password": PASSWORD, "code": new[0]})
    assert r.status_code == 303 and not auth.security.is_on()
    sign_out(logged_in)
    assert login(logged_in).headers["location"] == "/"          # one step again


def test_turn_off_while_sso_is_linked_shows_the_message(logged_in):
    """2.1: turn_off() raises SecondStepError while the link exists; the page shows it (S-2FA-3), no 500."""
    secret, codes = enrol(logged_in)
    auth.security.bind("https://idp.example|u-1")
    r = logged_in.post("/account/security/off", data={"password": PASSWORD, "code": codes[0]})
    assert r.status_code == 400 and "Remove the single sign-on link first." in r.text
    assert auth.security.is_on() and auth.security.oidc_key()
    auth.security.unbind()
    r = logged_in.post("/account/security/off", data={"password": PASSWORD, "code": codes[1]})
    assert r.status_code == 303 and not auth.security.is_on()


def test_too_many_waiting_second_steps_show_a_message(logged_in, monkeypatch):
    """2.1: begin_step can answer BUSY (no token). The page says so; it sets no step cookie and no session."""
    enrol(logged_in)
    sign_out(logged_in)
    from shoppinghub.aon_signin import PendingFullError
    monkeypatch.setattr(auth.two.steps, "begin", lambda account: (_ for _ in ()).throw(PendingFullError()))
    r = login(logged_in)
    assert r.status_code == 503 and "Too many sign-ins are waiting" in r.text
    assert STEP_COOKIE not in r.headers.get("set-cookie", "") and COOKIE not in r.cookies


def test_no_backup_codes_left_sends_to_the_security_page(logged_in):
    secret, codes = enrol(logged_in)
    for c in codes:
        assert auth.security.check(c) == "backup code"
    sign_out(logged_in)
    login(logged_in)
    r = code_step(logged_in, totp_code(secret))
    assert r.headers["location"].startswith("/account/security")


def test_secret_is_sealed_and_key_file_is_beside_the_database(logged_in):
    secret, _ = enrol(logged_in)
    stored = stored_security()
    assert stored and secret not in stored
    kf = key_file()
    assert kf == _TMP / "signin.key" and kf.stat().st_size == 32


def test_reset_password_removes_the_second_step_and_sessions(logged_in):
    enrol(logged_in)
    auth.security.bind("https://idp.example|u-1")
    reset_password()
    assert stored_security() is None
    with session_scope() as s:
        assert s.scalar(select(AuthSession.token_hash)) is None
    assert not auth.security.is_on() and auth.security.oidc_key() == ""


def test_store_swap_is_compare_and_swap():
    """Only one of many writers that saw the same old value wins (S-2FA-1)."""
    store = _UserStore("aon0829")
    wins: list[bool] = []
    gate = threading.Barrier(20)

    def go(i: int) -> None:
        gate.wait()
        wins.append(store.swap(None, f'{{"n": {i}}}'))

    threads = [threading.Thread(target=go, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert wins.count(True) == 1 and store.load() is not None


def test_old_database_gets_the_new_columns(tmp_path):
    """A 1.3.7 database (no users.security, no auth_sessions.method) gets both columns at start."""
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(128), password_hash VARCHAR(255),
                            role VARCHAR(16), active BOOLEAN, created_at DATETIME);
        CREATE TABLE auth_sessions (token_hash VARCHAR(64) PRIMARY KEY, user_id INTEGER,
                                    created_at DATETIME, expires_at DATETIME);
    """)
    con.commit()
    con.close()
    _ensure_columns(create_engine(f"sqlite:///{path.as_posix()}"))
    con = sqlite3.connect(path)
    assert "security" in {r[1] for r in con.execute("PRAGMA table_info(users)")}
    assert "method" in {r[1] for r in con.execute("PRAGMA table_info(auth_sessions)")}
    con.close()


# ---- single sign-on ---------------------------------------------------------------------------------

def test_sso_routes_answer_404_while_off(logged_in):
    for path in ("/auth/oidc/start", "/auth/oidc/callback", "/auth/oidc/link"):
        assert logged_in.get(path).status_code == 404
    assert logged_in.post("/account/security/link", data={"password": PASSWORD, "code": "1"}).status_code == 404
    sign_out(logged_in)
    assert "single sign-on" not in logged_in.get("/login").text


@pytest.fixture
def provider():
    p = oidc_fake.FakeProvider()
    auth.configure_sso(SSOSettings.from_env(oidc_fake.sso_env()), p)
    return p


def callback(c, query, **extra):
    return c.get("/auth/oidc/callback", params={**query, **extra})


def test_sso_hand_bind_then_sign_in(provider):
    c = browser()
    assert "/auth/oidc/start" in c.get("/login").text
    q = oidc_fake.begin(c, provider)
    r = callback(c, q)                                           # not linked: refused, no session
    assert r.headers["location"].startswith("/login") and COOKIE not in r.cookies
    assert login(c).status_code == 303
    # the link needs the second step on, the password and a current authenticator code
    r = c.post("/account/security/link", data={"password": PASSWORD, "code": "000000"})
    assert r.status_code == 400 and "second step on first" in r.text
    secret, codes = enrol(c)
    r = c.post("/account/security/link", data={"password": PASSWORD, "code": codes[0]})
    assert r.status_code == 400                                  # a backup code is not enough
    assert c.get("/auth/oidc/link").headers["location"].startswith("/account/security")  # no grant yet
    r = c.post("/account/security/link", data={"password": PASSWORD, "code": totp_code(secret)})
    assert r.status_code == 200 and 'href="/auth/oidc/link"' in r.text
    q = oidc_fake.begin(c, provider, "/auth/oidc/link")
    r = callback(c, q)
    assert r.headers["location"].startswith("/account/security")
    assert auth.security.oidc_key() == f"{oidc_fake.ISSUER}|u-123"
    # SSO sign-in now: the app's own second step still follows (OIDC_PROVIDER_2FA off)
    sign_out(c)
    q = oidc_fake.begin(c, provider)
    r = callback(c, q)
    assert r.headers["location"].startswith("/login/code") and COOKIE not in r.cookies
    r = code_step(c, totp_code(secret, time.time() + 30))
    assert r.status_code == 303 and c.get("/").status_code == 200
    # an SSO-made session cannot link or re-link
    r = c.post("/account/security/link", data={"password": PASSWORD, "code": totp_code(secret)})
    assert r.status_code == 403


def test_sso_with_provider_2fa_skips_the_app_step(provider):
    auth.configure_sso(SSOSettings.from_env({**oidc_fake.sso_env(), "OIDC_PROVIDER_2FA": "true"}), provider)
    c = browser()
    assert login(c).status_code == 303
    enrol(c)                                                     # 2.1: a link needs the second step on
    sign_out(c)
    assert auth.security.bind(f"{oidc_fake.ISSUER}|u-123")
    q = oidc_fake.begin(c, provider)
    r = callback(c, q)
    assert r.headers["location"] == "/" and COOKIE in r.cookies


def test_sso_callback_without_binding_cookie_is_refused(provider):
    auth.security.bind(f"{oidc_fake.ISSUER}|u-123")
    c = browser()
    q = oidc_fake.begin(c, provider)
    c.cookies.delete(OIDC_COOKIE)
    r = callback(c, q)
    assert r.headers["location"].startswith("/login") and COOKIE not in r.cookies


def test_link_from_another_session_is_refused(provider):
    """The link callback binds only for the same password session that started it (S-OIDC-8)."""
    c = browser()
    login(c)
    secret, _ = enrol(c)
    c.post("/account/security/link", data={"password": PASSWORD, "code": totp_code(secret)})
    q = oidc_fake.begin(c, provider, "/auth/oidc/link")
    binding = c.cookies.get(OIDC_COOKIE)
    other = browser(50001)
    other.cookies.set(OIDC_COOKIE, binding)
    r = other.get("/auth/oidc/callback", params=q)
    assert r.headers["location"].startswith("/login")
    assert auth.security.oidc_key() == ""


if __name__ == "__main__":
    sys.exit(pytest.main(["-q", "-p", "no:cacheprovider", __file__]))
