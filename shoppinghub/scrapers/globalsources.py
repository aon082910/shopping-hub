"""Global Sources -- a B2B supplier directory.

Parsed by `shoppinghub/recipes/globalsources/` (cards are `li.card-box` on a Vue
SPA; the product page's schema.org node is the source). Many listings quote
"price on request" rather than a number, which the recipe's low priced gate
reflects. This class is the site's identity only.
"""

from __future__ import annotations

from .identity import IdentityAdapter


class GlobalSourcesAdapter(IdentityAdapter):
    key = "globalsources"
    name = "Global Sources"
    base_url = "https://www.globalsources.com"
    home_currency = "USD"
    legacy_parser = False
