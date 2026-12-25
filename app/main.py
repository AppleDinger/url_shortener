"""FastAPI application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.errors import register_exception_handlers
from app.api.middleware import RequestContextMiddleware
from app.api.routers import health
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging


def create_app(
    settings: Settings | None = None,
    *,
    pg_probe: health.HealthProbe | None = None,
    redis_probe: health.HealthProbe | None = None,
) -> FastAPI:
    """Create and configure a FastAPI application instance without opening sockets."""
    cfg = settings or get_settings()
    configure_logging(cfg.log_level)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        application.state.shutting_down = False
        yield
        application.state.shutting_down = True

    application = FastAPI(
        title="URL Shortener",
        version="0.1.0",
        redirect_slashes=False,
        lifespan=lifespan,
    )
    application.state.settings = cfg
    application.state.shutting_down = False
    application.state.pg_probe = pg_probe
    application.state.redis_probe = redis_probe

    register_exception_handlers(application)
    application.add_middleware(RequestContextMiddleware, replica_id=cfg.replica_id)
    application.include_router(health.router)
    # Phase 2 catch-all redirect router mounts last after all fixed routes.
    return application


app = create_app()
