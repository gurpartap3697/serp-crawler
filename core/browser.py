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
def _languages_tuple(geo: GeoProfile) -> tuple[str, str]:
    """Derive stealth's (primary, base) navigator.languages from the locale."""
    primary = geo.locale.replace("_", "-")
    base = primary.split("-", 1)[0]
    return (primary, base)


async def _apply_stealth(context: BrowserContext, geo: GeoProfile) -> None:
    """Best-effort stealth patching of a context, across library versions.

    playwright-stealth 2.x exposes `Stealth().apply_stealth_async(context)`,
    which registers its evasion init-scripts on the context (covering all
    pages). We align its navigator.languages override with the target geo so
    the stealth fingerprint stays consistent with the locale / Accept-Language.
    1.x only exposes `stealth_async(page)`. If neither is importable we continue
    without it — stealth is defence-in-depth, not a hard requirement.
    """
    try:  # 2.x
        from playwright_stealth import Stealth  # type: ignore

        stealth = Stealth(navigator_languages_override=_languages_tuple(geo))
        await stealth.apply_stealth_async(context)
        return
    except ImportError:
        pass  # fall through to the 1.x path
    except Exception as exc:  # noqa: BLE001 - stealth is optional
        log.warning("stealth (2.x) application failed; continuing without it: %s", exc)
        return

    try:  # 1.x: stealth_async(page) applied to existing + future pages
        from playwright_stealth import stealth_async  # type: ignore

        for page in context.pages:
            await stealth_async(page)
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
    proxy_manager: ProxyManager | None,
    session: ProxySession | None,
    gl: str,
) -> BrowserContext:
    """Create an isolated, geo-matched, stealthed context for a task.

    One context per task / proxy IP — never shared across tasks (spec §4A).
    When `session` is None the context is created without a proxy (direct
    connection) — used only by the --no-proxy diagnostic path.
    """
    geo: GeoProfile = geo_profile_for(gl)
    viewport: Viewport = random_viewport()
    user_agent = random_user_agent()
    proxy_config = (
        proxy_manager.build_proxy_config(session)
        if session is not None and proxy_manager is not None
        else None
    )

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
    await _apply_stealth(context, geo)

    log.debug(
        "context ready: gl=%s locale=%s tz=%s ua=%.30s… session=%s",
        gl,
        geo.locale,
        geo.timezone_id,
        user_agent,
        session.session_id if session is not None else "none(direct)",
    )
    return context
