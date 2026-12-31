"""Reads the product feed of Spider-Hub, a self-hosted web scraper.

An importer, not a site adapter: an adapter searches a shop by keyword, while the feed
is a shop's whole catalog, already collected. Each Spider-Hub site becomes a site here
and its products go through the normal ``ingest_offer``, so matching, currency, price
history and pictures work as for any other site.

Once an hour, or on "Import now":

* Ask which sites the key may read, and compare each one's run, save time and mapping
  number with what was read last. *Different* counts, not *higher*: a held run that is
  accepted later keeps its old number.
* When they differ, read the full list. The list of changes would miss a field that was
  read for the first time.
* Keep all pages in memory until the last one is there. When a new run lands in between,
  start again, so half of one run is never mixed with half of another.
* An item leaves when the feed marks it gone, or when no run has found it for
  ``MAX_AGE_DAYS``. Shops collected by search words never mark anything gone. An item is
  never removed because Spider-Hub does not answer.
* A shop can be crawled here too. As long as it is, a listing that the crawl has is left
  out of the import and counted. Once the shop is turned off here, the import takes such
  offers over, so product, price history and pictures go on.

The key goes into a header and nowhere else. Error texts are our own, because a text from
the HTTP library can repeat what was sent.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import re
import threading
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import unquote, urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings, load_crawl_config
from ..db.models import (
    CanonicalProduct, FeedSource, Image, Offer, OfferSpec, OfferVariant, PriceTier, Site,
)
from ..db.search import index_product
from ..db.session import session_scope
from ..scrapers.base import RawOffer
from ..scrapers.registry import ADAPTERS
from .categories import recount_categories
from .ingest import (
    IngestContext, IngestStats, _finish_run, _recount_suppliers, _start_run, ingest_offer,
)
from .images import _upgrade_url
from .matching import rebuild_product

log = logging.getLogger(__name__)

MAX_AGE_DAYS = 30
PAGE_SIZE = 500
TRIES = 3
BATCH = 20  # Pictures of so many products are downloaded at a time.
TRANSPORT: Optional[httpx.BaseTransport] = None  # Tests put a fake Spider-Hub here.

_lock = threading.Lock()


class FeedError(Exception):
    """Its text is shown to the user, so it never holds anything that was sent."""


@dataclass
class ImportResult:
    imported: list[str] = field(default_factory=list)
    error: Optional[str] = None
    busy: bool = False


# The outcome of the last check, for the Admin page. Per site it is in the database.
last_check: Optional[tuple[dt.datetime, Optional[str]]] = None


# ------------------------------------------------------------------- settings


def _settings() -> tuple[str, str]:
    s = get_settings()
    return s.spiderhub_url.strip().rstrip("/"), s.spiderhub_app_key.strip()


def configured() -> bool:
    return all(_settings())


def _connection() -> tuple[str, str]:
    url, key = _settings()
    if not url or not key:
        raise FeedError("The address or the key of Spider-Hub is not set.")
    try:
        parts = urlsplit(url)
        ok = parts.scheme in ("http", "https") and parts.hostname and not (parts.username or parts.password)
    except ValueError:
        ok = False
    if not ok:
        raise FeedError("The address of Spider-Hub must look like http://host:8788, without a user name.")
    if not (key.isascii() and key.isprintable()):
        raise FeedError("The key of Spider-Hub has characters that do not belong in a key.")
    return url, key


def connection_info() -> dict:
    """For the Admin page: whether the key is set, never the key."""
    url, key = _settings()
    try:
        _connection()
        problem = None
    except FeedError as e:
        problem, url = str(e), ""  # An address that is refused can hold a password.
    return {"url": url, "url_set": bool(_settings()[0]), "key_set": bool(key), "configured": configured(), "problem": problem,
            "running": _lock.locked(), "checked": last_check[0] if last_check else None,
            "error": last_check[1] if last_check else None}


# -------------------------------------------------------------------- reading


def _get(client: httpx.Client, path: str, **params) -> dict:
    # "from None": the error of the library holds the request, and with it the key.
    try:
        answer = client.get(path, params=params)
    except (httpx.HTTPError, httpx.InvalidURL):
        raise FeedError("Spider-Hub could not be reached.") from None
    if answer.status_code == 401:
        raise FeedError("Spider-Hub did not accept the key.")
    if answer.status_code != 200:
        raise FeedError(f"Spider-Hub answered with HTTP {answer.status_code}.")
    try:
        data = answer.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise FeedError("This address is not the data API of Spider-Hub. It has its own port, normally 8788.")
    return data


def _mark(answer: dict) -> tuple:
    return answer.get("run"), answer.get("saved"), answer.get("mapping")


def _read_all(client: httpx.Client, feed_id: str) -> tuple[tuple, list[dict]]:
    """Every product of a site, all from the same run."""
    for _ in range(TRIES):
        products: list[dict] = []
        mark, after = None, 0
        while True:
            page = _get(client, f"/v1/feed/{feed_id}/products", after=after, limit=PAGE_SIZE)
            mark = mark or _mark(page)
            if _mark(page) != mark:
                break  # A new run landed. Start again.
            products += page.get("products") or []
            following = page.get("next")
            if following is None:
                return mark, products
            if not isinstance(following, int) or following <= after:
                raise FeedError("Spider-Hub sent pages in an order that makes no sense.")
            after = following
    raise FeedError("Spider-Hub saved new runs while its list was read. The next check tries again.")


# ------------------------------------------------------------------- products


def _text(value: Any) -> Optional[str]:
    return (value.strip() or None) if isinstance(value, str) else None


def _web(value: Any) -> Optional[str]:
    text = _text(value)
    return text if text and text.lower().startswith(("http://", "https://")) else None


def _time(value: Any) -> dt.datetime:
    now = dt.datetime.now(dt.timezone.utc)
    try:
        return min(now, dt.datetime.fromtimestamp(value, dt.timezone.utc))
    except (TypeError, ValueError, OverflowError, OSError):
        return now


def _price(product: dict) -> tuple[Optional[float], Optional[str]]:
    """Price and currency, or nothing. A price without a currency would be read as dollars, so it is no price."""
    price, currency = product.get("price"), _text(product.get("currency"))
    usable = (isinstance(price, (int, float)) and not isinstance(price, bool)
              and math.isfinite(price) and price > 0 and currency)
    return (float(price), currency) if usable else (None, None)


# What a shop's fields are called in the feed, and here.
_FIELDS = {"brand": "brand", "part_number": "mpn", "barcode": "gtin", "category": "raw_category_path",
           "description": "description_raw", "other": "specs"}


def _collected(products: list[dict]) -> set[str]:
    """The fields that are collected of this shop at all: any product has them."""
    return {name for name in _FIELDS if any(product.get(name) for product in products)}


def _taken_over(offer: Optional[Offer]) -> bool:
    return bool(offer is not None and (offer.raw_payload or {}).get("taken_over"))


def _raw_offer(product: dict, site_key: str, home: str, known: Optional[Offer],
               collected: set[str]) -> Optional[RawOffer]:
    title = _text(product.get("title")) or (known.title_raw if known else None)
    if not title:
        return None
    price, currency = _price(product)
    stock = product.get("stock")
    if not isinstance(stock, bool):  # Unknown: what was known last, or in stock as on every other site.
        stock = known.in_stock if known else True
    picture = _web(product.get("picture"))
    raw = RawOffer(
        site_key=site_key, site_product_id=str(product["id"]), url=_web(product.get("url")) or home,
        title=title, price_min=price, currency=currency or "USD", in_stock=stock,
        brand=_text(product.get("brand")), mpn=_text(product.get("part_number")),
        gtin=_text(product.get("barcode")), category_path=_text(product.get("category")),
        description=_text(product.get("description")), image_urls=[picture] if picture else [],
        seen_at=_time(product.get("last_seen")),
        raw={"sku": sku} if (sku := _text(product.get("sku"))) else {},
    )
    for name, value in (product.get("other") or {}).items():
        raw.add_spec(name, _text(value) or "")
    if known is not None:
        # The feed has no place for these, so it cannot say that they are gone.
        for name in ("moq", "moq_unit", "lead_time_days", "shipping_free", "shipping_from", "seller_name", "seller_url",
                     "seller_years", "is_verified_supplier", "rating", "review_count", "orders_count"):
            setattr(raw, name, getattr(known, name))
        raw.shipping_note, raw.fees_note = known.shipping_note_raw, known.fees_note_raw
    if _taken_over(known):
        raw.raw["taken_over"] = known.raw_payload["taken_over"]
        raw.model = known.model
        for name in {"brand", "part_number", "barcode"} - collected:
            setattr(raw, _FIELDS[name], getattr(known, _FIELDS[name]))
    return raw


def _forget_removed(session: Session, offer: Offer, raw: RawOffer, collected: set[str]) -> None:
    """The ingest keeps an old text when a listing has none, because a search card often leaves it out.
    The feed is always complete, so what it does not have is not there any more. Except what our own crawl
    found before the feed took over, when the feed does not collect that field of any product."""
    keep = set(_FIELDS) - collected if _taken_over(offer) else set()
    if not raw.description and "description" not in keep:
        offer.description_raw = offer.description_en = None
    if not raw.category_path and "category" not in keep:
        offer.raw_category_path = None
    if not raw.specs and "other" not in keep:
        session.execute(OfferSpec.__table__.delete().where(OfferSpec.offer_id == offer.id))


def _retire(session: Session, offers: list[Offer]) -> None:
    """Take offers out and recalculate their products. Saving them would make them active again."""
    for offer in offers:
        offer.is_active = False
    session.flush()
    for cid in {o.canonical_id for o in offers if o.canonical_id}:
        product = session.get(CanonicalProduct, cid)
        if product is not None:
            rebuild_product(session, product)
            index_product(session, product)


def _known(session: Session, site_id: int, product: dict) -> Optional[Offer]:
    return session.scalar(select(Offer).where(
        Offer.site_id == site_id, Offer.site_product_id == str(product.get("id"))))


def _load_pictures(ctx: IngestContext, site_id: int, twins: "_Twins", products: list[dict]) -> None:
    """Download what is missing before the writes begin, because nothing else can write during one."""
    session, wanted = ctx.session, {}
    for product in products:
        url = _upgrade_url(_web(product.get("picture")))
        if not url or product.get("gone"):
            continue
        offer = _known(session, site_id, product) or twins.find(product)
        if offer is not None and (twins.wait(offer) or session.scalar(
                select(Image.id).where(Image.offer_id == offer.id, Image.src_url == url).limit(1))):
            continue
        wanted[url] = _web(product.get("url"))
    session.commit()
    ctx.images.prefetch(wanted)


def _take_over(session: Session, offer: Offer, site_id: int, product: dict) -> None:
    """Make an offer of our own crawl the feed's. Its product, history and pictures stay with it."""
    offer.raw_payload = {"taken_over": offer.site.key}
    offer.site_id, offer.site_product_id = site_id, str(product["id"])
    # The feed has one price. Old prices per quantity or variant would win over it.
    for table in (PriceTier, OfferVariant):
        session.execute(table.__table__.delete().where(table.offer_id == offer.id))
    offer.variant_count = 0
    session.flush()
    session.expire(offer, ["site", "tiers", "variants"])


