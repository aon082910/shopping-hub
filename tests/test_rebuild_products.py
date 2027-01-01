"""`shoppinghub rebuild-products` recomputes every product's rollups from its listings.

rebuild_product runs only when a listing is ingested, so products whose rollups went
stale (for example a lowest price kept after every listing lost its price, fixed in
1.2.8) stay wrong until their next crawl. The command fixes all of them at once.
Batches commit one by one; --dry-run reports without saving. Only products whose
searchable fields changed are re-indexed.
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_rebuild_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from shoppinghub import cli  # noqa: E402
from shoppinghub.db.models import CanonicalProduct, Offer, Site  # noqa: E402
from shoppinghub.db.search import search_product_ids  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402

FAILS: list[str] = []


def check(label, got, want):
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def run(*args: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(["rebuild-products", *args])
    return code, out.getvalue()


def seed() -> dict[str, int]:
    """Five products with rollups that no longer match their listings, one correct."""
    with session_scope() as s:
        a = Site(key="rbA", name="Rebuild A", base_url="https://a.example")
        b = Site(key="rbB", name="Rebuild B", base_url="https://b.example")
        s.add_all([a, b])
        s.flush()

        def product(slug, title, **kw):
            p = CanonicalProduct(slug=slug, title_en=title, **kw)
            s.add(p)
            s.flush()
            return p

        def offer(p, site, n, price, active=True, title="x"):
            s.add(Offer(site_id=site.id, site_product_id=f"{p.slug}-{n}",
                        url=f"https://x.example/{p.slug}/{n}", title_raw=title,
                        title_en=title, source_lang="en", canonical_id=p.id,
                        price_usd=price, is_active=active))

        # Every listing lost its price, but the product still shows $4.
        lost = product("lost-price", "Lost price", best_price_usd=4.0, max_price_usd=9.0,
                       best_price_site_id=a.id, is_active=True)
        offer(lost, a, 1, None)
        offer(lost, b, 2, None)
        # The cheaper listing went up; the product still shows the old low.
        moved = product("moved-price", "Moved price", best_price_usd=2.0, max_price_usd=8.0,
                        best_price_site_id=a.id, is_active=True)
        offer(moved, a, 1, 12.0)
        offer(moved, b, 2, 8.0)
        # No active listing left, but the product is still active.
        gone = product("gone", "Gone", best_price_usd=5.0, max_price_usd=5.0,
                       best_price_site_id=a.id, is_active=True)
        offer(gone, a, 1, 5.0, active=False)
        # An active listing, but the product was left inactive.
        back = product("back", "Back", is_active=False)
        offer(back, b, 1, 6.0)
        # Title on the product is stale; the search index should follow the rebuild.
        renamed = product("renamed", "Old stale name", best_price_usd=3.0, max_price_usd=3.0,
                          best_price_site_id=a.id, is_active=True)
        offer(renamed, a, 1, 3.0, title="Zebrafish aquarium heater")
        # Already correct.
        fine = product("fine", "Fine", best_price_usd=7.0, max_price_usd=7.0,
                       best_price_site_id=b.id, is_active=True)
        offer(fine, b, 1, 7.0)
        return {p.slug: p.id for p in (lost, moved, gone, back, renamed, fine)}, a.id, b.id


def state(pid: int) -> tuple:
    with session_scope() as s:
        p = s.get(CanonicalProduct, pid)
        return (p.best_price_usd, p.max_price_usd, p.best_price_site_id, p.is_active)


def main() -> int:
    init_db()
    ids, a_id, b_id = seed()
    before = {slug: state(pid) for slug, pid in ids.items()}

    print("dry run")
    code, out = run("--dry-run", "--batch-size", "2")
    check("exit code", code, 0)
    check("report", "Checked 6 products; 4 had a stale price or status "
          "(4 price rollups, 1 reactivated, 1 deactivated)." in out, True)
    check("says nothing saved", "Dry run: nothing was saved." in out, True)
    check("nothing saved", {slug: state(pid) for slug, pid in ids.items()}, before)

    print("real run, batches of 2")
    code, out = run("--batch-size", "2")
    check("exit code", code, 0)
    check("report", out.startswith("Checked 6 products; 4 had a stale price or status"), True)
    check("says saved", "Saved." in out, True)
    # Titles move to the listings' English title on five products ("gone" has no
    # active listing, so its rebuild stops early and its title stays).
    check("re-indexes only products whose searchable fields changed",
          "Re-indexed 5 products" in out, True)
    check("lost price cleared", state(ids["lost-price"]), (None, None, None, True))
    check("moved price follows listings", state(ids["moved-price"]), (8.0, 12.0, b_id, True))
    check("no active listing: inactive, rollup cleared", state(ids["gone"]), (None, None, None, False))
    check("active listing: reactivated", state(ids["back"]), (6.0, 6.0, b_id, True))
    check("correct product unchanged", state(ids["fine"]), before["fine"])

    with session_scope() as s:
        hits = [pid for pid, _ in search_product_ids(s, "zebrafish", limit=10)]
        check("search index follows the rebuilt title", ids["renamed"] in hits, True)
        check("rebuilt title", s.get(CanonicalProduct, ids["renamed"]).title_en,
              "Zebrafish aquarium heater")

    print("second run finds nothing to do")
    code, out = run()
    check("idempotent", "6 products; 0 had a stale" in out, True)
    check("nothing changed, nothing re-indexed", "Re-indexed 0 products" in out, True)

    if FAILS:
        print(f"\n{len(FAILS)} check(s) failed")
        return 1
    print("\nrebuild-products OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
