"""Persistent, trusted-session browser context — the no-proxy crawl path.

This replicates what makes a real interactive browser (like the Claude in-app
browser) sail past Google's `/sorry` interstitial where the headless crawler
gets blocked:

    - a **real Chrome** channel (authentic fingerprint), not bundled Chromium
    - a **persistent user-data dir** so cookies / consent persist across runs,
      building session trust the way a returning human's browser has it
    - headed by default, with the automation flag disabled so
      `navigator.webdriver` is false
    - **one reused context** across queries (a sticky trusted session), rather
      than a fresh context per task

This deliberately differs from `core/browser.py`: there, per-task context
isolation matters because each task rides a different proxy IP. Here there is
no proxy, so a single durable trusted session is exactly what we want.

Low-volume, human-paced use only — Google will still throttle a persistent
session that hammers it. For scale, use the Apify proxy pipeline instead.
"""

from __future__ import annotations

import logging
from pathlib import Path

from playwright.async_api import BrowserContext, Playwright

from config import GeoProfile, Settings, geo_profile_for
from core.browser import _apply_stealth  # reuse the version-tolerant applier

log = logging.getLogger(__name__)

# Removes the "Chrome is being controlled by automated test software" signal
# and the navigator.webdriver flag.
_STEALTH_ARGS = ["--disable-blink-features=AutomationControlled"]


async def open_persistent_context(
    pw: Playwright,
    settings: Settings,
    gl: str,
) -> BrowserContext:
    """Open (or reopen) the persistent trusted-session context for `gl`.

    Uses `launch_persistent_context`, so the returned object IS the context and
    owns its own browser process; close it with `await context.close()`. The
    user-data dir persists between runs — delete it to start fresh.
    """
    geo: GeoProfile = geo_profile_for(gl)
    user_data_dir = Path(settings.user_data_dir)
    user_data_dir.mkdir(parents=True, exist_ok=True)

    channel = settings.browser_channel or None
    launch_kwargs = dict(
        user_data_dir=str(user_data_dir),
        headless=settings.headless,
        args=_STEALTH_ARGS,
        locale=geo.locale,
        timezone_id=geo.timezone_id,
        extra_http_headers={"Accept-Language": geo.accept_language},
        # No UA / viewport override: let real Chrome present its authentic
        # fingerprint, which is the whole point of this mode.
    )

    try:
        context = await pw.chromium.launch_persistent_context(channel=channel, **launch_kwargs)
    except Exception as exc:  # noqa: BLE001 - channel may be missing; fall back
        if channel is not None:
            log.warning(
                "channel=%r unavailable (%s); falling back to bundled Chromium",
                channel,
                exc,
            )
            context = await pw.chromium.launch_persistent_context(channel=None, **launch_kwargs)
        else:
            raise

    context.set_default_navigation_timeout(settings.nav_timeout_ms)
    context.set_default_timeout(settings.nav_timeout_ms)
    await _apply_stealth(context, geo)

    log.info(
        "persistent context ready: profile=%s channel=%s gl=%s headless=%s",
        user_data_dir,
        channel or "chromium(bundled)",
        gl,
        settings.headless,
    )
    return context
