"""A shop that was crawled here moves to Spider-Hub.

The same listing must not be there twice, and its price history goes on. Pictures of the
feed are downloaded while other parts of the app can write to the database.
"""

from __future__ import annotations

import datetime as dt
import io
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_takeover_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"
os.environ["SPIDERHUB_URL"] = "http://spider.test:8788/"
os.environ["SPIDERHUB_APP_KEY"] = "test-value-only"

import httpx  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from shoppinghub.api.main import app  # noqa: E402
from shoppinghub.config import load_crawl_config  # noqa: E402
from shoppinghub.db.models import CanonicalProduct, FeedSource, Image, Offer, OfferSpec, PriceHistory, Site  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from shoppinghub.pipeline import images, spider_feed  # noqa: E402
from shoppinghub.pipeline.ingest import IngestContext, ingest_offer  # noqa: E402
from shoppinghub.scrapers.base import RawOffer, RawTier  # noqa: E402
from signin_helpers import signed_in  # noqa: E402

FAILS: list[str] = []
SHOP = "https://www.dhgate.com"


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def item(id, url, title, price=10.0, **over):
    now = int(time.time())
    return {"id": id, "url": url, "title": title, "price": price, "currency": "USD", "picture": None, "brand": None,
            "part_number": None, "barcode": None, "sku": None, "stock": True, "category": None, "description": None,
            "other": {}, "last_seen": now, "gone": None, **over}


shop = {"name": "DHgate feed", "url": SHOP + "/", "run": 1, "saved": int(time.time()) - 100, "mapping": 1, "items": []}
reads = []


def hub(request: httpx.Request) -> httpx.Response:
    head = {k: shop[k] for k in ("run", "saved", "mapping")}
    if request.url.path == "/v1/feed":
        return httpx.Response(200, json={"sites": [{"id": "aaa", "name": shop["name"], "url": shop["url"], **head}]})
    reads.append(1)
    return httpx.Response(200, json={**head, "products": shop["items"], "next": None})


spider_feed.TRANSPORT = httpx.MockTransport(hub)
crawled_here = True
real_config = load_crawl_config


def config():
    cfg = real_config()
    cfg._d["sites"]["dhgate"]["enabled"] = crawled_here
    return cfg


def new_run(*items) -> None:
    shop["run"] += 1
    shop["saved"] += 1
    shop["items"] = list(items)
    result = spider_feed.import_feed()
    check("the import ran", result.error, None)


def offers() -> dict:
    """{title: [(site, active, price)]}"""
    out: dict = {}
    with session_scope() as s:
        for o, key in s.execute(select(Offer, Site.key).join(Site).order_by(Offer.id)):
            out.setdefault(o.title_raw, []).append((key, o.is_active, o.price_usd))
    return out


def get(title) -> Offer:
    with session_scope() as s:
        return s.scalars(select(Offer).where(Offer.title_raw == title).order_by(Offer.id)).first()


def source() -> FeedSource:
    with session_scope() as s:
        return s.scalar(select(FeedSource))


# (number, address here, address in the feed, title)
CABLE = ("700000001", "/product/usb-cable/700000001.html?skuid=9", "/product/usb-cable/700000001.html", "Braided USB cable two metres")
LAMP = ("700000002", "/product/desk-lamp/700000002.html", "/de/product/schreibtischlampe/700000002.html#x", "Folding desk lamp with clamp")
DRILL = ("700000003", "/product/drill/700000003.html", "/product/drill/700000003.html", "Cordless drill 20 volts")
LEFT = ("700000004", "/product/tent/700000004.html", None, "Camping tent for four")
GONE = ("700000005", "/product/mug/700000005.html", "/product/mug/700000005.html", "Enamel mug blue")


def feed(row, id, price, **over):
    return item(id, SHOP + row[2], row[3], price, **over)


