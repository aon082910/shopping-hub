"""Run a recipe's tiers, cheapest first, and stop at the first one that works.

The cascade exists so the most fragile thing available (CSS selectors against a
DOM) is only the third resort. Where a page ships its own JSON or schema.org
markup, that is read instead, and it survives exactly the redesigns that break
selectors.

A record that cannot fill every field the recipe declares *required* is dropped
rather than shipped half-empty: an offer with no URL cannot be ingested, and one
with no price would sit in the catalogue looking free. Dropped records are counted
so the health report can tell "the page is thinner today" from "the page parsed".
"""

from __future__ import annotations

import enum
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from selectolax.parser import HTMLParser

from ..scrapers.base import SiteAdapter
from ..util.http import absolute_url
from ..util.text import clean
from .recipe import Recipe, Rule, Tier

log = logging.getLogger(__name__)


class Tier(enum.Enum):
    JSON_BLOB = "json_blob"
    JSONLD = "jsonld"
    JSON = "json"
    SELECTORS = "selectors"
    SITEMAP = "sitemap"
    LLM = "llm"

    @property
    def rank(self) -> int:
        return _RANK[self]


_RANK = {Tier.JSON_BLOB: 1, Tier.JSON: 1, Tier.JSONLD: 2, Tier.SELECTORS: 3, Tier.SITEMAP: 3,
         Tier.LLM: 4}


@dataclass
class Extraction:
    records: list[dict] = field(default_factory=list)
    dropped: int = 0
    tier: Optional[Tier] = None
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.records)

    def add(self, record: dict) -> None:
        if self.records:
            record.setdefault("tier", self.tier.value if self.tier else "")
        self.records.append(record)


def extract(recipe: Recipe, html: str, keyword: str = "") -> Extraction:
    """Records from one page. Never raises for a page that simply does not fit."""
    tree = HTMLParser(html) if html else None
    best = Extraction()
    for tier in recipe.tiers:
        try:
            found = _run_tier(tier, recipe, html, tree, keyword)
        except Exception as e:  # a broken rule must not cost the other tiers
            log.debug("[%s] %s tier failed: %s", recipe.site, tier.kind, e)
            best.notes.append(f"{tier.kind}: {e}")
            continue
        if len(found.records) > len(best.records):
            best = found
        if len(found.records) >= recipe.min_records:
            return found
    return best


def _run_tier(tier: Tier, recipe: Recipe, html: str, tree,
              keyword: str = "") -> Extraction:
    out = Extraction(tier=Tier(tier.kind))
    for raw in _raw_records(tier, html, tree, recipe, keyword):
        record, missing = _resolve(tier, raw, recipe, tree)
        if missing:
            out.dropped += 1
            continue
        if _excluded(record, recipe):
            out.dropped += 1
            continue
        if any(r.get("site_product_id") == record.get("site_product_id")
               for r in out.records):
            continue
        out.add(record)
    if out.records:
        out.records[0]["tier"] = out.tier.value if out.tier else ""
        for r in out.records:
            r.setdefault("tier", out.tier.value if out.tier else "")
    return out


# ------------------------------------------------------------------ sources

