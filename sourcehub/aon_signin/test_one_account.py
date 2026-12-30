"""one_account.py: the second step, backup codes, the limiter flow and the SSO hand bind of an app with one
account. From the tests List-Hub, Summary-Hub and Model Vault ran on their signin2.py. Skipped only where
`cryptography` is not installed."""

from __future__ import annotations

import json
import threading
import time
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("cryptography")

from . import SSO_LIMIT_NAME, Limiter, limit_key, totp_code  # noqa: E402
from .one_account import (  # noqa: E402
    BLOCKED, BUSY, DONE, ENDED, LINKED, REFUSED, STEP, WRONG, SecondStepError, Security, SignIn2, qr_data_uri)
from .seal import Sealer  # noqa: E402
from .sso import SSO, SSOSettings  # noqa: E402
from .test_conformance2 import _part  # noqa: E402

CLIENT = "192.168.1.20"
ISSUER, CLIENT_ID, REDIRECT = "https://idp.test", "app", "https://app.test/auth/oidc/callback"


class FakeProvider:
    """The provider's two answers. nonce is the one of the started sign-in."""

    def __init__(self):
        self.nonce, self.sub, self.send_id_token, self.down = "", "u-123", True, False

    def get_json(self, url):
        if self.down:
            raise OSError("down")
        return 200, {"issuer": ISSUER, "authorization_endpoint": ISSUER + "/a", "token_endpoint": ISSUER + "/t"}

    def post_form(self, url, form):
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": CLIENT_ID, "sub": self.sub, "preferred_username": "aon0829",
                  "nonce": self.nonce, "iat": now, "exp": now + 300}
        answer = {"access_token": "at"}
        if self.send_id_token:
            answer["id_token"] = ".".join([_part({"alg": "RS256"}), _part(claims), "c2ln"])
        return 200, answer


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


def test_backup_code_works_once(sec):
    _, codes = turn_on(sec)
    assert sec.check(codes[3].lower().replace("-", " ")) == "backup code"
    assert sec.check(codes[3]) is None
    assert sec.backup_left() == 9
    assert sec.check(codes[4], backup_ok=False) is None          # hand bind: no backup code
    new = sec.new_backup_codes()
    assert sec.check(codes[4]) is None and sec.check(new[0]) == "backup code"


def test_turn_off_is_refused_while_linked_and_reset_clears_everything(sec):
    turn_on(sec)
    assert sec.bind("iss|sub") and not sec.bind("iss|other")
    with pytest.raises(SecondStepError):         # S-2FA-3
        sec.turn_off()
    assert sec.is_on() and sec.oidc_key() == "iss|sub"
    sec.unbind()
    sec.turn_off()
    assert not sec.is_on() and sec.backup_left() == 0
    assert not sec.bind("iss|sub")               # S-OIDC-8: no bind without the second step
    turn_on(sec)
    assert sec.bind("iss|sub")
    sec.reset()
    assert sec.store.text is None and sec.oidc_key() == ""


def test_damaged_state_never_reads_as_off(sec):
    turn_on(sec)
    for text in ("{", "[]"):
        sec.store.text = text
        with pytest.raises(SecondStepError):
            sec.is_on()
    sec.reset()
    assert not sec.is_on()


def test_stored_state_and_secret_of_signin2_still_open():
    """The stored text of the apps' signin2.py: same fields, same sealing, user name as associated data."""
    key, secret = bytes(range(32)), "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    store = MemStore()
    # sealed = AESGCM(key).encrypt(nonce ca fe ba be fa ce db ad de ca f8 88, secret, b"aon0829"): cases.json, seal
    from .test_conformance import CASES
    sealed = next(c["sealed"] for c in CASES["seal"] if c["name"] == "user name as associated data")
    store.text = json.dumps({"backup": [], "last_step": 5, "oidc_key": "iss|sub", "secret": sealed}, sort_keys=True)
    old = Security(store, Sealer(key=key), "aon0829", "Test App")
    assert old.is_on() and old.oidc_key() == "iss|sub" and old.check(totp_code(secret)) == "code"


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


