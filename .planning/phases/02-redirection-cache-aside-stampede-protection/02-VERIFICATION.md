---
phase: 02-redirection-cache-aside-stampede-protection
verified: 2026-12-25T23:25:00Z
status: passed
score: 5/5 must-haves verified
covered_files:
  - .planning/phases/02-redirection-cache-aside-stampede-protection/02-01-PLAN.md
  - .planning/phases/02-redirection-cache-aside-stampede-protection/02-01-SUMMARY.md
  - .planning/phases/02-redirection-cache-aside-stampede-protection/02-02-PLAN.md
  - .planning/phases/02-redirection-cache-aside-stampede-protection/02-02-SUMMARY.md
  - app/api/dependencies.py
  - app/api/middleware.py
  - app/api/routers/redirect.py
  - app/core/config.py
  - app/domain/models.py
  - app/main.py
  - app/repositories/cache.py
  - app/repositories/protocols.py
  - app/repositories/redis_scripts.py
  - app/repositories/url_repository.py
  - app/services/redirect_service.py
  - app/services/url_service.py
  - tests/fakes.py
  - tests/unit/test_cache_repository.py
  - tests/unit/test_redirect_api.py
  - tests/unit/test_redirect_service.py
  - tests/unit/test_url_service.py
covered_digest: "v4:sha256:d43ed7bb254c06d2339f37a4ef4924632461268670b055a98e0eb33b5617b9b3"
behavior_unverified: 0
overrides_applied: 0
---

# Phase 2: Redirection, Cache-Aside & Stampede Protection Verification Report

**Phase Goal:** Callers can resolve short links at low latency with configurable `302`/`301` redirect semantics, accurate `404`/`410` lifecycle handling, resilient Redis caching with negative-cache race safety, and hot-key stampede protection.
**Verified:** 2026-12-25T23:25:00Z
**Status:** passed
**Re-verification:** No — initial verification (post `02-REVIEW.md` remediation commits `1f5520c`..`7e1ab1e`)

## Goal Achievement

### Observable Truths (ROADMAP Success Criteria)

