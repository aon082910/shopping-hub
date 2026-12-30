"""Unit tests, mirroring go/signin/signin_test.go."""

from __future__ import annotations

import threading

import bcrypt
import pytest

from . import (
    CROCKFORD,
    MAX_SETUP_TRIES,
    Limiter,
    Proxies,
    SetupBusyError,
    SetupCode,
    hash_password,
    hash_token,
    limit_key,
    new_token,
    peer_ip,
    session_cookie,
    session_cookie_header,
    verify,
    verify_dummy,
)

BCRYPT_VECTOR = "$2b$12$2q/cEjUjhBtcID8SW2ZrSuQ3DoLOEoqjlWxlTHYCRiQftTg34S0Qm"
PW = "correct horse battery staple"


def test_hash_round_trip():
    h = hash_password("a long enough password")
    assert h.startswith("$argon2id$v=19$m=19456,t=2,p=1$")
    assert "=" not in "".join(h.split("$")[4:])  # raw base64, like Go and Authelia
    assert verify("a long enough password", h) == (True, False)
    assert verify("a long enough passwore", h)[0] is False
    assert hash_password("a long enough password") != h  # random salt
    verify_dummy("x")  # must not raise


def test_weak_argon_needs_rehash():
    from argon2.low_level import Type, hash_secret_raw
    import base64

    salt = b"0123456789abcdef"
    key = hash_secret_raw(PW.encode(), salt, 1, 8192, 1, 32, Type.ID, 19)
    b = lambda x: base64.b64encode(x).decode().rstrip("=")
    assert verify(PW, f"$argon2id$v=19$m=8192,t=1,p=1${b(salt)}${b(key)}") == (True, True)
    assert verify("wrong", f"$argon2id$v=19$m=8192,t=1,p=1${b(salt)}${b(key)}") == (False, False)


def test_bcrypt_prefixes_and_long_passwords():
    for prefix in ("$2a$", "$2b$", "$2y$"):
        assert verify(PW, prefix + BCRYPT_VECTOR[4:]) == (True, True), prefix
    # Like Go's bcrypt compare: only the first 72 bytes count; longer input must not raise.
    long_pw = "x" * 72
    h = bcrypt.hashpw(long_pw.encode(), bcrypt.gensalt(4)).decode()
    assert verify(long_pw + "tail", h)[0] is True


def test_verify_never_raises_on_broken_hashes():
    for bad in ("$argon2id$v=19$m=x,t=2,p=1$a$b", "$argon2id$v=19$m=19456,t=2,p=1$!!$!!",
                "$argon2id$v=18$m=19456,t=2,p=1$YQ$YQ", "$scrypt$ln=99,r=8,p=1$YQ$YQ",
                "$scrypt$ln=16,r=8,p=1$YQ", "$pbkdf2-sha256$0$YQ$YQ", "$pbkdf2-sha256$abc$YQ$YQ",
                "$pbkdf2-md5$1000$YQ$YQ", "$2b$12$short", "$argon2id$", "\ud800"):
        assert verify("password", bad)[0] is False, bad  # needs_rehash only counts when ok
    assert verify("\ud800" * 2000, BCRYPT_VECTOR) == (False, False)  # too long


def test_setup_code():
    shown: list[str] = []
    s = SetupCode(shown.append)
    assert len(shown) == 1 and len(shown[0]) == 19 and shown[0].count("-") == 3
    assert all(ch in CROCKFORD for ch in shown[0].replace("-", ""))
    for _ in range(MAX_SETUP_TRIES - 1):
        assert not s.check("0000-0000-0000-000X")
    assert len(shown) == 1, "renewed too early"
    assert s.check(shown[0].lower()), "right code (lower case) refused"
    assert not s.active and not s.check(shown[0]), "code reused"

    s2 = SetupCode(shown.append)
    first = shown[-1]
    for _ in range(MAX_SETUP_TRIES):
        s2.check("nope")
    assert len(shown) >= 3 and shown[-1] != first, "code not renewed after max tries"
    assert not s2.check(first), "old code still works after renewal"
    assert not s2.check("ÄÖÜ-ẞ€😀"), "non-ASCII input must be refused, not raise"


