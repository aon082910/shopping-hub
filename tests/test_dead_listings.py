"""A listing whose page is gone leaves the comparison, but only when that is certain."""

from __future__ import annotations

import datetime as dt
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_dead_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from sqlalchemy import select, update  # noqa: E402

from shoppinghub.db.models import CanonicalProduct, Offer  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from shoppinghub.pipeline import ingest  # noqa: E402
from shoppinghub.pipeline.ingest import IngestContext, ingest_offer  # noqa: E402
from shoppinghub.scrapers.base import RawOffer, SiteAdapter  # noqa: E402
from shoppinghub.util.http import BlockedError, FetchError  # noqa: E402

FAILS: list[str] = []
answers: dict = {}


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


class Shop:
    can_refresh = True
    refresh_many = SiteAdapter.refresh_many

    def fetch_detail(self, raw):
        e = answers.get(raw.site_product_id)
        if e:
            raise e
        raw.price_min = 7.0
        return raw

    def close(self):
        pass


def later(hours) -> None:
    """Time passes: everything that is noted gets older."""
    by = dt.timedelta(hours=hours)
    with session_scope() as s:
        for o in s.scalars(select(Offer)):
            for name in ("last_seen", "refresh_tried_at", "gone_since"):
                if getattr(o, name, None):
                    setattr(o, name, getattr(o, name) - by)


def refresh() -> dict:
    ingest.refresh_prices(["banggood"])
    with session_scope() as s:
        return {o.site_product_id: o.is_active for o in s.scalars(select(Offer))}


def gone(status=404):
    return FetchError(f"giving up on https://x.test: HTTP {status}", status, "https://x.test")


def main() -> int:
    init_db()
    ingest.get_adapter = lambda key, cfg=None: Shop()

    def add(pid, title, price, gtin=None):
        with session_scope() as s:
            ctx = IngestContext(s)
            ingest_offer(ctx, RawOffer(site_key="banggood", site_product_id=pid, url=f"https://x.test/{pid}", title=title, price_min=price, gtin=gtin))
            ctx.close()

    add("a", "Steel kettle", 7.0, "4006381333931")
    add("b", "Kettle of steel two litres", 2.0, "4006381333931")
    add("c", "Desk lamp", 7.0)
    add("d", "Garden hose", 7.0)
    answers.update(b=gone(), c=LookupError("not in the API answer"), d=BlockedError("HTTP 403", 403, "https://x.test"))

    later(24)
    check("gone once: stays", refresh()["b"])
    later(2)
    ingest.refresh_prices(["banggood"], older_than_hours=1)
    with session_scope() as s:
        check("asked again after 2 hours: stays", s.scalar(select(Offer.is_active).where(Offer.site_product_id == "b")))
    later(24)
    r = refresh()
    check("gone a day later too: leaves", r["b"], False)
    check("not in an API answer, or blocked: stays, that proves nothing", (r["c"], r["d"]), (True, True))
    with session_scope() as s:
        p = s.scalar(select(CanonicalProduct).join(Offer, Offer.canonical_id == CanonicalProduct.id).where(Offer.site_product_id == "a"))
        check("the product shows the price of the listing that is left", (p.offer_count, p.best_price_usd), (1, 7.0))
    add("b", "Kettle of steel two litres", 2.0, "4006381333931")
    check("found by a crawl again: it is back", refresh()["b"])

    print("\na page that comes back in between")
    later(24)
    refresh()
    answers.pop("b")
    later(24)
    refresh()
    answers["b"] = gone(410)
    later(24)
    check("starts the count anew", refresh()["b"])

    print("\nwhen every page of a shop is gone")
    for pid in "abcd":
        answers[pid] = gone()
    for _ in range(3):
        later(24)
        r = refresh()
    check("the shop changed its addresses, nothing leaves", all(r.values()))

    print("\n" + "=" * 62)
    print(f"{len(FAILS)} FAILURES" if FAILS else "dead listings OK")
    for f in FAILS:
        print("  - " + f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
