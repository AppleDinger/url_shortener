"""Pure ASGI middleware for correlation headers and structured access logs."""

from __future__ import annotations

import re
import time
import uuid

import structlog
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import get_logger

SAFE_REQUEST_ID_RE = re.compile(r"\A[A-Za-z0-9._-]{1,128}\Z")
logger = get_logger(__name__)


def _extract_request_id(scope: Scope) -> str:
    for header_name, header_value in scope.get("headers", ()):
        if header_name.lower() == b"x-request-id":
            decoded = header_value.decode("latin-1")
            if SAFE_REQUEST_ID_RE.fullmatch(decoded):
                return decoded
            return uuid.uuid4().hex
    return uuid.uuid4().hex


class RequestContextMiddleware:
    """Attach X-Request-ID/X-Replica-ID headers and emit JSON request_completed logs."""

    def __init__(self, app: ASGIApp, replica_id: str) -> None:
        self.app = app
        self.replica_id = replica_id

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _extract_request_id(scope)
        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        state["replica_id"] = self.replica_id
        state.setdefault("cache_status", "NONE")

        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(
            request_id=request_id,
            replica_id=self.replica_id,
        )

        status_code = 500
        started = time.perf_counter()

        async def send_with_headers(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = request_id
                headers["X-Replica-ID"] = self.replica_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception:
            status_code = 500
            raise
        finally:
            latency_ms = round((time.perf_counter() - started) * 1000, 3)
            logger.info(
                "request_completed",
                request_id=request_id,
                replica_id=self.replica_id,
                method=scope.get("method", ""),
                path=scope.get("path", ""),
                status=status_code,
                cache_status=state.get("cache_status", "NONE"),
                latency_ms=latency_ms,
            )
            structlog.contextvars.clear_contextvars()
