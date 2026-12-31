"""Shared setup for the extraction-recipe tests.

Every recipe test needs the same three things: isolated storage (so a test never
touches the real recipe folder), a way to build a small HTML page in memory, and a
way to write a recipe. Kept here so the test files stay about behaviour.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_recipe_"))
os.environ.setdefault("SHOPPINGHUB_DB_URL", f"sqlite:///{(_TMP / 't.db').as_posix()}")
os.environ.setdefault("SHOPPINGHUB_MEDIA_DIR", str(_TMP / "media"))
# Learned recipes go here, never into shoppinghub/recipes/.
os.environ.setdefault("SHOPPINGHUB_RECIPE_DIR", str(_TMP / "recipes"))

TMP = _TMP


def card_page(n: int = 4, *, cls: str = "card", price: str = "9.99") -> str:
    """A listing page with ``n`` cards, shaped like the real ones."""
    cards = []
    for i in range(1, n + 1):
        cards.append(
            f'<li class="{cls}">'
            f'<div class="body"><a href="https://example.test/item/thing-{1000 + i}.html" '
            f'title="Thing number {i}"><img src="https://cdn.example.test/{i}.jpg"></a>'
            f'<span class="price">${price}</span>'
            f'<span class="name">Thing number {i}</span></div></li>'
        )
    return (
        "<!doctype html><html><head><title>Results</title></head><body>"
        f'<ul class="results">{"".join(cards)}</ul>'
        "</body></html>"
    )


CARD_FIELDS = {
    "url": [{"attr": {"selector": "a[href]", "name": "href"}}],
    "title": [{"attr": {"selector": "a[href]", "name": "title"}}, {"css": ".name"}],
    "site_product_id": [{"regex": {"from": "url", "pattern": r"-(\d+)\.html"}}],
    "price": [{"css": ".price"}],
    "image": [{"attr": {"selector": "img", "name": "src"}}],
}


def search_recipe(**over) -> dict:
    """A recipe that matches card_page(), overridable per test."""
    base = {
        "site": "example",
        "phase": "search",
        "version": 1,
        "verified": "2026-12-27",
        "base_url": "https://example.test",
        "required": ["url", "title", "site_product_id"],
        "validators": {"min_records": 1, "min_priced_ratio": 0.5},
        "tiers": [
            {"kind": "selectors", "containers": [".card", ".item.product"],
             "fields": CARD_FIELDS},
        ],
    }
    base.update(over)
    return base


class Failures(list):
    def check(self, ok: bool, label: str) -> None:
        print(("    ok    " if ok else "    FAIL  ") + label)
        if not ok:
            self.append(label)

    def done(self, title: str) -> int:
        if self:
            print(f"\n{len(self)} FAILURES in {title}")
            for f in self:
                print("  - " + f)
            return 1
        print(f"\n{title} OK")
        return 0