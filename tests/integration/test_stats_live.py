"""Guarded live PostgreSQL + Redis end-to-end click telemetry and stats integration tests."""

from __future__ import annotations

import asyncio
import os
import uuid

import asyncpg
import httpx
import pytest
from asgi_lifespan import LifespanManager
from redis.asyncio import from_url as redis_from_url

from app.core.config import Settings
from app.main import create_app
from app.migrate import run_migrations
from app.repositories.cache import url_cache_key
from app.repositories.telemetry import INFLIGHT_KEYS_SET

_DB_URL = os.getenv("TEST_DATABASE_URL", "")
_REDIS_URL = os.getenv("TEST_REDIS_URL", "")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (_DB_URL and _REDIS_URL),
        reason="TEST_DATABASE_URL and TEST_REDIS_URL not set",
    ),
]


async def test_live_telemetry_flush_stats_and_expiry() -> None:
    await run_migrations(_DB_URL)

    cfg = Settings(
        replica_id=f"api-stats-live-{uuid.uuid4().hex[:6]}",
        base_url="http://localhost:8080",
        database_url=_DB_URL,
        redis_url=_REDIS_URL,
        min_ttl_seconds=1,
        id_block_size=10,
        id_recovery_margin=100,
        click_flush_interval_seconds=60.0,
        click_flush_batch_size=500,
        click_flush_timeout_seconds=10.0,
    )

    pg_conn = await asyncpg.connect(_DB_URL)
    redis_client = redis_from_url(_REDIS_URL, decode_responses=True)
    created_codes: list[str] = []

    try:
        suffix = uuid.uuid4().hex[:8]
        active_alias = f"slive-{suffix}"
        exp_alias = f"elive-{suffix}"

        app = create_app(cfg)
        async with (
            LifespanManager(app) as manager,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app),
                base_url="http://test",
                follow_redirects=False,
            ) as client,
        ):
            r_active = await client.post(
                "/api/v1/shorten",
                json={
                    "long_url": f"https://example.com/stats-live/{suffix}",
                    "custom_alias": active_alias,
                },
            )
            assert r_active.status_code == 201
            created_codes.append(active_alias)

            # 1 HIT, then evict cache for 1 MISS, then 1 HIT via 301.
            assert (await client.get(f"/{active_alias}")).status_code == 302
            await redis_client.delete(url_cache_key(active_alias))
            assert (await client.get(f"/{active_alias}")).status_code == 302
            assert (await client.get(f"/{active_alias}?redirect=301")).status_code == 301

            # Verify NO-TTL invariant on all {stats}:* keys in real Redis.
            for key in await redis_client.keys("{stats}:*"):
                assert await redis_client.ttl(key) == -1

            pre_flush_stats = await client.get(f"/api/v1/stats/{active_alias}")
            assert pre_flush_stats.status_code == 200
            pre_body = pre_flush_stats.json()
            assert pre_body["total_clicks"] == 3
            assert pre_body["cache_hits"] == 2
            assert pre_body["cache_misses"] == 1
            assert pre_body["cache_hit_ratio"] == round(2 / 3, 4)
            assert pre_body["is_expired"] is False

            # Explicit flush persists to real PostgreSQL via unnest(...) UPDATE.
            await app.state.click_flush_worker.flush_once()
            assert await redis_client.scard(INFLIGHT_KEYS_SET) == 0

            row = await pg_conn.fetchrow(
                """
                SELECT click_count, cache_hits, cache_misses, last_accessed_at
                FROM urls
                WHERE short_code = $1
                """,
                active_alias,
            )
            assert row is not None
            assert row["click_count"] == 3
            assert row["cache_hits"] == 2
            assert row["cache_misses"] == 1
            assert row["last_accessed_at"] is not None

            # One more redirect before lifespan exit tests shutdown final flush.
            assert (await client.get(f"/{active_alias}")).status_code == 302

            # Expiring link: 1 hit before expiry, then 410 after expiry; stats still readable.
            r_exp = await client.post(
                "/api/v1/shorten",
                json={
                    "long_url": f"https://example.com/stats-exp/{suffix}",
                    "custom_alias": exp_alias,
                    "ttl_seconds": 1,
                },
            )
            assert r_exp.status_code == 201
            created_codes.append(exp_alias)
            assert (await client.get(f"/{exp_alias}")).status_code == 302
            await asyncio.sleep(1.1)
            assert (await client.get(f"/{exp_alias}")).status_code == 410

            exp_stats = await client.get(f"/api/v1/stats/{exp_alias}")
            assert exp_stats.status_code == 200
            assert exp_stats.json()["is_expired"] is True
            assert exp_stats.json()["total_clicks"] == 1

            missing_stats = await client.get(f"/api/v1/stats/miss-{suffix}")
            assert missing_stats.status_code == 404
            assert missing_stats.json()["error"] == "not_found"

        # Lifespan exit must have flushed the 4th active click and the expiring link click to PG.
        row_after = await pg_conn.fetchrow(
            "SELECT click_count, cache_hits, cache_misses FROM urls WHERE short_code = $1",
            active_alias,
        )
        assert row_after is not None
        assert row_after["click_count"] == 4
        assert row_after["cache_hits"] == 3
        assert row_after["cache_misses"] == 1
    finally:
        if created_codes:
            await pg_conn.execute(
                "DELETE FROM urls WHERE short_code = ANY($1::text[])",
                created_codes,
            )
            await redis_client.delete(*(url_cache_key(code) for code in created_codes))
        await pg_conn.close()
        await redis_client.aclose()
