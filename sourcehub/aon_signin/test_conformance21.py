"""Shared cases of spec 2.1 and 2.2: limiter, limiter_attempt, sso_config and sso_client, and the SSO client over real HTTP. The seal
cases are in test_seal.py, because they need the `cryptography` package.

A cases.json older than 2.1 fails here (KeyError at import), it never skips.
"""

from __future__ import annotations

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from . import Limiter, OIDCError, limit_key, pkce_challenge
from .sso import SSO, SSO_COOKIE, SSO_MAX_ANSWER, SSO_REFRESH, SSOSettings, UrllibHTTP
from .test_conformance import CASES, _ids
from .test_conformance2 import _kind, _part


@pytest.mark.parametrize("c", CASES["limiter"] + CASES["limiter_attempt"], ids=_ids("limiter") + _ids("limiter_attempt"))
def test_limiter_cases(c):
    clock = [1800000000.0]
    lim = Limiter(now=lambda: clock[0], max_per_client=c.get("max_per_client", 0))
    attempts = {}

    def run(steps, at=""):
        for i, st in enumerate(steps):
            op = st["op"]
            key = limit_key(st.get("client", ""), st.get("name", ""))
            if op == "fail":
                for _ in range(st["times"]):
                    lim.fail(key)
            elif op == "spray":
                for n in range(st["count"]):
                    for _ in range(st["times"]):
                        lim.fail(limit_key(st["client"], f"{st['prefix']}{n}"))
            elif op == "attempt":
                for _ in range(st["times"]):
                    a = lim.attempt(key)
                    assert (a is not None) == st["want"], (f"{at}{i}", st)
                    if "id" in st:
                        attempts[st["id"]] = a
            elif op == "attempt_spray":
                for n in range(st["count"]):
                    for _ in range(st["times"]):
                        a = lim.attempt(limit_key(st["client"], f"{st['prefix']}{n}"))
                        assert (a is not None) == st["want"], (f"{at}{i}", n, st)
            elif op == "give_back":
                attempts[st["id"]].give_back()
            elif op == "success":
                lim.success(key)
            elif op == "advance":
                clock[0] += st["seconds"]
            elif op == "repeat":
                for _ in range(st["times"]):
                    run(st["steps"], f"{at}{i}.")
            elif op == "blocked":
                assert lim.blocked(key) == st["want"], (f"{at}{i}", st)
            else:
                pytest.fail(f"unknown op {op}")

    run(c["steps"])


