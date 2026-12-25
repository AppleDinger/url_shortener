"""Statistics API router."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Response

from app.api.dependencies import get_stats_service
from app.api.schemas import StatsResponse
from app.services.stats_service import StatsService

router = APIRouter(prefix="/api/v1", tags=["stats"])


@router.get("/stats/{short_code}", response_model=StatsResponse)
async def get_short_url_stats(
    short_code: str,
    response: Response,
    service: Annotated[StatsService, Depends(get_stats_service)],
) -> StatsResponse:
    """Return monotonic click and cache statistics for a short code."""
    snapshot = await service.get_stats(short_code)
    response.headers["Cache-Control"] = "no-store"
    return StatsResponse(
        short_code=snapshot.short_code,
        long_url=snapshot.long_url,
        is_custom_alias=snapshot.is_custom_alias,
        total_clicks=snapshot.total_clicks,
        cache_hits=snapshot.cache_hits,
        cache_misses=snapshot.cache_misses,
        cache_hit_ratio=snapshot.cache_hit_ratio,
        created_at=snapshot.created_at,
        expires_at=snapshot.expires_at,
        last_accessed_at=snapshot.last_accessed_at,
        is_expired=snapshot.is_expired,
    )
