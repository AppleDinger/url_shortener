# Requirements: High-Traffic URL Shortener

**Defined:** 2026-12-25
**Core Value:** Sub-10ms, collision-free short-link creation and redirection across multiple horizontally scaled API replicas, backed by durable persistence and resilient caching — even under bursts, hot keys, and cache-penetration traffic.

## v1 Requirements

Requirements for initial release. Each maps to roadmap phases.

### Shortening & Distributed IDs

- [x] **SHRT-01**: Caller can `POST /api/v1/shorten` with `{ "long_url", "custom_alias"?, "ttl_seconds"? }` and receive `201 Created` with `Location` header, `Cache-Control: no-store`, and metadata (`short_code`, `short_url`, `long_url`, `created_at`, `expires_at`, `is_custom_alias`)
- [x] **SHRT-02**: Service validates `long_url` (`MAX_URL_LENGTH=2048`, `http`/`https` schemes only, rejects CRLF/backslashes/invalid hostnames and literal loopback, RFC1918, link-local, CGNAT `100.64.0.0/10`, and IPv6-mapped IPv4 addresses; `ALLOW_PRIVATE_URLS` relaxes IP blocking only for tests) and returns `422` on violations
- [x] **SHRT-03**: Service generates collision-free Base62 short codes (`0-9a-zA-Z`, auto-generated IDs starting at `62^6`) using a Redis-backed Hi/Lo range allocator across replicas, bootstrapping and recovering safely from PostgreSQL high-water mark (`id_allocator_state` + `MAX(id)`) after Redis restarts or rollbacks
- [x] **SHRT-04**: Caller can provide an optional `custom_alias` (`^[A-Za-z0-9_-]{3,32}$`), isolated from auto-generated IDs, returning `422` for invalid or case-insensitive reserved slugs (`healthz`, `api`, `docs`, `redoc`, `openapi.json`, etc.) and `409 Conflict` for duplicates
- [x] **SHRT-05**: Caller can provide an optional `ttl_seconds` (`MIN_TTL_SECONDS=60` default, `1` override in Compose/tests), persisted as UTC `TIMESTAMPTZ` `expires_at`

### Redirection & Error Contract

- [x] **REDR-01**: Caller requesting `GET /{short_code}` receives the configured default `302 Found` (`Cache-Control: private, no-store`), overridable with `?redirect=301|302` (`301` sets `Cache-Control: public, max-age=...` capped to remaining TTL and `REDIRECT_301_MAX_AGE`)
- [x] **REDR-02**: Missing short codes return `404 Not Found` (`Cache-Control: no-store`) and expired links return `410 Gone` without recycling slugs, with the catch-all route registered after fixed routes and `redirect_slashes=False`
- [x] **REDR-03**: All `4xx`/`5xx` API errors return consistent plain JSON payloads (`{"error", "detail", "request_id"}`) with standard HTTP status codes

### Caching & Stampede Protection

- [x] **CACH-01**: Redirect lookups use Redis Cache-Aside (`url:{code}`) with millisecond `PX` TTLs capped to remaining `expires_at` plus jitter, verifying `expires_at` in-app on every cache hit so expired links return `410 Gone`
- [x] **CACH-02**: Missing and expired lookups store short-TTL sentinels (`"__404__"` / `"__410__"`) under `url:{code}` to mitigate cache penetration; `POST /api/v1/shorten` atomically overwrites stale `"__404__"` entries and miss-side writes use a Lua guard to prevent negative-cache poisoning races
- [x] **CACH-03**: Hot-key cache misses apply simple stampede protection (Redis `SET NX PX` lock with UUID compare-and-delete Lua unlock plus bounded wait/fallback) and jittered TTLs
- [x] **CACH-04**: Redirect responses include `X-Cache` (`HIT` | `MISS` | `NEG-HIT` | `EXPIRED-HIT` | `BYPASS`), `X-Replica-ID`, and `X-Request-ID` headers

### Click Telemetry, Stats & Storage

