"""In-process ASGI contract tests for POST /api/v1/shorten and app.main wiring."""

from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import AsyncMock

import asyncpg
import fakeredis.aioredis
import httpx
import pytest
from asgi_lifespan import LifespanManager
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.config import Settings
from app.main import app as default_app
from app.main import create_app
from app.repositories.cache import RedisCacheRepository
from app.repositories.redis_scripts import RedisScripts
from app.repositories.url_repository import PostgresUrlRepository
from tests.fakes import InMemoryUrlRepository


def _build_test_app(
    *,
    settings: Settings | None = None,
    pg_healthy: bool = True,
    redis_healthy: bool = True,
):
    cfg = settings or Settings(
        replica_id="api-test-1",
        base_url="http://localhost:8080",
        id_block_size=10,
        id_recovery_margin=100,
    )
    url_repo = InMemoryUrlRepository()
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)
    cache_repo = RedisCacheRepository(redis_client, scripts)

    async def pg_probe() -> bool:
        return pg_healthy

    async def redis_probe() -> bool:
        return redis_healthy

    app = create_app(
        cfg,
        url_repo=url_repo,
        cache_repo=cache_repo,
        pg_probe=pg_probe,
        redis_probe=redis_probe,
    )
    return app, url_repo, redis_client


def _assert_no_ratelimit_or_problem_json(response: httpx.Response) -> None:
    for header_name in response.headers:
        assert not header_name.lower().startswith("ratelimit")
    content_type = response.headers.get("content-type", "")
    assert "application/problem+json" not in content_type.lower()


async def test_import_app_main_is_socket_free_and_disables_redirect_slashes() -> None:
    assert default_app.router.redirect_slashes is False


async def test_shorten_auto_and_healthz_contract(capsys: pytest.CaptureFixture[str]) -> None:
    app, _, _ = _build_test_app()
    raw_url = "https://example.com/path/to/page?foo=bar&baz=1#top"

    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
        ) as client,
    ):
        health = await client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {
            "status": "ok",
            "replica_id": "api-test-1",
            "checks": {"postgres": "ok", "redis": "ok"},
        }

        resp = await client.post(
            "/api/v1/shorten",
            json={"long_url": raw_url},
            headers={"X-Request-ID": "req-123"},
        )

    assert resp.status_code == 201
    _assert_no_ratelimit_or_problem_json(resp)
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.headers["X-Request-ID"] == "req-123"
    assert resp.headers["X-Replica-ID"] == "api-test-1"

    body = resp.json()
    assert set(body.keys()) == {
        "short_code",
        "short_url",
        "long_url",
        "created_at",
        "expires_at",
        "is_custom_alias",
    }
    assert body["short_url"] == f"http://localhost:8080/{body['short_code']}"
    assert resp.headers["Location"] == body["short_url"]
    assert body["long_url"] == raw_url
    assert body["is_custom_alias"] is False
    assert body["expires_at"] is None
    created_dt = datetime.fromisoformat(body["created_at"])
    assert created_dt.utcoffset() is not None
    assert created_dt.utcoffset().total_seconds() == 0

    captured = capsys.readouterr().out.strip().splitlines()
    json_logs = [json.loads(line) for line in captured if line.startswith("{")]
    assert any(
        entry.get("event") == "request_completed"
        and entry.get("request_id") == "req-123"
        and entry.get("replica_id") == "api-test-1"
        for entry in json_logs
    )


async def test_shorten_custom_alias_lifecycle_and_errors() -> None:
    app, _, _ = _build_test_app()

    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
        ) as client,
    ):
        ok_resp = await client.post(
            "/api/v1/shorten",
            json={"long_url": "https://example.com/1", "custom_alias": "My_Alias-1"},
        )
        assert ok_resp.status_code == 201
        ok_body = ok_resp.json()
        assert ok_body["short_code"] == "My_Alias-1"
        assert ok_body["short_url"] == "http://localhost:8080/My_Alias-1"
        assert ok_resp.headers["Location"] == "http://localhost:8080/My_Alias-1"
        assert ok_body["is_custom_alias"] is True

        dup_resp = await client.post(
            "/api/v1/shorten",
            json={"long_url": "https://example.com/2", "custom_alias": "My_Alias-1"},
        )
        assert dup_resp.status_code == 409
        _assert_no_ratelimit_or_problem_json(dup_resp)
        assert dup_resp.json()["error"] == "conflict"

        for reserved in ("DOCS", "openapi.json"):
            res_resp = await client.post(
                "/api/v1/shorten",
                json={"long_url": "https://example.com/r", "custom_alias": reserved},
            )
            assert res_resp.status_code == 422
            _assert_no_ratelimit_or_problem_json(res_resp)
            assert res_resp.json()["error"] == "reserved_alias"

        bad_alias = await client.post(
            "/api/v1/shorten",
            json={"long_url": "https://example.com/b", "custom_alias": "ab"},
        )
        assert bad_alias.status_code == 422
        assert bad_alias.json()["error"] == "validation_error"


