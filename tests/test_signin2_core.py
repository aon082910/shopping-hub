"""aon_signin/one_account.py without the web app: the second step, backup codes, sealing, the limiter flow and
the SSO hand bind. The same tests run in List-Hub, Model Vault, Summary-Hub, Shopping Hub and Build-Hub (only the
import lines differ). Rule IDs point at SPEC.md in the aon-signin repo."""

from __future__ import annotations

# CI runs each tests/test_*.py as a script; this file hands itself to pytest (see the end).
import pathlib
import sys as _sys

_sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
_sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import json
import os
import sys
import threading
import time

import pytest

from shoppinghub.aon_signin import Limiter, limit_key, totp_code, totp_step
from shoppinghub.aon_signin.one_account import (BLOCKED, BUSY, DONE, ENDED, LINKED, REFUSED, STEP, WRONG, SecondStepError,
                                             Security, SignIn2)
from shoppinghub.aon_signin.seal import Sealer
from shoppinghub.aon_signin.sso import SSO, SSOSettings

from oidc_fake import CLIENT_ID, ISSUER, REDIRECT, FakeProvider, begin  # noqa: F401  (begin: app tests)

CLIENT = "192.168.1.20"


class MemStore:
    def __init__(self):
        self.text = None
        self.lock = threading.Lock()

    def load(self):
        return self.text

    def swap(self, old, new):
        with self.lock:
            if self.text != old:
                return False
            self.text = new
            return True


@pytest.fixture
def sec(tmp_path):
    return Security(MemStore(), Sealer(tmp_path / "signin.key"), "aon0829", "Test App")


def turn_on(sec: Security) -> tuple[str, list[str]]:
    secret, uri = sec.begin()
    assert uri.startswith("otpauth://totp/") and secret in uri
    codes = sec.confirm(totp_code(secret, time.time() - 30))   # the step before now, so "now" is still free
    assert codes and len(codes) == 10
    return secret, codes


def test_turn_on_needs_a_working_code(sec):
    secret, _ = sec.begin()
    assert not sec.is_on()
    assert sec.confirm("000000" if totp_code(secret) != "000000" else "111111") is None
    assert not sec.is_on()
    codes = sec.confirm(totp_code(secret))
    assert sec.is_on() and sec.backup_left() == 10 and len(set(codes)) == 10
    with pytest.raises(SecondStepError):
        sec.begin()                        # already on


def test_secret_is_sealed_and_needs_the_key_file(sec, tmp_path):
    secret, codes = turn_on(sec)
    stored = sec.store.text
    assert secret not in stored and all(c.replace("-", "") not in stored for c in codes)
    key = tmp_path / "signin.key"
    assert key.stat().st_size == 32
    if os.name == "posix":
        assert key.stat().st_mode & 0o077 == 0
    # Another key cannot open it; a lost key leaves the backup codes working (S-2FA-2).
    other = Security(sec.store, Sealer(tmp_path / "other.key"), "aon0829", "Test App")
    assert other.check(totp_code(secret)) is None
    assert other.check(codes[0]) == "backup code"
    # The account name is the associated data: the sealed secret does not open for another account.
    assert Security(MemStore(), sec.sealer, "someone", "x").sealer.open(json.loads(stored)["secret"], "someone") is None


def test_code_works_once_and_never_an_older_step(sec):
    secret, _ = turn_on(sec)
    code = totp_code(secret)
    assert sec.check(code) == "code"
    assert sec.check(code) is None                              # replay (S-2FA-1)
    assert sec.check(totp_code(secret, time.time() - 30)) is None  # older step than the last used
    assert json.loads(sec.store.text)["last_step"] == totp_step()


def test_backup_code_works_once(sec):
    _, codes = turn_on(sec)
    assert sec.check(codes[3].lower().replace("-", " ")) == "backup code"
    assert sec.check(codes[3]) is None
    assert sec.backup_left() == 9
    assert sec.check(codes[4], backup_ok=False) is None          # hand bind: no backup code
    new = sec.new_backup_codes()
    assert sec.check(codes[4]) is None and sec.check(new[0]) == "backup code"