@pytest.mark.parametrize("name, want", [("aon0829", 10), ("user{}", 50)])
def test_limiter_burst(name, want):
    """Every request passes or fails the check before the first one finishes its password hash (S-RATE-5)."""
    requests = 100
    lim, allowed, all_checked = Limiter(), [], threading.Barrier(requests, timeout=30)

    def request(i):
        a = lim.attempt(limit_key("203.0.113.9", name.format(i)))
        all_checked.wait()                      # the hash: nobody has an answer before all have asked
        if a is not None:
            allowed.append(i)

    threads = [threading.Thread(target=request, args=(i,)) for i in range(requests)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(allowed) == want


def test_limiter_key_without_address():
    lim = Limiter()
    for i in range(200):
        lim.fail(f"own key {i}")
    assert not lim.blocked("own key 1") and not lim.blocked("other")


@pytest.mark.parametrize("c", CASES["sso_config"], ids=_ids("sso_config"))
def test_sso_config(c):
    s = SSOSettings.from_env(c["env"])
    assert (s.enabled, bool(s.problem)) == (c["on"], c["problem"])
    if c["on"]:
        assert s.provider_2fa == c["provider_two_factor"]
        q = parse_qs(urlsplit(SSO(s, _Good(s.issuer)).start().url).query)
        assert q["scope"][0].split() == c["scopes"]
    else:
        with pytest.raises(OIDCError):
            SSO(s, _Good("")).start()


def test_settings_hide_the_secret():
    assert "do-not-print" not in repr(SSOSettings("https://idp.test", "app", "do-not-print", "https://app.test/cb"))


class _Good:
    """A provider whose discovery document is always good."""

    def __init__(self, issuer):
        self.issuer = issuer

    def get_json(self, url):
        return 200, {"issuer": self.issuer, "authorization_endpoint": self.issuer + "/a", "token_endpoint": self.issuer + "/t"}


class _Scripted:
    """Answers the provider requests of one step and checks each one."""

    def __init__(self):
        self.want, self.nonce, self.challenge = [], "", ""

    def _next(self, method, url):
        assert self.want, f"unexpected request {method} {url}"
        x = self.want.pop(0)
        assert (method, url) == (x["method"], x["url"])
        return x

    def _answer(self, x):
        if x.get("fail"):
            raise OSError("connection refused")
        if "text" in x:
            return x["status"], None
        if "claims" in x:
            tok = ".".join([_part({"alg": "RS256"}), _part({"nonce": self.nonce, **x["claims"]}), "c2ln"])
            return x["status"], {"access_token": "at", "id_token": tok}
        return x["status"], x["json"]

    def get_json(self, url):
        return self._answer(self._next("GET", url))

    def post_form(self, url, form):
        x, form = self._next("POST", url), dict(form)
        assert pkce_challenge(form.pop("code_verifier")) == self.challenge
        assert form == x["form"]
        return self._answer(x)


@pytest.mark.parametrize("c", CASES["sso_client"], ids=_ids("sso_client"))
def test_sso_client(c):
    clock = [1800000000.0]
    p = _Scripted()
    sso = SSO(SSOSettings.from_env(c["env"]), p, now=lambda: clock[0])
    state = binding = ""
    for i, st in enumerate(c["steps"]):
        p.want = list(st.get("http", []))
        if st["op"] == "advance":
            clock[0] += st["seconds"]
        elif st["op"] == "begin":
            s, got = _kind(lambda: sso.start_link(st["account"]) if st["account"] else sso.start())
            assert got == st["want"], (i, st)
            if s is not None:
                assert s.url.startswith(st.get("authorization_endpoint", "")), s.url
                q = {k: v[0] for k, v in parse_qs(urlsplit(s.url).query).items()}
                state, p.nonce, p.challenge, binding = q["state"], q["nonce"], q["code_challenge"], s.binding
        elif st["op"] == "finish":
            q = {"code": st["code"], "state": state if st["state"] == "last" else st["state"]}
            if st.get("error"):
                q["error"] = st["error"]
            res, got = _kind(lambda: sso.finish(q, {"last": binding, "none": ""}.get(st["binding"], st["binding"])))
            assert got == st["want"], (i, st)
            if res is not None:
                assert (res.link, res.key, res.username) == (st["link"], st["key"], "aon0829")
        else:
            pytest.fail(f"unknown op {st['op']}")
        assert not p.want, (i, "expected requests were not made", p.want)


def test_binding_cookie():
    sso = SSO(SSOSettings())
    kw = sso.binding_cookie("value", True)
    assert (kw["key"], kw["value"], kw["max_age"], kw["secure"], kw["httponly"], kw["samesite"]) == (
        SSO_COOKIE, "value", 600, True, True, "lax")
    kw = SSO(SSOSettings(), cookie="app_oidc").binding_cookie("", False)
    assert (kw["key"], kw["value"], kw["max_age"]) == ("app_oidc", "", 0)


@pytest.fixture
def provider():
    """A real HTTP server on loopback. mode picks what the discovery address answers."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            srv.seen.append(("GET", self.path, ""))
            if srv.mode == "redirect" and self.path != "/elsewhere":
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = json.dumps({"issuer": srv.url, "authorization_endpoint": srv.url + "/a", "token_endpoint": srv.url + "/t"}).encode()
            if srv.mode == "long":
                body = b" " * SSO_MAX_ANSWER + body
            if srv.mode == "slow headers":
                try:
                    self.wfile.write(b"HTTP/1.0 200 OK\r\nX-Slow: ")
                    for _ in range(100):
                        self.wfile.write(b"a")
                        self.wfile.flush()
                        time.sleep(0.05)
                except OSError:
                    pass
                return
            if srv.mode == "slow":
                self.send_response(200)
                self.end_headers()
                try:
                    for _ in range(100):
                        self.wfile.write(b" ")
                        self.wfile.flush()
                        time.sleep(0.05)
                except OSError:
                    pass
                return
            self._send(200, body)

        def do_POST(self):
            srv.seen.append(("POST", self.path, self.rfile.read(int(self.headers["Content-Length"])).decode()))
            self._send(400, b'{"error": "invalid_grant"}')

        def _send(self, status, body):
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.url, srv.mode, srv.seen = f"http://127.0.0.1:{srv.server_port}", "good", []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def test_real_http_refuses_redirects_and_long_or_slow_answers(provider):
    sso = SSO(SSOSettings(provider.url, "app", "", "http://app.test/cb"), UrllibHTTP(timeout=1))
    for mode in ("redirect", "long", "slow", "slow headers"):
        provider.mode = mode
        before = time.monotonic()
        with pytest.raises(OIDCError) as e:
            sso.discover()
        assert e.value.kind == "discovery", mode
        assert time.monotonic() - before < 3, mode
    assert "/elsewhere" not in [path for _, path, _ in provider.seen]


def test_real_http_sends_the_token_form(provider):
    sso = SSO(SSOSettings(provider.url, "app", "s e&cret", "http://app.test/cb"))
    start = sso.start()
    state = parse_qs(urlsplit(start.url).query)["state"][0]
    with pytest.raises(OIDCError) as e:
        sso.finish({"state": state, "code": "abc"}, start.binding)
    assert e.value.kind == "token"
    method, path, body = provider.seen[-1]
    form = {k: v[0] for k, v in parse_qs(body).items()}
    assert (method, path, form["client_secret"], form["code"]) == ("POST", "/t", "s e&cret", "abc")


def test_many_starts_read_discovery_once(provider):
    clock = [time.time()]
    sso = SSO(SSOSettings(provider.url, "app", "", "http://app.test/cb"), now=lambda: clock[0])
    for round_ in (1, 2):
        threads = [threading.Thread(target=sso.start) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(provider.seen) == round_
        clock[0] += SSO_REFRESH


def test_waiting_starts_share_one_failure():
    started = threading.Semaphore(0)

    class Down:
        calls = 0

        def get_json(self, url):
            self.calls += 1
            if self.calls == 1:  # fail only when all 20 are waiting
                for _ in range(20):
                    started.acquire()
                time.sleep(0.5)
            raise OSError("down")

    down, kinds = Down(), []
    sso = SSO(SSOSettings("https://idp.test", "app", "", "https://app.test/cb"), down)

    def go():
        started.release()
        kinds.append(_kind(sso.start)[1])

    threads = [threading.Thread(target=go) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert kinds == ["discovery"] * 20 and down.calls == 1
    go()
    assert down.calls == 2, "without a document every new start tries again"


def test_optional_parts_are_not_loaded():
    """An app without single sign-on or a second step loads nothing new and needs no new package."""
    here = Path(__file__).parent
    for f in here.glob("*.py"):
        if f.name.startswith("test_") or f.name in ("seal.py", "sso.py", "one_account.py"):
            continue
        assert not re.search(r"^\s*(from|import)\s+(\.(seal|sso|one_account)\b|cryptography|segno|urllib\.request)",
                             f.read_text(encoding="utf-8"), re.M), f.name
