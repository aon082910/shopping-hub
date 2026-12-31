"""The portable export and the MCP server, over a tiny seeded catalog."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="shoppinghub_mcp_"))
os.environ["SHOPPINGHUB_DB_URL"] = f"sqlite:///{(_TMP / 't.db').as_posix()}"
os.environ["SHOPPINGHUB_MEDIA_DIR"] = str(_TMP / "media")

from sqlalchemy import select  # noqa: E402

from shoppinghub.db.models import CanonicalProduct, Offer, Site  # noqa: E402
from shoppinghub.db.session import init_db, session_scope  # noqa: E402
from shoppinghub.pipeline.portable import (EXPORT_SCHEMA, export_document,  # noqa: E402
                                          export_jsonl)

FAILS: list[str] = []


def check(ok: bool, label: str) -> None:
    print(("    ok    " if ok else "    FAIL  ") + label)
    if not ok:
        FAILS.append(label)


def main() -> int:
    init_db()
    with session_scope() as s:
        site = s.scalar(select(Site).where(Site.key == "madeinchina"))
        if site is None:
            site = Site(key="madeinchina", name="Made-in-China",
                        base_url="https://www.made-in-china.com")
            s.add(site)
            s.flush()
        p = CanonicalProduct(slug="thing-1", title_en="Thing One",
                             site_count=1, offer_count=1)
        s.add(p)
        s.flush()
        s.add(Offer(site_id=site.id, canonical_id=p.id, site_product_id="A1",
                    url="https://example.test/a1", title_raw="Thing One",
                    title_en="Thing One", currency="USD", price_min=3.5,
                    price_usd=3.5, landed_cost_usd=4.0, moq=2, in_stock=True))
        pid = p.id

    with session_scope() as s:
        p = s.get(CanonicalProduct, pid)
        doc = export_document(s, [p])
        check(doc["schema"] == EXPORT_SCHEMA["schema"], "the document carries the schema string")
        item = doc["products"][0]
        check(item["slug"] == "thing-1", "the product is exported")
        check(len(item["offers"]) == 1, "its offer is nested")
        check(item["offers"][0]["site"] == "madeinchina", "the offer names its site key")
        check(item["offers"][0]["price"] == 3.5, "the price is kept")
        line = export_jsonl(s, [p]).strip()
        check(json.loads(line)["id"] == pid, "jsonl is one parseable object per line")

    async def call_tools() -> None:
        from mcp import Client

        import shoppinghub.mcp_server as server

        async with Client(server.mcp) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            check({"search_products", "get_product", "list_sites",
                   "export_products", "export_schema"} <= names,
                  "the MCP server lists its tools")
            r = await c.call_tool("get_product", {"slug": "thing-1"})
            data = json.loads(r.content[0].text)
            check(data.get("slug") == "thing-1", "get_product returns the product")
            r = await c.call_tool("list_sites", {})
            sites = json.loads(r.content[0].text)
            check(any(s["key"] == "madeinchina" for s in sites),
                  "list_sites includes the seeded site")
            r = await c.call_tool("export_products", {"limit": 1, "format": "jsonl"})
            check(json.loads(r.content[0].text.strip().splitlines()[0])["slug"] == "thing-1",
                  "export_products returns the portable JSONL")
            r = await c.call_tool("export_schema", {})
            check(json.loads(r.content[0].text)["schema"] == EXPORT_SCHEMA["schema"],
                  "export_schema describes the shape")

    try:
        asyncio.run(call_tools())
    except Exception as e:
        import traceback

        traceback.print_exc(limit=4)
        check(False, f"mcp tools ran ({type(e).__name__}: {e})")

    print()
    if FAILS:
        print(f"{len(FAILS)} FAILURES")
        for f in FAILS:
            print("  - " + f)
        return 1
    print("mcp and export OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