def _raw_records(tier: Tier, html: str, tree, recipe: Recipe,
                 keyword: str) -> list[Any]:
    if tier.kind == "sitemap":
        return [{"url": u} for u in _sitemap_urls(tier, recipe, html, keyword)]
    if tier.kind == "json":
        # The whole response is JSON (an endpoint), records live at one path.
        try:
            return _walk(json.loads(html), tier.records_path)
        except ValueError:
            return []
    if tier.kind == "selectors":
        for container in tier.containers:
            nodes = tree.css(container) if tree is not None else []
            if nodes:
                return list(nodes)
        return []
    if tier.kind == "jsonld":
        node = SiteAdapter.json_ld_product(tree) if tree is not None else None
        return [node] if node else []
    if tier.kind == "json_blob":
        out: list[Any] = []
        for blob in SiteAdapter.json_blobs(html, *tier.blob_names):
            for record in _walk(blob, tier.records_path):
                # An empty records_path on a list-shaped blob means the items are
                # the records, not the list itself.
                if isinstance(record, list):
                    out.extend(item for item in record if isinstance(item, dict))
                else:
                    out.append(record)
        if out:
            return out
        # A Next.js / Apollo payload: a blob name that is a JSON key opens one
        # object per chunk, and records_path "" means that object is the record
        # (or the list inside it, when the key's value is an array). When the key
        # sits inside a larger product object (Best Buy's `buyingOptions` is a
        # list inside each product), the enclosing object is the record: it has
        # the skuId, name, price and image the tier asks for.
        from .jsonextract import objects_by_key, objects_containing

        wanted = []
        for rules in tier.fields.values():
            for rule in rules:
                if rule.op == "json" and rule.a:
                    wanted.append(rule.a.split(".")[0])
                    break
        for name in tier.blob_names:
            key = name.strip('"')
            found: list[Any] = []
            for obj in objects_by_key(html, key):
                items = _walk(obj, tier.records_path) if tier.records_path else [obj]
                for item in items:
                    if isinstance(item, list):
                        found.extend(x for x in item if isinstance(x, dict))
                    elif isinstance(item, dict):
                        found.append(item)
            # When the key's value is a list inside a larger product object, the
            # list items lack the fields the tier asks for; the enclosing object
            # has them, so fall through to it.
            complete = bool(found) and all(
                f in found[0] for f in wanted) if wanted else bool(found)
            if not complete and wanted:
                enclosing = list(objects_containing(html, key, wanted))
                if enclosing:
                    found = enclosing
            out.extend(found)
        return out
    return []


def _sitemap_urls(tier: Tier, recipe: Recipe, text: str, keyword: str) -> list[str]:
    """Product URLs out of sitemap XML, filtered to the site's shape and the query.

    Some shops have so little working search that their sitemap is the discovery
    route: every token of the keyword must appear in the URL slug. With no keyword
    (a category crawl) every URL of the right shape is returned.
    """
    urls = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", text or "")
    if not urls:
        return []
    if recipe.url_pattern:
        urls = [u for u in urls if re.search(recipe.url_pattern, u)]
    for name in tier.blob_names:  # optional substring the URL must also contain
        urls = [u for u in urls if name in u]
    tokens = [t for t in re.split(r"\W+", keyword.lower()) if len(t) > 1]
    if tokens:
        urls = [u for u in urls if all(t in u.lower() for t in tokens)]
    return urls


def _excluded(record: dict, recipe: Recipe) -> bool:
    """A promo slot, not a product (see Recipe.exclude)."""
    title = str(record.get("title") or "").strip().lower()
    return bool(title) and any(p.strip().lower() in title for p in recipe.exclude)


def _walk(node: Any, path: str) -> list[Any]:
    """Records at a dotted path; a list there means every entry is a record."""
    if not path:
        return [node]
    for part in path.split("."):
        if node is None:
            return []
        if isinstance(node, list):
            index = part.isdigit() and int(part) or 0
            node = node[index] if len(node) > index else None
        elif isinstance(node, dict):
            node = node.get(part)
        else:
            return []
    return node if isinstance(node, list) else [node]


# ------------------------------------------------------------------- fields

def _resolve(tier: Tier, raw: Any, recipe: Recipe,
             root: Any = None) -> tuple[dict, list[str]]:
    # A sitemap record is a URL already; everything else is built from the node.
    record: dict = {"url": raw["url"]} if isinstance(raw, dict) and "url" in raw else {}
    order = ["url"] + [f for f in tier.fields if f != "url"]
    # A template URL needs the id that it is built from, so it is retried after the
    # other fields have been resolved.
    deferred: list[Rule] = []
    for name in order:
        for rule in tier.fields.get(name, []):
            if rule.op == "template" and not record.get(name):
                deferred.append(rule)
                continue
            value = _apply(rule, raw, record, recipe, root)
            if value:
                record[name] = value
                break
    for rule in deferred:
        for name, rules in tier.fields.items():
            if rule in rules and not record.get(name):
                value = _apply(rule, raw, record, recipe, root)
                if value:
                    record[name] = value
    if record.get("url"):
        record["url"] = absolute_url(recipe.base_url, record["url"]) or record["url"]
    missing = [f for f in recipe.required if not record.get(f)]
    return record, missing


