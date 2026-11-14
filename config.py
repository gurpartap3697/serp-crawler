"""Central configuration: Pydantic settings + User-Agent / viewport / locale pools.

Settings are read from the environment (and a local `.env`) with the `SERP_`
prefix. The pools and the country->locale/timezone map support the context
isolation requirements in the spec (matching locale, timezone_id and
Accept-Language to the target search country).
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration, populated from env / `.env`."""

    model_config = SettingsConfigDict(
        env_prefix="SERP_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Apify proxy --------------------------------------------------------
    # Password from the Apify Console (Proxy section). Read from the raw
    # APIFY_PROXY_PASSWORD env var (no SERP_ prefix), per Apify convention.
    apify_proxy_password: str = Field(default="", validation_alias="APIFY_PROXY_PASSWORD")
    # Apify proxy endpoint. The real endpoint is proxy.apify.com:8000; the
    # website host (apify.com) does not serve proxy traffic.
    apify_proxy_server: str = "http://proxy.apify.com:8000"
    # Proxy group: GOOGLE_SERP (if enabled on the account) or RESIDENTIAL.
    apify_proxy_group: str = "RESIDENTIAL"
    # Seconds a burned session id stays quarantined before it may be reissued.
    proxy_cooldown_seconds: float = 900.0

    # --- Concurrency & retries ---------------------------------------------
    max_concurrency: int = 3
    max_retries: int = 3
    backoff_base_seconds: float = 5.0

    # --- Timeouts & navigation ---------------------------------------------
    nav_timeout_ms: int = 30_000
    post_load_wait_min: float = 2.0
    post_load_wait_max: float = 4.5

    # --- Search defaults ----------------------------------------------------
    google_domain: str = "https://www.google.com"
    default_gl: str = "us"
    default_hl: str = "en"
    default_num: int = 10
    headless: bool = True

    # --- Persistent (no-proxy) browser mode ---------------------------------
    # Replicates a trusted real-browser session: a persistent profile keeps
    # cookies/consent across runs, and a real Chrome channel gives an authentic
    # fingerprint. Used by the --persistent path, not the proxy pipeline.
    user_data_dir: Path = Path("data/browser_profile")
    # "chrome" uses the installed Google Chrome; "" falls back to bundled Chromium.
    browser_channel: str = "chrome"

    # --- Storage ------------------------------------------------------------
    data_dir: Path = Path("data")
    db_path: Path = Path("data/serp.db")

    @property
    def raw_html_dir(self) -> Path:
        """Directory for gzipped raw HTML snapshots."""
        return self.data_dir / "raw_html"

    def ensure_dirs(self) -> None:
        """Create data directories if they do not yet exist."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.raw_html_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Fingerprint pools
# ---------------------------------------------------------------------------

# Recent, common desktop User-Agent strings. Keep these reasonably current;
# an obviously stale UA is itself a weak anti-bot signal.
USER_AGENTS: list[str] = [
    # Chrome / Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    # Chrome / macOS
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    # Edge / Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36 Edg/128.0.0.0",
    # Firefox / Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:130.0) "
    "Gecko/20100101 Firefox/130.0",
    # Firefox / macOS
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:130.0) "
    "Gecko/20100101 Firefox/130.0",
]


@dataclass(frozen=True)
class Viewport:
    width: int
    height: int


# Common desktop viewport sizes.
VIEWPORTS: list[Viewport] = [
    Viewport(1920, 1080),
    Viewport(1536, 864),
    Viewport(1440, 900),
    Viewport(1366, 768),
    Viewport(1280, 720),
]


@dataclass(frozen=True)
class GeoProfile:
    """Locale/timezone/Accept-Language bundle for a target search country."""

    locale: str
    timezone_id: str
    accept_language: str


# Map Google `gl` (country) codes to a coherent browser geo profile so the
# BrowserContext fingerprint matches the search region. Falls back to the US
# profile for unknown codes (see geo_profile_for).
GEO_PROFILES: dict[str, GeoProfile] = {
    "us": GeoProfile("en-US", "America/New_York", "en-US,en;q=0.9"),
    "gb": GeoProfile("en-GB", "Europe/London", "en-GB,en;q=0.9"),
    "ca": GeoProfile("en-CA", "America/Toronto", "en-CA,en;q=0.9"),
    "au": GeoProfile("en-AU", "Australia/Sydney", "en-AU,en;q=0.9"),
    "in": GeoProfile("en-IN", "Asia/Kolkata", "en-IN,en;q=0.9"),
    "de": GeoProfile("de-DE", "Europe/Berlin", "de-DE,de;q=0.9,en;q=0.8"),
    "fr": GeoProfile("fr-FR", "Europe/Paris", "fr-FR,fr;q=0.9,en;q=0.8"),
    "es": GeoProfile("es-ES", "Europe/Madrid", "es-ES,es;q=0.9,en;q=0.8"),
    "it": GeoProfile("it-IT", "Europe/Rome", "it-IT,it;q=0.9,en;q=0.8"),
    "br": GeoProfile("pt-BR", "America/Sao_Paulo", "pt-BR,pt;q=0.9,en;q=0.8"),
    "jp": GeoProfile("ja-JP", "Asia/Tokyo", "ja-JP,ja;q=0.9,en;q=0.8"),
    "nl": GeoProfile("nl-NL", "Europe/Amsterdam", "nl-NL,nl;q=0.9,en;q=0.8"),
}

_DEFAULT_GEO = GEO_PROFILES["us"]

# Resource types aborted via request interception to save proxy bandwidth.
BLOCKED_RESOURCE_TYPES: frozenset[str] = frozenset(
    {"image", "media", "font", "stylesheet"}
)


def geo_profile_for(gl: str) -> GeoProfile:
    """Return the geo profile for a `gl` country code, defaulting to US."""
    return GEO_PROFILES.get(gl.lower(), _DEFAULT_GEO)


def random_user_agent() -> str:
    return random.choice(USER_AGENTS)


def random_viewport() -> Viewport:
    return random.choice(VIEWPORTS)


# Singleton settings instance for convenient import.
settings = Settings()