def test_turn_off_is_refused_while_sso_is_linked_and_reset_clears_everything(sec):
    """2.1: turning the second step off while single sign-on is linked raises (the old code turned it off and left
    the link). Remove the link first (S-2FA-3); reset-password clears everything."""
    turn_on(sec)
    assert sec.bind("iss|sub") and not sec.bind("iss|other")
    before = sec.store.text
    with pytest.raises(SecondStepError, match="Remove the single sign-on link first"):
        sec.turn_off()
    assert sec.is_on() and sec.oidc_key() == "iss|sub" and sec.store.text == before   # nothing changed
    sec.unbind()
    sec.turn_off()
    assert not sec.is_on() and sec.store.text is None
    turn_on(sec)
    assert sec.bind("iss|sub")
    sec.reset()
    assert sec.store.text is None and sec.oidc_key() == ""


def test_bind_needs_the_second_step_and_damaged_state_is_refused(sec):
    assert not sec.bind("iss|sub")                      # 2.1: no second step, no link
    turn_on(sec)
    sec.store.text = "{not json"
    for call in (sec.is_on, sec.oidc_key, sec.backup_left, sec.turn_off, sec.begin):
        with pytest.raises(SecondStepError, match="damaged"):
            call()
    sec.reset()                                         # reset-password clears even a damaged state
    assert sec.store.text is None and not sec.is_on()


def flow(sec, provider_2fa=False, provider=None):
    sso = SSO(SSOSettings(ISSUER + "/", CLIENT_ID, "", REDIRECT, provider_2fa), provider or FakeProvider())
    return SignIn2(sec, Limiter(), sso, lambda m: None)


def test_limiter_counts_the_password_until_the_code_is_right(sec):
    """S-2FA-5: the right password counts as a try; only a right code clears the counter."""
    secret, _ = turn_on(sec)
    two = flow(sec)
    key = limit_key(CLIENT, "aon0829")
    for _ in range(2):
        out = two.begin_step(CLIENT)              # the password step: one try
        assert out.result == STEP
        for _ in range(4):
            assert two.finish_step(CLIENT, out.token, "000000" if totp_code(secret) != "000000" else "111111").result == WRONG
    assert two.limiter.blocked(key)               # 2 x (1 + 4) = 10 tries in 15 minutes


def test_right_code_clears_the_counter(sec):
    secret, _ = turn_on(sec)
    two = flow(sec)
    out = two.begin_step(CLIENT)
    assert two.finish_step(CLIENT, out.token, totp_code(secret)).result == DONE
    key = limit_key(CLIENT, "aon0829")
    for _ in range(9):
        two.limiter.fail(key)
    assert not two.limiter.blocked(key)           # cleared by the code: 9 new tries, not 10
    assert two.finish_step(CLIENT, out.token, totp_code(secret)).result == ENDED   # the step is used up


def test_five_wrong_codes_end_the_step(sec):
    turn_on(sec)
    two = flow(sec)
    out = two.begin_step(CLIENT)
    results = [two.finish_step(CLIENT, out.token, "12345a").result for _ in range(5)]
    assert results[:4] == [WRONG] * 4 and results[4] == ENDED


