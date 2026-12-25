"""In-process ASGI contract tests for GET /{short_code} redirection and cache-aside."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import fakeredis.aioredis
import httpx
import pytest
from asgi_lifespan import LifespanManager
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.config import Settings
from app.domain.models import NEGATIVE_404_SENTINEL
from app.main import create_app
from app.repositories.cache import RedisCacheRepository, url_cache_key
from app.repositories.redis_scripts import RedisScripts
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
        replica_id="api-test-1",
        base_url="http://localhost:8080",
        id_block_size=10,
        id_recovery_margin=100,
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


async def test_shorten_to_redirect_warm_and_cold_miss_to_hit_flow(
    capsys: pytest.CaptureFixture[str],
) -> None:
    app, _, _, redis_client = _build_test_app()
    target = "https://example.com/articles/1?ref=home#top"

    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
            follow_redirects=False,
        ) as client,
    ):
        created = await client.post("/api/v1/shorten", json={"long_url": target})
        assert created.status_code == 201
        short_code = created.json()["short_code"]

        # Write-through warmed Redis -> first GET is HIT.
        warm_get = await client.get(f"/{short_code}", headers={"X-Request-ID": "req-warm"})
        assert warm_get.status_code == 302
        assert warm_get.text == ""
        assert warm_get.headers["Location"] == target
        assert warm_get.headers["Cache-Control"] == "private, no-store"
        assert warm_get.headers["X-Cache"] == "HIT"
        assert warm_get.headers["X-Replica-ID"] == "api-test-1"
        assert warm_get.headers["X-Request-ID"] == "req-warm"

        # Evict Redis key -> MISS then HIT.
        await redis_client.delete(url_cache_key(short_code))

        cold_get = await client.get(f"/{short_code}", headers={"X-Request-ID": "req-cold"})
        assert cold_get.status_code == 302
        assert cold_get.headers["Location"] == target
        assert cold_get.headers["X-Cache"] == "MISS"

        rehit_get = await client.get(f"/{short_code}", headers={"X-Request-ID": "req-rehit"})
        assert rehit_get.status_code == 302
        assert rehit_get.headers["X-Cache"] == "HIT"

    logs = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]
    assert any(
        entry.get("event") == "request_completed"
        and entry.get("request_id") == "req-warm"
        and entry.get("cache_status") == "HIT"
        for entry in logs
    )
    assert any(
        entry.get("event") == "request_completed"
        and entry.get("request_id") == "req-cold"
        and entry.get("cache_status") == "MISS"
        for entry in logs
    )


async def test_redirect_301_302_overrides_and_422_validation() -> None:
    app, _, _, _ = _build_test_app(
        settings=Settings(
            _env_file=None,
            replica_id="api-test-1",
            base_url="http://localhost:8080",
            redirect_status_code=302,
            redirect_301_max_age=300,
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
        no_ttl = await client.post(
            "/api/v1/shorten",
            json={"long_url": "https://example.com/no-ttl", "custom_alias": "no-ttl-1"},
        )
        assert no_ttl.status_code == 201

        r301 = await client.get("/no-ttl-1?redirect=301")
        assert r301.status_code == 301
        assert r301.headers["Location"] == "https://example.com/no-ttl"
        assert r301.headers["Cache-Control"] == "public, max-age=300"

        r302 = await client.get("/no-ttl-1?redirect=302")
        assert r302.status_code == 302
        assert r302.headers["Cache-Control"] == "private, no-store"

        short_ttl = await client.post(
            "/api/v1/shorten",
            json={
                "long_url": "https://example.com/short-ttl",
                "custom_alias": "short-ttl-1",
                "ttl_seconds": 90,
            },
        )
        assert short_ttl.status_code == 201

        capped_301 = await client.get("/short-ttl-1?redirect=301")
        assert capped_301.status_code == 301
        cache_control = capped_301.headers["Cache-Control"]
        assert cache_control.startswith("public, max-age=")
        max_age = int(cache_control.split("=", maxsplit=1)[1])
        assert 85 <= max_age <= 90

        for bad_query in ("?redirect=999", "?redirect=abc"):
            bad_resp = await client.get(f"/no-ttl-1{bad_query}")
            assert bad_resp.status_code == 422
            _assert_plain_json_error(bad_resp, "validation_error")


async def test_missing_and_invalid_slug_404_headers_and_bypass() -> None:
    app, url_repo, _, redis_client = _build_test_app()
    orig_pg_get = url_repo.get_by_short_code
    pg_spy = AsyncMock(side_effect=orig_pg_get)
    url_repo.get_by_short_code = pg_spy  # type: ignore[method-assign]

    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
            follow_redirects=False,
        ) as client,
    ):
        first_404 = await client.get("/missing1")
        assert first_404.status_code == 404
        assert first_404.headers["X-Cache"] == "MISS"
        assert first_404.headers["Cache-Control"] == "no-store"
        _assert_plain_json_error(first_404, "not_found")
        assert await redis_client.get(url_cache_key("missing1")) == NEGATIVE_404_SENTINEL

        second_404 = await client.get("/missing1")
        assert second_404.status_code == 404
        assert second_404.headers["X-Cache"] == "NEG-HIT"
        assert second_404.headers["Cache-Control"] == "no-store"
        _assert_plain_json_error(second_404, "not_found")
        assert pg_spy.call_count == 1

        for bad_slug in ("ab", "bad!slug", "a" * 33):
            bad_resp = await client.get(f"/{bad_slug}")
            assert bad_resp.status_code == 404
            assert bad_resp.headers["X-Cache"] == "BYPASS"
            assert bad_resp.headers["Cache-Control"] == "no-store"
            _assert_plain_json_error(bad_resp, "not_found")

        # Invalid slugs never touched PostgreSQL or populated Redis.
        assert pg_spy.call_count == 1
        assert await redis_client.get(url_cache_key("ab")) is None


async def test_ttl_seconds_1_expiry_boundary_and_no_slug_recycling() -> None:
    app, _, _, redis_client = _build_test_app(
        settings=Settings(
            _env_file=None,
            replica_id="api-test-1",
            base_url="http://localhost:8080",
            min_ttl_seconds=1,
            max_ttl_seconds=157680000,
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
                "custom_alias": "exp-soon",
                "ttl_seconds": 1,
            },
        )
        assert created.status_code == 201

        before_expiry = await client.get("/exp-soon")
        assert before_expiry.status_code == 302
        assert before_expiry.headers["X-Cache"] == "HIT"

        await asyncio.sleep(1.1)

        expired_first = await client.get("/exp-soon")
        assert expired_first.status_code == 410
        assert expired_first.headers["Cache-Control"] == "no-store"
        assert expired_first.headers["X-Cache"] in {"MISS", "EXPIRED-HIT"}
        _assert_plain_json_error(expired_first, "gone")

        expired_second = await client.get("/exp-soon")
        assert expired_second.status_code == 410
        assert expired_second.headers["X-Cache"] == "EXPIRED-HIT"
        assert expired_second.headers["Cache-Control"] == "no-store"

        # Verify in-app expiry detection even when positive cache entry outlives expires_at.
        await redis_client.set(
            url_cache_key("exp-soon"),
            json.dumps(
                {
                    "long_url": "https://example.com/ephemeral",
                    "expires_at": (datetime.now(UTC) - timedelta(seconds=5)).isoformat(),
                }
            ),
            px=60_000,
        )
        stale_hit = await client.get("/exp-soon")
        assert stale_hit.status_code == 410
        assert stale_hit.headers["X-Cache"] == "EXPIRED-HIT"

        # Expired slugs are never recycled.
        recycle = await client.post(
            "/api/v1/shorten",
            json={
                "long_url": "https://example.com/new-target",
                "custom_alias": "exp-soon",
            },
        )
        assert recycle.status_code == 409
        _assert_plain_json_error(recycle, "conflict")


async def test_404_then_shorten_write_through_overwrites_negative_sentinel() -> None:
    app, _, _, _ = _build_test_app()

    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
            follow_redirects=False,
        ) as client,
    ):
        miss = await client.get("/later-alias")
        assert miss.status_code == 404
        assert miss.headers["X-Cache"] == "MISS"

        neg_hit = await client.get("/later-alias")
        assert neg_hit.status_code == 404
        assert neg_hit.headers["X-Cache"] == "NEG-HIT"

        created = await client.post(
            "/api/v1/shorten",
            json={
                "long_url": "https://example.com/activated",
                "custom_alias": "later-alias",
            },
        )
        assert created.status_code == 201

        live = await client.get("/later-alias")
        assert live.status_code == 302
        assert live.headers["Location"] == "https://example.com/activated"
        assert live.headers["X-Cache"] == "HIT"


async def test_redis_outage_fails_open_with_bypass_and_structured_logs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    app, url_repo, cache_repo, _ = _build_test_app()
    now = datetime.now(UTC)
    await url_repo.insert_url(
        id=1,
        short_code="outage-ok",
        long_url="https://example.com/outage-ok",
        is_custom_alias=True,
        created_at=now,
        expires_at=None,
    )
    await url_repo.insert_url(
        id=2,
        short_code="outage-exp",
        long_url="https://example.com/outage-exp",
        is_custom_alias=True,
        created_at=now - timedelta(minutes=5),
        expires_at=now - timedelta(seconds=1),
    )

    cache_repo.get_url_entry = AsyncMock(  # type: ignore[method-assign]
        side_effect=RedisConnectionError("redis down")
    )

    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
            follow_redirects=False,
        ) as client,
    ):
        ok_resp = await client.get("/outage-ok", headers={"X-Request-ID": "req-bypass-ok"})
        assert ok_resp.status_code == 302
        assert ok_resp.headers["Location"] == "https://example.com/outage-ok"
        assert ok_resp.headers["X-Cache"] == "BYPASS"

        miss_resp = await client.get("/outage-404", headers={"X-Request-ID": "req-bypass-404"})
        assert miss_resp.status_code == 404
        assert miss_resp.headers["X-Cache"] == "BYPASS"

        exp_resp = await client.get("/outage-exp", headers={"X-Request-ID": "req-bypass-410"})
        assert exp_resp.status_code == 410
        assert exp_resp.headers["X-Cache"] == "BYPASS"

    logs = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]
    assert any(entry.get("event") == "redis_cache_bypass" for entry in logs)
    for req_id in ("req-bypass-ok", "req-bypass-404", "req-bypass-410"):
        assert any(
            entry.get("event") == "request_completed"
            and entry.get("request_id") == req_id
            and entry.get("cache_status") == "BYPASS"
            for entry in logs
        )


async def test_fixed_routes_not_shadowed_by_catch_all_redirect() -> None:
    app, _, _, _ = _build_test_app()

    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
            follow_redirects=False,
        ) as client,
    ):
        health = await client.get("/healthz")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        shorten = await client.post(
            "/api/v1/shorten",
            json={"long_url": "https://example.com/fixed-route-check"},
        )
        assert shorten.status_code == 201

        docs = await client.get("/docs")
        assert docs.status_code == 200
        assert "swagger" in docs.text.lower()

        openapi = await client.get("/openapi.json")
        assert openapi.status_code == 200
        schema = openapi.json()
        assert "/{short_code}" in schema["paths"]
        assert "/api/v1/shorten" in schema["paths"]
        assert "/healthz" in schema["paths"]


async def test_redirect_percent_encodes_non_ascii_location_header() -> None:
    app, _, _, _ = _build_test_app()
    cases = [
        (
            "unicode-jp",
            "https://example.com/日本語?q=東京#top",
            "https://example.com/%E6%97%A5%E6%9C%AC%E8%AA%9E?q=%E6%9D%B1%E4%BA%AC#top",
        ),
        (
            "unicode-latin1",
            "https://example.com/café",
            "https://example.com/caf%C3%A9",
        ),
    ]

    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
            follow_redirects=False,
        ) as client,
    ):
        for alias, target, expected_location in cases:
            created = await client.post(
                "/api/v1/shorten",
                json={"long_url": target, "custom_alias": alias},
            )
            assert created.status_code == 201

            resp = await client.get(f"/{alias}")
            assert resp.status_code == 302
            assert resp.headers["Location"] == expected_location
            assert resp.headers["X-Cache"] == "HIT"


async def test_request_context_resets_cache_status_across_sequential_requests(
    capsys: pytest.CaptureFixture[str],
) -> None:
    app, _, _, _ = _build_test_app()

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
            json={"long_url": "https://example.com/state-reset", "custom_alias": "reset-1"},
        )
        assert created.status_code == 201

        hit_resp = await client.get("/reset-1", headers={"X-Request-ID": "req-hit"})
        assert hit_resp.status_code == 302
        assert hit_resp.headers["X-Cache"] == "HIT"

        bad_query = await client.get(
            "/reset-1?redirect=", headers={"X-Request-ID": "req-422-after-hit"}
        )
        assert bad_query.status_code == 422

        health = await client.get("/healthz", headers={"X-Request-ID": "req-health-after-hit"})
        assert health.status_code == 200

    logs = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]
    assert any(
        entry.get("event") == "request_completed"
        and entry.get("request_id") == "req-hit"
        and entry.get("cache_status") == "HIT"
        for entry in logs
    )
    for req_id in ("req-422-after-hit", "req-health-after-hit"):
        assert any(
            entry.get("event") == "request_completed"
            and entry.get("request_id") == req_id
            and entry.get("cache_status") == "NONE"
            for entry in logs
        )
