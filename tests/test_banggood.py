"""Banggood: the recipe path against the saved live page (2026-12-16 capture).

Banggood's hand-written adapter is gone; parsing lives in
`shoppinghub/recipes/banggood/`. These checks replay the committed fixture through
the real adapter and confirm the search record and the product page.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_banggood_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from shoppinghub.fixtures import bind_fixture, has_fixture, load_manifest  # noqa: E402
from shoppinghub.scrapers.registry import get_adapter  # noqa: E402

FAILS: list[str] = []


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def main() -> int:
    if not has_fixture("banggood"):
        print("SKIP: no banggood fixture")
        return 0

    adapter = get_adapter("banggood")
    bind_fixture(adapter, "banggood")
    keyword = load_manifest("banggood").get("keyword") or "usb hub"
    offers = list(adapter.search(keyword, max_pages=1))
    check("listings parsed", len(offers) >= 3, True)
    check("ids unique", len({o.site_product_id for o in offers}), len(offers))
    check("all have a title", all(o.title for o in offers), True)
    check("all have an absolute url", all(o.url.startswith("http") for o in offers), True)
    check("all have an image", all(o.image_urls for o in offers), True)

    if offers:
        enriched = adapter.fetch_detail(offers[0])
        check("detail fetched", enriched.detail_fetched, True)
        check("detail yields specs or a description",
              bool(enriched.specs) or bool(enriched.description), True)
    adapter.close()

    print("-" * 72)
    print(f"{len(FAILS)} failure(s)" if FAILS else "All passed.")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
