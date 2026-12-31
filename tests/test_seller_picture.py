"""One seller's picture on many listings does not make them one product. Resellers' pictures do."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_sellerpic_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from sqlalchemy import select  # noqa: E402

from shoppinghub.db.models import CanonicalProduct, Image, Offer, OfferSpec, Site  # noqa: E402
from shoppinghub.db.search import index_product  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from shoppinghub.pipeline.matching import MatchEngine, rebuild_product, split_close_models  # noqa: E402

FAILS: list[str] = []
US = "US two-prong 2-core charging cable, figure-eight connector, double round two-hole national standard power cord"
UK = "BS British standard three-prong plug power cord with fuse, UK standard, suitable for Malaysia and Hong Kong"
PHOTO = "f66660f2a5a531a5"


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def offer(s, n, title, seller, product=None, method=None, site="dhgate") -> Offer:
    o = Offer(site_id=s.scalar(select(Site.id).where(Site.key == site)), site_product_id=str(n), title_raw=title,
              url=f"https://x.test/{n}", title_en=title, source_lang="en", price_usd=1.0, seller_name=seller,
              canonical_id=product and product.id, match_method=method)
    s.add(o)
    s.flush()
    s.add(Image(offer_id=o.id, src_url=f"https://x.test/{n}.jpg", phash=PHOTO, position=0,
                **{k: int(PHOTO[i * 4:i * 4 + 4], 16) for i, k in enumerate(("phash_b0", "phash_b1", "phash_b2", "phash_b3"))
                   if hasattr(Image, k)}))
    for i, (k, v) in enumerate((("type", "IDE Cable"), ("application", "Laptop"))):
        s.add(OfferSpec(offer_id=o.id, key_raw=k, key_en=k, key_norm=k, value_raw=v, value_en=v, position=i))
    s.flush()
    return o


def main() -> int:
    init_db()
    with session_scope() as s:
        p = CanonicalProduct(slug="cord", title_en=US, is_active=True)
        s.add(p)
        s.flush()
        offer(s, 1, US, "guang", p, "new")
        rebuild_product(s, p)
        index_product(s, p)
        engine = MatchEngine(s)
        r = engine.match(offer(s, 2, UK, "guang"))
        check("another cord of the same seller stays apart", (r.product, r.signals.get("seller_picture")), (None, True))
        check("the same cord again joins", engine.match(offer(s, 3, US + ", customizable", "guang")).product, p)
        check("another seller's picture still counts", engine.match(offer(s, 4, UK, "other")).product, p)
        check("so does the same name on another shop", engine.match(offer(s, 5, UK, "guang", site="ebay")).product, p)
        check("and a listing without a seller", engine.match(offer(s, 6, UK, None)).product, p)

        for o in s.scalars(select(Offer).where(Offer.id > 1)).all():
            s.delete(o)
        wrong, right = offer(s, 7, UK, "guang", p, "weighted"), offer(s, 8, US, "guang", p, "weighted")
        rebuild_product(s, p)
        s.commit()
        n = split_close_models(s)
        check("the repair takes only the wrong one off", (n["offers"], n["split"]), (1, 1))
        check("the right one stays", (right.canonical_id, wrong.canonical_id == p.id), (p.id, False))
        check("a second repair finds nothing", split_close_models(s)["offers"], 0)
    print("\n" + "=" * 62)
    print("\n".join([f"{len(FAILS)} FAILURES", *("  - " + f for f in FAILS)]) if FAILS else "seller picture OK")
    return bool(FAILS)


if __name__ == "__main__":
    raise SystemExit(main())
