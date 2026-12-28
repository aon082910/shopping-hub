"""Repair a recipe that has stopped working, and only keep the repair if it is good.

A model is asked for new candidates when a page yields too little, and its answer is
then *run against the same page* before anything is written. That check is the
whole point: without it a repair is a guess that silently changes what the site is
believed to say. A candidate is kept only when it

  * parses as a recipe at all,
  * finds at least the gate number of records (90% of what the site used to yield,
    never fewer than the recipe's own minimum),
  * fills every required field on every record,
  * prices at least the usual share of them, and never prices one at zero,
  * produces URLs of the site's own shape.

Everything else is thrown away with a reason, and the old recipe stays. Repairs are
rate-limited per site: a page that is half-broken should not be re-prompted on
every crawl, and a model asked twice in a minute tends to answer twice the same way.
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass
from typing import Optional, Protocol

import httpx

from ..config import get_settings
from .cascade import extract
from .recipe import (Recipe, RecipeError, cooldown_active, load_recipe,
                     mark_healed, parse_recipe, save_recipe)

log = logging.getLogger(__name__)

MAX_HTML_CHARS = 250_000
SYSTEM_PROMPT = """You repair web scraper rules for an e-commerce price comparison \
crawler. You are given one HTML page and the job it must do. Answer with ONE JSON \
object and nothing else.

Shape:
{"kind": "selectors" | "json_blob" | "jsonld",
 "containers": ["CSS selector matching ONE listing"],
 "blob_names": ["script global name"],
 "records_path": "dotted.path.to.the.list",
 "fields": {"<field>": [<rule>, ...]}}

A rule is exactly one of:
{"css": {"selector": "..."}}
{"attr": {"selector": "...", "name": "attribute"}}
{"regex": {"from": "text" | "html" | "url", "pattern": "..."}}
{"json": {"path": "dotted.path"}}
{"const": "value"}

Rules for a field are tried in order: put the most specific first and one broad \
fallback after it. Use a json_blob tier when the page ships the listings in a script \
variable, jsonld when it publishes schema.org Product markup, otherwise selectors. \
Prefer stable hooks (data-* attributes, URL shapes, structural classes) over \
hashed or auto-generated class names. Never invent fields that are not asked for."""


class Llm(Protocol):
    def complete(self, system: str, user: str) -> str: ...


class HttpLlm:
    """The configured OpenAI-compatible gateway (OmniRoute). No new dependency."""

    def __init__(self, model: str = ""):
        s = get_settings()
        self.base_url = (s.llm_base_url or "").rstrip("/")
        self.model = model or getattr(s, "extract_model", "") or s.llm_model
        self.key = s.llm_api_key

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    def complete(self, system: str, user: str) -> str:
        if not self.base_url:
            raise RuntimeError("no LLM gateway configured (LLM_BASE_URL)")
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        resp = httpx.post(
            f"{self.base_url}/chat/completions",
            headers=headers,
            json={"model": self.model, "max_tokens": 2000,
                  "messages": [{"role": "system", "content": system},
                               {"role": "user", "content": user}]},
            timeout=120,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"] or ""


@dataclass
class Outcome:
    saved: bool
    reason: str
    version: Optional[int] = None


def gate_for(recipe: Recipe, baseline: int) -> int:
    """How many records a repair must find to be worth keeping."""
    return max(recipe.min_records, math.ceil(baseline * 0.9))


def heal(recipe: Recipe, html: str, llm: Llm, *, baseline: int,
         force: bool = False) -> Outcome:
    """Propose, check and (only on success) save a new recipe."""
    floor = gate_for(recipe, baseline)
    if not html:
        return Outcome(False, "no page to repair from")
    if not force and cooldown_active(recipe.site):
        return Outcome(False, "cooldown")
    if len(extract(recipe, html).records) >= floor:
        return Outcome(False, "already ok")

    try:
        answer = llm.complete(SYSTEM_PROMPT, _prompt(recipe, html, floor))
    except Exception as e:
        return Outcome(False, f"the model failed: {e}")

    try:
        candidate = _candidate(recipe, answer)
    except RecipeError as e:
        return Outcome(False, f"unusable answer: {e}")

    problem = _verdict(candidate, html, floor)
    if problem:
        return Outcome(False, problem)

    # Base the version on whatever is on disk, not on the (possibly stale) recipe a
    # long-running crawl is holding, or two repairs collide on one version number.
    current = load_recipe(recipe.site, recipe.phase)
    candidate.version = max(recipe.version, current.version if current else 0) + 1
    candidate.learned = True
    try:
        save_recipe(candidate, recipe.site)
    except Exception as e:
        return Outcome(False, f"could not save: {e}")
    mark_healed(recipe.site)
    log.info("[%s] recipe repaired to version %s (%s records)",
             recipe.site, candidate.version, floor)
    return Outcome(True, f"repaired to version {candidate.version}",
                   candidate.version)


def _prompt(recipe: Recipe, html: str, floor: int) -> str:
    shape = recipe.url_pattern or "the site's own product URL"
    return (
        f"site: {recipe.site}\nphase: {recipe.phase}\n"
        f"base url: {recipe.base_url or 'unknown'}\n"
        f"product URLs look like: {shape}\n"
        f"fields required on every record: {', '.join(recipe.required)}\n"
        f"you must be able to match at least {floor} records on this page\n\n"
        "page html follows (trimmed, scripts kept):\n"
        + html[:MAX_HTML_CHARS]
    )


def _candidate(recipe: Recipe, answer: str) -> Recipe:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (answer or "").strip())
    try:
        data = json.loads(text)
    except Exception:
        # Prose or a fence around the object: fall back to the outermost braces.
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise RecipeError("no JSON object in the answer") from None
        try:
            data = json.loads(text[start:end + 1])
        except Exception:
            # A truncated or otherwise broken object must be a rejection, not a
            # crash: an unparseable answer is exactly what the gate is here for.
            raise RecipeError("the answer is not valid JSON") from None
    if not isinstance(data, dict):
        raise RecipeError("the answer is not an object")
    tier = (data.get("tiers") or [data])[0]
    return parse_recipe({
        "site": recipe.site,
        "phase": recipe.phase,
        "version": recipe.version + 1,
        "required": recipe.required,
        "validators": {"min_records": recipe.min_records,
                       "min_priced_ratio": recipe.min_priced_ratio},
        "base_url": recipe.base_url,
        "search_template": recipe.search_template,
        "url_pattern": recipe.url_pattern,
        "tiers": [tier],
    })


def _verdict(candidate: Recipe, html: str, floor: int) -> str:
    """Why this candidate is not good enough, or '' when it is."""
    result = extract(candidate, html)
    if len(result.records) < floor:
        return (f"answer found {len(result.records)} records, "
                f"needs {floor}")
    priced = [r for r in result.records if r.get("price")]
    if len(priced) / len(result.records) < candidate.min_priced_ratio:
        return (f"answer priced {len(priced)}/{len(result.records)}, "
                f"needs {candidate.min_priced_ratio:.0%}")
    for record in result.records:
        if record.get("price") and re.fullmatch(r"0(\.0+)?", record["price"]):
            return f"answer priced a record at zero ({record['url']})"
        url = record.get("url") or ""
        if candidate.url_pattern:
            if not re.search(candidate.url_pattern, url):
                return f"answer found a URL of the wrong shape ({url})"
        elif not url.startswith("http"):
            return f"answer found a relative URL ({url})"
    return ""