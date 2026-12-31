"""Every shipped recipe must be valid and must still read its saved page.

Two jobs:

  * structural: each recipe parses, has the required keys and a real tier, and
    points at a site that exists in the registry.
  * behavioural: each recipe still finds at least the gate the repair would
    demand on its own fixture -- 90% of the listings recorded when the fixture was
    captured, with the required fields and a sane price ratio.

Also reports which enabled sites have no recipe yet, so migration progress is
visible in the same run.
"""

from __future__ import annotations

import sys

from recipe_helpers import Failures

from shoppinghub.config import load_crawl_config
from shoppinghub.extract.cascade import extract
from shoppinghub.extract.recipe import RecipeError, load_recipe, recipe_sites
from shoppinghub.fixtures import has_fixture, load_html, load_manifest
from shoppinghub.scrapers.registry import ADAPTERS

F = Failures()

# Sites still on their legacy adapter. Delete a name here when its recipe lands.
# Sites still on their old adapter, and why. Every one is deliberate rather than
# unfinished: aliexpress/bestbuy/ebay/octopart run official APIs, 1688/taobao/tmall
# run the provider path, temu uses a hosted no-login scraper (or a saved session).
# alibaba and greetbuy are disabled in config.yaml and so do not appear here.
NOT_MIGRATED = {
    "aliexpress", "1688", "taobao", "tmall", "temu",
}


def main() -> int:
    print("shipped recipes")
    sites = recipe_sites()
    F.check(bool(sites), "there is at least one recipe")
    for site in sites:
        F.check(site in ADAPTERS, f"{site}: is a known adapter")
        try:
            recipe = load_recipe(site, "search")
        except RecipeError as e:
            F.check(False, f"{site}: does not parse ({e})")
            continue
        F.check(recipe is not None, f"{site}: loads")
        if recipe is None:
            continue
        F.check(bool(recipe.required), f"{site}: declares required fields")

        if not has_fixture(site):
            print(f"    --    {site}: no fixture, behaviour not checked")
            continue
        html = load_html(site, "search.html") or ""
        recorded = int(load_manifest(site).get("offers_parsed") or 0)
        floor = max(3, int(recorded * 0.9)) if recorded else 3
        result = extract(recipe, html)
        F.check(result.ok, f"{site}: extracts ok")
        F.check(len(result.records) >= floor,
                f"{site}: {len(result.records)} records (gate {floor})")
        # A JSON ladder counts as priced: it prices the listing better than a single
        # number would.
        priced = sum(1 for r in result.records if r.get("price") or r.get("tiers"))
        F.check(priced / max(1, len(result.records)) >= recipe.min_priced_ratio,
                f"{site}: {priced}/{len(result.records)} priced "
                f"(gate {recipe.min_priced_ratio:.0%})")
        missing = [r for r in result.records
                   if any(not r.get(f) for f in recipe.required)]
        F.check(not missing, f"{site}: every record has the required fields")
        zero = [r for r in result.records if r.get("price") in ("0", "0.0", "0.00")
                or (r.get("tiers") and '"price": 0' in r["tiers"].replace(" ", ""))]
        F.check(not zero, f"{site}: no record priced at zero")

    print("\nmigration coverage")
    cfg = load_crawl_config()
    missing_recipes = sorted(
        k for k in (cfg.enabled_sites() or ADAPTERS)
        if cfg.site(k).get("enabled", True) and not (load_recipe_safe(k))
    )
    unmigrated = missing_recipes
    F.check(unmigrated == sorted(NOT_MIGRATED),
            f"enabled sites without a recipe match NOT_MIGRATED "
            f"(have: {', '.join(unmigrated) or 'none'})")
    return F.done("recipe contract")


def load_recipe_safe(site: str):
    try:
        return load_recipe(site, "search")
    except RecipeError:
        return None


if __name__ == "__main__":
    raise SystemExit(main())