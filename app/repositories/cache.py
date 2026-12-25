"""Redis client factory and cache/sequence repository adapter."""

from __future__ import annotations

from redis.asyncio import Redis, from_url

from app.core.config import Settings
from app.repositories.redis_scripts import ID_SEQ_KEY, RedisScripts


def create_redis_client(settings: Settings) -> Redis:
    """Create a configured async Redis client pool."""
    return from_url(
        settings.redis_url,
        decode_responses=True,
        socket_timeout=settings.redis_socket_timeout_seconds,
        socket_connect_timeout=settings.redis_socket_timeout_seconds,
        max_connections=settings.redis_max_connections,
    )


class RedisCacheRepository:
    """Redis-backed CacheRepository and IdSequenceStore implementation."""

    def __init__(self, redis: Redis, scripts: RedisScripts) -> None:
        self._redis = redis
        self._scripts = scripts

    async def alloc_block(self, block_size: int, min_valid: int) -> tuple[int, int]:
        return await self._scripts.alloc_block(ID_SEQ_KEY, block_size, min_valid)

    async def seed_floor(self, safe_floor: int) -> int:
        return await self._scripts.seed_floor(ID_SEQ_KEY, safe_floor)

    async def ping(self) -> bool:
        return bool(await self._redis.ping())
