"""recheck-prices: first-order prices such as 0.99 are asked again, and unknown ones cleared."""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_recheck_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from sqlalchemy import select  # noqa: E402

from shoppinghub import cli  # noqa: E402
from shoppinghub.db.models import CanonicalProduct, Offer, PriceTier, Site  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from shoppinghub.pipeline import ingest  # noqa: E402
from shoppinghub.pipeline.matching import rebuild_product  # noqa: E402
from shoppinghub.scrapers.base import NotListed  # noqa: E402

FAILS: list[str] = []


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


class Shop:
    """a: a new price. b: not known. c: an error. d is 5.00 and must not be asked."""
    asked: list[str] = []

    def refresh_many(self, offers):
        for o in offers:
            Shop.asked.append(o.site_product_id)
            if o.site_product_id == "a":
                o.price_min = 7.49
                yield o, o
            else:
                yield o, NotListed("not in the API answer") if o.site_product_id == "b" else KeyError("broken answer")

    def close(self):
        pass


def prices() -> dict:
    with session_scope() as s:
        return {o.site_product_id: o.price_usd for o in s.scalars(select(Offer))}


def call(*args) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cli.main(["recheck-prices", "--site", "aliexpress", "--prices", "0.33,0.99", *args])
    return out.getvalue()


def main() -> int:
    init_db()
    ingest.get_adapter = lambda *a, **k: Shop()
    with session_scope() as s:
        site = s.scalar(select(Site.id).where(Site.key == "aliexpress"))
        p = CanonicalProduct(slug="hub", title_en="Hub", is_active=True)
        s.add(p)
        s.flush()
        for n, price in (("a", 0.99), ("b", 0.33), ("c", 0.99), ("d", 5.0)):
            o = Offer(site_id=site, site_product_id=n, url=f"https://x.test/{n}", title_raw="Hub", title_en="Hub",
                      currency="USD", price_min=price, price_usd=price, landed_cost_usd=price,
                      canonical_id=p.id if n in "bd" else None)
            s.add(o)
            s.flush()
            if n == "b":
                s.add(PriceTier(offer_id=o.id, min_qty=1, price=price, price_usd=price))
        s.flush()
        rebuild_product(s, p)
        pid = p.id
    try:
        check("dry run says how many", "3 listings" in call("--dry-run"))
        check("and asks nobody", Shop.asked, [])
        call()
        got = prices()
        check("only those prices are asked", sorted(Shop.asked), ["a", "b", "c"])
        check("a known one gets its price", got["a"], 7.49)
        check("an unknown one has no price", got["b"], None)
        check("after an error the price stays", got["c"], 0.99)
        with session_scope() as s:
            check("the product's best price is a real one", s.get(CanonicalProduct, pid).best_price_usd, 5.0)
            b = s.scalar(select(Offer).where(Offer.site_product_id == "b"))
            check("nothing of the old price is left", (b.price_min, b.landed_cost_usd, b.is_active), (None, None, True))
            check("nor its quantity prices", s.scalar(select(PriceTier.id).where(PriceTier.offer_id == b.id)), None)
    except (Exception, SystemExit) as e:
        check("ran", f"{type(e).__name__}: {e}")
    print("\n" + "=" * 62)
    print("\n".join([f"{len(FAILS)} FAILURES", *("  - " + f for f in FAILS)]) if FAILS else "recheck prices OK")
    return bool(FAILS)


if __name__ == "__main__":
    raise SystemExit(main())
