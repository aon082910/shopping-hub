"""The live-search throttle as reached through the web layer.

The unit tests cover the gating itself. What is only testable from here is the
plumbing: that the request's source address actually arrives at the queue as a
client key, and that only a proxy listed in TRUSTED_PROXIES (the same list
sign-in uses) can supply that key for a caller.

No crawl ever runs: the queue's worker is replaced, so submit() records the
decision and nothing touches the network.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_lsweb_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from fastapi.testclient import TestClient  # noqa: E402

from shoppinghub.api import main as api_main  # noqa: E402
from shoppinghub.api import security  # noqa: E402
from shoppinghub.db.session import init_db  # noqa: E402
from shoppinghub.pipeline import ondemand  # noqa: E402
from shoppinghub.pipeline.ondemand import QUEUED, THROTTLED, CrawlQueue, LiveSearchPolicy  # noqa: E402
from signin_helpers import signed_in  # noqa: E402

POL = LiveSearchPolicy(enabled=True, min_results=5, cooldown_hours=24, max_pages=1,
                       max_queue=100, min_chars=3, per_client_hourly=3)


def _inert_queue() -> CrawlQueue:
    """A live queue whose worker never starts -- decisions only, no crawling."""
    q = CrawlQueue()
    q._ensure_worker = lambda: None  # type: ignore[method-assign]
    ondemand.QUEUE = q
    return q


def _client(peer=None) -> TestClient:
    init_db()
    return signed_in(api_main.app, **({"client": peer} if peer else {}))


@contextlib.contextmanager
def _trusted(proxies: str):
    """TRUSTED_PROXIES set to proxies for the block; proxies() caches, so reset it."""
    settings = api_main.get_settings()
    original = settings.trusted_proxies
    settings.trusted_proxies = proxies
    security._proxies = None
    try:
        yield
    finally:
        settings.trusted_proxies = original
        security._proxies = None


def _patch_policy(monkey_value: LiveSearchPolicy) -> None:
    LiveSearchPolicy.from_config = classmethod(  # type: ignore[method-assign]
        lambda cls, cfg=None: monkey_value
    )


def test_search_charges_the_requesting_address():
    _inert_queue()
    _patch_policy(POL)
    client = _client()

    outcomes = [
        client.get("/api/search", params={"q": f"gizmo {i}"}).json()["live"]
        for i in range(5)
    ]
    assert outcomes[:3] == [QUEUED] * 3, f"first three should queue: {outcomes}"
    assert outcomes[3:] == [THROTTLED] * 2, f"rest should throttle: {outcomes}"
    print("  distinct queries from one address exhaust that address's budget")


def test_forwarded_header_is_ignored_by_default():
    """Otherwise a caller mints a new identity per request and the limit is a no-op."""
    _inert_queue()
    _patch_policy(POL)
    client = _client()

    outcomes = [
        client.get(
            "/api/search",
            params={"q": f"doohickey {i}"},
            headers={"X-Forwarded-For": f"203.0.113.{i}"},
        ).json()["live"]
        for i in range(5)
    ]
    assert outcomes[3:] == [THROTTLED] * 2, (
        f"a forged X-Forwarded-For bought extra crawls: {outcomes}"
    )
    print("  a forged X-Forwarded-For does not buy extra crawls")


def test_forwarded_header_is_honoured_when_trusted():
    """Behind a real proxy every request shares one address, so it must be read."""
    _inert_queue()
    _patch_policy(POL)
    with _trusted("10.0.0.1"):
        client = _client(peer=("10.0.0.1", 40000))
        outcomes = [
            client.get(
                "/api/search",
                params={"q": f"widget {i}"},
                headers={"X-Forwarded-For": f"198.51.100.{i}"},
            ).json()["live"]
            for i in range(5)
        ]

    assert outcomes == [QUEUED] * 5, (
        f"trusted proxy: each forwarded client should get its own budget: {outcomes}"
    )
    print("  with the proxy in TRUSTED_PROXIES, each forwarded client gets its own budget")


def test_made_up_left_entry_does_not_buy_budget():
    """The proxy appends the real address on the right; the left is the caller's own text."""
    _inert_queue()
    _patch_policy(POL)
    with _trusted("10.0.0.1"):
        client = _client(peer=("10.0.0.1", 40000))
        outcomes = [
            client.get(
                "/api/search",
                params={"q": f"sprocket {i}"},
                headers={"X-Forwarded-For": f"203.0.113.{i}, 198.51.100.7"},
            ).json()["live"]
            for i in range(5)
        ]

    assert outcomes[:3] == [QUEUED] * 3 and outcomes[3:] == [THROTTLED] * 2, (
        f"a made-up left X-Forwarded-For entry bought extra crawls: {outcomes}"
    )
    print("  a made-up left X-Forwarded-For entry does not buy extra crawls")


def test_untrusted_proxy_shares_one_budget():
    """A proxy not in TRUSTED_PROXIES is the caller: its forwarding header is ignored."""
    _inert_queue()
    _patch_policy(POL)
    with _trusted(""):
        client = _client(peer=("10.0.0.1", 40000))
        outcomes = [
            client.get(
                "/api/search",
                params={"q": f"gadget {i}"},
                headers={"X-Forwarded-For": f"198.51.100.{i}"},
            ).json()["live"]
            for i in range(5)
        ]

    assert outcomes[3:] == [THROTTLED] * 2, f"unlisted proxy should share one budget: {outcomes}"
    print("  behind an unlisted proxy every caller shares the proxy's budget")


def test_old_setting_is_reported():
    """SHOPPINGHUB_TRUST_PROXY no longer does anything; a leftover value is logged, not trusted."""
    settings = api_main.get_settings()
    original = settings.shoppinghub_trust_proxy
    seen: list[str] = []

    class Grab(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())

    handler = Grab(logging.WARNING)
    logging.getLogger("shoppinghub.auth").addHandler(handler)
    settings.shoppinghub_trust_proxy = True
    try:
        with _trusted(""):
            proxies = security.proxies()
    finally:
        settings.shoppinghub_trust_proxy = original
        logging.getLogger("shoppinghub.auth").removeHandler(handler)

    assert any("SHOPPINGHUB_TRUST_PROXY is no longer used" in m for m in seen), seen
    assert not proxies.trusted("10.0.0.1") and not proxies.trusted("127.0.0.1"), (
        "the old setting must not trust anything"
    )
    print("  a leftover SHOPPINGHUB_TRUST_PROXY is logged and trusts nothing")


if __name__ == "__main__":
    test_search_charges_the_requesting_address()
    test_forwarded_header_is_ignored_by_default()
    test_forwarded_header_is_honoured_when_trusted()
    test_made_up_left_entry_does_not_buy_budget()
    test_untrusted_proxy_shares_one_budget()
    test_old_setting_is_reported()
    print("live search web OK")