- [ ] **STAT-01**: Redirects atomically increment per-link click and cache hit/miss counters in Redis (`HINCRBY` on NO-TTL `{stats}:*:pending` hashes, recorded only for existing links to prevent `404` cardinality blowup)
- [ ] **STAT-02**: Background flush worker runs periodically (and once more during graceful shutdown) to atomically rotate pending hashes via Lua `RENAME` + `HSCAN` and batch-update PostgreSQL sorted by `short_code` (`UPDATE ... FROM unnest(...)`), preserving inflight deltas on DB error until `COMMIT`
- [ ] **STAT-03**: Caller can `GET /api/v1/stats/{short_code}` to retrieve `total_clicks`, `cache_hits`, `cache_misses`, `cache_hit_ratio`, `created_at`, `expires_at`, and `is_expired` (summing PostgreSQL + pending + inflight counts, remaining readable after link expiration)
- [x] **DATA-01**: PostgreSQL uses numbered `.sql` migrations executed once via `schema_migrations` + `pg_advisory_lock` (`migrate` Compose service), defining `BIGINT` primary key, `COLLATE "C"` `UNIQUE (short_code)`, `chk_urls_id_namespace`, `fillfactor = 85` for HOT updates on unindexed telemetry columns, partial `expires_at` index, and `id_allocator_state`

### Rate Limiting, Scaling & Observability

- [ ] **OPSV-01**: Redis-backed rate limiter limits `POST /api/v1/shorten` per client IP, returning `429 Too Many Requests` with `Retry-After` (fail-open with warning log if Redis is unavailable), extracting client IP safely via `TRUSTED_PROXIES` so spoofed `X-Forwarded-For` headers cannot bypass limits
- [x] **OPSV-02**: Service emits structured JSON logs via `structlog` (including `request_id`, `replica_id`, method, path, status, cache status, latency) and exposes `GET /healthz` checking PostgreSQL and Redis readiness
- [ ] **OPSV-03**: Replicas execute clean graceful shutdown (exec-form Dockerfile `CMD`, draining in-flight HTTP requests, flushing buffered click counts while pools remain open, then closing Redis via `aclose()` and PostgreSQL pools inside `stop_grace_period`)
- [ ] **OPSV-04**: `docker-compose.yml` launches `postgres:18-alpine`, `redis:8-alpine` (AOF + `volatile-lru` with NO-TTL invariant on state keys), one-shot `migrate`, 3 FastAPI replicas (`api-1`, `api-2`, `api-3`), and `nginx:1.30-alpine` (dynamic Docker DNS `resolver 127.0.0.11`, `keepalive 32`, passive health checks, `X-Forwarded-For`, `X-Real-IP`, `X-Forwarded-Proto`) with a single `docker compose up --build`

### Verification & System Design Docs

- [ ] **DOCS-01**: Automated unit and integration test suite (`pytest`, `pytest-asyncio`, `httpx`, `fakeredis`, `ruff`) passes and covers Base62/Hi-Lo recovery, URL/SSRF blocking, `201`/`301`/`302`/`404`/`410`/`409`/`422`/`429`, negative-cache poisoning race, stampede lock, click flush (including DB error & shutdown), and multi-replica routing
- [ ] **DOCS-02**: Executable `scripts/verify.sh` uses `curl -i` (without `-L`) to prove `201`, `301`, `302`, `404`, `410`, `X-Cache` transitions, `429` rate limit, spoofed `X-Forwarded-For` handling, stats accumulation, and load-balanced `X-Replica-ID` responses across all 3 replicas
- [ ] **DOCS-03**: `docs/SYSTEM_DESIGN.md` (and `README.md` quickstart) covers architecture overview, ASCII write/read/flush/shutdown data-flow diagrams, project directory tree, hash-map vs distributed ID mental model, Base62 math, SQL vs NoSQL (DynamoDB/Cassandra) trade-offs, 1M+ user capacity estimation (QPS, storage/year, RAM for top 20% hot links), Valkey BSD-3-Clause swap note, and Failure Modes & Next Steps (open redirects, DNS rebinding/SSRF, Cache vs State Redis split, DB sharding, async click-event pipelines)

