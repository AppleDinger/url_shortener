"""PostgreSQL connection pool factory."""

from __future__ import annotations

import asyncpg

from app.core.config import Settings


async def create_pg_pool(settings: Settings) -> asyncpg.Pool:
    """Create and return an asyncpg connection pool sized from runtime settings."""
    pool = await asyncpg.create_pool(
        dsn=settings.database_url,
        min_size=settings.db_pool_min_size,
        max_size=settings.db_pool_max_size,
        command_timeout=settings.db_command_timeout_seconds,
    )
    if pool is None:
        raise RuntimeError("asyncpg.create_pool returned None")
    return pool
