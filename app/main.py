"""FastAPI application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg
from fastapi import FastAPI
from redis.asyncio import Redis

from app.api.errors import register_exception_handlers
from app.api.middleware import RequestContextMiddleware
from app.api.routers import health, redirect, shorten, stats
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.repositories.cache import RedisCacheRepository, create_redis_client
from app.repositories.db import create_pg_pool
from app.repositories.protocols import CacheRepository, TelemetryRepository, UrlRepository
from app.repositories.redis_scripts import RedisScripts
from app.repositories.telemetry import RedisTelemetryRepository
from app.repositories.url_repository import PostgresUrlRepository
from app.services.click_flush import ClickFlushWorker
from app.services.id_allocator import HiLoIdAllocator
from app.services.redirect_service import RedirectService
from app.services.stats_service import StatsService
from app.services.url_service import UrlService


def create_app(
    settings: Settings | None = None,
    *,
    url_repo: UrlRepository | None = None,
    cache_repo: CacheRepository | None = None,
    telemetry_repo: TelemetryRepository | None = None,
    pg_probe: health.HealthProbe | None = None,
    redis_probe: health.HealthProbe | None = None,
    init_dependencies: bool = True,
) -> FastAPI:
    """Create and configure a FastAPI application instance without opening sockets."""
    cfg = settings or get_settings()
    configure_logging(cfg.log_level)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        application.state.shutting_down = False
        application.state.settings = cfg
        owned_pg_pool: asyncpg.Pool | None = None
        owned_redis_client: Redis | None = None
        flush_worker: ClickFlushWorker | None = None

        try:
            if init_dependencies:
                if url_repo is None:
                    owned_pg_pool = await create_pg_pool(cfg)
                    resolved_url_repo: UrlRepository = PostgresUrlRepository(owned_pg_pool)
                else:
                    resolved_url_repo = url_repo

                scripts: RedisScripts | None = None
                if cache_repo is None:
                    owned_redis_client = create_redis_client(cfg)
                    scripts = RedisScripts(owned_redis_client)
                    resolved_cache_repo: CacheRepository = RedisCacheRepository(
                        owned_redis_client, scripts
                    )
                else:
                    resolved_cache_repo = cache_repo

                if telemetry_repo is not None:
                    resolved_telemetry_repo: TelemetryRepository | None = telemetry_repo
                elif owned_redis_client is not None and scripts is not None:
                    resolved_telemetry_repo = RedisTelemetryRepository(owned_redis_client, scripts)
                elif isinstance(resolved_cache_repo, RedisCacheRepository):
                    resolved_telemetry_repo = RedisTelemetryRepository(
                        resolved_cache_repo.redis,
                        resolved_cache_repo.scripts,
                    )
                else:
                    resolved_telemetry_repo = None

                allocator = HiLoIdAllocator(
                    resolved_cache_repo,
                    resolved_url_repo,
                    block_size=cfg.id_block_size,
                    recovery_margin=cfg.id_recovery_margin,
                )
                application.state.url_service = UrlService(
                    resolved_url_repo,
                    allocator,
                    cfg,
                    cache_repo=resolved_cache_repo,
                )
                application.state.redirect_service = RedirectService(
                    resolved_url_repo,
                    resolved_cache_repo,
                    cfg,
                    telemetry_repo=resolved_telemetry_repo,
                )
                application.state.stats_service = StatsService(
                    resolved_url_repo,
                    telemetry_repo=resolved_telemetry_repo,
                )

                if resolved_telemetry_repo is not None:
                    flush_worker = ClickFlushWorker(
                        resolved_telemetry_repo,
                        resolved_url_repo,
                        cfg,
                    )
                    application.state.click_flush_worker = flush_worker
                    flush_worker.start()

                if pg_probe is not None:
                    application.state.pg_probe = pg_probe
                elif owned_pg_pool is not None:
                    pool = owned_pg_pool

                    async def _pg_probe() -> bool:
                        return await pool.fetchval("SELECT 1") == 1

                    application.state.pg_probe = _pg_probe

                if redis_probe is not None:
                    application.state.redis_probe = redis_probe
                elif owned_redis_client is not None or cache_repo is not None:
                    application.state.redis_probe = resolved_cache_repo.ping

            yield
        finally:
            application.state.shutting_down = True
            if flush_worker is not None:
                await flush_worker.stop()
            if owned_redis_client is not None:
                await owned_redis_client.aclose()
            if owned_pg_pool is not None:
                await owned_pg_pool.close()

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
    application.include_router(shorten.router)
    application.include_router(stats.router)
    # Phase 2 catch-all redirect router (/{short_code}) MUST be mounted last after all fixed routes.
    if init_dependencies:
        application.include_router(redirect.router)
    return application


app = create_app()
