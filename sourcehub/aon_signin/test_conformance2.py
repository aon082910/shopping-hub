# Vendored from aon-signin v2.0.1 (9910205), AoN Sign-In Spec 2.0.1. Do not edit here: fix it in aon-signin and copy again.
"""Shared cases of spec 2.0 (OIDC, TOTP, second step, bounded verify, is_machine). Every case must pass.

A cases.json older than 2.0 fails here (KeyError at import), it never skips.
"""

from __future__ import annotations

import base64
import json
import threading
from urllib.parse import parse_qs, urlsplit

import pytest

from . import (
    OIDC,
    ArgonCost,
    OIDCError,
    PendingFullError,
    SecondStep,
    StepBusyError,
    StepEndedError,
    check_discovery,
    check_endpoint,
    check_id_token,
    hash_backup_code,
    id_token_from,
    sso_needs_second_step,
    is_machine,
    new_backup_codes,
    new_token,
    new_totp_secret,
    pkce_challenge,
    subject_key,
    totp_code,
    totp_step,
    totp_uri,
    totp_verify,
    use_backup_code,
    verify,
)
from .test_conformance import CASES, _ids
from .totp import _hotp


@pytest.mark.parametrize("c", CASES["totp_rfc6238"], ids=_ids("totp_rfc6238"))
def test_totp_rfc6238(c):
    assert _hotp(c["key_ascii"].encode(), c["time"] // 30, c["digits"], c["alg"].lower()) == c["code"]


@pytest.mark.parametrize("c", CASES["totp_verify"], ids=_ids("totp_verify"))
def test_totp_verify(c):
    got = totp_verify(c["secret"], c["code"], c["last_step"], c["now"])
    assert got == (c["step"] if c["ok"] else None)


@pytest.mark.parametrize("c", CASES["totp_uri"], ids=_ids("totp_uri"))
def test_totp_uri(c):
    assert totp_uri(c["issuer"], c["account"], c["secret"]) == c["uri"]


@pytest.mark.parametrize("c", CASES["backup_code"], ids=_ids("backup_code"))
def test_backup_code(c):
    if "hash" in c:
        assert hash_backup_code(c["input"]) == c["hash"]
        return
    before = list(c["hashes"])
    assert use_backup_code(c["input"], c["hashes"]) == (c["left"], c["ok"])
    assert c["hashes"] == before


class _Failed(Exception):
    pass


@pytest.mark.parametrize("c", CASES["second_step"], ids=_ids("second_step"))
def test_second_step(c):
    clock = [1800000000.0]
    s = SecondStep(now=lambda: clock[0])
    tokens: list[str] = []
    for i, st in enumerate(c["steps"]):
        tok = {"last": tokens[-1] if tokens else "", "first": tokens[0] if tokens else ""}.get(st.get("token"), "unknown")
        if st["op"] == "begin":
            tokens.append(s.begin(st["user"]))
        elif st["op"] == "advance":
            clock[0] += st["seconds"]
        elif st["op"] == "peek":
            assert (s.peek(tokens[-1]) or "") == st["user"], i
        elif st["op"] == "check":
            def fn(user, kind=st["fn"]):
                if kind == "error":
                    raise _Failed()
                return kind == "ok"
            user = ""
            try:
                user, ok = s.check(tok, fn)
                got = "ok" if ok else "wrong"
            except StepEndedError:
                got = "ended"
            except _Failed:
                got = "error"
            assert got == st["want"], (i, st)
            if st.get("user"):
                assert user == st["user"], (i, st)
        else:
            pytest.fail(f"unknown op {st['op']}")


@pytest.mark.parametrize("c", CASES["pkce"], ids=_ids("pkce"))
def test_pkce(c):
    assert pkce_challenge(c["verifier"]) == c["challenge"]


def _kind(fn):
    try:
        return fn(), "ok"
    except OIDCError as e:
        return None, e.kind


@pytest.mark.parametrize("c", CASES["oidc_flow"], ids=_ids("oidc_flow"))
def test_oidc_flow(c):
    cfg = c["config"]
    clock = [1800000000.0]
    o = OIDC(cfg["issuer"], cfg["client_id"], cfg["redirect_url"], cfg["authorization_endpoint"], cfg.get("scopes"),
             now=lambda: clock[0])
    starts, states, challenges = [], [], []
    for i, st in enumerate(c["steps"]):
        if st["op"] == "advance":
            clock[0] += st["seconds"]
        elif st["op"] == "start":
            s, got = _kind(o.start)
            assert got == st["want"], (i, st)
            if s is None:
                continue
            if "url_prefix" in st:
                assert s.url.startswith(st["url_prefix"]), s.url
            q = {k: v[0] for k, v in parse_qs(urlsplit(s.url).query).items()}
            for k, v in (st.get("params") or {}).items():
                assert q.get(k) == v, (k, q)
            assert len(q["state"]) >= 22 and len(q["nonce"]) >= 22 and q["code_challenge"] and len(s.binding) >= 43
            starts.append(s)
            states.append(q["state"])
            challenges.append(q["code_challenge"])
        elif st["op"] == "callback":
            def pick(which, lst):
                return {"last": lst[-1] if lst else "", "first": lst[0] if lst else "", "none": ""}.get(which, new_token())
            q = {}
            if pick(st["state"], states):
                q["state"] = pick(st["state"], states)
            if st.get("code"):
                q["code"] = st["code"]
            if st.get("error"):
                q["error"] = st["error"]
            cb, got = _kind(lambda: o.callback(q, pick(st["binding"], [x.binding for x in starts])))
            assert got == st["want"], (i, st)
            if cb is None:
                continue
            idx = 0 if st["state"] == "first" else -1
            assert pkce_challenge(cb.verifier) == challenges[idx]
            assert cb.code == st["code"] and cb.redirect_url == cfg["redirect_url"] and cb.nonce
            assert o.token_form(cb) == {"grant_type": "authorization_code", "code": st["code"],
                                        "redirect_uri": cfg["redirect_url"], "client_id": cfg["client_id"],
                                        "code_verifier": cb.verifier}
        else:
            pytest.fail(f"unknown op {st['op']}")


def _part(v) -> str:
    return base64.urlsafe_b64encode(json.dumps(v).encode()).decode().rstrip("=")


@pytest.mark.parametrize("c", CASES["id_token"], ids=_ids("id_token"))
def test_id_token(c):
    tok = c.get("token")
    if "claims" in c:
        tok = _part(c.get("header") or {"alg": "RS256", "kid": "main", "typ": "JWT"}) + "." + _part(c["claims"]) + ".c2ln"
    claims, got = _kind(lambda: check_id_token(tok, c["issuer"], c["client_id"], c["nonce"], c["now"]))
    if c["ok"]:
        assert got == "ok" and claims.subject == c["sub"]
    else:
        assert got == c["error"]


@pytest.mark.parametrize("c", CASES["oidc_endpoint"], ids=_ids("oidc_endpoint"))
def test_oidc_endpoint(c):
    assert (_kind(lambda: check_endpoint(c["url"]))[1] == "ok") == c["ok"]


@pytest.mark.parametrize("c", CASES["oidc_discovery"], ids=_ids("oidc_discovery"))
def test_oidc_discovery(c):
    assert (_kind(lambda: check_discovery(c["issuer"], c["doc"]))[1] == "ok") == c["ok"]


@pytest.mark.parametrize("c", CASES["subject_key"], ids=_ids("subject_key"))
def test_subject_key(c):
    assert subject_key(c["issuer"], c["sub"]) == c["key"]


@pytest.mark.parametrize("c", CASES["hash_verify_bounded"], ids=_ids("hash_verify_bounded"))
def test_hash_verify_bounded(c):
    m = c["max"]
    assert verify(c["password"], c["hash"], ArgonCost(m["memory"], m["time"], m["threads"]))[0] == c["ok"]


def _peer_forms(peer: str) -> list[str]:
    if peer == "not-an-ip":
        return [peer]
    return [peer, (f"[{peer}]" if ":" in peer else peer) + ":12345"]


@pytest.mark.parametrize("c", CASES["machine"], ids=_ids("machine"))
def test_machine(c):
    for remote in _peer_forms(c["peer"]):
        for headers in (c["headers"], {k.lower(): v for k, v in c["headers"].items()}, list(c["headers"].items())):
            assert is_machine(remote, headers) == c["machine"], (remote, headers)


# Unit tests that the shared cases cannot express.

def test_totp_round_trip():
    s = new_totp_secret()
    assert len(s) == 32 and s != new_totp_secret()
    now = 1_800_000_000
    step = totp_verify(s, totp_code(s, now), 0, now)
    assert step == totp_step(now)
    assert totp_verify(s, totp_code(s, now), step, now) is None


def test_new_backup_codes():
    codes, hashes = new_backup_codes()
    assert len(codes) == len(hashes) == 10 and len(set(codes)) == 10
    assert all(len(c) == 19 and hash_backup_code(c) == h for c, h in zip(codes, hashes))
    rest, ok = use_backup_code(codes[3].lower(), hashes)
    assert ok and len(rest) == 9 and len(hashes) == 10
    assert use_backup_code(codes[3], rest)[1] is False


def test_second_step_busy_and_full():
    s = SecondStep(max_entries=2)
    tok = s.begin("aon0829")
    inside, release = threading.Event(), threading.Event()

    def slow(user):
        inside.set()
        release.wait(5)
        return False

    t = threading.Thread(target=lambda: s.check(tok, slow))
    t.start()
    inside.wait(5)
    with pytest.raises(StepBusyError):
        s.check(tok, lambda u: True)
    release.set()
    t.join()
    assert s.check(tok, lambda u: True) == ("aon0829", True)
    s.begin("a")
    s.begin("b")
    with pytest.raises(PendingFullError):
        s.begin("c")


def test_oidc_pending_cap():
    o = OIDC("https://idp.example", "c", "https://app.example/cb", "https://idp.example/auth", max_pending=2)
    o.start()
    o.start()
    assert _kind(o.start)[1] == "full"


def test_oidc_check_id_token_method():
    o = OIDC("https://idp.example/", "c", "https://app.example/cb", "https://idp.example/auth", now=lambda: 1000)
    tok = _part({"alg": "RS256"}) + "." + _part({"iss": "https://idp.example", "aud": "c", "sub": "s1", "exp": 2000,
                                                 "iat": 990, "nonce": "n1"}) + ".x"
    from .oidc import OIDCCallback
    assert o.check_id_token(tok, OIDCCallback("c", "v", "n1", "https://app.example/cb")).key == "https://idp.example|s1"


# 2.0.1 sections: id_token_from and oidc_link.


@pytest.mark.parametrize("c", CASES["id_token_from"], ids=_ids("id_token_from"))
def test_id_token_from(c):
    got, kind = _kind(lambda: id_token_from(c["answer"]))
    if c["ok"]:
        assert kind == "ok" and got == c["id_token"]
    else:
        assert kind == "id_token" and got is None


@pytest.mark.parametrize("c", CASES["sso_second_step"], ids=_ids("sso_second_step"))
def test_sso_second_step(c):
    assert sso_needs_second_step(c["admin"], c["provider_two_factor"]) is c["second_step"]


@pytest.mark.parametrize("c", CASES["oidc_link"], ids=_ids("oidc_link"))
def test_oidc_link(c):
    cfg = c["config"]
    clock = [1800000000.0]
    o = OIDC(cfg["issuer"], cfg["client_id"], cfg["redirect_url"], cfg["authorization_endpoint"], now=lambda: clock[0])
    states, bindings = [], []

    def pick(which, lst):
        return {"last": lst[-1] if lst else "", "first": lst[0] if lst else "", "none": ""}.get(which, new_token())

    for i, st in enumerate(c["steps"]):
        if st["op"] == "advance":
            clock[0] += st["seconds"]
        elif st["op"] in ("start", "start_link"):
            fn = o.start if st["op"] == "start" else (lambda: o.start_link(st["account"]))
            s, got = _kind(fn)
            assert got == st["want"], (i, st)
            if s is None:
                continue
            q = {k: v[0] for k, v in parse_qs(urlsplit(s.url).query).items()}
            assert q["code_challenge_method"] == "S256" and q["nonce"]
            states.append(q["state"])
            bindings.append(s.binding)
        elif st["op"] == "callback":
            cb, got = _kind(lambda: o.callback({"state": pick(st["state"], states), "code": st["code"]},
                                               pick(st["binding"], bindings)))
            assert got == st["want"], (i, st)
            if cb is not None and "link" in st:
                assert cb.link == st["link"], (i, st)
        else:
            pytest.fail(f"unknown op {st['op']}")
