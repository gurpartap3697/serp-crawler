"""Resilient organic-result extraction from Google SERP HTML.

Deliberately avoids Google's obfuscated, randomized CSS classes (e.g. .MjjYud,
.yuRUbf), which change frequently. Instead it relies on structural/semantic
anchors that have been stable for years:

    - the main results container `div#search`
    - each result's title lives in an `<h3>` inside the result's link `<a>`
    - the destination URL is that ancestor `<a>`'s `href`, or — when Google
      serves an *encrypted* redirect (`/goto?url=…`, `/url?...&url=<blob>`)
      whose target is not a plain URL — the visible `<cite>` breadcrumb
    - the snippet is the descriptive text in the surrounding result block

As of 2025 Google often wraps result links in an encrypted `/goto?url=CAES…`
redirect and mirrors the same opaque blob in the `ping` attribute, so the real
destination is not directly present in the markup. In that case we recover the
URL from the `<cite>` element (reduced to its origin, since the breadcrumb path
uses `›` separators and is not a faithful path) and keep the full breadcrumb as
`displayed_url`. When Google instead serves a clean `/url?q=` wrapper or a
direct href, the full destination URL is used as-is.

Google-internal links (search refinements, cached copies, image/maps tabs,
account links) are filtered out so only genuine organic destinations remain.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import parse_qs, urlparse

from selectolax.lexbor import LexborHTMLParser as HTMLParser, LexborNode as Node

from models import OrganicItem

log = logging.getLogger(__name__)

# Substrings marking a link as Google-internal rather than an organic result.
_INTERNAL_MARKERS = (
    "google.com",
    "googleusercontent.com",
    "webcache.googleusercontent",
    "/search?",
    "/preferences",
    "/advanced_search",
    "accounts.google",
    "support.google",
    "policies.google",
    "maps.google",
    "translate.google",
)

# A bare domain like "runrepeat.com" or "www.example.co.uk".
_DOMAIN_RE = re.compile(r"^[a-z0-9.-]+\.[a-z]{2,}$", re.IGNORECASE)
# Metadata breadcrumbs that are not a URL (forum/review result cites).
_NON_URL_CITE_RE = re.compile(r"comments|ago|votes|answers|reviews?\b", re.IGNORECASE)


def _is_internal(url: str) -> bool:
    lowered = url.lower()
    return any(marker in lowered for marker in _INTERNAL_MARKERS)


def _resolve_href(href: str | None) -> str | None:
    """Return a clean external URL from an href, or None if not recoverable.

    Handles the classic `/url?q=<target>` / `/url?url=<target>` redirect wrapper
    by extracting the target. Returns None for encrypted redirects (`/goto?…`,
    or `/url?...&url=<opaque-blob>`) whose target is not a plain http(s) URL, and
    for internal links — callers fall back to the `<cite>` in that case.
    """
    if not href:
        return None
    href = href.strip()
    if href.startswith("#") or href.startswith("javascript:"):
        return None

    # Unwrap /url?q=... or /url?url=... redirect links.
    if href.startswith("/url?") or href.startswith("/url%3F"):
        qs = parse_qs(urlparse(href).query)
        target = (qs.get("q") or qs.get("url") or [None])[0]
        href = target or ""

    if not href.startswith("http://") and not href.startswith("https://"):
        return None  # encrypted blob / relative / unsupported scheme
    if _is_internal(href):
        return None
    return href


def _derive_url_from_cite(cite_text: str | None) -> str | None:
    """Recover an origin URL (scheme://host) from a `<cite>` breadcrumb.

    e.g. "https://runrepeat.com › guides › best-running-shoes" -> the origin
    "https://runrepeat.com". The breadcrumb path (after the first `›`) is not a
    faithful URL path, so we only trust the host.
    """
    if not cite_text:
        return None
    seg = cite_text.split("›")[0].split("·")[0].strip()
    seg = re.sub(r"\s+", "", seg)
    if not seg:
        return None
    if not seg.lower().startswith(("http://", "https://")):
        if not _DOMAIN_RE.match(seg):
            return None
        seg = "https://" + seg
    try:
        parsed = urlparse(seg)
    except ValueError:
        return None
    if not parsed.netloc or _is_internal(seg):
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def _ancestor_anchor(node: Node) -> Node | None:
    """Walk up from a node to the nearest ancestor `<a>` element."""
    current = node.parent
    while current is not None:
        if current.tag == "a":
            return current
        current = current.parent
    return None


def _block_with_cite(anchor: Node, max_hops: int = 8) -> Node | None:
    """Climb from the anchor to the nearest ancestor that contains a `<cite>`."""
    node: Node | None = anchor
    for _ in range(max_hops):
        if node is None:
            break
        if node.css_first("cite") is not None:
            return node
        node = node.parent
    return None


def _result_block(anchor: Node, max_hops: int = 10) -> Node:
    """Scope the snippet to the anchor's own result block.

    Climbs from the title anchor as long as the parent still contains exactly
    one `<h3>` (i.e. still a single result), and stops before a parent that
    merges sibling results. This yields the largest block that holds just this
    result — its title, URL and snippet — without a brittle fixed hop count.
    (Node identity is unreliable across selectolax wrappers, so we compare by
    structure, not by `is`.)
    """
    node = anchor
    best = anchor
    for _ in range(max_hops):
        parent = node.parent
        if parent is None:
            break
        if len(parent.css("h3")) > 1:
            break  # parent groups multiple results; keep the tighter block
        best = parent
        node = parent
    return best


def _pick_cite(block: Node | None) -> str | None:
    """Pick the URL-like `<cite>` text from a result block, if any."""
    if block is None:
        return None
    cites = block.css("cite")
    for c in cites:
        txt = c.text(separator=" ", strip=True)
        head = txt.split("›")[0]
        if re.search(r"\.[a-z]{2,}", txt, re.IGNORECASE) and not _NON_URL_CITE_RE.search(head):
            return txt
    return cites[0].text(separator=" ", strip=True) if cites else None


def _extract_snippet(
    block: Node, title: str, url: str, cite_text: str | None, netloc: str | None
) -> str | None:
    """Best-effort snippet: block text minus the title, URL and cite breadcrumb.

    The cite breadcrumb is stripped segment-by-segment (its `›`/`·`-separated
    slugs) rather than as one exact string, since the block's whitespace does
    not always match the cite node's.
    """
    text = block.text(separator=" ", strip=True)
    if not text:
        return None

    tokens: list[str] = [title, url, cite_text, netloc, "https://", "http://", "www."]
    if cite_text:
        tokens.extend(seg.strip() for seg in re.split(r"[›·]", cite_text))
    for token in tokens:
        if token:
            text = text.replace(token, " ")
    text = text.replace("›", " ").replace("·", " ")
    text = " ".join(text.split())
    return text or None


def extract_organic(html: str) -> list[OrganicItem]:
    """Parse organic listings from SERP HTML into validated OrganicItem rows."""
    tree = HTMLParser(html)

    # Scope to the main results column when present; fall back to whole doc so
    # layout shifts don't zero out the parse.
    root = tree.css_first("div#search") or tree.body or tree.root
    if root is None:
        return []

    items: list[OrganicItem] = []
    seen: set[str] = set()
    position = 0

    for h3 in root.css("h3"):
        title = h3.text(strip=True)
        if not title:
            continue

        anchor = _ancestor_anchor(h3)
        if anchor is None:
            continue

        # Prefer the block that holds the <cite>; fall back to the structural
        # single-result block for snippet scoping.
        cite_block = _block_with_cite(anchor)
        block = cite_block or _result_block(anchor)
        cite_text = _pick_cite(cite_block)

        # Clean href wins; otherwise recover the origin from the <cite>.
        url = _resolve_href(anchor.attributes.get("href")) or _derive_url_from_cite(cite_text)
        if url is None or url in seen or _is_internal(url):
            continue

        netloc = urlparse(url).netloc or None
        displayed = cite_text or netloc
        snippet = _extract_snippet(block, title, url, cite_text, netloc)


        try:
            position += 1
            items.append(
                OrganicItem(
                    position=position,
                    title=title,
                    url=url,
                    displayed_url=displayed,
                    snippet=snippet,
                )
            )
            seen.add(url)
        except Exception as exc:  # noqa: BLE001 - skip rows that fail validation
            position -= 1
            log.debug("skipped organic row (%s): %s", exc, url)

    log.info("extracted %d organic results", len(items))
    return items
