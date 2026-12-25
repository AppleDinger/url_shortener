# Roadmap: High-Traffic URL Shortener

## Overview

Build a production-grade, API-first Bitly-style URL shortener in Python/FastAPI (async), PostgreSQL, Redis, and Nginx across 5 vertical MVP phases. Each phase delivers a working, verifiable capability — starting with a runnable shortening API backed by durable schema migrations and Redis Hi/Lo Base62 IDs, adding sub-10ms cached redirection with stampede and negative-cache protection, attaching crash-safe click telemetry and stats, wrapping 3 replicas behind Nginx with proxy-safe rate limiting and clean `SIGTERM` drains, and closing with end-to-end automated tests, an executable `curl` proof script, and complete 1M+ user system-design documentation.

## Phases

**Phase Numbering:**
- Integer phases (1, 2, 3): Planned milestone work
- Decimal phases (2.1, 2.2): Urgent insertions (marked with INSERTED)

Decimal phases appear between their surrounding integers in numeric order.

- [x] **Phase 1: Core Shortening Slice, Schema & Readiness** - Deliver PostgreSQL migrations, `GET /healthz`, structured JSON logs, plain JSON errors, SSRF-safe URL/alias validation, and `POST /api/v1/shorten` with Redis Hi/Lo Base62 IDs and PG recovery. (completed 2026-12-25)
- [x] **Phase 2: Redirection, Cache-Aside & Stampede Protection** - Deliver `GET /{short_code}` with default `302` / `?redirect=301|302`, `404`/`410` lifecycle, Cache-Aside with expiry-capped jittered `PX` TTLs, Lua-guarded negative caching, `SET NX PX` stampede locking, and `X-Cache` headers. (completed 2026-12-25)
- [ ] **Phase 3: Click Telemetry, Background Flush & Stats API** - Deliver Redis `HINCRBY` click/cache counters, Lua `RENAME` + `HSCAN` background and shutdown flush into PostgreSQL via sorted `unnest` updates, and `GET /api/v1/stats/{short_code}`.
- [ ] **Phase 4: Rate Limiting, Multi-Replica Stack & Graceful Shutdown** - Deliver single-command `docker compose up --build` (Postgres 18, Redis 8, `migrate`, 3 API replicas, Nginx 1.30), proxy-safe `429` + `Retry-After` rate limiting (fail-open), and clean `SIGTERM` drains.
- [ ] **Phase 5: End-to-End Verification Suite & System-Design Docs** - Deliver passing `pytest`/`httpx`/`fakeredis`/`ruff` suite, executable `scripts/verify.sh` (`curl -i`), and `docs/SYSTEM_DESIGN.md` + `README.md` quickstart.

## Phase Details

### Phase 1: Core Shortening Slice, Schema & Readiness
**Goal:** Callers can start the API against PostgreSQL and Redis, verify service readiness, and create collision-free short links with strict URL validation, custom aliases, TTLs, structured logs, and consistent plain JSON error responses.
**Mode:** mvp
**Depends on:** Nothing (first phase)
**Requirements:** DATA-01, SHRT-01, SHRT-02, SHRT-03, SHRT-04, SHRT-05, REDR-03, OPSV-02
**Success Criteria** (what must be TRUE):
  1. Running database migrations via the one-shot `migrate` step creates the schema once under `pg_advisory_lock` (`schema_migrations`, `urls` with `BIGINT` primary key, `COLLATE "C"` `UNIQUE (short_code)`, `chk_urls_id_namespace`, `fillfactor = 85`, partial `expires_at` index, and `id_allocator_state`), and `GET /healthz` returns `200` only when both PostgreSQL and Redis are reachable.
  2. Calling `POST /api/v1/shorten` with a valid `http`/`https` `long_url` and optional `ttl_seconds` (`MIN_TTL_SECONDS=60` default, `1` override in Compose/tests, persisted as UTC `TIMESTAMPTZ` `expires_at`) returns `201 Created` with `Location`, `Cache-Control: no-store`, and metadata (`short_code`, `short_url`, `long_url`, `created_at`, `expires_at`, `is_custom_alias`).
  3. Auto-generated short codes are collision-free Base62 (`0-9a-zA-Z`, starting at `62^6`) allocated in Hi/Lo ranges from Redis across replicas, and recover safely from PostgreSQL's high-water mark (`id_allocator_state` + `MAX(id)`) after Redis restarts or rollbacks without collisions.
  4. Custom aliases (`^[A-Za-z0-9_-]{3,32}$`) remain isolated from auto-generated IDs, return `409 Conflict` on duplicates, and return `422` for invalid or case-insensitive reserved slugs (`healthz`, `api`, `docs`, `redoc`, `openapi.json`, etc.); invalid `long_url` values (`MAX_URL_LENGTH=2048`, non-`http`/`https`, CRLF/backslashes, invalid hostnames, literal loopback, RFC1918, link-local, CGNAT `100.64.0.0/10`, and IPv6-mapped IPv4 unless `ALLOW_PRIVATE_URLS` relaxes IP blocking for tests) also return `422`.
  5. Every `4xx`/`5xx` API error returns plain JSON `{"error", "detail", "request_id"}` with standard HTTP status codes, and every request emits structured JSON logs via `structlog` containing `request_id`, `replica_id`, method, path, status, cache status, and latency.
