"""crawl.retire_after_days: when the full crawl retires listings nobody has seen.

A catalog that was not crawled for months would otherwise lose most of its offers the
first time a full crawl finishes, with no way to say no.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_retire_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

import yaml  # noqa: E402
from sqlalchemy import select  # noqa: E402

from shoppinghub import scheduler  # noqa: E402
from shoppinghub.config import CrawlConfig  # noqa: E402
from shoppinghub.db.models import CrawlRun, Offer, Site  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402

FAILS: list[str] = []
LINES: list[str] = []


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


class Log(logging.Handler):
    def emit(self, record):
        LINES.append(record.getMessage())


def left_after_crawl(crawl: dict) -> list[int]:
    """Ages in days of the offers that are still active after a full crawl."""
    now = dt.datetime.now(dt.timezone.utc)
    with session_scope() as s:
        for o in s.scalars(select(Offer)).all():
            s.delete(o)
        site = s.scalar(select(Site.id).where(Site.key == "dhgate"))
        for age in (5, 20, 100):
            s.add(Offer(site_id=site, site_product_id=str(age), url="https://x.test", title_raw="x",
                        last_seen=now - dt.timedelta(days=age)))
    LINES.clear()
    scheduler.load_crawl_config = lambda: CrawlConfig({"crawl": {"keywords": ["hub"], **crawl}})
    scheduler.job_full_crawl()
    with session_scope() as s:
        return sorted(int(i) for i in s.scalars(select(Offer.site_product_id).where(Offer.is_active.is_(True))))


def main() -> int:
    init_db()
    with session_scope() as s:  # only a shop that was crawled loses listings
        now = dt.datetime.now(dt.timezone.utc)
        s.add(CrawlRun(site_key="dhgate", mode="search", query="hub", ok=True, offers_seen=3,
                       started_at=now, finished_at=now))
    logging.getLogger("shoppinghub").addHandler(Log())
    logging.getLogger("shoppinghub").setLevel(logging.INFO)
    scheduler.crawl_all = lambda: {}

    check("without the setting: 30 days, as before", left_after_crawl({}), [5, 20])
    check("another number of days", left_after_crawl({"retire_after_days": 10}), [5])
    check("0 retires nothing", left_after_crawl({"retire_after_days": 0}), [5, 20, 100])
    check("and the log says so", any("retiring is off" in m for m in LINES))
    for text in ("off", "", "-1", "never", ".nan", ".inf"):
        value = yaml.safe_load(f"v: {text}")["v"]
        check(f"{text or '(empty)'!r} retires nothing either", left_after_crawl({"retire_after_days": value}), [5, 20, 100])
    check("'on' is the normal 30 days, not 1", left_after_crawl({"retire_after_days": True}), [5, 20])
    shipped = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    check("the shipped config keeps 30 days", shipped["crawl"].get("retire_after_days"), 30)

    print("\n" + "=" * 62)
    if FAILS:
        print(f"{len(FAILS)} FAILURES")
        for f in FAILS:
            print("  - " + f)
        return 1
    print("retire setting OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
