---
phase: 02-redirection-cache-aside-stampede-protection
reviewed: 2026-12-25T23:16:30Z
depth: deep
files_reviewed: 17
files_reviewed_list:
  - app/core/config.py
  - app/domain/models.py
  - app/repositories/protocols.py
  - app/repositories/redis_scripts.py
  - app/repositories/cache.py
  - app/repositories/url_repository.py
  - app/services/url_service.py
  - app/services/redirect_service.py
  - app/api/dependencies.py
  - app/api/routers/redirect.py
  - app/api/middleware.py
  - app/main.py
  - tests/fakes.py
  - tests/unit/test_cache_repository.py
  - tests/unit/test_redirect_service.py
  - tests/unit/test_redirect_api.py
  - tests/unit/test_url_service.py
findings:
  critical: 1
  warning: 4
  info: 3
  total: 8
  necessity: 1
status: findings
---

# Phase 02: Code Review Report

**Reviewed:** 2026-12-25T23:16:30Z
**Depth:** deep
**Files Reviewed:** 17
**Status:** findings

## Narrative Findings (AI reviewer)

## Summary

Phase 2 delivers `GET /{short_code}`, Redis Cache-Aside (`url:{code}`) with jittered millisecond `PX` TTLs capped to `expires_at`, `"__404__"` / `"__410__"` negative caching, Lua-guarded negative writes and UUID-safe lock release, `SET NX PX` stampede protection, fail-open PostgreSQL fallback (`X-Cache: BYPASS`), and clean route ordering with `redirect_slashes=False`.

Existing unit and ASGI tests (`297 passed, 2 deselected`) and `ruff check app tests` pass, and the core concurrency invariants (negative-cache poisoning guard, stampede lock coalescing, in-app expiry verification, and PostgreSQL `503` propagation) are solid. However, adversarial review uncovered **1 Critical bug** (`GET /{short_code}` crashes with HTTP `500` on valid non-ASCII `long_url` values accepted by `POST /api/v1/shorten`), **4 Warnings** (cross-request `cache_status` state leak in `RequestContextMiddleware` under `LifespanManager`, naive-datetime `TypeError` risk in `compute_cache_ttl_ms`, an unnecessary/broken `set_sentinel` fallback in `RedirectService`, and `.env` leakage in Phase 2 test settings), plus **3 Info** items.

## Critical Issues

### CR-01: Unencoded `Location` header crashes `GET /{short_code}` with HTTP 500 on non-ASCII destination URLs

**File:** `app/api/routers/redirect.py:36-43` (cross-reference: `app/domain/url_validator.py:86-166`)
**Issue:** `validate_long_url` accepts non-ASCII Unicode characters in URL paths, query strings, and fragments (e.g., `https://example.com/日本語` or `https://example.com/café`), so `POST /api/v1/shorten` persists them and returns `201 Created`. In `redirect_short_url`, `Response(..., headers={"Location": result.long_url, ...})` passes the raw string directly to Starlette's `init_headers`, which encodes header values with `latin-1`.
- For characters above `U+00FF` (e.g. `https://example.com/日本語`), `GET /{short_code}` raises `UnicodeEncodeError: 'latin-1' codec can't encode characters` and returns `500 Internal Server Error` (`internal_error`), verified directly via ASGI test.
- For characters in `U+0080..U+00FF` (e.g. `https://example.com/café`), Starlette emits raw Latin-1 bytes (`0xe9`) in `Location` instead of UTF-8 percent-encoded `%C3%A9` per RFC 3986 / RFC 9110.

**Fix:** Use Starlette's `RedirectResponse` (which percent-encodes `Location` via `urllib.parse.quote(..., safe=":/%#?=@[]!$&'()*+,;")`) or explicitly quote `result.long_url` before setting the header:
```python
from fastapi.responses import RedirectResponse

    return RedirectResponse(
        url=result.long_url,
        status_code=result.status_code,
        headers={
            "Cache-Control": result.cache_control,
            "X-Cache": result.cache_status,
        },
    )
```

## Warnings

### WR-01: `RequestContextMiddleware` leaks previous `cache_status` across requests sharing `scope["state"]`

**File:** `app/api/middleware.py:40` (triggered by `app/api/routers/redirect.py:29,34`)
**Issue:** `RequestContextMiddleware.__call__` initializes `state.setdefault("cache_status", "NONE")`. When an ASGI harness shares `scope["state"]` across requests (such as `asgi_lifespan.LifespanManager`, used throughout `tests/unit/test_redirect_api.py` and `tests/integration/test_shorten_live.py`), a `GET /{short_code}` request sets `state["cache_status"] = "HIT"`, and subsequent requests that do not reach `redirect_short_url` (e.g. `GET /abc123?redirect=` returning `422` during FastAPI query validation, `POST /api/v1/shorten`, or `GET /healthz`) inherit `"cache_status": "HIT"` in their `request_completed` JSON log. Verified directly: `GET /abc123?redirect=` returned `422` while logging `"cache_status": "HIT"`.
**Fix:** Reset `cache_status` unconditionally on every HTTP request in `app/api/middleware.py:40`:
```python
        state["request_id"] = request_id
        state["replica_id"] = self.replica_id
        state["cache_status"] = "NONE"
```

