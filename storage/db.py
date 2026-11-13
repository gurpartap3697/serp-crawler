"""Structured-output storage: async SQLite (primary) + JSONL (mirror).

Validated `SerpResult` objects are persisted here. The SQLite row stores the
scalar fields plus JSON blobs for the organic / PAA lists, which keeps the
schema simple while remaining queryable. A JSONL append mirror is offered for
easy downstream streaming / portability.
"""

from __future__ import annotations

import json
from pathlib import Path

import aiosqlite

from models import SerpResult

_SCHEMA = """
CREATE TABLE IF NOT EXISTS serp_results (
    task_id           TEXT PRIMARY KEY,
    keyword           TEXT NOT NULL,
    gl                TEXT NOT NULL,
    hl                TEXT NOT NULL,
    final_url         TEXT,
    organic_count     INTEGER NOT NULL DEFAULT 0,
    organic_json      TEXT NOT NULL,
    paa_json          TEXT NOT NULL,
    html_archive_path TEXT,
    fetched_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_serp_keyword ON serp_results (keyword);
"""


class Database:
    """Thin async wrapper around an aiosqlite connection."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> "Database":
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self._db_path)
        await self._conn.executescript(_SCHEMA)
        await self._conn.commit()
        return self

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def __aenter__(self) -> "Database":
        return await self.connect()

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def save_result(self, result: SerpResult) -> None:
        """Upsert one validated SerpResult."""
        if self._conn is None:
            raise RuntimeError("Database.connect() must be called first")

        organic_json = json.dumps(
            [item.model_dump(mode="json") for item in result.organic]
        )
        paa_json = json.dumps(
            [q.model_dump(mode="json") for q in result.people_also_ask]
        )

        await self._conn.execute(
            """
            INSERT INTO serp_results (
                task_id, keyword, gl, hl, final_url, organic_count,
                organic_json, paa_json, html_archive_path, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                keyword=excluded.keyword,
                gl=excluded.gl,
                hl=excluded.hl,
                final_url=excluded.final_url,
                organic_count=excluded.organic_count,
                organic_json=excluded.organic_json,
                paa_json=excluded.paa_json,
                html_archive_path=excluded.html_archive_path,
                fetched_at=excluded.fetched_at
            """,
            (
                result.task_id,
                result.keyword,
                result.gl,
                result.hl,
                result.final_url,
                result.organic_count,
                organic_json,
                paa_json,
                result.html_archive_path,
                result.fetched_at.isoformat(),
            ),
        )
        await self._conn.commit()

    async def count(self) -> int:
        if self._conn is None:
            raise RuntimeError("Database.connect() must be called first")
        async with self._conn.execute("SELECT COUNT(*) FROM serp_results") as cur:
            row = await cur.fetchone()
        return int(row[0]) if row else 0


async def append_jsonl(path: str | Path, result: SerpResult) -> None:
    """Append one validated result as a JSON line (portable mirror)."""
    import asyncio

    def _write() -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(result.model_dump_json() + "\n")

    await asyncio.to_thread(_write)
