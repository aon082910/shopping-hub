"""The crawl -> normalize -> translate -> match -> publish pipeline.

One raw listing goes through:

    RawOffer (adapter)
      -> upsert Offer            (dedupe on site + site_product_id)
      -> normalize prices to USD (FX), compute landed cost
      -> download images         (content-addressed, perceptual-hashed)
      -> translate to English    (cached; only new strings cost anything)
      -> match to a CanonicalProduct
      -> rebuild the product     (merged specs, price rollups, primary image)
      -> reindex for search

Everything is idempotent: re-running the same crawl updates rows in place, appends
one price-history point per change, and never duplicates a product.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from ..config import CrawlConfig, load_crawl_config
from ..db.models import (
    CanonicalProduct,
    CrawlRun,
    FeedSource,
    Image,
    Offer,
    OfferSpec,
    OfferVariant,
    Supplier,
    PriceHistory,
    PriceTier,
    Site,
)
from ..db.search import index_product
from ..db.session import session_scope
from ..scrapers import ADAPTERS, RawOffer, SiteAdapter, get_adapter
from ..scrapers.base import NotListed
from ..util.money import FxConverter
from ..util.text import find_gtin, normalize_gtin, normalize_spec_key, truncate
from .categories import Categorizer, recount_categories
from .images import ImageStore, _upgrade_url
from .matching import MatchEngine, rebuild_product
from .translate import Translator

log = logging.getLogger(__name__)


@dataclass
class IngestStats:
    seen: int = 0
    new: int = 0
    updated: int = 0
    skipped: int = 0
    errors: int = 0

    def __str__(self) -> str:
        return (
            f"seen={self.seen} new={self.new} updated={self.updated} "
            f"skipped={self.skipped} errors={self.errors}"
        )


class IngestContext:
    """Shared per-run services. Building these once per run rather than per offer
    matters: the FX table, category index and translation cache are all reused."""

    def __init__(self, session: Session, config: CrawlConfig | None = None):
        self.session = session
        self.config = config or load_crawl_config()
        self.fx = FxConverter.from_db(session)
        self.translator = Translator(session)
        self.images = ImageStore(session)
        self.matcher = MatchEngine(session, self.config)
        self.categorizer = Categorizer(session)
        self._sites: dict[str, Site] = {
            s.key: s for s in session.scalars(select(Site)).all()
        }

    def site(self, key: str) -> Site:
        site = self._sites.get(key)
        if site is None:
            raise KeyError(f"site {key!r} is not seeded; run init-db")
        return site

    def close(self) -> None:
        self.images.close()


# --------------------------------------------------------------------- one offer


def ingest_offer(ctx: IngestContext, raw: RawOffer, *, fetch_images: bool = True) -> Offer:
    session = ctx.session
    site = ctx.site(raw.site_key)

    offer = session.scalar(
        select(Offer).where(
            Offer.site_id == site.id, Offer.site_product_id == str(raw.site_product_id)
        )
    )
    is_new = offer is None
    if offer is None:
        offer = Offer(site_id=site.id, site_product_id=str(raw.site_product_id))
        session.add(offer)

    previous_price = offer.price_usd
    previous_landed = offer.landed_cost_usd

    _apply_raw(ctx, offer, raw, site)
    session.flush()  # need offer.id for specs/images

    if raw.specs:
        _replace_specs(session, offer, raw.specs)
    if raw.variants:
        _replace_variants(session, offer, raw.variants, ctx.fx)
        session.expire(offer, ["variants"])
    if raw.tiers:
        _replace_tiers(session, offer, raw.tiers, ctx.fx)
        # Tiers were inserted by offer_id, not through the relationship, so the
        # loaded collection is stale -- refresh before _recompute_costs reads it.
        session.expire(offer, ["tiers"])

    if fetch_images and raw.image_urls:
        ctx.images.ingest_many(
            raw.image_urls, offer_id=offer.id, referer=offer.url, limit=PICTURES
        )

    specs = list(session.scalars(select(OfferSpec).where(OfferSpec.offer_id == offer.id)).all())
    variants = list(
        session.scalars(select(OfferVariant).where(OfferVariant.offer_id == offer.id)).all()
    )
    ctx.translator.translate_offer(offer, specs, variants)
    for s in specs:
        s.key_norm = normalize_spec_key(s.key_en or s.key_raw)

    _harvest_identifiers(offer, specs)
    _upsert_supplier(session, offer, site)
    _recompute_costs(offer, ctx.fx)
    session.flush()

    if previous_price != offer.price_usd or previous_landed != offer.landed_cost_usd or is_new:
        session.add(
            PriceHistory(
                offer_id=offer.id,
                price_usd=offer.price_usd,
                landed_cost_usd=offer.landed_cost_usd,
                moq=offer.moq,
                in_stock=offer.in_stock,
            )
        )

    # --- attach to a canonical product ---------------------------------
    if offer.canonical_id is None:
        result = ctx.matcher.match(offer, specs)
        product = ctx.matcher.apply(offer, result)
    else:
        product = session.get(CanonicalProduct, offer.canonical_id)

    session.flush()
    if product is not None:
        rebuild_product(session, product)
        if product.category_id is None:
            category = ctx.categorizer.resolve(
                site_id=site.id,
                raw_path=offer.raw_category_path,
                title=product.title_en,
            )
            if category is not None:
                product.category_id = category.id
        session.flush()
        index_product(session, product)

    return offer


def _apply_raw(ctx: IngestContext, offer: Offer, raw: RawOffer, site: Site) -> None:
    now = dt.datetime.now(dt.timezone.utc)

    offer.url = raw.url[:1024]
    offer.title_raw = (raw.title or "")[:512]
    offer.currency = (raw.currency or site.home_currency or "USD").upper()
    # A zero or negative price is never real -- it comes from an adapter scraping
    # "$0", a "Save $0" badge, or an empty node. Left alone it would win every
    # cheapest-price comparison in the catalog and quietly poison the rollups, so
    # it is treated as "not extracted" rather than as a price.
    offer.price_min = raw.price_min if (raw.price_min or 0) > 0 else None
    offer.price_max = raw.price_max if (raw.price_max or 0) > 0 else None
    if offer.price_max is not None and offer.price_min is not None             and offer.price_max <= offer.price_min:
        offer.price_max = None
    offer.moq = max(1, int(raw.moq or 1))
    offer.moq_unit = raw.moq_unit or "piece"
    offer.lead_time_days = raw.lead_time_days

    offer.shipping_free = bool(raw.shipping_free)
    offer.shipping_from = truncate(raw.shipping_from, 80)
    offer.shipping_note_raw = truncate(raw.shipping_note, 512)
    offer.fees_note_raw = truncate(raw.fees_note, 512)
    if raw.shipping_cost is not None:
        offer.shipping_cost_usd = ctx.fx.to_usd(
            raw.shipping_cost, raw.shipping_currency or offer.currency
        )
    elif raw.shipping_free:
        offer.shipping_cost_usd = 0.0

    offer.brand = truncate(raw.brand, 120)
    offer.model = truncate(raw.model, 160)
    offer.mpn = truncate(raw.mpn, 160)
    offer.gtin = normalize_gtin(raw.gtin)

    offer.seller_name = truncate(raw.seller_name, 200)
    offer.seller_url = (raw.seller_url or None) and raw.seller_url[:1024]
    offer.seller_years = raw.seller_years
    offer.is_verified_supplier = bool(raw.is_verified_supplier)
    offer.rating = raw.rating
    offer.review_count = raw.review_count
    offer.orders_count = raw.orders_count

    if raw.description:
        offer.description_raw = raw.description[:20000]
    if raw.category_path:
        offer.raw_category_path = raw.category_path[:512]

    offer.in_stock = bool(raw.in_stock)
    offer.is_active = True
    offer.gone_since = None
    offer.last_seen = raw.seen_at or now
    if offer.first_seen is None:
        offer.first_seen = now
    if raw.detail_fetched:
        offer.detail_fetched_at = now
    if raw.raw:
        offer.raw_payload = raw.raw


def _replace_specs(session: Session, offer: Offer, raw_specs: Sequence) -> None:
    session.execute(
        OfferSpec.__table__.delete().where(OfferSpec.offer_id == offer.id)
    )
    seen: set[str] = set()
    for spec in raw_specs:
        key = (spec.key or "").strip()
        norm = normalize_spec_key(key)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        session.add(
            OfferSpec(
                offer_id=offer.id,
                key_raw=key[:200],
                key_norm=norm[:200],
                value_raw=(spec.value or "")[:1000],
                position=spec.position,
            )
        )


def _replace_tiers(session: Session, offer: Offer, raw_tiers: Sequence, fx: FxConverter) -> None:
    session.execute(PriceTier.__table__.delete().where(PriceTier.offer_id == offer.id))
    for tier in sorted(raw_tiers, key=lambda t: t.min_qty):
        session.add(
            PriceTier(
                offer_id=offer.id,
                min_qty=tier.min_qty,
                max_qty=tier.max_qty,
                price=tier.price,
                currency=tier.currency,
                price_usd=fx.to_usd(tier.price, tier.currency),
            )
        )


def _replace_variants(session: Session, offer: Offer, raw_variants, fx: FxConverter) -> None:
    session.execute(OfferVariant.__table__.delete().where(OfferVariant.offer_id == offer.id))
    seen: set[str] = set()
    for pos, v in enumerate(raw_variants):
        sku = (v.sku or v.name or "").strip()[:160]
        if not sku or sku in seen:
            continue
        seen.add(sku)
        currency = (v.currency or offer.currency or "USD").upper()
        session.add(
            OfferVariant(
                offer_id=offer.id,
                sku=sku,
                name_raw=(v.name or sku)[:300],
                attrs=dict(v.attrs or {}),
                price=v.price,
                currency=currency,
                price_usd=fx.to_usd(v.price, currency),
                stock=v.stock,
                in_stock=bool(v.in_stock),
                image_url=(v.image_url or None) and v.image_url[:1024],
                position=pos,
            )
        )
    offer.variant_count = len(seen)


def _upsert_supplier(session: Session, offer: Offer, site: Site) -> None:
    """Attach the offer to a Supplier row, creating it on first sight."""
    from ..util.text import clean

    name = clean(offer.seller_name or "")
    if not name:
        offer.supplier_id = None
        return

    norm = name.lower().strip()[:200]
    supplier = session.scalar(
        select(Supplier).where(Supplier.site_id == site.id, Supplier.name_norm == norm)
    )
    now = dt.datetime.now(dt.timezone.utc)
    if supplier is None:
        supplier = Supplier(
            site_id=site.id, name=name[:200], name_norm=norm,
            url=offer.seller_url, first_seen=now, last_seen=now,
        )
        session.add(supplier)
        session.flush()
    else:
        supplier.last_seen = now
        supplier.url = supplier.url or offer.seller_url

    # Best-known values win: a listing that omits the rating should not erase one
    # recorded from a listing that had it.
    supplier.years_active = offer.seller_years or supplier.years_active
    supplier.rating = offer.rating if offer.rating is not None else supplier.rating
    supplier.is_verified = supplier.is_verified or bool(offer.is_verified_supplier)
    supplier.country = supplier.country or offer.shipping_from
    offer.supplier_id = supplier.id


def _recount_suppliers(session: Session) -> None:
    from sqlalchemy import func as sa_func

    counts = dict(
        session.execute(
            select(Offer.supplier_id, sa_func.count(Offer.id))
            .where(Offer.supplier_id.is_not(None), Offer.is_active.is_(True))
            .group_by(Offer.supplier_id)
        ).all()
    )
    for supplier in session.scalars(select(Supplier)).all():
        supplier.offer_count = int(counts.get(supplier.id, 0) or 0)


def _harvest_identifiers(offer: Offer, specs: Iterable[OfferSpec]) -> None:
    """Pull brand/model/MPN/GTIN out of the spec table when the card didn't have them."""
    for s in specs:
        key = (s.key_norm or "").lower()
        val = (s.value_en or s.value_raw or "").strip()
        if not val:
            continue
        if key == "brand" and not offer.brand:
            offer.brand = val[:120]
        elif key == "model" and not offer.model:
            offer.model = val[:160]
            offer.mpn = offer.mpn or val[:160]
        elif key in ("upc", "ean", "gtin", "barcode") and not offer.gtin:
            offer.gtin = normalize_gtin(val)

    if not offer.gtin:
        offer.gtin = find_gtin(offer.title_en or offer.title_raw)


