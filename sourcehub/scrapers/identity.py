"""Identity-only site adapters for sites fully parsed by a recipe.

After a site's parsing moved into its recipe, the old hand-written adapter class
has nothing left to do but say who the site is: its key, name, base URL, home
currency and whether it needs a forwarding agent. A site that also has a category
walk or an official API keeps its own class; this is for the rest.

`extract: legacy` on such a site no longer returns a working old parser (there is
none); it is simply ignored, and the recipe runs. The rollback for a recipe is
deleting the override file or restoring the shipped recipe from git.
"""

from __future__ import annotations

from .base import SiteAdapter


class IdentityAdapter(SiteAdapter):
    """A recipe-only site's identity. Not a parser: `search` is never called."""

    def search(self, keyword: str, max_pages: int | None = None):
        return iter(())

    def extra_headers(self) -> dict[str, str]:
        return {"Referer": self.base_url + "/", "Accept-Language": "en-US,en;q=0.9"}
