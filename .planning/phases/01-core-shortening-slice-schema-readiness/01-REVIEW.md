---
phase: 01-core-shortening-slice-schema-readiness
reviewed: 2026-12-25T22:45:00Z
depth: standard
files_reviewed: 28
files_reviewed_list:
  - app/main.py
  - app/migrate.py
  - app/core/config.py
  - app/core/logging.py
  - app/domain/alias_validator.py
  - app/domain/base62.py
  - app/domain/exceptions.py
  - app/domain/models.py
  - app/domain/url_validator.py
  - app/repositories/cache.py
  - app/repositories/db.py
  - app/repositories/protocols.py
  - app/repositories/redis_scripts.py
  - app/repositories/url_repository.py
  - app/services/id_allocator.py
  - app/services/url_service.py
  - app/api/dependencies.py
  - app/api/errors.py
  - app/api/middleware.py
  - app/api/schemas.py
  - app/api/routers/health.py
  - app/api/routers/shorten.py
  - migrations/0001_initial_schema.sql
  - pyproject.toml
  - tests/conftest.py
  - tests/fakes.py
  - tests/integration/test_migrations_pg.py
  - tests/integration/test_shorten_live.py
findings:
  critical: 0
  warning: 1
  info: 2
  total: 3
  necessity: 0
status: findings
---

# Phase 1: Code Review Report

**Reviewed:** 2026-12-25T22:45:00Z
**Depth:** standard
**Files Reviewed:** 28
**Status:** findings

## Summary

Reviewed the Phase 1 vertical slice (`app/`, `migrations/0001_initial_schema.sql`, `pyproject.toml`, and `tests/`) against `REQUIREMENTS.md` (`DATA-01`, `SHRT-01..05`, `REDR-03`, `OPSV-02`) and `01-CONTEXT.md`.

The core domain logic, schema invariants, Hi/Lo ID allocator with PostgreSQL HWM recovery, SSRF/URL validation, custom alias isolation, structured logging, and plain JSON error contract are well-structured and pass all 255 offline unit/ASGI tests and `ruff check`. Live PostgreSQL/Redis integration tests (`tests/integration/`) were deselected offline because `TEST_DATABASE_URL` / `TEST_REDIS_URL` are not configured in this environment.

No Critical issues were found. One **Warning** (unmapped Redis/PostgreSQL connection and timeout exceptions returning `500` instead of `503`) and two **Info** items were identified.

## Narrative Findings (AI reviewer)

## Warnings

### WR-01: Transient Redis/PostgreSQL connection and timeout errors return 500 instead of 503

**File:** `app/repositories/redis_scripts.py:42-52`, `app/repositories/url_repository.py:67-116`
**Issue:** `RedisScripts.alloc_block` only catches `redis.exceptions.ResponseError` (for `"overflow"`), and `RedisScripts.seed_floor`, `RedisCacheRepository`, and `PostgresUrlRepository` (`next_custom_id`, `insert_url`, `advance_allocator_hwm`, `bootstrap_allocator_hwm`) do not catch transient backend unavailability errors (`redis.exceptions.RedisError`, `asyncpg.PostgresConnectionError`, `asyncpg.InterfaceError`, `TimeoutError`, `OSError`). If Redis or PostgreSQL is unreachable or times out during `POST /api/v1/shorten`, the exception propagates to `handle_unhandled_exception` (`app/api/errors.py:121`), returning `500 internal_error` with a stack trace instead of `503 service_unavailable`.
**Fix:** Catch `RedisError` in `RedisCacheRepository` / `RedisScripts` and transient `asyncpg` connection/timeout errors (`asyncpg.PostgresConnectionError`, `asyncpg.InterfaceError`, `TimeoutError`, `OSError`) in `PostgresUrlRepository`, raising `ServiceUnavailableError`:

```python
from redis.exceptions import RedisError
from app.domain.exceptions import ServiceUnavailableError

try:
    result = await self._alloc_block(keys=[key], args=[block_size, min_valid])
except ResponseError as exc:
    if "overflow" in str(exc).lower():
        raise ServiceUnavailableError("Allocated ID block exceeds valid BIGINT bounds") from exc
    raise
except RedisError as exc:
    raise ServiceUnavailableError("ID allocator sequence store is unavailable") from exc
```

## Info

### IN-01: Unhandled exception logger omits `replica_id` and logs after `request_completed`

**File:** `app/api/errors.py:121-125`, `app/api/middleware.py:69-82`
**Issue:** FastAPI attaches `@app.exception_handler(Exception)` to Starlette's outer `ServerErrorMiddleware`, which runs outside `RequestContextMiddleware`. When an unhandled exception is raised in a route, `RequestContextMiddleware`'s `finally` block logs `request_completed` (`status=500`) and clears `structlog.contextvars` before `handle_unhandled_exception` executes. Consequently, `unhandled_exception` is logged after `request_completed` and without `replica_id` in its JSON payload.
**Fix:** Pass `replica_id=_get_replica_id(request)` explicitly to `logger.exception("unhandled_exception", request_id=request_id, replica_id=_get_replica_id(request))` in `app/api/errors.py:123`.

### IN-02: Sequential 7+ char custom aliases matching Base62 auto-codes can exhaust `MAX_INSERT_ATTEMPTS`

**File:** `app/services/url_service.py:25,88-115`
**Issue:** `validate_custom_alias` permits 3–32 character aliases, which overlaps syntactically with 7+ character Base62 auto-generated codes (e.g., `"1000000"`). If 3 consecutive auto-generated codes are pre-registered as custom aliases, the next auto-shorten request exhausts `MAX_INSERT_ATTEMPTS = 3` and returns `503 ServiceUnavailableError` (though the subsequent request succeeds).
**Fix:** Keep `MAX_INSERT_ATTEMPTS` bounded, or raise it slightly (e.g., `5`) if higher tolerance for dense custom-alias squatting in the `62^6` range is desired.

---

_Reviewed: 2026-12-25T22:45:00Z_
_Reviewer: the agent (gsd-code-reviewer)_
_Depth: standard_
