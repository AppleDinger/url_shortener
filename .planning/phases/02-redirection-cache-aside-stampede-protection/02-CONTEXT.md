# Phase 2: Redirection, Cache-Aside & Stampede Protection - Context

**Gathered:** 2026-12-25
**Status:** Ready for planning

<domain>
## Phase Boundary

Deliver `GET /{short_code}` with configurable `302`/`301` redirect semantics (`?redirect=301|302`), `404`/`410` lifecycle handling without slug recycling, Redis Cache-Aside (`url:{code}`) with jittered millisecond `PX` TTLs capped to remaining `expires_at`, `"__404__"` / `"__410__"` negative caching with write-through overwrite and Lua miss-race guard, `SET NX PX` stampede locking with UUID Lua unlock, and `X-Cache` / `X-Replica-ID` / `X-Request-ID` headers.

</domain>

<decisions>
## Implementation Decisions

### Decided autonomously
- [Cache TTLs] Q: "Positive, negative, and jitter defaults?" → Selected: "CACHE_POSITIVE_TTL_SECONDS=3600, CACHE_NEGATIVE_404_TTL_SECONDS=45, CACHE_EXPIRED_410_TTL_SECONDS=300, CACHE_TTL_JITTER_RATIO=0.1 (clamped >= 100ms for Redis PX)" — env-configurable settings defaults
- [Stampede Lock] Q: "Lock TTL and bounded wait budget?" → Selected: "LOCK_TTL_MS=2000, LOCK_WAIT_ATTEMPTS=4, LOCK_WAIT_SLEEP_MS=25 (~100ms max wait before DB fallback)" — env-configurable settings defaults
- [Query Validation] Q: "Invalid ?redirect= query value?" → Selected: "Return 422 validation_error plain JSON for any value other than 301 or 302" — local FastAPI query parameter validation
- [Penetration Pre-Filter] Q: "Malformed /{short_code} slugs?" → Selected: "Return 404 not_found (X-Cache: BYPASS) immediately when slug fails ^[A-Za-z0-9_-]{3,32}$ without touching Redis or PG" — single pre-check before cache lookup
- [Redis Resilience] Q: "Redirect behavior when Redis is unavailable?" → Selected: "Fail open directly to PostgreSQL with X-Cache: BYPASS and structured warning log" — local try/except fallback in redirect service
- [301 Caching] Q: "REDIRECT_301_MAX_AGE default?" → Selected: "300 seconds (Cache-Control: public, max-age={min(300, remaining_ttl)}), env-configurable" — env-configurable settings default

### the agent's Discretion
None — all Phase 2 public contracts were locked in `REQUIREMENTS.md` and technical defaults were decided autonomously.

</decisions>

<code_context>
## Existing Code Insights

### Reusable Assets
- `app/core/config.py` (`Settings`), `app/core/errors.py` (plain JSON handlers + `NotFoundError`, `GoneError`, `ValidationError` etc.), `app/core/logging.py` (`structlog` + `cache_status` contextvar).
- `app/domain/alias_validator.py` (`ALIAS_RE` / slug validation, `RESERVED_SLUGS`).
- `app/repositories/cache.py` (`CacheRepository` protocol & `RedisCacheRepository` — already performs positive cache write-through on shorten), `app/repositories/redis_scripts.py` (central Lua script registry), `app/repositories/url_repository.py` (`PostgresUrlRepository`).

### Established Patterns
- `FastAPI(..., redirect_slashes=False)` in `app/main.py` with fixed routes registered before catch-all `/{short_code}`.
- Protocol-backed repositories + `tests/fakes.py` (`InMemoryUrlRepository`) + `fakeredis[lua]` for offline unit/ASGI testing, plus guarded `@pytest.mark.integration` tests.

### Integration Points
- Add `get_by_short_code` to `UrlRepository` / `PostgresUrlRepository` / `InMemoryUrlRepository`.
- Extend `RedisScripts` with `set_negative_if_absent` (Lua miss-race guard) and `unlock_if_match` (UUID compare-and-delete lock release).
- Wire `RedirectService` and `GET /{short_code}` router **last** in `app/main.py`.

</code_context>

<specifics>
## Specific Ideas

- Keep `X-Cache` enum exact: `HIT`, `MISS`, `NEG-HIT`, `EXPIRED-HIT`, `BYPASS`.
- Always set `cache_status` in `structlog.contextvars` so JSON access logs reflect cache hit/miss behavior.
- Never cache `expires_at` past actual expiration: verify `expires_at <= now` in-app on every cache hit and guard `PX` TTLs against `<= 0` so Redis never receives an invalid `PX 0`.

</specifics>

<deferred>
## Deferred Ideas

- Click counting (`HINCRBY`) and `GET /api/v1/stats/{short_code}` belong to Phase 3.

</deferred>
