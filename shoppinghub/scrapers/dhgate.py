"""DHgate -- small-lot wholesale, English, USD, ships to the US directly.

Parsed by `shoppinghub/recipes/dhgate/` (the search page embeds its whole result
set as a `totalProducts` array; the product page's spec block sits in the
`SectionProductSpecifications` section). This class is the site's identity only.
"""

from __future__ import annotations

from .identity import IdentityAdapter


class DHgateAdapter(IdentityAdapter):
    key = "dhgate"
    name = "DHgate"
    base_url = "https://www.dhgate.com"
    home_currency = "USD"
    legacy_parser = False
