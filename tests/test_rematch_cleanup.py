"""A product that is joined into another is deleted. What belongs to it must move along, not stop the delete or go with it.

Found on a real catalog: open review questions pointed to the emptied product, so the weekly rematch ended with
"FOREIGN KEY constraint failed" and saved nothing. Without those questions the delete took its pictures and the
listings that had left the shop.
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

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_rematch_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from sqlalchemy import func, select, text  # noqa: E402

from shoppinghub import cli  # noqa: E402
from shoppinghub.api.main import app  # noqa: E402
from shoppinghub.db.models import CanonicalProduct, Image, MatchReview, Offer, PriceHistory, Site, Watch  # noqa: E402
from shoppinghub.db.search import index_product  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from shoppinghub.pipeline.matching import MatchEngine, MatchResult, rebuild_product  # noqa: E402
from signin_helpers import signed_in  # noqa: E402

FAILS: list[str] = []
LAMP = "Creality K2 Combo 6kg HS PETG 2"
OTHER = "Brass plumbing elbow fitting half inch"


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def product(s, slug, title) -> CanonicalProduct:
    p = CanonicalProduct(slug=slug, title_en=title, is_active=True)
    s.add(p)
    s.flush()
    return p


def offer(s, n, title, on, active=True) -> Offer:
    o = Offer(site_id=s.scalar(select(Site.id).where(Site.key == "geekbuying")), site_product_id=n, url=f"https://x.test/{n}",
              title_raw=title, title_en=title, source_lang="en", price_usd=20.0, canonical_id=on.id, match_method="new",
              is_active=active)
    s.add(o)
    s.flush()
    s.add(Image(offer_id=o.id, canonical_id=on.id, src_url=f"https://x.test/{n}.jpg", local_path=f"{n}.jpg", width=9, height=9,
                phash="c3a5965a3c69f00f" if title == LAMP else "0123456789abcdef"))
    s.add(PriceHistory(offer_id=o.id, price_usd=20.0))
    s.flush()
    return o


def fill(s) -> None:
    """Two products that are one, and everything that can point to either."""
    for table in (MatchReview, Watch, PriceHistory):
        s.query(table).delete()
    s.query(CanonicalProduct).update({"primary_image_id": None})
    for table in (Image, Offer, CanonicalProduct):
        s.query(table).delete()
    s.execute(text("DELETE FROM product_fts"))
    a, b, c = product(s, "a", LAMP), product(s, "b", LAMP), product(s, "c", OTHER)
    oa, ob, oc = offer(s, "a1", LAMP, a), offer(s, "b1", LAMP, b), offer(s, "c1", OTHER, c)
    offer(s, "a2", LAMP, a, active=False), offer(s, "b2", LAMP, b, active=False)  # They left the shop.
    for p in (a, b, c):
        rebuild_product(s, p)
        index_product(s, p)
    for p in (a, b):
        s.add(Watch(canonical_id=p.id, label="mine", target_usd=5.0))
        s.add(MatchReview(offer_id=oc.id, canonical_id=p.id, score=0.75, signals={}, status="pending"))
        s.add(MatchReview(offer_id=oc.id, canonical_id=p.id, score=0.75, signals={}, status="rejected"))
    s.add(MatchReview(offer_id=oa.id, canonical_id=b.id, score=0.75, signals={}, status="pending"))
    s.add(MatchReview(offer_id=ob.id, canonical_id=a.id, score=0.75, signals={}, status="pending"))


def state(label: str) -> None:
    with session_scope() as s:
        left = s.scalars(select(CanonicalProduct).where(CanonicalProduct.slug.in_(("a", "b")))).all()
        check(f"{label}: one product is left", len(left), 1)
        one = left[0].id
        offers = {o.site_product_id: o for o in s.scalars(select(Offer))}
        check("all listings are still there", sorted(offers), ["a1", "a2", "b1", "b2", "c1"])
        check("the four are on it", {offers[n].canonical_id for n in ("a1", "a2", "b1", "b2")}, {one})
        check("those that left the shop stay out", (offers["a2"].is_active, offers["b2"].is_active), (False, False))
        check("all pictures are still there, and on it",
              sorted((i.src_url[15:17], i.canonical_id == one) for i in s.scalars(select(Image))),
              [("a1", True), ("a2", True), ("b1", True), ("b2", True), ("c1", False)])
        check("the price history is complete", s.scalar(select(func.count(PriceHistory.id))), 5)
        watches = s.scalars(select(Watch)).all()
        check("both watches are on it", [(w.canonical_id, w.target_usd) for w in watches], [(one, 5.0)] * 2)
        check("and can be told apart", len({w.label for w in watches}), 2)
        check("one open question is left, the rest was answered by the merge",
              [(r.offer_id, r.canonical_id) for r in s.scalars(select(MatchReview).where(MatchReview.status == "pending"))],
              [(offers["c1"].id, one)])
        check("answers are kept", [r.canonical_id for r in s.scalars(select(MatchReview).where(MatchReview.status == "rejected"))], [one] * 2)
        check("search knows only products that exist", set(s.execute(text("SELECT rowid FROM product_fts")).scalars()),
              set(s.scalars(select(CanonicalProduct.id))))
        check("the count is right", left[0].offer_count, 2)
        check("nothing points nowhere", s.execute(text("PRAGMA foreign_key_check")).all(), [])


def test_rematch() -> None:
    print("\nthe weekly rematch")
    with session_scope() as s:
        fill(s)
    with contextlib.redirect_stdout(io.StringIO()) as out:
        check("it runs", cli.main(["rematch"]), 0)
    check("and says what it did", "Merged 1 listings" in out.getvalue())
    state("after the rematch")


def test_doubt() -> None:
    print("\na pair that is only alike enough to ask")
    with session_scope() as s:
        fill(s)
        before = {o.id: o.canonical_id for o in s.scalars(select(Offer))}
        asked = s.scalar(select(func.count(MatchReview.id)))
    real = MatchEngine.match
    MatchEngine.match = lambda self, offer, specs=(): MatchResult(
        self.session.scalar(select(CanonicalProduct).where(CanonicalProduct.id != offer.canonical_id)), 0.75, "review")
    try:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["rematch"])
    finally:
        MatchEngine.match = real
    with session_scope() as s:
        check("the rematch does not join it", {o.id: o.canonical_id for o in s.scalars(select(Offer))}, before)
        check("and asks nothing twice", s.scalar(select(func.count(MatchReview.id))), asked)
    check("it counts none", "Merged 0 listings" in out.getvalue())


def test_merge() -> None:
    print("\na merge by hand")
    with session_scope() as s:
        fill(s)
    answer = signed_in(app).post("/admin/merge", data={"source_slug": "a", "target_slug": "b"}, follow_redirects=False)
    check("it works", (answer.status_code, answer.headers.get("location")), (303, "/product/b"))
    state("after the merge")


def main() -> int:
    init_db()
    with session_scope() as s:
        if s.scalar(select(Site.id).where(Site.key == "geekbuying")) is None:
            s.add(Site(key="geekbuying", name="GeekBuying", base_url="https://x.test/"))
    for test in (test_rematch, test_doubt, test_merge):
        try:
            test()
        except (Exception, SystemExit) as e:
            check(f"{test.__name__} ran", f"{type(e).__name__}: {str(e)[:200]}", "")
    print("\n" + "=" * 62)
    print(f"{len(FAILS)} FAILURES" if FAILS else "rematch cleanup OK")
    for f in FAILS:
        print("  - " + f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
