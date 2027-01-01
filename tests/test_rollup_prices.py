"""Price rollups on a canonical product follow its offers, including losing a price.

A product whose offers all drop their price (listing now says "price on request",
or the parser stopped finding one) must not keep showing the last known lowest
price. Before the fix, rebuild_product left best_price_usd, best_price_site_id and
max_price_usd untouched when no active offer had a price.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_rollup_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from shoppinghub.db.models import CanonicalProduct, Offer, Site  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from shoppinghub.pipeline.matching import rebuild_product  # noqa: E402

FAILS: list[str] = []


def check(label, got, want):
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def main() -> int:
    init_db()
    with session_scope() as s:
        a = Site(key="rolla", name="Roll A", base_url="https://a.example")
        b = Site(key="rollb", name="Roll B", base_url="https://b.example")
        s.add_all([a, b])
        s.flush()
        p = CanonicalProduct(slug="rollup-test", title_en="Rollup test product")
        s.add(p)
        s.flush()
        o1 = Offer(site_id=a.id, site_product_id="1", url="https://a.example/1",
                   title_raw="x", canonical_id=p.id, price_usd=4.0, is_active=True)
        o2 = Offer(site_id=b.id, site_product_id="2", url="https://b.example/2",
                   title_raw="x", canonical_id=p.id, price_usd=9.0, is_active=True)
        s.add_all([o1, o2])
        s.flush()

        print("both offers priced")
        rebuild_product(s, p)
        check("best price", p.best_price_usd, 4.0)
        check("best price site", p.best_price_site_id, a.id)
        check("max price", p.max_price_usd, 9.0)

        print("cheapest offer loses its price")
        o1.price_usd = None
        s.flush()
        rebuild_product(s, p)
        check("best price moves to the other offer", p.best_price_usd, 9.0)
        check("best price site moves", p.best_price_site_id, b.id)
        check("max price", p.max_price_usd, 9.0)

        print("no offer has a price")
        o2.price_usd = None
        s.flush()
        rebuild_product(s, p)
        check("product stays active", p.is_active, True)
        check("best price cleared", p.best_price_usd, None)
        check("best price site cleared", p.best_price_site_id, None)
        check("max price cleared", p.max_price_usd, None)

        print("a price comes back")
        o2.price_usd = 7.5
        s.flush()
        rebuild_product(s, p)
        check("best price restored", p.best_price_usd, 7.5)
        check("best price site restored", p.best_price_site_id, b.id)

    if FAILS:
        print(f"\n{len(FAILS)} check(s) failed")
        return 1
    print("\nrollup prices OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
