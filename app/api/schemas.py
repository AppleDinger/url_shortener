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
