---
phase: 03-click-telemetry-background-flush-stats-api
plan: 01
subsystem: telemetry
tags: [redis, lua, hscan, postgres, unnest, asyncio, telemetry, click-flush]

# Dependency graph
requires:
  - phase: 01-foundation-schema-url-shortening
    provides: PostgresUrlRepository, urls telemetry columns, Settings, RedisScripts
  - phase: 02-redirection-hot-path-cache-aside
    provides: RedirectService, RedirectResult with cache_status, RedisCacheRepository
provides:
  - Settings click_flush_interval_seconds, click_flush_batch_size, click_flush_timeout_seconds
  - PendingTelemetry domain dataclass and TelemetryRepository protocol
  - SWAP_PENDING_LUA and HSET_MAX_LUA atomic Redis Lua scripts
  - RedisTelemetryRepository with NO-TTL {stats}:* pending/inflight buffers and HSCAN drain
  - PostgresUrlRepository.flush_stats_batch and InMemoryUrlRepository.flush_stats_batch sorted batch updates
  - ClickFlushWorker cooperative periodic and shutdown flush loop
  - Best-effort RedirectService telemetry hook on active 301/302 redirects
affects:
  - 03-02 (Stats API, lifespan wiring for ClickFlushWorker, and RedirectService DI wiring)
  - 04-rate-limiting-multi-replica-compose-load-testing

# Actuals (#2632)
actuals:
  tokens: 11494
  tasks: 3
  commits: 3
plan_head_before: 7925e5f8a15198c48665caa01d1281e41128ff0f
plan_head_after: 9a47b7c440df96c4a95bdef50be3e4a2e01d33f0

# Tech tracking
tech-stack:
  added: []
  patterns:
    - "NO-TTL cluster-hash-tagged {stats}:* Redis hashes immune to volatile-lru eviction"
    - "Atomic Lua swap_pending (EXISTS + RENAME + SADD) and monotonic hset_max"
    - "Lexicographically sorted short_code batches for deadlock-free UPDATE ... FROM unnest(...)"
    - "Cooperative asyncio.Event background flush loop with bounded final shutdown flush"

key-files:
  created:
    - app/repositories/telemetry.py
    - app/services/click_flush.py
    - tests/unit/test_telemetry_and_flush.py
  modified:
    - app/core/config.py
    - app/domain/models.py
    - app/repositories/protocols.py
    - app/repositories/redis_scripts.py
    - app/repositories/url_repository.py
    - app/services/redirect_service.py
    - tests/fakes.py
    - tests/unit/test_redirect_service.py

key-decisions:
  - "Used cluster-hash-tagged {stats}:* keys with zero TTLs (TTL == -1) so Redis volatile-lru eviction cannot drop un-flushed click deltas"
  - "Batched HINCRBY clicks, HINCRBY hits/misses, and HSET_MAX last_access into a single non-transactional pipeline in RedisTelemetryRepository.record_redirect"
  - "Sorted aggregated short_code entries lexicographically before UPDATE ... FROM unnest(...) so concurrent replica flushes acquire row locks in deterministic order"

patterns-established:
  - "Telemetry write resilience: record_redirect logs telemetry_record_failed and never fails active 301/302 redirects"
  - "Inflight durability: drain_inflight calls SREM + DEL only after PostgreSQL flush_stats_batch succeeds"

requirements-completed:
  - STAT-01
  - STAT-02

coverage:
  - id: D1
    description: "Settings click flush configuration defaults and bounds validation"
    requirement: "STAT-02"
    verification:
      - kind: unit
        ref: "tests/unit/test_telemetry_and_flush.py#test_settings_phase3_defaults_and_validation"
        status: pass
    human_judgment: false
  - id: D2
    description: "NO-TTL Redis telemetry hashes, monotonic hset_max, and atomic swap_pending rotation"
    requirement: "STAT-01"
    verification:
      - kind: unit
        ref: "tests/unit/test_telemetry_and_flush.py#test_hset_max_is_monotonic_and_has_no_ttl"
        status: pass
      - kind: unit
        ref: "tests/unit/test_telemetry_and_flush.py#test_record_redirect_increments_no_ttl_hashes_and_swaps_atomically"
        status: pass
      - kind: unit
        ref: "tests/unit/test_telemetry_and_flush.py#test_read_inflight_and_pending_counts_sums_monotonically_across_rotations"
        status: pass
    human_judgment: false
  - id: D3
    description: "Sorted HSCAN drain, PG unnest batch flush, and ClickFlushWorker periodic/shutdown flush"
    requirement: "STAT-02"
    verification:
      - kind: unit
        ref: "tests/unit/test_telemetry_and_flush.py#test_drain_inflight_sorts_chunks_and_preserves_inflight_on_pg_failure"
        status: pass
      - kind: unit
        ref: "tests/unit/test_telemetry_and_flush.py#test_postgres_flush_stats_batch_sorts_and_maps_transient_errors"
        status: pass
      - kind: unit
        ref: "tests/unit/test_telemetry_and_flush.py#test_click_flush_worker_periodic_resilience_and_shutdown_flush"
        status: pass
      - kind: unit
        ref: "tests/unit/test_telemetry_and_flush.py#test_click_flush_worker_stop_survives_timeout_and_error"
        status: pass
    human_judgment: false
  - id: D4
    description: "RedirectService telemetry hook records active 301/302 redirects only and fails open on Redis errors"
    requirement: "STAT-01"
    verification:
      - kind: unit
        ref: "tests/unit/test_redirect_service.py#test_redirect_telemetry_records_only_active_redirects_and_never_404_or_410"
        status: pass
      - kind: unit
        ref: "tests/unit/test_redirect_service.py#test_redirect_succeeds_when_telemetry_write_fails"
        status: pass
    human_judgment: false

