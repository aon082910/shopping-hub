"""Reading the product feed of Spider-Hub.

A feed site is a shop that another program collects. It has no adapter, never crawls,
and hands over its whole catalog at once, so everything that assumes "every site is
crawled here" needs an answer for it. The network is a fake Spider-Hub in memory.
"""

from __future__ import annotations

import datetime as dt
import io
import logging
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_feed_"))
KEY = "shf_test-value-only"
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"
os.environ["SPIDERHUB_URL"] = "http://spider.test:8788/"
os.environ["SPIDERHUB_APP_KEY"] = f" {KEY}\n"

import httpx  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from shoppinghub import scheduler  # noqa: E402
from shoppinghub.api.main import app  # noqa: E402
from shoppinghub.config import get_settings  # noqa: E402
from shoppinghub.db.models import (  # noqa: E402
    CanonicalProduct, CrawlRun, FeedSource, Offer, OfferSpec, PriceHistory, Site, Watch,
)
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from shoppinghub.health import adapter_health, health_summary  # noqa: E402
from shoppinghub.pipeline import ingest, manual_crawl, spider_feed, watch  # noqa: E402
from shoppinghub.pipeline.images import ImageStore  # noqa: E402
from shoppinghub.pipeline.ingest import IngestContext, ingest_offer  # noqa: E402
from shoppinghub.scrapers.base import RawOffer, SiteAdapter  # noqa: E402
from signin_helpers import browser, signed_in  # noqa: E402

FAILS: list[str] = []
DAY = 86400
EAN = "4006381333931"


def check(label, got, want=True):
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


ImageStore.ingest_many = lambda self, urls, **kw: []  # Pictures have their own tests.


def item(id, title="Thing", price=10.0, **over):
    now = int(time.time())
    return {"id": id, "url": f"https://shop.test/{id}", "words": [], "title": title, "price": price,
            "currency": "USD", "picture": None, "brand": None, "part_number": None, "barcode": None,
            "sku": None, "stock": True, "category": None, "description": None, "raw": {}, "source": {},
            "other": {}, "first_seen": now, "last_seen": now, "changed": now, "gone": None, **over}


class Hub:
    """What Spider-Hub answers. `during` runs after each page, to change things while a client reads."""

    def __init__(self):
        self.sites, self.status, self.down, self.html = {}, 200, False, False
        self.page_size, self.pages_read, self.requests, self.during = 500, 0, [], None

    def add(self, id, *items, name="Proto Shop", url="https://shop.test/", run=1, mapping=100001):
        self.sites[id] = {"name": name, "url": url, "run": run, "saved": int(time.time()) if run else None,
                          "mapping": mapping, "items": list(items)}
        return self.sites[id]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError(f"cannot connect, sent {request.headers}")
        if self.html:
            return httpx.Response(200, text="<html>admin side</html>")
        if self.status != 200:
            return httpx.Response(self.status, headers={"location": "http://elsewhere.test/"}, json={"error": {}})
        parts = request.url.path.strip("/").split("/")
        if parts == ["v1", "feed"]:
            return httpx.Response(200, json={"sites": [
                {"id": k, **{f: s[f] for f in ("name", "url", "run", "saved", "mapping")},
                 "items": len(s["items"]), "gone": 0} for k, s in self.sites.items()]})
        site, after = self.sites[parts[2]], int(request.url.params.get("after", 0))
        rows = site["items"][after:after + self.page_size]
        answer = {"site": parts[2], **{f: site[f] for f in ("run", "saved", "mapping")}, "products": rows,
                  "next": after + self.page_size if after + self.page_size < len(site["items"]) else None}
        self.pages_read += 1
        if self.during:
            self.during(self)
        return httpx.Response(200, json=answer)


hub = Hub()
spider_feed.TRANSPORT = httpx.MockTransport(hub)


def offer(pid, site="feed-aaa"):
    with session_scope() as s:
        return s.scalar(select(Offer).join(Site).where(Site.key == site, Offer.site_product_id == pid))


def product_of(pid, site="feed-aaa"):
    with session_scope() as s:
        return s.get(CanonicalProduct, offer(pid, site).canonical_id)


