"""Unit and ASGI tests for structured JSON logging and RequestContextMiddleware."""

from __future__ import annotations

import json
import logging
import re

import pytest
import structlog
from asgi_lifespan import LifespanManager
from fastapi import Request
from httpx import ASGITransport, AsyncClient

from app.api.middleware import RequestContextMiddleware
from app.core.logging import configure_logging
from app.main import create_app
from tests.conftest import make_settings

UUID_HEX_RE = re.compile(r"^[0-9a-f]{32}$")


async def _ok() -> bool:
    return True


def _parse_json_lines(stdout: str) -> list[dict]:
    return [json.loads(line) for line in stdout.splitlines() if line.strip()]


async def test_valid_request_id_echoed_and_logged(capsys: pytest.CaptureFixture[str]) -> None:
    app = create_app(
        make_settings(replica_id="api-2"),
        pg_probe=_ok,
        redis_probe=_ok,
        init_dependencies=False,
    )
    observed: dict[str, object] = {}

    @app.get("/probe")
    async def probe(request: Request) -> dict[str, str]:
        observed["state_request_id"] = request.state.request_id
        observed["state_replica_id"] = request.state.replica_id
        observed["contextvars"] = structlog.contextvars.get_contextvars()
        return {"ok": "true"}

    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/probe", headers={"X-Request-ID": "req_ABC-123.xyz"})

    assert resp.status_code == 200
    assert resp.headers["X-Request-ID"] == "req_ABC-123.xyz"
    assert resp.headers["X-Replica-ID"] == "api-2"
    assert observed["state_request_id"] == "req_ABC-123.xyz"
    assert observed["state_replica_id"] == "api-2"
    assert observed["contextvars"] == {"request_id": "req_ABC-123.xyz", "replica_id": "api-2"}

    events = [
        evt
        for evt in _parse_json_lines(capsys.readouterr().out)
        if evt.get("event") == "request_completed"
    ]
    assert len(events) == 1
    evt = events[0]
    assert evt["request_id"] == "req_ABC-123.xyz"
    assert evt["replica_id"] == "api-2"
    assert evt["method"] == "GET"
    assert evt["path"] == "/probe"
    assert evt["status"] == 200
    assert evt["cache_status"] == "NONE"
    assert isinstance(evt["latency_ms"], int | float)
    assert evt["latency_ms"] >= 0
    assert "timestamp" in evt
    assert evt["level"] == "info"
    assert structlog.contextvars.get_contextvars() == {}


@pytest.mark.parametrize(
    "bad_id",
    [
        None,
        "",
        "bad id with spaces",
        "bad;header",
        "a" * 129,
        "req\nX-Injected: true",
        "req\r\nX-Injected: true",
    ],
)
async def test_missing_or_malformed_request_id_replaced_with_uuid(
    bad_id: str | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("INFO")
    captured_headers: list[tuple[bytes, bytes]] = []
    captured_state: dict[str, object] = {}

    async def inner_app(scope, receive, send) -> None:
        captured_state.update(scope["state"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        if message["type"] == "http.response.start":
            captured_headers.extend(message["headers"])

    raw_headers = [] if bad_id is None else [(b"x-request-id", bad_id.encode("latin-1"))]
    scope = {"type": "http", "method": "GET", "path": "/x", "headers": raw_headers}

    mw = RequestContextMiddleware(inner_app, replica_id="api-9")
    await mw(scope, receive, send)

    header_map = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in captured_headers}
    assert UUID_HEX_RE.fullmatch(header_map["x-request-id"])
    assert header_map["x-replica-id"] == "api-9"
    assert captured_state["request_id"] == header_map["x-request-id"]

    events = [
        evt
        for evt in _parse_json_lines(capsys.readouterr().out)
        if evt.get("event") == "request_completed"
    ]
    assert len(events) == 1
    assert events[0]["request_id"] == header_map["x-request-id"]


async def test_duplicate_response_headers_overwritten_and_custom_cache_status_logged(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("INFO")
    response_headers: list[tuple[bytes, bytes]] = []

    async def inner_app(scope, receive, send) -> None:
        scope["state"]["cache_status"] = "HIT"
        await send(
            {
                "type": "http.response.start",
                "status": 302,
                "headers": [
                    (b"x-replica-id", b"spoofed-1"),
                    (b"x-replica-id", b"spoofed-2"),
                    (b"x-request-id", b"spoofed-req"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": b""})

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        if message["type"] == "http.response.start":
            response_headers.extend(message["headers"])

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/abc123",
        "headers": [(b"x-request-id", b"real-id")],
    }
    mw = RequestContextMiddleware(inner_app, replica_id="api-real")
    await mw(scope, receive, send)

    replica_vals = [
        v.decode("latin-1") for k, v in response_headers if k.lower() == b"x-replica-id"
    ]
    req_vals = [v.decode("latin-1") for k, v in response_headers if k.lower() == b"x-request-id"]
    assert replica_vals == ["api-real"]
    assert req_vals == ["real-id"]

    events = [
        evt
        for evt in _parse_json_lines(capsys.readouterr().out)
        if evt.get("event") == "request_completed"
    ]
    assert len(events) == 1
    assert events[0]["status"] == 302
    assert events[0]["cache_status"] == "HIT"


async def test_unhandled_exception_logs_status_500_and_clears_contextvars(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("INFO")

    async def failing_app(scope, receive, send) -> None:
        raise RuntimeError("boom")

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        return None

    scope = {"type": "http", "method": "POST", "path": "/boom", "headers": []}
    mw = RequestContextMiddleware(failing_app, replica_id="api-1")

    with pytest.raises(RuntimeError, match="boom"):
        await mw(scope, receive, send)

    events = [
        evt
        for evt in _parse_json_lines(capsys.readouterr().out)
        if evt.get("event") == "request_completed"
    ]
    assert len(events) == 1
    assert events[0]["status"] == 500
    assert events[0]["method"] == "POST"
    assert events[0]["path"] == "/boom"
    assert structlog.contextvars.get_contextvars() == {}


def test_configure_logging_disables_uvicorn_access() -> None:
    configure_logging("INFO")
    access_logger = logging.getLogger("uvicorn.access")
    assert access_logger.disabled is True
    assert access_logger.propagate is False


@pytest.mark.parametrize("scope_type", ["lifespan", "websocket"])
async def test_non_http_scopes_pass_through_unchanged(scope_type: str) -> None:
    seen_scope: dict | None = None

    async def inner_app(scope, receive, send) -> None:
        nonlocal seen_scope
        seen_scope = scope

    async def receive() -> dict:
        return {}

    async def send(message: dict) -> None:
        return None

    scope = {"type": scope_type, "headers": []}
    mw = RequestContextMiddleware(inner_app, replica_id="api-1")
    await mw(scope, receive, send)

    assert seen_scope is scope
    assert "state" not in scope
