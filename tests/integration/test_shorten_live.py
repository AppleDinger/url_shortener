"""Guarded live PostgreSQL + Redis end-to-end integration tests."""

from __future__ import annotations

import os
import uuid
import warnings

import asyncpg
import httpx
import pytest
from asgi_lifespan import LifespanManager
from redis.asyncio import from_url as redis_from_url

from app.core.config import Settings
from app.domain import base62
from app.main import create_app
from app.migrate import run_migrations
from app.repositories.redis_scripts import ID_SEQ_KEY

_DB_URL = os.getenv("TEST_DATABASE_URL", "")
_REDIS_URL = os.getenv("TEST_REDIS_URL", "")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (_DB_URL and _REDIS_URL),
        reason="TEST_DATABASE_URL and TEST_REDIS_URL not set",
    ),
]


async def test_live_shorten_and_redis_recovery() -> None:
    await run_migrations(_DB_URL)

    cfg = Settings(
        replica_id="api-live-test",
        base_url="http://localhost:8080",
        database_url=_DB_URL,
        redis_url=_REDIS_URL,
        min_ttl_seconds=1,
        id_block_size=10,
        id_recovery_margin=100,
    )

    pg_conn = await asyncpg.connect(_DB_URL)
    redis_client = redis_from_url(_REDIS_URL, decode_responses=True)
    created_codes: list[str] = []

    try:
        suffix = uuid.uuid4().hex[:8]
        alias = f"live-{suffix}"

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)

            app = create_app(cfg)
            async with (
                LifespanManager(app) as manager,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=manager.app),
                    base_url="http://test",
                ) as client,
            ):
                health = await client.get("/healthz")
                assert health.status_code == 200
                assert health.json()["checks"] == {"postgres": "ok", "redis": "ok"}

                # 1. Create auto-generated link with 1-second TTL override.
                auto_resp = await client.post(
                    "/api/v1/shorten",
                    json={"long_url": f"https://example.com/live/{suffix}", "ttl_seconds": 1},
                )
                assert auto_resp.status_code == 201
                auto_body = auto_resp.json()
                created_codes.append(auto_body["short_code"])
                assert auto_resp.headers["Location"] == auto_body["short_url"]
                assert auto_resp.headers["Cache-Control"] == "no-store"

                row = await pg_conn.fetchrow(
                    "SELECT id, expires_at FROM urls WHERE short_code = $1",
                    auto_body["short_code"],
                )
                assert row is not None
                assert row["expires_at"] is not None
                existing_auto_id = int(row["id"])

                # 2. Custom alias creation, duplicate conflict (409), and reserved slug (422).
                custom_resp = await client.post(
                    "/api/v1/shorten",
                    json={
                        "long_url": f"https://example.com/custom/{suffix}",
                        "custom_alias": alias,
                    },
                )
                assert custom_resp.status_code == 201
                created_codes.append(alias)

                dup_resp = await client.post(
                    "/api/v1/shorten",
                    json={
                        "long_url": f"https://example.com/dup/{suffix}",
                        "custom_alias": alias,
                    },
                )
                assert dup_resp.status_code == 409
                assert dup_resp.json()["error"] == "conflict"

                res_resp = await client.post(
                    "/api/v1/shorten",
                    json={"long_url": "https://example.com/r", "custom_alias": "DOCS"},
                )
                assert res_resp.status_code == 422
                assert res_resp.json()["error"] == "reserved_alias"

                # 3. Mid-flight Redis wipe recovery.
                await redis_client.delete(ID_SEQ_KEY)
                app_after_wipe = create_app(cfg)
                async with (
                    LifespanManager(app_after_wipe) as wipe_mgr,
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=wipe_mgr.app),
                        base_url="http://test",
                    ) as wipe_client,
                ):
                    wipe_resp = await wipe_client.post(
                        "/api/v1/shorten",
                        json={"long_url": f"https://example.com/wipe/{suffix}"},
                    )
                assert wipe_resp.status_code == 201
                wipe_code = wipe_resp.json()["short_code"]
                created_codes.append(wipe_code)
                wipe_id = base62.decode(wipe_code)
                assert wipe_id > existing_auto_id
                assert await redis_client.ttl(ID_SEQ_KEY) == -1

                # 4. Stale Redis rollback recovery (PrimaryKeyCollisionError -> reset_and_recover).
                await redis_client.set(ID_SEQ_KEY, str(existing_auto_id - 1))
                app_rollback = create_app(cfg)
                async with (
                    LifespanManager(app_rollback) as rb_mgr,
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=rb_mgr.app),
                        base_url="http://test",
                    ) as rb_client,
                ):
                    rb_resp = await rb_client.post(
                        "/api/v1/shorten",
                        json={"long_url": f"https://example.com/rb/{suffix}"},
                    )
                assert rb_resp.status_code == 201
                rb_code = rb_resp.json()["short_code"]
                created_codes.append(rb_code)
                rb_id = base62.decode(rb_code)
                assert rb_id > wipe_id

            close_warnings = [
                w for w in caught if "aclose" in str(w.message) or "close" in str(w.message)
            ]
            assert not close_warnings
    finally:
        if created_codes:
            await pg_conn.execute(
                "DELETE FROM urls WHERE short_code = ANY($1::text[])",
                created_codes,
            )
        await pg_conn.close()
        await redis_client.aclose()
