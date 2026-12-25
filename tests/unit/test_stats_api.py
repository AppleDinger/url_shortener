"""In-process ASGI contract tests for GET /api/v1/stats/{short_code} and telemetry lifecycle."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import fakeredis.aioredis
import httpx
import pytest
from asgi_lifespan import LifespanManager
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.config import Settings
from app.domain.exceptions import ServiceUnavailableError
from app.main import create_app
from app.repositories.cache import RedisCacheRepository, url_cache_key
from app.repositories.redis_scripts import RedisScripts
from app.repositories.telemetry import (
    CLICKS_PENDING_KEY,
    HITS_PENDING_KEY,
    INFLIGHT_KEYS_SET,
    LAST_ACCESS_PENDING_KEY,
    MISSES_PENDING_KEY,
    RedisTelemetryRepository,
)
from tests.fakes import InMemoryUrlRepository


def _build_test_app(
    *,
    settings: Settings | None = None,
    url_repo: InMemoryUrlRepository | None = None,
    redis_client: fakeredis.aioredis.FakeRedis | None = None,
    cache_repo: RedisCacheRepository | None = None,
):
    cfg = settings or Settings(
        _env_file=None,
        replica_id="api-stats-1",
        base_url="http://localhost:8080",
        id_block_size=10,
        id_recovery_margin=100,
        click_flush_interval_seconds=60.0,
        click_flush_batch_size=500,
        click_flush_timeout_seconds=5.0,
    )
    resolved_url_repo = url_repo or InMemoryUrlRepository()
    resolved_redis = redis_client or fakeredis.aioredis.FakeRedis(decode_responses=True)
    resolved_cache_repo = cache_repo or RedisCacheRepository(
        resolved_redis,
        RedisScripts(resolved_redis),
    )

    async def healthy_probe() -> bool:
        return True

    app = create_app(
        cfg,
        url_repo=resolved_url_repo,
        cache_repo=resolved_cache_repo,
        pg_probe=healthy_probe,
        redis_probe=healthy_probe,
    )
    return app, resolved_url_repo, resolved_cache_repo, resolved_redis


def _assert_plain_json_error(response: httpx.Response, expected_error: str) -> None:
    content_type = response.headers.get("content-type", "")
    assert "application/json" in content_type.lower()
    assert "application/problem+json" not in content_type.lower()
    for header_name in response.headers:
        assert not header_name.lower().startswith("ratelimit")
    body = response.json()
    assert body["error"] == expected_error
    assert isinstance(body["detail"], str) and body["detail"]
    assert isinstance(body["request_id"], str) and body["request_id"]


async def test_stats_end_to_end_hit_miss_bypass_301_302_and_no_ttl_invariant() -> None:
    app, _, cache_repo, redis_client = _build_test_app()
    orig_get_entry = cache_repo.get_url_entry

    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
            follow_redirects=False,
        ) as client,
    ):
        created = await client.post(
            "/api/v1/shorten",
            json={"long_url": "https://example.com/telemetry", "custom_alias": "stat-e2e"},
        )
        assert created.status_code == 201

        # 1. Warm HIT (302)
        r1 = await client.get("/stat-e2e")
        assert r1.status_code == 302
        assert r1.headers["X-Cache"] == "HIT"

        # 2. Warm HIT (301 override)
        r2 = await client.get("/stat-e2e?redirect=301")
        assert r2.status_code == 301
        assert r2.headers["X-Cache"] == "HIT"

        # 3. Cold MISS
        await redis_client.delete(url_cache_key("stat-e2e"))
        r3 = await client.get("/stat-e2e")
        assert r3.status_code == 302
        assert r3.headers["X-Cache"] == "MISS"

        # 4. Redis BYPASS
        cache_repo.get_url_entry = AsyncMock(side_effect=RedisConnectionError("down"))  # type: ignore[method-assign]
        r4 = await client.get("/stat-e2e?redirect=301")
        assert r4.status_code == 301
        assert r4.headers["X-Cache"] == "BYPASS"
        cache_repo.get_url_entry = orig_get_entry  # type: ignore[method-assign]

        # Assert NO-TTL on all {stats}:* pending keys before flush.
        pending_keys = await redis_client.keys("{stats}:*")
        assert {
            CLICKS_PENDING_KEY,
            HITS_PENDING_KEY,
            MISSES_PENDING_KEY,
            LAST_ACCESS_PENDING_KEY,
        } <= set(pending_keys)
        for key in pending_keys:
            assert await redis_client.ttl(key) == -1

        stats_resp = await client.get("/api/v1/stats/stat-e2e")
        assert stats_resp.status_code == 200
        assert stats_resp.headers["Cache-Control"] == "no-store"
        body = stats_resp.json()
        assert body["short_code"] == "stat-e2e"
        assert body["long_url"] == "https://example.com/telemetry"
        assert body["is_custom_alias"] is True
        assert body["total_clicks"] == 4
        assert body["cache_hits"] == 2
        assert body["cache_misses"] == 2
        assert body["cache_hit_ratio"] == 0.5
        assert body["is_expired"] is False
        assert body["last_accessed_at"] is not None

        # Verify OpenAPI mounts /api/v1/stats/{short_code} alongside fixed routes.
        openapi = await client.get("/openapi.json")
        assert openapi.status_code == 200
        assert "/api/v1/stats/{short_code}" in openapi.json()["paths"]


async def test_404_and_410_probes_allocate_zero_stats_keys() -> None:
    app, _, _, redis_client = _build_test_app(
        settings=Settings(
            _env_file=None,
            replica_id="api-stats-1",
            base_url="http://localhost:8080",
            min_ttl_seconds=1,
            click_flush_interval_seconds=60.0,
        )
    )

    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
            follow_redirects=False,
        ) as client,
    ):
        # 404 MISS, 404 NEG-HIT, 404 invalid slug
        assert (await client.get("/no-such-1")).status_code == 404
        assert (await client.get("/no-such-1")).status_code == 404
        assert (await client.get("/ab")).status_code == 404

        # Create short-lived link, let it expire before any active redirect
        # so zero {stats}:* keys are allocated.
        created = await client.post(
            "/api/v1/shorten",
            json={
                "long_url": "https://example.com/exp-zero",
                "custom_alias": "exp-zero",
                "ttl_seconds": 1,
            },
        )
        assert created.status_code == 201
        await asyncio.sleep(1.1)

        # 410 MISS and 410 EXPIRED-HIT
        g1 = await client.get("/exp-zero")
        assert g1.status_code == 410
        g2 = await client.get("/exp-zero")
        assert g2.status_code == 410

        assert await redis_client.keys("{stats}:*") == []


async def test_stats_readable_after_expiration_and_404_for_unknown_or_invalid() -> None:
    app, _, _, _ = _build_test_app(
        settings=Settings(
            _env_file=None,
            replica_id="api-stats-1",
            base_url="http://localhost:8080",
            min_ttl_seconds=1,
            click_flush_interval_seconds=60.0,
        )
    )

    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
            follow_redirects=False,
        ) as client,
    ):
        created = await client.post(
            "/api/v1/shorten",
            json={
                "long_url": "https://example.com/ephemeral",
                "custom_alias": "exp-read",
                "ttl_seconds": 1,
            },
        )
        assert created.status_code == 201

        assert (await client.get("/exp-read")).status_code == 302
        await asyncio.sleep(1.1)
        assert (await client.get("/exp-read")).status_code == 410

        stats_resp = await client.get("/api/v1/stats/exp-read")
        assert stats_resp.status_code == 200
        body = stats_resp.json()
        assert body["short_code"] == "exp-read"
        assert body["total_clicks"] == 1
        assert body["cache_hits"] == 1
        assert body["cache_misses"] == 0
        assert body["is_expired"] is True

        for missing_path in (
            "/api/v1/stats/unknown1",
            "/api/v1/stats/ab",
            "/api/v1/stats/bad!slug",
        ):
            err_resp = await client.get(missing_path)
            assert err_resp.status_code == 404
            _assert_plain_json_error(err_resp, "not_found")


async def test_monotonic_stats_during_mid_flush_swap_pending_and_concurrent_redirects() -> None:
    url_repo = InMemoryUrlRepository()
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    app, _, _, _ = _build_test_app(url_repo=url_repo, redis_client=redis_client)

    flush_entered = asyncio.Event()
    allow_flush_commit = asyncio.Event()
    orig_flush = url_repo.flush_stats_batch

    async def blocking_flush(items, batch_size=500):
        flush_entered.set()
        await allow_flush_commit.wait()
        return await orig_flush(items, batch_size=batch_size)

    url_repo.flush_stats_batch = blocking_flush  # type: ignore[method-assign]

    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
            follow_redirects=False,
        ) as client,
    ):
        created = await client.post(
            "/api/v1/shorten",
            json={"long_url": "https://example.com/mono", "custom_alias": "mono-1"},
        )
        assert created.status_code == 201

        for _ in range(3):
            assert (await client.get("/mono-1")).status_code == 302

        observed_totals: list[int] = []
        observed_totals.append((await client.get("/api/v1/stats/mono-1")).json()["total_clicks"])
        assert observed_totals[-1] == 3

        # Start flush_once() -> swaps pending to inflight, then blocks inside PG flush_stats_batch.
        worker = app.state.click_flush_worker
        flush_task = asyncio.create_task(worker.flush_once())
        await flush_entered.wait()

        # Verify NO-TTL on inflight keys and inflight set while mid-flush.
        inflight_keys = await redis_client.keys("{stats}:*")
        assert INFLIGHT_KEYS_SET in inflight_keys
        assert any(":inflight:" in key for key in inflight_keys)
        for key in inflight_keys:
            assert await redis_client.ttl(key) == -1

        # Mid-flush before any new clicks: must still read 3 (never dip to 0!).
        observed_totals.append((await client.get("/api/v1/stats/mono-1")).json()["total_clicks"])
        assert observed_totals[-1] == 3

        # Fire concurrent redirects into fresh pending hashes while inflight is still un-drained.
        concurrent_gets = await asyncio.gather(*(client.get("/mono-1") for _ in range(4)))
        assert all(resp.status_code == 302 for resp in concurrent_gets)

        observed_totals.append((await client.get("/api/v1/stats/mono-1")).json()["total_clicks"])
        assert observed_totals[-1] == 7

        # Release PG flush commit and wait for inflight drain completion.
        allow_flush_commit.set()
        assert await flush_task == 1

        observed_totals.append((await client.get("/api/v1/stats/mono-1")).json()["total_clicks"])
        assert observed_totals[-1] == 7
        assert url_repo.records_by_code["mono-1"].click_count == 3

        # Final flush persists the remaining 4 pending clicks.
        url_repo.flush_stats_batch = orig_flush  # type: ignore[method-assign]
        assert await worker.flush_once() == 1
        assert url_repo.records_by_code["mono-1"].click_count == 7
        assert (await client.get("/api/v1/stats/mono-1")).json()["total_clicks"] == 7

        assert observed_totals == sorted(observed_totals)


async def test_pg_failure_during_flush_preserves_inflight_and_recovers_without_double_count() -> (
    None
):
    url_repo = InMemoryUrlRepository()
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    app, _, _, _ = _build_test_app(url_repo=url_repo, redis_client=redis_client)

    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
            follow_redirects=False,
        ) as client,
    ):
        await client.post(
            "/api/v1/shorten",
            json={"long_url": "https://example.com/recover", "custom_alias": "rec-1"},
        )
        for _ in range(5):
            assert (await client.get("/rec-1")).status_code == 302

        orig_flush = url_repo.flush_stats_batch
        url_repo.flush_stats_batch = AsyncMock(  # type: ignore[method-assign]
            side_effect=ServiceUnavailableError("pg transient outage")
        )
        worker = app.state.click_flush_worker

        with pytest.raises(ServiceUnavailableError):
            await worker.flush_once()

        # Inflight keys remain registered and readable via stats endpoint.
        assert await redis_client.scard(INFLIGHT_KEYS_SET) > 0
        assert (await client.get("/api/v1/stats/rec-1")).json()["total_clicks"] == 5

        # Additional click arrives before recovery flush.
        assert (await client.get("/rec-1")).status_code == 302

        # Restore PG and retry flush: recovers all 6 clicks exactly once.
        url_repo.flush_stats_batch = orig_flush  # type: ignore[method-assign]
        flushed = await worker.flush_once()
        assert flushed == 1
        assert await redis_client.scard(INFLIGHT_KEYS_SET) == 0
        assert url_repo.records_by_code["rec-1"].click_count == 6
        assert (await client.get("/api/v1/stats/rec-1")).json()["total_clicks"] == 6


async def test_multi_replica_flush_sorts_short_codes_lexicographically() -> None:
    url_repo = InMemoryUrlRepository()
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)
    telemetry_replica_2 = RedisTelemetryRepository(redis_client, scripts)
    app, _, _, _ = _build_test_app(url_repo=url_repo, redis_client=redis_client)

    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
            follow_redirects=False,
        ) as client,
    ):
        for alias in ("zzz-link", "aaa-link", "mmm-link"):
            resp = await client.post(
                "/api/v1/shorten",
                json={"long_url": f"https://example.com/{alias}", "custom_alias": alias},
            )
            assert resp.status_code == 201

        assert (await client.get("/zzz-link")).status_code == 302
        assert (await client.get("/aaa-link")).status_code == 302
        assert (await client.get("/mmm-link")).status_code == 302

        # Rotate replica-1's pending into inflight, then record replica-2 traffic & rotate.
        worker = app.state.click_flush_worker
        telemetry_replica_1 = worker._telemetry_repo
        await telemetry_replica_1.swap_all_pending("api-stats-1", 1)

        ts = datetime.now(UTC).timestamp()
        await telemetry_replica_2.record_redirect("mmm-link", "MISS", ts)
        await telemetry_replica_2.record_redirect("aaa-link", "HIT", ts)
        await telemetry_replica_2.swap_all_pending("api-stats-2", 1)

        flushed = await worker.flush_once()
        assert flushed == 3

    last_batch = url_repo.flush_calls[-1]
    assert [item[0] for item in last_batch] == ["aaa-link", "mmm-link", "zzz-link"]
    assert url_repo.records_by_code["aaa-link"].click_count == 2
    assert url_repo.records_by_code["mmm-link"].click_count == 2
    assert url_repo.records_by_code["zzz-link"].click_count == 1


async def test_lifespan_shutdown_flushes_pending_clicks_before_closing_pools() -> None:
    events: list[str] = []
    url_repo = InMemoryUrlRepository()
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)

    orig_aclose = redis_client.aclose

    async def tracked_aclose() -> None:
        events.append("redis_aclose")
        await orig_aclose()

    redis_client.aclose = tracked_aclose  # type: ignore[method-assign]

    fake_pg_pool = MagicMock()

    async def tracked_pg_close() -> None:
        events.append("pg_close")

    fake_pg_pool.close = AsyncMock(side_effect=tracked_pg_close)
    fake_pg_pool.fetchval = AsyncMock(return_value=1)

    orig_flush = url_repo.flush_stats_batch

    async def tracked_flush(items, batch_size=500):
        events.append(f"pg_flush:{len(items)}")
        return await orig_flush(items, batch_size=batch_size)

    url_repo.flush_stats_batch = tracked_flush  # type: ignore[method-assign]

    cfg = Settings(
        _env_file=None,
        replica_id="api-shutdown-1",
        base_url="http://localhost:8080",
        id_block_size=10,
        id_recovery_margin=100,
        click_flush_interval_seconds=60.0,
        click_flush_timeout_seconds=5.0,
    )

    with (
        patch("app.main.create_pg_pool", AsyncMock(return_value=fake_pg_pool)),
        patch("app.main.PostgresUrlRepository", return_value=url_repo),
        patch("app.main.create_redis_client", return_value=redis_client),
    ):
        app = create_app(cfg)
        async with (
            LifespanManager(app) as manager,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app),
                base_url="http://test",
                follow_redirects=False,
            ) as client,
        ):
            created = await client.post(
                "/api/v1/shorten",
                json={"long_url": "https://example.com/shutdown", "custom_alias": "shut-1"},
            )
            assert created.status_code == 201
            assert (await client.get("/shut-1")).status_code == 302
            assert (await client.get("/shut-1")).status_code == 302
            assert url_repo.records_by_code["shut-1"].click_count == 0

    assert url_repo.records_by_code["shut-1"].click_count == 2
    assert events == ["pg_flush:1", "redis_aclose", "pg_close"]