def test_takeover() -> None:
    global crawled_here
    with session_scope() as s:
        ctx = IngestContext(s)
        for n, (pid, url, _, title) in enumerate((CABLE, LAMP, DRILL, LEFT, GONE)):
            raw = RawOffer(site_key="dhgate", site_product_id=pid, url=SHOP + url, title=title, price_min=20.0 + n, moq=5,
                           seller_name="Blue Store", rating=4.5, description="Long text", brand="Acme", gtin="4006381333931" if n == 0 else None)
            raw.add_spec("Length", "2 m")
            if n == 2:
                raw.tiers = [RawTier(1, None, 22.0)]
            ingest_offer(ctx, raw)
        ctx.close()
        s.execute(Offer.__table__.update().values(last_seen=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)))
    old = {r[3]: get(r[3]) for r in (CABLE, LAMP, DRILL, LEFT, GONE)}

    print("\nwhile the shop is still crawled here")
    listing = [feed(CABLE, "f1", 15.0), feed(LAMP, "f2", 16.0), item("f9", SHOP + "/product/new/700000009.html", "Only in the feed", 9.0)]
    new_run(*listing)
    check("a listing that is here already is not added again", [len(v) for k, v in offers().items() if k in (CABLE[3], LAMP[3])], [1, 1])
    check("it keeps the price found here", get(CABLE[3]).price_usd, 20.0)
    check("one that only the feed has is added", offers().get("Only in the feed"), [("feed-aaa", True, 9.0)])
    check("the Admin page says how many wait", (getattr(source(), "waiting", None), "2 wait" in signed_in(app).get("/admin").text), (2, True))
    count = len(reads)
    spider_feed.import_feed()
    check("they are not read again every hour", len(reads), count)

    print("\nafter it is turned off here")
    crawled_here = False
    spider_feed.import_feed()
    check("the next check reads the list, without a new run", len(reads), count + 1)
    check("the listings moved, none twice", (offers()[CABLE[3]], offers()[LAMP[3]]), ([("feed-aaa", True, 15.0)], [("feed-aaa", True, 16.0)]))
    cable = get(CABLE[3])
    check("same offer, same product", (cable.id, cable.canonical_id), (old[CABLE[3]].id, old[CABLE[3]].canonical_id))
    with session_scope() as s:
        check("the price history goes on", list(s.scalars(select(PriceHistory.price_usd).where(PriceHistory.offer_id == cable.id).order_by(PriceHistory.id))), [20.0, 15.0])
        check("the product shows the new price", s.get(CanonicalProduct, cable.canonical_id).best_price_usd, 15.0)
        check("specs that the feed does not collect stay", s.scalar(select(func.count(OfferSpec.id)).where(OfferSpec.offer_id == cable.id)), 1)
    check("so do seller, minimum order and texts", (cable.seller_name, cable.moq, cable.rating, cable.description_raw, cable.brand, cable.gtin),
          ("Blue Store", 5, 4.5, "Long text", "Acme", "04006381333931"))
    check("nothing waits", source().waiting, 0)
    check("what the feed does not have stays as it was", offers()[LEFT[3]], [("dhgate", True, 23.0)])

    print("\nthe runs after that")
    new_run(feed(CABLE, "f1", 14.0), feed(LAMP, "f2", 16.0, description="From the feed"), feed(DRILL, "f3", 12.0),
            feed(GONE, "f5", 1.0, gone=int(time.time())))
    cable = get(CABLE[3])
    check("a later price arrives, seller stays", (cable.price_usd, cable.seller_name, cable.gtin), (14.0, "Blue Store", "04006381333931"))
    check("a text that the feed does collect is the feed's", (get(LAMP[3]).description_raw, cable.description_raw), ("From the feed", None))
    check("an old quantity price does not beat the new price", offers()[DRILL[3]], [("feed-aaa", True, 12.0)])
    check("a listing that the feed marks as gone leaves", offers()[GONE[3]], [("dhgate", False, 24.0)])


def crawl(pid, url, title, price) -> None:
    with session_scope() as s:
        ctx = IngestContext(s)
        ingest_offer(ctx, RawOffer(site_key="dhgate", site_product_id=pid, url=SHOP + url, title=title, price_min=price))
        ctx.close()


def active(title) -> list:
    return [o for o in offers().get(title, []) if o[1]]


def test_no_price() -> None:
    global crawled_here
    print("\na feed without a usable price")
    row = ("700000020", "/product/kettle/700000020.html", "/product/kettle/700000020.html", "Steel kettle")
    crawl(row[0], row[1], row[3], 20.0)
    crawled_here = True
    new_run(feed(row, "k1", 15.0, currency=None))
    check("Admin counts it before the shop is turned off", (source().waiting, source().no_price), (1, 1))
    crawled_here = False
    spider_feed.import_feed()
    check("a good price is not replaced by none", active(row[3]), [("dhgate", True, 20.0)])
    check("it is counted, and the list is not read every hour", (source().waiting, source().no_price), (0, 1))
    shop["mapping"] += 1
    new_run(feed(row, "k1", 15.0))
    check("with a currency it moves", offers()[row[3]], [("feed-aaa", True, 15.0)])


