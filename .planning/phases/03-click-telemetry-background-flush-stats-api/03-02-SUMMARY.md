---
phase: 03-click-telemetry-background-flush-stats-api
plan: 02
subsystem: stats-api
tags: [fastapi, stats, telemetry, lifespan, click-flush, redis, postgres, asgi]

# Dependency graph
requires:
  - phase: 03-click-telemetry-background-flush-stats-api
    plan: 01
    provides: RedisTelemetryRepository, ClickFlushWorker, RedirectService telemetry hook, PendingTelemetry
provides:
  - StatsSnapshot immutable domain entity and StatsResponse Pydantic v2 schema
  - StatsService merging durable PostgreSQL totals with pending/inflight Redis deltas and PG fallback
  - GET /api/v1/stats/{short_code} router mounted strictly before catch-all redirect.router
  - FastAPI lifespan ClickFlushWorker startup and shutdown flush-before-pool-teardown ordering
  - Comprehensive unit, ASGI contract, and guarded live PostgreSQL+Redis telemetry integration tests
affects:
  - 04-rate-limiting-multi-replica-compose-load-testing

# Actuals (#2632)
actuals:
  tokens: 13038
  tasks: 3
  commits: 3
plan_head_before: 2e5bd62eff175ecdc82f1466272172648b7235cc
plan_head_after: 2c0a6e2ce7265ce3d04a42b4446ba8c012b3ba90

# Tech tracking
tech-stack:
  added: []
  patterns:
    - "Monotonic stats read summing PostgreSQL + Redis pending + inflight counts across active flushes"
    - "Graceful Redis fallback in StatsService logging stats_redis_fallback and returning durable DB totals"
    - "Lifespan shutdown invariant: shutting_down=True -> ClickFlushWorker.stop() -> redis.aclose() -> pg_pool.close()"

key-files:
  created:
    - app/services/stats_service.py
    - app/api/routers/stats.py
    - tests/unit/test_stats_service.py
    - tests/unit/test_stats_api.py
    - tests/integration/test_stats_live.py
  modified:
    - app/domain/models.py
    - app/api/schemas.py
    - app/api/dependencies.py
    - app/repositories/cache.py
    - app/main.py

key-decisions:
  - "Exposed read-only redis and scripts properties on RedisCacheRepository so create_app auto-wires sibling RedisTelemetryRepository when tests inject cache_repo"
  - "Validated short_code against ALIAS_PATTERN in StatsService before querying PostgreSQL or Redis, returning 404 not_found plain JSON immediately"
  - "Returned 0.0 for cache_hit_ratio when cache_hits + cache_misses == 0 and round(hits / total, 4) otherwise"

patterns-established:
  - "Fixed /api/v1/stats/{short_code} router mounted before catch-all /{short_code} redirect router"
  - "Expired links remain readable via GET /api/v1/stats/{short_code} with is_expired=true"

requirements-completed:
  - STAT-01
  - STAT-02
  - STAT-03

# Metrics
duration: 6min
completed: 2026-12-25
status: complete
---

# Phase 03 Plan 02: Stats API, Lifespan Flush Wiring & End-to-End Verification Summary

**Monotonic `GET /api/v1/stats/{short_code}` endpoint merging PostgreSQL + Redis pending/inflight telemetry with PG fallback, plus FastAPI `lifespan` `ClickFlushWorker` startup and flush-before-teardown shutdown wiring**

## Performance

- **Duration:** 6 min
- **Started:** 2026-12-25T23:36:00Z
- **Completed:** 2026-12-25T23:42:00Z
- **Tasks:** 3
- **Files modified:** 10