# Metrics
duration: 6min
completed: 2026-12-25
status: complete
---

# Phase 03 Plan 01: Telemetry Storage, Lua Scripts, ClickFlushWorker & Redirect Hook Summary

**NO-TTL `{stats}:*` Redis telemetry hashes, Lua atomic `swap_pending`/`hset_max` scripts, lexicographically sorted `UPDATE ... FROM unnest(...)` PostgreSQL flushing, cooperative `ClickFlushWorker`, and best-effort `RedirectService` hook for active `301`/`302` redirects**

## Performance

- **Duration:** 6 min
- **Started:** 2026-12-25T23:29:50Z
- **Completed:** 2026-12-25T23:35:11Z
- **Tasks:** 3
- **Files modified:** 11

## Accomplishments
- Added env-configurable `click_flush_interval_seconds=5.0`, `click_flush_batch_size=500`, and `click_flush_timeout_seconds=10.0` to `Settings`, plus `PendingTelemetry` and `TelemetryRepository`/`UrlRepository.flush_stats_batch` protocols.
- Implemented `SWAP_PENDING_LUA` and `HSET_MAX_LUA` in `RedisScripts` and built `RedisTelemetryRepository` with NO-TTL `{stats}:*` keys, single-pipeline redirect recording, monotonic pending+inflight reads, and `HSCAN`-based chunked `drain_inflight` that only calls `SREM` + `DEL` after PostgreSQL succeeds.
- Implemented `PostgresUrlRepository.flush_stats_batch` (sorted `UPDATE ... FROM unnest(...)` with `GREATEST(u.last_accessed_at, d.last_access)`), `InMemoryUrlRepository.flush_stats_batch`, `ClickFlushWorker` (cooperative `asyncio.Event` loop + bounded final flush on `stop()`), and `RedirectService` active-only telemetry recording.

## Task Commits

Each task was committed atomically:

1. **Task 1: End-to-end telemetry config, Lua scripts, TelemetryRepository, and PG batch flush** - `811541e` (feat)
2. **Task 2: Implement ClickFlushWorker, RedirectService telemetry hook, and fake flush** - `93db954` (feat)
3. **Task 3: Unit tests for NO-TTL telemetry, Lua atomics, flush recovery, and redirect hook** - `9a47b7c` (test)

## Files Created/Modified
- `app/core/config.py` - Added `click_flush_interval_seconds`, `click_flush_batch_size`, and `click_flush_timeout_seconds` fields.
- `app/domain/models.py` - Added `PendingTelemetry` frozen dataclass.
- `app/repositories/protocols.py` - Added `UrlRepository.flush_stats_batch` and `TelemetryRepository` protocol.
- `app/repositories/redis_scripts.py` - Registered `SWAP_PENDING_LUA`, `HSET_MAX_LUA`, `ensure_loaded()`, `swap_pending()`, and `hset_max()`.
- `app/repositories/telemetry.py` - Created `RedisTelemetryRepository` with NO-TTL `{stats}:*` keys, `record_redirect`, `swap_all_pending`, `read_inflight_and_pending_counts`, and `drain_inflight`.
- `app/repositories/url_repository.py` - Added sorted single-statement `PostgresUrlRepository.flush_stats_batch`.
- `app/services/click_flush.py` - Created `ClickFlushWorker` with `start()`, `flush_once()`, `_run_loop()`, and bounded `stop()`.
- `app/services/redirect_service.py` - Added optional `telemetry_repo` hook recording active `301`/`302` redirects only.
- `tests/fakes.py` - Added `flush_calls` tracking and `InMemoryUrlRepository.flush_stats_batch`.
- `tests/unit/test_telemetry_and_flush.py` - Added unit tests covering settings, NO-TTL invariant, Lua scripts, `RedisTelemetryRepository`, `PostgresUrlRepository.flush_stats_batch`, and `ClickFlushWorker`.
- `tests/unit/test_redirect_service.py` - Added unit tests verifying telemetry on active `301`/`302`, exclusion of `404`/`410`, and fail-open behavior on telemetry errors.

## Decisions Made
None - followed plan as specified.

## Deviations from Plan

None - plan executed exactly as written.

## Issues Encountered
- Initial unit test mocks for broken Redis pipelines used bare `MagicMock` objects which lacked an awaitable `evalsha` method when `AsyncScript.__call__` checked `isinstance(client, Pipeline)`; switched those test mocks to real `redis_client.pipeline(transaction=False)` instances with mocked `execute` methods.

## User Setup Required

None - no external service configuration required.

## Next Phase Readiness
- Ready for Phase 03 Plan 02 (`StatsService`, `GET /api/v1/stats/{short_code}`, `ClickFlushWorker` lifespan wiring, and `RedirectService` telemetry DI wiring).
- All 311 unit tests (`tests/unit`) and `ruff check app tests` pass cleanly.

## Self-Check: PASSED
- Verified all created/modified files exist on disk.
- Verified commits `811541e`, `93db954`, and `9a47b7c` are ancestors of `HEAD`.
- Verified `.venv\Scripts\pytest.exe tests/unit/test_telemetry_and_flush.py tests/unit/test_redirect_service.py tests/unit/test_redirect_api.py -q` (42 passed), `.venv\Scripts\pytest.exe tests/unit -q` (311 passed), and `.venv\Scripts\ruff.exe check app tests` (All checks passed!).

---
*Phase: 03-click-telemetry-background-flush-stats-api*
*Completed: 2026-12-25*
