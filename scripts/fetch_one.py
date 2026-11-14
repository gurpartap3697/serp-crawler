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
from core.fetcher import SerpBlockedException, fetch_serp, warm_up_session
from core.persistent_browser import open_persistent_context
from core.proxy_manager import ProxyManager
from models import SearchTask
from parsers.google_organic import extract_organic
from parsers.google_paa import extract_paa


def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Fetch a single Google SERP.")
    p.add_argument("keyword", help="search keyword")
    p.add_argument("--gl", default=settings.default_gl, help="country code (default: %(default)s)")
    p.add_argument("--hl", default=settings.default_hl, help="language code (default: %(default)s)")
    p.add_argument("--num", type=int, default=settings.default_num, help="results per page")
    p.add_argument("--dump", action="store_true", help="print raw HTML to stdout")
    p.add_argument(
        "--no-proxy",
        action="store_true",
        help="connect directly (no Apify proxy) — diagnostic only, to verify the "
        "fetch+parse pipeline independent of proxy credentials",
    )
    p.add_argument(
        "--persistent",
        action="store_true",
        help="no-proxy trusted-session mode: real Chrome + persistent profile "
        "(cookies/consent persist), one reused context. Mimics an interactive "
        "browser to avoid /sorry for low-volume crawling. Implies --no-proxy.",
    )
    return p.parse_args(argv)


async def run(args: argparse.Namespace) -> int:
    task = SearchTask(keyword=args.keyword, gl=args.gl, hl=args.hl, num=args.num)
    proxy_manager = ProxyManager(settings)
    no_proxy = args.no_proxy or args.persistent

    if args.persistent:
        log.warning(
            "--persistent: trusted-session mode (real Chrome + persistent profile, "
            "no proxy). Low-volume use only."
        )
    elif args.no_proxy:
        log.warning("--no-proxy: connecting DIRECTLY (no Apify). Diagnostic use only.")
    elif not settings.apify_proxy_password:
        log.warning(
            "APIFY_PROXY_PASSWORD is empty — set it in .env or the proxy will reject auth."
        )

    async with async_playwright() as pw:
        # Persistent mode owns its own browser (launch_persistent_context); the
        # proxy/no-proxy modes launch a plain browser and build a context per attempt.
        browser = None if args.persistent else await pw.chromium.launch(headless=settings.headless)
        shared_context = (
            await open_persistent_context(pw, settings, task.gl) if args.persistent else None
        )
        if shared_context is not None:
            await warm_up_session(shared_context, settings)  # prime cookies like a human
        try:
            for attempt in range(1, settings.max_retries + 1):
                session = None if no_proxy else proxy_manager.lease(task.gl)
                log.info(
                    "attempt %d/%d  task=%s  session=%s  url=%s",
                    attempt,
                    settings.max_retries,
                    task.task_id,
                    "persistent" if args.persistent else (session.session_id if session else "direct"),
                    task.build_url(settings.google_domain),
                )
                if args.persistent:
                    context = shared_context  # reuse the one trusted session
                else:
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
                    if session is not None:
                        proxy_manager.burn(session)  # discard this IP
                    backoff = settings.backoff_base_seconds * (2 ** (attempt - 1))
                    log.warning("blocked (%s); backoff %.1fs", exc.reason, backoff)
                    if attempt < settings.max_retries:
                        await asyncio.sleep(backoff)
                    continue
                finally:
                    if not args.persistent:
                        await context.close()  # fresh context per attempt

                if args.dump:
                    sys.stdout.write(html)
                    return 0

                organic = extract_organic(html)
                paa = extract_paa(html)
                print("-" * 60)
                print(f"OK      task_id : {task.task_id}")
                print(f"final_url       : {final_url}")
                print(f"html bytes      : {len(html):,}")
                print(f"organic results : {len(organic)}")
                print(f"PAA questions   : {len(paa)}")
                for item in organic[:5]:
                    print(f"  #{item.position} {item.title}")
                    print(f"      {item.url}")
                print("-" * 60)
                if not organic:
                    log.warning(
                        "0 organic results parsed — likely a consent page, CAPTCHA, or "
                        "selector drift. Inspect the HTML with --dump."
                    )
                return 0

            log.error("exhausted %d attempts; task still blocked", settings.max_retries)
            return 2
        finally:
            if shared_context is not None:
                await shared_context.close()
            if browser is not None:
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
