"""A recipe: the ordered rules that turn one listing or product page into records.

Why a data format instead of a Python class per site:

* **A site redesign becomes a data edit.** The whole maintenance cost of this
  project is sites moving their markup. When the rules live in YAML, the repair is
  a diff of three lines that can be reviewed, versioned and rolled back -- not a
  patch to a class that also holds pagination, currencies and quirks.
* **Order is explicit.** Every field holds a *list* of candidates and every tier is
  a list entry. The first rule that matches wins, and a later one is tried when it
  does not. That fallback chain is what survives the ordinary small reorganisations
  a site makes; a single selector does not.
* **The repair can write it.** An LLM cannot reliably produce Python, but it can
  produce this, and the result can be checked against the live page before it is
  kept (see `heal.py`).

Tiers, tried in the order the recipe lists them:

    json_blob   data the page already ships in a script global  (cheapest, most stable)
    jsonld      schema.org Product markup
    selectors   CSS rules against the DOM

Two storage locations, on purpose: the shipped folder under `shoppinghub/recipes/`
is what a release carries, and the override folder under the config directory is
what a repair writes. The override wins, so an upgrade never argues with a repair,
and deleting the override file reverts the site to the shipped rules.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml

from ..config import ROOT, config_dir

log = logging.getLogger(__name__)

TIER_KINDS = ("json_blob", "jsonld", "json", "selectors", "sitemap")
RULE_OPS = ("css", "attr", "regex", "json", "const", "slug", "template", "ladder")
REGEX_FROM = ("text", "html", "url")

DEFAULT_MIN_RECORDS = 3
DEFAULT_MIN_PRICED_RATIO = 0.5
KEEP_VERSIONS = 3
HEAL_COOLDOWN_HOURS = 6

RECIPE_DIR_ENV = "SHOPPINGHUB_RECIPE_DIR"

# site key -> when it was last repaired, for the cooldown. Process-local: a restart
# forgetting the cooldown only costs one extra repair.
_LAST_HEAL: dict[str, dt.datetime] = {}


class RecipeError(ValueError):
    """A recipe that cannot be used. Reported at load, never swallowed silently."""


@dataclass
class Rule:
    op: str
    a: str = ""
    b: str = ""
    # css/attr only: search the whole document, not the record's own node. Needed
    # for things a template puts in a sibling block or the <head> (og:image).
    c: bool = False

    @classmethod
    def parse(cls, data: Any) -> "Rule":
        if not isinstance(data, dict) or len(data) != 1:
            raise RecipeError(f"a rule is one {RULE_OPS} entry, got {data!r}")
        (op, params), = data.items()
        if op not in RULE_OPS:
            raise RecipeError(f"unknown rule {op!r}; known: {', '.join(RULE_OPS)}")
        if op == "const":
            return cls(op, str(params))
        if isinstance(params, str):
            # `{"css": ".price"}` and `{"json": "a.b"}` are the common case, so a
            # bare string is accepted instead of insisting on the mapping.
            params = {"pattern": params} if op == "regex" else (
                {"path": params} if op == "json" else {"selector": params})
        if not isinstance(params, dict):
            raise RecipeError(f"{op} needs a mapping, got {params!r}")
        if op in ("css", "attr"):
            selector = str(params.get("selector") or "").strip()
            if not selector:
                raise RecipeError(f"{op} needs a selector")
            return cls(op, selector, str(params.get("name") or ""),
                       bool(params.get("doc")))
        if op == "regex":
            source = str(params.get("from") or "text")
            if source not in REGEX_FROM:
                raise RecipeError(f"regex from must be one of {REGEX_FROM}")
            pattern = str(params.get("pattern") or "")
            if not pattern:
                raise RecipeError("regex needs a pattern")
            return cls(op, source, pattern)
        if op == "slug":
            # Turn a URL slug into a title: strip a trailing identifier, then case it.
            return cls(op, str(params.get("strip") or ""), str(params.get("case") or ""))
        if op == "template":
            # Build a value from another record field, e.g. a product URL from an id.
            return cls(op, str(params.get("from") or ""), str(params.get("format") or ""))
        if op == "ladder":
            # A JSON price ladder (qty/price/currency per step), kept as JSON text so
            # the record can carry it without the rules learning about RawTier.
            return cls(op, str(params.get("path") or ""),
                       "|".join(str(params.get(k) or k) for k in ("qty", "price", "currency")))
        return cls(op, str(params.get("path") or ""))

    def to_dict(self) -> dict:
        if self.op == "const":
            return {"const": self.a}
        if self.op in ("css", "attr"):
            params: dict[str, Any] = {"selector": self.a}
            if self.op == "attr":
                params["name"] = self.b
            if self.c:
                params["doc"] = True
            return {self.op: params}
        if self.op == "regex":
            return {"regex": {"from": self.a, "pattern": self.b}}
        if self.op == "slug":
            return {"slug": {"strip": self.a, "case": self.b}}
        if self.op == "template":
            return {"template": {"from": self.a, "format": self.b}}
        if self.op == "ladder":
            qty, price, currency = self.b.split("|")
            params: dict[str, Any] = {"path": self.a}
            for key, value in (("qty", qty), ("price", price), ("currency", currency)):
                if value != key:  # an omitted key falls back to its own name
                    params[key] = value
            return {"ladder": params}
        return {"json": {"path": self.a}}


@dataclass
class Tier:
    kind: str
    containers: list[str] = field(default_factory=list)
    fields: dict[str, list[Rule]] = field(default_factory=dict)
    blob_names: list[str] = field(default_factory=list)
    records_path: str = ""

    @property
    def sitemaps(self) -> list[str]:
        """The tier's URLs. A sitemap tier keeps them in `containers`, so the two
        kinds share one dataclass; this names it properly at the call site."""
        return self.containers if self.kind == "sitemap" else []

    @classmethod
    def parse(cls, data: Any) -> "Tier":
        if not isinstance(data, dict):
            raise RecipeError(f"a tier is a mapping, got {data!r}")
        kind = str(data.get("kind") or "")
        if kind not in TIER_KINDS:
            raise RecipeError(f"unknown tier kind {kind!r}; known: {', '.join(TIER_KINDS)}")
        fields: dict[str, list[Rule]] = {}
        raw_fields = data.get("fields")
        if not isinstance(raw_fields, dict) or not raw_fields:
            raise RecipeError(f"{kind}: a tier needs fields")
        for name, rules in raw_fields.items():
            if not isinstance(rules, list) or not rules:
                raise RecipeError(f"{kind}: field {name} needs a list of rules")
            parsed = []
            for rule in rules:
                try:
                    parsed.append(Rule.parse(rule))
                except RecipeError as e:
                    raise RecipeError(f"{kind}: field {name}: {e}") from None
            fields[str(name)] = parsed
        containers = [str(c) for c in (data.get("containers") or data.get("sitemaps") or [])]
        if kind == "selectors" and not containers:
            raise RecipeError("the selectors tier needs at least one container")
        if kind == "sitemap" and not containers:
            raise RecipeError("the sitemap tier needs at least one sitemap URL")
        blob_names = [str(b) for b in data.get("blob_names") or []]
        if kind == "json_blob" and not blob_names:
            raise RecipeError("the json_blob tier needs blob_names")
        return cls(kind, containers, fields, blob_names,
                   str(data.get("records_path") or ""))


@dataclass
class Recipe:
    site: str
    phase: str
    version: int
    verified: str
    tiers: list[Tier]
    base_url: str = ""
    search_template: str = ""
    # Transport for the listing request. Blank `via` means the ordinary path
    # (`render` in config.yaml decides HTTP or browser); `via: browser` makes the
    # XHR from inside the page, which carries the site's own cookies and tokens.
    method: str = "GET"
    via: str = ""
    referer: str = ""
    body: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    required: list[str] = field(default_factory=lambda: ["url", "title", "site_product_id"])
    min_records: int = DEFAULT_MIN_RECORDS
    min_priced_ratio: float = DEFAULT_MIN_PRICED_RATIO
    url_pattern: str = ""
    # A record whose title matches one of these (case-insensitive) is a promo slot,
    # not a product (eBay pads its grid with a "Shop on eBay" card).
    exclude: list[str] = field(default_factory=list)
    # Detail pages only: where a spec table is and how to read its two columns.
    spec_containers: list[str] = field(default_factory=list)
    spec_key: list[Rule] = field(default_factory=list)
    spec_value: list[Rule] = field(default_factory=list)
    spec_split: str = ""
    # Key/value cells are siblings (dt/dd) rather than inside one node: zip the
    # matches inside each container instead of reading one pair per container.
    spec_pairs: bool = False
    learned: bool = False
    source_path: Optional[Path] = None
    # Non-fatal notes from parsing (a rule nobody can use is dropped, not fatal, so
    # the rest of a recipe still runs). Empty for a clean recipe.
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        out: dict[str, Any] = {
            "site": self.site,
            "phase": self.phase,
            "version": self.version,
            "verified": self.verified,
            "required": list(self.required),
            "validators": {
                "min_records": self.min_records,
                "min_priced_ratio": self.min_priced_ratio,
            },
            "tiers": [],
        }
        if self.base_url:
            out["base_url"] = self.base_url
        if self.search_template:
            out["search_template"] = self.search_template
        if self.method != "GET":
            out["method"] = self.method
        if self.via:
            out["via"] = self.via
        if self.referer:
            out["referer"] = self.referer
        if self.body:
            out["body"] = self.body
        if self.headers:
            out["headers"] = dict(self.headers)
        if self.url_pattern:
            out["url_pattern"] = self.url_pattern
        if self.exclude:
            out["exclude"] = list(self.exclude)
        if self.spec_containers:
            out["specs"] = {
                "container": list(self.spec_containers),
                "key": [r.to_dict() for r in self.spec_key],
                "value": [r.to_dict() for r in self.spec_value],
            }
            if self.spec_split:
                out["specs"]["split"] = self.spec_split
            if self.spec_pairs:
                out["specs"]["pairs"] = True
        for tier in self.tiers:
            entry: dict[str, Any] = {"kind": tier.kind,
                                     "fields": {k: [r.to_dict() for r in v]
                                                for k, v in tier.fields.items()}}
            if tier.containers:
                entry["sitemaps" if tier.kind == "sitemap" else "containers"] = (
                    list(tier.containers))
            if tier.blob_names:
                entry["blob_names"] = list(tier.blob_names)
            if tier.records_path:
                entry["records_path"] = tier.records_path
            out["tiers"].append(entry)
        return out


def parse_recipe(data: Any, *, site: str = "", phase: str = "",
                 learned: bool = False) -> Recipe:
    """Build a Recipe, raising RecipeError on anything unusable."""
    if not isinstance(data, dict):
        raise RecipeError("a recipe is a mapping")
    resolved_site = str(site or data.get("site") or "").strip()
    if not resolved_site:
        raise RecipeError("no site")
    resolved_phase = str(phase or data.get("phase") or "").strip()
    if not resolved_phase:
        raise RecipeError("no phase")
    raw_tiers = data.get("tiers")
    if not isinstance(raw_tiers, list) or not raw_tiers:
        raise RecipeError("no tiers")
    tiers = [Tier.parse(t) for t in raw_tiers]
    required = [str(f) for f in (data.get("required") or []) if str(f).strip()]
    if not required:
        raise RecipeError("no required fields")
    for tier in tiers:
        missing = [f for f in required if f not in tier.fields]
        if missing:
            raise RecipeError(f"the {tier.kind} tier cannot produce {', '.join(missing)}")
    specs = data.get("specs") or {}
    spec_key = [Rule.parse(r) for r in (specs.get("key") or [])]
    spec_value = [Rule.parse(r) for r in (specs.get("value") or [])]
    validators = data.get("validators") or {}
    try:
        version = int(data.get("version") or 1)
    except (TypeError, ValueError):
        raise RecipeError("version is not a number") from None
    return Recipe(
        site=resolved_site,
        phase=resolved_phase,
        version=version,
        verified=str(data.get("verified") or ""),
        tiers=tiers,
        base_url=str(data.get("base_url") or ""),
        search_template=str(data.get("search_template") or ""),
        method=str(data.get("method") or "GET").upper(),
        via=str(data.get("via") or "").lower(),
        referer=str(data.get("referer") or ""),
        body=str(data.get("body") or ""),
        headers={str(k): str(v) for k, v in (data.get("headers") or {}).items()},
        required=required,
        # 0 is a meaningful value for both (a sitemap has no prices at all), so the
        # presence of the key decides, not its truthiness.
        min_records=int(validators.get("min_records", DEFAULT_MIN_RECORDS)),
        min_priced_ratio=float(
            validators.get("min_priced_ratio", DEFAULT_MIN_PRICED_RATIO)),
        url_pattern=str(data.get("url_pattern") or ""),
        exclude=[str(x) for x in (data.get("exclude") or []) if str(x).strip()],
        spec_containers=[str(c) for c in (specs.get("container") or [])],
        spec_key=spec_key,
        spec_value=spec_value,
        spec_split=str(specs.get("split") or ""),
        spec_pairs=bool(specs.get("pairs")),
        learned=bool(learned),
    )


# ---------------------------------------------------------------- storage

def shipped_root() -> Path:
    return ROOT / "shoppinghub" / "recipes"


def override_root() -> Path:
    """Where repairs are written. Honours SHOPPINGHUB_RECIPE_DIR, else the config dir."""
    from ..envnames import env

    raw = env(RECIPE_DIR_ENV.removeprefix("SHOPPINGHUB_"))
    return Path(raw) if raw else config_dir() / "recipes"


def override_path(site: str, phase: str) -> Path:
    return override_root() / f"{site}.{phase}.yaml"


def load_recipe(site: str, phase: str = "search") -> Optional[Recipe]:
    """The recipe for a site, override first. None when there is neither."""
    for path, learned in ((override_path(site, phase), True),
                          (shipped_root() / site / f"{phase}.yaml", False)):
        if not path.exists():
            continue
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception as e:
            raise RecipeError(f"{path.name}: {e}") from None
        recipe = parse_recipe(data, site=site, phase=phase, learned=learned)
        recipe.source_path = path
        return recipe
    return None


def save_recipe(recipe: Recipe, site: str = "") -> Path:
    """Write a repaired recipe, keeping the previous versions for rollback."""
    site = site or recipe.site
    root = override_root()
    root.mkdir(parents=True, exist_ok=True)
    current = override_path(site, recipe.phase)
    if current.exists():
        history = root / f"{site}-v{_version_of(current)}.yaml"
        history.write_text(current.read_text(encoding="utf-8"), encoding="utf-8")
    recipe.verified = dt.date.today().isoformat()
    recipe.learned = True
    text = yaml.safe_dump(recipe.to_dict(), sort_keys=False, allow_unicode=True,
                          width=100)
    tmp = current.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(current)
    _trim_history(root, site)
    return current


def _version_of(path: Path) -> int:
    try:
        return int((yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("version", 0))
    except Exception:
        return 0


def _trim_history(root: Path, site: str) -> None:
    files = sorted(root.glob(f"{site}-v*.yaml"),
                   key=lambda p: int(p.stem.rsplit("-v", 1)[-1]))
    for old in files[:-KEEP_VERSIONS]:
        old.unlink(missing_ok=True)


def recipe_sites() -> list[str]:
    """Sites with a shipped recipe, for the contract test and the admin page."""
    root = shipped_root()
    if not root.exists():
        return []
    return sorted(p.name for p in root.iterdir() if p.is_dir())


def reset_memory() -> None:
    _LAST_HEAL.clear()


# ---------------------------------------------------------------- cooldown

def mark_healed(site: str, when: Optional[dt.datetime] = None) -> None:
    _LAST_HEAL[site] = when or dt.datetime.now(dt.timezone.utc)


def cooldown_active(site: str, hours: int = HEAL_COOLDOWN_HOURS,
                    now: Optional[dt.datetime] = None) -> bool:
    last = _LAST_HEAL.get(site)
    if last is None:
        return False
    elapsed = (now or dt.datetime.now(dt.timezone.utc)) - last
    return elapsed.total_seconds() < hours * 3600
