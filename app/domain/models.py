"""Pure domain entities for shortened URL records."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

NEGATIVE_404_SENTINEL = "__404__"
EXPIRED_410_SENTINEL = "__410__"


@dataclass(frozen=True, slots=True)
class CacheLookupResult:
    """Result of a cache-aside lookup for a short code."""

    status: Literal["positive", "not_found", "gone"]
    long_url: str | None = None
    expires_at: datetime | None = None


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


@dataclass(frozen=True, slots=True)
class PendingTelemetry:
    """Aggregated pending and inflight Redis click/cache telemetry deltas."""

    clicks: int = 0
    hits: int = 0
    misses: int = 0
    last_accessed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class StatsSnapshot:
    """Immutable domain snapshot combining durable PG and pending Redis telemetry."""

    short_code: str
    long_url: str
    is_custom_alias: bool
    total_clicks: int
    cache_hits: int
    cache_misses: int
    cache_hit_ratio: float
    created_at: datetime
    expires_at: datetime | None
    last_accessed_at: datetime | None
    is_expired: bool
