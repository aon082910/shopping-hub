"""The recipe rule engine: order, fallbacks, tolerance, dropping bad records."""

from __future__ import annotations

import json
import sys

from recipe_helpers import Failures, card_page, search_recipe

from shoppinghub.extract.cascade import Tier, extract
from shoppinghub.extract.recipe import Recipe, RecipeError, parse_recipe

F = Failures()


def refuses(data: dict, label: str) -> None:
    try:
        parse_recipe(data)
    except RecipeError as e:
        F.check(True, f"{label}: refused ({e})")
    else:
        F.check(False, f"{label}: accepted, should have been refused")


def main() -> int:
    print("recipe parsing")
    good = parse_recipe(search_recipe())
    F.check(isinstance(good, Recipe), "a complete recipe parses")
    F.check(good.tiers[0].kind == "selectors", "the tier kind is read")
    F.check(not parse_recipe(search_recipe(fields_extra=None)).errors,
            "no warnings on a plain recipe")

    print("\nrefusals")
    base = search_recipe()
    for key in ("site", "phase", "tiers"):
        broken = dict(base)
        broken.pop(key)
        refuses(broken, f"missing {key}")
    refuses(search_recipe(tiers=[]), "no tiers")
    refuses(search_recipe(tiers=[{"kind": "magic", "fields": {}}]), "unknown tier kind")
    refuses(search_recipe(tiers=[{"kind": "selectors"}]), "tier with no fields")
    refuses(search_recipe(required=[]), "no required fields")

    print("\nselector tier")
    page = card_page(4)
    result = extract(good, page)
    F.check(result.ok, "the page is extracted")
    F.check(len(result.records) == 4, f"4 records (got {len(result.records)})")
    F.check(result.tier == Tier.SELECTORS, "the selector tier answered")
    first = result.records[0] if result.records else {}
    F.check(first.get("title") == "Thing number 1", "title from the first rule")
    F.check(first.get("price") == "$9.99", "price is returned as written")
    F.check(first.get("site_product_id") == "1001", "id from the url regex")
    F.check(str(first.get("url", "")).startswith("https://example.test/"),
            "url kept absolute")

    print("\nfallbacks")
    two_tier = parse_recipe(search_recipe(tiers=[
        {"kind": "selectors", "containers": [".nope", ".card"],
         "fields": search_recipe()["tiers"][0]["fields"]},
    ]))
    F.check(len(extract(two_tier, page).records) == 4,
            "the second container candidate is used")

    fallback_rule = parse_recipe(search_recipe(tiers=[
        {"kind": "selectors", "containers": [".card"], "fields": {
            "url": [{"attr": {"selector": "a[href]", "name": "href"}}],
            "title": [{"css": ".missing"}, {"css": ".name"}],
            "site_product_id": [{"regex": {"from": "url", "pattern": r"-(\d+)\.html"}}],
        }},
    ]))
    F.check(extract(fallback_rule, page).records[0]["title"] == "Thing number 1",
            "a rule that matches nothing falls through to the next one")

    print("\ndropping bad records")
    strict = parse_recipe(search_recipe(tiers=[
        {"kind": "selectors", "containers": [".card"], "fields": {
            "url": [{"attr": {"selector": "a[href]", "name": "href"}}],
            "title": [{"css": ".name"}],
            "site_product_id": [{"regex": {"from": "url", "pattern": r"-(\d+)\.html"}}],
            "price": [{"css": ".price"}],
        }},
    ], required=["url", "title", "site_product_id", "price"]))
    half = card_page(4).replace('class="price"', 'class="cost"', 2)
    got = extract(strict, half)
    F.check(len(got.records) == 2, f"2 of 4 kept, priced ones only (got {len(got.records)})")
    F.check(got.dropped == 2, "the dropped records are counted")

    print("\ndedupe")
    twice = card_page(2).replace("items", "items") + card_page(2)
    F.check(len(extract(good, twice).records) == 2, "one record per product id")

    print("\nrelative urls")
    relative = parse_recipe(search_recipe(base_url="https://example.test"))
    href = extract(relative, card_page(1).replace(
        "https://example.test/item/", "/item/"))
    F.check(href.records[0]["url"] == "https://example.test/item/thing-1001.html",
            "a path-only url becomes absolute")

    print("\njson_blob tier")
    blob = {"data": {"items": [{"u": "/item/thing-2001.html", "t": "Blob thing",
                                "p": "12.00", "id": 2001}]}}
    blob_page = ("<html><body><script>window.__DATA__ = "
                 + json.dumps(blob["data"]) + ";</script></body></html>")
    from_blob = parse_recipe(search_recipe(tiers=[
        {"kind": "json_blob", "blob_names": ["__DATA__"], "records_path": "items",
         "fields": {
             "url": [{"json": "u"}],
             "title": [{"json": "t"}],
             "price": [{"json": "p"}],
             "site_product_id": [{"json": "id"}],
         }},
        {"kind": "selectors", "containers": [".card"],
         "fields": search_recipe()["tiers"][0]["fields"]},
    ], base_url="https://example.test"))
    blob_result = extract(from_blob, blob_page)
    F.check(blob_result.tier == Tier.JSON_BLOB, "the blob tier answers first")
    F.check(blob_result.records[0]["site_product_id"] == "2001", "id from the blob")
    F.check(blob_result.records[0]["url"] == "https://example.test/item/thing-2001.html",
            "blob url made absolute")

    print("\njsonld tier")
    ld = {"@type": "Product", "url": "/item/thing-3001.html",
          "name": "LD thing", "offers": {"price": "5.00", "priceCurrency": "USD"}}
    ld_page = ('<html><body><script type="application/ld+json">'
               + json.dumps(ld) + "</script></body></html>")
    from_ld = parse_recipe(search_recipe(tiers=[
        {"kind": "jsonld", "fields": {
            "url": [{"json": "url"}],
            "title": [{"json": "name"}],
            "price": [{"json": "offers.price"}],
            "site_product_id": [{"regex": {"from": "url", "pattern": r"-(\d+)\.html"}}],
        }},
    ], base_url="https://example.test"))
    ld_result = extract(from_ld, ld_page)
    F.check(ld_result.tier == Tier.JSONLD, "the jsonld tier answers")
    F.check(ld_result.records[0]["title"] == "LD thing", "title from the ld node")

    print("\nprice ladders")
    ladder = parse_recipe(search_recipe(tiers=[
        {"kind": "json_blob", "blob_names": ["__DATA__"], "records_path": "items",
         "fields": {
             "url": [{"json": "u"}],
             "title": [{"json": "t"}],
             "site_product_id": [{"json": "id"}],
             "tiers": [{"ladder": {"path": "prices", "qty": "qty",
                                   "price": "usd", "currency": "ccy"}}],
         }},
    ], base_url="https://example.test"))
    ladder_page = ("<html><body><script>window.__DATA__ = " + json.dumps({
        "items": [{"u": "/item/thing-4001.html", "t": "Ladder thing", "id": 4001,
                   "prices": [{"qty": 1, "usd": 2.5, "ccy": "USD"},
                              {"qty": 10, "usd": 2.1, "ccy": "USD"}]}]
    }) + ";</script></body></html>")
    ladder_result = extract(ladder, ladder_page)
    F.check(ladder_result.ok, "the ladder page is extracted")
    tiers = json.loads(ladder_result.records[0]["tiers"])
    F.check(tiers == [{"qty": 1, "price": 2.5, "currency": "USD"},
                      {"qty": 10, "price": 2.1, "currency": "USD"}],
            f"the ladder is carried as JSON (got {tiers})")

    print("\nflight payload (Next.js / Apollo)")
    from shoppinghub.extract.jsonextract import objects_by_key, objects_containing
    payload = json.dumps({"skuId": "1", "name": {"short": "Thing"},
                          "buyingOptions": [{"skuId": "1"}]})
    flight = ('<html><body><script>self.__next_f.push([1,'
              + json.dumps(payload) + '])</script></body></html>')
    objs = list(objects_by_key(flight, "buyingOptions"))
    F.check(len(objs) == 1 and objs[0][0]["skuId"] == "1",
            "a JSON key in a flight chunk is found")
    F.check(list(objects_containing(flight, "buyingOptions",
                                    ["skuId", "name"]))[0]["name"]["short"] == "Thing",
            "the enclosing object is found by its key and fields")

    print("\nnothing found")
    empty = extract(good, "<html><body><p>no results</p></body></html>")
    F.check(not empty.ok, "a page with no cards is not ok")
    F.check(empty.records == [], "and returns no records")

    return F.done("recipe rules")


if __name__ == "__main__":
    raise SystemExit(main())