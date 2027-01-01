"""A portable, tool-neutral export of the catalog.

Any other app (or Claude) can read this without knowing Shopping Hub's database:
one JSON object per product, with every active listing nested under it. The shape
is deliberately small and stable, documented in ``EXPORT_SCHEMA`` so another
model can import it without reading this code.

    {"schema": "shopping-hub.products/1",
     "exported_at": "2026-12-28T...",
     "products": [ {...}, ... ]}
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Iterable, Iterator, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import CanonicalProduct, Offer, Site

SCHEMA = "shopping-hub.products/1"

EXPORT_SCHEMA = {
    "schema": SCHEMA,
    "product": {
        "id": "int, Shopping Hub canonical product id",
        "slug": "str, URL slug of the product page",
        "title": "str, English title",
        "brand": "str|null",
        "model": "str|null",
        "mpn": "str|null",
        "gtin": "str|null",
        "category": "str|null",
        "best_price_usd": "number|null, lowest active unit price",
        "max_price_usd": "number|null",
        "best_landed_usd": "number|null, unit + shipping at MOQ",
        "min_moq": "int|null",
        "offers": [{
            "site": "str, site key (aliexpress, madeinchina, ...)",
            "site_name": "str",
            "title": "str, the listing title",
            "url": "str",
            "price": "number|null, in `currency`",
            "currency": "str, ISO code",
            "price_usd": "number|null",
            "moq": "int",
            "moq_unit": "str",
            "shipping_usd": "number|null",
            "landed_usd": "number|null",
            "seller": "str|null",
            "rating": "number|null",
            "orders": "int|null",
            "in_stock": "bool",
            "last_seen": "ISO date str|null",
        }],
    },
}


def _iso(value: Optional[dt.datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def product_dict(p: CanonicalProduct, offers: list[Offer],
                 sites: dict[int, Site]) -> dict:
    rows = []
    for o in offers:
        site = sites.get(o.site_id)
        rows.append({
            "site": site.key if site else None,
            "site_name": site.name if site else None,
            "title": o.title_en or o.title_raw,
            "url": o.url,
            "price": o.price_min,
            "currency": o.currency,
            "price_usd": o.price_usd,
            "moq": o.moq,
            "moq_unit": o.moq_unit,
            "shipping_usd": o.shipping_cost_usd,
            "landed_usd": o.landed_cost_usd,
            "seller": o.seller_name,
            "rating": o.rating,
            "orders": o.orders_count,
            "in_stock": bool(o.in_stock),
            "last_seen": _iso(o.last_seen),
        })
    rows.sort(key=lambda r: (r["price_usd"] is None, r["price_usd"] or 0))
    return {
        "id": p.id,
        "slug": p.slug,
        "title": p.title_en or p.title_raw,
        "brand": p.brand,
        "model": p.model,
        "mpn": p.mpn,
        "gtin": p.gtin,
        "category": p.category.path if p.category else None,
        "best_price_usd": p.best_price_usd,
        "max_price_usd": p.max_price_usd,
        "best_landed_usd": p.best_landed_usd,
        "min_moq": p.min_moq,
        "offers": rows,
    }


def iter_product_dicts(session: Session, products: Iterable[CanonicalProduct],
                       batch: int = 200) -> Iterator[dict]:
    """Products with their active offers, a batch of ids at a time."""
    sites = {s.id: s for s in session.scalars(select(Site)).all()}
    products = list(products)
    for start in range(0, len(products), batch):
        chunk = products[start:start + batch]
        ids = [p.id for p in chunk]
        by_product: dict[int, list[Offer]] = {pid: [] for pid in ids}
        for o in session.scalars(
            select(Offer).where(Offer.canonical_id.in_(ids), Offer.is_active.is_(True))
        ).all():
            by_product.setdefault(o.canonical_id, []).append(o)
        for p in chunk:
            yield product_dict(p, by_product.get(p.id, []), sites)


def export_jsonl(session: Session, products: Iterable[CanonicalProduct]) -> str:
    """One product object per line (no wrapper), for streaming into another app."""
    lines = [json.dumps(d, ensure_ascii=False)
             for d in iter_product_dicts(session, products)]
    return "\n".join(lines) + ("\n" if lines else "")


def export_document(session: Session, products: Iterable[CanonicalProduct]) -> dict:
    return {
        "schema": SCHEMA,
        "exported_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "products": list(iter_product_dicts(session, products)),
    }
