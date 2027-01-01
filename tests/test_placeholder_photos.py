"""A shop's "loading" picture is not a product photo.

Geekbuying's result page carries the real photo in data-original and one shared
geek_loading.png in src. That picture was saved for every listing, so the matcher saw
"the same photo" everywhere and put printers and rolls of filament on one product.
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

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_placeholder_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from sqlalchemy import func, select  # noqa: E402

from shoppinghub import cli  # noqa: E402
from shoppinghub.db.models import CanonicalProduct, Image, MatchReview, Offer, Site  # noqa: E402
from shoppinghub.db.search import search_product_ids  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from shoppinghub.fixtures import FixtureFetcher  # noqa: E402
from shoppinghub.pipeline.images import ImageStore, is_placeholder  # noqa: E402
from shoppinghub.scrapers import get_adapter  # noqa: E402

FAILS: list[str] = []
LOADING = "https://static.gkbcdn.com/V1.4/en/images/geek_loading.png"
PRINTER, PRINTER2 = "Creality K2 Combo 3D Printer with 4kg PLA+ Filament", "Creality K2 Combo 3D Printer with 4kg PLA Filament"
ROLL, ROLL2 = "ERYONE High Speed PLA+ Filament 1kg - Blue", "Mecpow Transparent PETG Filament 4kg"


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def test_names() -> None:
    print("\nwhich pictures are placeholders")
    for url in (LOADING, "//x.test/img/loading.gif?v=2", "https://x.test/placeholder.svg", "https://x.test/a/lazy-blank.gif"):
        check(url, is_placeholder(url))
    for url in ("https://x.test/p/front-loading-washer-0.jpg", "https://x.test/loading/K2-printer.png",
                "https://x.test/p/blank-dvd-50-pack.png", "https://img.gkbcdn.com/p/x-531192-0._w280_.jpg", "", None):
        check(repr(url), is_placeholder(url), False)


def test_recipe() -> None:
    print("\nGeekbuying result page")
    html = (ROOT / "tests/fixtures/geekbuying/search.html").read_text(encoding="utf-8")
    adapter = get_adapter("geekbuying")
    adapter._fetcher = FixtureFetcher(html)
    try:
        offers = list(adapter.search("mini pc", max_pages=1))
    finally:
        adapter.close()
    photos = [o.image_urls[0] for o in offers if o.image_urls]
    check("every listing has a photo", len(photos) == len(offers) and len(offers) > 0)
    check("none is the loading picture", [p for p in photos if "geek_loading" in p], [])
    check("the photos differ", len(set(photos)), len(photos))


def test_not_saved() -> None:
    print("\nsaving photos")

    class Fetcher:
        asked: list[str] = []

        def download(self, url, referer=None):
            self.asked.append(url)
            return b""

    with session_scope() as s:
        store = ImageStore(s, Fetcher())
        store.ingest_many([LOADING, "https://x.test/real.jpg"], offer_id=None)
        check("the placeholder is not even downloaded", Fetcher.asked, ["https://x.test/real.jpg"])


def seed() -> None:
    with session_scope() as s:
        site = s.scalar(select(Site).where(Site.key == "geekbuying"))
        mixed = CanonicalProduct(slug="mixed", title_en=PRINTER, brand="Flashforge", model="Adventurer 5M",
                                 best_price_usd=24.68, is_active=True)
        human = CanonicalProduct(slug="human", title_en="Joined by hand", is_active=True)
        s.add_all([mixed, human])
        s.flush()

        def offer(n, title, price, product, method, photo=LOADING):
            o = Offer(site_id=site.id, site_product_id=str(n), url=f"https://x.test/{n}", title_raw=title,
                      title_en=title, source_lang="en", canonical_id=product.id, price_usd=price,
                      match_method=method, match_score=0.9)
            s.add(o)
            s.flush()
            s.add(Image(src_url=photo, offer_id=o.id, phash="c3693c96c3693c96" if photo == LOADING else "0123456789abcdef",
                        local_path="x.png", width=280, height=280, position=0))
            s.flush()
            return o

        first = offer(1, PRINTER, 599.69, mixed, "new")
        offer(2, PRINTER2, 589.0, mixed, "weighted")
        offer(3, ROLL, 24.68, mixed, "weighted")
        offer(4, ROLL2, 43.5, mixed, "weighted")
        offer(5, "Anything", 5.0, human, "human_merge")
        offer(6, "Something else", 6.0, human, "human")
        s.add(MatchReview(offer_id=first.id, canonical_id=human.id, score=0.75, signals={}, status="pending"))
        mixed.primary_image_id = s.scalar(select(Image.id).where(Image.offer_id == first.id))


def run(*args: str) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(["split-placeholders", *args])
    check(f"exit code of split-placeholders {' '.join(args)}".rstrip(), code, 0)
    return out.getvalue()


def groups() -> dict[str, int]:
    with session_scope() as s:
        return {o.site_product_id: o.canonical_id for o in s.scalars(select(Offer))}


def test_repair() -> None:
    print("\nrepairing products joined by a placeholder")
    seed()
    before = groups()
    run("--dry-run")
    check("a dry run changes nothing", groups(), before)

    print("  " + run().strip().replace("\n", "\n  "))
    g = groups()
    check("the filament left the printer", g["3"] != g["1"] and g["4"] != g["1"])
    check("the two rolls are apart", g["3"] != g["4"])
    check("the two printers with one name stay together", g["2"], g["1"])
    check("what a person joined stays joined", (g["5"], g["6"]), (before["5"], before["6"]))
    with session_scope() as s:
        printer = s.get(CanonicalProduct, g["1"])
        check("best price is a printer's", printer.best_price_usd, 589.0)
        check("the brand taken from another listing is gone", (printer.brand, printer.model), (None, None))
        check("no picture record is left", s.scalar(select(func.count(Image.id))), 0)
        check("nor a product photo", printer.primary_image_id, None)
        check("the open question that rested on it is gone", s.scalar(select(func.count(MatchReview.id))), 0)
        check("the roll is found by search", g["3"] in [i for i, _ in search_product_ids(s, "ERYONE", limit=5)])
    run()
    check("a second run changes nothing", groups(), g)


def main() -> int:
    init_db()
    for test in (test_names, test_recipe, test_not_saved, test_repair):
        test()
    print("\n" + "=" * 62)
    if FAILS:
        print(f"{len(FAILS)} FAILURES")
        for f in FAILS:
            print("  - " + f)
        return 1
    print("placeholder photos OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
