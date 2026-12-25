"""Pure domain entities for shortened URL records."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class UrlRecord:
    """Immutable domain representation of a persisted shortened URL."""

    id: int
    short_code: str
    long_url: str
    is_custom_alias: bool
    created_at: datetime
    expires_at: datetime | None
    click_count: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    last_accessed_at: datetime | None = None
