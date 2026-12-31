"""Work out why an adapter's live check returned nothing.

Adapters swallow their own errors so one bad site cannot stop a crawl. Seen from
outside, a captcha, a missing API key and a rewritten page are then all the same
thing: zero listings. Only the last is a bug here, so this reads what the adapter
reported or logged along the way to tell them apart.
"""

from __future__ import annotations

import logging
from typing import Iterable, Optional

from .scrapers.base import RawOffer, SiteAdapter
from .util.http import BlockedError, FetchError

# Statuses that point at this project's code rather than at the site or the setup.
# DRIFT is the recipe engine saying the page no longer fits its rules: still this
# project's code to fix, so it opens an issue like FAIL and ERROR do.
BROKEN = ("FAIL", "ERROR", "DRIFT")
STATUSES = ("ok", "SKIP", "BLOCKED", "LOGIN", "NETWORK") + BROKEN

_REPORTED = {"blocked": "BLOCKED", "login": "LOGIN", "not_configured": "SKIP",
             "drift": "DRIFT"}


class _ExceptionCollector(logging.Handler):
    """Keeps the exceptions adapters catch and pass to their log calls."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.errors: list[BaseException] = []

    def emit(self, record: logging.LogRecord) -> None:
        args = record.args if isinstance(record.args, tuple) else ()
        self.errors.extend(a for a in args if isinstance(a, BaseException))


def classify_error(error: BaseException) -> Optional[str]:
    """BLOCKED or NETWORK when the exception proves it, else None."""
    if isinstance(error, BlockedError):
        return "BLOCKED"
    if isinstance(error, FetchError):
        # No status means no answer at all. A 404 is different: the site is up and
        # our URL is wrong.
        if error.status == 429:
            return "BLOCKED"
        return "NETWORK" if error.status is None or error.status >= 500 else None
    text = str(error)
    if "net::ERR_" in text or ("Timeout" in text and "exceeded" in text):  # Playwright
        return "NETWORK"
    return None


def diagnose(adapter: SiteAdapter, errors: Iterable[BaseException]) -> tuple[str, str]:
    """(status, detail) for a search that yielded nothing."""
    if adapter.problem:
        kind, detail = adapter.problem
        return _REPORTED[kind], detail
    last = None
    for error in errors:
        last = error
        status = classify_error(error)
        if status:
            return status, _first_line(error)
    return "FAIL", "0 listings parsed" + (f" ({_first_line(last)})" if last else "")


def _first_line(error: BaseException) -> str:
    return (str(error).splitlines() or [""])[0][:160] or type(error).__name__


def probe(
    adapter: SiteAdapter, keyword: str, limit: int = 5
) -> tuple[str, str, list[RawOffer]]:
    """Search one page and return (status, detail, offers).

    An unexplained empty result is tried twice: browser-rendered sites sometimes
    return a page before its listings have loaded.
    """
    status, detail = "FAIL", "0 listings parsed"
    for _ in range(2):
        adapter.problem = None
        collector = _ExceptionCollector()
        logger = logging.getLogger("shoppinghub")
        logger.addHandler(collector)
        offers: list[RawOffer] = []
        try:
            for offer in adapter.search(keyword, max_pages=1):
                offers.append(offer)
                if len(offers) >= limit:
                    break
        except Exception as e:
            known = classify_error(e)
            return known or "ERROR", f"{type(e).__name__}: {_first_line(e)}", []
        finally:
            logger.removeHandler(collector)

        if offers:
            priced = sum(1 for o in offers if o.price_min is not None)
            imaged = sum(1 for o in offers if o.image_urls)
            return "ok", (f"{len(offers)} listings, {priced} priced, "
                          f"{imaged} with images"), offers
        status, detail = diagnose(adapter, collector.errors)
        if status != "FAIL":
            break
    return status, detail, []
