"""Entry point: async worker pool orchestrating the SERP crawl.

Pipeline per task:
    lease proxy session -> isolated context -> fetch -> archive raw HTML
    -> parse organic + PAA -> validate -> persist (SQLite + JSONL).

Resilience:
    On SerpBlockedException the proxy session is burned and the task is
    requeued with exponential backoff, up to `settings.max_retries` total
    attempts. One shared Chromium process; one BrowserContext per task.

Usage:
    python main.py "best running shoes" "trail runners" --gl us --hl en
    python main.py --file keywords.txt --gl in --concurrency 5
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path

from playwright.async_api import Browser, BrowserContext, async_playwright

from config import Settings, settings as default_settings
from core.browser import new_task_context
from core.fetcher import SerpBlockedException, fetch_serp, warm_up_session
from core.persistent_browser import open_persistent_context
from core.proxy_manager import ProxyManager
from models import SearchTask, SerpResult, TaskStatus
from parsers.google_organic import extract_organic
from parsers.google_paa import extract_paa
from storage.db import Database, append_jsonl
from storage.html_archive import save_html

log = logging.getLogger("serp")


@dataclass
class Stats:
    ok: int = 0
    failed: int = 0
    errors: int = 0
    retries: int = 0
    organic: int = 0

    def summary(self) -> str:
        return (
            f"ok={self.ok} failed={self.failed} errors={self.errors} "
            f"retries={self.retries} organic_total={self.organic}"
        )


@dataclass
class Deps:
    settings: Settings
    browser: Browser | None
    proxy_manager: ProxyManager
    db: Database
    jsonl_path: Path
    # When set (persistent/no-proxy mode), tasks reuse this one warmed context
    # instead of leasing a proxy session and building a fresh context each time.
    shared_context: BrowserContext | None = None
    stats: Stats = field(default_factory=Stats)


# ---------------------------------------------------------------------------
# Per-task pipeline
# ---------------------------------------------------------------------------
async def process_task(task: SearchTask, deps: Deps) -> SerpResult:
    """Fetch, archive, parse and persist a single task. Raises on block."""
    s = deps.settings
    if deps.shared_context is not None:
        # Persistent/no-proxy mode: reuse the one warmed trusted session.
        context = deps.shared_context
        session = None
        close_after = False
    else:
        session = deps.proxy_manager.lease(task.gl)
        context = await new_task_context(
            deps.browser,
            settings=s,
            proxy_manager=deps.proxy_manager,
            session=session,
            gl=task.gl,
        )
        close_after = True
    try:
        html, final_url = await fetch_serp(context, task, s)
    except SerpBlockedException:
        if session is not None:
            deps.proxy_manager.burn(session)  # discard this exit IP
        raise
    finally:
        if close_after:
            await context.close()

    # Archive the raw HTML BEFORE parsing so DOM changes never cost a re-crawl.
    archive = await save_html(s.raw_html_dir, task.task_id, html)

    organic = extract_organic(html)
    paa = extract_paa(html)
    result = SerpResult(
        task_id=task.task_id,
        keyword=task.keyword,
        gl=task.gl,
        hl=task.hl,
        final_url=final_url,
        organic=organic,
        people_also_ask=paa,
        html_archive_path=str(archive),
    )
    await deps.db.save_result(result)
    await append_jsonl(deps.jsonl_path, result)
    return result


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------
async def worker(wid: int, queue: "asyncio.Queue[SearchTask]", deps: Deps) -> None:
    s = deps.settings
    while True:
        task = await queue.get()
        try:
            task.status = TaskStatus.IN_PROGRESS
            result = await process_task(task, deps)
            task.status = TaskStatus.DONE
            deps.stats.ok += 1
            deps.stats.organic += result.organic_count
            log.info(
                "[w%d] DONE   kw=%r gl=%s organic=%d",
                wid,
                task.keyword,
                task.gl,
                result.organic_count,
            )
        except SerpBlockedException as exc:
            task.attempts += 1
            if task.attempts < s.max_retries:
                backoff = s.backoff_base_seconds * (2 ** (task.attempts - 1))
                deps.stats.retries += 1
                log.warning(
                    "[w%d] BLOCK  kw=%r (%s) attempt=%d/%d -> requeue in %.1fs",
                    wid,
                    task.keyword,
                    exc.reason,
                    task.attempts,
                    s.max_retries,
                    backoff,
                )
                await asyncio.sleep(backoff)
                await queue.put(task)
            else:
                task.status = TaskStatus.FAILED
                deps.stats.failed += 1
                log.error(
                    "[w%d] FAILED kw=%r (%s) after %d attempts",
                    wid,
                    task.keyword,
                    exc.reason,
                    task.attempts,
                )
        except Exception as exc:  # noqa: BLE001 - keep the worker alive
            task.status = TaskStatus.FAILED
            deps.stats.errors += 1
            log.exception("[w%d] ERROR  kw=%r: %s", wid, task.keyword, exc)
        finally:
            queue.task_done()


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------
async def run_crawl(
    tasks: list[SearchTask],
    settings: Settings,
    jsonl_path: Path,
    persistent: bool = False,
) -> Stats:
    settings.ensure_dirs()
    if persistent:
        log.warning(
            "persistent mode: one warmed real-Chrome session, no proxy, concurrency=1. "
            "Low-volume use only."
        )
    elif not settings.apify_proxy_password:
        log.warning("APIFY_PROXY_PASSWORD is empty — proxy auth will likely fail.")

    proxy_manager = ProxyManager(settings)
    queue: "asyncio.Queue[SearchTask]" = asyncio.Queue()
    for t in tasks:
        queue.put_nowait(t)

    async with async_playwright() as pw:
        # Persistent mode owns its own browser via launch_persistent_context and
        # runs a single warmed session; the proxy pipeline launches a plain
        # browser and builds an isolated context per task.
        browser: Browser | None = None
        shared_context: BrowserContext | None = None
        if persistent:
            shared_context = await open_persistent_context(pw, settings, tasks[0].gl)
            await warm_up_session(shared_context, settings)
        else:
            browser = await pw.chromium.launch(headless=settings.headless)

        db = await Database(settings.db_path).connect()
        deps = Deps(
            settings=settings,
            browser=browser,
            proxy_manager=proxy_manager,
            db=db,
            jsonl_path=jsonl_path,
            shared_context=shared_context,
        )
        # One trusted session must stay serial; the proxy pipeline can fan out.
        n_workers = 1 if persistent else max(1, min(settings.max_concurrency, len(tasks)))
        log.info("starting %d worker(s) for %d task(s)", n_workers, len(tasks))
        workers = [asyncio.create_task(worker(i + 1, queue, deps)) for i in range(n_workers)]
        try:
            await queue.join()
        finally:
            for w in workers:
                w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            await db.close()
            if shared_context is not None:
                await shared_context.close()
            if browser is not None:
                await browser.close()

        log.info("crawl complete: %s", deps.stats.summary())
        return deps.stats


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _load_keywords(args: argparse.Namespace) -> list[str]:
    keywords: list[str] = list(args.keywords)
    if args.file:
        lines = Path(args.file).read_text(encoding="utf-8").splitlines()
        keywords.extend(ln.strip() for ln in lines if ln.strip() and not ln.startswith("#"))
    # de-dup while preserving order
    seen: set[str] = set()
    out: list[str] = []
    for kw in keywords:
        if kw not in seen:
            seen.add(kw)
            out.append(kw)
    return out


def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="serp-crawler", description="Async Google SERP crawler.")
    p.add_argument("keywords", nargs="*", help="one or more search keywords")
    p.add_argument("--file", help="path to a newline-delimited keywords file (# comments ok)")
    p.add_argument("--gl", default=default_settings.default_gl, help="country code")
    p.add_argument("--hl", default=default_settings.default_hl, help="language code")
    p.add_argument("--num", type=int, default=default_settings.default_num, help="results per page")
    p.add_argument("--concurrency", type=int, help="override worker count")
    p.add_argument("--jsonl", help="JSONL output path (default: <data_dir>/results.jsonl)")
    p.add_argument(
        "--persistent",
        action="store_true",
        help="no-proxy trusted-session mode: one warmed real-Chrome session "
        "(persistent profile, concurrency forced to 1). Mimics an interactive "
        "browser to avoid /sorry for low-volume crawling.",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return p.parse_args(argv)


def cli(argv: list[str] | None = None) -> int:
    args = _parse_args(argv if argv is not None else sys.argv[1:])
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    keywords = _load_keywords(args)
    if not keywords:
        log.error("no keywords provided (pass positionally or via --file)")
        return 1

    # Clone settings with any CLI overrides.
    settings = default_settings.model_copy()
    if args.concurrency is not None:
        settings.max_concurrency = args.concurrency

    tasks = [
        SearchTask(keyword=kw, gl=args.gl, hl=args.hl, num=args.num) for kw in keywords
    ]
    jsonl_path = Path(args.jsonl) if args.jsonl else settings.data_dir / "results.jsonl"

    stats = asyncio.run(run_crawl(tasks, settings, jsonl_path, persistent=args.persistent))
    # Non-zero exit if nothing succeeded.
    return 0 if stats.ok > 0 else 2


if __name__ == "__main__":
    raise SystemExit(cli())
