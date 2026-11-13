"""Raw HTML snapshot archiving.

Every successfully fetched SERP is written to `data/raw_html/{task_id}.html.gz`
*before* parsing, so the DOM can be re-parsed later without re-crawling (and
without burning more proxy bandwidth) when selectors change.

File I/O is offloaded to a thread so it does not block the asyncio event loop.
"""

from __future__ import annotations

import gzip
from pathlib import Path

import asyncio


def archive_path(raw_html_dir: Path, task_id: str) -> Path:
    return raw_html_dir / f"{task_id}.html.gz"


def _write_gzip(path: Path, html: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        fh.write(html)
    tmp.replace(path)  # atomic-ish: never leave a half-written .gz


def _read_gzip(path: Path) -> str:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return fh.read()


async def save_html(raw_html_dir: Path, task_id: str, html: str) -> Path:
    """Gzip-archive HTML for a task; returns the snapshot path."""
    path = archive_path(raw_html_dir, task_id)
    await asyncio.to_thread(_write_gzip, path, html)
    return path


async def load_html(path: str | Path) -> str:
    """Read back a gzipped HTML snapshot for re-parsing."""
    return await asyncio.to_thread(_read_gzip, Path(path))
