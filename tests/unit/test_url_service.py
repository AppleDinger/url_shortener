"""Unit tests for UrlService with constraint-faithful InMemoryUrlRepository and FakeRedis."""

from __future__ import annotations

from datetime import UTC

import fakeredis.aioredis
import pytest

from app.core.config import Settings
from app.domain import base62
from app.domain.base62 import FIRST_AUTO_ID, MAX_CUSTOM_ID
from app.domain.exceptions import (
    AliasConflictError,
    DomainValidationError,
    InvalidUrlError,
    ReservedAliasError,
    ServiceUnavailableError,
)
from app.repositories.cache import RedisCacheRepository
from app.repositories.redis_scripts import ID_SEQ_KEY, RedisScripts
from app.services.id_allocator import HiLoIdAllocator
from app.services.url_service import UrlService
from tests.fakes import InMemoryUrlRepository


def _build_service(
    *,
    repo: InMemoryUrlRepository | None = None,
    redis: fakeredis.aioredis.FakeRedis | None = None,
    settings: Settings | None = None,
) -> tuple[UrlService, InMemoryUrlRepository, fakeredis.aioredis.FakeRedis, Settings]:
    cfg = settings or Settings(
        base_url="http://localhost:8080/",
        id_block_size=10,
        id_recovery_margin=100,
    )
    url_repo = repo or InMemoryUrlRepository()
    redis_client = redis or fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)
    cache_repo = RedisCacheRepository(redis_client, scripts)
    allocator = HiLoIdAllocator(
        cache_repo,
        url_repo,
        block_size=cfg.id_block_size,
        recovery_margin=cfg.id_recovery_margin,
    )
    return UrlService(url_repo, allocator, cfg), url_repo, redis_client, cfg


async def test_create_auto_short_url_preserves_long_url_and_canonical_base() -> None:
    service, _, _, _ = _build_service()
    raw_url = "https://example.com/a/b?x=1&y=2#section"

    record, short_url = await service.create_short_url(long_url=raw_url)

    assert record.id >= FIRST_AUTO_ID
    assert record.short_code == base62.encode(record.id)
    assert record.long_url == raw_url
    assert record.is_custom_alias is False
    assert record.created_at.tzinfo == UTC
    assert record.expires_at is None
    assert short_url == f"http://localhost:8080/{record.short_code}"


async def test_create_custom_alias_case_sensitive_and_duplicate_conflict() -> None:
    service, _, _, _ = _build_service()

    rec_upper, url_upper = await service.create_short_url(
        long_url="https://example.com/one",
        custom_alias="AbC",
    )
    rec_lower, url_lower = await service.create_short_url(
        long_url="https://example.com/two",
        custom_alias="abc",
    )

    assert rec_upper.is_custom_alias is True
    assert 1 <= rec_upper.id <= MAX_CUSTOM_ID
    assert rec_lower.id == rec_upper.id + 1
    assert url_upper == "http://localhost:8080/AbC"
    assert url_lower == "http://localhost:8080/abc"

    with pytest.raises(AliasConflictError):
        await service.create_short_url(
            long_url="https://example.com/dup",
            custom_alias="AbC",
        )


async def test_create_reserved_or_invalid_url_raises_domain_errors() -> None:
    service, _, _, _ = _build_service()

    with pytest.raises(ReservedAliasError):
        await service.create_short_url(long_url="https://example.com", custom_alias="DOCS")

    with pytest.raises(InvalidUrlError):
        await service.create_short_url(long_url="javascript:alert(1)")


async def test_auto_short_code_collision_with_existing_custom_alias_retries_transparently() -> None:
    service, _, redis_client, _ = _build_service()
    await redis_client.set(ID_SEQ_KEY, str(MAX_CUSTOM_ID))

    # Pre-seed a custom alias matching the first auto-generated code (FIRST_AUTO_ID -> "1000000").
    first_auto_code = base62.encode(FIRST_AUTO_ID)
    await service.create_short_url(
        long_url="https://example.com/custom-first",
        custom_alias=first_auto_code,
    )

    # Next auto-generated attempt hits uq_urls_short_code on FIRST_AUTO_ID, retries, and succeeds.
    record, short_url = await service.create_short_url(long_url="https://example.com/auto")
    assert record.id == FIRST_AUTO_ID + 1
    assert record.short_code == base62.encode(FIRST_AUTO_ID + 1)
    assert short_url == f"http://localhost:8080/{record.short_code}"


async def test_stale_redis_rollback_triggers_pk_recovery_and_retries() -> None:
    repo = InMemoryUrlRepository()
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    cfg = Settings(base_url="http://localhost:8080", id_block_size=10, id_recovery_margin=100)

    service1, _, _, _ = _build_service(repo=repo, redis=redis_client, settings=cfg)
    first_record, _ = await service1.create_short_url(long_url="https://example.com/first")
    existing_auto_id = first_record.id

    # Simulate stale Redis counter rollback just before existing_auto_id.
    await redis_client.set(ID_SEQ_KEY, str(existing_auto_id - 1))

    # Fresh HiLoIdAllocator sharing the same repo and rolled-back Redis.
    service2, _, _, _ = _build_service(repo=repo, redis=redis_client, settings=cfg)
    recovered_record, _ = await service2.create_short_url(long_url="https://example.com/recovered")

    assert recovered_record.id > existing_auto_id + cfg.id_recovery_margin
    seq_val = int(await redis_client.get(ID_SEQ_KEY))
    assert seq_val > existing_auto_id + cfg.id_recovery_margin


async def test_exhausted_short_code_collisions_raise_service_unavailable() -> None:
    service, _, redis_client, _ = _build_service()
    await redis_client.set(ID_SEQ_KEY, str(MAX_CUSTOM_ID))

    # Pre-seed custom aliases for the first 3 auto-generated short codes.
    for offset in range(3):
        await service.create_short_url(
            long_url=f"https://example.com/c/{offset}",
            custom_alias=base62.encode(FIRST_AUTO_ID + offset),
        )

    with pytest.raises(ServiceUnavailableError):
        await service.create_short_url(long_url="https://example.com/exhausted")


async def test_ttl_bounds_and_bool_rejection() -> None:
    service_default, _, _, _ = _build_service()

    rec_min, _ = await service_default.create_short_url(
        long_url="https://example.com/min",
        ttl_seconds=60,
    )
    assert rec_min.expires_at is not None
    assert int((rec_min.expires_at - rec_min.created_at).total_seconds()) == 60

    rec_max, _ = await service_default.create_short_url(
        long_url="https://example.com/max",
        ttl_seconds=157680000,
    )
    assert rec_max.expires_at is not None
    assert int((rec_max.expires_at - rec_max.created_at).total_seconds()) == 157680000

    for bad_ttl in (59, 157680001, True, False):
        with pytest.raises(DomainValidationError):
            await service_default.create_short_url(
                long_url="https://example.com/bad",
                ttl_seconds=bad_ttl,  # type: ignore[arg-type]
            )

    cfg_override = Settings(min_ttl_seconds=1, max_ttl_seconds=157680000)
    service_override, _, _, _ = _build_service(settings=cfg_override)
    rec_one, _ = await service_override.create_short_url(
        long_url="https://example.com/one-sec",
        ttl_seconds=1,
    )
    assert rec_one.expires_at is not None
    assert int((rec_one.expires_at - rec_one.created_at).total_seconds()) == 1