def test_many_pending_steps_racing_one_code_win_once(sec):
    """S-2FA-1: 20 pending steps with the same code at once give exactly one sign-in."""
    secret, _ = turn_on(sec)
    two = flow(sec)
    two.limiter = Limiter(max_failures=1000)
    tokens = [two.begin_step(f"10.0.0.{i}").token for i in range(20)]
    code = totp_code(secret)
    start = threading.Barrier(20)
    results = []

    def go(i):
        start.wait()
        results.append(two.finish_step(f"10.0.0.{i}", tokens[i], code).result)

    threads = [threading.Thread(target=go, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(DONE) == 1


def sso_round(two, link: str = "", provider=None, binding_ok=True):
    """Start (or link-start) and finish a round-trip directly with the flow object."""
    p = provider or two.sso.http
    if link:
        two.grant_link("session-hash")
        out, start = two.link_start(CLIENT, "session-hash")
    else:
        out, start = two.sso_start(CLIENT)
    assert start is not None, out
    from urllib.parse import parse_qs, urlparse
    q = {k: v[0] for k, v in parse_qs(urlparse(start.url).query).items()}
    p.nonce = q["nonce"]
    return {"state": q["state"], "code": "c"}, (start.binding if binding_ok else "wrong")


def test_sso_never_signs_in_an_unlinked_account(sec):
    turn_on(sec)
    two = flow(sec)
    query, binding = sso_round(two)
    assert two.sso_finish(CLIENT, query, binding, None, False).result == REFUSED   # even with the admin's name


def test_hand_bind_then_sso_needs_the_second_step(sec):
    secret, _ = turn_on(sec)
    two = flow(sec)
    query, binding = sso_round(two, link="aon0829")
    assert two.sso_finish(CLIENT, query, binding, "aon0829", False).result == REFUSED   # not a password session
    query, binding = sso_round(two, link="aon0829")
    assert two.sso_finish(CLIENT, query, binding, None, True).result == REFUSED        # no session at all
    query, binding = sso_round(two, link="aon0829")
    assert two.sso_finish(CLIENT, query, binding, "aon0829", True).result == LINKED
    assert sec.oidc_key() == f"{ISSUER}|u-123"
    query, binding = sso_round(two)
    out = two.sso_finish(CLIENT, query, binding, None, False)
    assert out.result == STEP and out.via == "sso"                                      # OIDC_PROVIDER_2FA off
    done = two.finish_step(CLIENT, out.token, totp_code(secret))
    assert done.result == DONE and done.via == "sso"


def test_provider_2fa_skips_the_app_step_and_off_refuses_without_it(sec):
    turn_on(sec)
    sec.bind(f"{ISSUER}|u-123")
    two = flow(sec, provider_2fa=True)
    query, binding = sso_round(two)
    out = two.sso_finish(CLIENT, query, binding, None, False)
    assert out.result == DONE and out.via == "sso"
    state = json.loads(sec.store.text)
    del state["secret"]                          # a linked account with the second step off (cannot happen through
    sec.store.text = json.dumps(state)           # turn_off any more, but a restored database could have it)
    two = flow(sec)                                                                     # OIDC_PROVIDER_2FA off
    query, binding = sso_round(two)
    assert two.sso_finish(CLIENT, query, binding, None, False).result == REFUSED


def test_sso_checks_binding_key_and_id_token(sec):
    turn_on(sec)
    sec.bind(f"{ISSUER}|u-123")
    two = flow(sec, provider_2fa=True)
    query, _ = sso_round(two, binding_ok=False)
    assert two.sso_finish(CLIENT, query, "wrong", None, False).result == REFUSED          # S-OIDC-3
    query, binding = sso_round(two)
    assert two.sso_finish(CLIENT, query, binding, None, False).result == DONE
    assert two.sso_finish(CLIENT, query, binding, None, False).result == REFUSED          # state used up
    two.sso.http.sub = "someone-else"
    query, binding = sso_round(two)
    assert two.sso_finish(CLIENT, query, binding, None, False).result == REFUSED          # another key
    two.sso.http.sub, two.sso.http.send_id_token = "u-123", False
    query, binding = sso_round(two)
    assert two.sso_finish(CLIENT, query, binding, None, False).result == REFUSED          # no id_token (S-OIDC-5)


def test_link_needs_a_grant(sec):
    turn_on(sec)
    two = flow(sec)
    out, start = two.link_start(CLIENT, "session-hash")
    assert start is None and out.result == REFUSED
    two.grant_link("session-hash")
    assert two.link_start(CLIENT, "session-hash")[1] is not None
    assert two.link_start(CLIENT, "session-hash")[1] is None                               # one start per grant


def test_sso_limiter(sec):
    two = flow(sec)
    for _ in range(10):
        two.sso_start(CLIENT)
    out, start = two.sso_start(CLIENT)
    assert out.result == BLOCKED and start is None


def test_settings_from_env():
    s = SSOSettings.from_env({})
    assert not s.enabled and not s.provider_2fa
    s = SSOSettings.from_env({"OIDC_ISSUER": ISSUER, "OIDC_CLIENT_ID": "a", "OIDC_REDIRECT_URL": REDIRECT,
                              "OIDC_PROVIDER_2FA": "true"})
    assert s.enabled and s.provider_2fa
    assert not SSOSettings.from_env({"OIDC_ISSUER": ISSUER, "OIDC_CLIENT_ID": "a"}).enabled


if __name__ == "__main__":
    sys.exit(pytest.main(["-q", "-p", "no:cacheprovider", __file__]))
