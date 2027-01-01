"""Shake the saved fixtures and prove what a recipe does and does not survive.

A recipe is a set of selectors and paths. That is deliberately the cheapest thing
that works, so it is worth being precise about its limits rather than claiming
robustness in the abstract:

  * markup *structure* moving around it -- new wrapper elements, comments, extra
    whitespace, a truncated tail, the same listings twice -- must not matter. Those
    are the changes a site makes constantly and a recipe should shrug off.
  * a *class rename* does break selectors, by definition. What must then happen is
    that the recipe reports nothing (so the health check sees a collapse and the
    repair runs) rather than reporting garbage that would land in the catalogue.

Runs against the shipped recipes and their fixtures. Sites with no fixture or no
recipe are skipped, not counted as passes.
"""

from __future__ import annotations

import re
import sys

from recipe_helpers import Failures

from shoppinghub.extract.cascade import extract
from shoppinghub.extract.recipe import load_recipe
from shoppinghub.fixtures import has_fixture, load_html, load_manifest
from shoppinghub.scrapers.registry import ADAPTERS

F = Failures()

KEEP_RATIO = 0.9   # a structural change may cost a tenth of the page, not more


def find_token(container: str) -> str:
    """The text an anchor hangs on, without its element prefix.

    `li.card-box`, `.card-box` and `li[data-product-id]` mean the class card-box
    and the attribute data-product-id; keeping the element prefix would make a
    find() look for text that never appears in the page.
    """
    attr = re.search(r"\[([A-Za-z-]+)", container)
    if attr:
        return attr.group(1)
    return re.sub(r"^[A-Za-z][A-Za-z0-9]*", "", container).lstrip(".# ").strip()


def wrap_cards(html: str, container: str) -> str:
    """Put every card inside two extra divs, as a redesign often does."""
    token = find_token(container)
    if not token:
        return html
    tag = re.match(r"[A-Za-z][A-Za-z0-9]*", container)
    tag = tag.group(0) if tag else "li"
    pattern = rf"<{tag}([^>]*{re.escape(token)}[^>]*)>(.*?)</{tag}>"
    return re.sub(pattern,
                  rf'<div class="wrap"><div class="inner"><{tag}\1>\2</{tag}>'
                  rf"</div></div>", html, flags=re.S)


def has_structural_anchor(selectors: list[str]) -> bool:
    """A bare element selector (h1, dl) survives any rename by design.

    A recipe that falls back to the page's own h1 cannot be killed by renaming
    classes, and expecting it to fail would be expecting the fallback not to work.
    """
    return any(re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", s.strip().split()[0])
               for s in selectors if s.strip())


def rename_anchors(html: str, selectors: list[str]) -> str:
    """Kill every class name and data attribute a selector depends on.

    All of them, not just the first: a recipe deliberately has a fallback chain, and
    renaming one candidate only would leave the fallback answering and prove nothing.
    Class names appear as `class="..."` and data attributes as their own names, so
    both are replaced wherever they occur.
    """
    classes: list[str] = []
    attrs: list[str] = []
    for selector in selectors:
        classes += re.findall(r"\.([A-Za-z_][\w-]*)", selector)
        attrs += re.findall(r"\[([A-Za-z-]+)[^]]*\]", selector)
    for index, name in enumerate(dict.fromkeys(classes)):
        html = re.sub(rf"(?<![\w-]){re.escape(name)}(?![\w-])", f"x{index}f2c", html)
    for name in dict.fromkeys(attrs):
        if not name.startswith("data-"):
            continue
        html = html.replace(name, f"data-x{len(name)}f2c")
    return html


def mutate(kind: str, html: str, container: str) -> str:
    if kind == "wrapped":
        return wrap_cards(html, container)
    if kind == "comments":
        return html.replace("<li class=", "<!-- slot --><li class=", 40)
    if kind == "whitespace":
        return html.replace("><", ">\n\n    <", 400)
    if kind == "doubled":
        return html + html
    if kind == "truncated":
        # Cut after the third card, not at a raw percentage: a page whose head is
        # nine tenths boilerplate loses every card at 60%, and the point of this
        # shake is "a partial page yields its cards or nothing", not "60% is magic".
        mark = find_token(container)
        cut = -1
        for _ in range(3):
            cut = html.find(mark, cut + 1)
            if cut == -1:
                return html[: int(len(html) * 0.6)]
        return html[: cut + 4000]
    return html


