"""Readiness probe endpoint checking PostgreSQL and Redis dependencies."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.core.config import Settings

HealthProbe = Callable[[], Awaitable[bool]]

router = APIRouter()


async def _run_probe(probe: HealthProbe | None, timeout_seconds: float) -> str:
    if probe is None:
        return "unconfigured"
    try:
        healthy = await asyncio.wait_for(probe(), timeout=timeout_seconds)
    except Exception:
        return "error"
    return "ok" if healthy else "error"


@router.get("/healthz")
async def healthz(request: Request) -> JSONResponse:
    """Report service readiness based on PostgreSQL, Redis, and drain state."""
    settings: Settings = request.app.state.settings
    shutting_down = bool(getattr(request.app.state, "shutting_down", False))
    replica_id = settings.replica_id
    request_id = str(request.scope.get("state", {}).get("request_id", ""))

    if shutting_down:
        return JSONResponse(
            status_code=503,
            content={
                "error": "service_unavailable",
                "detail": "Service is draining",
                "request_id": request_id,
                "status": "degraded",
                "replica_id": replica_id,
                "checks": {"postgres": "draining", "redis": "draining"},
            },
        )

    pg_probe: HealthProbe | None = getattr(request.app.state, "pg_probe", None)
    redis_probe: HealthProbe | None = getattr(request.app.state, "redis_probe", None)
    timeout = settings.health_check_timeout_seconds

    pg_status, redis_status = await asyncio.gather(
        _run_probe(pg_probe, timeout),
        _run_probe(redis_probe, timeout),
    )
    checks = {"postgres": pg_status, "redis": redis_status}

    if pg_status == "ok" and redis_status == "ok":
        return JSONResponse(
            status_code=200,
            content={
                "status": "ok",
                "replica_id": replica_id,
                "checks": checks,
            },
        )

    return JSONResponse(
        status_code=503,
        content={
            "error": "service_unavailable",
            "detail": "Service dependencies are not ready",
            "request_id": request_id,
            "status": "degraded",
            "replica_id": replica_id,
            "checks": checks,
        },
    )