def _save(site_key: str, home: str, products: list[dict], oldest: dt.datetime) -> tuple[IngestStats, int, int]:
    """Save a full list. Returns the counts, how many offers have no usable price, and how many listings
    wait because our own crawl has them."""
    stats, no_price, waiting = IngestStats(), 0, 0
    collected = _collected(products)
    with session_scope() as session:
        ctx = IngestContext(session, load_crawl_config())
        site_id = ctx.site(site_key).id
        twins = _Twins(session, home, products)
        try:
            for n, product in enumerate(products):
                if n % BATCH == 0:
                    _load_pictures(ctx, site_id, twins, products[n:n + BATCH])
                stats.seen += 1
                try:
                    known, twin = _known(session, site_id, product), twins.find(product)
                    if product.get("gone") or _time(product.get("last_seen")) < oldest:
                        leaving = [known] if known is not None and known.is_active else []
                        if twin is not None and twin.is_active and not twins.crawled \
                                and twin.last_seen <= _time(product.get("gone") or product.get("last_seen")):
                            leaving.append(twin)
                        if leaving:
                            _retire(session, leaving)
                            session.commit()
                        continue
                    unpriced = _price(product)[0] is None
                    if twin is not None and (twins.wait(twin) or (twin.is_active and twin.price_usd and unpriced)):
                        # Our own offer stays: the crawl still updates it, or the feed would only blank its price.
                        waiting += twins.wait(twin)
                        no_price += unpriced
                        if known is not None and known.is_active:
                            _retire(session, [known])
                            session.commit()
                        continue
                    if twin is not None and known is None:
                        _take_over(session, twin, site_id, product)
                        known = twin
                    elif twin is not None and twin.is_active and not twins.crawled:
                        _retire(session, [twin])  # Both had it for a while.
                    raw = _raw_offer(product, site_key, home, known, collected)
                    if raw is None:
                        stats.skipped += 1
                        continue
                    if known is not None:
                        _forget_removed(session, known, raw, collected)
                    ingest_offer(ctx, raw)
                    # One at a time: nothing else can write to the database until the commit.
                    session.commit()
                    no_price += raw.price_min is None
                    if known is None:
                        stats.new += 1
                    else:
                        stats.updated += 1
                except Exception as e:
                    session.rollback()
                    stats.errors += 1
                    log.warning("[%s] one product was not saved: %s", site_key, type(e).__name__)
            # Items that are not even in the list go by the same age.
            _retire(session, list(session.scalars(select(Offer).where(
                Offer.site_id == site_id, Offer.is_active.is_(True), Offer.last_seen < oldest)).all()))
            recount_categories(session)
            _recount_suppliers(session)
        finally:
            ctx.close()
    return stats, no_price, waiting


