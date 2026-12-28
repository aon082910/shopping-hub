"""Optional extra fetchers from Scrapling (free, self-hosted).

Two levels, chosen per recipe with `via:` in YAML:

    via: scrapling   HTTP with a browser TLS fingerprint and header set
                     (Scrapling's Fetcher). Cheap, no browser.
    via: stealth     A patched stealth Chromium (Scrapling's StealthyFetcher),
                     which renders client-side pages and passes most bot checks
                     that plain Chromium fails.

Neither is a dependency of the app: if Scrapling is not installed the import
fails and the recipe transport raises a clear error, so the slim image keeps
working without it. A site that needs it simply reports drift/blocked.
"""

from __future__ import annotations

import logging
from typing import Optional

log = logging.getLogger(__name__)


def available() -> bool:
    try:
        import scrapling  # noqa: F401
        return True
    except Exception:
        return False


def fetch_html(url: str, *, stealth: bool = False, timeout: int = 60,
               wait_selector: Optional[str] = None) -> str:
    """Page HTML through Scrapling, rendered when ``stealth`` is true."""
    try:
        from scrapling.fetchers import Fetcher, StealthyFetcher
    except Exception as e:  # pragma: no cover - depends on the install
        raise RuntimeError(
            "Scrapling is not installed (pip install 'scrapling[fetchers]' "
            "and run `scrapling install`), so a recipe with via: scrapling/stealth "
            "cannot fetch"
        ) from e

    if stealth:
        # A page that renders late (eBay's cards, Best Buy's client-side grid) needs
        # a moment after network idle; a bot wall or a crashed page is sometimes
        # cleared by a retry on a fresh browser, so one retry is worth it.
        last = ""
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                page = StealthyFetcher.fetch(
                    url, headless=True, timeout=timeout * 1000, network_idle=True,
                    wait=3000, wait_selector=wait_selector or None,
                    solve_cloudflare=True,
                )
            except Exception as e:  # page crashed, connection closed, timeout
                last_error = e
                log.debug("[scrapling] stealth %s failed on try %s: %s", url,
                          attempt + 1, e)
                continue
            html = getattr(page, "html_content", None) or getattr(page, "text", "") or ""
            status = getattr(page, "status", None)
            log.debug("[scrapling] stealth %s -> %s (%s bytes, try %s)", url, status,
                      len(html), attempt + 1)
            last = html
            if len(html) > 5000 and "Error Page" not in html[:400]:
                return html
        if last_error is not None and not last:
            raise last_error
        return last

    page = Fetcher.get(url, timeout=timeout)
    html = getattr(page, "text", "") or ""
    log.debug("[scrapling] http %s -> %s (%s bytes)", url,
              getattr(page, "status", None), len(html))
    return html
