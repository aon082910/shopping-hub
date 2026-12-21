# Vendored from aon-signin v2.0.1 (9910205), AoN Sign-In Spec 2.0.1. Do not edit here: fix it in aon-signin and copy again.
"""Shared cases from conformance/cases.json. Every case must pass.

In this repo the cases live in ../../conformance/. In an app's vendored copy, put cases.json in
testdata/ next to this file.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from . import Proxies, SetupCode, check_policy, normalize_code, verify

_HERE = Path(__file__).resolve().parent
_CANDIDATES = (_HERE / "testdata" / "cases.json", _HERE.parent.parent / "conformance" / "cases.json")


def _load() -> dict:
    for p in _CANDIDATES:
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
    # Fail, never skip: a vendored copy without cases must not pass quietly.
    pytest.fail("cases.json not found; looked in: " + ", ".join(str(p) for p in _CANDIDATES))


CASES = _load()


def _ids(section: str) -> list[str]:
    return [f"{i}-{c.get('name') or c.get('rule')}" for i, c in enumerate(CASES[section])]


def test_cases_present():
    for section in ("hash_verify", "password_policy", "setup_code_normalize", "client", "origin", "write", "setup",
                    # 2.0 (test_conformance2.py)
                    "totp_rfc6238", "totp_verify", "totp_uri", "backup_code", "second_step", "pkce", "oidc_flow",
                    "id_token", "oidc_endpoint", "oidc_discovery", "subject_key", "hash_verify_bounded", "machine"):
        assert CASES.get(section), section


@pytest.mark.parametrize("c", CASES["hash_verify"], ids=_ids("hash_verify"))
def test_hash_verify(c):
    ok, rehash = verify(c["password"], c["hash"])
    assert ok == c["ok"]
    if ok and "needs_rehash" in c:
        assert rehash == c["needs_rehash"]


@pytest.mark.parametrize("c", CASES["password_policy"], ids=_ids("password_policy"))
def test_password_policy(c):
    pw = c.get("password", "")
    if "password_repeat" in c:
        ch, n = c["password_repeat"]
        pw = ch * int(n)
    assert (check_policy(pw) is None) == c["ok"]


@pytest.mark.parametrize("c", CASES["setup_code_normalize"], ids=_ids("setup_code_normalize"))
def test_setup_code_normalize(c):
    assert normalize_code(c["in"]) == c["out"]


def _peer_forms(peer: str) -> list[str]:
    """Python servers usually pass a bare IP; Go passes host:port. Test both."""
    if peer == "not-an-ip":
        return [peer]
    return [peer, (f"[{peer}]" if ":" in peer else peer) + ":12345"]


@pytest.mark.parametrize("c", CASES["client"], ids=_ids("client"))
def test_client(c):
    p, bad = Proxies.parse(c["trusted"])
    assert bad == []
    for remote in _peer_forms(c["peer"]):
        for headers in (c["headers"], {k.lower(): v for k, v in c["headers"].items()}, list(c["headers"].items())):
            assert p.client(remote, headers) == (c["client"], c["local"]), (remote, headers)


@pytest.mark.parametrize("c", CASES["origin"], ids=_ids("origin"))
def test_origin(c):
    remote, p = "203.0.113.50:5555", Proxies()
    if c.get("peer_trusted"):
        remote, p = "172.18.0.2:5555", Proxies.parse("172.18.0.2")[0]
    headers = {}
    if c["origin"]:
        headers["Origin"] = c["origin"]
    if c.get("forwarded_host"):
        headers["X-Forwarded-Host"] = c["forwarded_host"]
    assert p.check_origin(c["method"], c["host"], remote, headers, c.get("allowed") or []) == c["ok"]


_WRITE_HEADERS = {"origin": "Origin", "sec_fetch_site": "Sec-Fetch-Site", "content_type": "Content-Type",
                  "x_aon_request": "X-AoN-Request", "forwarded_host": "X-Forwarded-Host"}


@pytest.mark.parametrize("c", CASES["write"], ids=_ids("write"))
def test_write(c):
    remote, p = "203.0.113.50:5555", Proxies()
    if c.get("peer_trusted"):
        remote, p = "172.18.0.2:5555", Proxies.parse("172.18.0.2")[0]
    headers = {name: c[key] for key, name in _WRITE_HEADERS.items() if c.get(key)}
    headers.update(c.get("extra") or {})
    for h in (headers, {k.lower(): v for k, v in headers.items()}, list(headers.items())):
        got = p.check_write(c["method"], c["host"], remote, h, c.get("allowed") or [], c.get("extra_headers") or [])
        assert got == c["ok"], h


class _FnFailed(Exception):
    pass


@pytest.mark.parametrize("c", CASES["setup"], ids=_ids("setup"))
def test_setup(c):
    shown: list[str] = []
    s = SetupCode(shown.append, start=c["start"])
    for i, st in enumerate(c["steps"]):
        text = "0000-0000-0000-0000"
        if st.get("code") in ("last", "last_lower", "first"):
            assert shown, f"step {i}: no code announced"
            text = shown[0] if st["code"] == "first" else shown[-1]
            if st["code"] == "last_lower":
                text = text.lower()
        got = ""
        if st["op"] == "ensure":
            s.ensure()
        elif st["op"] == "check":
            got = "ok" if s.check(text) else "wrong"
        elif st["op"] == "use":
            def fn(kind=st["fn"]):
                if kind == "error":
                    raise _FnFailed()
            try:
                got = "ok" if s.use(text, fn) else "wrong"
            except _FnFailed:
                got = "error"
        else:
            pytest.fail(f"unknown op {st['op']}")
        if "want" in st:
            assert got == st["want"], (i, st)
        if "active" in st:
            assert s.active == st["active"], (i, st)
        if "announced" in st:
            assert len(shown) == st["announced"], (i, st)