def _recompute_costs(offer: Offer, fx: FxConverter) -> None:
    """Unit price in USD, plus the landed cost of one minimum order.

    ``landed_cost_usd`` is the honest comparison number: a $0.90 item at MOQ 500
    is a $450 purchase, which is not competitive with a $6 single unit no matter
    what the unit price says.
    """
    offer.fx_rate = fx.rate_for(offer.currency)
    unit = offer.price_min

    # A listing with SKUs has no single price. Take the cheapest purchasable variant
    # as the headline and the dearest as the ceiling -- that is what the site itself
    # advertises, and it keeps the comparison honest about the spread within a listing.
    variant_prices = [v.price for v in offer.variants if v.price and v.in_stock]
    if variant_prices:
        unit = min(variant_prices)
        offer.price_min = unit
        offer.price_max = max(variant_prices) if len(set(variant_prices)) > 1 else None

    # If there's a tier ladder, the price you actually pay at MOQ is the tier
    # covering MOQ -- not the headline "as low as" price.
    if offer.tiers:
        applicable = [t for t in offer.tiers if t.min_qty <= (offer.moq or 1)]
        chosen = max(applicable, key=lambda t: t.min_qty) if applicable else offer.tiers[0]
        unit = chosen.price
        offer.currency = chosen.currency or offer.currency

    offer.price_usd = fx.to_usd(unit, offer.currency)

    if offer.price_usd is None:
        offer.landed_cost_usd = None
        return

    subtotal = offer.price_usd * max(1, offer.moq or 1)
    shipping = offer.shipping_cost_usd if offer.shipping_cost_usd is not None else 0.0

    # Duty is only included when you have configured a rate table (duty.yaml).
    # Off, duty_usd stays None and the UI says duty is excluded -- which is honest,
    # unlike quietly assuming zero. When an Easyship API token is configured and
    # this category has a known HTS line, that live call (including current
    # Section 301/trade-remedy surcharges no static table tracks) takes
    # priority; estimate_duty() falls back to duty.yaml's static rate on any
    # Easyship error so a flaky external call never breaks ingestion.
    from ..config import get_settings
    from ..duty import estimate_duty

    rate, duty = estimate_duty(
        subtotal, offer.raw_category_path,
        easyship_api_token=get_settings().easyship_api_token,
    )
    offer.duty_rate, offer.duty_usd = rate, duty
    offer.landed_cost_usd = round(subtotal + shipping + (duty or 0.0), 4)


