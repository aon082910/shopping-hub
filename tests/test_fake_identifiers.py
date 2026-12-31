"""Sellers fill in "Does not apply" as part number. That is no reason to join two products.

Seen live 2026-12-30: 98 dash cams from 4 to 277 dollars on one product, because all of them
said brand "no Brand" and model "Android".
"""

from __future__ import annotations

import contextlib
import io
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_ids_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from sqlalchemy import select  # noqa: E402

from shoppinghub import cli  # noqa: E402
from shoppinghub.db.models import CanonicalProduct, Offer  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from shoppinghub.pipeline.ingest import IngestContext, ingest_offer  # noqa: E402
from shoppinghub.pipeline.matching import MatchEngine  # noqa: E402
from shoppinghub.scrapers.base import RawOffer  # noqa: E402
from shoppinghub.util import text  # noqa: E402

FAILS: list[str] = []


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def test_rule() -> None:
    print("\nwhich brand and part number name one product")
    names = getattr(text, "names_a_product", lambda b, m: None)
    for brand, mpn in (("Apple", "MQET3LL/A"), ("Intel", "NUC5I5RYH"), ("ATTEN", "ST-862D"), ("Anker", "A1383"), ("HP", "800 G6"),
                       ("AZDOME", "M350"), ("Samsung", "SM-R390"), ("HP", "219T8UT#ABA, 219T8UT"), ("Ugreen", "PB721"), ("ELEGOO", "50.103.0182")):
        check(f"{brand} {mpn}", names(brand, mpn), True)
    for brand, mpn in (("REDTIGER", "Does not apply"), ("Dell", "dose not Apply"), ("IOWODO", "Does not appy"), ("HP", "hpdeals"), ("no Brand", "Android"),
                       ("no Brand", "V50S"), ("Brand", "F30"), ("Branded", "X100"), ("Unbranded/Generic", "AB-123"), ("Does not apply", "AB-123"),
                       ("JAYO", "PLA/PLA+/PETG/TPU"), ("SUNLU", "PLA-1KG"), ("FLASHFORGE", "\u200ePLA-1KG"), ("SUNLU", "PLA 1.75mm"), ("Hiseeu", "H264"),
                       ("Dell", "NOT SPECIFIED"), ("Qotom", "28 Qotom Q305p, fanless industrial mini PC, embedded computer, network appliance"),
                       ("Anker", None), (None, "A1383"), ("Anker", "4 in 1 hub"), ("Anker", "1080P")):
        check(f"{brand} {mpn}", names(brand, mpn), False)


def add(n, title, price, brand, mpn, site="ebay") -> None:
    with session_scope() as s:
        ctx = IngestContext(s)
        ingest_offer(ctx, RawOffer(site_key=site, site_product_id=str(n), url=f"https://x.test/{n}", title=title,
                                   price_min=price, brand=brand, mpn=mpn))
        ctx.close()


def groups() -> dict:
    with session_scope() as s:
        return {o.site_product_id: o.canonical_id for o in s.scalars(select(Offer))}


TITLES = {1: ("REDTIGER hardwire kit for cars", 21.99), 2: ("REDTIGER F17 Elite 3 channel 4K dash cam", 249.99),
          3: ("REDTIGER F9 mirror recorder with GPS", 67.99)}


def test_new() -> None:
    print("\nnew listings")
    for n, (title, price) in TITLES.items():
        add(n, title, price, "REDTIGER", "Does not apply")
    g = groups()
    check("three things stay three products", len({g["1"], g["2"], g["3"]}), 3)
    add(4, "ATTEN hot air station", 229.0, "ATTEN", "ST-862D")
    add(5, "Rework tool 1000 W with straight nozzle", 249.0, "ATTEN", "ST-862D")
    g = groups()
    check("a real part number still joins", g["4"], g["5"])
    with session_scope() as s:
        p = s.get(CanonicalProduct, g["1"])
        check("the page does not say that the part number does not apply", (p.brand, p.mpn), ("REDTIGER", None))


def test_repair() -> None:
    print("\nseparating what was joined")
    g = groups()
    with session_scope() as s:
        for n in ("2", "3"):
            o = s.scalar(select(Offer).where(Offer.site_product_id == n))
            o.canonical_id, o.match_method = g["1"], "brand_mpn"
        p = s.get(CanonicalProduct, g["1"])
        p.offer_count, p.best_price_usd, p.brand, p.mpn = 3, 21.99, "REDTIGER", "Does not apply"
        for n, title in ((6, "REDTIGER glass wipes"), (7, "REDTIGER spare suction cup")):
            s.add(Offer(site_id=p.offers[0].site_id, site_product_id=str(n), url=f"https://x.test/{n}", title_raw=title, title_en=title,
                        price_usd=3.0, brand="REDTIGER", mpn="Does not apply", canonical_id=p.id, match_method="brand_mpn"))
    before = groups()

    def run(*args):
        with contextlib.redirect_stdout(io.StringIO()):
            return cli.main(["split-models", *args])

    run("--dry-run")
    check("a dry run changes nothing", groups(), before)

    real, calls, free = MatchEngine.apply, [], []

    def stops(self, offer, result):
        calls.append(offer.id)
        db = sqlite3.connect(_TMP / "t.db", timeout=0.2)
        try:
            db.execute("update sites set notes = 'x' where key = 'lcsc'")
            db.commit()
            free.append(True)
        except sqlite3.OperationalError:
            free.append(False)
        db.close()
        if len(calls) == 3:
            raise RuntimeError("the container is restarted")
        return real(self, offer, result)

    MatchEngine.apply = stops
    try:
        run()
    except RuntimeError:
        pass
    MatchEngine.apply = real
    check("others can write in between", free, [True, True, True])
    check("what was done before an interruption is kept", None in groups().values() and len(set(groups().values())) > len(set(before.values())))
    run()
    after = groups()
    check("the next run finishes it, no listing is left without a product", None in after.values(), False)
    check("the three are apart again", len({after["1"], after["2"], after["3"]}), 3)
    check("a real part number stays joined", after["4"], after["5"])
    with session_scope() as s:
        p = s.get(CanonicalProduct, after["1"])
        check("the product they left is right again", (p.offer_count, p.max_price_usd, p.mpn), (1, 21.99, None))
    run()
    check("a second run changes nothing", groups(), after)


def main() -> int:
    init_db()
    for test in (test_rule, test_new, test_repair):
        try:
            test()
        except Exception as e:
            check(f"{test.__name__} ran", f"{type(e).__name__}: {e}", "")
    print("\n" + "=" * 62)
    print(f"{len(FAILS)} FAILURES" if FAILS else "identifiers OK")
    for f in FAILS:
        print("  - " + f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
