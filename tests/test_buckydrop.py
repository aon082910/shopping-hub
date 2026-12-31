"""BuckyDrop: the recipe path against the saved live page.

BuckyDrop's hand-written adapter is gone; parsing lives in
`shoppinghub/recipes/buckydrop/search.yaml` (its endpoint called from inside the
browser tab that the site's cookie needs). These checks replay the committed
fixture through the real adapter.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_buckydrop_"))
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
    if not has_fixture("buckydrop"):
        print("SKIP: no buckydrop fixture")
        return 0

    adapter = get_adapter("buckydrop")
    bind_fixture(adapter, "buckydrop")
    keyword = load_manifest("buckydrop").get("keyword") or "usb hub"
    offers = list(adapter.search(keyword, max_pages=1))
    check("listings parsed", len(offers) >= 3, True)
    check("ids unique", len({o.site_product_id for o in offers}), len(offers))
    check("all priced", all(o.price_min for o in offers), True)
    check("all have a real 1688 url",
          all(o.url.startswith("https://detail.1688.com/") for o in offers), True)
    check("all have an image", all(o.image_urls for o in offers), True)
    check("offers are complete as fetched (no detail phase)",
          all(o.detail_fetched for o in offers), True)
    if offers:
        check("currency is CNY", offers[0].currency, "CNY")
    adapter.close()

    print("-" * 72)
    print(f"{len(FAILS)} failure(s)" if FAILS else "All passed.")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
