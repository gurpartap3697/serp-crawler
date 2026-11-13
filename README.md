# SERP Crawler

A modular, asynchronous Google SERP crawler built on Playwright with Apify
residential proxies. Fetching, anti-bot evasion, raw-HTML archiving, and parsing
are deliberately separated so that **DOM changes never require re-crawling** —
you re-parse the archived HTML instead.

## Architecture

```
main.py              Async worker pool + retry queue + CLI
config.py            Pydantic settings, UA/viewport pools, gl→geo profiles
models.py            Pydantic schemas (SearchTask, OrganicItem, PAA, SerpResult)
core/
  proxy_manager.py   Apify session formatting, stickiness, burn + cooldown
  browser.py         Isolated context per task, stealth, resource blocking
  fetcher.py         Navigation, human-like waits, block/CAPTCHA detection
parsers/
  google_organic.py  Semantic organic extraction (no obfuscated classes)
  google_paa.py      Optional 'People Also Ask' extraction
storage/
  html_archive.py    Gzipped raw-HTML snapshots for re-parsing
  db.py              Async SQLite (primary) + JSONL mirror
scripts/
  fetch_one.py       Standalone single-keyword test
```

### Pipeline (per task)

```
lease sticky Apify session
  → isolated, geo-matched BrowserContext (locale/timezone/Accept-Language/UA)
  → navigate to https://www.google.com/search?q=…&hl=…&gl=…&num=…
  → human-like dwell + small scroll
  → block detection (HTTP 429 · /sorry/ redirect · CAPTCHA DOM)
  → archive gzipped HTML  (BEFORE parsing)
  → parse organic + PAA → validate → persist (SQLite + JSONL)
```

On a block the task raises `SerpBlockedException`; the orchestrator **burns the
proxy session** (discarding that exit IP) and requeues with exponential backoff,
up to `SERP_MAX_RETRIES` total attempts.

## Design choices

- **Context isolation** — one `BrowserContext` per task, never shared across
  tasks or proxy IPs. Locale, timezone, `Accept-Language`, and User-Agent are
  matched to the target country (`gl`) for a coherent fingerprint.
- **Bandwidth control** — `page.route("**/*")` aborts `image`, `media`, `font`,
  and `stylesheet` requests to minimise residential-proxy bandwidth.
- **Resilient parsing** — no randomized Google CSS classes. The organic parser
  scopes to `div#search`, finds `<h3>` titles, walks up to the ancestor `<a>`
  for the URL, unwraps `/url?q=` redirects, filters Google-internal links, and
  scopes snippets to each result's own block by a structural invariant.
- **Re-parse without re-crawl** — every successful response is archived to
  `data/raw_html/{task_id}.html.gz` before parsing.

## Setup

Requires Python 3.11+.

```bash
pip install -e .
playwright install chromium
cp .env.example .env   # then fill in APIFY_PROXY_PASSWORD
```

Set your Apify proxy password (Apify Console → Proxy) in `.env`:

```
APIFY_PROXY_PASSWORD=your_password
SERP_APIFY_PROXY_GROUP=RESIDENTIAL   # or GOOGLE_SERP if enabled on your account
```

> **Note:** the Apify proxy endpoint is `http://proxy.apify.com:8000`
> (`SERP_APIFY_PROXY_SERVER`). The username is built per task as
> `groups-{group},country-{GL},session-{id}` so all requests in one task share
> a single exit IP.

## Usage

Single keyword (standalone test):

```bash
python -m scripts.fetch_one "best running shoes" --gl us --hl en
python -m scripts.fetch_one "best running shoes" --dump > serp.html
```

Full crawl with the worker pool:

```bash
python main.py "best running shoes" "trail runners" --gl us --concurrency 3
python main.py --file keywords.txt --gl in --hl en --concurrency 5
```

Keyword files are newline-delimited; blank lines and `#` comments are ignored.

### Output

- `data/raw_html/{task_id}.html.gz` — raw HTML snapshots
- `data/serp.db` — SQLite (`serp_results` table, organic/PAA stored as JSON)
- `data/results.jsonl` — one validated `SerpResult` per line

## Configuration

All settings use the `SERP_` env prefix (except `APIFY_PROXY_PASSWORD`). See
[.env.example](.env.example) for the full list — concurrency, retries, backoff,
navigation timeout, post-load wait window, search defaults, and storage paths.

## Status & caveats

- The parsers are validated against **synthetic** SERP HTML. Spot-check
  `google_organic` / `google_paa` against a real SERP before relying on them;
  the PAA heuristic in particular will likely need tuning.
- Stealth is best-effort defence-in-depth (supports playwright-stealth 1.x/2.x).

## Legal

Scraping Google may violate its Terms of Service. Use responsibly, respect
rate limits and local law, and only for purposes you are authorised to pursue.
