"""Unit and ASGI tests for GET /healthz readiness and Settings bounds."""

from __future__ import annotations

import asyncio

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.core.config import Settings
from app.main import create_app
from tests.conftest import make_settings


async def _ok() -> bool:
    return True


async def _fail_false() -> bool:
    return False


async def _fail_secret() -> bool:
    raise RuntimeError("postgresql://admin:s3cr3t@internal-db:5432/shortener refused")


async def _hang() -> bool:
    await asyncio.sleep(5)
    return True


async def test_healthz_ok_when_both_probes_succeed() -> None:
    app = create_app(
        make_settings(),
        pg_probe=_ok,
        redis_probe=_ok,
        init_dependencies=False,
    )
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/healthz")

    assert resp.status_code == 200
    assert resp.json() == {
        "status": "ok",
        "replica_id": "api-test-1",
        "checks": {"postgres": "ok", "redis": "ok"},
    }


@pytest.mark.parametrize(
    ("pg_probe", "redis_probe", "expected_checks"),
    [
        (_fail_false, _ok, {"postgres": "error", "redis": "ok"}),
        (_fail_secret, _ok, {"postgres": "error", "redis": "ok"}),
        (_ok, _fail_secret, {"postgres": "ok", "redis": "error"}),
        (None, None, {"postgres": "unconfigured", "redis": "unconfigured"}),
        (_ok, None, {"postgres": "ok", "redis": "unconfigured"}),
    ],
)
async def test_healthz_503_on_dependency_failure_without_leaking_secrets(
    pg_probe,
    redis_probe,
    expected_checks: dict[str, str],
) -> None:
    app = create_app(
        make_settings(),
        pg_probe=pg_probe,
        redis_probe=redis_probe,
        init_dependencies=False,
    )
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/healthz")

    assert resp.status_code == 503
    body = resp.json()
    assert body["error"] == "service_unavailable"
    assert body["detail"] == "Service dependencies are not ready"
    assert body["status"] == "degraded"
    assert body["replica_id"] == "api-test-1"
    assert body["checks"] == expected_checks
    assert "request_id" in body
    raw = resp.text
    assert "s3cr3t" not in raw
    assert "internal-db" not in raw
    assert "5432" not in raw


async def test_healthz_503_on_timeout_without_hanging() -> None:
    app = create_app(
        make_settings(health_check_timeout_seconds=0.05),
        pg_probe=_hang,
        redis_probe=_ok,
        init_dependencies=False,
    )
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/healthz")

    assert resp.status_code == 503
    assert resp.json()["checks"] == {"postgres": "error", "redis": "ok"}


async def test_healthz_503_when_shutting_down() -> None:
    app = create_app(
        make_settings(),
        pg_probe=_ok,
        redis_probe=_ok,
        init_dependencies=False,
    )
    async with LifespanManager(app):
        app.state.shutting_down = True
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/healthz")

    assert resp.status_code == 503
    body = resp.json()
    assert body["error"] == "service_unavailable"
    assert body["detail"] == "Service is draining"
    assert body["status"] == "degraded"
    assert body["checks"] == {"postgres": "draining", "redis": "draining"}


def test_settings_defaults_and_validation() -> None:
    cfg = Settings(_env_file=None)
    assert cfg.base_url == "http://localhost:8080"
    assert cfg.max_url_length == 2048
    assert cfg.min_ttl_seconds == 60
    assert cfg.max_ttl_seconds == 157680000
    assert cfg.allow_private_urls is False
    assert cfg.block_self_redirects is True
    assert cfg.id_block_size == 1000
    assert cfg.id_recovery_margin == 10000

    assert Settings(_env_file=None, base_url="https://sho.rt/").base_url == "https://sho.rt"

    with pytest.raises(ValidationError):
        Settings(_env_file=None, base_url="ftp://sho.rt")

    with pytest.raises(ValidationError):
        Settings(_env_file=None, base_url="https://")

    with pytest.raises(ValidationError):
        Settings(_env_file=None, min_ttl_seconds=100, max_ttl_seconds=60)
