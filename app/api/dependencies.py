"""FastAPI dependency providers."""

from __future__ import annotations

from fastapi import Request

from app.domain.exceptions import ServiceUnavailableError
from app.services.url_service import UrlService


def get_url_service(request: Request) -> UrlService:
    """Return the initialized UrlService from application state."""
    service = getattr(request.app.state, "url_service", None)
    if service is None:
        raise ServiceUnavailableError("Shortening service is not initialized")
    return service