## v2 Requirements

Deferred to future release. Tracked but not in current roadmap.

### Operational Polish

- **OPSH-01**: `HEAD /{short_code}` endpoint resolving redirect headers without incrementing click counts
- **OPSH-02**: Separate `GET /livez` liveness endpoint distinct from `GET /healthz` readiness
- **OPSH-03**: Global fixed-key cache penetration counters (`metrics:cache:*`) and Prometheus `GET /metrics` endpoint
- **OPSH-04**: `k6` or `locust` Zipfian load-test harness and empirical p95/p99 benchmark report

### Scale & Security Extensions

- **SCAL-01**: Dedicated Redis split (ephemeral Cache `allkeys-lfu` vs persistent State `noeviction`)
- **SCAL-02**: Kafka/Redpanda → ClickHouse asynchronous raw click-event pipeline (geo, referrer, UA analytics)
- **SCAL-03**: Database sharding (Citus/Vitess or hash-partitioned clusters) and expired-row archival (no slug recycling)
- **SCAL-04**: Live DNS-pinning egress SSRF proxy and external malware/reputation scanning

## Out of Scope

Explicitly excluded. Documented to prevent scope creep.

| Feature | Reason |
|---------|--------|
| RFC 9457 `application/problem+json` error envelopes | Unnecessary ceremony for v1; clean plain JSON (`error`, `detail`, `request_id`) is simpler and clearer |
| IETF draft-12 `RateLimit-Policy` / `RateLimit` structured headers | Over-engineered for v1; standard `429` + `Retry-After` covers rate limiting cleanly |
| User auth, accounts, teams, or multi-tenant billing | Keeps focus on core high-traffic shortening, redirection, and distributed-systems design |
| Web dashboard / frontend SPA | API-first reference architecture verified via automated tests and `curl` |
| Multi-region deployment / Kubernetes manifests | Single-region Docker Compose stack locally; multi-region noted in Next Steps |
| Custom domains & QR code generation | Peripheral product features outside core URL shortener architecture |
| Global `long_url` deduplication | Breaks independent TTLs, per-link stats, and privacy guarantees |
| Slug recycling after expiration | Breaks `410 Gone` semantics and causes unsafe link hijacking |

## Traceability

Which phases cover which requirements. Updated during roadmap creation.

| Requirement | Phase | Status |
|-------------|-------|--------|
| SHRT-01 | Phase 1 | Complete |
| SHRT-02 | Phase 1 | Complete |
| SHRT-03 | Phase 1 | Complete |
| SHRT-04 | Phase 1 | Complete |
| SHRT-05 | Phase 1 | Complete |
| REDR-01 | Phase 2 | Complete |
| REDR-02 | Phase 2 | Complete |
| REDR-03 | Phase 1 | Complete |
| CACH-01 | Phase 2 | Complete |
| CACH-02 | Phase 2 | Complete |
| CACH-03 | Phase 2 | Complete |
| CACH-04 | Phase 2 | Complete |
| STAT-01 | Phase 3 | Pending |
| STAT-02 | Phase 3 | Pending |
| STAT-03 | Phase 3 | Pending |
| DATA-01 | Phase 1 | Complete |
| OPSV-01 | Phase 4 | Pending |
| OPSV-02 | Phase 1 | Complete |
| OPSV-03 | Phase 4 | Pending |
| OPSV-04 | Phase 4 | Pending |
| DOCS-01 | Phase 5 | Pending |
| DOCS-02 | Phase 5 | Pending |
| DOCS-03 | Phase 5 | Pending |

**Coverage:**
- v1 requirements: 23 total
- Mapped to phases: 23
- Unmapped: 0 ✓

---
*Requirements defined: 2026-12-25*
*Last updated: 2026-12-25 after roadmap creation*
