"""Every listing without a sibling gets its turn in the weekly rematch.

It took the first 5,000 in no set order, so the same ones each week, and never came to the other 26,000.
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
_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_turns_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from sqlalchemy import select  # noqa: E402

from shoppinghub import cli  # noqa: E402
from shoppinghub.db.models import CanonicalProduct, Offer, Site  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from shoppinghub.pipeline.matching import MatchEngine, rebuild_product  # noqa: E402

FAILS: list[str] = []
WORDS = "anvil bassoon canoe dulcimer easel fiddle gazebo harpoon igloo jigsaw".split()


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def add(s, n: str, title: str, active: bool = True) -> None:
    p = CanonicalProduct(slug=n, title_en=title, is_active=True)
    s.add(p)
    s.flush()
    s.add(Offer(site_id=s.scalar(select(Site.id).limit(1)), site_product_id=n, url=f"https://x.test/{n}", title_raw=title,
                title_en=title, price_usd=9.0, canonical_id=p.id, match_method="new", is_active=active))
    s.flush()
    rebuild_product(s, p)


def rematch(limit: int) -> list[str]:
    """The listings that were looked at, in order."""
    seen: list[str] = []
    real = MatchEngine.match
    MatchEngine.match = lambda self, offer, specs=(): (seen.append(offer.site_product_id), real(self, offer, specs))[1]
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["rematch", "--limit", str(limit)])
    finally:
        MatchEngine.match = real
    return seen


def main() -> int:
    init_db()
    with session_scope() as s:
        for i, word in enumerate(WORDS[:7]):
            add(s, str(i), f"{word} {word}")
        add(s, "left", "kettle kettle", active=False)
    with session_scope() as s:
        before = {o.site_product_id: o.updated_at for o in s.scalars(select(Offer))}
    check("the first run", rematch(3), ["0", "1", "2"])
    check("the next goes on where it stopped", rematch(3), ["3", "4", "5"])
    with session_scope() as s:
        add(s, "new", "lantern lantern")
    check("one that came since has its turn before the old ones come back", rematch(3), ["6", "new", "0"])
    check("then it starts again with the one that waited longest", rematch(3), ["1", "2", "3"])
    with session_scope() as s:
        check("a turn does not count as a change of the listing",
              {o.site_product_id: o.updated_at for o in s.scalars(select(Offer)) if o.site_product_id != "new"}, before)
    seen = rematch(100)
    check("a run that is big enough looks at each once", (len(seen), len(set(seen))), (8, 8))

    real = MatchEngine.match

    def breaks(self, offer, specs=()):
        if offer.site_product_id == "2":
            raise RuntimeError("stop")
        return real(self, offer, specs)

    with session_scope() as s:
        s.query(Offer).update({"rematch_tried_at": None})
    MatchEngine.match = breaks
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["rematch", "--limit", "100"])
    finally:
        MatchEngine.match = real
    check("one listing that fails does not end the run", code, 0)
    with session_scope() as s:
        check("and had its turn", [o.site_product_id for o in s.scalars(select(Offer).where(Offer.rematch_tried_at.is_(None)))], ["left"])
    print("\n" + "=" * 62)
    print(f"{len(FAILS)} FAILURES" if FAILS else "rematch turns OK")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
