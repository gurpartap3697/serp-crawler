"""Standalone single-keyword fetch test (Step 2 smoke test).

Exercises the full fetch path end-to-end for ONE keyword:
    proxy session -> isolated context -> navigate -> block detection -> HTML.

On a block it demonstrates the burn-and-retry behaviour: the session is burned
and a fresh one is leased before retrying, up to settings.max_retries.

Usage (from the project root, with .env configured and Playwright installed):
    python -m scripts.fetch_one "best running shoes" --gl us --hl en
    # Dump the fetched HTML to stdout instead of a summary:
    python -m scripts.fetch_one "best running shoes" --dump
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from playwright.async_api import async_playwright

from config import settings
from core.browser import new_task_context
from core.fetcher import SerpBlockedException, fetch_serp
from core.proxy_manager import ProxyManager
from models import SearchTask


def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Fetch a single Google SERP.")
    p.add_argument("keyword", help="search keyword")
    p.add_argument("--gl", default=settings.default_gl, help="country code (default: %(default)s)")
    p.add_argument("--hl", default=settings.default_hl, help="language code (default: %(default)s)")
    p.add_argument("--num", type=int, default=settings.default_num, help="results per page")
    p.add_argument("--dump", action="store_true", help="print raw HTML to stdout")
    return p.parse_args(argv)


async def run(args: argparse.Namespace) -> int:
    task = SearchTask(keyword=args.keyword, gl=args.gl, hl=args.hl, num=args.num)
    proxy_manager = ProxyManager(settings)

    if not settings.apify_proxy_password:
        log.warning(
            "APIFY_PROXY_PASSWORD is empty — set it in .env or the proxy will reject auth."
        )

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=settings.headless)
        try:
            for attempt in range(1, settings.max_retries + 1):
                session = proxy_manager.lease(task.gl)
                log.info(
                    "attempt %d/%d  task=%s  session=%s  url=%s",
                    attempt,
                    settings.max_retries,
                    task.task_id,
                    session.session_id,
                    task.build_url(settings.google_domain),
                )
                context = await new_task_context(
                    browser,
                    settings=settings,
                    proxy_manager=proxy_manager,
                    session=session,
                    gl=task.gl,
                )
                try:
                    html, final_url = await fetch_serp(context, task, settings)
                except SerpBlockedException as exc:
                    proxy_manager.burn(session)  # discard this IP
                    backoff = settings.backoff_base_seconds * (2 ** (attempt - 1))
                    log.warning("blocked (%s); burned session, backoff %.1fs", exc.reason, backoff)
                    if attempt < settings.max_retries:
                        await asyncio.sleep(backoff)
                    continue
                finally:
                    await context.close()

                if args.dump:
                    sys.stdout.write(html)
                else:
                    print("-" * 60)
                    print(f"OK      task_id : {task.task_id}")
                    print(f"final_url       : {final_url}")
                    print(f"html bytes      : {len(html):,}")
                    print(f"<title> present : {'<title' in html.lower()}")
                    print("-" * 60)
                return 0

            log.error("exhausted %d attempts; task still blocked", settings.max_retries)
            return 2
        finally:
            await browser.close()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    return asyncio.run(run(_parse_args(argv if argv is not None else sys.argv[1:])))


log = logging.getLogger("fetch_one")

if __name__ == "__main__":
    raise SystemExit(main())
