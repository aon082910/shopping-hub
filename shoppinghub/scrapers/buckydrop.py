"""BuckyDrop -- a 1688 forwarding agent.

Parsed by `shoppinghub/recipes/buckydrop/search.yaml` (its endpoint called from
inside the browser tab that the site's httpOnly cookie needs). This class is the
site's identity only: key, name, base URL, currency, needs_agent. See
`shoppinghub/scrapers/identity.py`.
"""

from __future__ import annotations

from .identity import IdentityAdapter

SOURCING_URL = "https://www.buckydrop.com/en/sourcing"
SEARCH_API = "https://www.buckydrop.com/api/buckydrop/portal/product/page-search-new"


class BuckydropAdapter(IdentityAdapter):
    key = "buckydrop"
    name = "BuckyDrop"
    base_url = "https://www.buckydrop.com"
    home_currency = "CNY"
    needs_agent = True
    legacy_parser = False