def _apply(rule: Rule, raw: Any, record: dict, recipe: Recipe,
           root: Any = None) -> str:
    if rule.op == "const":
        return rule.a
    if rule.op == "regex":
        return _regex(rule, raw, record)
    if rule.op == "slug":
        return _slug(rule, record)
    if rule.op == "template":
        source = record.get(rule.a) or ""
        return rule.b.replace("{value}", str(source)) if source and rule.b else ""
    if rule.op == "ladder":
        return _ladder(rule, raw)
    if isinstance(raw, dict):
        return _from_json(rule, raw)
    if raw is None or not hasattr(raw, "css_first"):
        return ""
    if rule.c and root is not None:
        raw = root
    if rule.op == "css":
        node = raw.css_first(rule.a)
        return clean(node.text()) if node else ""
    if rule.op == "attr":
        node = raw.css_first(rule.a)
        if not node:
            return ""
        return clean(node.attributes.get(rule.b) or "")
    if rule.op == "json":
        return ""
    return ""


def _from_json(rule: Rule, raw: dict) -> str:
    if rule.op != "json" or not rule.a:
        return ""
    node: Any = raw
    for part in rule.a.split("."):
        if isinstance(node, list):
            # A numeric segment indexes the list (image.0.url); anything else
            # means "the first element" (a single-valued field shipped as a list).
            if part.isdigit():
                idx = int(part)
                node = node[idx] if idx < len(node) else None
                continue
            node = node[0] if node else None
        if isinstance(node, dict):
            node = node.get(part)
        else:
            return ""
    if isinstance(node, (dict, list)):
        # A schema.org value that is an object: take the field that names it
        # (ImageObject.url, Brand.name, a Thing's @id).
        node = (node[0] if isinstance(node, list) and node else
                (node.get("name") or node.get("url") or node.get("@id"))
                if isinstance(node, dict) else None)
    value = clean(str(node)) if node is not None else ""
    return value if len(value) < 2000 else ""


def _ladder(rule: Rule, raw: Any) -> str:
    """A JSON price ladder as JSON text: [{qty, price, currency}, ...].

    Wholesale sites ship quantity breaks as a list, and a record field can only be
    a string; JSON keeps the structure so the adapter can rebuild the tiers.
    """
    if not isinstance(raw, dict) or not rule.a:
        return ""
    node = raw
    for part in rule.a.split("."):
        if isinstance(node, list):
            # A numeric segment indexes the list (image.0.url); anything else
            # means "the first element" (a single-valued field shipped as a list).
            if part.isdigit():
                idx = int(part)
                node = node[idx] if idx < len(node) else None
            else:
                node = node[0] if node else None
        if isinstance(node, dict):
            node = node.get(part)
        elif not isinstance(node, list):
            return ""
    if not isinstance(node, list):
        return ""
    qty, price, currency = rule.b.split("|")
    out = []
    for step in node:
        if not isinstance(step, dict):
            continue
        entry = {"qty": step.get(qty), "price": step.get(price)}
        ccy = step.get(currency)
        if ccy:
            entry["currency"] = ccy
        if entry["qty"] is not None and entry["price"] is not None:
            out.append(entry)
    return json.dumps(out) if out else ""


def _slug(rule: Rule, record: dict) -> str:
    """A title built from the URL's last segment, which stores name products that way."""
    tail = record.get("url", "").rsplit("/", 1)[-1].split("?")[0].split("#")[0]
    if not tail:
        return ""
    if rule.a:
        tail = re.sub(rule.a, "", tail)
    text = clean(tail.replace("-", " ").replace("_", " "))
    return text.title() if rule.b == "title" else text


def _regex(rule: Rule, raw: Any, record: dict) -> str:
    if rule.a == "url":
        subject = record.get("url", "")
    elif rule.a == "html":
        subject = getattr(raw, "html", "") or ""
    else:
        subject = (raw.text() if hasattr(raw, "text") else
                   (str(raw) if isinstance(raw, str) else ""))
    if not subject:
        return ""
    try:
        match = re.search(rule.b, subject)
    except re.error:
        return ""
    if not match:
        return ""
    return clean(match.group(1) if match.groups() else match.group(0))