def _batched(iterable, size: int):
    """Yield lists of at most ``size`` items from an iterator."""
    batch: list = []
    for item in iterable:
        batch.append(item)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


# Pictures saved per listing.
PICTURES = 8

# ------------------------------------------------------------ detail concurrency


class _DetailGate:
    """Closes after ``REFRESH_GIVE_UP`` blocked product pages in a row, for the rest of a crawl.

    The listings are saved all the same. Asking on costs seconds per listing, in a browser,
    and deepens the block.
    """

    def __init__(self, site_key: str):
        self.site_key, self.in_a_row, self.closed = site_key, 0, False
        self._lock = threading.Lock()

    def note(self, error: Optional[Exception]) -> None:
        with self._lock:
            if error is None:
                self.in_a_row = 0
            elif _site_trouble(error):
                self.in_a_row += 1
                if self.in_a_row >= REFRESH_GIVE_UP and not self.closed:
                    self.closed = True
                    log.warning("[%s] product pages are not opened for the rest of this crawl: "
                                "%s failed in a row (%s)", self.site_key, self.in_a_row, _reason(error))


def _fetch_details_parallel(
    adapters: list[SiteAdapter], jobs: list[RawOffer], gate: Optional[_DetailGate] = None
) -> list[RawOffer]:
    """Fetch product pages for a batch of offers concurrently.

    Only the *network* half is parallelized. Ingest keeps running on the calling
    thread against one session, because SQLAlchemy sessions are not thread-safe and
    SQLite takes one writer at a time -- parallel writes would buy nothing but lock
    contention.

    Each worker gets its own adapter (hence its own HTTP session): ``curl_cffi``
    sessions are not documented as thread-safe. Politeness is unaffected because the
    rate limiter in ``util.http`` is process-global and keyed by host, so N workers
    still start at most one request per ``delay_seconds`` against a site. The gain is
    that response latency overlaps the wait instead of adding to it.

    Returns offers in completion order; failures come back unenriched rather than
    dropped, so a dead product page costs its listing data but not the listing.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    if not jobs:
        return []
    if len(adapters) == 1:
        return [_safe_detail(adapters[0], job, gate) for job in jobs]

    out: list[RawOffer] = []
    with ThreadPoolExecutor(max_workers=len(adapters)) as pool:
        futures = {
            pool.submit(_safe_detail, adapters[i % len(adapters)], job, gate): job
            for i, job in enumerate(jobs)
        }
        for future in as_completed(futures):
            try:
                out.append(future.result())
            except Exception as e:  # pragma: no cover - _safe_detail swallows
                log.debug("detail worker raised: %s", e)
                out.append(futures[future])
    return out


def _safe_detail(adapter: SiteAdapter, raw: RawOffer, gate: Optional[_DetailGate] = None) -> RawOffer:
    if gate is not None and gate.closed:
        return raw
    try:
        full = adapter.fetch_detail(raw)
        if gate is not None:
            gate.note(None)
        return full
    except Exception as e:
        if gate is not None:
            gate.note(e)
        log.debug("[%s] detail failed for %s: %s", raw.site_key, raw.site_product_id, e)
        return raw


# ------------------------------------------------------------------- crawl loop


def _crawl_workers(site_key: str, site_cfg: dict) -> tuple[int, int]:
    """(worker count, batch size) for one site, forced serial under a browser.

    Playwright's sync API is thread-bound: a browser session belongs to the thread
    that created it and cannot be driven from a worker thread. Any site that
    renders pages in a browser therefore has to enrich serially. No real loss --
    a browser page load dwarfs the per-host delay that concurrency exists to hide.
    """
    workers = max(1, int(site_cfg.get("concurrency", 1)))
    renders_in_browser = (
        str(site_cfg.get("render", "http")).lower() == "browser"
        or str(site_cfg.get("driver", "")).lower() in ("browser", "hybrid")
        or str(site_cfg.get("search_driver", "")).lower() == "browser"
        or str(site_cfg.get("detail_driver", "")).lower() == "browser"
    )
    if renders_in_browser and workers > 1:
        log.info("[%s] browser rendering forces serial detail fetches "
                 "(concurrency %s ignored)", site_key, workers)
        workers = 1
    return workers, max(1, workers * 4)


def _run_sources(
    site_key: str,
    sources: Iterable[tuple[str, str, Iterable[RawOffer]]],
    *,
    detail_adapters: list[SiteAdapter],
    cfg: CrawlConfig,
    fetch_details: bool,
    detail_limit: int | None,
    batch_size: int,
    gate: Optional[_DetailGate] = None,
) -> IngestStats:
    """Ingest one or more (mode, label, offers) sources for one site.

    Shared by keyword search (``crawl_site``) and category-tree crawling
    (``crawl_site_categories``) -- everything past "here is an iterator of
    RawOffer" is identical: batch, decide what needs a detail fetch, ingest,
    commit per offer so a late crash does not lose the run.
    """
    stats = IngestStats()
    gate = gate or _DetailGate(site_key)
    for mode, label, offers in sources:
        run_id = _start_run(site_key, mode, label)
        _note_run_meta(run_id, detail_adapters[0] if detail_adapters else None)
        run_stats = IngestStats()
        try:
            with session_scope() as session:
                ctx = IngestContext(session, cfg)
                try:
                    details_done = 0
                    for batch in _batched(offers, batch_size):
                        run_stats.seen += len(batch)

                        # Deciding what needs enriching touches the DB, so it
                        # happens here on the owning thread, before any fan-out.
                        to_fetch, passthrough = [], []
                        for raw in batch:
                            wants = (
                                fetch_details
                                and not gate.closed
                                and (detail_limit is None or details_done < detail_limit)
                                and _needs_detail(session, ctx, raw)
                            )
                            if wants:
                                to_fetch.append(raw)
                                details_done += 1
                            else:
                                passthrough.append(raw)

                        enriched = _fetch_details_parallel(detail_adapters, to_fetch, gate)

                        batch = enriched + passthrough
                        _load_ahead(ctx, batch)
                        for raw in batch:
                            try:
                                known = _save_offer(ctx, raw)
                                if known is not None:
                                    run_stats.updated += 1
                                else:
                                    run_stats.new += 1
                            except Exception as e:
                                session.rollback()
                                run_stats.errors += 1
                                log.warning(
                                    "[%s] failed to ingest %s: %s",
                                    site_key, raw.site_product_id, e,
                                    exc_info=log.isEnabledFor(10),
                                )
                        session.commit()
                finally:
                    ctx.close()
            _finish_run(run_id, True, run_stats)
        except Exception as e:
            log.error("[%s] crawl failed for %r: %s", site_key, label, e)
            _finish_run(run_id, False, run_stats, str(e))

        log.info("[%s] %r -> %s", site_key, label, run_stats)
        for field in ("seen", "new", "updated", "skipped", "errors"):
            setattr(stats, field, getattr(stats, field) + getattr(run_stats, field))
    return stats


def crawl_site(
    site_key: str,
    keywords: Sequence[str] | None = None,
    *,
    max_pages: int | None = None,
    fetch_details: bool = True,
    detail_limit: int | None = None,
    config: CrawlConfig | None = None,
    gate: Optional[_DetailGate] = None,
) -> IngestStats:
    """Search one site for each keyword and ingest everything found."""
    cfg = config or load_crawl_config()
    keywords = list(keywords or cfg.keywords)

    site_cfg = cfg.site(site_key)
    workers, batch_size = _crawl_workers(site_key, site_cfg)

    adapter: SiteAdapter = get_adapter(site_key, cfg)
    # Extra adapters only exist to give each detail worker its own HTTP session.
    detail_adapters = [adapter] + [
        get_adapter(site_key, cfg) for _ in range(workers - 1)
    ] if fetch_details else [adapter]

    try:
        sources = (("search", kw, adapter.search(kw, max_pages)) for kw in keywords)
        stats = _run_sources(
            site_key, sources, detail_adapters=detail_adapters, cfg=cfg,
            fetch_details=fetch_details, detail_limit=detail_limit, batch_size=batch_size,
            gate=gate,
        )
    finally:
        for a in detail_adapters:
            a.close()

    with session_scope() as session:
        recount_categories(session)
        _recount_suppliers(session)

    return stats


def crawl_site_categories(
    site_key: str,
    *,
    max_pages: int | None = None,
    fetch_details: bool = True,
    detail_limit: int | None = None,
    config: CrawlConfig | None = None,
) -> IngestStats:
    """Walk every category this site's adapter knows about and ingest everything.

    Unlike ``crawl_site``, this never touches config.yaml's seed keyword list --
    it is driven entirely by ``SiteAdapter.category_seeds()``, so it only covers
    what the adapter actually implements. A site with no seeds (most forwarding
    agents, and every marketplace too large to enumerate) does nothing here and
    returns an empty ``IngestStats``; callers that want a keyword-sweep fallback
    (the admin "Crawl" button) decide that themselves by checking category_seeds()
    before choosing which function to call.
    """
    cfg = config or load_crawl_config()
    site_cfg = cfg.site(site_key)
    workers, batch_size = _crawl_workers(site_key, site_cfg)

    adapter: SiteAdapter = get_adapter(site_key, cfg)
    seeds = adapter.category_seeds()
    detail_adapters = [adapter] + [
        get_adapter(site_key, cfg) for _ in range(workers - 1)
    ] if fetch_details else [adapter]

    try:
        sources = (
            ("category", label, adapter.crawl_category(seed_url, max_pages))
            for label, seed_url in seeds
        )
        stats = _run_sources(
            site_key, sources, detail_adapters=detail_adapters, cfg=cfg,
            fetch_details=fetch_details, detail_limit=detail_limit, batch_size=batch_size,
        )
    finally:
        for a in detail_adapters:
            a.close()

    with session_scope() as session:
        recount_categories(session)
        _recount_suppliers(session)

    return stats


def crawl_all(
    site_keys: Sequence[str] | None = None,
    keywords: Sequence[str] | None = None,
    *,
    max_pages: int | None = None,
    fetch_details: bool = True,
    detail_limit: int | None = None,
) -> dict[str, IngestStats]:
    """Crawl every site for every keyword, one keyword at a time, longest waiting first.

    A whole sweep takes hours. Site after site, an interruption would let the next sweep
    begin with the same site again, and the last ones would never get a turn.

    A site that gives nothing ``CRAWL_GIVE_UP`` times in a row waits until the others are
    done, because it may be the connection that is down. After as many again it is left alone.
    """
    cfg = load_crawl_config()
    keys = list(site_keys or cfg.enabled_sites())
    stop_at = None if keywords else _crawl_deadline(cfg)
    out: dict[str, IngestStats] = {}
    gates = {key: _DetailGate(key) for key in keys}
    turns = _crawl_turns(keys, list(keywords or cfg.keywords))
    total_turns, second_try = len(turns), False
    nothing: Counter[str] = Counter()
    waiting: list[tuple[str, str]] = []
    done = 0
    while turns or waiting:
        if not turns:
            turns, waiting, second_try = waiting, [], True
            nothing.clear()
        key, keyword = turns.pop(0)
        if nothing[key] >= CRAWL_GIVE_UP:
            if not second_try:
                waiting.append((key, keyword))
            continue
        if stop_at is not None and time.monotonic() >= stop_at:
            log.info("crawl.max_hours is over: %s of %s searches done, the next crawl goes on "
                     "with the others", done, total_turns)
            break
        done += 1
        log.info("=== crawling %s: %s ===", key, keyword)
        try:
            stats = crawl_site(
                key, [keyword], max_pages=max_pages, fetch_details=fetch_details,
                detail_limit=detail_limit, config=cfg, gate=gates[key],
            )
        except Exception as e:
            log.error("site %s failed entirely: %s", key, e)
            stats = IngestStats(errors=1)
        nothing[key] = 0 if stats.seen else nothing[key] + 1
        if nothing[key] == CRAWL_GIVE_UP:
            log.warning("[%s] %s searches in a row gave nothing: %s", key, CRAWL_GIVE_UP,
                        "left alone until the next crawl" if second_try else "its others wait until the end")
        total = out.setdefault(key, IngestStats())
        for field in ("seen", "new", "updated", "skipped", "errors"):
            setattr(total, field, getattr(total, field) + getattr(stats, field))
    return out


def _crawl_deadline(cfg: CrawlConfig) -> float | None:
    """When a sweep starts no more searches, so that what follows it gets done. None is never."""
    try:
        hours = float(cfg.crawl("max_hours", 20))
    except (TypeError, ValueError):
        hours = 20.0
    return time.monotonic() + hours * 3600 if hours > 0 else None


def _crawl_turns(keys: list[str], keywords: list[str]) -> list[tuple[str, str]]:
    """Every (site, keyword), never crawled first, then by when it was last begun.

    Begun and not finished: a search that always breaks the crawl may not hold up the others.
    One that failed or found nothing does not count, so it is tried again soon.
    """
    with session_scope() as session:
        begun = {
            (site, query): _aware(at) for site, query, at in session.execute(
                select(CrawlRun.site_key, CrawlRun.query, func.max(CrawlRun.started_at))
                .where(CrawlRun.mode == "search", CrawlRun.site_key.in_(keys),
                       or_(CrawlRun.finished_at.is_(None), CrawlRun.ok.is_(True) & (CrawlRun.offers_seen > 0)))
                .group_by(CrawlRun.site_key, CrawlRun.query))
        }
    never = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    turns = [(key, word) for word in keywords for key in keys]
    return sorted(turns, key=lambda turn: begun.get(turn, never))


# After this many refusals or dead connections in a row a site is left alone until the
# next refresh: asking a bot check again only deepens the block, and a site that is down
# takes a minute per offer to say so.
REFRESH_GIVE_UP = 5
# The same after this many pages without a price, when no page showed one: a sign-in page or
# a new layout looks like that.
NO_PRICE_GIVE_UP = 10
# The same for a crawl, counted in searches that failed or found nothing.
CRAWL_GIVE_UP = 3
GONE_AFTER = dt.timedelta(hours=12)


def refresh_prices(
    site_keys: Sequence[str] | None = None,
    *,
    older_than_hours: int = 12,
    limit: int = 500,
) -> IngestStats:
    """Re-fetch known offers to update prices without re-running discovery.

    Much cheaper than a full crawl and safe to run every few hours. Each site gets a
    share of ``limit``, and an offer that fails goes to the back of its site's queue, so
    neither a site nor an offer that keeps failing holds up the rest. A site that is left
    alone passes the rest of its share on. ``skipped`` counts the offers that were not
    asked because their site refused or did not answer.
    """
    cfg = load_crawl_config()
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=older_than_hours)
    stats = IngestStats()

    keys = _refresh_sites(cfg, site_keys)
    while keys and limit > 0:
        before, stopped = stats.seen, set()
        for site_key, rows in _refresh_targets(keys, cutoff, limit).items():
            try:
                if _refresh_site(site_key, rows, cfg, stats):
                    stopped.add(site_key)
            except Exception as e:
                stopped.add(site_key)
                log.error("[%s] price refresh stopped: %s", site_key, _reason(e))
        if not stopped:
            break
        keys = [k for k in keys if k not in stopped]
        limit -= stats.seen - before

    return stats


def _refresh_sites(cfg: CrawlConfig, site_keys: Sequence[str] | None) -> list[str]:
    """The sites to ask. A site from a feed has no adapter. A disabled site is asked only when
    it is named, as with a crawl. They are left out here and not after the limit, or their
    offers would take the places of the others."""
    if site_keys:
        keys = [k for k in site_keys if k in ADAPTERS]
    else:
        keys = [k for k in ADAPTERS if cfg.site(k)["enabled"]]
    able, search_only = [], []
    for key in dict.fromkeys(keys):
        try:
            adapter = get_adapter(key, cfg)
            try:
                (able if adapter.can_refresh else search_only).append(key)
            finally:
                adapter.close()
        except Exception as e:  # one broken site may not stop the others
            log.error("[%s] price refresh stopped: %s", key, _reason(e))
    if search_only:
        log.info("price refresh leaves out %s: only a search shows their prices", ", ".join(search_only))
    return able


def _refresh_targets(
    keys: Sequence[str], cutoff: dt.datetime, limit: int
) -> dict[str, list[tuple[int, str, str, str]]]:
    """{site: [(offer id, url, product id, currency)]}, longest waiting first, ``limit`` in all."""
    waiting_since = case(
        (Offer.refresh_tried_at > Offer.last_seen, Offer.refresh_tried_at),
        else_=Offer.last_seen,
    )
    queues: dict[str, list[tuple[int, str, str, str]]] = {}
    with session_scope() as session:
        for key in keys:
            rows = session.execute(
                select(Offer.id, Offer.url, Offer.site_product_id, Offer.currency)
                .join(Site, Site.id == Offer.site_id)
                .where(Site.key == key, Offer.is_active.is_(True), waiting_since < cutoff)
                .order_by(waiting_since)
                .limit(limit)
            ).all()
            if rows:
                queues[key] = [tuple(r) for r in rows]

    # Deal the places out in turns; what a short queue does not need goes to the others.
    share = dict.fromkeys(queues, 0)
    left = limit
    while left > 0:
        open_sites = [k for k in queues if share[k] < len(queues[k])]
        if not open_sites:
            break
        for key in open_sites[:left]:
            share[key] += 1
            left -= 1
    return {k: rows[:share[k]] for k, rows in queues.items() if share[k]}


def _refresh_site(
    site_key: str, rows: list[tuple[int, str, str, str]], cfg: CrawlConfig, stats: IngestStats
) -> bool:
    """Ask one site. Returns whether it was left alone before all its offers were asked."""
    ids = {pid: offer_id for offer_id, _, pid, _ in rows}
    reasons: Counter[str] = Counter()
    updated = asked = in_a_row = retired = no_price = 0
    gone: list[int] = []
    adapter = get_adapter(site_key, cfg)
    try:
        with session_scope() as session:
            ctx = IngestContext(session, cfg)
            answers = adapter.refresh_many([
                RawOffer(site_key=site_key, site_product_id=pid, url=url, title="",
                         currency=currency)
                for _, url, pid, currency in rows
            ])
            try:
                for known, raw in answers:
                    offer_id = ids[known.site_product_id]
                    asked += 1
                    try:
                        if isinstance(raw, Exception):
                            raise raw
                        if not _has_price(raw):
                            no_price += 1
                            raise ValueError("no price in the result")
                        _keep_known(raw, session.get(Offer, offer_id))
                        ingest_offer(ctx, raw, fetch_images=False)
                        _mark_tried(session, offer_id)
                        # Per offer: a failed save must not undo the ones before it, and no
                        # write lock is held while the next page loads.
                        session.commit()
                        updated += 1
                        in_a_row = 0
                    except Exception as e:
                        session.rollback()
                        _mark_tried(session, offer_id)
                        session.commit()
                        reasons[_reason(e)] += 1
                        log.debug("[%s] refresh failed for %s: %s", site_key, known.site_product_id, e)
                        if e is raw and getattr(e, "status", None) in (404, 410):
                            gone.append(offer_id)
                        in_a_row = in_a_row + 1 if e is raw and _site_trouble(e) else 0
                        if in_a_row >= REFRESH_GIVE_UP or (no_price >= NO_PRICE_GIVE_UP and not updated):
                            break
                # Without a single good answer it is the shop that changed its addresses.
                if updated:
                    retired = _retire_gone(session, gone)
            finally:
                answers.close()
                ctx.close()
    finally:
        adapter.close()
        failed, not_asked = sum(reasons.values()), len(rows) - asked
        stats.seen += asked
        stats.updated += updated
        stats.errors += failed
        stats.skipped += not_asked
        why = "; ".join(f"{n}x {reason}" for reason, n in reasons.most_common(3))
        log.log(
            logging.WARNING if failed or not_asked else logging.INFO,
            "[%s] price refresh: %s updated, %s failed, %s not asked%s%s",
            site_key, updated, failed, not_asked, f" ({why})" if why else "",
            f", {retired} taken out because their page is gone" if retired else "",
        )
    return not_asked > 0


def _retire_gone(session: Session, offer_ids: list[int]) -> int:
    """Take out offers whose page was gone before too, at least ``GONE_AFTER`` ago."""
    now = dt.datetime.now(dt.timezone.utc)
    leaving = []
    for offer in session.scalars(select(Offer).where(Offer.id.in_(offer_ids))):
        if offer.gone_since is None:
            offer.gone_since = now
        elif now - _aware(offer.gone_since) >= GONE_AFTER:
            offer.is_active = False
            leaving.append(offer)
    session.flush()
    _rebuild_products(session, {o.canonical_id for o in leaving if o.canonical_id})
    session.commit()
    return len(leaving)


def _rebuild_products(session: Session, product_ids: Iterable[int]) -> None:
    for cid in product_ids:
        product = session.get(CanonicalProduct, cid)
        if product is not None:
            rebuild_product(session, product)
            index_product(session, product)


def _mark_tried(session: Session, offer_id: int) -> None:
    session.execute(
        update(Offer).where(Offer.id == offer_id)
        .values(refresh_tried_at=dt.datetime.now(dt.timezone.utc))
        .execution_options(synchronize_session=False)
    )


def _site_trouble(e: Exception) -> bool:
    """Whether an adapter's error can be about the site, not just about this one listing."""
    return not isinstance(e, LookupError) and getattr(e, "status", None) not in (404, 410)


