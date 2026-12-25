# Phase 3: Click Telemetry, Background Flush & Stats API - Context

**Gathered:** 2026-12-25
**Status:** Ready for planning

<domain>
## Phase Boundary

Deliver atomic Redis `HINCRBY` click and cache hit/miss counting on active redirects (without allocating telemetry keys for `404`/`410` probes), a cooperative `ClickFlushWorker` in FastAPI `lifespan` that drains pending hashes via Lua `RENAME` + `HSCAN` into PostgreSQL using sorted `UPDATE ... FROM unnest(...)` (plus final flush on shutdown), and `GET /api/v1/stats/{short_code}` summing PostgreSQL + pending + inflight counts monotonically (readable after expiration; `404` plain JSON for unknown codes).

</domain>

<decisions>
## Implementation Decisions

### Decided autonomously
- [Flush Cadence] Q: "Background flush interval, batch size, and shutdown budget?" → Selected: "CLICK_FLUSH_INTERVAL_SECONDS=5.0, CLICK_FLUSH_BATCH_SIZE=500, CLICK_FLUSH_TIMEOUT_SECONDS=10.0 (env-configurable)" — env-configurable settings defaults
- [Counter Semantics] Q: "Which redirect outcomes record clicks and hits/misses?" → Selected: "Active redirects (301/302) increment clicks; HIT increments hits, MISS/BYPASS (active links) increment misses; 404/410 never allocate {stats} entries" — local conditional inside redirect/stats recorder
- [Hit Ratio Edge] Q: "cache_hit_ratio when cache_hits + cache_misses == 0?" → Selected: "Return 0.0 (and round(hits / total, 4) otherwise)" — pure derived response field
- [Access Timestamp] Q: "Keeping urls.last_accessed_at updated on flush?" → Selected: "Track max UTC Unix timestamp in {stats}:last_access:pending and apply GREATEST(last_accessed_at, ...) inside the sorted batch UPDATE" — single unindexed column inside existing flush query
- [Redis Resilience] Q: "Telemetry behavior when Redis is unavailable?" → Selected: "Best-effort redirect counter writes (warn log, never fail 301/302); stats endpoint falls back to PG counts with warning log" — local try/except in telemetry and stats services
- [Inflight Durability] Q: "Orphan inflight cleanup across replica restarts?" → Selected: "Lua swap_pending atomically RENAMEs {stats}:{kind}:pending to {stats}:{kind}:inflight:{replica_id}:{seq} and SADDs to {stats}:inflight_keys; worker drains all SMEMBERS inflight keys and deletes each only after PG COMMIT" — internal Lua and worker flush loop

### the agent's Discretion
None — all Phase 3 public contracts were locked in `REQUIREMENTS.md` and technical choices were decided autonomously.

</decisions>

<code_context>
## Existing Code Insights

### Reusable Assets
- `app/services/redirect_service.py` (`RedirectResult` with `cache_status` and active redirect target).
- `app/repositories/redis_scripts.py` (central Lua script registry), `app/repositories/url_repository.py` (`PostgresUrlRepository`, `UrlRecord` already includes `click_count`, `cache_hits`, `cache_misses`, `last_accessed_at`).
- `app/main.py` (`lifespan` manages `pg_pool`, `redis_client`, and route mounting before `redirect.router`).
- `tests/fakes.py` (`InMemoryUrlRepository`) and `fakeredis[lua]`.

### Established Patterns
- Protocol-backed repositories, `structlog` JSON logging, plain JSON errors (`NotFoundError`), `Annotated[..., Depends(...)]` DI, fixed routes (`/api/v1/stats/{short_code}`) registered strictly before catch-all `/{short_code}`.

### Integration Points
- Extend `UrlRepository` / `PostgresUrlRepository` / `InMemoryUrlRepository` with sorted batch flush (`flush_stats_batch`).
- Extend `RedisScripts` with `swap_pending` (atomic `RENAME` + `SADD {stats}:inflight_keys`) and optional max-timestamp `HSET_MAX` (or simple Lua `set_max_timestamp`) for `{stats}:last_access:pending`.
- Attach telemetry hook in `RedirectService.resolve` (for `301`/`302` outcomes only).
- Start/stop `ClickFlushWorker` cleanly inside `app/main.py` `lifespan` (strong task ref, `asyncio.Event` stop, final flush BEFORE `redis.aclose()` / `pg_pool.close()`).

</code_context>

<specifics>
## Specific Ideas

- Never use `TTL` on `{stats}:*` keys (NO-TTL invariant under Redis `volatile-lru`).
- Never use `KEYS *` or `HGETDEL`; use Lua `RENAME` + `SADD {stats}:inflight_keys` + `HSCAN`.
- Sort `short_code` batch entries lexicographically in Python before `UPDATE ... FROM unnest(...)` so concurrent flushers across replicas never deadlock on row locks.
- Keep `GET /api/v1/stats/{short_code}` registered BEFORE `GET /{short_code}` (though `/api/v1/stats/...` has slashes, registering fixed `/api/v1/*` routes first keeps OpenAPI and routing unambiguous).

</specifics>

<deferred>
## Deferred Ideas

- Rate limiting (`429`) and multi-replica Compose/Nginx wiring belong to Phase 4.

</deferred>