| # | Truth | Status | Evidence |
| --- | --- | --- | --- |
| 1 | `GET /{short_code}` returns the configured default `302 Found` (`Cache-Control: private, no-store`), accepts `?redirect=301|302` (`301` sets `Cache-Control: public, max-age=...` capped to remaining TTL and `REDIRECT_301_MAX_AGE`), and never shadows fixed routes (`/healthz`, `/api/v1/*`, `/docs`, `/openapi.json`) with `redirect_slashes=False`. | ✓ VERIFIED | `app/core/config.py` defines `redirect_status_code` (`301`/`302`, default `302`) and `redirect_301_max_age` (`300`). `app/services/redirect_service.py` enforces `?redirect=301|302` (`422 validation_error` otherwise) and `_build_cache_control` (`private, no-store` on `302`; `public, max-age=min(redirect_301_max_age, remaining)` on `301`). `app/api/routers/redirect.py` uses `RedirectResponse` (percent-encoding non-ASCII `Location` headers). `app/main.py` sets `redirect_slashes=False` and mounts `redirect.router` last after `health.router` and `shorten.router`. Verified by `test_redirect_api.py` and `test_redirect_service.py`. |
| 2 | Missing short codes return `404 Not Found` (`Cache-Control: no-store`) and expired links return `410 Gone` without recycling slugs — including on cache hits, because `url:{code}` entries use jittered millisecond `PX` TTLs capped to remaining `expires_at` and re-verify `expires_at` in-app on every hit. | ✓ VERIFIED | `PostgresUrlRepository.get_by_short_code` (`app/repositories/url_repository.py`) queries `WHERE short_code = $1` without filtering `expires_at`. `compute_cache_ttl_ms` (`app/repositories/cache.py`) normalizes UTC datetimes via `_ensure_utc`, applies `SystemRandom` jitter with `100ms` floor, caps to `remaining_ms`, and returns `0` when expired (`set_positive_url`/`set_negative_if_absent`/`set_sentinel` skip `PX <= 0`). `RedirectService._handle_cache_hit` verifies `expires_at <= now` in-app, overwrites with `"__410__"` via `set_sentinel`, and raises `UrlGoneError` (`410`). `ALIAS_PATTERN` pre-filter rejects malformed slugs with `404` (`X-Cache: BYPASS`) before Redis/PG. Verified by `test_cache_repository.py`, `test_redirect_service.py`, and `test_redirect_api.py` (`test_ttl_seconds_1_expiry_boundary_and_no_slug_recycling`). |
| 3 | Missing and expired lookups cache short-TTL `"__404__"` / `"__410__"` sentinels under `url:{code}` to mitigate cache penetration; `POST /api/v1/shorten` atomically overwrites stale `"__404__"` entries and miss-side cache writes use a Lua guard so concurrent misses cannot poison newly created links. | ✓ VERIFIED | `RedisScripts` (`app/repositories/redis_scripts.py`) registers `SET_NEGATIVE_IF_ABSENT_LUA` (`EXISTS == 0` guard before `SET PX`). `RedirectService._load_and_backfill` writes `"__404__"`/`"__410__"` through `set_negative_if_absent`. `UrlService._warm_cache` (`app/services/url_service.py`) performs best-effort `set_positive_url` write-through after DB insert, atomically overwriting `"__404__"` while swallowing Redis errors cleanly. Verified by `test_set_negative_if_absent_prevents_negative_cache_poisoning`, `test_negative_cache_poisoning_race_prevented_by_lua_guard`, `test_404_then_shorten_write_through_overwrites_negative_sentinel`, and `test_url_service.py`. |
| 4 | Concurrent cache misses on the same hot key are protected by a Redis `SET NX PX` lock with UUID compare-and-delete Lua unlock, bounded wait/fallback, and jittered TTLs so PostgreSQL avoids thundering-herd spikes. | ✓ VERIFIED | `RedisCacheRepository.acquire_url_lock` uses `SET lock:url:{code} <uuid> NX PX <lock_ttl_ms>` (`2000ms` default); `release_url_lock` uses `UNLOCK_IF_MATCH_LUA` (`GET == ARGV[1]` before `DEL`). `RedirectService._handle_cache_miss` double-checks cache under lock, releases in `finally`, and bounds lock losers to `lock_wait_attempts` (`4`) x `lock_wait_sleep_ms` (`25ms`) before DB fallback. Verified by `test_stampede_lock_coalesces_concurrent_cold_requests` (20 concurrent calls -> 1 PG query, 1 `MISS`, 19 `HIT`), `test_lock_loser_falls_back_to_pg_when_wait_budget_exhausted`, and `test_distributed_lock_acquire_and_token_safe_release`. |
| 5 | Every redirect response includes `X-Cache` (`HIT` \| `MISS` \| `NEG-HIT` \| `EXPIRED-HIT` \| `BYPASS`), `X-Replica-ID`, and `X-Request-ID` headers reflecting the lookup outcome. | ✓ VERIFIED | `RedirectResponse` (`app/api/routers/redirect.py`) emits `X-Cache`; `NotFoundError`/`UrlGoneError` carry `X-Cache` and `Cache-Control: no-store` into `app/api/errors.py`. `RequestContextMiddleware` (`app/api/middleware.py`) resets `state["cache_status"] = "NONE"` per request, attaches `X-Request-ID` and `X-Replica-ID` to every response, and logs `cache_status` via `structlog`. Redis errors fail open to PostgreSQL with `X-Cache: BYPASS` and `redis_cache_bypass` warning logs without masking PG `503` errors. Verified by `test_redirect_api.py` and `test_redirect_service.py`. |

**Score:** 5/5 truths verified (0 present, behavior-unverified)

### Required Artifacts

| Artifact | Expected | Status | Details |
| --- | --- | --- | --- |
| `app/core/config.py` | Phase 2 redirect, cache TTL, jitter, and lock `Settings` fields | ✓ VERIFIED | Validates `redirect_status_code` (`301`/`302`), `redirect_301_max_age`, positive/404/410 TTLs, `cache_ttl_jitter_ratio`, and lock parameters. |
| `app/domain/models.py` | `CacheLookupResult` & `__404__`/`__410__` sentinels | ✓ VERIFIED | Frozen dataclass `CacheLookupResult(slots=True)` and sentinel constants defined and used. |
| `app/repositories/protocols.py` | `UrlRepository.get_by_short_code` & `CacheRepository` extensions | ✓ VERIFIED | Protocol covers `get_url_entry`, `set_positive_url`, `set_negative_if_absent`, `set_sentinel`, `acquire_url_lock`, `release_url_lock`. |
| `app/repositories/redis_scripts.py` | `SET_NEGATIVE_IF_ABSENT_LUA` and `UNLOCK_IF_MATCH_LUA` scripts | ✓ VERIFIED | Registered via `redis.register_script` (`EVALSHA`), translating `RedisError` to `ServiceUnavailableError`. |
| `app/repositories/cache.py` | `RedisCacheRepository` cache-aside, sentinel, lock, and `compute_cache_ttl_ms` | ✓ VERIFIED | UTC normalization, `SystemRandom` jitter, `PX <= 0` guards, JSON/sentinel decoding, and lock operations. |
| `app/repositories/url_repository.py` | `PostgresUrlRepository.get_by_short_code` | ✓ VERIFIED | Parameterized lookup on `short_code` preserving expired rows for `410` handling; transient PG errors raise `ServiceUnavailableError`. |
| `app/services/url_service.py` | Best-effort write-through positive cache warming | ✓ VERIFIED | `_warm_cache` warms `url:{code}` on both custom alias and auto-ID creation paths without failing `201` on Redis errors. |
| `app/services/redirect_service.py` | `RedirectService` Cache-Aside, expiry, stampede lock, and fail-open | ✓ VERIFIED | Full `HIT`/`MISS`/`NEG-HIT`/`EXPIRED-HIT`/`BYPASS` decision tree with targeted Redis fail-open. |
| `app/api/dependencies.py`, `app/api/routers/redirect.py`, `app/api/middleware.py`, `app/main.py` | Dependency provider, `GET /{short_code}`, context reset, and router order | ✓ VERIFIED | `RedirectResponse` handles non-ASCII `Location`; `RequestContextMiddleware` resets `cache_status`; `redirect.router` mounted last under `redirect_slashes=False`. |
| `tests/fakes.py`, `tests/unit/test_cache_repository.py`, `tests/unit/test_redirect_service.py`, `tests/unit/test_redirect_api.py`, `tests/unit/test_url_service.py` | Offline unit & ASGI test coverage | ✓ VERIFIED | All unit and ASGI contract tests pass against `InMemoryUrlRepository`, `fakeredis[lua]`, and `LifespanManager`. |