### WR-02: `compute_cache_ttl_ms` does not normalize naive `datetime` values to UTC

**File:** `app/repositories/cache.py:42-48`
**Issue:** `RedirectService` normalizes `expires_at` with `_ensure_utc` (`app/services/redirect_service.py:39-42`) before subtracting `now = datetime.now(UTC)`. However, `compute_cache_ttl_ms` computes `(expires_at - current_now).total_seconds()` directly against `current_now = now or datetime.now(UTC)` without normalizing naive datetimes. If a repository fake or caller supplies a naive `expires_at` (or naive `now` with aware `expires_at`), Python raises `TypeError: can't subtract offset-naive and offset-aware datetimes`.
**Fix:** Normalize both `expires_at` and `current_now` to UTC inside `compute_cache_ttl_ms`:
```python
def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
```

### WR-03: Impossible-state guard — `getattr(..., "set_sentinel", None)` and broken `set_negative_if_absent` fallback

**File:** `app/services/redirect_service.py:251-257`
**Category:** necessity
**Issue:** After narrowing `self._cache_repo` on line 246 (`if self._cache_repo is None: return`), `self._cache_repo` has type `CacheRepository` (`app/repositories/protocols.py:60-66`), which already requires `set_sentinel(...)` as a protocol method, implemented by `RedisCacheRepository` (`app/repositories/cache.py:143-153`). Furthermore, the `else:` branch calls `set_negative_if_absent` (which uses `EXISTS == 0` in `SET_NEGATIVE_IF_ABSENT_LUA`, `app/repositories/redis_scripts.py:35-41`) immediately after `_handle_cache_hit` read an existing expired positive entry at `url:{short_code}`, so the fallback could never overwrite the expired key anyway.
**Fix:** Remove the `getattr` check and fallback branch, and call `await self._cache_repo.set_sentinel(short_code, EXPIRED_410_SENTINEL, ttl_ms)` directly.

### WR-04: Phase 2 unit/ASGI tests instantiate `Settings(...)` without `_env_file=None`

**File:** `tests/unit/test_redirect_service.py:44`, `tests/unit/test_redirect_api.py:31,129,211`
**Issue:** `Settings` (`app/core/config.py:19`) reads `.env` by default (`env_file=".env"`). Unlike `tests/conftest.py:12` (`make_settings`, which passes `_env_file=None`), the Phase 2 test helpers instantiate `Settings(...)` directly. Any developer or Compose `.env` file in the working directory setting `REDIRECT_STATUS_CODE=301` or custom TTL/cache bounds will silently override test expectations and cause environment-dependent failures.
**Fix:** Pass `_env_file=None` in `Settings(...)` calls (or reuse `make_settings` from `tests/conftest.py`).

## Info

### IN-01: `get_url_entry` coerces non-string `long_url` values with `str(...)`

**File:** `app/repositories/cache.py:94-110`
**Issue:** If a JSON entry in Redis contains a non-dict or `"long_url": null`, `str(long_url)` silently turns `None` into `"None"` instead of treating the entry as corrupt (`return None`).
**Fix:** Guard `if not isinstance(payload, dict) or not isinstance(long_url, str): return None` and check `isinstance(expires_raw, str)` before `datetime.fromisoformat`.

### IN-02: `_bypass_headers` helper name is misleading for `MISS`, `NEG-HIT`, and `EXPIRED-HIT`

**File:** `app/services/redirect_service.py:62-63,119,121,126,204,212`
**Issue:** `_bypass_headers(cache_status="BYPASS")` is used to emit `{"X-Cache": ..., "Cache-Control": "no-store"}` for `MISS`, `NEG-HIT`, `EXPIRED-HIT`, and `BYPASS` error responses.
**Fix:** Rename `_bypass_headers` to `_error_cache_headers` for clarity.

### IN-03: Redundant `isinstance(redirect_override, bool)` check against `(301, 302)`

**File:** `app/services/redirect_service.py:90`
**Issue:** In Python `True == 1` and `False == 0`, neither of which is in `(301, 302)`, so `redirect_override not in (301, 302)` already rejects booleans without an explicit `isinstance(..., bool)` guard.
**Fix:** Optional simplification to `if redirect_override not in (301, 302):`.

---

_Reviewed: 2026-12-25T23:16:30Z_
_Reviewer: the agent (gsd-code-reviewer)_
_Depth: deep_
