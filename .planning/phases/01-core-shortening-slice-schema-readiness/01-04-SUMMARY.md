---
phase: 01-core-shortening-slice-schema-readiness
plan: 04
subsystem: api
tags: [fastapi, asyncpg, redis, postgresql, pydantic, url-shortener, hi-lo]
requires:
  - phase: 01-core-shortening-slice-schema-readiness
    provides: Settings, migrations, logging, middleware, error handlers, healthz, validators, HiLoIdAllocator
provides:
  - asyncpg connection pool factory and PostgresUrlRepository with parameterized SQL and advisory-locked HWM bootstrap
  - UrlService orchestrating URL/alias validation, UTC TTL calculation, custom/auto ID allocation, and collision/rollback retries
  - POST /api/v1/shorten endpoint with strict Pydantic v2 schemas, canonical Location, and Cache-Control no-store
  - Lifespan-managed app/main.py wiring PG/Redis pools, Lua scripts, allocator, UrlService, and DI test overrides
  - Constraint-faithful InMemoryUrlRepository, unit/ASGI contract tests, and guarded live PostgreSQL + Redis integration tests
affects: [phase-2-redirect-cache, phase-3-analytics, phase-4-rate-limit-compose]
tech-stack:
  added: []
  patterns:
    - Parameterized asyncpg repository with constraint-name discrimination (urls_pkey vs uq_urls_short_code)
    - FastAPI lifespan-owned pool management with aclose() for Redis and DI overrides for offline tests
    - Strict Pydantic v2 input schemas (extra=forbid, StrictInt ttl_seconds) paired with domain validators
key-files:
  created:
    - app/repositories/db.py
    - app/repositories/url_repository.py
    - app/services/url_service.py
    - app/api/schemas.py
    - app/api/dependencies.py
    - app/api/routers/shorten.py
    - tests/fakes.py
    - tests/unit/test_url_service.py
    - tests/unit/test_shorten_api.py
    - tests/integration/test_shorten_live.py
  modified:
    - app/main.py
    - tests/unit/test_errors.py
    - tests/unit/test_health.py
    - tests/unit/test_middleware_and_logging.py
key-decisions:
  - "Added init_dependencies: bool = True to create_app() so existing Plan 01-02 unit tests (test_errors, test_health, test_middleware_and_logging) can opt out of PG/Redis pool initialization without altering production defaults."
  - "Pre-seeded ID_SEQ_KEY in two test_url_service.py collision scenarios so FakeRedis starts at FIRST_AUTO_ID deterministically rather than cold-start recovery margin."
patterns-established:
  - "Constraint-faithful InMemoryUrlRepository mirrors PostgreSQL CHECK -> urls_pkey -> uq_urls_short_code evaluation order."
  - "All fixed routes (/healthz, /api/v1/shorten) are registered before future Phase 2 catch-all /{short_code} with redirect_slashes=False."
requirements-completed: [SHRT-01, SHRT-03, SHRT-04, SHRT-05]
duration: 6min
completed: 2026-12-26
status: complete
---

# Phase 1 Plan 04: PostgreSQL Persistence, UrlService & Shortening Endpoint Summary

**Completed the runnable Phase 1 vertical slice: `PostgresUrlRepository`, `UrlService`, `POST /api/v1/shorten`, lifespan-wired `app/main.py`, offline ASGI contract tests, and guarded live integration tests.**

## Performance

- **Duration:** ~6 min
- **Tasks:** 3
- **Files created/modified:** 14

## Accomplishments

