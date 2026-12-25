---
phase: 02-redirection-cache-aside-stampede-protection
plan: 02
subsystem: redirect-api-and-cache-aside
tags: [fastapi, redis, cache-aside, stampede-lock, redirect, asgi]
requires:
  - phase: 02-redirection-cache-aside-stampede-protection
    provides: UrlRepository.get_by_short_code, RedisCacheRepository primitives, Lua guards, Settings
provides:
  - RedirectService with Cache-Aside, in-app expiry check, stampede locking, and Redis fail-open
  - RedisCacheRepository.set_sentinel for overwriting stale positive entries with __410__
  - GET /{short_code} router with ?redirect=301|302 validation, Location, Cache-Control, X-Cache, and structlog cache_status
  - app/main.py wiring for RedirectService, UrlService cache_repo, and catch-all router mounted last
  - Unit and ASGI tests covering 301/302/404/410/422, ttl_seconds=1 expiry, stampede coalescing, negative-cache race, Redis bypass, and route precedence
affects: [02-03, click-telemetry, nginx-routing]
actuals:
  tokens: 12436
  tasks: 3
  commits: 3
commits: 3
plan_head_before: c6aad7515d87f7e7c8549e0c39ad9cf01d8e789b
plan_head_after: c929f86480ddabfeecbdfb1e31ca5a1dd803b4c3
tech-stack:
  added: []
  patterns:
    - In-memory slug regex pre-filter returning 404 X-Cache: BYPASS before Redis or PostgreSQL
    - Targeted Redis error handling failing open to PostgreSQL without masking PG 503 errors
    - SET NX PX stampede lock with double-checked cache read, bounded wait, and UUID Lua unlock
    - Catch-all GET /{short_code} mounted last (and only when init_dependencies=True) to preserve fixed routes and test-app mounts
key-files:
  created:
    - app/services/redirect_service.py
    - app/api/routers/redirect.py
    - tests/unit/test_redirect_service.py
    - tests/unit/test_redirect_api.py
  modified:
    - app/repositories/protocols.py
    - app/repositories/cache.py
    - app/api/dependencies.py
    - app/main.py
decisions:
  - "Added CacheRepository.set_sentinel / RedisCacheRepository.set_sentinel so expired positive cache hits overwrite url:{code} with __410__ even when the expired JSON key still exists in Redis"
  - "Isolated Redis error handling inside cache/lock operations so PostgreSQL ServiceUnavailableError still propagates as HTTP 503 instead of triggering bypass"
  - "Guarded mounting redirect.router in create_app with if init_dependencies so minimal test apps (init_dependencies=False) can register test routes without /{short_code} intercepting them"
requirements-completed:
  - REDR-01
  - REDR-02
  - CACH-01
  - CACH-02
  - CACH-03
  - CACH-04
metrics:
  tasks: 3
  commits: 3
  completed_date: "2026-12-25"
status: complete
---

# Phase 02 Plan 02: RedirectService, GET /{short_code} & Stampede Protection Summary

**Implemented `RedirectService`, `GET /{short_code}` router, and `app/main.py` cache-aside wiring with `301`/`302` semantics, in-app `410` expiry enforcement, `SET NX PX` stampede locking, Lua-guarded negative caching, and Redis fail-open `BYPASS`.**

## Tasks Completed

| Task | Name | Commit | Key Files |
| ---- | ---- | ------ | --------- |
| 1 | Implement RedirectService with Cache-Aside, stampede lock, and fail-open | `d43029b` | `app/repositories/protocols.py`, `app/repositories/cache.py`, `app/services/redirect_service.py`, `tests/unit/test_redirect_service.py` |
| 2 | Add GET /{short_code} router, dependency, and app/main.py wiring | `be9d2c4` | `app/api/dependencies.py`, `app/api/routers/redirect.py`, `app/main.py` |
| 3 | Comprehensive ASGI redirect contract, expiry, race, and route-precedence tests | `c929f86` | `app/main.py`, `tests/unit/test_redirect_api.py` |

## Verification Results

- `.venv\Scripts\pytest.exe tests/unit/test_redirect_service.py -q`: **22 passed**
- `.venv\Scripts\pytest.exe tests/unit/test_shorten_api.py -q`: **11 passed**
- `.venv\Scripts\pytest.exe tests/unit/test_redirect_api.py -q`: **7 passed**
- `.venv\Scripts\pytest.exe -q`: **297 passed, 2 skipped** (2 integration tests skipped without live PG/Redis env vars)
- `.venv\Scripts\ruff.exe check app tests`: **All checks passed!**

## Deviations from Plan

### Auto-fixed Issues

**1. [Rule 2 - Missing Critical] Added `set_sentinel` to `CacheRepository` and `RedisCacheRepository`**
- **Found during:** Task 1 (`RedirectService` expired cache hit handling)
- **Issue:** `set_negative_if_absent` uses `EXISTS == 0`, so an expired positive JSON entry still present in Redis would prevent writing `"__410__"` on `EXPIRED-HIT`.
- **Fix:** Added `set_sentinel` to `CacheRepository` and `RedisCacheRepository` (with `set_negative_if_absent` fallback via `getattr` for custom mocks) to overwrite expired positive keys with `"__410__"`, keeping `set_negative_if_absent` for miss-side race protection.
- **Files modified:** `app/repositories/protocols.py`, `app/repositories/cache.py`, `app/services/redirect_service.py`
- **Verification:** `test_positive_cache_hit_expired_in_app_writes_410_sentinel` and `test_ttl_seconds_1_expiry_boundary_and_no_slug_recycling` pass.
- **Committed in:** `d43029b`

**2. [Rule 1 - Bug] Mounted `redirect.router` only when `init_dependencies=True`**
- **Found during:** Task 3 (full test suite run)
- **Issue:** Existing minimal test apps calling `create_app(..., init_dependencies=False)` mount test routes (`/probe`, `/validate`) or rely on Starlette 404/405 after `create_app`; mounting catch-all `GET /{short_code}` unconditionally intercepted those requests and returned `503 Redirect service is not initialized`.
- **Fix:** Guarded `application.include_router(redirect.router)` with `if init_dependencies:` in `app/main.py` while keeping `redirect.router` mounted last in all real and dependency-wired apps.
- **Files modified:** `app/main.py`
- **Verification:** Full test suite passed (`297 passed, 2 skipped`).
- **Committed in:** `c929f86`

---

**Total deviations:** 2 auto-fixed (1 Rule 2 missing critical, 1 Rule 1 bug)
**Impact on plan:** Both fixes were required for correctness of expired-hit sentinel caching and backward compatibility with existing minimal test apps; no scope creep.

## Self-Check: PASSED

- Created files exist on disk (`app/services/redirect_service.py`, `app/api/routers/redirect.py`, `tests/unit/test_redirect_service.py`, `tests/unit/test_redirect_api.py`).
- Commits `d43029b`, `be9d2c4`, and `c929f86` verified as ancestors of `HEAD`.
- All unit and ASGI tests plus `ruff check app tests` passed after the final code edit.
