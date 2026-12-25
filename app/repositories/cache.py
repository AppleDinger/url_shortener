"""Redis client factory and cache/sequence repository adapter."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from random import SystemRandom

from redis.asyncio import Redis, from_url
from redis.exceptions import RedisError

from app.core.config import Settings
from app.domain.exceptions import ServiceUnavailableError
from app.domain.models import (
    EXPIRED_410_SENTINEL,
    NEGATIVE_404_SENTINEL,
    CacheLookupResult,
)
from app.repositories.redis_scripts import ID_SEQ_KEY, RedisScripts

_JITTER_RNG = SystemRandom()


def url_cache_key(short_code: str) -> str:
    """Return the Redis cache key for a short code."""
    return f"url:{short_code}"


def url_lock_key(short_code: str) -> str:
    """Return the Redis stampede lock key for a short code."""
    return f"lock:url:{short_code}"


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def compute_cache_ttl_ms(
    base_seconds: int,
    jitter_ratio: float,
    expires_at: datetime | None = None,
    now: datetime | None = None,
) -> int:
    """Compute jittered millisecond PX TTL capped to remaining expires_at."""
    base_ms = base_seconds * 1000
    jitter_ms = int(_JITTER_RNG.uniform(0.0, base_ms * jitter_ratio)) if jitter_ratio > 0 else 0
    jittered_ms = max(100, base_ms + jitter_ms)

    if expires_at is not None:
        current_now = _ensure_utc(now) if now is not None else datetime.now(UTC)
        remaining_ms = int((_ensure_utc(expires_at) - current_now).total_seconds() * 1000)
        if remaining_ms <= 0:
            return 0
        return max(1, min(jittered_ms, remaining_ms))

    return jittered_ms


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

    @property
    def redis(self) -> Redis:
        """Return the underlying async Redis client."""
        return self._redis

    @property
    def scripts(self) -> RedisScripts:
        """Return the registered Redis Lua scripts helper."""
        return self._scripts

    async def alloc_block(self, block_size: int, min_valid: int) -> tuple[int, int]:
        return await self._scripts.alloc_block(ID_SEQ_KEY, block_size, min_valid)

    async def seed_floor(self, safe_floor: int) -> int:
        return await self._scripts.seed_floor(ID_SEQ_KEY, safe_floor)

    async def ping(self) -> bool:
        return bool(await self._redis.ping())

    async def get_url_entry(self, short_code: str) -> CacheLookupResult | None:
        try:
            raw = await self._redis.get(url_cache_key(short_code))
        except RedisError as exc:
            raise ServiceUnavailableError("Cache store is unavailable") from exc

        if raw is None:
            return None
        if raw == NEGATIVE_404_SENTINEL:
            return CacheLookupResult(status="not_found")
        if raw == EXPIRED_410_SENTINEL:
            return CacheLookupResult(status="gone")

        try:
            payload = json.loads(raw)
            long_url = payload["long_url"]
            expires_raw = payload.get("expires_at")
            expires_at = datetime.fromisoformat(expires_raw) if expires_raw is not None else None
        except (ValueError, KeyError, TypeError):
            return None

        return CacheLookupResult(
            status="positive",
            long_url=str(long_url),
            expires_at=expires_at,
        )

    async def set_positive_url(
        self,
        short_code: str,
        long_url: str,
        expires_at: datetime | None,
        ttl_ms: int,
    ) -> None:
        if ttl_ms <= 0:
            return
        payload = json.dumps(
            {
                "long_url": long_url,
                "expires_at": expires_at.isoformat() if expires_at is not None else None,
            }
        )
        try:
            await self._redis.set(url_cache_key(short_code), payload, px=ttl_ms)
        except RedisError as exc:
            raise ServiceUnavailableError("Cache store is unavailable") from exc

    async def set_negative_if_absent(
        self,
        short_code: str,
        sentinel: str,
        ttl_ms: int,
    ) -> bool:
        if ttl_ms <= 0:
            return False
        return await self._scripts.set_negative_if_absent(
            url_cache_key(short_code),
            sentinel,
            ttl_ms,
        )

    async def set_sentinel(
        self,
        short_code: str,
        sentinel: str,
        ttl_ms: int,
    ) -> None:
        if ttl_ms <= 0:
            return
        try:
            await self._redis.set(url_cache_key(short_code), sentinel, px=ttl_ms)
        except RedisError as exc:
            raise ServiceUnavailableError("Cache store is unavailable") from exc

    async def acquire_url_lock(self, short_code: str, token: str, ttl_ms: int) -> bool:
        if ttl_ms <= 0:
            return False
        try:
            acquired = await self._redis.set(url_lock_key(short_code), token, nx=True, px=ttl_ms)
        except RedisError as exc:
            raise ServiceUnavailableError("Cache store is unavailable") from exc
        return bool(acquired)

    async def release_url_lock(self, short_code: str, token: str) -> bool:
        return await self._scripts.unlock_if_match(url_lock_key(short_code), token)