# --------------------------------------------------------------------- import


def _import_site(client: httpx.Client, listed: dict) -> bool:
    """Bring one site up to date. True when something was read."""
    feed_id = str(listed["id"])
    now = dt.datetime.now(dt.timezone.utc)
    name, home = (_text(listed.get("name")) or feed_id)[:120], _web(listed.get("url")) or ""
    with session_scope() as session:
        source = session.scalar(select(FeedSource).where(FeedSource.feed_id == feed_id))
        if source is None:
            source = FeedSource(feed_id=feed_id)
            session.add(source)
        source.name, source.url, source.listed = name, home[:255], True
        # After a long silence the normal 30-day rule may have retired everything.
        silent = source.last_ok_at is not None and now - source.last_ok_at > dt.timedelta(days=MAX_AGE_DAYS)
        if listed.get("run") is not None:
            site = session.scalar(select(Site).where(Site.key == source.site_key))
            if site is None:
                site = Site(key=source.site_key)
                session.add(site)
            site.name, site.base_url = name, home[:255]
        own, crawled = _own_site(session, home)
        if own is not None and listed.get("run") is not None:
            site.needs_agent, site.is_wholesale, site.is_baseline = own.needs_agent, own.is_wholesale, own.is_baseline
        take_over = bool(source.waiting) and not crawled
        current = (source.run, source.saved, source.mapping) == _mark(listed)
        if listed.get("run") is None or (current and not silent and not source.failed and not take_over):
            source.last_ok_at, source.error = now, None
            return False
        site_key = source.site_key

    mark, products = _read_all(client, feed_id)
    run_id = _start_run(site_key, "feed", f"Spider-Hub run {mark[0]}")
    try:
        stats, no_price, waiting = _save(site_key, home, products, _time(mark[1]) - dt.timedelta(days=MAX_AGE_DAYS))
    except Exception as e:
        log.error("[%s] import failed: %s", site_key, type(e).__name__)
        _finish_run(run_id, False, IngestStats(), "The products could not be saved.")
        raise FeedError("The products could not be saved. The next check tries again.") from None
    _finish_run(run_id, not stats.errors, stats, f"{stats.errors} products could not be saved." if stats.errors else None)
    log.info("[%s] %s: %s, without a price: %s, waiting: %s", site_key, name, stats, no_price, waiting)
    with session_scope() as session:
        source = session.scalar(select(FeedSource).where(FeedSource.feed_id == feed_id))
        source.run, source.saved, source.mapping = mark
        source.last_ok_at, source.error = dt.datetime.now(dt.timezone.utc), None
        source.no_price, source.failed, source.waiting = no_price, stats.errors, waiting
    return True


