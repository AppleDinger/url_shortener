"""Redirection API router."""

from __future__ import annotations

from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import RedirectResponse

from app.api.dependencies import get_redirect_service
from app.domain.exceptions import DomainError
from app.services.redirect_service import RedirectService

router = APIRouter(tags=["redirect"])


@router.get("/{short_code}")
async def redirect_short_url(
    short_code: str,
    request: Request,
    service: Annotated[RedirectService, Depends(get_redirect_service)],
    redirect: int | None = Query(default=None),
) -> Response:
    """Resolve short_code and issue a 301/302 redirect response."""
    try:
        result = await service.resolve_redirect(short_code, redirect_override=redirect)
    except DomainError as exc:
        cache_status = exc.headers.get("X-Cache") if exc.headers else None
        if cache_status is not None:
            request.state.cache_status = cache_status
            structlog.contextvars.bind_contextvars(cache_status=cache_status)
        raise

    request.state.cache_status = result.cache_status
    structlog.contextvars.bind_contextvars(cache_status=result.cache_status)
    return RedirectResponse(
        url=result.long_url,
        status_code=result.status_code,
        headers={
            "Cache-Control": result.cache_control,
            "X-Cache": result.cache_status,
        },
    )
