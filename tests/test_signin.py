"""Sign-in flows (AoN Sign-In Spec 2.0.1) through the real app.

Covers: upgrade from a 1.2.8-shaped database (data kept, first account added without a
password), the setup code (log only, local only, single use, S-SETUP-9 keeps the code on a
refused password, renewal after 5 wrong tries), sign-in and its rate limit, cookies and
stored session hashes, cross-site writes, password change, sign-out, reset-password noticed by
the running server, re-hashing an older hash, the old admin token being ignored, trusted
proxies, and uvicorn running without proxy headers.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_signin_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"
os.environ["AUTH_USERNAME"] = "aon0829"
os.environ["TRUSTED_PROXIES"] = ""
os.environ["SHOPPINGHUB_ADMIN_TOKEN"] = "old-shared-token"  # must be ignored now

import bcrypt  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select, text  # noqa: E402

from shoppinghub.db.session import get_engine, init_db, session_scope  # noqa: E402

FAILS: list[str] = []
CODES: list[str] = []
PASSWORD = "correct horse battery"
NEW_PASSWORD = "an even longer passphrase"


def check(label, got, want=True):
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def seed_old_install() -> None:
    """A 1.2.8 database: catalog data and a watch, no users or auth_sessions tables."""
    from shoppinghub.db.models import CanonicalProduct, Offer, Site, Watch

    init_db()
    with session_scope() as s:
        site = Site(key="stest", name="Sign Test", base_url="https://example.test", needs_agent=False)
        s.add(site)
        s.flush()
        p = CanonicalProduct(slug="kept-widget", title_en="Kept Widget", best_price_usd=9.0)
        s.add(p)
        s.flush()
        s.add(Offer(site_id=site.id, canonical_id=p.id, site_product_id="k1",
                    url="https://example.test/k1", title_raw="Kept Widget", price_usd=9.0,
                    is_active=True, in_stock=True))
        s.add(Watch(canonical_id=p.id, target_usd=5.0, label="kept watch"))
    with get_engine().begin() as conn:
        conn.exec_driver_sql("DROP TABLE auth_sessions")
        conn.exec_driver_sql("DROP TABLE users")


def client(peer=("127.0.0.1", 50000), **headers) -> TestClient:
    h = {"Origin": "http://testserver", **headers}   # a plain-HTTP LAN browser: no Sec-Fetch-Site (S-CSRF-6)
    return TestClient(app, client=peer, headers=h, raise_server_exceptions=False)


def setup_form(code, pw=PASSWORD, confirm=None):
    return {"code": code, "password": pw, "confirm": pw if confirm is None else confirm}


def user_row():
    from shoppinghub.db.models import User

    with session_scope() as s:
        u = s.scalar(select(User).where(User.username == "aon0829"))
        return SimpleNamespace(id=u.id, password_hash=u.password_hash)


def session_hashes() -> list[str]:
    with get_engine().connect() as conn:
        return [r[0] for r in conn.execute(text("SELECT token_hash FROM auth_sessions"))]


seed_old_install()

from shoppinghub import cli  # noqa: E402
from shoppinghub.aon_signin import Proxies  # noqa: E402
from shoppinghub.api import security  # noqa: E402
from shoppinghub.api.main import app  # noqa: E402

security.auth._hook = CODES.append  # S-SETUP-8: tests read the code from the announce callback


def run() -> int:
    print("\nupgrade from 1.2.8")
    with client() as c:  # lifespan: init_db + first setup code
        from shoppinghub.db.models import CanonicalProduct, Watch

        with session_scope() as s:
            check("product kept", s.scalar(select(CanonicalProduct.slug)), "kept-widget")
            check("watch kept", s.scalar(select(Watch.label)), "kept watch")
        check("first account aon0829 made without a password", user_row().password_hash, "")
        check("a setup code was announced at start", len(CODES), 1)
        code = CODES[-1]
        check("code looks like XXXX-XXXX-XXXX-XXXX",
              bool(re.fullmatch(r"[0-9A-Z]{4}(-[0-9A-Z]{4}){3}", code)))

        print("\nnot signed in")
        r = c.get("/", follow_redirects=False)
        check("home redirects to sign-in", (r.status_code, r.headers.get("location")),
              (303, "/login?next=%2F"))
        r = c.get("/login", follow_redirects=False)
        check("sign-in page sends to setup while unclaimed", r.headers.get("location"), "/setup")
        check("JSON API is 401", c.get("/api/stats").status_code, 401)
        check("CSV export is 401", c.get("/export/products.csv").status_code, 401)
        check("media is 401 or redirect", c.get("/media/x.jpg", follow_redirects=False).status_code in (303, 401))
        check("health check open", c.get("/healthz").status_code, 200)
        check("stylesheet open", c.get("/static/app.css").status_code, 200)
        check("old admin token does not open admin",
              c.get("/admin", auth=("admin", "old-shared-token"), follow_redirects=False).status_code, 303)

        print("\nsetup page")
        r = c.get("/setup")
        check("setup page from the LAN", r.status_code, 200)
        check("setup page names the account", "aon0829" in r.text)
        check("setup page never shows the code", code not in r.text and code.replace("-", "") not in r.text)
        remote = client(peer=("203.0.113.9", 40000))
        check("setup refused from the internet", remote.get("/setup").status_code, 403)
        check("setup POST refused from the internet",
              remote.post("/setup", data=setup_form(code)).status_code, 403)
        tunnel = client(**{"Cf-Connecting-IP": "198.51.100.4", "X-Forwarded-For": "198.51.100.4"})
        r = tunnel.post("/setup", data=setup_form(code))
        check("cloudflared on 127.0.0.1 with forwarding headers is not local", r.status_code, 403)
        bridge = client(peer=("172.17.0.1", 40000), **{"X-Forwarded-For": "198.51.100.4"})
        check("Docker bridge peer with forwarding headers is not local",
              bridge.get("/setup").status_code, 403)

        print("\ncross-site and header-less writes")
        bare = TestClient(app, client=("127.0.0.1", 50001), raise_server_exceptions=False)
        check("form with no Origin and no Sec-Fetch-Site refused (S-CSRF-2)",
              bare.post("/setup", data=setup_form(code)).status_code, 403)
        evil = client(**{"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"})
        check("cross-site setup refused (S-CSRF-4)", evil.post("/setup", data=setup_form(code)).status_code, 403)
        check("same-site sibling refused (S-CSRF-4)",
              client(**{"Sec-Fetch-Site": "same-site"}).post("/setup", data=setup_form(code)).status_code, 403)

        print("\nS-SETUP-9: a refused password keeps the code")
        r = c.post("/setup", data=setup_form(code, pw="short"), follow_redirects=False)
        check("too-short password refused", r.status_code, 400)
        r = c.post("/setup", data=setup_form(code, confirm="something else entirely"), follow_redirects=False)
        check("mismatched repeat refused", r.status_code, 400)
        check("still unclaimed", user_row().password_hash, "")
        check("no new code after refused passwords", len(CODES), 1)

        print("\nwrong codes")
        for i in range(5):
            r = c.post("/setup", data=setup_form("0000-0000-0000-0000"), follow_redirects=False)
        check("wrong code is 400", r.status_code, 400)
        check("5 wrong codes renew and announce the code (S-SETUP-5)", len(CODES), 2)
        r = c.post("/setup", data=setup_form(code), follow_redirects=False)
        check("old code no longer works", r.status_code, 400)
        code = CODES[-1]

        print("\nfirst login")
        r = c.post("/setup", data=setup_form(code.lower().replace("-", " ")), follow_redirects=False)
        check("claim with the code (normalized) signs in", (r.status_code, r.headers.get("location")), (303, "/"))
        cookie = r.headers.get("set-cookie", "")
        check("cookie is HttpOnly", "httponly" in cookie.lower())
        check("cookie is SameSite=Lax", "samesite=lax" in cookie.lower())
        check("cookie Path=/", "path=/" in cookie.lower())
        check("no Secure over plain HTTP", "secure" in cookie.lower(), False)
        token = c.cookies.get(security.COOKIE)
        check("session stored as SHA-256 only",
              session_hashes(), [hashlib.sha256(token.encode()).hexdigest()])
        check("password stored as argon2id (S-PASS-1)",
              user_row().password_hash.startswith("$argon2id$v=19$m=19456,t=2,p=1$"))
        check("home works signed in", c.get("/").status_code, 200)
        check("API works signed in", c.get("/api/stats").status_code, 200)
        check("setup closed after claim", c.get("/setup", follow_redirects=False).headers.get("location"), "/login")
        check("code cannot claim twice",
              c.post("/setup", data=setup_form(code), follow_redirects=False).headers.get("location"), "/login")

        print("\nsigned-in writes")
        r = c.post("/watches", data={"slug": "kept-widget", "target": "4", "label": "same origin"},
                   headers={"Origin": "http://testserver"}, follow_redirects=False)
        check("same-origin form post passes", r.status_code, 303)
        r = c.post("/watches", data={"slug": "kept-widget", "target": "3", "label": "origin null"},
                   headers={"Origin": "null", "Sec-Fetch-Site": "same-origin"}, follow_redirects=False)
        check("Origin: null with Sec-Fetch-Site same-origin passes (S-CSRF-6)", r.status_code, 303)
        r = c.post("/watches", data={"slug": "kept-widget", "target": "3", "label": "origin null"},
                   headers={"Origin": "null"}, follow_redirects=False)
        check("Origin: null alone refused", r.status_code, 403)
        check("this client sends no Sec-Fetch-Site", "sec-fetch-site" in {k.lower() for k in c.headers}, False)
        for path in ("/", "/login", "/account"):
            check(f"Referrer-Policy same-origin on {path} (S-CSRF-6)",
                  c.get(path, follow_redirects=False).headers.get("referrer-policy"), "same-origin")
        r = c.post("/watches", data={"slug": "kept-widget", "target": "4"},
                   headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
                   follow_redirects=False)
        check("cross-site post with the cookie refused", r.status_code, 403)
        r = c.post("/admin/merge", data={}, headers={"Origin": "https://evil.example"}, follow_redirects=False)
        check("foreign Origin refused (S-CSRF-1)", r.status_code, 403)

    print("\nsign-in")
    a = client()
    check("sign-in page shows", a.get("/login").status_code, 200)
    r = a.post("/login", data={"username": "aon0829", "password": "wrong password!", "next": "/"})
    check("wrong password is 401", r.status_code, 401)
    msg_known = "Wrong username or password." in r.text
    r = a.post("/login", data={"username": "nobody", "password": "wrong password!", "next": "/"})
    check("unknown user gets the same answer (S-RATE-3)", (r.status_code, msg_known), (401, True))
    r = a.post("/login", data={"username": "AON0829", "password": PASSWORD, "next": "/watches"},
               follow_redirects=False)
    check("sign-in redirects to next", (r.status_code, r.headers.get("location")), (303, "/watches"))
    token_a = a.cookies.get(security.COOKIE)
    check("new token at sign-in (S-SESS-5)", token_a != token)
    r = a.post("/login", data={"username": "aon0829", "password": PASSWORD, "next": "https://evil.example/"},
               follow_redirects=False)
    check("off-site next is ignored", r.headers.get("location"), "/")
    r = a.post("/login", data={"username": "aon0829", "password": PASSWORD, "next": "//evil.example/"},
               follow_redirects=False)
    check("protocol-relative next is ignored", r.headers.get("location"), "/")
    token_a = a.cookies.get(security.COOKIE)

    b = client(peer=("192.168.1.77", 40000))
    for _ in range(10):
        b.post("/login", data={"username": "aon0829", "password": "not it at all", "next": "/"})
    r = b.post("/login", data={"username": "aon0829", "password": PASSWORD, "next": "/"})
    check("10 failures block that client + user (S-RATE-1)", r.status_code, 429)
    other = client(peer=("192.168.1.78", 40000))
    r = other.post("/login", data={"username": "aon0829", "password": PASSWORD, "next": "/"},
                   follow_redirects=False)
    check("another client is not blocked", r.status_code, 303)

    print("\npassword change ends other sessions (S-SESS-4)")
    r = a.post("/account/password", data={"current": "nope nope nope", "password": NEW_PASSWORD,
                                          "confirm": NEW_PASSWORD})
    check("wrong current password refused", r.status_code, 400)
    r = a.post("/account/password", data={"current": PASSWORD, "password": NEW_PASSWORD,
                                          "confirm": NEW_PASSWORD}, follow_redirects=False)
    check("password changed", r.status_code, 303)
    check("this session kept", a.get("/account").status_code, 200)
    check("other session ended", other.get("/", follow_redirects=False).status_code, 303)

    print("\nsign-out")
    r = a.post("/logout", follow_redirects=False)
    check("sign-out redirects to sign-in", r.headers.get("location"), "/login")
    check("session gone", hashlib.sha256(token_a.encode()).hexdigest() in session_hashes(), False)
    check("signed out", a.get("/", follow_redirects=False).status_code, 303)

    print("\nolder hash re-hashed at sign-in (S-PASS-3)")
    from shoppinghub.db.models import User

    with session_scope() as s:
        s.get(User, user_row().id).password_hash = bcrypt.hashpw(NEW_PASSWORD.encode(), bcrypt.gensalt(4)).decode()
    r = a.post("/login", data={"username": "aon0829", "password": NEW_PASSWORD, "next": "/"},
               follow_redirects=False)
    check("bcrypt hash still signs in", r.status_code, 303)
    check("and is now argon2id", user_row().password_hash.startswith("$argon2id$"))

    print("\nreset-password (S-SETUP-7)")
    before = len(CODES)
    check("command exits 0", cli.main(["reset-password"]), 0)
    check("password cleared", user_row().password_hash, "")
    check("sessions ended", session_hashes(), [])
    check("signed out by the reset", a.get("/", follow_redirects=False).status_code, 303)
    a.get("/healthz")
    check("health check makes the server log a new code", len(CODES), before + 1)
    r = a.post("/setup", data=setup_form(CODES[-1]), follow_redirects=False)
    check("new code claims again", r.status_code, 303)

    print("\ntrusted proxy (TRUSTED_PROXIES)")
    saved = security._proxies
    security._proxies = Proxies.parse("10.9.9.9")[0]
    try:
        p = client(peer=("10.9.9.9", 40000), **{"X-Forwarded-For": "192.168.1.50",
                                                 "X-Forwarded-Proto": "https"})
        r = p.post("/login", data={"username": "aon0829", "password": PASSWORD, "next": "/"},
                   follow_redirects=False)
        check("sign-in through the proxy", r.status_code, 303)
        check("Secure cookie when the proxy says https (S-SESS-2)",
              "secure" in r.headers.get("set-cookie", "").lower())
        q = client(peer=("10.9.9.9", 40000), **{"X-Forwarded-For": "203.0.113.20"})
        check("internet client through the trusted proxy is not local",
              security.client_of(SimpleNamespace(client=SimpleNamespace(host="10.9.9.9"),
                                                 headers=q.headers))[1], False)
    finally:
        security._proxies = saved

    print("\nuvicorn runs without proxy headers")
    import uvicorn

    seen = {}
    real = uvicorn.run
    uvicorn.run = lambda *a, **kw: seen.update(kw)
    try:
        cli.cmd_serve(SimpleNamespace(with_scheduler=False, reload=False, host="127.0.0.1", port=1))
    finally:
        uvicorn.run = real
    check("proxy_headers=False", seen.get("proxy_headers"), False)

    print("\n" + "=" * 62)
    if FAILS:
        print(f"{len(FAILS)} FAILURES")
        for f in FAILS:
            print("  - " + f)
        return 1
    print("sign-in OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
