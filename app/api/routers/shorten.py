"""Shortening API router."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status

from app.api.dependencies import get_url_service
from app.api.schemas import ShortenRequest, ShortenResponse
from app.services.url_service import UrlService

router = APIRouter(prefix="/api/v1", tags=["shorten"])


@router.post("/shorten", status_code=status.HTTP_201_CREATED, response_model=ShortenResponse)
async def create_short_url(
    payload: ShortenRequest,
    response: Response,
    service: Annotated[UrlService, Depends(get_url_service)],
) -> ShortenResponse:
    """Create a new short link and return canonical Location + metadata."""
    record, short_url = await service.create_short_url(
        long_url=payload.long_url,
        custom_alias=payload.custom_alias,
        ttl_seconds=payload.ttl_seconds,
    )
    response.headers["Location"] = short_url
    response.headers["Cache-Control"] = "no-store"
    return ShortenResponse(
        short_code=record.short_code,
        short_url=short_url,
        long_url=record.long_url,
        created_at=record.created_at,
        expires_at=record.expires_at,
        is_custom_alias=record.is_custom_alias,
    )