def _has_price(raw: RawOffer) -> bool:
    prices = [raw.price_min, *(t.price for t in raw.tiers),
              *(v.price for v in raw.variants if v.in_stock)]
    return any((p or 0) > 0 for p in prices)


def _keep_known(raw: RawOffer, offer: Offer | None) -> None:
    """Fill what a refresh result leaves out with what is stored.

    A refresh has only the address, and a crawl often only the search card. Saving that as
    it is would reset the minimum order to 1 and erase the seller and the part number.
    """
    if offer is None:
        return
    raw.title = raw.title or offer.title_raw
    if raw.moq == 1:  # also what an adapter leaves when the page does not say
        raw.moq, raw.moq_unit = offer.moq, offer.moq_unit
    if raw.shipping_cost is None:
        raw.shipping_free = raw.shipping_free or offer.shipping_free
    raw.shipping_note = raw.shipping_note or offer.shipping_note_raw
    raw.fees_note = raw.fees_note or offer.fees_note_raw
    raw.is_verified_supplier = raw.is_verified_supplier or offer.is_verified_supplier
    for name in ("lead_time_days", "shipping_from", "brand", "model", "mpn", "gtin", "seller_name",
                 "seller_url", "seller_years", "rating", "review_count", "orders_count"):
        if getattr(raw, name) is None:
            setattr(raw, name, getattr(offer, name))


