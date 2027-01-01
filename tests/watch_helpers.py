"""What the watch alert tests share: a scratch database, products, and a fake webhook.

Import it before anything from the app: it points the app at the scratch database.
No test here sends anything: ``Webhook`` stands in for ``httpx.post``.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_alerts_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")
os.environ["TRANSLATE_PROVIDER"] = "none"

import httpx  # noqa: E402
from sqlalchemy import select  # noqa: E402

from shoppinghub.db.models import CanonicalProduct, Offer, Site, Watch  # noqa: E402
from shoppinghub.db.session import session_scope  # noqa: E402

HOOK = "https://hook.example.test/x"
FAILS: list[str] = []


def check(label, got, want=True) -> None:
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + ("" if ok else f"  (got {got!r}, want {want!r})"))
    if not ok:
        FAILS.append(label)


def finish(name: str) -> int:
    print("\n" + "=" * 60)
    if FAILS:
        print(f"{len(FAILS)} FAILED:")
        for f in FAILS:
            print(" -", f)
        return 1
    print(f"{name} OK")
    return 0


class Webhook:
    """Takes the place of httpx.post. While ``up`` is False every post is answered with a 503."""

    def __init__(self) -> None:
        self.up = True
        self.tries = 0
        self.got: list[dict] = []
        self.during = lambda: None
        httpx.post = self

    def __call__(self, url, json=None, timeout=None):
        self.tries += 1
        self.during()
        request = httpx.Request("POST", url)
        if self.up:
            self.got.append(json)
        return httpx.Response(200 if self.up else 503, request=request)

    def texts(self) -> list[str]:
        """The texts that arrived since the last call."""
        out, self.got = [b["text"] for b in self.got], []
        return out


def add_product(slug: str, price: float, site: str = "aliexpress", in_stock: bool = True) -> int:
    with session_scope() as s:
        p = CanonicalProduct(slug=slug, title_en=f"Product {slug}", site_count=1, offer_count=1)
        s.add(p)
        s.flush()
        pid = p.id
    add_offer(pid, price, site, in_stock)
    return pid


def add_offer(pid: int, price: float, site: str, in_stock: bool = True) -> None:
    with session_scope() as s:
        s.add(Offer(site_id=site_id(site), canonical_id=pid, site_product_id=f"{site}-{pid}",
                    url=f"https://example.test/{site}/{pid}", title_raw="Thing",
                    price_usd=price, is_active=True, in_stock=in_stock))


def site_id(key: str) -> int:
    with session_scope() as s:
        return s.scalar(select(Site.id).where(Site.key == key))


def set_offer(pid: int, **values) -> None:
    with session_scope() as s:
        for o in s.scalars(select(Offer).where(Offer.canonical_id == pid)):
            for name, value in values.items():
                setattr(o, name, value)


def add_watch(pid: int, **values) -> int:
    values.setdefault("notify_url", HOOK)
    with session_scope() as s:
        w = Watch(canonical_id=pid, **values)
        s.add(w)
        s.flush()
        return w.id
