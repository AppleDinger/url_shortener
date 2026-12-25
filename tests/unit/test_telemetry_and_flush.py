"""Unit tests for Phase 3 telemetry, Lua scripts, batch flush, and ClickFlushWorker."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import fakeredis.aioredis
import pytest
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.config import Settings
from app.core.logging import configure_logging
from app.domain.exceptions import ServiceUnavailableError
from app.domain.models import PendingTelemetry
from app.repositories.redis_scripts import RedisScripts
from app.repositories.telemetry import (
    CLICKS_PENDING_KEY,
    FLUSH_LOCK_KEY,
    HITS_PENDING_KEY,
    INFLIGHT_KEYS_SET,
    LAST_ACCESS_PENDING_KEY,
    MISSES_PENDING_KEY,
    RedisTelemetryRepository,
    inflight_key_for,
)
from app.repositories.url_repository import PostgresUrlRepository
from app.services.click_flush import ClickFlushWorker
from tests.fakes import InMemoryUrlRepository


def _make_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "replica_id": "api-test-1",
        "base_url": "http://localhost:8080",
        "click_flush_interval_seconds": 5.0,
        "click_flush_batch_size": 500,
        "click_flush_timeout_seconds": 10.0,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)  # type: ignore[arg-type]


async def _seed_url(url_repo: InMemoryUrlRepository, id_: int, code: str) -> None:
    await url_repo.insert_url(
        id=id_,
        short_code=code,
        long_url=f"https://example.com/{code}",
        is_custom_alias=True,
        created_at=datetime.now(UTC),
        expires_at=None,
    )


def test_settings_phase3_defaults_and_validation() -> None:
    cfg = Settings(_env_file=None)
    assert cfg.click_flush_interval_seconds == 5.0
    assert cfg.click_flush_batch_size == 500
    assert cfg.click_flush_timeout_seconds == 10.0

    with pytest.raises(ValidationError):
        _make_settings(click_flush_interval_seconds=0)
    with pytest.raises(ValidationError):
        _make_settings(click_flush_batch_size=0)
    with pytest.raises(ValidationError):
        _make_settings(click_flush_timeout_seconds=-1.0)


async def test_hset_max_is_monotonic_and_has_no_ttl() -> None:
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)

    assert await scripts.hset_max(LAST_ACCESS_PENDING_KEY, "abc123", "1700000100.500000") is True
    assert await scripts.hset_max(LAST_ACCESS_PENDING_KEY, "abc123", "1700000050.000000") is False
    assert await redis_client.hget(LAST_ACCESS_PENDING_KEY, "abc123") == "1700000100.500000"

    assert await scripts.hset_max(LAST_ACCESS_PENDING_KEY, "abc123", "1700000200.250000") is True
    assert await redis_client.hget(LAST_ACCESS_PENDING_KEY, "abc123") == "1700000200.250000"
    assert await redis_client.ttl(LAST_ACCESS_PENDING_KEY) == -1


async def test_record_redirect_increments_no_ttl_hashes_and_swaps_atomically() -> None:
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)
    telemetry = RedisTelemetryRepository(redis_client, scripts)

    await telemetry.record_redirect("codeA", "HIT", 1700000010.0)
    await telemetry.record_redirect("codeA", "MISS", 1700000020.0)
    await telemetry.record_redirect("codeA", "BYPASS", 1700000015.0)  # out-of-order older ts

    pending_keys = [
        CLICKS_PENDING_KEY,
        HITS_PENDING_KEY,
        MISSES_PENDING_KEY,
        LAST_ACCESS_PENDING_KEY,
    ]
    for key in pending_keys:
        assert await redis_client.ttl(key) == -1

    assert await redis_client.hget(CLICKS_PENDING_KEY, "codeA") == "3"
    assert await redis_client.hget(HITS_PENDING_KEY, "codeA") == "1"
    assert await redis_client.hget(MISSES_PENDING_KEY, "codeA") == "2"
    assert await redis_client.hget(LAST_ACCESS_PENDING_KEY, "codeA") == "1700000020.000000"

    # Empty swap does not create empty inflight keys
    empty_swapped = await scripts.swap_pending(
        "{stats}:nonexistent:pending",
        inflight_key_for("clicks", "api-1", 99),
        INFLIGHT_KEYS_SET,
    )
    assert empty_swapped is False
    assert await redis_client.exists(inflight_key_for("clicks", "api-1", 99)) == 0

    rotated = await telemetry.swap_all_pending("api-1", 1)
    assert len(rotated) == 4
    assert await redis_client.ttl(INFLIGHT_KEYS_SET) == -1
    for key in rotated:
        assert await redis_client.ttl(key) == -1
    for key in pending_keys:
        assert await redis_client.exists(key) == 0


async def test_record_redirect_logs_warning_and_never_raises_on_redis_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("INFO")
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)
    telemetry = RedisTelemetryRepository(redis_client, scripts)

    broken_pipe = redis_client.pipeline(transaction=False)
    broken_pipe.execute = AsyncMock(side_effect=RedisConnectionError("redis down"))  # type: ignore[method-assign]
    redis_client.pipeline = MagicMock(return_value=broken_pipe)  # type: ignore[method-assign]

    await telemetry.record_redirect("codeErr", "HIT", 1700000000.0)

    logs = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]
    assert any(
        entry.get("event") == "telemetry_record_failed" and entry.get("short_code") == "codeErr"
        for entry in logs
    )


async def test_read_inflight_and_pending_counts_sums_monotonically_across_rotations() -> None:
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)
    telemetry = RedisTelemetryRepository(redis_client, scripts)

    await telemetry.record_redirect("mono1", "HIT", 1700000100.0)
    await telemetry.swap_all_pending("api-1", 1)

    await telemetry.record_redirect("mono1", "MISS", 1700000200.0)
    await telemetry.swap_all_pending("api-2", 1)

    await telemetry.record_redirect("mono1", "HIT", 1700000150.0)

    combined = await telemetry.read_inflight_and_pending_counts("mono1")
    assert combined == PendingTelemetry(
        clicks=3,
        hits=2,
        misses=1,
        last_accessed_at=datetime.fromtimestamp(1700000200.0, tz=UTC),
    )

    empty = await telemetry.read_inflight_and_pending_counts("unknown")
    assert empty == PendingTelemetry()


async def test_drain_inflight_sorts_chunks_and_preserves_inflight_on_pg_failure() -> None:
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)
    telemetry = RedisTelemetryRepository(redis_client, scripts)
    url_repo = InMemoryUrlRepository()

    codes = ["zzz", "mmm", "aaa", "bbb", "ccc"]
    for idx, code in enumerate(codes, start=1):
        await _seed_url(url_repo, idx, code)
        await telemetry.record_redirect(code, "HIT" if idx % 2 == 0 else "MISS", 1700000000.0 + idx)

    await telemetry.record_redirect("aaa", "HIT", 1700000999.0)
    await telemetry.swap_all_pending("api-1", 1)

    # First drain fails on PG -> inflight keys remain intact in Redis
    async def failing_flush(
        items: Sequence[tuple[str, int, int, int, datetime | None]],
        batch_size: int = 500,
    ) -> int:
        raise ServiceUnavailableError("pg down")

    with pytest.raises(ServiceUnavailableError):
        await telemetry.drain_inflight(failing_flush, batch_size=2)

    inflight_members = await redis_client.smembers(INFLIGHT_KEYS_SET)
    assert len(inflight_members) == 4
    for key in inflight_members:
        assert await redis_client.exists(key) == 1
        assert await redis_client.ttl(key) == -1

    # Next flush recovers cleanly, sorted lexicographically, chunked by batch_size=2
    flushed = await telemetry.drain_inflight(url_repo.flush_stats_batch, batch_size=2)
    assert flushed == 5
    assert [len(batch) for batch in url_repo.flush_calls] == [2, 2, 1]
    assert [item[0] for batch in url_repo.flush_calls for item in batch] == [
        "aaa",
        "bbb",
        "ccc",
        "mmm",
        "zzz",
    ]
    assert await redis_client.smembers(INFLIGHT_KEYS_SET) == set()
    for key in inflight_members:
        assert await redis_client.exists(key) == 0

    rec_aaa = await url_repo.get_by_short_code("aaa")
    assert rec_aaa is not None
    assert rec_aaa.click_count == 2
    assert rec_aaa.cache_hits == 1
    assert rec_aaa.cache_misses == 1
    assert rec_aaa.last_accessed_at == datetime.fromtimestamp(1700000999.0, tz=UTC)

    # Subsequent drain with empty inflight set is a no-op
    assert await telemetry.drain_inflight(url_repo.flush_stats_batch, batch_size=2) == 0


async def test_drain_inflight_skips_when_distributed_lock_held() -> None:
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)
    telemetry_1 = RedisTelemetryRepository(redis_client, scripts)
    telemetry_2 = RedisTelemetryRepository(redis_client, scripts)
    url_repo = InMemoryUrlRepository()
    await _seed_url(url_repo, 1, "lock1")

    await telemetry_1.record_redirect("lock1", "HIT", 1700000100.0)
    await telemetry_1.swap_all_pending("api-1", 1)

    entered_flush = asyncio.Event()
    release_flush = asyncio.Event()
    orig_flush = url_repo.flush_stats_batch

    async def gated_flush(
        items: Sequence[tuple[str, int, int, int, datetime | None]],
        batch_size: int = 500,
    ) -> int:
        entered_flush.set()
        await release_flush.wait()
        return await orig_flush(items, batch_size=batch_size)

    task_1 = asyncio.create_task(telemetry_1.drain_inflight(gated_flush))
    await entered_flush.wait()

    assert await redis_client.exists(FLUSH_LOCK_KEY) == 1
    # Concurrent replica sees lock:stats:flush held and skips without double-counting.
    assert await telemetry_2.drain_inflight(url_repo.flush_stats_batch) == 0

    release_flush.set()
    assert await task_1 == 1
    assert await redis_client.exists(FLUSH_LOCK_KEY) == 0

    rec = await url_repo.get_by_short_code("lock1")
    assert rec is not None
    assert rec.click_count == 1
    assert rec.cache_hits == 1


async def test_restarted_worker_preserves_and_drains_orphaned_inflight_keys() -> None:
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)
    telemetry = RedisTelemetryRepository(redis_client, scripts)
    url_repo = InMemoryUrlRepository()
    await _seed_url(url_repo, 1, "orph1")

    cfg = _make_settings(replica_id="api-restart-1")
    worker_1 = ClickFlushWorker(telemetry, url_repo, cfg)

    # Simulate pre-restart flush failure leaving orphaned inflight keys from worker_1.
    await telemetry.record_redirect("orph1", "HIT", 1700000100.0)
    await telemetry.record_redirect("orph1", "MISS", 1700000200.0)
    orig_flush = url_repo.flush_stats_batch
    url_repo.flush_stats_batch = AsyncMock(  # type: ignore[method-assign]
        side_effect=ServiceUnavailableError("pg outage before crash")
    )
    with pytest.raises(ServiceUnavailableError):
        await worker_1.flush_once()

    # Also simulate a legacy seq=1 orphaned key that could collide with _seq=1 on restart.
    legacy_orphan = inflight_key_for("clicks", "api-restart-1", 1)
    await redis_client.hset(legacy_orphan, "orph1", "1")
    await redis_client.sadd(INFLIGHT_KEYS_SET, legacy_orphan)

    # Direct swap_pending RENAMENX must refuse to overwrite an existing inflight key.
    await redis_client.hset(CLICKS_PENDING_KEY, "orph1", "1")
    assert await scripts.swap_pending(CLICKS_PENDING_KEY, legacy_orphan, INFLIGHT_KEYS_SET) is False
    assert await redis_client.hget(legacy_orphan, "orph1") == "1"
    await redis_client.delete(CLICKS_PENDING_KEY)

    # Restarted worker has the same replica_id and fresh _seq=0, but never overwrites orphans.
    url_repo.flush_stats_batch = orig_flush  # type: ignore[method-assign]
    worker_2 = ClickFlushWorker(telemetry, url_repo, cfg)
    await telemetry.record_redirect("orph1", "HIT", 1700000300.0)
    await telemetry.record_redirect("orph1", "HIT", 1700000400.0)
    await worker_2.flush_once()

    rec = await url_repo.get_by_short_code("orph1")
    assert rec is not None
    assert rec.click_count == 5
    assert rec.cache_hits == 3
    assert rec.cache_misses == 1
    assert await redis_client.smembers(INFLIGHT_KEYS_SET) == set()


async def test_multi_chunk_pg_flush_failure_rolls_back_and_recovers_without_double_count() -> None:
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)
    telemetry = RedisTelemetryRepository(redis_client, scripts)
    url_repo = InMemoryUrlRepository()

    codes = ["c1", "c2", "c3"]
    for idx, code in enumerate(codes, start=1):
        await _seed_url(url_repo, idx, code)
        await telemetry.record_redirect(code, "HIT", 1700000000.0 + idx)

    await telemetry.swap_all_pending("api-1", 1)

    # Simulate chunk 2 failing after chunk 1 is staged (batch_size=2 -> 2 chunks).
    async def fail_chunk_two(
        chunk: list[tuple[str, int, int, int, datetime | None]],
        chunk_idx: int,
    ) -> None:
        if chunk_idx == 1:
            raise ServiceUnavailableError("chunk 2 failed")

    url_repo.before_flush_chunk = fail_chunk_two
    with pytest.raises(ServiceUnavailableError):
        await telemetry.drain_inflight(url_repo.flush_stats_batch, batch_size=2)

    # Chunk 1 must NOT be committed and inflight keys must remain intact.
    for code in codes:
        rec = await url_repo.get_by_short_code(code)
        assert rec is not None
        assert rec.click_count == 0
    assert url_repo.flush_calls == []
    assert len(await redis_client.smembers(INFLIGHT_KEYS_SET)) == 3

    # Retry succeeds atomically across all chunks with zero double-counting.
    url_repo.before_flush_chunk = None
    flushed = await telemetry.drain_inflight(url_repo.flush_stats_batch, batch_size=2)
    assert flushed == 3
    assert [len(batch) for batch in url_repo.flush_calls] == [2, 1]
    for code in codes:
        rec = await url_repo.get_by_short_code(code)
        assert rec is not None
        assert rec.click_count == 1
    assert await redis_client.smembers(INFLIGHT_KEYS_SET) == set()

    # Verify PostgresUrlRepository runs all chunks inside a single conn.transaction().
    conn = AsyncMock()
    conn.execute = AsyncMock(side_effect=["UPDATE 2", asyncpg.PostgresConnectionError("chunk 2")])
    tx_cm = MagicMock()
    tx_cm.__aenter__ = AsyncMock(return_value=None)
    tx_cm.__aexit__ = AsyncMock(return_value=False)
    conn.transaction = MagicMock(return_value=tx_cm)
    acquire_cm = MagicMock()
    acquire_cm.__aenter__ = AsyncMock(return_value=conn)
    acquire_cm.__aexit__ = AsyncMock(return_value=None)
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=acquire_cm)

    pg_repo = PostgresUrlRepository(pool)
    ts = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    with pytest.raises(ServiceUnavailableError):
        await pg_repo.flush_stats_batch(
            [("c3", 1, 1, 0, ts), ("c1", 1, 1, 0, ts), ("c2", 1, 1, 0, ts)],
            batch_size=2,
        )
    conn.transaction.assert_called_once()
    assert conn.execute.await_count == 2
    assert tx_cm.__aexit__.await_args is not None
    assert isinstance(tx_cm.__aexit__.await_args.args[1], asyncpg.PostgresConnectionError)


async def test_postgres_flush_stats_batch_sorts_and_maps_transient_errors() -> None:
    conn = AsyncMock()
    conn.execute = AsyncMock(return_value="UPDATE 2")
    tx_cm = MagicMock()
    tx_cm.__aenter__ = AsyncMock(return_value=None)
    tx_cm.__aexit__ = AsyncMock(return_value=None)
    conn.transaction = MagicMock(return_value=tx_cm)

    acquire_cm = MagicMock()
    acquire_cm.__aenter__ = AsyncMock(return_value=conn)
    acquire_cm.__aexit__ = AsyncMock(return_value=None)

    pool = MagicMock()
    pool.acquire = MagicMock(return_value=acquire_cm)

    repo = PostgresUrlRepository(pool)
    assert await repo.flush_stats_batch([]) == 0
    pool.acquire.assert_not_called()

    ts1 = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)
    ts2 = datetime(2026, 12, 25, 11, 0, tzinfo=UTC)
    updated = await repo.flush_stats_batch(
        [
            ("zeta", 5, 4, 1, ts2),
            ("alpha", 2, 1, 1, ts1),
        ]
    )
    assert updated == 2
    sql_arg, codes_arg, clicks_arg, hits_arg, misses_arg, ts_arg = conn.execute.call_args.args
    assert "unnest(" in sql_arg
    assert "GREATEST(u.last_accessed_at, d.last_access)" in sql_arg
    assert codes_arg == ["alpha", "zeta"]
    assert clicks_arg == [2, 5]
    assert hits_arg == [1, 4]
    assert misses_arg == [1, 1]
    assert ts_arg == [ts1, ts2]

    conn.execute = AsyncMock(side_effect=asyncpg.PostgresConnectionError("pg gone"))
    with pytest.raises(ServiceUnavailableError):
        await repo.flush_stats_batch([("alpha", 1, 1, 0, ts1)])


async def test_click_flush_worker_periodic_resilience_and_shutdown_flush(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("INFO")
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)
    telemetry = RedisTelemetryRepository(redis_client, scripts)
    url_repo = InMemoryUrlRepository()
    await _seed_url(url_repo, 1, "work1")

    cfg = _make_settings(
        click_flush_interval_seconds=0.02,
        click_flush_batch_size=10,
        click_flush_timeout_seconds=1.0,
    )
    worker = ClickFlushWorker(telemetry, url_repo, cfg)

    orig_flush = url_repo.flush_stats_batch
    attempts = 0
    two_attempts = asyncio.Event()

    async def flaky_flush(
        items: Sequence[tuple[str, int, int, int, datetime | None]],
        batch_size: int = 500,
    ) -> int:
        nonlocal attempts
        attempts += 1
        if attempts >= 2:
            two_attempts.set()
        if attempts == 1:
            raise ServiceUnavailableError("temporary pg outage")
        return await orig_flush(items, batch_size=batch_size)

    url_repo.flush_stats_batch = flaky_flush  # type: ignore[method-assign]

    await telemetry.record_redirect("work1", "HIT", 1700000001.0)
    worker.start()

    # Wait until at least 2 periodic ticks occur (1st fails, 2nd succeeds)
    await asyncio.wait_for(two_attempts.wait(), timeout=1.0)
    assert attempts >= 2

    # Record another click right before stop() to verify final shutdown flush
    await telemetry.record_redirect("work1", "MISS", 1700000500.0)
    await worker.stop()

    rec = await url_repo.get_by_short_code("work1")
    assert rec is not None
    assert rec.click_count == 2
    assert rec.cache_hits == 1
    assert rec.cache_misses == 1
    assert rec.last_accessed_at == datetime.fromtimestamp(1700000500.0, tz=UTC)
    assert await redis_client.smembers(INFLIGHT_KEYS_SET) == set()
    assert await redis_client.exists(CLICKS_PENDING_KEY) == 0

    logs = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]
    assert any(entry.get("event") == "click_flush_failed" for entry in logs)


async def test_click_flush_worker_stop_survives_timeout_and_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("INFO")
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)
    telemetry = RedisTelemetryRepository(redis_client, scripts)
    url_repo = InMemoryUrlRepository()
    await _seed_url(url_repo, 1, "slow1")

    cfg = _make_settings(
        click_flush_interval_seconds=10.0,
        click_flush_timeout_seconds=0.05,
    )
    worker = ClickFlushWorker(telemetry, url_repo, cfg)
    worker.start()

    await telemetry.record_redirect("slow1", "HIT", 1700000001.0)

    async def slow_flush(
        items: Sequence[tuple[str, int, int, int, datetime | None]],
        batch_size: int = 500,
    ) -> int:
        await asyncio.sleep(timedelta(seconds=1).total_seconds())
        return len(items)

    url_repo.flush_stats_batch = slow_flush  # type: ignore[method-assign]
    await worker.stop()

    logs = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]
    assert any(entry.get("event") == "click_flush_shutdown_timeout" for entry in logs)