def _keep_price(raw: RawOffer, offer: Offer | None) -> None:
    """Keep the stored price when a crawl found none, as a refresh does."""
    if offer is not None and not _has_price(raw) and (offer.price_min or 0) > 0:
        raw.price_min, raw.price_max, raw.currency = offer.price_min, offer.price_max, offer.currency


def _reason(e: Exception) -> str:
    """An error in one short line that is the same for every offer it happens to.

    Addresses go: they differ per offer and can carry tokens.
    """
    first = (str(e).splitlines() or [""])[0]
    return f"{type(e).__name__}: {re.sub(r'https?://[^ ]+', '(address)', first)}"[:200]


def deactivate_stale(days: int = 30, *, crawled: CrawlConfig | None = None) -> int:
    """Mark offers not seen in ``days`` as inactive and refresh their products.

    A site from Spider-Hub's feed is left out while the feed answers: its offers stay as
    long as the feed lists them, and the import retires the old ones itself.

    With ``crawled`` only the sites that were searched for every keyword of that config in
    those days lose offers. On the others nobody looked, so not seen says nothing.
    """
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    with session_scope() as session:
        fed = [f.site_key for f in session.scalars(
            select(FeedSource).where(FeedSource.last_ok_at >= cutoff)).all()]
        old = (Offer.is_active.is_(True), Offer.last_seen < cutoff,
               Offer.site_id.not_in(select(Site.id).where(Site.key.in_(fed))))
        if crawled is not None:
            ours = select(Site.id).where(Site.key.in_(ADAPTERS))
            looked = select(Site.id).where(Site.key.in_(_fully_crawled(session, crawled.keywords, cutoff)))
            old += (or_(Offer.site_id.not_in(ours), Offer.site_id.in_(looked)),)
        stale = session.scalars(select(Offer).where(*old)).all()
        affected = {o.canonical_id for o in stale if o.canonical_id}
        session.execute(
            update(Offer)
            .where(*old)
            .values(is_active=False)
            .execution_options(synchronize_session=False)
        )
        session.flush()
        _rebuild_products(session, affected)
        recount_categories(session)
        return len(stale)