**Plans:** 4 plans (4 complete)
**UI hint**: no

### Phase 2: Redirection, Cache-Aside & Stampede Protection
**Goal:** Callers can resolve short links at low latency with configurable `302`/`301` redirect semantics, accurate `404`/`410` lifecycle handling, resilient Redis caching with negative-cache race safety, and hot-key stampede protection.
**Mode:** mvp
**Depends on:** Phase 1
**Requirements:** REDR-01, REDR-02, CACH-01, CACH-02, CACH-03, CACH-04
**Success Criteria** (what must be TRUE):
  1. `GET /{short_code}` returns the configured default `302 Found` (`Cache-Control: private, no-store`), accepts `?redirect=301|302` (`301` sets `Cache-Control: public, max-age=...` capped to remaining TTL and `REDIRECT_301_MAX_AGE`), and never shadows fixed routes (`/healthz`, `/api/v1/*`, `/docs`, `/openapi.json`) with `redirect_slashes=False`.
  2. Missing short codes return `404 Not Found` (`Cache-Control: no-store`) and expired links return `410 Gone` without recycling slugs — including on cache hits, because `url:{code}` entries use jittered millisecond `PX` TTLs capped to remaining `expires_at` and re-verify `expires_at` in-app on every hit.
  3. Missing and expired lookups cache short-TTL `"__404__"` / `"__410__"` sentinels under `url:{code}` to mitigate cache penetration; `POST /api/v1/shorten` atomically overwrites stale `"__404__"` entries and miss-side cache writes use a Lua guard so concurrent misses cannot poison newly created links.
  4. Concurrent cache misses on the same hot key are protected by a Redis `SET NX PX` lock with UUID compare-and-delete Lua unlock, bounded wait/fallback, and jittered TTLs so PostgreSQL avoids thundering-herd spikes.
  5. Every redirect response includes `X-Cache` (`HIT` | `MISS` | `NEG-HIT` | `EXPIRED-HIT` | `BYPASS`), `X-Replica-ID`, and `X-Request-ID` headers reflecting the lookup outcome.
**Plans:** 2 plans (2 complete)
**UI hint**: no

### Phase 3: Click Telemetry, Background Flush & Stats API
**Goal:** Callers can inspect accurate, monotonically consistent click and cache telemetry for any existing (including expired) short link while keeping redirects off the PostgreSQL write path.
**Mode:** mvp
**Depends on:** Phase 2
**Requirements:** STAT-01, STAT-02, STAT-03
**Success Criteria** (what must be TRUE):
  1. Redirects for existing links atomically increment per-link click and cache hit/miss counters via `HINCRBY` on NO-TTL `{stats}:*:pending` Redis hashes, while `404` probes never allocate per-key telemetry hashes.
  2. A periodic background flush worker (also executed once during application shutdown) atomically rotates pending hashes via Lua `RENAME` + `HSCAN` and batch-updates PostgreSQL sorted by `short_code` (`UPDATE ... FROM unnest(...)`), preserving inflight deltas on DB error until `COMMIT`.
  3. `GET /api/v1/stats/{short_code}` returns `total_clicks`, `cache_hits`, `cache_misses`, `cache_hit_ratio`, `created_at`, `expires_at`, and `is_expired`, summing PostgreSQL + pending + inflight counts so totals never dip across flush rotations.
  4. Stats remain readable after a link expires (`is_expired: true`), while unknown codes return `404 Not Found` using the standard plain JSON error contract.
**Plans:** 2 plans
Plans:
- [ ] 03-01-PLAN.md — Telemetry storage, Lua atomics, ClickFlushWorker & RedirectService hook
- [ ] 03-02-PLAN.md — StatsService, GET /api/v1/stats/{short_code} router, lifespan flush wiring & verification tests
**UI hint**: no

