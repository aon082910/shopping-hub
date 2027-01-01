"""A shop that comes through the feed of Spider-Hub gives each product its own number. Two numbers are two products,
however alike their titles and pictures are: a 270K and a 560K resistor, a servo of 180 and one of 360 degrees."""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="sourcehub_numbers_"))
os.environ["SOURCEHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SOURCEHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from sqlalchemy import select  # noqa: E402

from sourcehub import cli  # noqa: E402
from sourcehub.db.models import CanonicalProduct, Image, MatchReview, Offer, Site  # noqa: E402
from sourcehub.db.search import index_product  # noqa: E402
from sourcehub.db.session import init_db, session_scope  # noqa: E402
from sourcehub.pipeline.matching import MatchEngine  # noqa: E402

FAILS: list[str] = []
R270, R560, R680 = (f"Resistor {n}K Ohm 5% 1/4W (25-Pack)" for n in (270, 560, 680))
EAN = "04006381333931"


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def product(s, title, **over) -> CanonicalProduct:
    p = CanonicalProduct(slug=f"p-{title}-{len(s.scalars(select(CanonicalProduct.id)).all())}", title_en=title, is_active=True, **over)
    s.add(p)
    s.flush()
    index_product(s, p)
    return p


def offer(s, n, title, on=None, method=None, sku=None, site="feed-aaa", **over) -> Offer:
    row = s.scalar(select(Site).where(Site.key == site))
    if row is None:
        row = Site(key=site, name=site, base_url="https://x.test/")
        s.add(row)
        s.flush()
    o = Offer(site_id=row.id, site_product_id=str(n), url=f"https://x.test/{n}", title_raw=title, title_en=title,
              source_lang="en", price_usd=0.59, canonical_id=on and on.id, match_method=method,
              raw_payload={"sku": sku} if sku else {}, **over)
    s.add(o)
    s.flush()
    # The shop has one photo for all its resistors.
    s.add(Image(offer_id=o.id, canonical_id=o.canonical_id, src_url=f"https://x.test/{n}.jpg", phash="c3a5965a3c69f00f"))
    s.flush()
    return o


def test_matching() -> None:
    print("\nmatching a new listing")
    with session_scope() as s:
        p = product(s, R270, gtin=EAN, brand="Yageo", mpn="CFR-25JB")
        offer(s, 1, R270, p, "new", "RES-270")
        engine = MatchEngine(s)
        joins = lambda o: engine.match(o).product is p  # noqa: E731
        check("another number of the shop is another product", joins(offer(s, 2, R560, sku="RES-560")), False)
        check("also with the same title", joins(offer(s, 3, R270, sku="RES-999")), False)
        check("and it asks nobody", engine.match(offer(s, 4, R560, sku="RES-561")).method in ("weighted", "review"), False)
        check("also with the same barcode", joins(offer(s, 5, R270, sku="RES-998", gtin=EAN)), False)
        check("also with the same part number", joins(offer(s, 6, R270, sku="RES-997", brand="Yageo", mpn="CFR-25JB")), False)
        check("the same number joins", joins(offer(s, 7, R270, sku="RES-270")))
        check("so does a listing without a number", joins(offer(s, 8, R270)))
        check("and one whose number says there is none", joins(offer(s, 9, R270, sku="N/A")))
        check("another feed shop has its own numbers", joins(offer(s, 10, R270, sku="77", site="feed-bbb")))
        check("so has a site that is crawled here", joins(offer(s, 11, R270, sku="78", site="geekbuying")))
        seen = engine.explain_pair(s.scalar(select(Offer).where(Offer.site_product_id == "2")), p)
        check("match-explain gives the reason", (seen.method, getattr(seen, "other_number", None), seen.blocked_by_rejection),
              ("blocked", True, False))
        s.rollback()
    with session_scope() as s:
        p = product(s, R270)
        offer(s, 1, R270, p, "new", "OLD-1", is_active=False)
        offer(s, 2, R270, p, "new", "C-1", site="geekbuying")
        check("a listing that left the shop does not stand in the way", MatchEngine(s).match(offer(s, 3, R270, sku="NEW-1")).product is p)
        s.rollback()
    with session_scope() as s:
        p = product(s, R270)
        offer(s, 1, R270, p, "new", "C-1", site="geekbuying")
        offer(s, 2, R270, p, "new", "C-2", site="geekbuying")
        check("numbers of other sites are no reason", MatchEngine(s).match(offer(s, 3, R270, sku="C-3", site="geekbuying")).product is p)
        s.rollback()


def test_repair() -> None:
    print("\nseparating what was joined")
    with session_scope() as s:
        p = product(s, R270, offer_count=4)
        offer(s, 21, R270, p, "new", "RES-270")
        offer(s, 22, R560, p, "weighted", "RES-560")
        offer(s, 23, R680, p, "weighted", "RES-680")
        offer(s, 24, R270, p, "weighted", "RES-270")
        # Begun by another site: one listing of the shop may stay, and a person's word goes first.
        q = product(s, "Servo Motor MG996 180 Degree Rotation", offer_count=3)
        offer(s, 31, "Servo Motor MG996 180 Degree Rotation", q, "new", site="geekbuying")
        offer(s, 32, "Servo Motor MG996 360 Degree Rotation", q, "weighted", "SRV-360")
        offer(s, 33, "Servo Motor MG996 180 Degree Rotation", q, "human", "SRV-180")
        # Two numbers that a person joined stay.
        h = product(s, "Laser Red Dot 5mW Module", offer_count=2)
        offer(s, 41, "Laser Red Dot 5mW Module", h, "new", "LAS-1")
        offer(s, 42, "Laser Red Line 5mW Module", h, "human_merge", "LAS-2")
        # Open questions for a person: one about two numbers, one about another site, and one that was answered.
        a, b = product(s, "8MHz Crystal", offer_count=1), product(s, "12MHz Crystal", offer_count=1)
        offer(s, 51, "8MHz Crystal", a, "new", "XTL-1")
        twelve = offer(s, 52, "12MHz Crystal", b, "new", "XTL-2")
        c = product(s, "Crystal 12MHz", offer_count=1)
        offer(s, 53, "Crystal 12MHz", c, "new", site="geekbuying")
        for target, status in ((a, "pending"), (c, "pending"), (a, "rejected")):
            s.add(MatchReview(offer_id=twelve.id, canonical_id=target.id, score=0.8, signals={}, status=status))

    def questions():
        with session_scope() as s:
            return sorted((r.canonical_id, r.status) for r in s.scalars(select(MatchReview)))

    def groups():
        with session_scope() as s:
            return {o.site_product_id: o.canonical_id for o in s.scalars(select(Offer))}

    def run(*args):
        with contextlib.redirect_stdout(io.StringIO()):
            return cli.main(["split-models", *args])

    before, asked = groups(), questions()
    check("a dry run works", run("--dry-run"), 0)
    check("and changes nothing", (groups(), questions()), (before, asked))
    check("the repair works", run(), 0)
    g = groups()
    check("three resistors are three products", len({g["21"], g["22"], g["23"]}), 3)
    check("the first keeps its product", g["21"], before["21"])
    check("the same number stays together", g["24"], g["21"])
    check("the other servo has left", g["32"] != before["32"])
    check("what a person joined stays", (g["33"], g["42"]), (before["33"], before["42"]))
    check("the other site's listing stays", g["31"], before["31"])
    with session_scope() as s:
        check("every listing has a product", None in g.values(), False)
        check("the counts are right", (s.get(CanonicalProduct, g["21"]).offer_count, s.get(CanonicalProduct, g["22"]).offer_count), (2, 1))
    run()
    check("only the question about two numbers is withdrawn", questions(),
          sorted([(before["53"], "pending"), (before["51"], "rejected")]))
    check("a second run changes nothing", groups(), g)
    with session_scope() as s:  # Rematch cannot delete a product that a question points to. That is another matter.
        for row in s.scalars(select(MatchReview)):
            s.delete(row)
    with contextlib.redirect_stdout(io.StringIO()):
        cli.main(["rematch"])
    g = groups()
    check("the next rematch does not join them again", (len({g["21"], g["22"], g["23"]}), g["32"] != g["33"]), (3, True))


def main() -> int:
    init_db()
    for test in (test_matching, test_repair):
        try:
            test()
        except (Exception, SystemExit) as e:
            check(f"{test.__name__} ran", f"{type(e).__name__}: {e}", "")
    print("\n" + "=" * 62)
    print(f"{len(FAILS)} FAILURES" if FAILS else "shop numbers OK")
    for f in FAILS:
        print("  - " + f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
