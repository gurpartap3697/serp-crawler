"""Pydantic v2 schemas for crawl tasks and parsed SERP output.

- `SearchTask`     : a unit of work (keyword + region) flowing through the queue.
- `OrganicItem`    : one organic listing extracted from the SERP.
- `PeopleAlsoAsk`  : one PAA question/answer block (optional parser).
- `SerpResult`     : validated structured output for a single SERP, archived to
                     SQLite / JSONL.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from enum import Enum
from urllib.parse import quote_plus

from pydantic import BaseModel, Field, HttpUrl, field_validator


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TaskStatus(str, Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    FAILED = "failed"


class SearchTask(BaseModel):
    """A single search to perform. `task_id` is stable for a keyword+region so
    raw-HTML archive filenames are deterministic across requeues."""

    keyword: str
    gl: str = "us"
    hl: str = "en"
    num: int = 10

    status: TaskStatus = TaskStatus.PENDING
    attempts: int = 0
    created_at: datetime = Field(default_factory=_utcnow)

    @field_validator("keyword")
    @classmethod
    def _keyword_not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("keyword must not be blank")
        return v

    @field_validator("gl", "hl")
    @classmethod
    def _lower(cls, v: str) -> str:
        return v.strip().lower()

    @property
    def task_id(self) -> str:
        """Deterministic id derived from the normalized keyword + region."""
        raw = f"{self.keyword.lower()}|{self.gl}|{self.hl}|{self.num}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]

    def build_url(self, google_domain: str) -> str:
        """Construct the direct SERP URL for this task."""
        q = quote_plus(self.keyword)
        return (
            f"{google_domain.rstrip('/')}/search?q={q}"
            f"&hl={self.hl}&gl={self.gl}&num={self.num}"
        )


class OrganicItem(BaseModel):
    position: int = Field(ge=1)
    title: str
    url: HttpUrl
    displayed_url: str | None = None
    snippet: str | None = None


class PeopleAlsoAsk(BaseModel):
    question: str
    snippet: str | None = None
    source_url: HttpUrl | None = None


class SerpResult(BaseModel):
    """Validated structured output for one SERP."""

    task_id: str
    keyword: str
    gl: str
    hl: str

    final_url: str | None = None
    organic: list[OrganicItem] = Field(default_factory=list)
    people_also_ask: list[PeopleAlsoAsk] = Field(default_factory=list)

    html_archive_path: str | None = None
    fetched_at: datetime = Field(default_factory=_utcnow)

    @property
    def organic_count(self) -> int:
        return len(self.organic)
