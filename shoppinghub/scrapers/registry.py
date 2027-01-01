from __future__ import annotations

import logging
from typing import Iterator, Type

from ..config import CrawlConfig, load_crawl_config
from .base import SiteAdapter

log = logging.getLogger(__name__)


def _load() -> dict[str, Type[SiteAdapter]]:
    from .aliexpress import AliExpressAdapter
    from .alibaba import AlibabaAdapter
    from .banggood import BanggoodAdapter, GearBestAdapter
    from .bestbuy import BestBuyAdapter
    from .buckydrop import BuckydropAdapter
    from .chinavasion import ChinavasionAdapter
    from .components import LcscAdapter, OctopartAdapter
    from .dhgate import DHgateAdapter
    from .ebay import EbayAdapter
    from .globalsources import GlobalSourcesAdapter
    from .greetbuy import GreetbuyAdapter
    from .liuhuamall import LiuhuamallAdapter
    from .madeinchina import MadeInChinaAdapter
    from .storefronts import GeekbuyingAdapter, TomtopAdapter
    from .taobao_family import Alibaba1688Adapter, TaobaoAdapter, TmallAdapter
    from .temu import TemuAdapter

    classes = [
        AliExpressAdapter, AlibabaAdapter, Alibaba1688Adapter, TaobaoAdapter,
        TmallAdapter, DHgateAdapter, ChinavasionAdapter, GlobalSourcesAdapter,
        MadeInChinaAdapter, GearBestAdapter, BanggoodAdapter, EbayAdapter,
        BestBuyAdapter, LcscAdapter, OctopartAdapter, TomtopAdapter, GeekbuyingAdapter,
        TemuAdapter, GreetbuyAdapter, LiuhuamallAdapter, BuckydropAdapter,
    ]
    return {c.key: c for c in classes}


ADAPTERS: dict[str, Type[SiteAdapter]] = _load()


def _cls(site_key: str) -> Type[SiteAdapter]:
    try:
        return ADAPTERS[site_key]
    except KeyError:
        raise KeyError(
            f"unknown site {site_key!r}; known: {', '.join(sorted(ADAPTERS))}"
        ) from None


def uses_recipe(site_key: str, config: CrawlConfig) -> bool:
    """Whether this site is on the recipe engine right now.

    `extract: legacy` in config.yaml pins a site back to its old adapter, which is
    the rollback for the whole migration and has to keep working per site.
    """
    cls = _cls(site_key)
    if (str(config.site(site_key).get("extract") or "recipe").lower() == "legacy"
            and cls.legacy_parser):
        return False
    # A site whose official API is configured uses it while the keys are set.
    if cls.has_api_credentials():
        return False
    # Imported here, not at module level: `shoppinghub.scrapers` imports this module,
    # so a top-level import of anything that reaches back into `scrapers.base`
    # would arrive half-built.
    from ..extract.recipe import RecipeError, load_recipe

    try:
        return load_recipe(site_key, "search") is not None
    except RecipeError as e:
        log.warning("[%s] recipe does not load (%s); using the legacy adapter",
                    site_key, e)
        return False


def get_adapter(site_key: str, config: CrawlConfig | None = None) -> SiteAdapter:
    cfg = config or load_crawl_config()
    cls = _cls(site_key)
    if not uses_recipe(site_key, cfg):
        return cls(cfg)
    from .generic import RecipeAdapter

    return RecipeAdapter.for_site(cls, cfg)


def iter_adapters(
    site_keys: list[str] | None = None, config: CrawlConfig | None = None
) -> Iterator[SiteAdapter]:
    cfg = config or load_crawl_config()
    keys = site_keys or cfg.enabled_sites() or list(ADAPTERS)
    for k in keys:
        if k in ADAPTERS and cfg.site(k).get("enabled", True):
            yield get_adapter(k, cfg)