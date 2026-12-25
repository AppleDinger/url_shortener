"""Plain JSON exception handlers enforcing the {"error", "detail", "request_id"} contract."""

from __future__ import annotations

import uuid
from collections.abc import Mapping

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.logging import get_logger
from app.domain.exceptions import DomainError

logger = get_logger(__name__)

_STATUS_ERROR_CODES: dict[int, str] = {
    404: "not_found",
    405: "validation_error",
    409: "conflict",
    410: "gone",
    422: "validation_error",
    429: "rate_limited",
    503: "service_unavailable",
    500: "internal_error",
}


def _get_request_id(request: Request) -> str:
    state = request.scope.get("state")
    if isinstance(state, dict):
        request_id = state.get("request_id")
        if isinstance(request_id, str) and request_id:
            return request_id
    return uuid.uuid4().hex


def _get_replica_id(request: Request) -> str:
    state = request.scope.get("state")
    if isinstance(state, dict):
        replica_id = state.get("replica_id")
        if isinstance(replica_id, str) and replica_id:
            return replica_id
    settings = getattr(request.app.state, "settings", None)
    if settings is not None:
        return str(settings.replica_id)
    return "api-local"


def _error_response(
    request: Request,
    status_code: int,
    error: str,
    detail: str,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    request_id = _get_request_id(request)
    replica_id = _get_replica_id(request)
    response_headers = {
        k: v for k, v in (headers or {}).items() if not k.lower().startswith("ratelimit")
    }
    response_headers["X-Request-ID"] = request_id
    response_headers["X-Replica-ID"] = replica_id
    return JSONResponse(
        status_code=status_code,
        media_type="application/json",
        headers=response_headers,
        content={
            "error": error,
            "detail": detail,
            "request_id": request_id,
        },
    )


def _format_validation_detail(exc: RequestValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(item) for item in err.get("loc", ()) if item != "body")
        msg = str(err.get("msg", "Invalid value"))
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) or "Request validation failed"


def _map_http_status_to_error(status_code: int) -> str:
    if status_code in _STATUS_ERROR_CODES:
        return _STATUS_ERROR_CODES[status_code]
    if 400 <= status_code < 500:
        return "validation_error"
    return "internal_error"


def register_exception_handlers(app: FastAPI) -> None:
    """Attach plain JSON handlers for domain, validation, HTTP, and unhandled errors."""

    @app.exception_handler(DomainError)
    async def handle_domain_error(request: Request, exc: DomainError) -> JSONResponse:
        return _error_response(
            request,
            exc.status_code,
            exc.error_code,
            exc.detail,
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        return _error_response(
            request,
            422,
            "validation_error",
            _format_validation_detail(exc),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        request: Request,
        exc: StarletteHTTPException,
    ) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, str) and exc.detail else "Request failed"
        return _error_response(
            request,
            exc.status_code,
            _map_http_status_to_error(exc.status_code),
            detail,
            headers=exc.headers,
        )

    @app.exception_handler(Exception)
    async def handle_unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
        request_id = _get_request_id(request)
        logger.exception("unhandled_exception", request_id=request_id)
        return _error_response(
            request,
            500,
            "internal_error",
            "Internal server error",
        )