def _fully_crawled(session: Session, keywords: Sequence[str], since: dt.datetime) -> list[str]:
    """Sites where a search for every keyword showed listings since then.

    One without listings may have met a dead connection, which looks the same.
    """
    done: dict[str, set[str]] = {}
    for site, query in session.execute(
        select(CrawlRun.site_key, CrawlRun.query).where(
            CrawlRun.mode == "search", CrawlRun.ok.is_(True), CrawlRun.finished_at >= since,
            CrawlRun.offers_seen > 0)
    ):
        done.setdefault(site, set()).add(query)
    return [site for site, queries in done.items() if keywords and set(keywords) <= queries]


def recheck_prices(site_key: str, prices: Sequence[float], *, dry_run: bool = False) -> dict[str, int]:
    """Ask a site again about its offers with exactly these USD prices.

    A shop's price for a first order, such as 0.99, was saved as the price of hundreds of
    listings. One the shop does not know (any more) loses the price and stays: no price
    is better than a false best price. After any other error the offer is left as it is.
    """
    cfg = load_crawl_config()
    n = dict.fromkeys(("found", "updated", "cleared", "failed"), 0)
    with session_scope() as session:
        rows = session.execute(
            select(Offer.id, Offer.url, Offer.site_product_id, Offer.currency)
            .join(Site, Site.id == Offer.site_id)
            .where(Site.key == site_key, Offer.is_active.is_(True),
                   func.round(Offer.price_usd, 2).in_([round(p, 2) for p in prices]))
        ).all()
        n["found"] = len(rows)
        if dry_run or not rows:
            return n
        ids = {pid: offer_id for offer_id, _, pid, _ in rows}
        adapter = get_adapter(site_key, cfg)
        ctx = IngestContext(session, cfg)
        try:
            for known, raw in adapter.refresh_many([
                RawOffer(site_key=site_key, site_product_id=pid, url=url, title="", currency=currency)
                for _, url, pid, currency in rows
            ]):
                offer = session.get(Offer, ids[known.site_product_id])
                try:
                    if isinstance(raw, NotListed):
                        _clear_price(session, offer)
                        n["cleared"] += 1
                    elif isinstance(raw, Exception) or not _has_price(raw):
                        n["failed"] += 1
                    else:
                        _keep_known(raw, offer)
                        ingest_offer(ctx, raw, fetch_images=False)
                        n["updated"] += 1
                    session.commit()
                except Exception as e:
                    session.rollback()
                    n["failed"] += 1
                    log.warning("[%s] %s: %s", site_key, known.site_product_id, _reason(e))
        finally:
            ctx.close()
            adapter.close()
    return n


