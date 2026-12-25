"""Unit tests for Redis Lua scripts and HiLoIdAllocator using FakeRedis."""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest
from fakeredis.aioredis import FakeRedis

from app.domain.base62 import FIRST_AUTO_ID, MAX_BIGINT, MAX_CUSTOM_ID
from app.domain.exceptions import ServiceUnavailableError
from app.domain.models import UrlRecord
from app.repositories.cache import RedisCacheRepository
from app.repositories.redis_scripts import ID_SEQ_KEY, RedisScripts
from app.services.id_allocator import HiLoIdAllocator


class InMemoryUrlRepo:
    """Minimal UrlRepository stub tracking HWM and DB max auto ID."""

    def __init__(self, *, max_auto_id: int = 0, hwm: int = MAX_CUSTOM_ID) -> None:
        self.max_auto_id = max_auto_id
        self.hwm = hwm
        self.advance_calls: list[int] = []
        self.bootstrap_calls: list[int] = []

    async def insert_url(
        self,
        *,
        id: int,
        short_code: str,
        long_url: str,
        is_custom_alias: bool,
        created_at: datetime,
        expires_at: datetime | None,
    ) -> UrlRecord:
        if not is_custom_alias and id > self.max_auto_id:
            self.max_auto_id = id
        return UrlRecord(
            id=id,
            short_code=short_code,
            long_url=long_url,
            is_custom_alias=is_custom_alias,
            created_at=created_at,
            expires_at=expires_at,
        )

    async def next_custom_id(self) -> int:
        return 1

    async def advance_allocator_hwm(self, allocated_hi: int) -> int:
        self.advance_calls.append(allocated_hi)
        if allocated_hi > self.hwm:
            self.hwm = allocated_hi
        return self.hwm

    async def bootstrap_allocator_hwm(self, recovery_margin: int) -> int:
        self.bootstrap_calls.append(recovery_margin)
        safe_floor = max(self.max_auto_id, self.hwm, MAX_CUSTOM_ID) + recovery_margin
        if safe_floor > self.hwm:
            self.hwm = safe_floor
        return self.hwm


@pytest.fixture
async def redis_client() -> FakeRedis:
    client = FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


async def test_alloc_block_lua_requires_seeded_floor_and_preserves_no_ttl(
    redis_client: FakeRedis,
) -> None:
    scripts = RedisScripts(redis_client)
    cache = RedisCacheRepository(redis_client, scripts)

    assert await cache.alloc_block(1000, MAX_CUSTOM_ID) == (0, 0)

    await redis_client.set(ID_SEQ_KEY, MAX_CUSTOM_ID - 1)
    assert await cache.alloc_block(1000, MAX_CUSTOM_ID) == (0, 0)

    seeded = await cache.seed_floor(MAX_CUSTOM_ID)
    assert seeded == MAX_CUSTOM_ID
    assert await redis_client.ttl(ID_SEQ_KEY) == -1

    lo, hi = await cache.alloc_block(1000, MAX_CUSTOM_ID)
    assert lo == FIRST_AUTO_ID
    assert hi == FIRST_AUTO_ID + 999
    assert await redis_client.ttl(ID_SEQ_KEY) == -1


async def test_seed_floor_lua_never_regresses_higher_counter(
    redis_client: FakeRedis,
) -> None:
    scripts = RedisScripts(redis_client)
    cache = RedisCacheRepository(redis_client, scripts)

    first = await cache.seed_floor(FIRST_AUTO_ID + 5000)
    assert first == FIRST_AUTO_ID + 5000

    second = await cache.seed_floor(FIRST_AUTO_ID + 100)
    assert second == FIRST_AUTO_ID + 5000
    assert int(await redis_client.get(ID_SEQ_KEY)) == FIRST_AUTO_ID + 5000


