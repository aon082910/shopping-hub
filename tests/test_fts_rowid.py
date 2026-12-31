"""The search index keys each row by product id (rowid = product_id).

Before 1.3.6 rows had automatic rowids, and refreshing one product deleted by the
UNINDEXED product_id column, which scans the whole index. Now index_product and
drop_product delete by rowid. An index built by an older version is moved over once
when the engine is created: newest row per product kept, orphans dropped. Rows an
older version adds later are put right on the next start.
"""

from __future__ import annotations

import contextlib
import io
import logging
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_ftsrowid_"))
_DB = _TMP / "t.db"
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{_DB.as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

from shoppinghub import cli  # noqa: E402
from shoppinghub.db import session as dbsession  # noqa: E402
from shoppinghub.db.models import CanonicalProduct  # noqa: E402
from shoppinghub.db.search import drop_product, index_product, search_product_ids  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402

FAILS: list[str] = []


def check(label, got, want):
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())


CAPTURE = Capture()
logging.getLogger("shoppinghub.db.search").addHandler(CAPTURE)
logging.getLogger("shoppinghub.db.search").setLevel(logging.INFO)


def restart() -> list[str]:
    """Drop the cached engine, as a new process would, and return what migration logged."""
    if dbsession._engine is not None:
        dbsession._engine.dispose()
    dbsession._engine, dbsession._SessionFactory = None, None
    CAPTURE.lines.clear()
    dbsession.get_engine()
    return [m for m in CAPTURE.lines if m.startswith("search index:")]


def raw(sql: str, params=()):
    con = sqlite3.connect(_DB)
    try:
        rows = con.execute(sql, params).fetchall()
        con.commit()
        return rows
    finally:
        con.close()


def mismatched() -> int:
    return raw("SELECT count(*) FROM product_fts WHERE rowid != product_id")[0][0]


def fts_rows() -> list[tuple]:
    return raw("SELECT rowid, product_id, title_en FROM product_fts ORDER BY rowid")


def ids(q: str) -> list[int]:
    with session_scope() as s:
        return [pid for pid, _ in search_product_ids(s, q)]


def main() -> int:
    init_db()
    titles = ["Alpha widget", "Beta gadget", "Gamma gizmo", "Delta doohickey"]
    with session_scope() as s:
        products = [CanonicalProduct(slug=t.lower().replace(" ", "-"), title_en=t) for t in titles]
        s.add_all(products)
        s.flush()
        for p in products:
            index_product(s, p)
        pid = [p.id for p in products]

    print("new index:")
    check("every row has rowid = product_id", mismatched(), 0)
    check("one row per product", len(fts_rows()), 4)
    check("search finds gizmo", ids("gizmo"), [pid[2]])

    print("index built by an older version:")
    raw("DELETE FROM product_fts")
    cols = "title_en, title_raw, brand, model, identifiers, specs, category_path, product_id"
    # Automatic rowids that do not match, an older duplicate of Alpha, an orphan.
    raw(f"INSERT INTO product_fts (rowid, {cols}) VALUES (501, 'Old alpha', '', '', '', '', '', '', ?)", (pid[0],))
    for n, (p, t) in enumerate(zip(pid, titles)):
        raw(f"INSERT INTO product_fts (rowid, {cols}) VALUES (?, ?, '', '', '', '', '', '', ?)", (600 + n, t, p))
    raw(f"INSERT INTO product_fts (rowid, {cols}) VALUES (700, 'Lost thing', '', '', '', '', '', '', 9999)")
    check("old layout has mismatches", mismatched(), 6)
    logged = restart()
    check("migration logged once", len(logged), 1)
    check("migration reports rows kept and dropped", "on 4 rows (2 duplicate or orphan" in (logged or [""])[0], True)
    check("no mismatches after migration", mismatched(), 0)
    check("rows after migration", fts_rows(),
          [(p, p, t) for p, t in sorted(zip(pid, titles))])
    check("search still finds alpha", ids("alpha"), [pid[0]])
    check("orphan gone", ids("lost"), [])

    print("second start:")
    check("nothing to migrate", restart(), [])

    print("a 1.3.5 write after migration:")
    raw("DELETE FROM product_fts WHERE product_id = ?", (pid[1],))
    raw(f"INSERT INTO product_fts ({cols}) VALUES ('Beta gadget v2', '', '', '', '', '', '', ?)", (pid[1],))
    check("old write gave an automatic rowid", mismatched(), 1)
    check("next start puts it right", len(restart()), 1)
    check("no mismatches after heal", mismatched(), 0)
    check("healed row kept the newer title", raw("SELECT title_en FROM product_fts WHERE rowid = ?", (pid[1],)),
          [("Beta gadget v2",)])

    print("index_product and drop_product by rowid:")
    with session_scope() as s:
        a = s.get(CanonicalProduct, pid[0])
        a.title_en = "Alpha widget pro"
        index_product(s, a)
        index_product(s, a)
        drop_product(s, pid[3])
    check("one row for alpha after two refreshes",
          raw("SELECT rowid, title_en FROM product_fts WHERE product_id = ?", (pid[0],)),
          [(pid[0], "Alpha widget pro")])
    check("other rows untouched", raw("SELECT count(*) FROM product_fts")[0][0], 3)
    # Search would still find it through the LIKE fallback: the product row is kept.
    check("dropped product has no index row", raw("SELECT count(*) FROM product_fts WHERE rowid = ?", (pid[3],))[0][0], 0)
    check("search finds the new title", ids("pro"), [pid[0]])

    print("reindex command:")
    with contextlib.redirect_stdout(io.StringIO()):
        code = cli.main(["reindex"])
    check("reindex exits 0", code, 0)
    check("reindex leaves one row per product", raw("SELECT count(*) FROM product_fts")[0][0], 4)
    check("reindex keeps rowid = product_id", mismatched(), 0)

    print(f"\n{'FAILED: ' + ', '.join(FAILS) if FAILS else 'all checks passed'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