- Implemented `app/repositories/db.py` (`create_pg_pool`) and `app/repositories/url_repository.py` (`PostgresUrlRepository`) using parameterized `asyncpg` queries, `urls_pkey` vs `uq_urls_short_code` constraint discrimination, monotonic `GREATEST` HWM updates, and `pg_advisory_xact_lock(hashtext('url_id_bootstrap'))`-serialized HWM recovery.
- Implemented `app/services/url_service.py` (`UrlService`) with URL/alias validation, UTC `TIMESTAMPTZ` expiry calculation (`MIN_TTL_SECONDS..MAX_TTL_SECONDS`, rejecting booleans/out-of-range values), custom alias conflict mapping (`409`), transparent auto short-code collision retries, and `urls_pkey` stale-Redis rollback recovery (`MAX_INSERT_ATTEMPTS = 3`).
- Implemented `app/api/schemas.py` (`ShortenRequest` with `extra="forbid"` and `StrictInt`, `ShortenResponse`), `app/api/dependencies.py` (`get_url_service`), `app/api/routers/shorten.py` (`POST /api/v1/shorten` returning `201 Created`, canonical `Location == short_url`, `Cache-Control: no-store`), and updated `app/main.py` lifespan to manage owned `asyncpg` and `redis.asyncio` pools (`aclose()` on shutdown) while supporting DI overrides.
- Added constraint-faithful `tests/fakes.py` (`InMemoryUrlRepository`), `tests/unit/test_url_service.py`, `tests/unit/test_shorten_api.py`, and guarded live `tests/integration/test_shorten_live.py`.

## Task Commits

Committed as a clean plan commit after full verification (see git log for exact hash).

## Files Created/Modified

- `app/repositories/db.py` — `create_pg_pool(settings)`
- `app/repositories/url_repository.py` — `PostgresUrlRepository`
- `app/services/url_service.py` — `UrlService`
- `app/api/schemas.py` — `ShortenRequest`, `ShortenResponse`
- `app/api/dependencies.py` — `get_url_service`
- `app/api/routers/shorten.py` — `POST /api/v1/shorten`
- `app/main.py` — Full Phase 1 lifespan pool/service wiring and router registration
- `tests/fakes.py` — `InMemoryUrlRepository`
- `tests/unit/test_url_service.py` — Unit tests for `UrlService` + `HiLoIdAllocator` + `FakeRedis`
- `tests/unit/test_shorten_api.py` — In-process ASGI contract tests
- `tests/integration/test_shorten_live.py` — Guarded live PostgreSQL + Redis integration tests
- `tests/unit/test_errors.py`, `tests/unit/test_health.py`, `tests/unit/test_middleware_and_logging.py` — Passed `init_dependencies=False` to `create_app()`

## Decisions & Deviations from Plan

### Auto-fixed Issues

**1. [Rule 3 - Blocking] Added `init_dependencies: bool = True` to `create_app()` for Plan 01-02 unit tests**
- **Found during:** Task 3 full test suite verification
- **Issue:** Pre-existing unit tests in `tests/unit/test_errors.py`, `tests/unit/test_health.py`, and `tests/unit/test_middleware_and_logging.py` call `create_app(..., pg_probe=..., redis_probe=...)` inside `LifespanManager` without `url_repo`/`cache_repo`, causing `lifespan` to attempt connecting to `localhost:5432` and fail with `ConnectionRefusedError` (and overwriting `pg_probe=None`/`redis_probe=None` `"unconfigured"` cases in `test_health.py`).
- **Fix:** Added `init_dependencies: bool = True` parameter to `create_app()` and passed `init_dependencies=False` in those 3 offline test files, keeping production default `init_dependencies=True` unchanged.
- **Files modified:** `app/main.py`, `tests/unit/test_errors.py`, `tests/unit/test_health.py`, `tests/unit/test_middleware_and_logging.py`

## Verification

- `.venv\Scripts\pytest.exe -q`: **255 passed, 2 skipped** (live integration tests cleanly skipped when `TEST_DATABASE_URL` and `TEST_REDIS_URL` are unset)
- `.venv\Scripts\ruff.exe check app tests`: **All checks passed!**
- `.venv\Scripts\ruff.exe format --check app tests`: **46 files already formatted**
- `Long` file untouched (`Length == 0`), `ROADMAP.md` and `STATE.md` untouched.

## Self-Check: PASSED

- All created/modified files exist on disk.
- Full offline test suite and Ruff checks pass after final edits.
