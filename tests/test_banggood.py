"""Banggood: URLs and product data as the live site served them on 2026-12-16."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="sourcehub_banggood_"))
os.environ["SOURCEHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SOURCEHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from selectolax.parser import HTMLParser  # noqa: E402

from sourcehub.scrapers.banggood import BanggoodAdapter  # noqa: E402
from sourcehub.scrapers.base import RawOffer  # noqa: E402
from sourcehub.util.http import Response  # noqa: E402

FAILS: list[str] = []


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


# Trimmed from a real product page, including the stray ";" after the array and the
# shipping block as it arrives before the page's own script fills it in.
PRODUCT_PAGE = """<html><body>
<script type="application/ld+json">
    [{"@context":"https:\\/\\/schema.org\\/","@type":"ProductGroup","productGroupID":"1995235",
    "name":"BlitzWolf BW-NEW TH5 10 in 1 USB Hubs","image":"https://imgaz3.staticbg.com/a.jpg",
    "aggregateRating":{"@type":"AggregateRating","ratingValue":4.96,"reviewCount":275},
    "hasVariant":[{"@type":"Product","name":"BlitzWolf BW-NEW TH5 10 in 1 USB Hubs",
    "offers":{"@type":"Offer","priceCurrency":"USD","price":21.99,
    "availability":"https:\\/\\/schema.org\\/InStock"}}]}];
</script>
<div class="product-shipping">CAN NOT ship to Shipping: US$00.00 to via</div>
</body></html>"""


class FakeFetcher:
    def __init__(self, text):
        self.text = text
        self.urls: list[str] = []

    def get(self, url, **kwargs):
        self.urls.append(url)
        return Response(url=url, status=200, text=self.text)

    def close(self):
        pass


def variant(price, currency="USD", stock="InStock"):
    return {"@type": "Product", "offers": {"price": price, "priceCurrency": currency,
                                           "availability": f"https://schema.org/{stock}"}}


def main() -> int:
    adapter = BanggoodAdapter()

    print("\nSearch URLs")
    base = "https://www.banggood.com/search/"
    check("words are hyphenated", adapter.search_page_url("usb hub"), base + "usb-hub.html")
    check("dots survive", adapter.search_page_url("3.5mm jack"), base + "3.5mm-jack.html")
    check("a slash cannot add a path segment", adapter.search_page_url("a/b cable"),
          base + "a-b-cable.html")
    check("later pages use the site's pager", adapter.search_page_url("wireless mouse", 2),
          base + "wireless-mouse/0-0-0-1-1-60-0-price-0-0_p-2.html")
    fake = FakeFetcher("<html></html>")
    adapter._fetcher = fake
    list(adapter.search("usb hub", max_pages=1))
    check("search() requests that URL", fake.urls, [base + "usb-hub.html"])

    print("\nProduct page")
    adapter._fetcher = FakeFetcher(PRODUCT_PAGE)
    offer = adapter.fetch_detail(RawOffer(
        site_key="banggood", site_product_id="1995235", title="BlitzWolf",
        url="https://www.banggood.com/x-p-1995235.html"))
    check("price", offer.price_min, 21.99)
    check("currency", offer.currency, "USD")
    check("in stock", offer.in_stock, True)
    check("rating", offer.rating, 4.96)
    check("unfilled shipping block is not a shipping cost", offer.shipping_cost, None)
    check("unfilled shipping block is not a note", bool(offer.shipping_note), False)

    print("\nProductGroup")
    flat = adapter._flatten_product_group(
        {"hasVariant": [variant(30), variant("12.5"), variant(None), variant(1, "EUR")]})
    check("range covers variants in one currency",
          (flat["offers"]["lowPrice"], flat["offers"]["highPrice"]), (12.5, 30.0))
    flat = adapter._flatten_product_group(
        {"hasVariant": [variant(5, stock="OutOfStock"), variant(6)]})
    check("in stock when any variant is", flat["offers"]["availability"],
          "https://schema.org/InStock")
    group = {"@type": "ProductGroup", "name": "x"}
    check("no variants leaves the node alone", adapter._flatten_product_group(group), group)
    tree = HTMLParser('<script type="application/ld+json">[{"@type":"ProductGroup","name":"g"},'
                      '{"@type":"Product","name":"p"}]</script>')
    check("a real Product node wins", adapter.json_ld_product(tree)["name"], "p")

    print("-" * 72)
    print(f"{len(FAILS)} failure(s)" if FAILS else "All passed.")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