def _note_error(message: str, feed_id: Optional[str] = None) -> None:
    with session_scope() as session:
        for source in session.scalars(select(FeedSource)).all():
            if feed_id in (None, source.feed_id):
                source.error = message


def _import_all(result: ImportResult) -> None:
    url, key = _connection()
    # No redirects: the key would go along. No proxy from the environment: this is a machine on the LAN.
    with httpx.Client(base_url=url, headers={"Authorization": f"Bearer {key}"}, timeout=60, follow_redirects=False,
                      trust_env=False, transport=TRANSPORT) as client:
        try:
            listed = _get(client, "/v1/feed").get("sites")
            if not isinstance(listed, list):
                raise FeedError("This address is not the data API of Spider-Hub. It has its own port, normally 8788.")
        except FeedError as e:
            _note_error(str(e))
            raise
        ids = {str(one["id"]) for one in listed}
        with session_scope() as session:
            for source in session.scalars(select(FeedSource)).all():
                source.listed = source.feed_id in ids
                if not source.listed:
                    source.error = None  # From an earlier check. That it is not listed says more.
        for one in listed:
            try:
                if _import_site(client, one):
                    result.imported.append(str(one.get("name") or one["id"]))
            except FeedError as e:
                _note_error(str(e), str(one["id"]))
                result.error = str(e)


