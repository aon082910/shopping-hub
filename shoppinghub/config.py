"""Settings (env) + crawl configuration (config.yaml).

Env holds secrets and machine-specific paths; config.yaml holds tunables you will
actually want to edit while the thing is running.
"""

from __future__ import annotations

import functools
import logging
import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from .envnames import env, load_env_files

ROOT = Path(__file__).resolve().parent.parent

# pydantic-settings' env_file loading only fills in the Settings *object* below --
# it never touches os.environ. That is invisible everywhere code reads a value off
# `get_settings()`, but providers.yaml's `value_env` / `${VAR}` placeholders
# (scrapers/provider.py) are resolved with a plain `os.environ.get`, by design,
# since a preset can name an arbitrary env var that has no matching Settings
# field. Without this, anything set only in .env -- which is the documented way
# to configure it -- was silently invisible to that lookup. `override=False` so a
# real environment variable (container secret, CI) still wins over .env.
load_env_files()

log = logging.getLogger(__name__)

PREFIX = "shoppinghub_"
NEW_DB, OLD_DB = "shopping-hub.db", "sourcehub.db"


def default_db_url() -> str:
    """The database when no URL is set. An install made as SourceHub keeps its
    ``sourcehub.db``: it is used where it is, never renamed, and never replaced by
    an empty new one."""
    image = env("IMAGE_CONFIG_DIR")
    folder = Path(image) / "db" if image else ROOT / "data"
    old, new = folder / OLD_DB, folder / NEW_DB
    if old.exists():
        if new.exists():
            log.warning("both %s and %s exist; using %s", old, new, old)
        return f"sqlite:///{old.as_posix()}"
    return f"sqlite:///{new.as_posix()}"


def default_data_path(name: str) -> str:
    """``media`` and ``browser_profile``: on the /config volume in a container."""
    image = env("IMAGE_CONFIG_DIR")
    return str((Path(image) if image else ROOT / "data") / name)


class OldAndNewNames(PydanticBaseSettingsSource):
    """The ``shoppinghub_*`` fields, through :func:`env` so old names still count."""

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        value = env(field_name[len(PREFIX):].upper()) if field_name.startswith(PREFIX) else ""
        return value or None, field_name, False

    def __call__(self) -> dict[str, Any]:
        out = {}
        for name, field in self.settings_cls.model_fields.items():
            value = self.get_field_value(field, name)[0]
            if value is not None:
                out[name] = value
        return out


def config_dir() -> Path:
    """Where the editable YAML files live.

    In a container the code is baked into the image but config.yaml, providers.yaml,
    duty.yaml and freight.yaml must survive upgrades and be editable from the host,
    so they move to a mounted volume. SHOPPINGHUB_CONFIG_DIR points there; without it
    everything stays beside the source, which is what a local checkout wants.
    """
    raw = env("CONFIG_DIR")
    return Path(raw) if raw else ROOT