def test_a_try_counted_by_attempt_is_not_counted_twice(sec):
    """S-RATE-5: the password handler called limiter.attempt, so begin_step only starts the step."""
    turn_on(sec)
    two = flow(sec)
    key = limit_key(CLIENT, "aon0829")
    for _ in range(10):
        assert two.limiter.attempt(key) is not None
        assert two.begin_step(CLIENT, counted=True).result == STEP
    assert two.limiter.attempt(key) is None


def test_a_burst_of_codes_gets_no_more_guesses_than_the_limit(sec):
    """S-RATE-5: many pending steps, one code each at the same moment. All are asked before one is answered."""
    turn_on(sec)
    two = flow(sec)
    tokens = [two.steps.begin("aon0829") for _ in range(40)]
    guesses, go_on = [], threading.Event()
    refused = threading.Semaphore(0)

    def slow_check(code, backup_ok=True):
        guesses.append(code)
        go_on.wait(30)
        return None

    sec.check = slow_check

    def request(token):
        if two.finish_step(CLIENT, token, "000000").result == BLOCKED:
            refused.release()

    threads = [threading.Thread(target=request, args=(t,)) for t in tokens]
    for t in threads:
        t.start()
    for _ in range(30):
        if not refused.acquire(timeout=5):       # the old flow refuses nobody here
            break
    go_on.set()
    for t in threads:
        t.join()
    assert len(guesses) == 10


def test_no_answer_about_the_code_is_not_a_wrong_try(sec):
    """S-RATE-5: busy, an ended step and an internal error give the try back."""
    turn_on(sec)
    two = flow(sec)
    key = limit_key(CLIENT, "aon0829")
    token = two.steps.begin("aon0829")

    def broken(code, backup_ok=True):
        assert two.finish_step(CLIENT, token, code).result == BUSY   # the same step again, while this one runs
        two.steps.end(token)
        raise SecondStepError("the state cannot be saved")

    sec.check = broken
    with pytest.raises(SecondStepError):
        two.finish_step(CLIENT, token, "000000")
    for _ in range(10):
        assert two.limiter.attempt(key) is not None                  # all 10 tries are still there


def test_an_error_at_the_callback_is_not_a_failed_sign_in(sec):
    turn_on(sec)
    two = flow(sec)
    query, binding = sso_round(two)                                  # one try: the start (S-OIDC-10)

    def broken():
        raise SecondStepError("the state is damaged")

    sec.oidc_key = broken
    with pytest.raises(SecondStepError):
        two.sso_finish(CLIENT, query, binding, None, False)
    key = limit_key(CLIENT, SSO_LIMIT_NAME)
    assert [two.limiter.attempt(key) is not None for _ in range(10)] == [True] * 9 + [False]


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
    q = {k: v[0] for k, v in parse_qs(urlsplit(start.url).query).items()}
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
    sec.reset()                                                                         # a key without a second step
    sec.store.text = json.dumps({"oidc_key": f"{ISSUER}|u-123"})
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


def test_provider_down_is_refused_not_an_error(sec):
    turn_on(sec)
    p = FakeProvider()
    p.down = True
    two = flow(sec, provider=p)
    out, start = two.sso_start(CLIENT)
    assert out.result == REFUSED and start is None
    two.grant_link("session-hash")
    out, start = two.link_start(CLIENT, "session-hash")
    assert out.result == REFUSED and start is None


def test_blocked_account_and_full_steps(sec):
    turn_on(sec)
    sec.bind(f"{ISSUER}|u-123")
    two = flow(sec)
    for _ in range(10):
        two.limiter.fail(limit_key(CLIENT, "aon0829"))
    query, binding = sso_round(two)
    assert two.sso_finish(CLIENT, query, binding, None, False).result == BLOCKED
    two.steps.max_entries = 0
    assert two.begin_step("10.0.0.1").result == BUSY


def test_link_is_refused_when_the_second_step_went_off_meanwhile(sec):
    turn_on(sec)
    two = flow(sec)
    query, binding = sso_round(two, link="aon0829")
    sec.turn_off()
    assert two.sso_finish(CLIENT, query, binding, "aon0829", True).result == REFUSED
    assert sec.oidc_key() == ""


def test_qr_data_uri():
    pytest.importorskip("segno")
    assert qr_data_uri("otpauth://totp/x?secret=ABC").startswith("data:image/svg+xml")
