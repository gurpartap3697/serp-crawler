"""Isolated BrowserContext creation, stealth, and request interception.

Each search task gets its own BrowserContext bound to a single Apify proxy
session (one exit IP). The context's locale, timezone, Accept-Language and UA
are matched to the target search country so the fingerprint is coherent.
Non-essential resource types (image/media/font/stylesheet) are aborted via
request interception to minimise residential-proxy bandwidth.
"""

from __future__ import annotations

import logging

from playwright.async_api import Browser, BrowserContext, Route

from config import (
    BLOCKED_RESOURCE_TYPES,
    GeoProfile,
    Settings,
    Viewport,
    geo_profile_for,
    random_user_agent,
    random_viewport,
)
from core.proxy_manager import ProxyManager, ProxySession

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Stealth application (tolerant of playwright-stealth API differences).
# ---------------------------------------------------------------------------
async def _apply_stealth(context: BrowserContext) -> None:
    """Best-effort stealth patching of a context, across library versions.

    playwright-stealth 2.x exposes a `Stealth` class; 1.x exposes
    `stealth_async(page)`. If neither is importable we continue without it
    (stealth is defence-in-depth, not a hard requirement).
    """
    try:  # 2.x: Stealth().apply_stealth_to_context(context)
        from playwright_stealth import Stealth  # type: ignore

        applier = getattr(Stealth(), "apply_stealth_to_context", None)
        if applier is not None:
            await applier(context)
            return
    except Exception:  # noqa: BLE001 - fall through to 1.x path
        pass

    try:  # 1.x: stealth_async(page) applied per page
        from playwright_stealth import stealth_async  # type: ignore

        for page in context.pages:
            await stealth_async(page)
        context.on(
            "page",
            lambda page: context._loop.create_task(stealth_async(page))  # type: ignore[attr-defined]
            if hasattr(context, "_loop")
            else None,
        )
        return
    except Exception:  # noqa: BLE001
        log.warning("playwright-stealth not available; continuing without it")


async def _install_resource_blocking(context: BrowserContext) -> None:
    """Abort non-essential resource requests to save proxy bandwidth."""

    async def _route(route: Route) -> None:
        if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
            await route.abort()
        else:
            await route.continue_()

    await context.route("**/*", _route)


async def new_task_context(
    browser: Browser,
    *,
    settings: Settings,
    proxy_manager: ProxyManager,
    session: ProxySession,
    gl: str,
) -> BrowserContext:
    """Create an isolated, geo-matched, proxied, stealthed context for a task.

    One context per task / proxy IP — never shared across tasks (spec §4A).
    """
    geo: GeoProfile = geo_profile_for(gl)
    viewport: Viewport = random_viewport()
    user_agent = random_user_agent()
    proxy_config = proxy_manager.build_proxy_config(session)

    context = await browser.new_context(
        proxy=proxy_config,
        locale=geo.locale,
        timezone_id=geo.timezone_id,
        user_agent=user_agent,
        viewport={"width": viewport.width, "height": viewport.height},
        extra_http_headers={"Accept-Language": geo.accept_language},
    )
    context.set_default_navigation_timeout(settings.nav_timeout_ms)
    context.set_default_timeout(settings.nav_timeout_ms)

    await _install_resource_blocking(context)
    await _apply_stealth(context)

    log.debug(
        "context ready: gl=%s locale=%s tz=%s ua=%.30s… session=%s",
        gl,
        geo.locale,
        geo.timezone_id,
        user_agent,
        session.session_id,
    )
    return context
