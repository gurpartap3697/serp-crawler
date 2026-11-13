"""Optional, modular 'People Also Ask' (PAA) extraction.

PAA blocks are more volatile than organic results and are not always present,
so this parser is intentionally best-effort and heuristic. It avoids obfuscated
classes and instead looks for the stable semantic signals of a PAA accordion:

    - expandable rows carry `aria-expanded` / `role="button"`
    - the visible row text is a natural-language question (ends with '?')

Deduplicates questions and returns validated PeopleAlsoAsk rows. Returns an
empty list when no PAA section is detected.
"""

from __future__ import annotations

import logging

from selectolax.lexbor import LexborHTMLParser as HTMLParser, LexborNode as Node

from models import PeopleAlsoAsk

log = logging.getLogger(__name__)

_MIN_Q_LEN = 8
_MAX_Q_LEN = 200


def _looks_like_question(text: str) -> bool:
    text = text.strip()
    return _MIN_Q_LEN <= len(text) <= _MAX_Q_LEN and text.endswith("?")


def _candidate_nodes(tree: HTMLParser) -> list[Node]:
    """Collect nodes likely to carry a PAA question label."""
    nodes: list[Node] = []
    for selector in ('[aria-expanded]', '[role="button"]', '[jsname] span', "div span"):
        nodes.extend(tree.css(selector))
    return nodes


def extract_paa(html: str) -> list[PeopleAlsoAsk]:
    """Extract People-Also-Ask questions from SERP HTML (best-effort)."""
    tree = HTMLParser(html)
    out: list[PeopleAlsoAsk] = []
    seen: set[str] = set()

    for node in _candidate_nodes(tree):
        text = node.text(strip=True)
        if not _looks_like_question(text):
            continue
        key = text.lower()
        if key in seen:
            continue
        try:
            out.append(PeopleAlsoAsk(question=text))
            seen.add(key)
        except Exception as exc:  # noqa: BLE001
            log.debug("skipped PAA candidate (%s): %.60s", exc, text)

    log.info("extracted %d PAA questions", len(out))
    return out
