"""An MCP server for Claude (or any MCP client) over Shopping Hub's catalog.

Read-only tools over the same database the app uses, plus a crawl trigger and the
portable export, so another app can pull the catalog without knowing its schema.

Run it with the app's own Python:

    python -m sourcehub.mcp_server            # stdio, what Claude Desktop wants
    python -m sourcehub.cli mcp               # the same, through the CLI

Claude Desktop config (adjust the path):

    {"mcpServers": {"shopping-hub": {
        "command": "D:/AI Projects/AoN-Unraid-Apps/SourceHub/.venv/Scripts/python.exe",
        "args": ["-m", "sourcehub.mcp_server"],
        "cwd": "D:/AI Projects/AoN-Unraid-Apps/SourceHub"}}}

Every tool returns plain JSON text; errors are returned as {"error": "..."} so a
model can read what went wrong instead of getting a protocol failure.
"""

from __future__ import annotations

import json
import os
from typing import Any, Optional

from sqlalchemy import select

from .db.models import CanonicalProduct, Offer, Site
from .db.session import session_scope
from .pipeline.portable import EXPORT_SCHEMA, export_document, export_jsonl

# The DB path comes from the same settings the app uses; an MCP client that does
# not pass the app's environment can set SOURCEHUB_DB_URL in its own config.
os.environ.setdefault("SOURCEHUB_CONFIG_DIR", os.environ.get("SOURCEHUB_CONFIG_DIR", ""))

try:  # the v2 SDK (mcp >= 2.4) names the server class MCPServer
    from mcp.server import MCPServer as _Server
except Exception:  # pragma: no cover - older SDKs
    from mcp.server import FastMCP as _Server  # type: ignore

mcp = _Server("shopping-hub")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _products(session, *, q: str = "", site: str = "", limit: int = 20,
              offset: int = 0) -> tuple[list[CanonicalProduct], int]:
    from .db.search import search_product_ids

    stmt = select(CanonicalProduct)
    if q:
        ids = [pid for pid, _rel in search_product_ids(session, q, limit=5000)]
        if not ids:
            return [], 0
        stmt = stmt.where(CanonicalProduct.id.in_(ids))
    if site:
        row = session.scalar(select(Site).where(Site.key == site))
        if row is None:
            return [], 0
        keep = select(Offer.canonical_id).where(
            Offer.site_id == row.id, Offer.is_active.is_(True))
        stmt = stmt.where(CanonicalProduct.id.in_(keep))
    total = len(session.scalars(stmt).all())
    rows = session.scalars(
        stmt.order_by(CanonicalProduct.best_price_usd.is_(None),
                      CanonicalProduct.best_price_usd.asc())
        .offset(offset).limit(limit)
    ).all()
    return rows, total


@mcp.tool()
def search_products(q: str = "", site: str = "", limit: int = 20, offset: int = 0) -> str:
    """Search the catalog. Returns products with their cheapest offer per site.

    q: keywords (optional). site: a site key such as aliexpress or madeinchina
    (optional). limit/offset page the results.
    """
    from .pipeline.portable import iter_product_dicts

    with session_scope() as session:
        rows, total = _products(session, q=q, site=site, limit=limit, offset=offset)
        items = list(iter_product_dicts(session, rows))
    return _json({"total": total, "count": len(items), "products": items})


@mcp.tool()
def get_product(slug: str) -> str:
    """One product by its slug, with every active listing and its price."""
    from .pipeline.portable import iter_product_dicts

    with session_scope() as session:
        p = session.scalar(select(CanonicalProduct).where(CanonicalProduct.slug == slug))
        if p is None:
            return _json({"error": f"no product with slug {slug!r}"})
        item = next(iter_product_dicts(session, [p]), None)
    return _json(item or {"error": "not found"})


@mcp.tool()
def list_sites() -> str:
    """The sites the catalog holds, with how many active listings each has."""
    with session_scope() as session:
        rows = session.execute(
            select(Site.key, Site.name, Site.base_url).order_by(Site.name)
        ).all()
        out = []
        for key, name, url in rows:
            count = session.execute(
                select(Offer.id).join(Site, Site.id == Offer.site_id)
                .where(Site.key == key, Offer.is_active.is_(True))
            ).all()
            out.append({"key": key, "name": name, "base_url": url,
                        "active_offers": len(count)})
    return _json(out)


@mcp.tool()
def export_products(site: str = "", q: str = "", limit: int = 0,
                    format: str = "json") -> str:
    """The whole catalog (or a filtered slice) in a portable shape for another app.

    format "json": {"schema", "exported_at", "products": [...]}
    format "jsonl": one product object per line
    """
    with session_scope() as session:
        products = session.scalars(
            select(CanonicalProduct).order_by(CanonicalProduct.id)).all()
        if site:
            row = session.scalar(select(Site).where(Site.key == site))
            if row is None:
                return _json({"error": f"unknown site {site!r}"})
            keep = set(session.scalars(select(Offer.canonical_id).where(
                Offer.site_id == row.id, Offer.is_active.is_(True))).all())
            products = [p for p in products if p.id in keep]
        if q:
            from .db.search import search_product_ids

            ids = {pid for pid, _rel in search_product_ids(session, q, limit=100000)}
            products = [p for p in products if p.id in ids]
        if limit:
            products = products[:limit]
        if format == "jsonl":
            return export_jsonl(session, products)
        return _json(export_document(session, products))


@mcp.tool()
def export_schema() -> str:
    """The field names and meanings of the portable export."""
    return _json(EXPORT_SCHEMA)


@mcp.tool()
def crawl_site(site: str, keyword: str = "", pages: int = 1,
               fetch_details: bool = True) -> str:
    """Run a crawl now for one site and return what it found.

    Blocks until the crawl finishes; a few pages can take a minute. Prefer the
    app's own schedule for routine work and use this to fill a gap.
    """
    from .pipeline.ingest import crawl_site as run_crawl

    keywords = [keyword] if keyword else None
    try:
        stats = run_crawl(site, keywords, max_pages=pages, fetch_details=fetch_details)
    except Exception as e:
        return _json({"error": f"{type(e).__name__}: {e}"})
    return _json({"site": site, "stats": stats.__dict__})


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