def test_feed_was_first() -> None:
    global crawled_here
    print("\na listing that the feed had before the crawl here found it")
    row = ("700000021", "/product/scale/700000021.html", "/product/scale/700000021.html", "Kitchen scale")
    crawled_here = True
    new_run(feed(row, "s1", 8.0))
    crawl(row[0], row[1], row[3], 9.0)
    new_run(feed(row, "s1", 8.0))
    check("shows once while the shop is crawled", active(row[3]), [("dhgate", True, 9.0)])
    check("it waits", source().waiting, 1)
    crawled_here = False
    spider_feed.import_feed()
    check("shows once after that, from the feed", active(row[3]), [("feed-aaa", True, 8.0)])


def test_same_listing() -> None:
    print("\nwhich addresses are the same listing")
    find = getattr(spider_feed, "_listing_keys", lambda url: set())
    same = lambda a, b: bool(set(find(a)) & set(find(b)))  # noqa: E731
    for a, b, want in (
        ("https://www.ebay.com/itm/406953326344", "https://www.ebay.co.uk/itm/406953326344?hash=1", True),
        ("https://www.geekbuying.com/item/QCY-HT03-525895.html", "https://www.geekbuying.com/item/QCY-New-Title-525895.html", True),
        ("https://us.banggood.com/Lamp-p-1995235.html?cur=USD", "https://www.banggood.com/fr/Lampe-p-1995235.html", True),
        ("https://a.en.made-in-china.com/product/VpSU/China-Pump.html", "https://a.en.made-in-china.com/product/VpSU/China-Pump.html", True),
        ("https://a.en.made-in-china.com/product/VpSU/China-Pump.html", "https://a.en.made-in-china.com/product/XXXX/China-Pump.html", False),
        ("https://www.aliexpress.com/item/3256812469453286.html", "https://www.aliexpress.com/item/1005012655768038.html", True),
        ("https://www.dhgate.com/", "https://www.dhgate.com", False),
        ("https://www.ebay.com/itm/406953326344", "https://www.ebay.com/itm/406953326345", False)):
        check(f"{a} {b}", same(a, b), want)

    print("\nan address that fits two listings")
    with session_scope() as s:
        ctx = IngestContext(s)
        for pid in ("A1", "A2"):
            ingest_offer(ctx, RawOffer(site_key="dhgate", site_product_id=pid, url=f"{SHOP}/view.html?id={pid}", title=f"Listing {pid} by query", price_min=5.0))
        ctx.close()
    new_run(item("q1", SHOP + "/view.html?id=A2", "Query item", 4.0))
    check("is not guessed", (offers()["Listing A1 by query"], offers()["Query item"]), ([("dhgate", True, 5.0)], [("feed-aaa", True, 4.0)]))


def test_pictures() -> None:
    from PIL import Image as Pil

    print("\npictures")
    blocked, asked = [], []

    class Pictures:
        def __init__(self, *a, **k):
            pass

        def download(self, url, referer=None):
            asked.append(url)
            try:
                db = sqlite3.connect(_TMP / "t.db", timeout=0.2)
                db.execute("update sites set notes = 'x' where key = 'lcsc'")
                db.commit()
            except sqlite3.OperationalError as e:
                blocked.append(str(e))
            finally:
                db.close()
            if "broken" in url:
                raise OSError("no picture")
            out = io.BytesIO()
            Pil.new("RGB", (120, 120), (int(url[-5]) * 20, 90, 60)).save(out, "PNG")
            return out.getvalue()

        def close(self):
            pass

    images.Fetcher = Pictures
    rows = [item(f"p{n}", f"{SHOP}/product/x/80000000{n}.html", f"Pictured thing number {n}", 3.0,
                 picture=f"https://img.test/{'broken' if n == 3 else 'photo'}{n}.png") for n in range(5)]
    new_run(*rows)
    check("others can write while a picture loads", blocked, [])
    check("each is asked for once, also a broken one", sorted(asked), sorted(r["picture"] for r in rows))
    with session_scope() as s:
        check("the pictures are saved with their offers", s.scalar(select(func.count(Image.id)).where(Image.offer_id.is_not(None))), 4)
    check("an item with a broken picture is saved", bool(get("Pictured thing number 3")))
    asked.clear()
    new_run(*[{**r, "price": 2.0} for r in rows if r["id"] != "p3"])
    check("known pictures are not loaded again", (asked, get("Pictured thing number 1").price_usd), ([], 2.0))


def main() -> int:
    init_db()
    from shoppinghub import health

    spider_feed.load_crawl_config = health.load_crawl_config = config
    for test in (test_takeover, test_no_price, test_feed_was_first, test_same_listing, test_pictures):
        try:
            test()
        except Exception as e:
            check(f"{test.__name__} ran", f"{type(e).__name__}: {e}", "")
    print("\n" + "=" * 62)
    print(f"{len(FAILS)} FAILURES" if FAILS else "takeover OK")
    for f in FAILS:
        print("  - " + f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
