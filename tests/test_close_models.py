"""A K2 and a K2 Pro are two products, however alike their titles are."""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_models_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from sqlalchemy import select  # noqa: E402

from shoppinghub import cli  # noqa: E402
from shoppinghub.db.models import CanonicalProduct, Offer, Site  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from shoppinghub.pipeline.matching import MatchEngine  # noqa: E402
from shoppinghub.util import text  # noqa: E402

FAILS: list[str] = []
K2, PRO, SE = ("Creality K2 Combo 6kg HS PETG 2", "Creality K2 Pro Combo 6kg HS PETG 2",
               "Creality K2 SE Combo 6kg HS PETG 2")


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def test_rule() -> None:
    print("\nwhich titles name different models")
    differ = getattr(text, "variants_conflict", lambda a, b: None)
    for a, b in ((K2, PRO), (PRO, SE), ("AOOSTAR GEM12+ Mini PC", "AOOSTAR GEM12+ Pro Barebone Mini PC"),
                 ("Vantrue N4 3 Channel", "Vantrue N4 Pro S 4K"), ("Anker A20 earbuds", "Anker A20+ earbuds")):
        check(f"{a} / {b}", (differ(a, b), differ(b, a)), (True, True))
    for a, b in ((PRO, "Creality K2 Pro 3D Printer"), ("A9 WiFi Mini Camera", "New A9 Mini Camera WiFi"),
                 ("Mini PC R2544 (Max 3.7GHz)", "Mini PC R2544 8GB"), ("100W Pro charger", "100W charger"),
                 ("Case for iPhone 17 Pro Max 16 15", "Case for iPhone 17 16 15"),
                 ("Case for S24 Ultra S23 S22 S21", "Case for S24 S23 S22 S21"), ("Power bank", "K2 Pro"), (None, K2)):
        check(f"{a} / {b}", (differ(a, b), differ(b, a)), (False, False))


def offer(s, n, title, price, product=None, method=None, **over) -> Offer:
    site = s.scalar(select(Site).where(Site.key == "geekbuying"))
    o = Offer(site_id=site.id, site_product_id=str(n), url=f"https://x.test/{n}", title_raw=title, title_en=title,
              source_lang="en", price_usd=price, canonical_id=product and product.id, match_method=method, **over)
    s.add(o)
    s.flush()
    return o


def test_matching() -> None:
    print("\nmatching a new listing")
    with session_scope() as s:
        p = CanonicalProduct(slug="n4-pro", title_en="Vantrue N4 Pro S Dash Cam", brand="Vantrue", mpn="N4", is_active=True)
        k = CanonicalProduct(slug="k2", title_en=K2, is_active=True)
        s.add_all([p, k])
        s.flush()
        from shoppinghub.db.search import index_product
        index_product(s, p), index_product(s, k)
        engine = MatchEngine(s)
        check("a K2 Pro does not join the K2", engine.match(offer(s, 1, PRO, 1034.7)).method != "weighted")
        check("a second K2 does", engine.match(offer(s, 2, "Creality K2 Combo 6kg HS PETG 1", 620.0)).product, k)
        r = engine.match(offer(s, 3, "Vantrue N4 Dash Cam", 150.0, brand="Vantrue", mpn="N4"))
        check("one part number for both models does not join them", r.method in ("brand_mpn", "weighted"), False)
        s.rollback()


def test_repair() -> None:
    print("\nseparating what was joined")
    with session_scope() as s:
        # The title is that of the listing that does not belong there.
        p = CanonicalProduct(slug="mixed", title_en=K2, best_price_usd=620.4, offer_count=3, is_active=True)
        h = CanonicalProduct(slug="hand", title_en=PRO, is_active=True)
        s.add_all([p, h])
        s.flush()
        offer(s, 11, PRO, 1034.7, p, "new")
        offer(s, 12, "Creality K2 Pro Combo 6kg HS PETG 1", 1034.7, p, "weighted")
        offer(s, 13, K2, 620.4, p, "weighted")
        offer(s, 14, K2, 610.0, h, "human")

    def groups():
        with session_scope() as s:
            return {o.site_product_id: o.canonical_id for o in s.scalars(select(Offer))}

    def run(*args):
        with contextlib.redirect_stdout(io.StringIO()):
            return cli.main(["split-models", *args])

    before = groups()
    check("a dry run works", run("--dry-run"), 0)
    check("and changes nothing", groups(), before)
    check("the repair works", run(), 0)
    g = groups()
    check("the K2 has left the K2 Pro", g["13"] != g["11"])
    check("the two K2 Pro stay together", g["12"], g["11"])
    check("what a person joined stays", g["14"], before["14"])
    with session_scope() as s:
        check("the best price is that of a K2 Pro", s.get(CanonicalProduct, g["11"]).best_price_usd, 1034.7)
    run()
    check("a second run changes nothing", groups(), g)


def main() -> int:
    init_db()
    for test in (test_rule, test_matching, test_repair):
        try:
            test()
        except (Exception, SystemExit) as e:
            check(f"{test.__name__} ran", f"{type(e).__name__}: {e}", "")
    print("\n" + "=" * 62)
    print(f"{len(FAILS)} FAILURES" if FAILS else "close models OK")
    for f in FAILS:
        print("  - " + f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