def import_feed() -> ImportResult:
    """Look for new runs and read them. One at a time: a second call returns at once."""
    global last_check
    if not _lock.acquire(blocking=False):
        return ImportResult(busy=True)
    result = ImportResult()
    try:
        try:
            _import_all(result)
        except FeedError as e:
            result.error = str(e)
        except Exception as e:
            log.error("Spider-Hub import failed: %s", type(e).__name__)
            result.error = "The import failed. The next check tries again."
        if result.imported:
            from .watch import check_watches

            with session_scope() as session:
                check_watches(session)
        last_check = dt.datetime.now(dt.timezone.utc), result.error
    finally:
        _lock.release()
    return result


def start_import() -> bool:
    """Import in the background. False when one is running."""
    if _lock.locked():
        return False
    threading.Thread(target=import_feed, name="spider-feed", daemon=True).start()
    return True


# -------------------------------------------------------------- the same shop


def _shop_word(url: str) -> Optional[str]:
    """"aliexpress" of www.aliexpress.us: shops have many country addresses."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return None
    parts = host.split(".")
    if len(parts) < 2 or parts[-1].isdigit():
        return None
    short = len(parts) > 2 and parts[-2] in ("co", "com", "net", "org", "gov", "edu", "ac")  # co.uk, com.au
    return parts[-3 if short else -2]


def _own_site(session: Session, url: str) -> tuple[Optional[Site], bool]:
    """The site here that is the same shop, and whether this app crawls it."""
    word = _shop_word(url)
    if word is None:
        return None, False
    cfg = load_crawl_config()
    same = [site for site in session.scalars(select(Site).where(Site.key.in_(ADAPTERS)).order_by(Site.id))
            if _shop_word(site.base_url) == word]
    crawled = [site for site in same if cfg.site(site.key).get("enabled", True)]
    return (crawled or same or [None])[0], bool(crawled)


def also_crawled(session: Session, url: str) -> Optional[str]:
    """The name of a site that this app crawls itself and that is the same shop."""
    site, crawled = _own_site(session, url)
    return site.name if crawled else None


def _listing_keys(url: Optional[str], number: Optional[str] = None) -> set[str]:
    """What tells a listing apart in its address: the path, and the shop's number at its end.

    Country, language and title change the path but not the number. With ``number``, the id our own crawl
    uses, digits count only when that id ends with them: others are part of a title.
    """
    try:
        path = unquote(urlsplit(url or "").path).strip("/").lower()
    except ValueError:
        return set()
    if not path:
        return set()
    keys = {"path " + path}
    digits = re.findall(r"\d{6,}", path.rsplit("/", 1)[-1])
    if digits and (number is None or number.endswith(digits[-1])):
        n = int(digits[-1])
        if _shop_word(url) == "aliexpress" and 2**51 < n < 2**52:
            n -= 2**51  # For visitors from the US AliExpress adds this to every number.
        keys.add(f"number {n}")
    return keys


class _Twins:
    """Finds the offer of our own crawl that is the same listing as a product of the feed.

    An address that fits two listings, here or in the feed, is not used: then the product is a new offer.
    """

    def __init__(self, session: Session, home: str, products: list[dict]):
        self.session = session
        own, self.crawled = _own_site(session, home)
        self._here: dict[str, Optional[int]] = {}
        self._feed = Counter(k for p in products if not p.get("gone") for k in _listing_keys(_web(p.get("url"))))
        self._site_id = own.id if own is not None else None
        if own is None:
            return
        for offer_id, url, number in session.execute(
                select(Offer.id, Offer.url, Offer.site_product_id).where(Offer.site_id == own.id)):
            for key in _listing_keys(url, number):
                self._here[key] = None if key in self._here else offer_id

    def find(self, product: dict) -> Optional[Offer]:
        if self._site_id is None:
            return None
        allowed = 0 if product.get("gone") else 1
        ids = {self._here.get(key) for key in _listing_keys(_web(product.get("url"))) if self._feed[key] <= allowed} - {None}
        offer = self.session.get(Offer, ids.pop()) if len(ids) == 1 else None
        return offer if offer is not None and offer.site_id == self._site_id else None  # Not one that moved already.

    def wait(self, offer: Offer) -> bool:
        return self.crawled and offer.is_active and offer.site_id == self._site_id
