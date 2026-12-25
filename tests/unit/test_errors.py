"""Unit and ASGI tests for DomainError hierarchy and plain JSON error handlers."""

from __future__ import annotations

import pytest
from asgi_lifespan import LifespanManager
from fastapi import APIRouter
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, Field

from app.domain.exceptions import (
    AliasConflictError,
    AliasValidationError,
    DomainError,
    DomainValidationError,
    InternalError,
    InvalidUrlError,
    NotFoundError,
    PrimaryKeyCollisionError,
    RateLimitedError,
    ReservedAliasError,
    ServiceUnavailableError,
    ShortCodeCollisionError,
    UrlGoneError,
)
from app.main import create_app
from tests.conftest import make_settings


class _SamplePayload(BaseModel):
    url: str = Field(min_length=5)
    secret_token: str = Field(min_length=8)


async def _ok() -> bool:
    return True


def _build_test_app():
    app = create_app(
        make_settings(replica_id="api-err-1"),
        pg_probe=_ok,
        redis_probe=_ok,
        init_dependencies=False,
    )
    router = APIRouter()

    @router.post("/validate")
    async def validate(payload: _SamplePayload) -> dict[str, str]:
        return {"url": payload.url}

    @router.get("/err/domain-validation")
    async def err_domain_validation() -> None:
        raise DomainValidationError("bad ttl")

    @router.get("/err/invalid-url")
    async def err_invalid_url() -> None:
        raise InvalidUrlError("scheme not allowed")

    @router.get("/err/alias-validation")
    async def err_alias_validation() -> None:
        raise AliasValidationError("alias too short")

    @router.get("/err/reserved")
    async def err_reserved() -> None:
        raise ReservedAliasError("alias is reserved")

    @router.get("/err/conflict")
    async def err_conflict() -> None:
        raise AliasConflictError("alias already exists")

    @router.get("/err/not-found")
    async def err_not_found() -> None:
        raise NotFoundError("short code not found")

    @router.get("/err/gone")
    async def err_gone() -> None:
        raise UrlGoneError("short code expired")

    @router.get("/err/rate-limited")
    async def err_rate_limited() -> None:
        raise RateLimitedError("too many requests", headers={"Retry-After": "10"})

    @router.get("/err/unavailable")
    async def err_unavailable() -> None:
        raise ServiceUnavailableError("redis unavailable")

    @router.get("/err/internal")
    async def err_internal() -> None:
        raise InternalError("internal failure")

    @router.get("/err/crash")
    async def err_crash() -> None:
        raise RuntimeError("Traceback secret database password=supersecret")

    app.include_router(router)
    return app


def _assert_plain_json_error(resp, expected_status: int, expected_error: str) -> dict:
    assert resp.status_code == expected_status
    content_type = resp.headers["content-type"].split(";")[0].strip().lower()
    assert content_type == "application/json"
    assert content_type != "application/problem+json"
    for header_name in resp.headers:
        assert not header_name.lower().startswith("ratelimit")
    body = resp.json()
    assert set(body.keys()) == {"error", "detail", "request_id"}
    assert body["error"] == expected_error
    assert isinstance(body["detail"], str) and body["detail"]
    assert body["request_id"] == resp.headers["X-Request-ID"]
    assert resp.headers["X-Replica-ID"] == "api-err-1"
    return body


@pytest.mark.parametrize(
    ("path", "expected_status", "expected_error", "expected_detail"),
    [
        ("/err/domain-validation", 422, "validation_error", "bad ttl"),
        ("/err/invalid-url", 422, "invalid_url", "scheme not allowed"),
        ("/err/alias-validation", 422, "validation_error", "alias too short"),
        ("/err/reserved", 422, "reserved_alias", "alias is reserved"),
        ("/err/conflict", 409, "conflict", "alias already exists"),
        ("/err/not-found", 404, "not_found", "short code not found"),
        ("/err/gone", 410, "gone", "short code expired"),
        ("/err/rate-limited", 429, "rate_limited", "too many requests"),
        ("/err/unavailable", 503, "service_unavailable", "redis unavailable"),
        ("/err/internal", 500, "internal_error", "internal failure"),
    ],
)
async def test_domain_error_mapping(
    path: str,
    expected_status: int,
    expected_error: str,
    expected_detail: str,
) -> None:
    app = _build_test_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get(path, headers={"X-Request-ID": "req-err-1"})

    body = _assert_plain_json_error(resp, expected_status, expected_error)
    assert body["detail"] == expected_detail
    assert body["request_id"] == "req-err-1"
    if expected_status == 429:
        assert resp.headers["Retry-After"] == "10"


async def test_request_validation_error_returns_plain_json_without_echoing_input() -> None:
    app = _build_test_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/validate",
                json={"url": "x", "secret_token": "s3cr"},
                headers={"X-Request-ID": "req-val-1"},
            )

    body = _assert_plain_json_error(resp, 422, "validation_error")
    assert "url" in body["detail"]
    assert "secret_token" in body["detail"]
    assert "s3cr" not in body["detail"]


async def test_starlette_http_exceptions_return_plain_json() -> None:
    app = _build_test_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp_404 = await client.get("/does-not-exist")
            resp_405 = await client.get("/validate")

    _assert_plain_json_error(resp_404, 404, "not_found")
    _assert_plain_json_error(resp_405, 405, "validation_error")


async def test_unhandled_exception_returns_generic_500_with_correlation_headers() -> None:
    app = _build_test_app()
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with LifespanManager(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/err/crash", headers={"X-Request-ID": "req-500-1"})

    body = _assert_plain_json_error(resp, 500, "internal_error")
    assert body["detail"] == "Internal server error"
    assert body["request_id"] == "req-500-1"
    assert "supersecret" not in resp.text
    assert "Traceback" not in resp.text


async def test_error_response_without_lifespan_still_includes_replica_header() -> None:
    app = _build_test_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/err/not-found")

    _assert_plain_json_error(resp, 404, "not_found")


def test_collision_exceptions_store_identifiers() -> None:
    pk_err = PrimaryKeyCollisionError(42)
    sc_err = ShortCodeCollisionError("abc123")
    assert not isinstance(pk_err, DomainError)
    assert not isinstance(sc_err, DomainError)
    assert pk_err.failed_id == 42
    assert sc_err.short_code == "abc123"