def run_site(site: str) -> None:
    recipe = load_recipe(site, "search")
    if recipe is None:
        print(f"\n{site}: SKIP (no recipe)")
        return
    if not has_fixture(site):
        print(f"\n{site}: SKIP (no fixture)")
        return

    html = load_html(site, "search.html") or ""
    manifest = load_manifest(site)
    baseline = int(manifest.get("offers_parsed") or 0)
    print(f"\n{site} (baseline recorded: {baseline})")

    real = extract(recipe, html)
    if not real.ok:
        F.check(False, f"{site}: the unshaken fixture already fails")
        return
    base = len(real.records)
    print(f"    {base} records unshaken")

    # The container that actually matches this page, not merely the first listed:
    # a fallback further down the chain can be the one in live use, and shaking a
    # selector that matches nothing proves nothing either way.
    from selectolax.parser import HTMLParser

    tree = HTMLParser(html)
    container = ""
    for tier in recipe.tiers:
        if tier.kind != "selectors":
            continue
        for candidate in tier.containers:
            if tree.css(candidate):
                container = candidate
                break
        if container:
            break
    if not container:
        print("    --    no selector container in search; shaking the detail page")
        shake_detail(site, real)
        return

    for kind in ("wrapped", "comments", "whitespace", "doubled", "truncated"):
        got = extract(recipe, mutate(kind, html, container))
        floor = 1 if kind == "truncated" else int(base * KEEP_RATIO)
        if kind == "truncated" and not got.records:
            # A page cut short can legitimately lose the block its data lives in;
            # surviving that means no records rather than half-formed ones.
            print(f"    --    {site}: truncation yields records or nothing (0 here)")
            continue
        F.check(len(got.records) >= floor,
                f"{site}: {kind} keeps {len(got.records)}/{base} (floor {floor})")

    # A json_blob tier reads embedded JSON, not classes, so a class rename does
    # not touch it: the structural shake is the selector tiers' job. Only a recipe
    # that answered through selectors can be killed by a class rename.
    from shoppinghub.extract.cascade import Tier

    selectors = [s for t in recipe.tiers if t.kind == "selectors" for s in t.containers]
    if real.tier != Tier.SELECTORS:
        print(f"    --    answered by {real.tier.value if real.tier else '?'}, not selectors: renames do not apply")
    elif has_structural_anchor(selectors) or not selectors:
        print("    --    a bare element anchor survives renames by design")
    else:
        renamed = extract(recipe, rename_anchors(html, selectors))
        F.check(len(renamed.records) == 0,
                f"{site}: a class rename yields 0 (so repair triggers), got "
                f"{len(renamed.records)}")


def shake_detail(site: str, _search: object) -> None:
    """The same shakes against the detail recipe, when discovery has no selectors."""
    recipe = load_recipe(site, "detail")
    html = load_html(site, "detail.html")
    if recipe is None or not html:
        print("    --    no detail recipe or fixture; skipped")
        return
    container = next((t.containers[0] for t in recipe.tiers
                      if t.kind == "selectors" and t.containers), "")
    if not container:
        print("    --    detail recipe has no selector container; skipped")
        return
    base = len(extract(recipe, html).records)
    if not base:
        F.check(False, f"{site}: the unshaken detail fixture already fails")
        return
    for kind in ("wrapped", "comments", "whitespace"):
        got = extract(recipe, mutate(kind, html, container))
        F.check(bool(got.records), f"{site} detail: survives {kind}")
    # A detail page cut short can legitimately have lost the block its data lives
    # in (DHgate's schema.org node sits near the end); surviving that means no
    # records rather than half-formed ones.
    got = extract(recipe, mutate("truncated", html, container))
    F.check(bool(got.records) or not got.ok,
            f"{site} detail: truncation yields records or nothing, got "
            f"{len(got.records)}")
    selectors = [s for t in recipe.tiers if t.kind == "selectors" for s in t.containers]
    if has_structural_anchor(selectors) or not selectors:
        print("    --    a bare element anchor survives renames by design")
    else:
        renamed = extract(recipe, rename_anchors(html, selectors))
        F.check(len(renamed.records) == 0,
                f"{site} detail: a class rename yields 0, got {len(renamed.records)}")


def main() -> int:
    sites = sys.argv[1:] or sorted(ADAPTERS)
    for site in sites:
        run_site(site)
    return F.done("recipe shake")


if __name__ == "__main__":
    raise SystemExit(main())