"""Resilient organic-result extraction from Google SERP HTML.

Deliberately avoids Google's obfuscated, randomized CSS classes (e.g. .MjjYud,
.yuRUbf), which change frequently. Instead it relies on structural/semantic
anchors that have been stable for years:

    - the main results container `div#search`
    - each result's title lives in an `<h3>` inside the result's link `<a>`
    - the destination URL is that ancestor `<a>`'s `href`
    - the snippet is the descriptive text in the surrounding result block

Google-internal links (search refinements, cached copies, image/maps tabs,
account links) are filtered out so only genuine organic destinations remain.
"""

from __future__ import annotations

import logging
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


def _resolve_href(href: str | None) -> str | None:
    """Return a clean external URL, or None if internal/unusable.

    Handles Google's `/url?q=<target>` redirect wrapper by extracting `q`.
    """
    if not href:
        return None
    href = href.strip()
    if href.startswith("#") or href.startswith("javascript:"):
        return None

    # Unwrap /url?q=... redirect links.
    if href.startswith("/url?") or href.startswith("/url%3F"):
        qs = parse_qs(urlparse(href).query)
        target = (qs.get("q") or qs.get("url") or [None])[0]
        href = target or ""

    if not href.startswith("http://") and not href.startswith("https://"):
        return None

    lowered = href.lower()
    if any(marker in lowered for marker in _INTERNAL_MARKERS):
        return None
    return href


def _ancestor_anchor(node: Node) -> Node | None:
    """Walk up from a node to the nearest ancestor `<a>` element."""
    current = node.parent
    while current is not None:
        if current.tag == "a":
            return current
        current = current.parent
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


def _extract_snippet(
    block: Node, title: str, url: str, displayed: str | None
) -> str | None:
    """Best-effort snippet: block text minus the title and the visible URL."""
    text = block.text(separator=" ", strip=True)
    if not text:
        return None
    for noise in (title, url, displayed, "https://", "http://", "www."):
        if noise:
            text = text.replace(noise, " ")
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

        url = _resolve_href(anchor.attributes.get("href"))
        if url is None or url in seen:
            continue

        block = _result_block(anchor)
        displayed = urlparse(url).netloc or None
        snippet = _extract_snippet(block, title, url, displayed)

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
