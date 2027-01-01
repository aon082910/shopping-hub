"""Every shop gets its turn in the full crawl, and only a crawled shop loses old listings.

Seen on a real server: the first shop took hours, the crawl was interrupted, and the next
one began with the same shop again. The others were not crawled for months.
"""

from __future__ import annotations

import datetime as dt
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_rotation_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from sqlalchemy import delete, select  # noqa: E402

from shoppinghub.config import CrawlConfig  # noqa: E402
from shoppinghub.db.models import CrawlRun, Offer, Site  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from shoppinghub.pipeline import ingest  # noqa: E402

FAILS: list[str] = []
NOW = dt.datetime.now(dt.timezone.utc)


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def config(**crawl) -> CrawlConfig:
    return CrawlConfig({"crawl": {"keywords": ["hub", "lamp"], **crawl},
                        "sites": {k: {"enabled": True} for k in ("aliexpress", "dhgate", "ebay")}})


def run(site, query, days, ok=True, seen=10, finished=True) -> None:
    with session_scope() as s:
        at = NOW - dt.timedelta(days=days)
        s.add(CrawlRun(site_key=site, mode="search", query=query, started_at=at,
                       finished_at=at if finished else None, ok=ok if finished else None, offers_seen=seen))


def clear() -> None:
    with session_scope() as s:
        s.execute(delete(CrawlRun))
        s.execute(delete(Offer))


def order(cfg=None, stop_after=None, fail=(), empty=(), **kw) -> list[tuple[str, str]]:
    done: list[tuple[str, str]] = []

    def fake(site, keywords, **_):
        for word in keywords:
            if stop_after is not None and len(done) >= stop_after:
                raise KeyboardInterrupt
            done.append((site, word))
            run(site, word, 0)
        if site in fail:
            raise RuntimeError("shop is broken")
        return ingest.IngestStats(seen=0 if site in empty else 1)

    real = ingest.crawl_site, ingest.load_crawl_config
    ingest.crawl_site, ingest.load_crawl_config = fake, lambda *a: cfg or config()
    try:
        order.result = ingest.crawl_all(**kw)
    except KeyboardInterrupt:
        pass
    finally:
        ingest.crawl_site, ingest.load_crawl_config = real
    return done


def test_order() -> None:
    print("\nthe order of a full crawl")
    clear()
    every = [("aliexpress", "hub"), ("dhgate", "hub"), ("ebay", "hub"),
             ("aliexpress", "lamp"), ("dhgate", "lamp"), ("ebay", "lamp")]
    check("one keyword per shop in turn", order(), every)
    check("one total per shop", order.result["ebay"].seen, 2)
    clear()
    check("interrupted after two", order(stop_after=2), every[:2])
    check("the next one goes on with the others", order()[:4], every[2:])
    clear()
    run("aliexpress", "hub", 1), run("aliexpress", "lamp", 2)
    run("dhgate", "hub", 1, finished=False)
    check("never crawled first, then longest ago", order(),
          [("ebay", "hub"), ("dhgate", "lamp"), ("ebay", "lamp"), ("aliexpress", "lamp"),
           ("aliexpress", "hub"), ("dhgate", "hub")])
    clear()
    check("a shop that breaks does not stop the rest", order(fail=("dhgate",)), every)
    check("and its error is counted", order.result["dhgate"].errors, 2)
    clear()
    run("aliexpress", "hub", 1, ok=False), run("aliexpress", "lamp", 2)
    run("dhgate", "hub", 1, seen=0), run("dhgate", "lamp", 2)
    run("ebay", "hub", 3), run("ebay", "lamp", 4)
    check("failed or empty searches come first", order(),
          [("aliexpress", "hub"), ("dhgate", "hub"), ("ebay", "lamp"), ("ebay", "hub"),
           ("aliexpress", "lamp"), ("dhgate", "lamp")])
    clear()
    five = config(keywords=["a", "b", "c", "d", "e"])
    got = order(five, empty=("dhgate",))
    check("a shop that gives nothing three times in a row waits", [w for s, w in got if s == "dhgate"][:3], ["a", "b", "c"])
    check("until the others are done, and then gets one more try", got[13:], [("dhgate", "d"), ("dhgate", "e")])
    clear()
    seven = config(keywords=list("abcdefgh"))
    check("three more without a result end it for this crawl",
          len([1 for s, _ in order(seven, fail=("dhgate",)) if s == "dhgate"]), 6)
    clear()
    check("named shops and words only", order(site_keys=["ebay"], keywords=["cable"]), [("ebay", "cable")])
    clear()
    check("no new keyword after max_hours", order(config(max_hours=0.0000001))[1:], [])
    clear()
    check("max_hours 0 is no limit", len(order(config(max_hours=0))), 6)


def left(cfg) -> list[str]:
    with session_scope() as s:
        s.execute(delete(Offer))
        for key in ("aliexpress", "dhgate", "ebay"):
            site = s.scalar(select(Site.id).where(Site.key == key))
            s.add(Offer(site_id=site, site_product_id=key, url="https://x.test", title_raw="x",
                        last_seen=NOW - dt.timedelta(days=100)))
    ingest.deactivate_stale(30, crawled=cfg)
    with session_scope() as s:
        return sorted(s.scalars(select(Offer.site_product_id).where(Offer.is_active.is_(True))))


def test_retire() -> None:
    print("\nwhich shops lose old listings")
    clear()
    check("none without a crawl", left(config()), ["aliexpress", "dhgate", "ebay"])
    for word in ("hub", "lamp"):
        run("aliexpress", word, 1)
        run("dhgate", word, 1, seen=0)
    run("ebay", "hub", 1)
    run("ebay", "lamp", 1, ok=False)
    check("only the shop with every keyword done and listings found", left(config()), ["dhgate", "ebay"])
    clear()
    run("aliexpress", "hub", 1), run("aliexpress", "lamp", 1, seen=0)
    check("an empty search does not count", left(config()), ["aliexpress", "dhgate", "ebay"])
    clear()
    run("aliexpress", "hub", 1), run("aliexpress", "lamp", 40)
    check("a crawl from before the limit does not count", left(config()), ["aliexpress", "dhgate", "ebay"])


def main() -> int:
    init_db()
    for test in (test_order, test_retire):
        try:
            test()
        except Exception as e:
            check(f"{test.__name__} ran", f"{type(e).__name__}: {e}")
    print("\n" + "=" * 62)
    print("\n".join([f"{len(FAILS)} FAILURES", *("  - " + f for f in FAILS)]) if FAILS else "crawl rotation OK")
    return bool(FAILS)


if __name__ == "__main__":
    raise SystemExit(main())