def config_path(filename: str) -> Path:
    """Resolve one config file, preferring the mounted directory."""
    candidate = config_dir() / filename
    return candidate if candidate.exists() else ROOT / filename


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ROOT / ".env"), env_file_encoding="utf-8", extra="ignore",
        env_ignore_empty=True,
    )

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings,
                                   dotenv_settings, file_secret_settings):
        return (init_settings, OldAndNewNames(settings_cls), env_settings,
                dotenv_settings, file_secret_settings)

    # storage
    shoppinghub_db_url: str = Field(default_factory=default_db_url)
    shoppinghub_media_dir: str = Field(default_factory=lambda: default_data_path("media"))

    # translation
    # TRANSLATE_PROVIDER: claude, openai, deepl, google_free or none.
    # "openai" = any OpenAI-compatible gateway, e.g. OmniRoute on the Raspberry Pi:
    # LLM_BASE_URL=http://192.168.1.3:20128/v1, LLM_MODEL=apps-default (the OmniRoute
    # combo for apps), LLM_API_KEY=<OmniRoute key>.
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = "apps-default"
    # Model used to repair a broken extraction recipe. Blank reuses LLM_MODEL.
    extract_model: str = ""
    translate_provider: str = "none"
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-5"
    deepl_api_key: str = ""

    # networking
    # No longer used (1.3.7): the live-search rate limit reads the client address
    # from TRUSTED_PROXIES, like sign-in. Kept only so a leftover setting is logged
    # at startup instead of silently ignored.
    shoppinghub_trust_proxy: bool = False
    shoppinghub_proxy: str = ""

    # sign-in (AoN Sign-In Spec 2.0.1, see shoppinghub/auth.py)
    # AUTH_USERNAME: the first account's name. No password ships: it is chosen at first
    # login with the setup code printed to the log.
    auth_username: str = "aon0829"
    # TRUSTED_PROXIES: comma list of IPs/CIDRs whose forwarding headers are believed.
    # Empty (the default) trusts nobody, which is right behind cloudflared.
    trusted_proxies: str = ""
    # CORS_ORIGINS: extra full origins (https://host) allowed to send signed-in writes.
    cors_origins: str = ""
    shoppinghub_user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36"
    )

    # Spider-Hub's product feed (pipeline/spider_feed.py). The key is a secret: it is
    # never shown, logged or put in an address.
    spiderhub_url: str = ""
    spiderhub_app_key: str = ""

    # official APIs
    aliexpress_app_key: str = ""
    aliexpress_app_secret: str = ""
    aliexpress_tracking_id: str = ""
    alibaba_app_key: str = ""
    alibaba_app_secret: str = ""
    ebay_client_id: str = ""
    ebay_client_secret: str = ""
    octopart_client_id: str = ""
    octopart_client_secret: str = ""
    bestbuy_api_key: str = ""
    # Apify token for the hosted no-login Temu scraper (public pages, logged out).
    apify_token: str = ""
    easyship_api_token: str = ""   # live per-offer duty calc, incl. Section 301 -- see duty.py
    cn_provider_preset: str = "otapi"   # a key from providers.yaml
    cn_provider_base_url: str = ""      # overrides the preset's base_url
    cn_provider_key: str = ""

    # browser
    shoppinghub_browser_profile: str = Field(
        default_factory=lambda: default_data_path("browser_profile"))
    shoppinghub_headless: bool = True
    # Forwarding agents (superbuy/cssbuy/wegobuy/...) get their own profile
    # directory, one subfolder per agent, kept separate from the taobao/tmall/1688
    # site-login profile above -- a different account, on a different domain,
    # with no reason to share a cookie jar with the source sites.
    shoppinghub_agent_profile_dir: str = str(ROOT / "data" / "agent_profiles")

    # agent affiliate ids
    agent_ref_superbuy: str = ""
    agent_ref_wegobuy: str = ""
    agent_ref_cssbuy: str = ""
    agent_ref_sugargoo: str = ""
    agent_ref_hagobuy: str = ""
    agent_ref_usfans: str = ""

    @property
    def media_path(self) -> Path:
        p = Path(self.shoppinghub_media_dir)
        if not p.is_absolute():
            p = ROOT / p
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def browser_profile_path(self) -> Path:
        p = Path(self.shoppinghub_browser_profile)
        if not p.is_absolute():
            p = ROOT / p
        p.mkdir(parents=True, exist_ok=True)
        return p

    def agent_profile_path(self, agent_key: str) -> Path:
        base = Path(self.shoppinghub_agent_profile_dir)
        if not base.is_absolute():
            base = ROOT / base
        p = base / agent_key
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def db_url(self) -> str:
        url = self.shoppinghub_db_url
        if url.startswith("sqlite:///./"):
            url = "sqlite:///" + (ROOT / url[12:]).as_posix()
        if url.startswith("sqlite:"):
            # make sure the parent dir exists or SQLAlchemy blows up on first connect
            tail = url.split("sqlite:///", 1)[-1]
            Path(tail).parent.mkdir(parents=True, exist_ok=True)
        return url

    def agent_ref(self, agent_key: str) -> str:
        return getattr(self, f"agent_ref_{agent_key}", "") or ""


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


class CrawlConfig:
    """Thin dict wrapper over config.yaml with per-site fallback to defaults."""

    def __init__(self, data: dict[str, Any]):
        self._d = data

    @property
    def keywords(self) -> list[str]:
        return list(self._d.get("crawl", {}).get("keywords", []))

    @property
    def matching(self) -> dict[str, Any]:
        return self._d.get("matching", {})

    @property
    def extract(self) -> dict[str, Any]:
        return self._d.get("extract", {}) or {}

    @property
    def translation(self) -> dict[str, Any]:
        return self._d.get("translation", {})

    @property
    def schedule(self) -> dict[str, str]:
        return self._d.get("schedule", {})

    def crawl(self, key: str, default: Any = None) -> Any:
        return self._d.get("crawl", {}).get(key, default)

    def site(self, site_key: str) -> dict[str, Any]:
        crawl = self._d.get("crawl", {})
        base = {
            "enabled": True,
            "delay_seconds": crawl.get("default_delay_seconds", 2.5),
            "concurrency": crawl.get("default_concurrency", 2),
            "max_pages_per_keyword": crawl.get("max_pages_per_keyword", 5),
            "request_timeout": crawl.get("request_timeout", 45),
            "retries": crawl.get("retries", 3),
            "driver": "http",
            "needs_agent": False,
            # How stale an enriched listing may get before its product page is
            # re-fetched. Was a hardcoded 7.
            "detail_refresh_days": crawl.get("default_detail_refresh_days", 7),
        }
        base.update(self._d.get("sites", {}).get(site_key, {}) or {})
        return base

    def enabled_sites(self) -> list[str]:
        return [k for k in self._d.get("sites", {}) if self.site(k)["enabled"]]


def load_crawl_config(path: str | os.PathLike[str] | None = None) -> CrawlConfig:
    """Read config.yaml fresh. Called per crawl run so edits take effect live."""
    p = Path(path) if path else config_path("config.yaml")
    if not p.exists():
        return CrawlConfig({})
    with p.open("r", encoding="utf-8") as fh:
        return CrawlConfig(yaml.safe_load(fh) or {})
