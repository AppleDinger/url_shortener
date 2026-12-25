"""Unit tests for StatsService aggregation, expiry readability, and Redis fallback."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.logging import configure_logging
from app.domain.base62 import FIRST_AUTO_ID
from app.domain.exceptions import NotFoundError, ServiceUnavailableError
from app.domain.models import PendingTelemetry
from app.repositories.redis_scripts import RedisScripts
from app.repositories.telemetry import RedisTelemetryRepository
from app.services.stats_service import StatsService
from tests.fakes import InMemoryUrlRepository


async def test_stats_service_rejects_invalid_slug_without_touching_repos() -> None:
    url_repo = InMemoryUrlRepository()
    url_repo.get_by_short_code = AsyncMock(side_effect=AssertionError("DB should not be called"))  # type: ignore[method-assign]
    telemetry_repo = AsyncMock()
    service = StatsService(url_repo, telemetry_repo=telemetry_repo)

    for bad_slug in ("ab", "bad!slug", "too_long_" + "a" * 30, "abc\n"):
        with pytest.raises(NotFoundError, match="Short URL not found"):
            await service.get_stats(bad_slug)

    url_repo.get_by_short_code.assert_not_called()
    telemetry_repo.read_inflight_and_pending_counts.assert_not_called()


async def test_stats_service_missing_record_raises_not_found() -> None:
    url_repo = InMemoryUrlRepository()
    telemetry_repo = AsyncMock()
    service = StatsService(url_repo, telemetry_repo=telemetry_repo)

    with pytest.raises(NotFoundError, match="Short URL not found"):
        await service.get_stats("missing1")

    telemetry_repo.read_inflight_and_pending_counts.assert_not_called()


async def test_stats_service_merges_pg_pending_inflight_and_computes_ratio() -> None:
    url_repo = InMemoryUrlRepository()
    now = datetime.now(UTC)
    db_access = now - timedelta(minutes=2)
    record = await url_repo.insert_url(
        id=1,
        short_code="stat-ok",
        long_url="https://example.com/stat-ok",
        is_custom_alias=True,
        created_at=now - timedelta(hours=1),
        expires_at=now + timedelta(hours=1),
    )
    url_repo.records_by_code["stat-ok"] = replace(
        record,
        click_count=5,
        cache_hits=3,
        cache_misses=2,
        last_accessed_at=db_access,
    )

    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)
    telemetry_repo = RedisTelemetryRepository(redis_client, scripts)

    t_inflight = (now - timedelta(seconds=20)).timestamp()
    t_pending = (now - timedelta(seconds=5)).timestamp()
    await telemetry_repo.record_redirect("stat-ok", "HIT", t_inflight)
    await telemetry_repo.record_redirect("stat-ok", "MISS", t_inflight)
    await telemetry_repo.swap_all_pending("api-1", 1)
    await telemetry_repo.record_redirect("stat-ok", "HIT", t_pending)

    service = StatsService(url_repo, telemetry_repo=telemetry_repo)
    snapshot = await service.get_stats("stat-ok")

    assert snapshot.short_code == "stat-ok"
    assert snapshot.long_url == "https://example.com/stat-ok"
    assert snapshot.is_custom_alias is True
    assert snapshot.total_clicks == 8
    assert snapshot.cache_hits == 5
    assert snapshot.cache_misses == 3
    assert snapshot.cache_hit_ratio == round(5 / 8, 4)
    assert snapshot.is_expired is False
    assert snapshot.last_accessed_at == datetime.fromtimestamp(float(f"{t_pending:.6f}"), tz=UTC)


async def test_stats_service_zero_lookups_returns_zero_hit_ratio_and_expired_link_readable() -> (
    None
):
    url_repo = InMemoryUrlRepository()
    now = datetime.now(UTC)
    expired_at = now - timedelta(seconds=10)
    await url_repo.insert_url(
        id=2,
        short_code="exp-stat",
        long_url="https://example.com/expired",
        is_custom_alias=True,
        created_at=now - timedelta(hours=2),
        expires_at=expired_at,
    )

    service = StatsService(url_repo, telemetry_repo=None)
    snapshot = await service.get_stats("exp-stat")

    assert snapshot.total_clicks == 0
    assert snapshot.cache_hits == 0
    assert snapshot.cache_misses == 0
    assert snapshot.cache_hit_ratio == 0.0
    assert snapshot.last_accessed_at is None
    assert snapshot.expires_at == expired_at
    assert snapshot.is_expired is True


async def test_stats_service_normalizes_naive_last_accessed_timestamps_to_utc() -> None:
    url_repo = InMemoryUrlRepository()
    now = datetime.now(UTC)
    naive_db_ts = datetime(2026, 12, 25, 10, 0, 0)
    aware_pending_ts = datetime(2026, 12, 25, 10, 5, 0, tzinfo=UTC)

    record = await url_repo.insert_url(
        id=3,
        short_code="tz-norm",
        long_url="https://example.com/tz",
        is_custom_alias=True,
        created_at=now - timedelta(days=1),
        expires_at=None,
    )
    url_repo.records_by_code["tz-norm"] = replace(
        record,
        click_count=2,
        cache_hits=2,
        last_accessed_at=naive_db_ts,
    )

    telemetry_repo = AsyncMock()
    telemetry_repo.read_inflight_and_pending_counts = AsyncMock(
        return_value=PendingTelemetry(
            clicks=1,
            hits=1,
            misses=0,
            last_accessed_at=aware_pending_ts,
        )
    )

    service = StatsService(url_repo, telemetry_repo=telemetry_repo)
    snapshot = await service.get_stats("tz-norm")

    assert snapshot.total_clicks == 3
    assert snapshot.cache_hits == 3
    assert snapshot.cache_hit_ratio == 1.0
    assert snapshot.last_accessed_at == aware_pending_ts


@pytest.mark.parametrize(
    "exc",
    [
        RedisConnectionError("redis down"),
        ServiceUnavailableError("Telemetry store is unavailable"),
    ],
)
async def test_stats_service_falls_back_to_pg_with_warning_when_redis_fails(
    exc: Exception,
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("INFO")
    url_repo = InMemoryUrlRepository()
    now = datetime.now(UTC)
    db_access = now - timedelta(minutes=5)
    record = await url_repo.insert_url(
        id=FIRST_AUTO_ID,
        short_code="fb-stat",
        long_url="https://example.com/fallback",
        is_custom_alias=False,
        created_at=now - timedelta(hours=3),
        expires_at=None,
    )
    url_repo.records_by_code["fb-stat"] = replace(
        record,
        click_count=12,
        cache_hits=9,
        cache_misses=3,
        last_accessed_at=db_access,
    )

    telemetry_repo = AsyncMock()
    telemetry_repo.read_inflight_and_pending_counts = AsyncMock(side_effect=exc)

    service = StatsService(url_repo, telemetry_repo=telemetry_repo)
    snapshot = await service.get_stats("fb-stat")

    assert snapshot.total_clicks == 12
    assert snapshot.cache_hits == 9
    assert snapshot.cache_misses == 3
    assert snapshot.cache_hit_ratio == 0.75
    assert snapshot.last_accessed_at == db_access

    logs = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]
    assert any(
        entry.get("event") == "stats_redis_fallback" and entry.get("short_code") == "fb-stat"
        for entry in logs
    )
