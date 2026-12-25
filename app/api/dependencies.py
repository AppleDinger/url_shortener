"""FastAPI dependency providers."""

from __future__ import annotations

from fastapi import Request

from app.domain.exceptions import ServiceUnavailableError
from app.services.redirect_service import RedirectService
from app.services.stats_service import StatsService
from app.services.url_service import UrlService


def get_url_service(request: Request) -> UrlService:
    """Return the initialized UrlService from application state."""
    service = getattr(request.app.state, "url_service", None)
    if service is None:
        raise ServiceUnavailableError("Shortening service is not initialized")
    return service


def get_redirect_service(request: Request) -> RedirectService:
    """Return the initialized RedirectService from application state."""
    service = getattr(request.app.state, "redirect_service", None)
    if service is None:
        raise ServiceUnavailableError("Redirect service is not initialized")
    return service


def get_stats_service(request: Request) -> StatsService:
    """Return the initialized StatsService from application state."""
    service = getattr(request.app.state, "stats_service", None)
    if service is None:
        raise ServiceUnavailableError("Stats service is not initialized")
    return service
