"""Repairing a recipe, and the gate that decides whether the repair is kept.

An LLM will happily return a plausible selector that matches nothing. So nothing it
suggests is trusted: the candidate is run against the same page and only saved if it
clears the gate (enough records, required fields, prices, URL shape). Everything
here uses a canned model answer, so the test is offline and deterministic.
"""

from __future__ import annotations

import json
import sys

from recipe_helpers import Failures, card_page, search_recipe

from shoppinghub.extract import recipe as recipe_mod
from shoppinghub.extract.cascade import extract
from shoppinghub.extract.heal import cooldown_active, heal
from shoppinghub.extract.recipe import load_recipe, parse_recipe, save_recipe

F = Failures()


class FakeLlm:
    def __init__(self, payload):
        self.payload = payload
        self.prompts = []

    def complete(self, system: str, user: str) -> str:
        self.prompts.append(user)
        if isinstance(self.payload, str):
            return self.payload
        return json.dumps(self.payload)


def broken_page() -> str:
    return card_page(4).replace("card", "x9f2c")


def good_answer() -> dict:
    return {
        "kind": "selectors",
        "containers": [".x9f2c"],
        "fields": {
            "url": [{"attr": {"selector": "a[href]", "name": "href"}}],
            "title": [{"attr": {"selector": "a[href]", "name": "title"}}],
            "site_product_id": [{"regex": {"from": "url", "pattern": r"-(\d+)\.html"}}],
            "price": [{"css": ".price"}],
        },
    }


def fresh() -> None:
    """Empty the learned-recipe folder and reset the cooldown clock."""
    for path in recipe_mod.override_root().glob("*.yaml"):
        path.unlink()
    recipe_mod._LAST_HEAL.clear()


def seed(answer=None) -> object:
    save_recipe(parse_recipe(search_recipe(site="hea lex"[:0] or "helix")), "example")
    return answer


def run() -> None:
    fresh()
    recipe = parse_recipe(search_recipe())
    html = card_page(4)
    assert extract(recipe, html).ok

    print("already healthy")
    out = heal(recipe, html, FakeLlm(good_answer()), baseline=4)
    F.check(not out.saved, "a working page is not repaired")
    F.check(out.reason == "already ok", f"reason says so ({out.reason})")

    print("\nbroken page")
    broken = broken_page()
    F.check(not extract(recipe, broken).ok, "the renamed page fails the old recipe")

    print("\ngood answer")
    llm = FakeLlm(good_answer())
    out = heal(recipe, broken, llm, baseline=4)
    F.check(out.saved, f"the good answer is saved ({out.reason})")
    F.check(out.version == 2, f"version bumped to 2 (got {out.version})")
    F.check(llm.prompts, "the model was actually asked")
    saved = load_recipe("example", "search")
    F.check(saved is not None and len(extract(saved, broken).records) == 4,
            "the saved recipe reads the broken page")
    F.check(saved.version == 2, "the saved recipe carries the new version")
    F.check(saved.learned, "the saved recipe is marked as learned")

    print("\ncooldown")
    F.check(cooldown_active("example"), "the cooldown is now on")
    again = heal(parse_recipe(search_recipe()), broken, FakeLlm(good_answer()),
                 baseline=4, force=True)
    F.check(again.saved, "force ignores the cooldown")
    F.check(not heal(parse_recipe(search_recipe()), broken, FakeLlm(good_answer()),
                     baseline=4).saved, "without force the cooldown refuses")

    print("\nbad answers")
    fresh()
    for label, payload, baseline in (
        ("selector matches nothing", {**good_answer(), "containers": [".nope"]}, 4),
        ("finds only one record", good_answer(), 20),
        ("no fields at all", {**good_answer(), "fields": {}}, 4),
        ("not json", "I think the price is in a span.", 4),
        ("wrong shape", {"containers": [".x9f2c"]}, 4),
        ("truncated json", '{"kind": "selectors", "containers": [".x9f2c",}', 4),
        ("object with a trailing comma and no braces",
         "Here you go: {kind: selectors}", 4),
    ):
        out = heal(parse_recipe(search_recipe()), broken, FakeLlm(payload),
                   baseline=baseline)
        F.check(not out.saved, f"{label}: refused ({out.reason})")

    print("\nprose around the object")
    prose = ("Let me look at the page. The cards are in .x9f2c and the price is "
             "in .price.\\n\\n" + json.dumps(good_answer()) + "\\n\\nHope that helps.")
    out = heal(parse_recipe(search_recipe()), broken, FakeLlm(prose), baseline=4,
               force=True)
    F.check(out.saved, f"an object inside prose is found and saved ({out.reason})")

    print("\nversion history")
    fresh()
    for _ in range(4):
        heal(parse_recipe(search_recipe()), broken, FakeLlm(good_answer()),
             baseline=4, force=True)
    versions = sorted(p.name for p in recipe_mod.override_root().glob("example-v*.yaml"))
    F.check(len(versions) == 3, f"only the newest 3 versions are kept ({versions})")

    F.check(load_recipe("example", "search").version == 5, "the newest is version 5")


def main() -> int:
    try:
        run()
    except AssertionError as e:
        F.check(False, f"setup assertion: {e}")
    return F.done("recipe heal")


if __name__ == "__main__":
    raise SystemExit(main())