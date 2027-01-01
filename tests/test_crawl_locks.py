"""While a crawl waits for the network, others can write; one bad listing costs only itself.

SQLite has one writer at a time. A crawl kept its write open while it downloaded pictures
and asked the translator, so a second crawl and the price refresh failed with "database is
locked", and after one such error the rest of the search was lost as well.
"""

from __future__ import annotations

import io
import os
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_locks_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "openai"

from PIL import Image as PILImage  # noqa: E402
from sqlalchemy import event, func, select, text  # noqa: E402
from sqlalchemy.exc import OperationalError  # noqa: E402

from shoppinghub.config import load_crawl_config  # noqa: E402
from shoppinghub.db.models import CrawlRun, Image, Offer  # noqa: E402
from shoppinghub.db.session import get_engine, init_db, session_scope  # noqa: E402
from shoppinghub.pipeline import ingest, translate  # noqa: E402
from shoppinghub.pipeline.matching import MatchEngine  # noqa: E402
from shoppinghub.scrapers.base import RawOffer  # noqa: E402
from shoppinghub.util.http import Fetcher  # noqa: E402

FAILS: list[str] = []
NET: dict[str, list[bool]] = {"picture": [], "translation": []}


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


ASKING = threading.Lock()  # pictures load side by side, and these checks may not block each other


def can_write() -> bool:
    with ASKING:
        return _can_write()


def _can_write() -> bool:
    other = sqlite3.connect(_TMP / "t.db", timeout=0)
    try:
        other.execute("begin immediate")
        other.rollback()
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        other.close()


def picture(self, url, referer=None) -> bytes:
    NET["picture"].append(can_write())
    out = io.BytesIO()
    n = sum(url.encode())
    PILImage.new("RGB", (300, 300), (n % 255, n // 3 % 255, n // 7 % 255)).save(out, "PNG")
    return out.getvalue()


def translation(self, texts, src_lang):
    NET["translation"].append(can_write())
    if translation.down:
        raise OSError("no translator")
    return [f"english {len(t)} {i}" for i, t in enumerate(texts)]


class Shop:
    def search(self, keyword, max_pages=None):
        for i in range(12):
            yield RawOffer(site_key="taobao", site_product_id=f"{keyword}{i}", url=f"https://x.test/{i}",
                           title=f"蓝牙耳机 无线 {keyword} 型号{'一二三四五六七八九十甲乙'[i]}", price_min=5.0 + i, currency="CNY",
                           description="很好的耳机" * (i + 1),
                           image_urls=[f"https://x.test/{keyword}{i}-{n}.png" for n in range(2)])

    def fetch_detail(self, raw):
        return raw

    def close(self):
        pass


def main() -> int:
    init_db()
    Fetcher.download = picture
    translate.Translator._call_provider = translation
    translate.Translator._google_free = lambda self, texts, src: translation(self, texts, src)
    translation.down = False
    ingest.get_adapter = lambda key, cfg=None: Shop()
    ingest._crawl_workers = lambda key, cfg: (1, 4)

    ingest.crawl_site("taobao", ["a"])
    check("pictures were downloaded", len(NET["picture"]), 24)
    check("others can write during every download", all(NET["picture"]))
    check("the translator was asked", bool(NET["translation"]))
    check("others can write meanwhile", all(NET["translation"]))
    with session_scope() as s:
        check("everything is saved", (s.scalar(select(func.count(Offer.id))), s.scalar(select(func.count(Image.id)))), (12, 24))
        check("with English titles", all(t.startswith("english") for t in s.scalars(select(Offer.title_en))))
    NET["picture"].clear(), NET["translation"].clear()
    ingest.crawl_site("taobao", ["a"])
    check("the same crawl again asks for nothing twice", (NET["picture"], NET["translation"]), ([], []))
    translation.down = True
    ingest.crawl_site("taobao", ["b"])
    check("nor when the translator is down", bool(NET["translation"]) and all(NET["translation"]))
    translation.down = False

    print("\nthe search for the same picture, which runs during a write")
    with session_scope() as s:
        s.execute(text("drop index if exists ix_img_phash_1"))  # as in a database from before
    init_db()
    plans: list[str] = []

    def explain(conn, cursor, statement, parameters, context, many):
        if "FROM images" in statement and "substr" in statement:
            plans.extend(row[3] for row in cursor.connection.execute("explain query plan " + statement, parameters))

    with session_scope() as s:
        event.listen(get_engine(), "before_cursor_execute", explain)
        offer = s.scalars(select(Offer)).first()
        found = {p.id for p in MatchEngine(s, load_crawl_config())._candidates(offer)}
        event.remove(get_engine(), "before_cursor_execute", explain)
        check("finds the product with that picture", offer.canonical_id in found)
    check("asks an index and never reads all pictures", bool(plans) and all("USING INDEX" in p for p in plans))

    print("\none listing cannot be saved")
    real, calls = ingest.ingest_offer, []

    def broken(ctx, raw, **kw):
        calls.append(raw.site_product_id)
        if raw.site_product_id == "c1":
            ctx.session.add(Offer(site_id=ctx.site("taobao").id, site_product_id="c0", url="x", title_raw="twice"))
            ctx.session.flush()  # breaks the unique rule, as a lock would break the flush
        if raw.site_product_id == "c2":
            raise OperationalError("insert", {}, Exception("database is locked"))
        if raw.site_product_id == "c3" and calls.count("c3") == 1:
            raise OperationalError("insert", {}, Exception("database is locked"))
        return real(ctx, raw, **kw)

    ingest.ingest_offer = broken
    stats = ingest.crawl_site("taobao", ["c"])
    ingest.ingest_offer = real
    check("only the broken ones are lost", (stats.new, stats.errors), (10, 2))
    check("a lock is tried once more, another error is not", [calls.count(c) for c in ("c0", "c1", "c2", "c3")], [1, 1, 2, 2])
    with session_scope() as s:
        check("the others are saved", s.scalar(select(func.count(Offer.id)).where(Offer.site_product_id.like("c%"))), 10)
        check("the search counts as finished", s.scalar(select(CrawlRun.ok).order_by(CrawlRun.id.desc())), True)

    print("\n" + "=" * 62)
    print("\n".join([f"{len(FAILS)} FAILURES", *("  - " + f for f in FAILS)]) if FAILS else "crawl locks OK")
    return bool(FAILS)


if __name__ == "__main__":
    raise SystemExit(main())
