"""A search card saved over a known listing must not erase what only the product page says.

A crawl reads a product page at most once a week. In between, and when the page fails, all
it has is the card, and some shops' cards have no price, brand or seller.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_card_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from sqlalchemy import func, select, update  # noqa: E402

from shoppinghub.db.models import CanonicalProduct, Offer, PriceHistory  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from shoppinghub.pipeline import ingest  # noqa: E402
from shoppinghub.scrapers.base import RawOffer  # noqa: E402
from shoppinghub.util.http import FetchError  # noqa: E402

FAILS: list[str] = []


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


class Shop:
    card: dict = {}
    page: object = None

    def search(self, keyword, max_pages=None):
        yield RawOffer(site_key="banggood", site_product_id="1", url="https://x.test/1", title="Zeltor Q77 station", **Shop.card)

    def fetch_detail(self, raw):
        if isinstance(Shop.page, Exception):
            raise Shop.page
        for k, v in (Shop.page or {}).items():
            setattr(raw, k, v)
        raw.detail_fetched = True
        return raw

    def close(self):
        pass


def crawl(card=None, page=None) -> tuple:
    Shop.card, Shop.page = card or {}, page
    ingest.crawl_site("banggood", ["hub"])
    with session_scope() as s:
        o = s.scalar(select(Offer))
        return o.price_usd, o.brand, o.mpn, o.seller_name, o.moq


def forget_page() -> None:
    with session_scope() as s:
        s.execute(update(Offer).values(detail_fetched_at=None))


def main() -> int:
    init_db()
    ingest.get_adapter = lambda key, cfg=None: Shop()
    ingest._crawl_workers = lambda key, cfg: (1, 4)
    full = {"price_min": 40.0, "price_max": 55.0, "brand": "Zeltor", "mpn": "ZQ77-B", "seller_name": "Zed", "moq": 3}
    known = (40.0, "Zeltor", "ZQ77-B", "Zed", 3)
    check("read from the product page", crawl(page=full), known)
    check("a card without a price keeps all of it", crawl(), known)
    forget_page()
    check("also when the product page fails", crawl(page=FetchError("timeout")), known)
    forget_page()
    check("also when the page has no price", crawl(page={"brand": "Zeltor"}), known)
    with session_scope() as s:
        check("no price change was noted", s.scalar(select(func.count(PriceHistory.id))), 1)
        check("the product keeps its best price", s.scalar(select(CanonicalProduct.best_price_usd)), 40.0)
        check("nor is the top of the range lost", s.scalar(select(Offer.price_max)), 55.0)
    check("a card with a price changes it", crawl({"price_min": 35.0}), (35.0, *known[1:]))
    forget_page()
    check("a page that says something new wins", crawl(page={**full, "price_min": 30.0, "brand": "Zeltor Pro"})[:2],
          (30.0, "Zeltor Pro"))
    print("\n" + "=" * 62)
    print("\n".join([f"{len(FAILS)} FAILURES", *("  - " + f for f in FAILS)]) if FAILS else "card keeps known OK")
    return bool(FAILS)


if __name__ == "__main__":
    raise SystemExit(main())
