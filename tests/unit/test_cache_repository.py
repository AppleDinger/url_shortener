"""Unit tests for cache TTL math, RedisCacheRepository, and Lua scripts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import fakeredis.aioredis

from app.domain.models import EXPIRED_410_SENTINEL, NEGATIVE_404_SENTINEL
from app.repositories.cache import (
    RedisCacheRepository,
    compute_cache_ttl_ms,
    url_cache_key,
    url_lock_key,
)
from app.repositories.redis_scripts import RedisScripts
from tests.fakes import InMemoryUrlRepository


def test_compute_cache_ttl_ms_jitter_bounds_and_floor() -> None:
    for _ in range(50):
        ttl_ms = compute_cache_ttl_ms(base_seconds=10, jitter_ratio=0.1)
        assert 10_000 <= ttl_ms <= 11_000

    # Zero jitter still respects the 100ms minimum floor for non-expiring entries.
    assert compute_cache_ttl_ms(base_seconds=0, jitter_ratio=0.0) == 100


def test_compute_cache_ttl_ms_caps_to_expires_at_and_never_non_positive() -> None:
    now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC)

    # Already expired or exactly at expiry -> 0 (never sent as PX <= 0).
    assert (
        compute_cache_ttl_ms(
            base_seconds=3600,
            jitter_ratio=0.1,
            expires_at=now,
            now=now,
        )
        == 0
    )
    assert (
        compute_cache_ttl_ms(
            base_seconds=3600,
            jitter_ratio=0.1,
            expires_at=now - timedelta(seconds=5),
            now=now,
        )
        == 0
    )

    # Sub-second remaining TTL is capped below base_ms and clamped >= 1ms.
    sub_second = compute_cache_ttl_ms(
        base_seconds=3600,
        jitter_ratio=0.1,
        expires_at=now + timedelta(milliseconds=42),
        now=now,
    )
    assert sub_second == 42

    # Sub-millisecond remaining TTL (< 1ms) truncates to 0 so Redis never gets PX <= 0.
    sub_ms = compute_cache_ttl_ms(
        base_seconds=3600,
        jitter_ratio=0.1,
        expires_at=now + timedelta(microseconds=500),
        now=now,
    )
    assert sub_ms == 0

    # >= 1ms remaining TTL is clamped >= 1ms.
    one_ms = compute_cache_ttl_ms(
        base_seconds=3600,
        jitter_ratio=0.1,
        expires_at=now + timedelta(milliseconds=1, microseconds=500),
        now=now,
    )
    assert one_ms == 1


def test_compute_cache_ttl_ms_normalizes_naive_datetimes_to_utc() -> None:
    naive_now = datetime(2026, 12, 25, 12, 0, 0)
    aware_now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=UTC)

    # Naive expires_at + aware now
    assert (
        compute_cache_ttl_ms(
            base_seconds=3600,
            jitter_ratio=0.0,
            expires_at=naive_now + timedelta(milliseconds=250),
            now=aware_now,
        )
        == 250
    )

    # Aware expires_at + naive now
    assert (
        compute_cache_ttl_ms(
            base_seconds=3600,
            jitter_ratio=0.0,
            expires_at=aware_now + timedelta(milliseconds=250),
            now=naive_now,
        )
        == 250
    )

    # Both naive (already expired -> 0)
    assert (
        compute_cache_ttl_ms(
            base_seconds=3600,
            jitter_ratio=0.0,
            expires_at=naive_now - timedelta(seconds=1),
            now=naive_now,
        )
        == 0
    )


async def test_set_positive_url_and_get_url_entry_roundtrip() -> None:
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    repo = RedisCacheRepository(redis_client, RedisScripts(redis_client))
    expires_at = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)

    await repo.set_positive_url("abc123", "https://example.com/target", expires_at, ttl_ms=5000)

    hit = await repo.get_url_entry("abc123")
    assert hit is not None
    assert hit.status == "positive"
    assert hit.long_url == "https://example.com/target"
    assert hit.expires_at == expires_at
    assert await redis_client.pttl(url_cache_key("abc123")) > 0

    # Non-positive TTL must be a no-op and never send PX <= 0.
    await repo.set_positive_url("noop", "https://example.com/noop", None, ttl_ms=0)
    assert await repo.get_url_entry("noop") is None


async def test_set_negative_if_absent_prevents_negative_cache_poisoning() -> None:
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    repo = RedisCacheRepository(redis_client, RedisScripts(redis_client))

    # Absent key -> writes __404__ and returns True.
    wrote_neg = await repo.set_negative_if_absent("missing1", NEGATIVE_404_SENTINEL, ttl_ms=45_000)
    assert wrote_neg is True
    neg_entry = await repo.get_url_entry("missing1")
    assert neg_entry is not None
    assert neg_entry.status == "not_found"

    # Existing positive entry -> Lua EXISTS guard returns False and preserves positive entry.
    await repo.set_positive_url("live1", "https://example.com/live", None, ttl_ms=60_000)
    poison_attempt = await repo.set_negative_if_absent(
        "live1",
        NEGATIVE_404_SENTINEL,
        ttl_ms=45_000,
    )
    assert poison_attempt is False

    entry = await repo.get_url_entry("live1")
    assert entry is not None
    assert entry.status == "positive"
    assert entry.long_url == "https://example.com/live"

    # Expired sentinel roundtrip.
    wrote_gone = await repo.set_negative_if_absent("gone1", EXPIRED_410_SENTINEL, ttl_ms=300_000)
    assert wrote_gone is True
    gone_entry = await repo.get_url_entry("gone1")
    assert gone_entry is not None
    assert gone_entry.status == "gone"


async def test_distributed_lock_acquire_and_token_safe_release() -> None:
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    repo = RedisCacheRepository(redis_client, RedisScripts(redis_client))

    assert await repo.acquire_url_lock("hot1", "token-a", ttl_ms=2000) is True
    assert await repo.acquire_url_lock("hot1", "token-b", ttl_ms=2000) is False

    # Mismatched token must NOT delete the lock.
    assert await repo.release_url_lock("hot1", "token-b") is False
    assert await redis_client.get(url_lock_key("hot1")) == "token-a"

    # Matching token deletes the lock.
    assert await repo.release_url_lock("hot1", "token-a") is True
    assert await redis_client.get(url_lock_key("hot1")) is None


async def test_in_memory_repo_get_by_short_code_returns_expired_records() -> None:
    repo = InMemoryUrlRepository()
    past = datetime.now(UTC) - timedelta(minutes=10)
    await repo.insert_url(
        id=1,
        short_code="exp1",
        long_url="https://example.com/expired",
        is_custom_alias=True,
        created_at=past - timedelta(minutes=10),
        expires_at=past,
    )

    found = await repo.get_by_short_code("exp1")
    assert found is not None
    assert found.short_code == "exp1"
    assert found.expires_at == past
    assert await repo.get_by_short_code("does-not-exist") is None