def _clear_price(session: Session, offer: Offer) -> None:
    offer.price_min = offer.price_max = offer.price_usd = offer.landed_cost_usd = None
    offer.tiers.clear()
    offer.variants.clear()
    session.flush()
    if offer.canonical_id:
        _rebuild_products(session, [offer.canonical_id])


# ------------------------------------------------------------------- internals


def _needs_detail(session: Session, ctx: IngestContext, raw: RawOffer) -> bool:
    """Skip the expensive detail fetch for offers we already enriched recently."""
    site = ctx.site(raw.site_key)
    row = session.execute(
        select(Offer.detail_fetched_at).where(
            Offer.site_id == site.id, Offer.site_product_id == str(raw.site_product_id)
        )
    ).first()
    if row is None or row[0] is None:
        return True
    max_age = float(ctx.config.site(raw.site_key).get("detail_refresh_days", 7))
    age = dt.datetime.now(dt.timezone.utc) - _aware(row[0])
    return age > dt.timedelta(days=max_age)


def _known_offer(session: Session, ctx: IngestContext, raw: RawOffer) -> Optional[Offer]:
    site = ctx.site(raw.site_key)
    return session.scalar(
        select(Offer).where(
            Offer.site_id == site.id, Offer.site_product_id == str(raw.site_product_id)
        )
    )


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def _load_ahead(ctx: IngestContext, batch: list[RawOffer]) -> None:
    """Get pictures and translations before the writes begin.

    SQLite has one writer at a time, so nothing may wait for the network during a write.
    """
    session, wanted, texts = ctx.session, {}, {}
    for raw in batch:
        raw.image_urls = list(raw.image_urls or [])[:PICTURES]
        known = _known_offer(session, ctx, raw)
        have = set() if known is None else set(
            session.scalars(select(Image.src_url).where(Image.offer_id == known.id)))
        wanted.update((url, raw.url) for url in raw.image_urls if _upgrade_url(url) not in have)
        # As they are stored, or the translator would not know them again.
        texts.update(dict.fromkeys([
            (raw.title or "")[:512], (raw.description or "")[:20000], truncate(raw.shipping_note, 512),
            truncate(raw.fees_note, 512), *((s.key or "").strip()[:200] for s in raw.specs),
            *((s.value or "")[:1000] for s in raw.specs), *((v.name or v.sku or "")[:300] for v in raw.variants),
        ]))
    session.commit()
    ctx.images.prefetch(wanted)
    todo = [t for t in texts if t]
    for start in range(0, len(todo), 40):  # one question to the translator, then its answers are saved
        ctx.translator.translate_many(todo[start:start + 40])
        session.commit()