async def test_hilo_allocator_serves_entire_block_with_single_redis_and_hwm_call(
    redis_client: FakeRedis,
) -> None:
    scripts = RedisScripts(redis_client)
    cache = RedisCacheRepository(redis_client, scripts)
    repo = InMemoryUrlRepo()
    allocator = HiLoIdAllocator(cache, repo, block_size=1000, recovery_margin=10000)

    await cache.seed_floor(MAX_CUSTOM_ID)

    ids = [await allocator.next_id() for _ in range(1000)]
    assert ids == list(range(FIRST_AUTO_ID, FIRST_AUTO_ID + 1000))
    assert repo.advance_calls == [FIRST_AUTO_ID + 999]
    assert repo.bootstrap_calls == []
    assert await redis_client.ttl(ID_SEQ_KEY) == -1

    # Next ID triggers second block fetch.
    next_val = await allocator.next_id()
    assert next_val == FIRST_AUTO_ID + 1000
    assert len(repo.advance_calls) == 2


async def test_hilo_allocator_concurrent_multi_replica_disjointness(
    redis_client: FakeRedis,
) -> None:
    scripts = RedisScripts(redis_client)
    cache = RedisCacheRepository(redis_client, scripts)
    repo = InMemoryUrlRepo()

    alloc_1 = HiLoIdAllocator(cache, repo, block_size=25, recovery_margin=500)
    alloc_2 = HiLoIdAllocator(cache, repo, block_size=25, recovery_margin=500)

    async def draw(allocator: HiLoIdAllocator, count: int) -> list[int]:
        return [await allocator.next_id() for _ in range(count)]

    batches = await asyncio.gather(
        *[draw(alloc_1 if idx % 2 == 0 else alloc_2, 10) for idx in range(50)]
    )
    all_ids = [item for batch in batches for item in batch]

    assert len(all_ids) == 500
    assert len(set(all_ids)) == 500
    assert all(item >= FIRST_AUTO_ID for item in all_ids)


async def test_hilo_allocator_recovers_after_redis_key_deletion(
    redis_client: FakeRedis,
) -> None:
    scripts = RedisScripts(redis_client)
    cache = RedisCacheRepository(redis_client, scripts)
    repo = InMemoryUrlRepo(max_auto_id=FIRST_AUTO_ID + 200)
    allocator = HiLoIdAllocator(cache, repo, block_size=10, recovery_margin=1000)

    first_id = await allocator.next_id()
    assert first_id >= FIRST_AUTO_ID + 1201

    # Exhaust current block and delete id:seq to simulate Redis restart/eviction.
    for _ in range(9):
        await allocator.next_id()
    await redis_client.delete(ID_SEQ_KEY)

    recovered_id = await allocator.next_id()
    assert recovered_id > first_id + 1000
    assert await redis_client.ttl(ID_SEQ_KEY) == -1


async def test_reset_and_recover_skips_redundant_work_when_block_already_rotated(
    redis_client: FakeRedis,
) -> None:
    scripts = RedisScripts(redis_client)
    cache = RedisCacheRepository(redis_client, scripts)
    repo = InMemoryUrlRepo()
    allocator = HiLoIdAllocator(cache, repo, block_size=5, recovery_margin=100)

    first = await allocator.next_id()
    calls_before = len(repo.bootstrap_calls)

    # Stale ID outside current block [first, first+4] should be a no-op.
    await allocator.reset_and_recover(first - 1)
    assert len(repo.bootstrap_calls) == calls_before

    # ID inside current block invalidates block and triggers recovery.
    await allocator.reset_and_recover(first + 2)
    assert len(repo.bootstrap_calls) == calls_before + 1

    next_after_recovery = await allocator.next_id()
    assert next_after_recovery > first + 100


async def test_max_bigint_guard_raises_service_unavailable(
    redis_client: FakeRedis,
) -> None:
    scripts = RedisScripts(redis_client)
    cache = RedisCacheRepository(redis_client, scripts)
    repo = InMemoryUrlRepo()
    allocator = HiLoIdAllocator(cache, repo, block_size=10, recovery_margin=100)

    await redis_client.set(ID_SEQ_KEY, MAX_BIGINT - 5)

    with pytest.raises(ServiceUnavailableError):
        await allocator.next_id()
