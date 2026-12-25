"""Pydantic v2 request and response schemas for the shortening API."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, StrictInt


class ShortenRequest(BaseModel):
    """Payload accepted by POST /api/v1/shorten."""

    model_config = ConfigDict(extra="forbid")

    long_url: str
    custom_alias: str | None = None
    ttl_seconds: StrictInt | None = None


class ShortenResponse(BaseModel):
    """Response body returned by POST /api/v1/shorten."""

    short_code: str
    short_url: str
    long_url: str
    created_at: datetime
    expires_at: datetime | None
    is_custom_alias: bool


class StatsResponse(BaseModel):
    """Response body returned by GET /api/v1/stats/{short_code}."""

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
