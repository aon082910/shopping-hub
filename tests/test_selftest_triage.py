"""selftest's reasons for an empty result, and the weekly workflow's verdict on them.

The point of both: a site that refuses us must not read as a broken adapter, and a
broken adapter or a crashed check must not read as healthy.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_triage_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"
for _key in ("EBAY_CLIENT_ID", "EBAY_CLIENT_SECRET", "BESTBUY_API_KEY",
             "OCTOPART_CLIENT_ID", "OCTOPART_CLIENT_SECRET"):
    os.environ[_key] = ""

from shoppinghub import selftest  # noqa: E402
from shoppinghub.scrapers.base import RawOffer  # noqa: E402
from shoppinghub.scrapers.registry import get_adapter  # noqa: E402
from shoppinghub.util.http import BlockedError, Fetcher, FetchError, Response  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "ci_health", ROOT / ".github" / "scripts" / "ci_health.py")
ci_health = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci_health)

log = logging.getLogger("shoppinghub.scrapers.fake")

FAILS: list[str] = []


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


class FakeAdapter:
    """Answers each search with the next script entry: an exception to log, an
    exception to raise, or a list of offers."""

    def __init__(self, *script):
        self.script = list(script)
        self.problem = None
        self.searches = 0

    def search(self, keyword, max_pages=None):
        self.searches += 1
        step = self.script.pop(0)
        if isinstance(step, tuple):
            raise step[0]
        if isinstance(step, BaseException):
            log.warning("[fake] page %s failed: %s", 1, step)
            return
        yield from step


class FakeFetcher:
    def __init__(self, text):
        self.text = text

    def get(self, url, **kwargs):
        return Response(url=url, status=200, text=self.text)

    post = get

    def close(self):
        pass


def status_of(*script):
    return selftest.probe(FakeAdapter(*script), "x")[0]


def site_status(key, text, legacy=False):
    from shoppinghub.config import CrawlConfig

    cfg = CrawlConfig({"sites": {key: {"extract": "legacy"}}}) if legacy else None
    adapter = get_adapter(key, cfg)
    adapter._fetcher = FakeFetcher(text)
    adapter.fetch_html = lambda url, **kw: text
    return selftest.probe(adapter, "usb hub")[0]


OFFER = RawOffer(site_key="fake", site_product_id="1", title="t", url="https://x/1")

REPORT = """Self-test
------------------------------------------------------------------------
07:06:54 WARNING shoppinghub.scrapers.alibaba   [alibaba] page 1 failed: ERROR
  dhgate          ok      5 listings, 5 priced, 5 with images
                          e.g. 'ok FAIL ERROR'
  alibaba         BLOCKED captcha page served
  bestbuy         SKIP    BESTBUY_API_KEY not set
{extra}------------------------------------------------------------------------
1/3 adapters returned data.

What the other results mean:
  * ERROR    the adapter crashed
"""


def main() -> int:
    logging.getLogger("shoppinghub").setLevel(logging.INFO)

    print("\nWhy a search came back empty")
    check("a 403 is a block", status_of(BlockedError("HTTP 403", 403)), "BLOCKED")
    check("a raised block too", status_of((BlockedError("HTTP 403", 403),)), "BLOCKED")
    check("429 is a block", status_of(FetchError("giving up", 429)), "BLOCKED")
    check("no answer is the network", status_of(FetchError("timed out")), "NETWORK")
    check("a browser connection error too",
          status_of(RuntimeError("Page.goto: net::ERR_HTTP2_PROTOCOL_ERROR")), "NETWORK")
    check("404 means our URL is wrong",
          status_of(FetchError("HTTP 404", 404), FetchError("HTTP 404", 404)), "FAIL")
    check("a crash is an error", status_of((KeyError("x"),)), "ERROR")
    check("silence is a failure", status_of([], []), "FAIL")
    adapter = FakeAdapter([], [OFFER])
    check("an empty page gets a second try", selftest.probe(adapter, "x")[0], "ok")
    adapter = FakeAdapter(BlockedError("HTTP 403", 403))
    selftest.probe(adapter, "x")
    check("a block does not", adapter.searches, 1)

    print("\nFetcher")
    plain = Fetcher(plain=True, retries=1, proxy="")
    check("a plain client names itself", plain.headers, {"User-Agent": "shopping-hub"})

    print("\nWhat the adapters report")
    captcha = "<html>" + "x" * 80000 + "/_____tmd_____/verify</html>"
    check("alibaba captcha deep in the page", site_status("alibaba", captcha), "BLOCKED")
    check("ebay error page", site_status(
        "ebay", "<html><head><title>Error Page | eBay</title></head></html>",
        legacy=True), "BLOCKED")
    check("ebay page with unknown markup is still a failure", site_status(
        "ebay", "<html><head><title>usb hub | eBay</title></head></html>",
        legacy=True), "FAIL")
    check("greetbuy wants a login", site_status("greetbuy", json.dumps(
        {"status": -1, "msg": "Limited", "data": {"status": "needLogin"}})), "LOGIN")
    # eBay, Best Buy and Octopart now have recipes; their API adapters are chosen
    # only while keys are set (the keys are blanked above), so the recipe reports
    # an empty page as DRIFT rather than the API adapter's SKIP/FAIL. A site still
    # on its API adapter with no key stays SKIP: aliexpress has no recipe.
    for key in ("ebay", "bestbuy", "octopart"):
        check(f"{key} without a key uses its recipe", site_status(key, ""), "DRIFT")

    print("\nWorkflow verdict")
    verdict, broken, text = ci_health.triage(REPORT.format(extra=""))
    check("blocked and skipped sites are healthy", (verdict, broken), ("healthy", []))
    check("but are listed", "alibaba: captcha page served" in text)
    check("log, example and legend lines are not results",
          sorted(ci_health.parse(REPORT.format(extra=""))), ["alibaba", "bestbuy", "dhgate"])
    verdict, broken, _ = ci_health.triage(
        REPORT.format(extra="  lcsc            FAIL    0 listings parsed\n"))
    check("one failure is broken", (verdict, broken), ("broken", ["lcsc"]))
    check("an import error is not healthy",
          ci_health.triage("ImportError: no module named selectolax")[0], "crashed")
    check("nor is a run that stopped half way",
          ci_health.triage(REPORT.format(extra="").rsplit("-" * 72, 1)[0])[0], "crashed")

    print("-" * 72)
    print(f"{len(FAILS)} failure(s)" if FAILS else "All passed.")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
