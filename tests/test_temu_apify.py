"""The Apify no-login Temu path: row mapping and the disabled-site reasons.

The hosted Actor returns one row per product (plus free summary rows); these tests
prove the row a live call gives maps onto a RawOffer the pipeline can ingest, and
that summary/failed rows are dropped. They never touch the network or the token.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_temu_"))
os.environ.setdefault("SHOPPINGHUB_DB_URL", f"sqlite:///{(_TMP / 't.db').as_posix()}")
os.environ.setdefault("SHOPPINGHUB_MEDIA_DIR", str(_TMP / "media"))

from shoppinghub.scrapers.temu import TemuAdapter  # noqa: E402

SAMPLE = {
    "record_type": "product",
    "status": "ok",
    "id": "601099667375200",
    "title": "Haircutting Cape with Non-Stick Hair Cloth",
    "url": "https://www.temu.com/uk/haircutting-cape-g-601099667375200.html?track=1",
    "storefront": "GB",
    "currency": "GBP",
    "price": 1.5,
    "rating": 4.6,
    "reviews_count": 23164,
    "sold_count": 250000,
    "image_url": "https://img.kwcdn.com/x.jpg",
    "store_name": "HAIRPLAYER",
    "brand": "HIKEIYU",
    "images": ["https://img.kwcdn.com/a.jpg", "https://img.kwcdn.com/b.jpg"],
    "specs": [{"name": "Material", "value": "Polyester"}],
}

FAILS: list[str] = []


def check(ok: bool, label: str) -> None:
    print(("    ok    " if ok else "    FAIL  ") + label)
    if not ok:
        FAILS.append(label)


def main() -> int:
    a = TemuAdapter()

    offer = a._apify_offer(SAMPLE)
    check(offer is not None, "a product row maps to an offer")
    if offer is None:
        return 1
    check(offer.site_product_id == "601099667375200", "the goods id is the product id")
    check(offer.price_min == 1.5, "the price is a decimal in its currency")
    check(offer.currency == "GBP", "the currency is the storefront's own")
    check(offer.url == "https://www.temu.com/uk/haircutting-cape-g-601099667375200.html",
          "tracking query params are stripped")
    check(offer.brand == "HIKEIYU", "the brand is kept")
    check(offer.seller_name == "HAIRPLAYER", "the store name is the seller")
    check(offer.rating == 4.6, "rating is a float")
    check(offer.review_count == 23164, "review count is an int")
    check(offer.orders_count == 250000, "sold count is an int")
    check(len(offer.image_urls) == 3, "the main image plus the gallery")
    check(len(offer.specs) == 1 and offer.specs[0].key == "Material", "specs are read")

    check(a._apify_offer(SAMPLE) is not None, "a product row maps to an offer")

    class FakeFetcher:
        def __init__(self, rows):
            self.rows = rows

        def post(self, url, **kw):
            from shoppinghub.util.http import Response

            return Response(url, 200, "[]", headers={})

        def close(self):
            pass

    class ListFetcher(FakeFetcher):
        def post(self, url, **kw):
            import json

            from shoppinghub.util.http import Response

            return Response(url, 200, json.dumps(self.rows), headers={})

    a._fetcher = ListFetcher([
        {"record_type": "target", "status": "ok", "note": "COMPLETE"},
        {**SAMPLE, "status": "failed", "note": "refused on every address"},
        SAMPLE,
    ])
    out = list(a._search_apify("haircutting cape", 1))
    check(len(out) == 1, f"only the product row is yielded (got {len(out)})")
    check(out[0].site_product_id == "601099667375200", "and it is the right product")
    a._fetcher = FakeFetcher([])

    a.close()
    print()
    if FAILS:
        print(f"{len(FAILS)} FAILURES")
        for f in FAILS:
            print("  - " + f)
        return 1
    print("temu apify mapping OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