### Key Link Verification

| From | To | Via | Status | Details |
| --- | --- | --- | --- | --- |
| `app/repositories/cache.py` | `app/repositories/redis_scripts.py` | `set_negative_if_absent` and `unlock_if_match` | ✓ WIRED | Verified by `gsd-tools query verify.key-links` and unit tests. |
| `app/services/url_service.py` | `app/repositories/cache.py` | `_warm_cache` -> `set_positive_url` | ✓ WIRED | Verified by `gsd-tools query verify.key-links` and `test_url_service.py` / `test_redirect_api.py`. |
| `app/api/routers/redirect.py` | `app/services/redirect_service.py` | `Depends(get_redirect_service)` -> `resolve_redirect` | ✓ WIRED | Verified by `gsd-tools query verify.key-links` and `test_redirect_api.py`. |
| `app/main.py` | `app/api/routers/redirect.py` | `include_router(redirect.router)` mounted last | ✓ WIRED | Verified by `gsd-tools query verify.key-links` and OpenAPI path inspection (`['/healthz', '/api/v1/shorten', '/{short_code}']`). |

### Data-Flow Trace (Level 4)

| Artifact | Data Variable | Source | Produces Real Data | Status |
| --- | --- | --- | --- | --- |
| `app/api/routers/redirect.py` | `result.long_url` (`Location`), `result.cache_status` (`X-Cache`) | `RedirectService.resolve_redirect` -> `RedisCacheRepository.get_url_entry` / `UrlRepository.get_by_short_code` | Yes (real cache/DB records, no hardcoded targets) | ✓ FLOWING |
| `app/services/url_service.py` | `record` (`url:{code}` warm payload) | `UrlRepository.insert_url` -> `RedisCacheRepository.set_positive_url` | Yes (persisted record values + computed `PX` TTL) | ✓ FLOWING |

### Behavioral Spot-Checks

| Behavior | Command | Result | Status |
| --- | --- | --- | --- |
| Full test suite | `.venv\Scripts\pytest.exe -v` | `300 passed, 2 skipped in 4.20s` (2 live PG/Redis integration tests skipped without Docker services) | ✓ PASS |
| Linter check | `.venv\Scripts\ruff.exe check app tests` | `All checks passed!` | ✓ PASS |
| App factory & route precedence | `.venv\Scripts\python.exe -c "from app.main import create_app; app = create_app(); print('redirect_slashes:', app.router.redirect_slashes); print('openapi_paths:', list(app.openapi()['paths'].keys()))"` | `redirect_slashes: False`, `openapi_paths: ['/healthz', '/api/v1/shorten', '/{short_code}']` | ✓ PASS |
| Artifacts & Key-Links (`02-01` & `02-02`) | `node .agents/gsd-core/bin/gsd-tools.cjs query verify.artifacts / verify.key-links` | `6/6` artifacts and `2/2` key links passed on both plans | ✓ PASS |

### Requirements Coverage

