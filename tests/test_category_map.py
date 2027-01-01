"""A shop's category that fits none of ours is remembered once, and may find its place later.

Found in a night's crawl: such a category was saved without a place, and the next crawl saved it again. That ended
with "UNIQUE constraint failed: site_category_map", and the listing was lost.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_catmap_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"

from sqlalchemy import select  # noqa: E402

from shoppinghub.db.models import Site, SiteCategoryMap  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from shoppinghub.pipeline.categories import Categorizer  # noqa: E402

FAILS: list[str] = []
NOWHERE = "Zzyzx / Qwrtl"


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def crawl(title: str, path: str = NOWHERE) -> str:
    """One listing in a crawl of its own, as the next night is."""
    try:
        with session_scope() as s:
            c = Categorizer(s).resolve(site_id=s.scalar(select(Site.id).limit(1)), raw_path=path, title=title)
            return c.slug if c else "none"
    except Exception as e:
        return f"{type(e).__name__}: {str(e)[:90]}"


def rows(path: str = NOWHERE) -> list[tuple]:
    with session_scope() as s:
        return [(r.hits, r.category_id is not None)
                for r in s.scalars(select(SiteCategoryMap).where(SiteCategoryMap.raw_path == path[:512]))]


def main() -> int:
    init_db()
    check("a category that fits nowhere", crawl("Xqv"), "none")
    check("the next night it is found again", crawl("Xqv"), "none")
    check("it is there once, and counted", rows(), [(2, False)])
    check("a title that says more gives it a place", crawl("Digital oximeter"), "monitoring-devices")
    check("which is kept", rows(), [(3, True)])
    check("for the next listing too", crawl("Xqv"), "monitoring-devices")
    long = "Zzyzx " * 120
    check("a very long one", (crawl("Xqv", long), crawl("Xqv", long)), ("none", "none"))
    check("is there once", rows(long.strip()), [(2, False)])
    print("\n" + "=" * 62)
    print(f"{len(FAILS)} FAILURES" if FAILS else "category map OK")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
