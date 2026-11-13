"""SERP fetching: navigation, human-like behaviour, and block detection.

Given a task and an already-isolated BrowserContext, navigate to the direct
Google SERP URL, behave a little like a human (randomized post-load wait + a
small scroll), then explicitly check for blocks *before* returning HTML. On a
block we raise `SerpBlockedException` so the orchestrator can burn the proxy
session and requeue with backoff.
"""

from __future__ import annotations

import logging
import random

from playwright.async_api import BrowserContext, Response, TimeoutError as PWTimeoutError

from config import Settings
from models import SearchTask

log = logging.getLogger(__name__)


class SerpBlockedException(Exception):
    """Raised when Google blocks the request (429, /sorry redirect, CAPTCHA)."""

    def __init__(self, reason: str, task_id: str | None = None) -> None:
        self.reason = reason
        self.task_id = task_id
        super().__init__(f"SERP blocked ({reason}) task_id={task_id}")


# DOM markers that indicate a block / CAPTCHA interstitial.
_CAPTCHA_SELECTORS = ("#captcha-form", 'iframe[src*="recaptcha"]')


async def _human_pause(settings: Settings) -> float:
    import asyncio

    delay = random.uniform(settings.post_load_wait_min, settings.post_load_wait_max)
    await asyncio.sleep(delay)
    return delay


async def _detect_block(page, response: Response | None, task_id: str) -> None:
    """Raise SerpBlockedException if the page shows any block signal."""
    # 1) HTTP status (429 Too Many Requests, or other non-2xx on the doc).
    if response is not None and response.status == 429:
        raise SerpBlockedException("http_429", task_id)

    # 2) Redirect to the /sorry interstitial.
    if "/sorry/" in (page.url or ""):
        raise SerpBlockedException("sorry_redirect", task_id)

    # 3) CAPTCHA / recaptcha DOM presence.
    for selector in _CAPTCHA_SELECTORS:
        if await page.locator(selector).count() > 0:
            raise SerpBlockedException("captcha_dom", task_id)


async def fetch_serp(
    context: BrowserContext,
    task: SearchTask,
    settings: Settings,
) -> tuple[str, str]:
    """Fetch one SERP. Returns (html, final_url). Raises SerpBlockedException.

    The caller owns the context lifecycle (it is created per task in browser.py)
    and is responsible for closing it.
    """
    url = task.build_url(settings.google_domain)
    page = await context.new_page()
    try:
        try:
            response = await page.goto(url, wait_until="domcontentloaded")
        except PWTimeoutError as exc:  # treat nav timeout as a soft block signal
            raise SerpBlockedException("nav_timeout", task.task_id) from exc

        # Human-like dwell + a small scroll to trigger lazy content.
        await _human_pause(settings)
        try:
            await page.mouse.wheel(0, random.randint(400, 1200))
            await _human_pause(settings)
        except Exception:  # noqa: BLE001 - scrolling is best-effort
            pass

        await _detect_block(page, response, task.task_id)

        html = await page.content()
        final_url = page.url
        log.info(
            "fetched task=%s status=%s url=%s bytes=%d",
            task.task_id,
            response.status if response else "n/a",
            final_url,
            len(html),
        )
        return html, final_url
    finally:
        await page.close()