async def test_shorten_ttl_validation_and_env_override() -> None:
    app, _, _ = _build_test_app()
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
        ) as client,
    ):
        for ttl in (60, 157680000):
            resp = await client.post(
                "/api/v1/shorten",
                json={"long_url": "https://example.com/ttl", "ttl_seconds": ttl},
            )
            assert resp.status_code == 201
            body = resp.json()
            created_dt = datetime.fromisoformat(body["created_at"])
            expires_dt = datetime.fromisoformat(body["expires_at"])
            assert int((expires_dt - created_dt).total_seconds()) == ttl

        for bad_ttl in (59, 157680001, True, 1.5):
            bad_resp = await client.post(
                "/api/v1/shorten",
                json={"long_url": "https://example.com/ttl", "ttl_seconds": bad_ttl},
            )
            assert bad_resp.status_code == 422
            _assert_no_ratelimit_or_problem_json(bad_resp)
            assert bad_resp.json()["error"] == "validation_error"

    app_override, _, _ = _build_test_app(
        settings=Settings(min_ttl_seconds=1, max_ttl_seconds=157680000)
    )
    async with (
        LifespanManager(app_override) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
        ) as client,
    ):
        resp_one = await client.post(
            "/api/v1/shorten",
            json={"long_url": "https://example.com/one", "ttl_seconds": 1},
        )
        assert resp_one.status_code == 201


async def test_shorten_rejects_extra_fields_and_invalid_urls() -> None:
    app, _, _ = _build_test_app()
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
        ) as client,
    ):
        extra_resp = await client.post(
            "/api/v1/shorten",
            json={"long_url": "https://example.com", "unexpected": 1},
        )
        assert extra_resp.status_code == 422
        assert extra_resp.json()["error"] == "validation_error"

        for bad_url in (
            "javascript:alert(1)",
            "http://127.0.0.1/admin",
            "http://100.64.0.1/internal",
            "http://localhost:8080/abc",
        ):
            url_resp = await client.post("/api/v1/shorten", json={"long_url": bad_url})
            assert url_resp.status_code == 422
            _assert_no_ratelimit_or_problem_json(url_resp)
            assert url_resp.json()["error"] == "invalid_url"


async def test_healthz_degraded_returns_503() -> None:
    app, _, _ = _build_test_app(pg_healthy=False, redis_healthy=True)
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
        ) as client,
    ):
        resp = await client.get("/healthz")
        assert resp.status_code == 503
        body = resp.json()
        assert body["error"] == "service_unavailable"
        assert body["status"] == "degraded"
        assert body["checks"] == {"postgres": "error", "redis": "ok"}


async def test_shorten_redis_transient_error_returns_503() -> None:
    cfg = Settings(
        replica_id="api-test-1",
        base_url="http://localhost:8080",
        id_block_size=10,
        id_recovery_margin=100,
    )
    url_repo = InMemoryUrlRepository()
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)
    scripts._alloc_block = AsyncMock(side_effect=RedisConnectionError("redis unreachable"))
    cache_repo = RedisCacheRepository(redis_client, scripts)

    async def healthy_probe() -> bool:
        return True

    app = create_app(
        cfg,
        url_repo=url_repo,
        cache_repo=cache_repo,
        pg_probe=healthy_probe,
        redis_probe=healthy_probe,
    )

    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
        ) as client,
    ):
        resp = await client.post(
            "/api/v1/shorten",
            json={"long_url": "https://example.com/redis-down"},
        )

    assert resp.status_code == 503
    _assert_no_ratelimit_or_problem_json(resp)
    body = resp.json()
    assert body["error"] == "service_unavailable"
    assert "detail" in body


@pytest.mark.parametrize(
    "pg_exc",
    [
        asyncpg.PostgresConnectionError("connection refused"),
        asyncpg.InterfaceError("connection is closed"),
        TimeoutError("query timed out"),
        OSError("network unreachable"),
    ],
)
async def test_shorten_postgres_transient_error_returns_503(pg_exc: Exception) -> None:
    cfg = Settings(
        replica_id="api-test-1",
        base_url="http://localhost:8080",
        id_block_size=10,
        id_recovery_margin=100,
    )

    class _FailingPool:
        fetchval = AsyncMock(side_effect=pg_exc)
        fetchrow = AsyncMock(side_effect=pg_exc)

    url_repo = PostgresUrlRepository(_FailingPool())  # type: ignore[arg-type]
    redis_client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    scripts = RedisScripts(redis_client)
    cache_repo = RedisCacheRepository(redis_client, scripts)

    async def healthy_probe() -> bool:
        return True

    app = create_app(
        cfg,
        url_repo=url_repo,
        cache_repo=cache_repo,
        pg_probe=healthy_probe,
        redis_probe=healthy_probe,
    )

    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app),
            base_url="http://test",
        ) as client,
    ):
        resp = await client.post(
            "/api/v1/shorten",
            json={"long_url": "https://example.com/pg-down", "custom_alias": "pg-down-alias"},
        )

    assert resp.status_code == 503
    _assert_no_ratelimit_or_problem_json(resp)
    body = resp.json()
    assert body["error"] == "service_unavailable"
    assert "detail" in body
