"""A shop that blocks its product pages: notice it, stop asking, keep the listings.

AliExpress sends every product page to a bot check. The crawl opened each one in a
browser anyway, about 7 seconds for each of 250 listings per search word.
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_blocked_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from sqlalchemy import func, select  # noqa: E402

from shoppinghub.db.models import Offer  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from shoppinghub.fixtures import FixtureFetcher  # noqa: E402
from shoppinghub.pipeline import ingest  # noqa: E402
from shoppinghub.scrapers import get_adapter  # noqa: E402
from shoppinghub.scrapers.base import RawOffer  # noqa: E402
from shoppinghub.util.http import BlockedError  # noqa: E402

FAILS: list[str] = []
LINES: list[str] = []


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


class Log(logging.Handler):
    def emit(self, record):
        LINES.append(record.getMessage())


class Shop:
    """30 listings per word; `answer(n)` decides what the n-th product page does."""

    def __init__(self, answer):
        self.asked, self.answer = 0, answer

    def search(self, keyword, max_pages=None):
        for i in range(30):
            yield RawOffer(site_key="dhgate", site_product_id=f"{keyword}-{i}", url=f"https://x.test/{keyword}/{i}",
                           title=f"{keyword} number {i}", price_min=5.0 + i)

    def fetch_detail(self, raw):
        self.asked += 1
        e = self.answer(self.asked)
        if e:
            raise e
        return raw

    def close(self):
        pass


def crawl(answer) -> tuple[int, int]:
    shop = Shop(answer)
    ingest.get_adapter = lambda key, cfg=None: shop
    ingest._crawl_workers = lambda key, cfg: (1, 4)
    LINES.clear()
    with session_scope() as s:
        for o in s.scalars(select(Offer)):
            s.delete(o)
    ingest.crawl_site("dhgate", ["cable", "lamp"])
    with session_scope() as s:
        return shop.asked, s.scalar(select(func.count(Offer.id)))


def test_crawl() -> None:
    print("\ncrawl")
    limit = ingest.REFRESH_GIVE_UP
    blocked = BlockedError("bot check")
    asked, saved = crawl(lambda n: blocked)
    check("stops opening pages, also for the next word", asked, limit)
    check("every listing is saved all the same", saved, 60)
    check("the log says so once", sum("product pages" in m for m in LINES), 1)
    check("a page that works in between resets the count", crawl(lambda n: None if n % 3 == 0 else blocked)[0], 60)
    check("a listing that is gone does not count", crawl(lambda n: LookupError("gone"))[0], 60)


def page(site, html):
    adapter = get_adapter(site)
    adapter._fetcher = FixtureFetcher(html, html, "https://x.test/1")
    try:
        return adapter.fetch_detail(RawOffer(site_key=site, site_product_id="1", url="https://x.test/1", title="Known title"))
    except Exception as e:
        return e
    finally:
        adapter.close()


def test_pages() -> None:
    print("\npages that are no product page")
    r = page("globalsources", "<html><head><title>Let's confirm you are human</title></head><body><h1>Let's confirm you are human</h1></body></html>")
    check("a bot check is a block", isinstance(r, BlockedError))
    r = page("ebay", "<html><head><title>Error Page | eBay</title></head><body>SORRY Something went wrong on our end</body></html>")
    check("eBay's error page is an error", isinstance(r, Exception))
    check("but not one to stop for, the next page often works", ingest._site_trouble(r) if isinstance(r, Exception) else None, False)
    r = page("ebay", "<html><head><title>Robot vacuum for human hair | eBay</title></head><body><h1>Robot vacuum for human hair</h1></body></html>")
    check("a normal title is no block", isinstance(r, RawOffer))


def main() -> int:
    init_db()
    logging.getLogger("shoppinghub").addHandler(Log())
    logging.getLogger("shoppinghub").setLevel(logging.INFO)
    test_pages()
    test_crawl()
    print("\n" + "=" * 62)
    print(f"{len(FAILS)} FAILURES" if FAILS else "blocked details OK")
    for f in FAILS:
        print("  - " + f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
