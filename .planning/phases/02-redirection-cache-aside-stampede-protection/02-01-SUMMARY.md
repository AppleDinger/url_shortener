---
phase: 02-redirection-cache-aside-stampede-protection
plan: 01
subsystem: cache-and-repositories
tags: [redis, lua, cache-aside, stampede-lock, postgres, ttl]
requires:
  - phase: 01-foundation-schema-id-allocation-shorten-api
    provides: PostgresUrlRepository, RedisCacheRepository, RedisScripts, UrlService, Settings
provides:
  - Phase 2 redirect, cache TTL/jitter, and stampede lock Settings fields
  - CacheLookupResult value object and __404__/__410__ sentinels
  - UrlRepository.get_by_short_code without expires_at filtering
  - Lua set_negative_if_absent and unlock_if_match scripts
  - RedisCacheRepository cache-aside get/set, negative sentinel, and lock methods + compute_cache_ttl_ms
  - Best-effort write-through positive cache warming on UrlService.create_short_url
affects: [02-02, 02-03, redirect-service]
tech-stack:
  added: []
  patterns:
    - Expiry-capped jittered millisecond PX TTLs (never sending PX <= 0)
    - Lua EXISTS guard for negative caching (prevents negative-cache poisoning)
    - Lua GET == ARGV[1] DEL for UUID-safe distributed lock release
    - Best-effort write-through cache warming on POST /shorten
key-files:
  created:
    - tests/unit/test_cache_repository.py
  modified:
    - app/core/config.py
    - app/domain/models.py
    - app/repositories/protocols.py
    - app/repositories/redis_scripts.py
    - app/repositories/cache.py
    - app/repositories/url_repository.py
    - app/services/url_service.py
    - tests/fakes.py
    - tests/unit/test_url_service.py
decisions:
  - "Used SystemRandom for cache TTL jitter to satisfy ruff Bandit (S311) checks cleanly"
  - "Truncated sub-millisecond remaining expires_at (< 1ms) to 0 in compute_cache_ttl_ms so Redis never receives PX <= 0"
metrics:
  tasks: 2
  commits: 1
  completed_date: "2026-12-25"
status: complete
---

# Phase 02 Plan 01: Cache-Aside, Lua Guards & Repository Primitives Summary

Implemented Phase 2 configuration, `UrlRepository.get_by_short_code` (preserving `404` vs `410` distinction), atomic Lua scripts (`set_negative_if_absent`, `unlock_if_match`), `RedisCacheRepository` cache-aside/sentinel/lock primitives with expiry-capped jittered `PX` TTLs, and best-effort write-through cache warming in `UrlService`.

## Tasks Completed

| Task | Name | Commit | Key Files |
| ---- | ---- | ------ | --------- |
| 1 | End-to-end cache-aside, Lua guard, and repository primitives slice | `7220e02` | `app/core/config.py`, `app/domain/models.py`, `app/repositories/protocols.py`, `app/repositories/redis_scripts.py`, `app/repositories/cache.py`, `app/repositories/url_repository.py`, `app/services/url_service.py`, `tests/fakes.py` |
| 2 | Unit tests for cache TTL math, Lua scripts, and write-through warming | `7220e02` | `tests/unit/test_cache_repository.py`, `tests/unit/test_url_service.py` |

## Verification Results

- `.venv\Scripts\pytest.exe tests/unit/test_cache_repository.py tests/unit/test_url_service.py -q`: **15 passed**
- `.venv\Scripts\pytest.exe tests/unit -q`: **268 passed**
- `.venv\Scripts\ruff.exe check app tests`: **All checks passed!**

## Deviations from Plan

None - plan executed as written.

## Self-Check: PASSED

- All modified and created files exist on disk.
- Commit `7220e02` verified in git history.
- Unit tests and `ruff check` passed after final edit.
