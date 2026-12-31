"""Search facet counts cover every matching product, not only the page shown.

Before the fix, /search and /category built their facets from the 36 products on
the current page, so a brand with 40 matches showed "(36)" or less, and filters
looked emptier than they were. compute_facets now aggregates over the full match
(all pages) as a SQL subquery. Each facet leaves out only its own filter and its
links keep every other filter, so a count is what its click returns.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_facets_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from shoppinghub.api import main as api_main  # noqa: E402
from shoppinghub.api.main import PAGE_SIZE, compute_facets, product_match, query_products  # noqa: E402
from shoppinghub.db.models import CanonicalProduct, Offer, Site  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from signin_helpers import signed_in  # noqa: E402

FAILS: list[str] = []
N = 50  # more than one page


def check(label, got, want):
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def seed() -> None:
    """50 products: 40 Alpha (0-39) + 10 Beta (40-49).
    Site A sells 0-44, site B sells 0-9 and 45-49. B needs a buying agent.
    The first 20 cost $3 (under $5), the rest $30 ($20-$50)."""
    with session_scope() as s:
        a = Site(key="facA", name="Facet A", base_url="https://a.example")
        b = Site(key="facB", name="Facet B", base_url="https://b.example", needs_agent=True)
        s.add_all([a, b])
        s.flush()
        for i in range(N):
            p = CanonicalProduct(
                slug=f"facet-{i}", title_en=f"Facet product {i}",
                brand="Alpha" if i < 40 else "Beta",
                best_price_usd=3.0 if i < 20 else 30.0,
            )
            s.add(p)
            s.flush()
            if i < 45:
                s.add(Offer(site_id=a.id, site_product_id=f"a{i}", url=f"https://a.example/{i}",
                            title_raw="x", canonical_id=p.id, price_usd=p.best_price_usd,
                            is_active=True))
            if i < 10 or i >= 45:
                s.add(Offer(site_id=b.id, site_product_id=f"b{i}", url=f"https://b.example/{i}",
                            title_raw="x", canonical_id=p.id, price_usd=p.best_price_usd,
                            is_active=True))


def by_name(rows, key):
    return {r[key]: r["count"] for r in rows}


def main() -> int:
    init_db()
    seed()
    assert N > PAGE_SIZE

    with session_scope() as s:
        print("no filter, page 1 of 2")
        m = product_match(s)
        rows, total = query_products(s, match=m, page=1)
        check("page holds one page only", len(rows), PAGE_SIZE)
        check("total", total, N)
        f = compute_facets(s, m)
        check("brand counts cover all pages", by_name(f["brands"], "name"), {"Alpha": 40, "Beta": 10})
        check("site counts cover all pages", by_name(f["sites"], "key"), {"facA": 45, "facB": 15})
        check("price counts cover all pages", by_name(f["prices"], "label"),
              {"under $5": 20, "$20-$50": 30})

        print("page 2 gives the same counts")
        rows2, _ = query_products(s, match=m, page=2)
        check("page 2 size", len(rows2), N - PAGE_SIZE)
        check("facets do not depend on the page", compute_facets(s, m), f)

        print("brand filter narrows the other facets, not its own")
        mb = product_match(s, brand="Beta")
        fb = compute_facets(s, mb)
        check("brand list keeps every brand", by_name(fb["brands"], "name"), {"Alpha": 40, "Beta": 10})
        check("sites", by_name(fb["sites"], "key"), {"facA": 5, "facB": 5})
        check("prices", by_name(fb["prices"], "label"), {"$20-$50": 10})

        print("site filter narrows the other facets, not its own")
        fa = compute_facets(s, product_match(s, site_key="facA"))
        check("other site shows its own total, not the overlap", by_name(fa["sites"], "key"),
              {"facA": 45, "facB": 15})
        check("brands on site A", by_name(fa["brands"], "name"), {"Alpha": 40, "Beta": 5})
        check("prices on site A", by_name(fa["prices"], "label"), {"under $5": 20, "$20-$50": 25})

        print("every count equals what its click returns")
        cases = [
            {}, {"brand": "Beta"}, {"site_key": "facA"}, {"site_key": "facB", "brand": "Alpha"},
            {"direct_only": True}, {"min_price": 0, "max_price": 5},
        ]
        for base in cases:
            fc = compute_facets(s, product_match(s, **base))
            for st in fc["sites"]:
                _, n = query_products(s, **{**base, "site_key": st["key"]})
                check(f"{base} site {st['key']}", n, st["count"])
            for pb in fc["prices"]:
                _, n = query_products(s, **{**base, "min_price": pb["min"], "max_price": pb["max"]})
                check(f"{base} price {pb['label']}", n, pb["count"])
            for br in fc["brands"]:
                _, n = query_products(s, **{**base, "brand": br["name"]})
                check(f"{base} brand {br['name']}", n, br["count"])

        print("direct only hides the agent-only site from the site facet")
        fd = compute_facets(s, product_match(s, direct_only=True))
        check("only site A", by_name(fd["sites"], "key"), {"facA": 45})

        print("query with no FTS hits")
        mq = product_match(s, q="zzzznomatch")
        check("empty match", mq.empty, True)
        check("no facets", compute_facets(s, mq), {"brands": [], "sites": [], "prices": []})
        check("no rows", query_products(s, match=mq), ([], 0))

    print("search page")
    client = signed_in(api_main.app)
    r = client.get("/search")
    check("status", r.status_code, 200)
    check("brand option shows full count", "Alpha (40)" in r.text, True)
    check("note says counts cover every product", "Counts cover every matching product" in r.text, True)

    print("facet links keep the other filters")
    r = client.get("/search?brand=Beta")
    check("site link keeps brand", 'brand=Beta&amp;site=facB' in r.text, True)
    check("price link keeps brand", 'brand=Beta&amp;min_price=20.0&amp;max_price=50.0' in r.text, True)
    r = client.get("/search?page=2")
    check("page 2 shows facets", "facetrow" in r.text, True)
    check("facet links drop the page", 'href="/search?site=facA"' in r.text, True)
    r = client.get("/search?site=facA&brand=Alpha")
    check("active site link clears the site", 'href="/search?brand=Alpha"' in r.text, True)

    print("page links are relative and keep the filters")
    r = client.get("/search")
    check("next page link", 'href="/search?page=2">Next</a>' in r.text, True)
    r = client.get("/search?site=facA&page=2")
    check("previous page link keeps the site", 'href="/search?site=facA&amp;page=1">Previous</a>' in r.text, True)
    r = client.get("/search?page=2&site=facA")
    check("page param replaced, not repeated", 'href="/search?site=facA&amp;page=1">Previous</a>' in r.text and r.text.count("page=") == r.text.count("&amp;page="), True)
    for url in ("/search", "/search?page=2", "/search?brand=Alpha"):
        r = client.get(url)
        check(f"no absolute links on {url}", 'href="http://testserver' in r.text, False)

    if FAILS:
        print(f"\n{len(FAILS)} check(s) failed")
        return 1
    print("\nsearch facets OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