### Phase 4: Rate Limiting, Multi-Replica Stack & Graceful Shutdown
**Goal:** Operators can boot the complete load-balanced 3-replica stack with one command, enforce proxy-safe write rate limits, and stop or restart replicas cleanly without dropping requests or losing buffered clicks.
**Mode:** mvp
**Depends on:** Phase 3
**Requirements:** OPSV-01, OPSV-03, OPSV-04
**Success Criteria** (what must be TRUE):
  1. A single `docker compose up --build` starts `postgres:18-alpine`, `redis:8-alpine` (AOF + `volatile-lru` with NO-TTL invariant on state keys), one-shot `migrate`, 3 FastAPI replicas (`api-1`, `api-2`, `api-3`), and `nginx:1.30-alpine` (dynamic Docker DNS `resolver 127.0.0.11`, `keepalive 32`, passive health checks, `X-Forwarded-For`, `X-Real-IP`, `X-Forwarded-Proto`), distributing traffic across all 3 `X-Replica-ID` values.
  2. Exceeding the rate limit on `POST /api/v1/shorten` returns `429 Too Many Requests` with a `Retry-After` header and plain JSON error body, keyed by real client IP extracted via `TRUSTED_PROXIES` so spoofed `X-Forwarded-For` headers cannot bypass limits.
  3. When Redis is unavailable, the rate limiter fails open with a structured warning log instead of failing all link-creation traffic.
  4. Stopping a replica via `SIGTERM` uses exec-form Dockerfile `CMD` to drain in-flight HTTP requests, flush buffered click counts while Redis and PostgreSQL pools remain open, and then close Redis via `aclose()` and PostgreSQL pools inside `stop_grace_period`.
**Plans:** TBD
**UI hint**: no

### Phase 5: End-to-End Verification Suite & System-Design Docs
**Goal:** Engineers can verify every API contract, caching edge case, and distributed-systems invariant via automated tests and an executable `curl` script, and study the complete architecture and trade-offs in accurate docs.
**Mode:** mvp
**Depends on:** Phase 4
**Requirements:** DOCS-01, DOCS-02, DOCS-03
**Success Criteria** (what must be TRUE):
  1. Automated unit and integration tests (`pytest`, `pytest-asyncio`, `httpx`, `fakeredis`, `ruff`) pass and cover Base62/Hi-Lo recovery, URL/SSRF blocking, `201`/`301`/`302`/`404`/`410`/`409`/`422`/`429`, negative-cache poisoning race, stampede lock, click flush (including DB error and shutdown), and multi-replica routing.
  2. Executable `scripts/verify.sh` uses `curl -i` (without `-L`) against the running stack to prove `201`, `301`, `302`, `404`, `410`, `X-Cache` transitions, `429` rate limit, spoofed `X-Forwarded-For` handling, stats accumulation, and load-balanced `X-Replica-ID` responses across all 3 replicas.
  3. `docs/SYSTEM_DESIGN.md` and `README.md` quickstart accurately match the built system and cover architecture overview, ASCII write/read/flush/shutdown diagrams, project directory tree, hash-map vs distributed ID mental model, Base62 math, SQL vs NoSQL (DynamoDB/Cassandra) trade-offs, 1M+ user capacity estimation (QPS, storage/year, RAM for top 20% hot links), Valkey BSD-3-Clause swap note, and Failure Modes & Next Steps (open redirects, DNS rebinding/SSRF, Cache vs State Redis split, DB sharding, async click-event pipelines).
**Plans:** TBD
**UI hint**: no

## Progress

**Execution Order:**
Phases execute in numeric order: 1 → 2 → 3 → 4 → 5

| Phase | Plans Complete | Status | Completed |
|-------|----------------|--------|-----------|
| 1. Core Shortening Slice, Schema & Readiness | 4/4 | Complete | 2026-12-25 |
| 2. Redirection, Cache-Aside & Stampede Protection | 2/2 | Complete | 2026-12-25 |
| 3. Click Telemetry, Background Flush & Stats API | 0/TBD | Not started | - |
| 4. Rate Limiting, Multi-Replica Stack & Graceful Shutdown | 0/TBD | Not started | - |
| 5. End-to-End Verification Suite & System-Design Docs | 0/TBD | Not started | - |

---
*Roadmap created: 2026-12-25*
*Coverage: 23/23 v1 requirements mapped (0 unmapped, 0 duplicates)*
