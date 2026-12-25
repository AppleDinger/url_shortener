---
phase: 01-core-shortening-slice-schema-readiness
plan: 03
subsystem: domain-and-id-allocator
tags: [base62, ssrf, url-validation, alias-validation, redis-lua, hilo-allocator, protocols]
dependency_graph:
  requires:
    - 01-01
  provides:
    - Frozen Base62 codec and namespace bounds (FIRST_AUTO_ID, MAX_CUSTOM_ID, MAX_BIGINT)
    - Case-insensitive reserved-slug and regex custom alias validator
    - Layered SSRF-safe URL validator preserving input URLs verbatim
    - UrlRepository, IdSequenceStore, and CacheRepository protocols
    - Centralized RedisScripts Lua registry (alloc_block, seed_floor) and RedisCacheRepository
    - HiLoIdAllocator with asyncio.Lock, PG HWM persistence, and Redis recovery
  affects:
    - 01-04
tech_stack:
  added: []
  patterns:
    - Pure domain validation without DNS syscalls or Pydantic URL mutation
    - Protocol-decoupled repository boundaries for unit/integration testability
    - Standalone Redis Lua EVALSHA scripts preserving NO-TTL id:seq key
key_files:
  created:
    - app/domain/base62.py
    - app/domain/alias_validator.py
    - app/domain/models.py
    - app/domain/url_validator.py
    - app/repositories/__init__.py
    - app/repositories/protocols.py
    - app/repositories/redis_scripts.py
    - app/repositories/cache.py
    - app/services/__init__.py
    - app/services/id_allocator.py
    - tests/unit/test_base62.py
    - tests/unit/test_alias_validator.py
    - tests/unit/test_url_validator.py
    - tests/unit/test_id_allocator.py
  modified: []
decisions:
  - "Map Redis INCRBY 64-bit integer overflow ResponseError in RedisScripts.alloc_block directly to ServiceUnavailableError alongside the HiLoIdAllocator MAX_BIGINT guard"
metrics:
  duration: "~10m"
  completed_date: "2026-12-25"
status: complete
actuals:
  tasks: 3
  commits: 3
  plan_head_before: "5d12fcf77b6bc73cfa8a532a088cbd4e738442f8"
  plan_head_after: "ac97efb141ff2126e7a99e4857bac2369098d9fa"
---

# Phase 01 Plan 03: Domain Validators & Hi/Lo ID Allocator Summary

Implemented the pure domain layer (frozen Base62 codec, custom alias/reserved-slug validator, SSRF-safe URL validator, and `UrlRecord`) and the Redis Lua-backed `HiLoIdAllocator` with PostgreSQL high-water-mark recovery, verified by 196 passing unit tests.

## What Was Built

- **Base62 Codec & Domain Model (`app/domain/base62.py`, `app/domain/models.py`):**
  - Froze `ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"`, `FIRST_AUTO_ID = 62**6`, `MAX_CUSTOM_ID = 62**6 - 1`, and `MAX_BIGINT = 2**63 - 1`.
  - Implemented `encode`/`decode` rejecting booleans, negative values, empty strings, and invalid characters.
  - Defined `@dataclass(frozen=True, slots=True) class UrlRecord`.
- **Custom Alias Validator (`app/domain/alias_validator.py`):**
  - Enforced case-insensitive checks against all 12 `RESERVED_SLUGS` (`ReservedAliasError`, 422 `reserved_alias`) prior to `ALIAS_PATTERN.fullmatch` (`^[A-Za-z0-9_-]{3,32}$`, `AliasValidationError`, 422 `validation_error`), preventing trailing-newline regex bypasses.
- **SSRF-Safe URL Validator (`app/domain/url_validator.py`):**
  - Implemented `validate_long_url` without DNS syscalls or URL mutation, enforcing `MAX_URL_LENGTH = 2048`, `http`/`https` schemes, zero control characters/CRLF/backslashes/userinfo/`//` protocol-relative tricks, valid port bounds (`1..65535`), RFC hostname syntax, `BLOCK_SELF_REDIRECTS` host+port matching against `BASE_URL`, IPv4-mapped IPv6 unwrapping, pure-Python POSIX `inet_aton` legacy IPv4 literal parsing (decimal/hex/octal/shorthand), and `not ip.is_global` blocking (loopback, RFC1918, link-local, CGNAT `100.64.0.0/10`, ULA, unspecified).
  - `allow_private_urls=True` relaxes IP/localhost checks only while keeping scheme, control-char, backslash, userinfo, and self-redirect checks active.
- **Repository Protocols, Redis Lua Scripts & `HiLoIdAllocator` (`app/repositories/*`, `app/services/id_allocator.py`):**
  - Defined `UrlRepository`, `IdSequenceStore`, and `CacheRepository` protocols.
  - Centralized `ALLOC_BLOCK_LUA` and `SEED_FLOOR_LUA` in `RedisScripts` (never setting a TTL on `id:seq`) and wrapped them in `RedisCacheRepository` + `create_redis_client`.
  - Implemented `HiLoIdAllocator` with `asyncio.Lock` serialization, PostgreSQL HWM persistence per block, cold-start/deletion recovery via `bootstrap_allocator_hwm` + `seed_floor`, and `reset_and_recover` stale-block invalidation.

## Verification

- `.venv\Scripts\pytest.exe tests/unit/test_base62.py tests/unit/test_alias_validator.py tests/unit/test_url_validator.py tests/unit/test_id_allocator.py -q`: **196 passed** (including real Lua script execution via `fakeredis[lua]` + `lupa==2.9`).
- `.venv\Scripts\ruff.exe check app/domain app/repositories app/services tests/unit/test_base62.py tests/unit/test_alias_validator.py tests/unit/test_url_validator.py tests/unit/test_id_allocator.py`: **All checks passed!**
- `.venv\Scripts\ruff.exe format --check ...`: **16 files already formatted**.

## Deviations from Plan

### Auto-fixed Issues

**1. [Rule 1 - Bug] Handle Redis 64-bit integer overflow `ResponseError` on `INCRBY`**
- **Found during:** Task 3 (`test_max_bigint_guard_raises_service_unavailable`)
- **Issue:** When `id:seq` is near `MAX_BIGINT` (`2^63 - 1`), Redis's `INCRBY` raises `redis.exceptions.ResponseError: increment or decrement would overflow` before returning a value to `HiLoIdAllocator._refill_locked`.
- **Fix:** Caught `ResponseError` containing `"overflow"` in `RedisScripts.alloc_block` and raised `ServiceUnavailableError("Allocated ID block exceeds valid BIGINT bounds")`.
- **Files modified:** `app/repositories/redis_scripts.py`
- **Commit:** `ac97efb`

## Self-Check: PASSED

- All 14 created files verified on disk.
- Task commits verified as ancestors of `HEAD`: `ae109d1`, `aab35b2`, `ac97efb`.
- `ROADMAP.md`, `STATE.md`, and `Long` left untouched.