def source(id="aaa"):
    with session_scope() as s:
        return s.scalar(select(FeedSource).where(FeedSource.feed_id == id))


def health(key="feed-aaa"):
    with session_scope() as s:
        return next((r for r in adapter_health(s) if r.site_key == key), None)


def specs(pid):
    with session_scope() as s:
        return s.scalars(select(OfferSpec).where(OfferSpec.offer_id == offer(pid).id)).all()


def new_run(site, *items, run=None, later=1):
    site["run"], site["items"] = run or site["run"] + 1, list(items)
    site["saved"] += later


def edit(pid, **values):
    with session_scope() as s:
        row = s.scalar(select(Offer).join(Site).where(Site.key == "feed-aaa", Offer.site_product_id == pid))
        for k, v in values.items():
            setattr(row, k, v)


def ago(days):
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)


def run() -> int:
    init_db()
    with session_scope() as s:
        ctx = IngestContext(s)
        ingest_offer(ctx, RawOffer(site_key="lcsc", site_product_id="L1", url="https://www.lcsc.com/L1",
                                   title="ESP32 development board", price_min=9.0, gtin=EAN))
        ctx.close()

    print("\na first import")
    shop = hub.add("aaa", item("1", "ESP32 DevKit module", 8.0, barcode=EAN, other={"Weight": "10 g"}, sku="S-1"),
                   item("2", "Relay board four channels", 12.5, currency="EUR", part_number="RB-4"),
                   item("3", "Copper heatsink kit", None, currency=None),
                   item("4", "Strange lamp", 5.0, currency=None),
                   item("5", "Unknown stock cable", 3.0, stock=None),
                   item("6", None, 3.0), item("7", "Left the shop earlier", 3.0, gone=int(time.time())),
                   item("8", "Bad link item", 3.0, url="data:text/plain,x"))
    hub.add("bbb", name="No run yet", run=None)
    hub.page_size = 3
    result = spider_feed.import_feed()
    check("the import ran", (result.imported, result.error), (["Proto Shop"], None))
    check("the site has its own name", (health().site_name, health().status), ("Proto Shop", "ok"))
    check("matched with the offer of another site", product_of("1").site_count, 2)
    check("the cheaper feed price leads", product_of("1").best_price_usd, 8.0)
    check("euro is converted", offer("2").price_usd > 12.5 and offer("2").currency == "EUR")
    check("part number", offer("2").mpn, "RB-4")
    check("an empty price stays empty, not 0", (offer("3").price_min, offer("3").price_usd), (None, None))
    check("a price without currency is not taken as dollars", offer("4").price_usd, None)
    check("it is counted", source().no_price, 2)
    check("unknown stock of a new item counts as in stock", offer("5").in_stock)
    check("an item without a name is left out", offer("6"), None)
    check("an item that was gone before is not added", offer("7"), None)
    check("an address that is no web address is replaced", offer("8").url, "https://shop.test/")
    check("other fields become specs", [(x.key_raw, x.value_raw) for x in specs("1")], [("Weight", "10 g")])
    with session_scope() as s:
        check("a site without a saved run is not a shop yet",
              s.scalar(select(Site).where(Site.key == "feed-bbb")), None)
    check("it waits", health("feed-bbb").status, "waiting")
    check("key in the header only", (hub.requests[0].headers["authorization"], any(KEY in str(r.url) for r in hub.requests)),
          (f"Bearer {KEY}", False))

    print("\nthe pages")
    web = signed_in(app)
    shown = web.get(f"/product/{product_of('1').slug}")
    check("the product page has both sites", (shown.status_code, "Proto Shop" in shown.text, "lcsc.com/L1" in shown.text), (200, True, True))
    ingest.crawl_all = lambda *a, **k: {}  # few hits start a live search, and that would ask real shops
    shown = web.get("/search", params={"q": "relay board", "site": "feed-aaa"})
    check("search with the site filter finds it", (shown.status_code, product_of("2").slug in shown.text), (200, True))
    check("another site's filter does not", product_of("2").slug in web.get("/search", params={"q": "relay board", "site": "lcsc"}).text, False)
    check("the home page lists the shop", "Proto Shop" in web.get("/").text)

    print("\nnothing new")
    pages = hub.pages_read
    with session_scope() as s:
        runs = s.scalar(select(func.count(CrawlRun.id)))
    spider_feed.import_feed()
    with session_scope() as s:
        check("no pages are read and no run is noted",
              (hub.pages_read, s.scalar(select(func.count(CrawlRun.id)))), (pages, runs))

    print("\nafter the next run")
    with session_scope() as s:
        s.add(Watch(canonical_id=product_of("1").id, target_usd=7.0, last_price_usd=8.0))
    fired = []
    real_deliver, watch.deliver = watch.deliver, lambda t: fired.append(t.price)
    new_run(shop, item("1", "ESP32 DevKit module", 6.5, barcode=EAN),
            item("2", "Relay board four channels", 12.5, currency="EUR", stock=False, barcode="96385074"),
            item("3", "Copper heatsink kit", None, currency=None, gone=int(time.time())),
            item("5", "Unknown stock cable", 3.0, stock=False), item("8", None, 4.0))
    spider_feed.import_feed()
    watch.deliver = real_deliver
    check("a new price arrives", (offer("1").price_usd, product_of("1").best_price_usd), (6.5, 6.5))
    check("the price watch is checked at once", fired, [6.5])
    check("sold out arrives", (offer("2").in_stock, offer("2").is_active), (False, True))
    check("a barcode read for the first time arrives (trap 4)", offer("2").gtin, "00000096385074")
    check("a removed product goes (trap 3)", (offer("3").is_active, product_of("3").is_active, product_of("3").offer_count),
          (False, False, 0))
    check("a known item without a name keeps its old one", (offer("8").title_raw, offer("8").price_usd), ("Bad link item", 4.0))
    check("specs that are no longer in the feed go", len(specs("1")), 0)
    new_run(shop, item("1", "ESP32 DevKit module", 6.5, barcode=EAN, gone=int(time.time())),
            item("2", "Relay board four channels", 12.5, currency="EUR"), item("3", "Copper heatsink kit", 2.0),
            item("5", "Unknown stock cable", 3.0, stock=None))
    spider_feed.import_feed()
    check("a gone offer leaves the shared product", (product_of("1").offer_count, product_of("1").best_price_usd), (1, 9.0))
    check("an item that is back is active again", (offer("3").is_active, product_of("3").is_active, offer("3").price_usd), (True, True, 2.0))
    check("unknown stock keeps the last known", offer("5").in_stock, False)

    print("\nwhen to read again")
    new_run(shop, item("2", "Relay board four channels", 11.0), run=shop["run"])
    spider_feed.import_feed()
    check("a held run accepted later keeps its number (trap 5)", offer("2").price_usd, 11.0)
    new_run(shop, item("2", "Relay board four channels", 10.0), run=1)
    spider_feed.import_feed()
    check("a lower run number counts too", offer("2").price_usd, 10.0)
    shop["mapping"] += 1
    shop["items"][0]["price"] = 9.5
    spider_feed.import_feed()
    check("a new mapping number reads everything again", offer("2").price_usd, 9.5)

    print("\na run lands while pages are read")
    def lands(h):
        if h.pages_read == start + 1:
            new_run(shop, *[item(str(n), f"Fresh part {n}", 20.0) for n in range(10, 18)])
    start = hub.pages_read
    new_run(shop, *[item(str(n), f"Fresh part {n}", 15.0) for n in range(10, 18)])
    hub.during = lands
    spider_feed.import_feed()
    check("only the newer run is saved", {offer(str(n)).price_usd for n in range(10, 18)}, {20.0})
    check("and it is noted as read", (source().run, source().saved), (shop["run"], shop["saved"]))
    with session_scope() as s:
        check("no price of the older run in the history", s.scalar(
            select(func.count(PriceHistory.id)).join(Offer).join(Site).where(Site.key == "feed-aaa", PriceHistory.price_usd == 15.0)), 0)
    shop["saved"] += 1
    shop["items"][0]["price"] = 1.0
    hub.during = lambda h: shop.update(saved=shop["saved"] + 1)
    spider_feed.import_feed()
    hub.during = None
    check("it gives up after some tries and saves nothing", (offer("10").price_usd, bool(source().error)), (20.0, True))
    spider_feed.import_feed()
    check("the next check succeeds", (offer("10").price_usd, source().error), (1.0, None))

    print("\nold items")
    edit("10", last_seen=ago(40))
    ingest.deactivate_stale(30)
    check("an item that is still in the feed is not retired (trap 2)", offer("10").is_active)
    old = int(time.time()) - 31 * DAY
    new_run(shop, item("10", "Fresh part 10", 1.0, last_seen=old), item("11", "Fresh part 11", 2.0, last_seen=old + 5 * DAY))
    spider_feed.import_feed()
    check("a search-word item that no run finds for 30 days goes", (offer("10").is_active, offer("11").is_active), (False, True))
    check("last seen is the shop's date", (dt.datetime.now(dt.timezone.utc) - offer("11").last_seen).days, 26)
    edit("12", last_seen=ago(40))
    new_run(shop, item("11", "Fresh part 11", 2.0))
    spider_feed.import_feed()
    check("an item that left the list goes by age, not at once", (offer("12").is_active, offer("13").is_active), (False, True))

    print("\nSpider-Hub does not answer")
    for label, change, words in (
        ("off", {"down": True}, "could not be reached"), ("bad key", {"status": 401}, "did not accept the key"),
        ("a redirect", {"status": 302}, "302"), ("the wrong port", {"html": True}, "not the data API")):
        for k, v in change.items():
            setattr(hub, k, v)
        asked = len(hub.requests)
        result = spider_feed.import_feed()
        check(f"{label}: said in plain words", words in (result.error or ""))
        check(f"{label}: no key in the message", KEY in str(result) + str(source().error), False)
        check(f"{label}: asked once, not sent on", len(hub.requests) - asked, 1)
        hub.down, hub.status, hub.html = False, 200, False
    check("nothing was removed", offer("11").is_active)
    check("the site needs attention", (health().status, health().needs_attention), ("failed", True))
    edit("11", last_seen=ago(40))
    with session_scope() as s:
        s.scalar(select(FeedSource).where(FeedSource.feed_id == "aaa")).last_ok_at = ago(31)
    ingest.deactivate_stale(30)
    check("after 30 days without contact the normal rule applies", offer("11").is_active, False)
    spider_feed.import_feed()
    check("contact again brings the items back, without a new run", offer("11").is_active)
    kept = hub.sites.pop("aaa")
    hub.down = True
    spider_feed.import_feed()
    hub.down = False
    spider_feed.import_feed()
    check("a site without its tick says so and keeps its items", (health().status, offer("11").is_active), ("not in feed", True))
    hub.sites["aaa"] = kept
    spider_feed.import_feed()
    check("ticked again", health().status, "ok")

    print("\nwhat assumes that every site is crawled here")
    edit("11", last_seen=ago(20))
    with session_scope() as s:
        s.scalar(select(Offer).where(Offer.site_product_id == "L1")).last_seen = ago(2)
    adapters = []

    class Adapter:
        can_refresh = True
        refresh_many = SiteAdapter.refresh_many

        def fetch_detail(self, raw):
            raw.title, raw.price_min = "ESP32 development board", 9.0
            return raw

        def close(self):
            pass

    real_adapter = ingest.get_adapter
    ingest.get_adapter = lambda key, cfg=None: adapters.append(key) or (Adapter() if key == "lcsc" else real_adapter(key, cfg))
    try:
        updated = ingest.refresh_prices(limit=1).updated
    except KeyError as e:
        updated = str(e)[:40]
    ingest.get_adapter = real_adapter
    check("the price refresh leaves feed sites out, before its limit (trap 1)", ([k for k in adapters if k.startswith("feed")], updated), ([], 1))
    with session_scope() as s:
        for _ in range(6):
            s.add(CrawlRun(site_key="feed-aaa", mode="feed", ok=True, started_at=ago(9), finished_at=ago(9)))
    check("the health check does not expect crawls (trap 6)", health().status, "ok")
    with session_scope() as s:
        check("counted in the summary", health_summary(s)["counts"]["waiting"], 1)

    print("\na shop that is crawled here too (trap 7)")
    for url, want in (("https://www.aliexpress.com/", "AliExpress"), ("https://us.banggood.com/x", "Banggood"),
                      ("https://www.aliexpress.us/", "AliExpress"), ("https://www.ebay.co.uk/", "eBay"),
                      ("https://protosupplies.com/", None), ("http://127.0.0.1:9000/", None),
                      ("nonsense", None)):
        with session_scope() as s:
            found = spider_feed.also_crawled(s, url)
        check(f"{url}: {want}", found if want is None else (found or "")[:len(want)], want)

    print("\nthe Admin page")
    kept["url"] = "https://www.aliexpress.com/"
    spider_feed.import_feed()
    page = signed_in(app).get("/admin").text
    check("shows the site", "Proto Shop" in page)
    check("shows the address and that a key is set", page.count("http://spider.test:8788 &middot; key set"), 1)
    check("never the key", KEY in page, False)
    check("warns about the shop that is crawled twice", "also crawled here" in page)
    started = []
    real_start, spider_feed.start_import = spider_feed.start_import, lambda: started.append(1) or True
    client = signed_in(app, follow_redirects=False)
    check("Import now", (client.post("/admin/feed/import").status_code, len(started)), (303, 1))
    check("Crawl now for a feed site starts an import", (client.post("/admin/crawl/feed-aaa").status_code, len(started)), (303, 2))
    check("and it does not hang as crawling", manual_crawl.running_sites(), set())
    check("signed out: refused", browser(app, follow_redirects=False).post("/admin/feed/import").status_code in (302, 303, 401))
    check("signed out: nothing started", len(started), 2)
    check("from another site: refused", client.post("/admin/feed/import", headers={"Origin": "http://other.test"}).status_code, 403)
    spider_feed.start_import = real_start

    print("\none at a time, and on a schedule")
    with spider_feed._lock:
        check("a second import does not start", (spider_feed.start_import(), spider_feed.import_feed().busy), (False, True))
    jobs = {j.id for j in scheduler.build_scheduler().get_jobs()}
    check("the scheduler has the job without a line in config.yaml", "spider_feed" in jobs)

    print("\nan item that cannot be saved")
    real_ingest = spider_feed.ingest_offer

    def breaks(ctx, raw, **kw):
        if raw.site_product_id == "21":
            real_ingest(ctx, raw, **kw)
            raise RuntimeError(f"boom {KEY}")
        return real_ingest(ctx, raw, **kw)

    spider_feed.ingest_offer = breaks
    new_run(kept, *[item(str(n), f"Solid part {n}", 7.0) for n in (20, 21, 22)])
    spider_feed.import_feed()
    check("the others are saved", (offer("20") is not None, offer("21"), offer("22") is not None), (True, None, True))
    check("the site says so", (health().status, source().failed), ("failed", 1))
    spider_feed.ingest_offer = real_ingest
    spider_feed.import_feed()
    check("the next check tries again", (offer("21") is not None, health().status), (True, "ok"))

    print("\nsettings")
    settings = get_settings()
    asked = len(hub.requests)
    for url, key in (("", KEY), ("http://spider.test", ""), ("ftp://spider.test", KEY),
                     ("http://me:pw@spider.test", KEY), ("http://spider.test", "kéy")):
        settings.spiderhub_url, settings.spiderhub_app_key = url, key
        result = spider_feed.import_feed()
        check(f"{url or 'no address'} with {'a' if key else 'no'} key asks nothing", (len(hub.requests), bool(result.error)), (asked, True))
    settings.spiderhub_url = "http://me:pw@spider.test"
    check("a password in the address is not shown", "me:pw" in signed_in(app).get("/admin").text, False)
    settings.spiderhub_url = settings.spiderhub_app_key = ""
    scheduler.job_spider_feed()
    check("the page opens without settings", "Not connected" in signed_in(app).get("/admin").text)

    print("\nlog")
    check("the key is in no log line", KEY in LOG.getvalue(), False)
    print(f"\n{'ALL PASSED' if not FAILS else str(len(FAILS)) + ' FAILED: ' + ', '.join(FAILS)}")
    return 1 if FAILS else 0


LOG = io.StringIO()
logging.basicConfig(level=logging.DEBUG, stream=LOG)

if __name__ == "__main__":
    raise SystemExit(run())
