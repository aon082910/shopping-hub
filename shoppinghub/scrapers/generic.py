"""A site adapter driven by a recipe instead of hand-written parsing.

The contract is unchanged -- `search()` and `fetch_detail()` produce `RawOffer`s --
so nothing downstream knows a site moved onto this. The parsing itself comes from
the recipe (see `extract/`), which is the point: when the site changes, the rules
change and this file does not.

Identity comes from the legacy adapter class, so the name, currency and base URL
stay in one place while the site is being migrated, and the legacy adapter stays
callable by `extract: legacy` in config.yaml for as long as it exists.
"""

from __future__ import annotations

import json
import logging
from typing import Iterator, Optional, Type

from ..config import CrawlConfig
from ..extract.cascade import extract
from ..extract.recipe import Recipe, RecipeError, load_recipe
from ..util.http import refuse_non_page
from ..util.money import parse_price
from ..util.text import clean, normalize_gtin
from .base import RawOffer, RawTier, SiteAdapter

log = logging.getLogger(__name__)


class RecipeAdapter(SiteAdapter):
    """Reads a recipe for the site it was built for."""

    def __init__(self, legacy_cls: Type[SiteAdapter], config: CrawlConfig | None = None):
        self.key = legacy_cls.key
        self.name = legacy_cls.name
        self.base_url = legacy_cls.base_url
        self.home_currency = legacy_cls.home_currency
        self.needs_agent = legacy_cls.needs_agent
        self.SEARCH = legacy_cls.SEARCH
        self.search_template = legacy_cls.search_template
        self.result_selector = legacy_cls.result_selector
        self.legacy_cls = legacy_cls
        super().__init__(config)

    @classmethod
    def for_site(cls, legacy_cls: Type[SiteAdapter],
                 config: CrawlConfig | None = None) -> "RecipeAdapter":
        return cls(legacy_cls, config)

    # ------------------------------------------------------------------ rules

    def _recipe(self, phase: str) -> Optional[Recipe]:
        try:
            return load_recipe(self.key, phase)
        except RecipeError as e:
            log.warning("[%s] %s recipe does not load: %s", self.key, phase, e)
            self.report_problem("broken", f"{phase} recipe does not load")
            return None

    def _search_url(self, recipe: Recipe, keyword: str, page: int) -> str:
        from urllib.parse import quote_plus

        template = recipe.search_template or self.search_template or self.SEARCH
        if not template:
            raise NotImplementedError(f"{self.key} search template is not set")
        return template.format(kw=quote_plus(keyword), page=page)

    def search_page_url(self, keyword: str, page: int = 1) -> str:
        recipe = self._recipe("search")
        if recipe is not None:
            return self._search_url(recipe, keyword, page)
        return super().search_page_url(keyword, page)

    # ---------------------------------------------------------------- search

    def search(self, keyword: str, max_pages: int | None = None) -> Iterator[RawOffer]:
        recipe = self._recipe("search")
        if recipe is None:
            return
        self.run_meta = {"recipe_version": recipe.version, "tier": None,
                         "healed": recipe.learned}
        # With no detail phase the listing record is all the page gives, so offers
        # are complete as fetched and the ingest loop stops asking for detail.
        self._has_detail = self._recipe("detail") is not None

        sitemap = next((t for t in recipe.tiers if t.kind == "sitemap"), None)
        if sitemap is not None:
            body = self._sitemap_text(sitemap)
            if not body:
                self.report_problem("drift", "sitemaps came back empty")
                return
            result = extract(recipe, body, keyword=keyword)
            if result.tier is not None:
                self.run_meta["tier"] = result.tier.value
            limit = (max_pages or self.max_pages) * 20
            for record in result.records[:limit]:
                offer = self._offer(record, result.tier.value if result.tier else "")
                if offer is not None:
                    yield offer
            if not result.records:
                self.report_problem(
                    "drift", f"0 sitemap URLs matched from recipe v{recipe.version}")
            return

        seen: set[str] = set()
        for page in range(1, (max_pages or self.max_pages) + 1):
            try:
                body = self._fetch_listing(recipe, keyword, page)
            except Exception as e:
                log.warning("[%s] page %s failed: %s", self.key, page, e)
                return
            result = extract(recipe, body)
            if result.tier is not None:
                self.run_meta["tier"] = result.tier.value
            if not result.records:
                repaired = self._maybe_heal(recipe, body) if page == 1 else None
                if repaired is not None:
                    recipe = repaired
                    result = extract(recipe, body)
                if not result.records:
                    if page == 1:
                        self.report_problem(
                            "drift", f"0 records from recipe v{recipe.version} "
                                     f"(tier {result.tier.value if result.tier else '-'})")
                    return
            if result.dropped:
                log.info("[%s] dropped %s incomplete records on page %s",
                         self.key, result.dropped, page)
            for record in result.records:
                pid = str(record.get("site_product_id") or "")
                if pid in seen:
                    continue
                seen.add(pid)
                offer = self._offer(record, result.tier.value if result.tier else "")
                if offer is not None:
                    yield offer

    @staticmethod
    def _moq(record: dict) -> int:
        """The MOQ out of whatever text carries it ("Min. order: 1000 Pieces")."""
        from ..util.money import parse_moq

        value = record.get("moq")
        if value in (None, ""):
            return 1
        try:
            return max(1, int(float(str(value))))
        except (TypeError, ValueError):
            return parse_moq(str(value))[0]

    @staticmethod
    def _int(value, default: int) -> int:
        try:
            return max(1, int(float(str(value).replace(",", ""))))
        except (TypeError, ValueError):
            return default

    def _price_text(self, record: dict) -> str:
        """A price the money parser can read.

        Many pages put the amount in one attribute and the currency in another, and
        a bare "82.28" is not a price to `parse_price` at all. The record's own
        currency is appended, and the site's home currency when the page does not
        name one.
        """
        price = str(record.get("price") or "").strip()
        if not price:
            return ""
        currency = str(record.get("currency") or self.home_currency).strip()
        return f"{price} {currency}"

    def _offer(self, record: dict, tier: str) -> Optional[RawOffer]:
        url = str(record.get("url") or "")
        title = clean(str(record.get("title") or ""))
        if not url or len(title) < 4:
            return None
        # A bare "82.28" carries no currency, and parse_price needs one to treat it
        # as a price at all, so the record's own currency code is appended when it
        # has one. Sites that write "$9.99" already resolve on their own.
        pmin, pmax, ccy = parse_price(
            self._price_text(record), self.home_currency
        )
        offer = RawOffer(
            site_key=self.key,
            site_product_id=str(record.get("site_product_id") or url),
            url=url,
            title=title,
            currency=ccy or self.home_currency,
            price_min=pmin,
            price_max=pmax,
            moq=self._moq(record),
            seller_name=clean(str(record.get("seller") or "")) or self.name,
            orders_count=self._int(record.get("orders"), 0) or None,
            shipping_from=clean(str(record.get("ships_from") or "")) or None,
            is_verified_supplier=bool(record.get("verified")),
            detail_fetched=not getattr(self, "_has_detail", True),
            raw={"source": "recipe", "tier": tier},
        )
        image = clean(str(record.get("image") or ""))
        if image:
            offer.image_urls.append(self.abs_url(image) or image)
        self._apply_common(offer, record)
        return offer

    def _fetch_listing(self, recipe: Recipe, keyword: str, page: int) -> str:
        """The listing response for one page, by whichever route the recipe names."""
        from urllib.parse import quote_plus

        url = self._search_url(recipe, keyword, page)
        if self._fixture_bound():
            # Offline replay: the saved page is what the network would have given,
            # whichever transport (stealth browser, endpoint) the recipe names.
            return self._fetcher._body(url)
        body_text = (recipe.body.replace("{kw}", keyword)
                     .replace("{kw_q}", quote_plus(keyword))
                     .replace("{page}", str(page)) if recipe.body else "")
        if recipe.via == "browser":
            # The XHR from inside the page (buckydrop's cookie needs it). A plain
            # GET with no JSON body is just a page, which the browser renders too.
            if recipe.method == "GET" and not body_text:
                return self.browser.get_html(url)
            payload = self.browser.fetch_json(
                url, referer=recipe.referer or None, headers=recipe.headers or None,
                method=recipe.method,
                body=json.loads(body_text) if body_text else None,
            )
            return payload if isinstance(payload, str) else json.dumps(payload)
        if recipe.via in ("scrapling", "stealth"):
            # Optional free fetchers (shoppinghub/util/scrapling_fetch.py): a browser
            # TLS fingerprint for `scrapling`, a patched stealth Chromium for
            # `stealth`. Used where plain HTTP is refused or the page is JS-only.
            # A test that swaps fetch_html on the instance (offline triage) gets
            # its own page back instead of a live stealth fetch.
            if "fetch_html" in self.__dict__:
                return self.fetch_html(url)
            from ..util.scrapling_fetch import fetch_html

            return fetch_html(url, stealth=recipe.via == "stealth",
                              timeout=int(self.site_cfg.get("request_timeout", 45)))
        if recipe.method != "GET" or recipe.via == "http":
            response = self.fetcher.post(
                url,
                json_body=json.loads(body_text) if body_text else None,
                headers=recipe.headers or None,
                referer=recipe.referer or None,
            )
            return response.text
        return self.fetch_html(url)

    def extra_headers(self) -> dict[str, str]:
        return self.legacy_cls.extra_headers(self)

    # --------------------------------------------------------------- sitemaps

    def _sitemap_text(self, tier) -> str:
        """Every listed sitemap, joined. Fetched once per adapter (one crawl)."""
        cached = getattr(self, "_sitemap_cache", None)
        if cached is not None:
            return cached
        parts: list[str] = []
        for url in tier.sitemaps:
            try:
                parts.append(self.fetcher.get(url).text)
            except Exception as e:
                log.warning("[%s] sitemap %s failed: %s", self.key, url, e)
        text = "\n".join(parts)
        log.info("[%s] %s sitemap bytes", self.key, len(text))
        self._sitemap_cache = text
        return text

    # ------------------------------------------------------------- categories

    def category_seeds(self) -> list[tuple[str, str]]:
        if not self.legacy_cls.legacy_parser:
            return []
        # A real legacy instance, not `self`: a walker that reads its own class
        # attributes (geekbuying's CATEGORY_LINK_RE) fails on a RecipeAdapter.
        legacy = self.legacy_cls(self.config)
        try:
            return legacy.category_seeds()
        finally:
            legacy.close()

    def crawl_category(self, seed_url: str, max_pages: int | None = None) -> Iterator[RawOffer]:
        recipe = self._recipe("search")
        tier = next((t for t in recipe.tiers if t.kind == "sitemap"), None) if recipe else None
        if tier is None:
            if not self.legacy_cls.legacy_parser:
                return
            # Category walking stays on the legacy code: it is an API call of its
            # own on several sites (LCSC posts a catalog id), not the listing parse
            # this migration is about, and the legacy methods expect their own
            # instance attributes.
            legacy = self.legacy_cls(self.config)
            try:
                yield from legacy.crawl_category(seed_url, max_pages)
            finally:
                legacy.close()
            return
        limit = (max_pages or 50) * 20
        result = extract(recipe, self._sitemap_text(tier), keyword="")
        for record in result.records[:limit]:
            offer = self._offer(record, "sitemap")
            if offer is not None:
                yield offer

    # ------------------------------------------------------------------ heal

    def _heal_enabled(self) -> bool:
        wanted = self.site_cfg.get("heal", self.config.extract.get("heal", True))
        if not wanted:
            return False
        from ..extract.heal import HttpLlm

        return HttpLlm(self.config.extract.get("model") or "").configured

    def _baseline(self, recipe: Recipe) -> int:
        """What this site used to yield, so a repair has something to match.

        The mean of its last ten successful search runs. Without them the recipe's
        own minimum is the bar, which still beats accepting a repair that finds one
        listing.
        """
        from sqlalchemy import select

        from ..db.models import CrawlRun
        from ..db.session import session_scope

        with session_scope() as session:
            rows = session.scalars(
                select(CrawlRun.offers_seen)
                .where(CrawlRun.site_key == self.key, CrawlRun.mode == "search",
                       CrawlRun.ok.is_(True))
                .order_by(CrawlRun.id.desc())
                .limit(10)
            ).all()
        counts = [int(r or 0) for r in rows if r]
        if not counts:
            return recipe.min_records
        return max(int(sum(counts) / len(counts)), recipe.min_records)

    def _maybe_heal(self, recipe: Recipe, body: str) -> Optional[Recipe]:
        if not self._heal_enabled():
            return None
        from ..extract.heal import HttpLlm, heal

        llm = HttpLlm(self.config.extract.get("model") or "")
        try:
            outcome = heal(recipe, body, llm, baseline=self._baseline(recipe))
        except Exception as e:
            # A repair is a nicety: whatever it does, the crawl it was called from
            # must still finish.
            log.warning("[%s] repair crashed: %s", self.key, e)
            return None
        log.info("[%s] repair: %s (%s)", self.key,
                 "saved" if outcome.saved else "not saved", outcome.reason)
        if not outcome.saved:
            return None
        self.run_meta["healed"] = True
        self.run_meta["recipe_version"] = outcome.version
        return self._recipe("search")

    # ---------------------------------------------------------------- detail

    @property
    def can_refresh(self) -> bool:
        return self._recipe("detail") is not None

    def fetch_detail(self, offer: RawOffer) -> RawOffer:
        recipe = self._recipe("detail")
        if recipe is None:
            return offer
        try:
            body = self._fetch_detail(recipe, offer.url)
            refuse_non_page(body)
        except Exception as e:
            log.debug("[%s] detail failed for %s: %s", self.key, offer.site_product_id, e)
            raise

        from selectolax.parser import HTMLParser

        if any(t.kind == "jsonld" for t in recipe.tiers):
            # The recipe names schema.org as a source, so let the shared filler read
            # the same node: it knows the property names (additionalProperty specs,
            # image lists, availability) that a field-by-field rule would restate.
            self.apply_json_ld(offer, HTMLParser(body))

        result = extract(recipe, body)
        if not result.records:
            # Nothing matched: schema.org is still worth a look before giving up,
            # it is the one part of the page a site maintains on purpose.
            if not self.apply_json_ld(offer, HTMLParser(body)):
                self.report_problem(
                    "drift", f"detail recipe v{recipe.version} found nothing on "
                             f"{offer.site_product_id}")
        for record in result.records[:1]:
            self._apply_detail(offer, record)
        self._apply_specs(offer, recipe, body)
        offer.detail_fetched = True
        return offer

    def _fixture_bound(self) -> bool:
        from ..fixtures import FixtureFetcher

        return isinstance(self._fetcher, FixtureFetcher)

    def _fetch_detail(self, recipe: Recipe, url: str) -> str:
        """Detail page by whichever route the recipe names (see _fetch_listing)."""
        if self._fixture_bound():
            return self._fetcher._body(url)
        if recipe.via in ("scrapling", "stealth") and "fetch_html" not in self.__dict__:
            from ..util.scrapling_fetch import fetch_html

            return fetch_html(url, stealth=recipe.via == "stealth",
                              timeout=int(self.site_cfg.get("request_timeout", 45)))
        return self.fetch_html(url, phase="detail")

    def detail_via(self) -> str:
        """For the capture path in fixtures.py: which fetcher a detail page needs."""
        recipe = self._recipe("detail")
        return recipe.via if recipe is not None else ""

    def _apply_detail(self, offer: RawOffer, record: dict) -> None:
        from ..util.money import parse_price as _parse

        if record.get("title") and len(record["title"]) > len(offer.title or ""):
            offer.title = clean(record["title"])
        pmin, pmax, ccy = _parse(self._price_text(record), offer.currency)
        if pmin:
            offer.price_min, offer.price_max, offer.currency = pmin, pmax, ccy or offer.currency
        if record.get("description") and not offer.description:
            offer.description = clean(record["description"])[:8000] or None
        gtin = normalize_gtin(clean(str(record.get("gtin") or "")))
        offer.gtin = offer.gtin or gtin
        for image in str(record.get("images") or record.get("image") or "").split(","):
            image = clean(image)
            if image and image not in offer.image_urls:
                offer.image_urls.append(self.abs_url(image) or image)

        self._apply_common(offer, record)
        # A text ladder ("1-99 $2.30 / 100+ $2.10"), as opposed to the JSON one
        # _apply_common reads. Detail pages usually print theirs.
        if record.get("tiers") and not offer.tiers:
            from ..util.money import parse_tiers

            for tier_row in parse_tiers(clean(str(record["tiers"])), offer.currency or "USD"):
                offer.tiers.append(RawTier(**tier_row))
            if offer.tiers:
                offer.moq = min(t.min_qty for t in offer.tiers)
        if record.get("moq"):
            offer.moq = self._int(record["moq"], offer.moq)
        lead = self._int(record.get("lead_time_days"), 0)
        if 0 < lead < 400:
            offer.lead_time_days = lead
        if record.get("fees_note"):
            offer.fees_note = clean(str(record["fees_note"]))[:512]

    def _apply_common(self, offer: RawOffer, record: dict) -> None:
        """Fields a search record and a detail record share.

        Identifier fields are worth the most to the matcher, so they are filled from
        whichever record carries them; a JSON price ladder rebuilds the tiers and
        the price range from its own numbers.
        """
        offer.brand = offer.brand or clean(str(record.get("brand") or "")) or None
        offer.mpn = offer.mpn or clean(str(record.get("mpn") or "")) or None
        offer.model = offer.model or clean(str(record.get("model") or "")) or None
        if not offer.category_path and record.get("category"):
            offer.category_path = clean(str(record["category"]))[:255] or None
        if record.get("stock") not in (None, ""):
            try:
                stock = int(float(str(record["stock"])))
            except (TypeError, ValueError):
                stock = None
            if stock is not None:
                offer.in_stock = stock > 0
                offer.add_spec("Stock", str(stock))
        tiers = record.get("tiers")
        if isinstance(tiers, str) and tiers.startswith("["):
            try:
                steps = json.loads(tiers)
            except ValueError:
                steps = []
            for step in steps:
                try:
                    offer.tiers.append(RawTier(
                        max(1, int(float(str(step.get("qty")) or 1))), None,
                        float(str(step.get("price"))),
                        str(step.get("currency") or offer.currency or "USD")))
                except (TypeError, ValueError):
                    continue
        if offer.tiers:
            offer.tiers.sort(key=lambda t: t.min_qty)
            for a, b in zip(offer.tiers, offer.tiers[1:]):
                a.max_qty = b.min_qty - 1
            offer.moq = max(offer.moq, offer.tiers[0].min_qty)
            offer.price_min = min(t.price for t in offer.tiers)
            offer.price_max = max(t.price for t in offer.tiers)

    def _apply_specs(self, offer: RawOffer, recipe: Recipe, body: str) -> None:
        from selectolax.parser import HTMLParser

        from ..extract.cascade import _apply

        if not recipe.spec_containers:
            return
        tree = HTMLParser(body)
        for container in recipe.spec_containers:
            nodes = tree.css(container)
            if not nodes:
                continue
            if recipe.spec_pairs and recipe.spec_key and recipe.spec_value:
                keys = [n for n in nodes[0].doc.css(recipe.spec_key[0].a)] if False else []
                keys = [k for rule in recipe.spec_key[:1] for n in nodes
                        for k in n.css(rule.a)]
                values = [v for rule in recipe.spec_value[:1] for n in nodes
                          for v in n.css(rule.a)]
                for key, value in zip(keys, values):
                    offer.add_spec(clean(key.text()), clean(value.text()))
                if offer.specs:
                    return
            for node in nodes:
                if recipe.spec_split:
                    # One cell holding "Key: value" lines (Geekbuying and most
                    # other shops that write specifications as prose in a table).
                    value = ""
                    for rule in recipe.spec_value:
                        value = _apply_line(rule, node, recipe)
                        if value:
                            break
                    for line in value.split(recipe.spec_split):
                        line = line.strip()
                        if ":" not in line:
                            continue
                        key, _, rest = line.partition(":")
                        offer.add_spec(key, rest)
                    continue
                key = value = ""
                for rule in recipe.spec_key:
                    key = _apply(rule, node, {}, recipe)
                    if key:
                        break
                for rule in recipe.spec_value:
                    value = _apply(rule, node, {}, recipe)
                    if value:
                        break
                if key and value and key != value and len(key) <= 60:
                    offer.add_spec(key, value)
            if offer.specs:
                return


def _apply_line(rule, node, recipe) -> str:
    """Like cascade._apply, but keeps line breaks.

    A spec cell is usually "Key: value" lines separated by <br>, so the text is
    asked for with a newline separator; plain text() would run them all together
    and the split would have nothing to split on.
    """
    from ..extract.cascade import _apply
    from ..util.text import clean

    if rule.op == "css":
        found = node.css_first(rule.a)
        return "\n".join(clean(part) for part in
                         (found.text(separator="\n").split("\n") if found else [])
                         if clean(part))
    return _apply(rule, node, {}, recipe)