def test_setup_code_announce_may_use_object():
    seen = []
    holder = {}

    def announce(code):
        s = holder.get("s")
        seen.append((code, s.active if s else None))  # would deadlock if called under the lock

    s = SetupCode(announce)
    holder["s"] = s
    for _ in range(MAX_SETUP_TRIES):
        s.check("nope")
    assert len(seen) == 2 and seen[1][1] is True


def test_setup_code_threads():
    shown: list[str] = []
    s = SetupCode(shown.append)
    code = shown[0]
    results = []
    threads = [threading.Thread(target=lambda: results.append(s.check(code))) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1, "single use under concurrency"


def test_tokens():
    a, b = new_token(), new_token("hh_")
    assert len(a) == 43 and b.startswith("hh_") and a != b[3:]
    assert "=" not in a and "+" not in a and "/" not in a
    assert len(hash_token(a)) == 64 and hash_token(a) != a
    c = session_cookie("s", a, True, 3600)
    assert c == {"key": "s", "value": a, "max_age": 3600, "path": "/", "httponly": True,
                 "secure": True, "samesite": "lax"}
    d = session_cookie("s", a, False, 0)
    assert d["max_age"] == 0 and d["value"] == ""
    assert session_cookie_header("s", a, True, 60) == f"s={a}; Path=/; Max-Age=60; HttpOnly; SameSite=Lax; Secure"


def test_check_write_forms_and_scripts():
    p = Proxies()
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    assert not p.check_write("POST", "app.local", "10.0.0.9", form)
    assert p.check_write("POST", "app.local", "10.0.0.9", {**form, "Origin": "http://app.local"})
    assert not p.check_write("POST", "app.local", "10.0.0.9",
                             {**form, "Origin": "http://app.local", "Sec-Fetch-Site": "cross-site"})
    assert p.check_write("POST", "app.local", "10.0.0.9", {**form, "X-AoN-Request": "1"})
    assert p.check_write("POST", "app.local", "10.0.0.9", {"content-type": "application/json; charset=utf-8"})
    assert p.check_write("GET", "app.local", "10.0.0.9", form)
    assert p.check_write("POST", "app.local", "10.0.0.9", [(b"sec-fetch-site", b"same-origin")])
    assert not p.check_write("POST", "app.local", "10.0.0.9",
                             {"Origin": "https://evil.example", "Content-Type": "application/json"})


def test_setup_use_busy_and_errors():
    shown: list[str] = []
    s = SetupCode(shown.append)
    code = shown[0]
    inside, release = threading.Event(), threading.Event()
    errors = []

    def slow_fn():
        inside.set()
        release.wait(5)
        raise ValueError("save failed")

    def first():
        try:
            s.use(code, slow_fn)
        except ValueError as e:
            errors.append(e)

    t = threading.Thread(target=first)
    t.start()
    assert inside.wait(5)
    assert s.active, "reserved code reported as not active"
    with pytest.raises(SetupBusyError):
        s.use(code, lambda: None)
    assert not s.check(code), "check accepted a reserved code"
    s.renew()
    assert len(shown) == 1, "renew() replaced a reserved code"
    release.set()
    t.join()
    assert len(errors) == 1, "fn error lost"
    assert s.use(code, lambda: s.active), "fn may read the object; code kept after fn error"
    assert not s.active and len(shown) == 1, "busy or failed claims counted as wrong tries"


def test_setup_use_threads():
    shown: list[str] = []
    s = SetupCode(shown.append)
    code = shown[0]
    results = []

    def claim():
        try:
            results.append(s.use(code, lambda: None))
        except SetupBusyError:
            results.append("busy")

    threads = [threading.Thread(target=claim) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1, "one code claimed twice"


def test_https_and_proxy_user():
    p, _ = Proxies.parse("10.0.0.2")
    h = {"X-Forwarded-Proto": "https", "Remote-User": "aon0829"}
    assert not p.is_https("10.0.0.9:1", h) and p.proxy_user("10.0.0.9:1", h, "Remote-User") == ""
    assert p.is_https("10.0.0.2:1", h) and p.proxy_user("10.0.0.2:1", h, "remote-user") == "aon0829"
    assert p.proxy_user("10.0.0.2", h, "") == "", "proxy mode on without header setting"
    assert p.is_https("10.0.0.9", {}, tls=True)


def test_parse_proxies_and_peer_ip():
    p, bad = Proxies.parse(" 172.18.0.0/16, 10.0.0.2 ,, nope, ::ffff:10.0.0.7, 10.1.2.3/8 ")
    assert bad == ["nope"]
    assert p.trusted("172.18.4.5") and p.trusted("10.0.0.2") and p.trusted("::ffff:10.0.0.2")
    assert p.trusted("10.0.0.7") and p.trusted("10.200.0.1") and not p.trusted("192.168.1.1")
    assert not Proxies().trusted("127.0.0.1")
    assert peer_ip("[::1]:8080") == "::1" and peer_ip("::1") == "::1"
    assert peer_ip("127.0.0.1:5") == "127.0.0.1" and peer_ip("[::ffff:1.2.3.4]:5") == "1.2.3.4"


def test_asgi_raw_headers():
    p = Proxies()
    raw = [(b"cf-connecting-ip", b"203.0.113.9")]
    assert p.client("127.0.0.1", raw) == ("127.0.0.1", False)
    assert p.client("127.0.0.1", None) == ("127.0.0.1", True)


def test_limiter():
    now = [0.0]
    lim = Limiter(max_failures=3, window=60, now=lambda: now[0])
    k = limit_key("1.2.3.4", "AON0829")
    assert k == limit_key("1.2.3.4", "aon0829"), "key not case-insensitive"
    for _ in range(3):
        assert not lim.blocked(k), "blocked early"
        lim.fail(k)
    assert lim.blocked(k)
    now[0] += 61
    assert not lim.blocked(k), "window did not end"
    lim.fail(k)
    lim.success(k)
    assert not lim.blocked(k), "success did not clear"


def test_limiter_defaults():
    lim = Limiter()
    assert lim.max == 10 and lim.window == 900


@pytest.mark.parametrize("raw", [False, True], ids=["text", "asgi-bytes"])
@pytest.mark.parametrize("peer, name, lines, client, local", [
    # A proxy may add its own line under one that the client sent.
    ("10.0.0.2:1", "X-Forwarded-For", ["192.168.1.5", "203.0.113.9"], "203.0.113.9", False),
    ("10.0.0.2:1", "X-Forwarded-For", ["192.168.1.5, 203.0.113.9", "10.0.0.3"], "203.0.113.9", False),
    ("10.0.0.2:1", "X-Forwarded-For", ["203.0.113.9", "192.168.1.5"], "192.168.1.5", True),
    ("10.0.0.2:1", "X-Forwarded-For", ["192.168.1.5", "unknown"], "10.0.0.2", False),
    ("10.0.0.2:1", "Cf-Connecting-IP", ["", "203.0.113.9"], "10.0.0.2", False),
    ("127.0.0.1:1", "X-Forwarded-For", ["", "203.0.113.9"], "127.0.0.1", False),
])
def test_repeated_forwarding_headers(peer, name, lines, client, local, raw):
    p, _ = Proxies.parse("10.0.0.2, 10.0.0.3")
    pairs = [(name.lower().encode(), v.encode()) if raw else (name, v) for v in lines]
    assert p.client(peer, pairs) == (client, local)


@pytest.mark.parametrize("names", [["admin", "guest"], ["admin", "admin"], ["", "admin"], ["admin", ""]])
def test_repeated_proxy_user_header_is_refused(names):
    p, _ = Proxies.parse("10.0.0.2")
    assert p.proxy_user("10.0.0.2:1", [("Remote-User", n) for n in names], "remote-user") == ""
    assert p.proxy_user("10.0.0.2:1", [("Remote-User", " admin ")], "remote-user") == "admin"
