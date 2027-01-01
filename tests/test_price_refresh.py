"""The scheduled price refresh.

Seen live 2026-12-30: 800 of 800 offers failed in every run. AliExpress answers each
product page with its bot check, the refresh asked for pages only, failed offers were
not marked and came first again the next time, and the log did not give a reason.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_refresh_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"
os.environ["ALIEXPRESS_APP_KEY"] = "test_key"
os.environ["ALIEXPRESS_APP_SECRET"] = "test_secret"
os.environ["ALIEXPRESS_TRACKING_ID"] = "test"

from sqlalchemy import select  # noqa: E402

from shoppinghub.config import CrawlConfig, get_settings  # noqa: E402
from shoppinghub.db.models import Offer, Site  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from shoppinghub.pipeline import ingest  # noqa: E402
from shoppinghub.scrapers import aliexpress, get_adapter  # noqa: E402
from shoppinghub.scrapers.aliexpress import AliExpressAdapter  # noqa: E402
from shoppinghub.scrapers.base import RawOffer, SiteAdapter  # noqa: E402
from shoppinghub.util.http import BlockedError, FetchError, Response  # noqa: E402

get_settings.cache_clear()
FAILS: list[str] = []
WALL = "https://www.aliexpress.com/item/{}.html/_____tmd_____/punish?x5secdata=SECRETTOKEN"


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def ago(hours):
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)


def add(site, pid, hours, **over):
    with session_scope() as s:
        site_id = s.scalar(select(Site.id).where(Site.key == site))
        s.add(Offer(**{"site_id": site_id, "site_product_id": pid, "url": f"https://{site}.test/{pid}",
                       "title_raw": f"Widget {site} {pid}", "price_min": 5.0, "price_usd": 5.0,
                       "currency": "USD", "last_seen": ago(hours), **over}))


def offer(site, pid):
    with session_scope() as s:
        return s.scalar(select(Offer).join(Site).where(Site.key == site, Offer.site_product_id == pid))


def reset():
    with session_scope() as s:
        for o in s.scalars(select(Offer)).all():
            s.delete(o)
    ASKED.clear()
    LOG.lines.clear()


class Log(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.lines = []

    def emit(self, record):
        self.lines.append((record.levelname, record.getMessage()))


LOG = Log()
ASKED: list[tuple[str, str]] = []


class Fake(SiteAdapter):
    """A site whose product pages do what `pages` says."""

    pages: dict = {}
    search_only: set = set()

    @property
    def can_refresh(self):
        return self.key not in self.search_only

    broken = ""

    def __init__(self, key, cfg):
        if key == self.broken:
            raise RuntimeError("bad settings")
        self.key = key
        super().__init__(cfg)

    def search(self, keyword, max_pages=None):
        return iter(())

    def fetch_detail(self, raw):
        ASKED.append((self.key, raw.site_product_id))
        return self.pages[self.key](raw)


def priced(raw):
    raw.price_min = 9.0
    return raw


def blocked(raw):
    url = WALL.format(raw.site_product_id)
    raise BlockedError(f"redirected to challenge/login: {url}", None, url)


def refresh(pages, sites=None, limit=500, site_keys=None):
    Fake.pages = pages
    cfg = CrawlConfig({"sites": sites or {}})
    real = ingest.get_adapter, ingest.load_crawl_config
    ingest.get_adapter = lambda key, c=None: Fake(key, cfg)
    ingest.load_crawl_config = lambda: cfg
    try:
        return ingest.refresh_prices(site_keys, limit=limit)
    finally:
        ingest.get_adapter, ingest.load_crawl_config = real


class FakeApi:
    """The official API: knows the products in `known`, plays `errors` first."""

    def __init__(self, known, errors=()):
        self.known, self.errors, self.calls = known, list(errors), []

    def get(self, url, *, params=None, headers=None, referer=None, expect_json=False):
        import json

        self.calls.append(params)
        if self.errors:
            return Response(url=url, status=200, text=json.dumps({"error_response": self.errors.pop(0)}))
        found = [{"product_id": int(i), "product_title": f"Widget {i}", "target_sale_price": self.known[i],
                  "target_sale_price_currency": "USD", "product_detail_url": f"https://www.aliexpress.com/item/{i}.html"}
                 for i in params["product_ids"].split(",") if i in self.known]
        result = ({"resp_code": 200, "result": {"products": {"product": found}}} if found
                  else {"resp_code": 405, "resp_msg": "The result is empty"})
        return Response(url=url, status=200, text=json.dumps(
            {"aliexpress_affiliate_productdetail_get_response": {"resp_result": result}}))

    def close(self):
        pass


def main() -> int:
    init_db()
    logging.getLogger("shoppinghub").addHandler(LOG)
    logging.getLogger("shoppinghub").setLevel(logging.INFO)

    print("\na site that blocks does not hold up the others")
    for n in range(20):
        add("aliexpress", f"a{n}", 1000 - n)
    for n in range(4):
        add("dhgate", f"d{n}", 100 - n)
    before = offer("aliexpress", "a0").last_seen
    stats = refresh({"aliexpress": blocked, "dhgate": priced}, limit=10)
    check("the healthy site is refreshed", [offer("dhgate", f"d{n}").price_usd for n in range(4)], [9.0] * 4)
    check("a blocked site is left alone after five blocks in a row",
          [p for k, p in ASKED if k == "aliexpress"], [f"a{n}" for n in range(5)])
    check("counted", (stats.updated, stats.errors, stats.skipped), (4, 5, 1))
    a0 = offer("aliexpress", "a0")
    check("a failed offer keeps its price", (a0.price_usd, a0.is_active), (5.0, True))
    check("and is not called seen, so it can still be retired", a0.last_seen, before)
    ASKED.clear()
    refresh({"aliexpress": blocked, "dhgate": priced}, limit=10)
    check("the next run goes on with offers that were not tried", [p for _, p in ASKED], [f"a{n}" for n in range(5, 10)])

    print("\nthe log says why")
    warned = [m for level, m in LOG.lines if level == "WARNING" and "aliexpress" in m]
    check("one warning per run for the site", len(warned), 2)
    check("with a count and the reason", "5x BlockedError: redirected to challenge/login" in (warned or [""])[0])
    check("and how many were not asked", "1 not asked" in (warned or [""])[0])
    check("without the token from the address", any("SECRETTOKEN" in m for _, m in LOG.lines), False)

    print("\na block now and then does not stop the site")
    reset()
    for n in range(12):
        add("dhgate", f"d{n:02}", 100 - n)
    stats = refresh({"dhgate": lambda r: priced(r) if int(r.site_product_id[1:]) % 4 == 3 else blocked(r)})
    check("all were asked", (len(ASKED), stats.updated, stats.errors), (12, 3, 9))

    print("\na site that is down")
    def down(raw):
        raise FetchError(f"giving up on {raw.url}: timed out", None, raw.url)

    def browser_timeout(raw):
        raise TimeoutError("Page.goto: Timeout 45000ms exceeded")

    def gone(raw):
        raise FetchError(f"giving up on {raw.url}: HTTP 404", 404, raw.url)
    for label, page, want in (("is left alone too, each try can take a minute", down, 5),
                              ("also when it is a browser that waits", browser_timeout, 5),
                              ("but listings that are gone do not stop the site", gone, 8),
                              ("nor do pages without a price", lambda raw: raw, 8)):
        reset()
        for n in range(8):
            add("dhgate", f"d{n}", 100 - n)
        refresh({"dhgate": page})
        check(label, len(ASKED), want)

    print("\nplaces a site does not use go to the others")
    reset()
    for n in range(20):
        add("dhgate", f"d{n:02}", 1000 - n)
        add("banggood", f"b{n:02}", 100 - n)
    stats = refresh({"dhgate": blocked, "banggood": priced}, limit=20)
    check("a blocked site's places are used", (stats.updated, stats.errors), (15, 5))
    check("each offer is asked once", len(ASKED), len(set(ASKED)))
    check("and never more than the limit", len(ASKED), 20)
    reset()
    for n in range(20):
        add("dhgate", f"d{n:02}", 1000 - n)
        add("banggood", f"b{n:02}", 100 - n)
    stats = refresh({"dhgate": lambda raw: raw, "banggood": priced}, limit=30)
    check("a site whose pages show no price at all is left after ten", (stats.updated, stats.errors), (20, 10))
    reset()
    for n in range(15):
        add("dhgate", f"d{n:02}", 1000 - n)
    refresh({"dhgate": lambda raw: priced(raw) if raw.site_product_id == "d00" else raw})
    check("but not when one page did", len(ASKED), 15)

    print("\na site whose prices only a search shows")
    reset()
    add("bestbuy", "b", 1000)
    add("dhgate", "d", 100)
    Fake.search_only = {"bestbuy"}
    stats = refresh({"bestbuy": lambda raw: raw, "dhgate": priced}, limit=1)
    Fake.search_only = set()
    check("takes no place and is no error", (ASKED, stats.errors), ([("dhgate", "d")], 0))
    check("the log names it", any("bestbuy" in m and "search" in m for _, m in LOG.lines))

    reset()
    add("bestbuy", "b", 1000)
    add("dhgate", "d", 100)
    Fake.broken = "bestbuy"
    stats = refresh({"bestbuy": priced, "dhgate": priced})
    Fake.broken = ""
    check("a site that does not start does not stop the others", stats.updated, 1)

    class NoPages(SiteAdapter):
        key = "x"

        def search(self, keyword, max_pages=None):
            return iter(())

    empty = CrawlConfig({"sites": {}})
    check("a site without product pages", NoPages(empty).can_refresh, False)
    check("sites without a recipe for the product page",
          [get_adapter(k, empty).can_refresh for k in ("bestbuy", "lcsc", "octopart", "buckydrop", "dhgate", "banggood")],
          [False] * 4 + [True] * 2)
    check("aliexpress asks its API", get_adapter("aliexpress", empty).can_refresh)
    os.environ["CN_PROVIDER_PRESET"] = "usfans"
    get_settings.cache_clear()
    by_agent = CrawlConfig({"sites": {k: {"driver": "provider"} for k in ("1688", "taobao", "tmall")}})
    check("an agent that renames items on every search",
          [get_adapter(k, by_agent).can_refresh for k in ("1688", "taobao", "tmall")], [True, False, False])
    del os.environ["CN_PROVIDER_PRESET"]
    get_settings.cache_clear()
    check("in a browser only 1688 pages are read for a price",
          [get_adapter(k, empty).can_refresh for k in ("1688", "taobao", "tmall")], [True, False, False])

    print("\na disabled site is not asked")
    reset()
    add("alibaba", "x", 1000)
    add("dhgate", "d", 100)
    off = {"alibaba": {"enabled": False}}
    refresh({"alibaba": priced, "dhgate": priced}, off, limit=1)
    check("and takes no place in the limit", ASKED, [("dhgate", "d")])
    refresh({"alibaba": priced}, off, site_keys=["alibaba"])
    check("unless it is named, as with a crawl", ASKED[-1], ("alibaba", "x"))

    print("\na result without a price")
    reset()
    add("greetbuy", "g", 100)
    stats = refresh({"greetbuy": lambda raw: raw})
    check("keeps the price and is an error", (offer("greetbuy", "g").price_usd, stats.updated, stats.errors), (5.0, 0, 1))
    check("the log says so", any("no price" in m for _, m in LOG.lines))

    print("\nwhat the new result does not say stays")
    reset()
    add("dhgate", "d", 100, moq=10, moq_unit="lot", seller_name="Good Shop", seller_url="https://s.test", rating=4.5,
        orders_count=70, review_count=8, mpn="AB-1234", shipping_note_raw="ships in 3 days", in_stock=False)

    def newer(raw):
        raw.price_min, raw.rating = 9.0, 4.9
        return raw
    refresh({"dhgate": newer})
    d = offer("dhgate", "d")
    check("order terms and seller", (d.moq, d.moq_unit, d.seller_name, d.seller_url), (10, "lot", "Good Shop", "https://s.test"))
    check("orders, reviews, part number, shipping", (d.orders_count, d.review_count, d.mpn, d.shipping_note_raw),
          (70, 8, "AB-1234", "ships in 3 days"))
    check("title", d.title_raw, "Widget dhgate d")
    check("what it does say is taken", (d.price_usd, d.rating, d.in_stock, d.landed_cost_usd), (9.0, 4.9, True, 90.0))

    print("\na page that does not name its currency")
    reset()
    add("dhgate", "d", 100, currency="EUR")
    seen = []
    refresh({"dhgate": lambda raw: seen.append(raw.currency) or priced(raw)})
    check("the stored one is used, not USD", (seen, offer("dhgate", "d").currency), (["EUR"], "EUR"))

    print("\nthe real adapters say why a page failed")
    for key in ("dhgate", "ebay", "geekbuying", "madeinchina", "banggood", "chinavasion", "1688"):
        reset()
        for n in range(7):
            add(key, f"r{n}", 100 - n)
        asked = []

        def wall(url, **kw):
            asked.append(url)
            raise BlockedError("anti-bot challenge served", None, url)
        cfg = CrawlConfig({"sites": {key: {"detail_driver": "browser"} if key == "1688" else {}}})
        real = ingest.get_adapter, ingest.load_crawl_config

        def walled(k, c=None):
            a = get_adapter(k, cfg)
            a.fetch_html = wall
            a._fetcher = a._browser = SimpleNamespace(get=wall, get_html=wall, close=lambda: None)
            return a
        ingest.get_adapter, ingest.load_crawl_config = walled, lambda: cfg
        try:
            stats = ingest.refresh_prices()
        finally:
            ingest.get_adapter, ingest.load_crawl_config = real
        check(f"{key}: stops after five blocks and logs them",
              (len(asked), stats.errors, any("5x BlockedError: anti-bot" in m for _, m in LOG.lines)), (5, 5, True))

    print("\none failed save")
    reset()
    for n in range(4):
        add("dhgate", f"d{n}", 100 - n)
    real = ingest.rebuild_product

    def failing(session, product):
        if "d1" in (product.title_en or ""):
            session.add(Offer(site_id=1, site_product_id=None))
            session.flush()
        return real(session, product)
    ingest.rebuild_product = failing
    try:
        stats = refresh({"dhgate": priced})
    finally:
        ingest.rebuild_product = real
    check("does not take the others with it", [offer("dhgate", f"d{n}").price_usd for n in range(4)], [9.0, 5.0, 9.0, 9.0])
    check("and is counted", (stats.updated, stats.errors), (3, 1))

    print("\nAliExpress is asked by number through the official API")
    waits = []
    aliexpress.time.sleep, real_sleep = waits.append, aliexpress.time.sleep
    try:
        def ask(ids, api):
            a = AliExpressAdapter(CrawlConfig({}))
            a._fetcher = api
            a.fetch_detail = lambda raw: blocked(raw)
            return {raw.site_product_id: got for raw, got in a.refresh_many(
                [RawOffer("aliexpress", i, f"https://x.test/{i}", "") for i in ids])}

        ids = [str(1000 + n) for n in range(60)]
        api = FakeApi({i: "6.17" for i in ids if i != "1003"})
        got = ask(ids, api)
        check("50 in one call", [len(c["product_ids"].split(",")) for c in api.calls], [50, 10])
        check("priced", (got["1000"].price_min, got["1000"].currency, got["1059"].price_min), (6.17, "USD", 6.17))
        check("a product it does not return is a failure", "not in the API answer" in str(got["1003"]))
        check("every offer has an answer", len(got), 60)
        got = ask(["1"], FakeApi({}))
        check("so is an answer with no product at all", "not in the API answer" in str(got["1"]))
        limit = {"code": "ApiCallLimit", "msg": "Api access frequency exceeds the limit"}
        got = ask(["1"], FakeApi({"1": "2.50"}, [limit, limit]))
        check("too many calls: it waits and asks again", (got["1"].price_min, len(waits)), (2.5, 2))
        got = ask(["1"], FakeApi({"1": "2.50"}, [limit] * 9))
        check("but not for ever, and gives that reason", "ApiCallLimit" in str(got["1"]))
        api = FakeApi({"1": "2.50"}, [{"code": "IllegalAccess", "msg": "bad sign"}])
        got = ask(["1"], api)
        check("another refusal is not repeated", ("IllegalAccess" in str(got["1"]), len(api.calls)), (True, 1))
        os.environ["ALIEXPRESS_APP_KEY"] = ""
        get_settings.cache_clear()
        got = ask(["1"], FakeApi({"1": "2.50"}))
        check("without keys it reads the page, as before", type(got["1"]), BlockedError)
    finally:
        aliexpress.time.sleep = real_sleep

    print("\n" + "=" * 62)
    if FAILS:
        print(f"{len(FAILS)} FAILURES")
        for f in FAILS:
            print("  - " + f)
        return 1
    print("price refresh OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