## Accomplishments
- Added `StatsSnapshot` (`app/domain/models.py`), `StatsResponse` (`app/api/schemas.py`), and `StatsService` (`app/services/stats_service.py`) with `ALIAS_PATTERN` pre-validation, UTC-normalized `max(last_accessed_at)`, `cache_hit_ratio` calculation, expired-link readability (`is_expired=True`), and `stats_redis_fallback` warning fallback on Redis errors.
- Implemented `GET /api/v1/stats/{short_code}` (`app/api/routers/stats.py`) with `Cache-Control: no-store`, added `get_stats_service` (`app/api/dependencies.py`), exposed `redis`/`scripts` properties on `RedisCacheRepository` (`app/repositories/cache.py`), and updated `app/main.py` to mount `stats.router` before `redirect.router`, wire `RedisTelemetryRepository` into `RedirectService` and `StatsService`, start `ClickFlushWorker`, and await `flush_worker.stop()` strictly before `owned_redis_client.aclose()` and `owned_pg_pool.close()`.
- Added unit, ASGI, and guarded live PostgreSQL + Redis integration tests (`tests/unit/test_stats_service.py`, `tests/unit/test_stats_api.py`, `tests/integration/test_stats_live.py`) verifying `HIT`/`MISS`/`BYPASS` + `301`/`302` telemetry, zero `{stats}:*` allocation on `404`/`410`, `TTL == -1` NO-TTL invariant, monotonic reads mid-`swap_pending`, PG failure recovery, multi-replica lexicographical batch sorting, and `LifespanManager` shutdown ordering.

## Task Commits

Each task was committed atomically:

1. **Task 1: Implement StatsSnapshot, StatsResponse, and StatsService with Redis fallback** - `8677894` (feat)
2. **Task 2: Add GET /api/v1/stats/{short_code} router and app/main.py lifespan worker wiring** - `200231c` (feat)
3. **Task 3: Comprehensive ASGI telemetry, monotonic stats, failure recovery, and live tests** - `2c0a6e2` (test)

## Files Created/Modified
- `app/domain/models.py` - Added `StatsSnapshot` frozen dataclass.
- `app/api/schemas.py` - Added `StatsResponse` Pydantic v2 schema.
- `app/services/stats_service.py` - Created `StatsService` merging PostgreSQL and Redis pending/inflight telemetry with Redis outage fallback.
- `app/api/dependencies.py` - Added `get_stats_service` dependency provider.
- `app/api/routers/stats.py` - Created `GET /api/v1/stats/{short_code}` router with `Cache-Control: no-store`.
- `app/repositories/cache.py` - Added read-only `redis` and `scripts` properties on `RedisCacheRepository`.
- `app/main.py` - Mounted `stats.router` before `redirect.router`, wired `RedisTelemetryRepository` and `ClickFlushWorker` into `lifespan`, and ordered `flush_worker.stop()` before Redis/PG pool teardown.
- `tests/unit/test_stats_service.py` - Added 7 unit tests for `StatsService` slug validation, merge math, UTC normalization, expired readability, and Redis fallback.
- `tests/unit/test_stats_api.py` - Added 7 ASGI tests for end-to-end stats, zero-key `404`/`410` probes, NO-TTL invariant, mid-flush monotonicity, PG error recovery, multi-replica lexicographical sorting, and `LifespanManager` shutdown ordering.
- `tests/integration/test_stats_live.py` - Added guarded live PostgreSQL + Redis end-to-end telemetry, `unnest(...)` flush, NO-TTL, expiry, and `404` integration test.

## Decisions Made
None - followed plan as specified.

## Deviations from Plan

None - plan executed exactly as written.

## Issues Encountered
- In `tests/unit/test_stats_api.py`, `asgi_lifespan.LifespanManager` exposes the FastAPI instance on `app` rather than `manager.app`; updated `app.state.click_flush_worker` references accordingly.

## User Setup Required

None - no external service configuration required.

## Next Phase Readiness
- Phase 3 telemetry, background flush, and Stats API are complete and verified.
- Ready for Phase 4 (rate limiting, multi-replica Compose/Nginx, and load testing).

## Self-Check: PASSED
- Verified all 10 created/modified files exist on disk.
- Verified commits `8677894`, `200231c`, and `2c0a6e2` are ancestors of `HEAD`.
- Verified `.venv\Scripts\pytest.exe -q` (325 passed, 3 skipped guarded live integration tests) and `.venv\Scripts\ruff.exe check app tests` (`All checks passed!`).

---
*Phase: 03-click-telemetry-background-flush-stats-api*
*Completed: 2026-12-25*