| Requirement | Source Plan | Description | Status | Evidence |
| --- | --- | --- | --- | --- |
| `REDR-01` | `02-02` | `GET /{short_code}` default `302` (`private, no-store`), `?redirect=301|302` (`301` `public, max-age=...` capped to TTL & `REDIRECT_301_MAX_AGE`) | ✓ SATISFIED | `app/api/routers/redirect.py`, `app/services/redirect_service.py`, `tests/unit/test_redirect_api.py` |
| `REDR-02` | `02-02` | `404` (`no-store`) on missing, `410` on expired without recycling slugs, catch-all mounted last with `redirect_slashes=False` | ✓ SATISFIED | `app/services/redirect_service.py`, `app/repositories/url_repository.py`, `app/main.py`, `tests/unit/test_redirect_api.py` |
| `CACH-01` | `02-01`, `02-02` | Redis Cache-Aside (`url:{code}`) with jittered `PX` TTLs capped to `expires_at` and in-app expiry re-verification | ✓ SATISFIED | `app/repositories/cache.py`, `app/services/redirect_service.py`, `tests/unit/test_cache_repository.py`, `tests/unit/test_redirect_service.py` |
| `CACH-02` | `02-01`, `02-02` | `"__404__"`/`"__410__"` negative sentinels, write-through overwrite on shorten, Lua miss-race guard (`SET_NEGATIVE_IF_ABSENT_LUA`) | ✓ SATISFIED | `app/repositories/redis_scripts.py`, `app/services/url_service.py`, `app/services/redirect_service.py`, `tests/unit/test_redirect_service.py` |
| `CACH-03` | `02-01`, `02-02` | Hot-key stampede lock (`SET NX PX` + UUID `UNLOCK_IF_MATCH_LUA`) with bounded wait/fallback and jittered TTLs | ✓ SATISFIED | `app/repositories/redis_scripts.py`, `app/repositories/cache.py`, `app/services/redirect_service.py`, `tests/unit/test_redirect_service.py` |
| `CACH-04` | `02-02` | `X-Cache` (`HIT\|MISS\|NEG-HIT\|EXPIRED-HIT\|BYPASS`), `X-Replica-ID`, `X-Request-ID` headers on redirect responses | ✓ SATISFIED | `app/api/routers/redirect.py`, `app/api/errors.py`, `app/api/middleware.py`, `tests/unit/test_redirect_api.py` |

### `02-REVIEW.md` Findings Remediation Check

| Review ID | Severity | Finding | Current Codebase Status |
| --- | --- | --- | --- |
| `CR-01` | Critical | Unencoded `Location` header crashed `GET /{short_code}` (`500`) on non-ASCII `long_url` | ✓ FIXED (`1f5520c`): `RedirectResponse` in `app/api/routers/redirect.py`; tested in `test_redirect_percent_encodes_non_ascii_location_header`. |
| `WR-01` | Warning | `RequestContextMiddleware` leaked `cache_status` across requests sharing `scope["state"]` | ✓ FIXED (`781b1c8`): `state["cache_status"] = "NONE"` unconditionally reset in `app/api/middleware.py`; tested in `test_request_context_resets_cache_status_across_sequential_requests`. |
| `WR-02` | Warning | `compute_cache_ttl_ms` did not normalize naive `datetime` values to UTC | ✓ FIXED (`3eb7479`): `_ensure_utc` added in `app/repositories/cache.py`; tested in `test_compute_cache_ttl_ms_normalizes_naive_datetimes_to_utc`. |
| `WR-03` | Warning | Unreachable `getattr(..., "set_sentinel", None)` and broken `set_negative_if_absent` fallback in `RedirectService` | ✓ FIXED (`c42c6ee`): direct `await self._cache_repo.set_sentinel(...)` call in `app/services/redirect_service.py`. |
| `WR-04` | Warning | Phase 2 test helpers instantiated `Settings(...)` without `_env_file=None` | ✓ FIXED (`7e1ab1e`): `_env_file=None` passed in `tests/unit/test_redirect_service.py` and `tests/unit/test_redirect_api.py`. |

### Anti-Patterns Found

| File | Line | Pattern | Severity | Impact |
| --- | --- | --- | --- | --- |
| — | — | Debt-marker scan (`TBD\|FIXME\|XXX\|TODO\|HACK\|PLACEHOLDER`) across Phase 2 `app/` files | — | 0 matches found. |

### Human Verification Required

None — all Phase 2 behavioral invariants, edge cases, concurrency races, and error contracts are verified by automated unit and ASGI tests.

### Environment Notes (Live PostgreSQL & Redis)

- Docker and live PostgreSQL/Redis instances are not running in this local Windows environment, so the 2 existing `@pytest.mark.integration` tests (`tests/integration/test_migrations_pg.py::test_migrations_idempotent_and_schema_invariants` and `tests/integration/test_shorten_live.py::test_live_shorten_and_redis_recovery`) were cleanly skipped (`300 passed, 2 skipped`).
- Live multi-replica Docker Compose (`postgres:18-alpine`, `redis:8-alpine`, `migrate`, 3 API replicas, `nginx:1.30-alpine`) and live end-to-end verification remain scheduled for Phases 4 (`OPSV-04`) and 5 (`DOCS-01`, `DOCS-02`).

---
_Verified: 2026-12-25T23:25:00Z_
_Verifier: the agent (gsd-verifier)_