def _save_offer(ctx: IngestContext, raw: RawOffer) -> Optional[Offer]:
    """Save one offer on its own. Returns the offer it was before, None for a new one.

    Per offer: others can write in between, and a failed save undoes only itself. One that
    waited in vain for another writer is tried once more.
    """
    session = ctx.session
    for last in (False, True):
        try:
            known = _known_offer(session, ctx, raw)
            _keep_known(raw, known)
            _keep_price(raw, known)
            ingest_offer(ctx, raw)
            session.commit()
            return known
        except OperationalError as e:
            if last or "locked" not in str(e.orig):
                raise
            session.rollback()
    return None


def _start_run(site_key: str, mode: str, query: str | None) -> int:
    with session_scope() as session:
        run = CrawlRun(site_key=site_key, mode=mode, query=query)
        session.add(run)
        session.flush()
        return run.id


def _note_run_meta(run_id: int, adapter: SiteAdapter | None) -> None:
    """Copy the adapter's account of the run onto the ledger row.

    Only what the adapter tracked: a site on its legacy adapter leaves these null,
    which is how the admin page tells "not migrated" from "parsed by a recipe".
    """
    meta = getattr(adapter, "run_meta", None) or {}
    if not meta:
        return
    with session_scope() as session:
        run = session.get(CrawlRun, run_id)
        if run is None:
            return
        run.recipe_version = meta.get("recipe_version")
        run.tier = (meta.get("tier") or None) and str(meta["tier"])[:16]
        run.healed = bool(meta.get("healed"))


def _finish_run(
    run_id: int, ok: bool, stats: IngestStats, error: str | None = None
) -> None:
    with session_scope() as session:
        run = session.get(CrawlRun, run_id)
        if run is None:
            return
        run.finished_at = dt.datetime.now(dt.timezone.utc)
        run.ok = ok
        run.offers_seen = stats.seen
        run.offers_new = stats.new
        run.offers_updated = stats.updated
        run.error = (error or None) and error[:4000]
