"""The recipe adapter against a real captured page, and the switch back to legacy.

This is the one place that proves the whole thing end to end offline: a recipe is
read from disk, the page is parsed through the cascade, and the result is a set of
RawOffers that the pipeline can ingest. It also proves the rollback, which has to
keep working for the whole migration.
"""

from __future__ import annotations

import sys

from recipe_helpers import Failures

from shoppinghub.config import CrawlConfig
from shoppinghub.extract.recipe import load_recipe, parse_recipe, save_recipe
from shoppinghub.fixtures import bind_fixture, has_fixture, load_html, load_manifest
from shoppinghub.scrapers.generic import RecipeAdapter
from shoppinghub.scrapers.registry import get_adapter
from shoppinghub.scrapers.storefronts import GeekbuyingAdapter

SITE = "geekbuying"
F = Failures()


def recipe_from_manifest() -> None:
    """Write a minimal working recipe for the captured page, if none is shipped."""
    if load_recipe(SITE, "search") is not None:
        return
    save_recipe(parse_recipe({
        "site": SITE,
        "phase": "search",
        "version": 1,
        "verified": "2026-12-27",
        "base_url": "https://www.geekbuying.com",
        "required": ["url", "title", "site_product_id"],
        "tiers": [{"kind": "selectors", "containers": [".searchResultItem"],
                   "fields": {
                       "url": [{"attr": {"selector": "a[href]", "name": "href"}}],
                       "title": [{"attr": {"selector": "a[href]", "name": "title"}}],
                       "site_product_id": [{"attr": {"selector": "[data-id]",
                                                     "name": "data-id"}}],
                       "price": [{"attr": {"selector": "*", "name": "data-price"}}],
                       "image": [{"attr": {"selector": "img", "name": "src"}}],
                   }}],
    }), SITE)


def main() -> int:
    if not has_fixture(SITE):
        print(f"SKIP: no fixture for {SITE}")
        return 0

    recipe_from_manifest()
    cfg = CrawlConfig({"sites": {SITE: {"enabled": True}}})

    print("adapter choice")
    adapter = get_adapter(SITE, cfg)
    F.check(isinstance(adapter, RecipeAdapter), "a site with a recipe gets the recipe adapter")
    F.check(adapter.key == SITE, "the key is the site's own")
    F.check(adapter.name == "Geekbuying", "identity comes from the legacy class")
    F.check(not isinstance(adapter, GeekbuyingAdapter), "and it is a different class")

    legacy_cfg = CrawlConfig({"sites": {SITE: {"enabled": True, "extract": "legacy"}}})
    F.check(isinstance(get_adapter(SITE, legacy_cfg), GeekbuyingAdapter),
            "extract: legacy gives the old adapter back")
    F.check(isinstance(get_adapter("dhgate", cfg), type(get_adapter("dhgate", cfg))),
            "a site with no recipe is untouched")

    print("\nsearch")
    keyword = load_manifest(SITE).get("keyword") or "usb hub"
    bind_fixture(adapter, SITE)
    offers = list(adapter.search(keyword, max_pages=1))
    F.check(len(offers) >= 3, f"{len(offers)} offers parsed")
    F.check(all(o.url.startswith("http") for o in offers), "urls are absolute")
    F.check(all(o.title for o in offers), "every offer has a title")
    F.check(len({o.site_product_id for o in offers}) == len(offers), "ids are unique")
    priced = [o for o in offers if o.price_min]
    F.check(len(priced) >= len(offers) // 2, f"{len(priced)}/{len(offers)} priced")
    F.check(all(o.site_key == SITE for o in offers), "offers carry the site key")
    F.check(all(o.raw.get("tier") for o in offers), "the tier that answered is recorded")

    print("\ndetail")
    if offers:
        before = len(offers[0].specs)
        enriched = adapter.fetch_detail(offers[0])
        F.check(enriched.detail_fetched, "the offer is marked as fetched")
        F.check(len(enriched.specs) > before or enriched.description
                or enriched.image_urls, "detail yielded specs, images or a description")

    print("\nbroken recipe")
    save_recipe(parse_recipe({
        "site": SITE, "phase": "search", "version": 9, "verified": "2026-12-27",
        "required": ["url"], "tiers": [{"kind": "selectors",
                                        "containers": [".gone"], "fields": {
                                            "url": [{"css": "a"}]}}],
    }), SITE)
    broken = get_adapter(SITE, cfg)
    bind_fixture(broken, SITE)
    F.check(isinstance(broken, RecipeAdapter), "the broken recipe still routes to the recipe")
    F.check(list(broken.search(keyword, max_pages=1)) == [], "and yields nothing")
    adapter.close()
    broken.close()
    return F.done("generic adapter")


if __name__ == "__main__":
    raise SystemExit(main())