# Project Research Summary

**Project:** High-Traffic URL Shortener
**Domain:** Read-heavy (100:1), API-first distributed URL shortener & reference architecture (Python + FastAPI async, PostgreSQL, Redis, Nginx, Docker Compose)
**Researched:** 2026-12-25
**Confidence:** MEDIUM

## Executive Summary

A high-traffic URL shortener is not a standard CRUD API — it is a read-heavy (100:1 read:write) distributed lookup system whose primary engineering challenges are keeping PostgreSQL off the redirect hot path, guaranteeing zero-collision IDs across horizontally scaled stateless replicas, preventing cache penetration and stampedes, and keeping observability and shutdown behavior deterministic. Production systems solve this with a layered architecture: an L7 reverse proxy (`Nginx`) fronting stateless async workers (`FastAPI` + `Uvicorn`), a shared memory cache and atomic coordinator (`Redis`) holding the hot working set, negative tombstones, locks, rate limits, Hi/Lo sequence state, and buffered click deltas, and a durable ACID source of truth (`PostgreSQL`) enforcing uniqueness constraints and storing long-tail URLs plus flushed aggregate counts.

The recommended approach for this greenfield reference implementation is a lean, zero-ORM async stack: **Python 3.13** (`python:3.13-slim-trixie`), **FastAPI 0.168.4**, **Uvicorn 0.58.0** (1 process per container across 3 replicas), **direct `asyncpg 0.32.0`** paired with numbered plain `.sql` migrations (run once by a dedicated Compose `migrate` service with `pg_advisory_lock`), **`redis[hiredis] 8.2.1`** (`redis.asyncio`), **`structlog 26.1.0`**, **`postgres:18-alpine`** (`18.7-alpine`), **`redis:8-alpine`** (`8.12-alpine`), and **`nginx:1.30-alpine`** (`1.30.9-alpine`). Rather than relying on heavy ORMs, third-party rate-limiters, or random hash retries, core distributed invariants are implemented cleanly in ~5 small, auditable Redis Lua scripts (`alloc_block`, `seed_floor`, `swap_pending`, `unlock_if_match`, `rate_limit_token_bucket`) and explicit SQL DDL (`COLLATE "C"`, `fillfactor = 85`, partial `expires_at` index, `chk_urls_id_namespace`).

The primary risks are silent **ID collisions** after Redis restarts/eviction, **cache-penetration poisoning and stampedes** under hot-key bursts, **expired-link `410 Gone` races** (including Redis `EX 0` crashes), **click-counter loss / stats dips / flush deadlocks**, **URL/SSRF validation bypasses** (IPv6-mapped, obfuscated IPv4, CGNAT `100.64.0.0/10`), and **Nginx/Docker operational traps** (stale upstream DNS, `X-Forwarded-For` spoofing, shell-form `CMD` swallowing `SIGTERM`). Each risk has a concrete mitigation bound to the roadmap phases below — including strict Redis non-TTL state protection under `volatile-lru`, PostgreSQL high-water-mark bootstrap recovery, two-tier singleflight + distributed locking, Lua `RENAME`+`HSCAN` inflight click draining, RFC 9457 error contracts, and parameterized adversarial tests.

## Key Findings

### Recommended Stack

See [STACK.md](./STACK.md) for full driver comparisons, compatibility matrix, and "What NOT to Use" rationale. Direct `asyncpg` beats SQLAlchemy async by avoiding ORM hydration/greenlet overhead and keeps the exact `BIGINT` PK, `UNIQUE`, `COLLATE "C"`, and `fillfactor = 85` DDL transparent for a 2-table reference architecture. One Uvicorn process per container across 3 replicas makes Hi/Lo ranges, `X-Replica-ID`, and graceful click draining deterministic and easy to inspect.

**Core technologies:**
- **Python `3.13` (`python:3.13-slim-trixie`):** Async runtime — satisfies `>=3.12` (and CVE-2024-4032 `ipaddress` fixes from `3.12.4+`), `glibc` `manylinux` wheels (no Alpine `musllinux` compile pain), security-supported to Oct 2029.
- **FastAPI `0.168.4` + Pydantic `2.14.4` + `pydantic-settings 2.16.4`:** HTTP/validation/config layer — lean install (no `fastapi[standard]`), lifespan DI, strict env validation at startup, auto-generated OpenAPI 3.1 docs.
- **Uvicorn `0.58.0` (`uvicorn[standard]`):** ASGI server — pulls `uvloop 0.24.0` and `httptools 0.9.0`; supports `--timeout-graceful-shutdown` and `--timeout-lame-duck` (0.57+) for zero-drop drains.
- **`asyncpg 0.32.0` + plain `migrations/*.sql`:** PostgreSQL driver & migrations — fastest async binary-protocol point lookups and `unnest` batch updates, paired with a `schema_migrations` table + `pg_advisory_lock` runner (no Alembic/SQLAlchemy bloat).
- **`redis[hiredis] 8.2.1` (`hiredis 3.5.0`):** Async Redis client — C-accelerated RESP3 parser, pooling, pipelines, and Lua scripting via `redis.asyncio` (always close via `await pool.aclose()`).
- **`structlog 26.1.0` + pure ASGI middleware:** Observability — zero-`BaseHTTPMiddleware` hot-path overhead, `contextvars`-propagated `X-Request-ID` / `X-Replica-ID` JSON access logs.
- **Infrastructure base images:** `postgres:18-alpine` (`18.7-alpine`), `redis:8-alpine` (`8.12-alpine`; BSD-3-Clause swap: `valkey/valkey:9.2-alpine`), `nginx:1.30-alpine` (`1.30.9-alpine`).
- **Dev & test tooling:** `uv` (deterministic `uv.lock`), `pytest 9.2.0`, `pytest-asyncio 1.5.0` (`loop_scope` aligned), `httpx 0.29.0` (`follow_redirects=False`), `asgi-lifespan 2.1.0`, `fakeredis 2.42.0` (unit tests only), `ruff 0.17.8`, `mypy 2.5.0`.

### Expected Features

See [FEATURES.md](./FEATURES.md) for the full endpoint matrix, RFC 9110 caching table, RFC 9457 schema, reserved-slug list, and competitor comparison (Bitly v4, Shlink, Dub.co, Kutt v2).

**Must have (table stakes):**
- `POST /api/v1/shorten` (`201 Created`, canonical `Location`, `Cache-Control: no-store`) with strict `http`/`https` + literal SSRF/IPv6-mapped/CGNAT/CRLF/backslash validation (`ALLOW_PRIVATE_URLS` relaxes IP blocking only)
- Collision-free Redis-backed Hi/Lo Base62 short codes (`0-9a-zA-Z`, auto-gen IDs `>= 62^6`) + optional `custom_alias` (`^[A-Za-z0-9_-]{3,32}$`, case-insensitive `RESERVED_SLUGS` check, `409 Conflict` on duplicate, `422` on invalid/reserved)
- Optional `ttl_seconds` link expiration with distinct `404 Not Found` (never existed) vs `410 Gone` (expired, permanent — no slug recycling)
- `GET /{short_code}` with env default `302 Found` (`Cache-Control: private, no-store`) + validated `?redirect=301|302` override (`301` capped `Cache-Control: public, max-age=...`)
- Redis Cache-Aside with expiry-capped TTLs, negative caching (invalidated/overwritten atomically on alias creation), and atomic Redis click/cache telemetry + periodic and shutdown flush to PostgreSQL
- `GET /api/v1/stats/{short_code}` (DB + pending + inflight totals, cache hit/miss counters, `cache_hit_ratio`, timestamps, `is_expired`; readable post-expiration; cardinality-safe — never allocate per-key stats for `404` probes)
- Distributed rate limiting on `POST /api/v1/shorten` (`429`), `GET /healthz` readiness probe (DB + Redis), Nginx load balancing across 3 replicas, structured JSON logs with correlation IDs, automated unit + integration tests, system-design docs, and executable `curl -i` proof script

**Should have (competitive differentiators included in v1):**
- Two-tier stampede mitigation (in-process `asyncio.Future` singleflight + Redis `SET NX PX 2000` lock with UUID compare-and-delete Lua unlock + bounded fallback) and TTL jitter on positive/negative entries
- Diagnostic & security headers: `X-Cache` (`HIT|MISS|NEG-HIT|EXPIRED-HIT|BYPASS`), `X-Replica-ID`, `X-Request-ID`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`, `X-Robots-Tag: noindex, nofollow`
- RFC 9457 Problem Details (`application/problem+json`) error payloads across all `4xx`/`5xx` responses
- Atomic Redis Lua Token Bucket rate limiter emitting jittered `Retry-After` + IETF `RateLimit-Policy` / `RateLimit` structured headers (`draft-ietf-httpapi-ratelimit-headers` draft-12)
- OpenAPI 3.1 examples/status metadata and global fixed-key penetration counters (`metrics:cache:*`)

**Defer (v1.x polish & v2+ out of scope):**
- *v1.x (P2):* `HEAD /{short_code}` (no click increment), split `GET /livez` liveness probe, Prometheus `GET /metrics`, `k6`/`locust` Zipfian load-test harness, expired-row archival job (without recycling slugs)
- *v2+ (Out of Scope / Next Steps):* Auth/accounts/teams/billing, web dashboard SPA, live DNS-pinning SSRF egress proxy & malware scanning, active DB sharding (Citus/Vitess) / multi-region / Kubernetes, Kafka/Redpanda → ClickHouse raw click-event pipeline, custom branded domains, QR codes, global `long_url` deduplication (breaks independent TTLs/privacy), sequential ID obfuscation (Feistel/Sqids), Bloom filters for extreme `404` floods

### Architecture Approach

See [ARCHITECTURE.md](./ARCHITECTURE.md) for ASCII write/read/flush/shutdown diagrams, DDL, Redis keyspace table, and 1M+ user capacity math (`11.6 avg / 35 peak WPS`, `1,157 avg / 3,472 peak RPS`, `~136 GiB/yr` PG at 400 B/row, `~6 GiB` Redis upper bound for 20% of daily reads / `~21.8 GiB` for 20% of a 1-year corpus at 320 B/key).

**Major components:**
1. **Nginx L7 Reverse Proxy (`nginx:1.30-alpine`):** Round-robin + HTTP/1.1 `keepalive 32`, `zone` + dynamic Docker DNS `resolver 127.0.0.11 valid=5s ipv6=off` + `resolve`, passive `max_fails`/`fail_timeout`, idempotent-only `proxy_next_upstream`, forwarded headers (`X-Real-IP`, `X-Forwarded-For`, `X-Forwarded-Proto`), pass-through `X-Replica-ID` / `X-Request-ID`.
2. **Stateless FastAPI Replicas (`api-1..3`, 1 Uvicorn worker each):** Pure ASGI middleware, thin routers (`/healthz`, `/api/v1/*` registered **before** catch-all `/{short_code}` with `redirect_slashes=False`), pure `domain/` modules (`base62`, `url_validator`, `RESERVED_SLUGS`), `services/` layer (no FastAPI imports), `repositories/` layer (`asyncpg` + `redis.asyncio` + centralized `lua_scripts.py`), and `telemetry/singleflight.py`.
3. **Hi/Lo ID Allocator:** Process-local `[cursor, hi]` protected by `asyncio.Lock` (zero RTT for 999/1,000 writes), refilled in `BLOCK_SIZE=1000` increments via floor-guarded `alloc_block.lua` (`id:seq >= 62^6 - 1`), backed by PG `id_allocator_state` HWM + `pg_advisory_xact_lock` + `seed_floor.lua` + `urls_pkey` rollback recovery. Custom aliases use `custom_url_id_seq` (`1 .. 56,800,235,583`) enforced by `chk_urls_id_namespace`.
4. **ClickFlushWorker (in `lifespan`):** Cooperative `asyncio.Event`-controlled background loop (every 5s) performing Lua atomic `RENAME` of `{stats}:{kind}:pending` → `{stats}:{kind}:inflight:{replica_id}:{seq}`, non-blocking `HSCAN`, ascending-`short_code` deadlock-free PG `UPDATE ... FROM unnest(...)`, `DEL`/`SREM` only after `COMMIT`, orphan-inflight reclaim, and a guaranteed final flush on `SIGTERM` before closing Redis/PG pools.
5. **Redis + PostgreSQL:** Single Redis (`appendonly yes`, `appendfsync everysec`, `aof-use-rdb-preamble yes`, `maxmemory-policy volatile-lru` with strict NO-TTL invariant on coordinator/telemetry keys) and single PostgreSQL (`urls` with `BIGINT` PK, `COLLATE "C"` `UNIQUE(short_code)`, `TEXT` `long_url`, `fillfactor = 85` for HOT updates on unindexed telemetry columns, partial `ix_urls_expires_at`).

### Critical Pitfalls

Top 5 cross-cutting failure modes (see [PITFALLS.md](./PITFALLS.md) for all #1–#10, integration gotchas, and the full "Looks Done But Isn't" checklist):

1. **Hi/Lo ID collision after Redis wipe, eviction, or rollback (#1):** Never run raw `INCRBY` or allow `allkeys-lru` on `id:seq`. Enforce `alloc_block.lua` floor guard, NO-TTL `id:seq` + AOF, PG `id_allocator_state` + `pg_advisory_xact_lock` bootstrap, `UNIQUE` constraints on `id` and `short_code`, and `urls_pkey` collision re-bootstrap.
2. **Negative-cache poisoning race & cache stampedes (#3, #4):** Pre-filter invalid slug formats before touching Redis; overwrite `"__404__"` atomically via write-through `SET` on `POST /shorten` and guard negative-cache writes via Lua so lagging `GET` misses cannot poison freshly created aliases; coalesce hot misses with in-process `singleflight` + `SET NX PX 2000` UUID Lua unlock + jittered TTLs.
3. **Expired-link `410 Gone` races & Redis `EX 0` crash (#5):** Query PG without filtering `expires_at` out (distinguishing `404` vs `410`), store `expires_at` inside the cached JSON payload and verify in-app on every cache hit, use UTC `TIMESTAMPTZ` everywhere, and use `PX` millisecond TTLs (returning `410` immediately when `remaining_ms <= 0`).
4. **Click-counter loss, stats dip, deadlocks & Redis command mismatch (#6, #10):** Never use `GET`+`DEL`, `KEYS *`, or destructive `HGETDEL` without inflight durability. Use `HINCRBY` on `{stats}:*:pending`, atomic Lua `RENAME`+`HSCAN`, ascending-`short_code` `unnest` batch `UPDATE`, monotonic `DB + pending + inflight` stats reads, Dockerfile exec-form `CMD`, `stop_grace_period` > shutdown budget, and strict reverse teardown (`stop_event` → final flush → `aclose()` → `pg_pool.close()`).
5. **URL/SSRF obfuscation & Nginx `X-Forwarded-For` / DNS traps (#8, #9):** Check `not ip.is_global` (not just `is_private`, which misses CGNAT `100.64.0.0/10`!), unwrap `ip.ipv4_mapped`, detect legacy `inet_aton` decimal/hex/octal/shorthand IPv4, block CRLF/backslashes/schemes even when `ALLOW_PRIVATE_URLS=true`, trust `X-Real-IP` / rightmost untrusted XFF only from `TRUSTED_PROXIES`, and avoid Nginx Plus-only `health_check` directives or blind `POST` retries.

### Reconciliations Across Research Files

| Topic | Divergence Across Docs | Adopted Decision & Rationale |
|-------|------------------------|------------------------------|
| **Nginx image** | `STACK.md`: `1.30-alpine` (`1.30.9`); `ARCHITECTURE.md`/`PITFALLS.md`: `1.27-alpine` (`1.27.3+`) | **`nginx:1.30-alpine` (`1.30.9-alpine`)** — current stable branch, strictly `>= 1.27.3`, so OSS `zone` + `resolve` + `resolver 127.0.0.11` works natively. |
| **Postgres / Python / Redis versions** | `STACK.md`: PG `18.7`, Py `3.13`, Redis `8.12`; `ARCHITECTURE.md`/`PITFALLS.md`: PG `16/17`, Py `3.12`, Redis `7.x`/`7.4` | **`postgres:18-alpine` (`18.7`)**, **`python:3.13-slim-trixie`** (`requires-python >= 3.12`, fixes CVE-2024-4032), **`redis:8-alpine` (`8.12`)** (BSD-3-Clause swap: `valkey/valkey:9.2-alpine`). |
| **Redis `maxmemory-policy`** | `ARCHITECTURE.md`: `volatile-lru` (no TTL on state keys); `PITFALLS.md`: `noeviction` | **`volatile-lru` locally with strict NO-TTL invariant** on `id:seq`, `{stats}:*`, and `metrics:cache:*` (asserted in tests!), backed by AOF + PG HWM recovery. Prevents single-node cache `OOM` write stalls while never evicting IDs/counters. Document **two-instance split** in prod (Cache: `allkeys-lfu`, State: `noeviction`). |
| **Click-flush drain primitive** | `FEATURES.md`: `GETDEL` / Lua; `PITFALLS.md`: avoid Redis-8-only `HGETDEL` on 7.x, prefer Lua swap; `ARCHITECTURE.md`: Lua `RENAME` + `HSCAN` | **Lua atomic `RENAME` + `inflight_keys` + `HSCAN`** (even on Redis 8.x!). Unlike destructive `HGETDEL`, inflight snapshots survive PG failures until `COMMIT`, prevent stats dips, avoid `KEYS *`, and stay compatible with Redis 7.x, Redis 8.x, and Valkey 9.2 using `{stats}` Cluster hash tags. |
| **PG driver & migrations** | `STACK.md`: direct `asyncpg` + plain `.sql`; `ARCHITECTURE.md`/`FEATURES.md`: Alembic (+ optional SQLAlchemy) | **Direct `asyncpg 0.32.0` + numbered `migrations/*.sql` + `schema_migrations` + `pg_advisory_lock`** run by a one-shot Compose `migrate` service. Leaner, faster, and clearer DDL for 1 main table; pool budget via `min_size`/`max_size` (`3 × 15 = 45 < ~85` usable). |
| **Sentinel key format & `X-Cache` enum** | `FEATURES.md`: `__MISSING__`/`__EXPIRED__`, `NEG-HIT`; `ARCHITECTURE.md`: `url:{code}` `"__404__"`/`"__410__"`; `PITFALLS.md`: `neg:{code}`, `NEG_HIT` | **Single key `url:{code}`** with JSON positive payload or **`"__404__"` / `"__410__"`** sentinels (1-RTT atomic overwrite on `POST /shorten` + Lua race guard on miss). Hyphenated `X-Cache`: `HIT \| MISS \| NEG-HIT \| EXPIRED-HIT \| BYPASS`. |
| **Rate-limit algorithm & headers** | `ARCHITECTURE.md`: fixed/sliding window; `FEATURES.md`: Token Bucket + IETF `RateLimit-*`; `PITFALLS.md`: avoid fixed-window `2×` spike, cites `X-RateLimit-*` | **Atomic Redis Lua Token Bucket** (1 Hash per IP) returning `429`, jittered `Retry-After`, and RFC 9651 **`RateLimit-Policy` / `RateLimit`** headers (draft-12). |
| **Error contract** | `FEATURES.md`: RFC 9457 `application/problem+json`; `ARCHITECTURE.md`: generic JSON errors | **RFC 9457 `application/problem+json`** globally (`type`, `title`, `status`, `detail`, `instance`, `request_id`, plus `errors` / `retry_after` extensions). |
| **Compose replica definition** | `ARCHITECTURE.md`: explicit `api-1..3` (`&api-common`); `PITFALLS.md`: `deploy.replicas: 3` | **Explicit `api-1`, `api-2`, `api-3` sharing `&api-common`** for deterministic `X-Replica-ID` values in `curl` demos, **still** paired with Nginx `zone` + `resolve` + `resolver 127.0.0.11` so recreating any replica refreshes DNS cleanly. Note `deploy.replicas: 3` alternative. |
| **Base62 alphabet & `301` `max-age`** | `FEATURES.md`: `[0-9A-Za-z]`, `301` cap `3600s`; `ARCHITECTURE.md`: `0-9a-zA-Z`, `301` `max-age=300`; `PITFALLS.md`: `301` `max-age=86400` | Freeze alphabet **`0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ`** so `62^6 == 56,800,235,584 == "1000000"` deterministically. `302` → `Cache-Control: private, no-store`; `301` → `public, max-age={min(REDIRECT_301_MAX_AGE, remaining_ttl)}` with env default `REDIRECT_301_MAX_AGE=300`. |
| **DB telemetry layout** | `ARCHITECTURE.md`: unindexed columns on `urls` (`fillfactor=85`); `PITFALLS.md`: unindexed or separate `link_stats` | **Unindexed columns on `urls` with `fillfactor = 85`** — achieves HOT updates with zero extra table/JOIN in v1. |
| **Uvicorn shutdown flags** | `STACK.md`: `--timeout-lame-duck 5`; `ARCHITECTURE.md`/`PITFALLS.md`: `--timeout-graceful-shutdown 15` | Use **`--timeout-graceful-shutdown 15`** with Compose `stop_grace_period: 30s`; verify `--timeout-lame-duck` interaction in Phase 5 planning so `lame_duck + graceful + flush (5s) < 30s`. |

## Implications for Roadmap

Based on dependency ordering, vertical-slice testability, and pitfall-to-phase binding, structure the project into **6 phases**:

### Phase 1: Foundation, Database Schema & Pure Domain Logic
**Rationale:** Locks down configuration, schema invariants, Base62 math, URL/SSRF defenses, and error contracts with zero distributed race conditions before wiring Redis/concurrency.
**Delivers:** `pyproject.toml` + `uv.lock`, `pydantic-settings` config, `structlog` JSON logger + pure ASGI middleware (`X-Request-ID`, `X-Replica-ID`), RFC 9457 exception handlers, Compose DB/cache baseline (`postgres:18-alpine`, `redis:8-alpine` AOF + `volatile-lru`, one-shot `migrate` service with `pg_advisory_lock`), `migrations/0001_initial_schema.sql` (`urls`, `custom_url_id_seq`, `id_allocator_state`, `COLLATE "C"`, `fillfactor = 85`, partial `ix_urls_expires_at`, `chk_urls_id_namespace`), pure `domain/` (`base62.py`, `url_validator.py`, `RESERVED_SLUGS`), and parameterized unit tests.
**Addresses:** URL validation & SSRF rules, custom alias regex & reserved-word protection, Base62 encoding, PostgreSQL schema & migrations, structured JSON logging, RFC 9457 errors.
**Avoids:** Pitfall #2 (case-sensitive collation & reserved slugs), Pitfall #9 (IPv6-mapped, `100.64.0.0/10` CGNAT, obfuscated IPv4, CRLF/backslash, Pydantic `HttpUrl` trailing-slash quirks, `ALLOW_PRIVATE_URLS` scope leak), `CREATE TABLE IF NOT EXISTS` migration races, `INTEGER` PKs, `:latest` tags.

### Phase 2: Write Path, Distributed Hi/Lo ID Allocator & Health Probe
**Rationale:** Establishes pooled async DB/Redis connectivity, atomic ID range allocation, and Redis-restart recovery before the read path populates or invalidates cache keys.
**Delivers:** `asyncpg` pool (fleet-budgeted `min_size`/`max_size`), `redis.asyncio` pool (`redis[hiredis]`), centralized `lua_scripts.py` (`alloc_block.lua`, `seed_floor.lua`), `id_allocator.py` (local `[lo, hi]` + `asyncio.Lock`, PG advisory-lock HWM bootstrap, per-block `id_allocator_state` update, `urls_pkey` rollback retry), `url_repository.py`, `url_service.py` (custom alias `409`, auto-gen collision retry, best-effort cache warm overwriting stale `"__404__"`), `POST /api/v1/shorten` (`201 Created`, `Location`, `Cache-Control: no-store`), `GET /healthz` readiness probe, and integration tests including mid-run Redis `DEL id:seq` / `FLUSHALL` recovery.
**Uses:** `asyncpg 0.32.0`, `redis[hiredis] 8.2.1`, FastAPI `0.168.4`.
**Addresses:** `POST /api/v1/shorten`, Hi/Lo Base62 allocation, custom alias conflicts, `ttl_seconds` persistence, `GET /healthz`.
**Avoids:** Pitfall #1 (Hi/Lo collision after wipe/eviction/rollback), Pitfall #2 (misclassifying auto-gen vs custom alias `UniqueViolationError`), non-atomic counter seeding.

### Phase 3: Read Path, Cache-Aside, Negative Caching & Stampede Protection
**Rationale:** Implements the 100:1 read hot path on top of durable `urls` rows and positive cache writes, with strict route ordering so catch-all `/{short_code}` never shadows fixed routes.
**Delivers:** `cache_repository.py` (`url:{code}` JSON + `"__404__"`/`"__410__"` sentinels, `PX` millisecond expiry-capped TTL + jitter, Lua negative-cache race guard), `singleflight.py` (`asyncio.Future` coalescing), distributed Redis lock (`SET NX PX 2000` + UUID compare-and-delete Lua + bounded retry/fallback), `redirect_service.py` (in-app `expires_at` check, `X-Cache` enum, security headers), `GET /{short_code}` router **registered last** (`redirect_slashes=False`, default `302` + `Cache-Control: private, no-store`, strict `?redirect=301|302` override with capped `max-age`, `404`/`410`, invalid-slug pre-filter), plus stampede, negative-cache race, and `ttl_seconds=2` boundary tests.
**Implements:** Two-tier Cache-Aside + negative/tombstone caching + singleflight/lock.
**Addresses:** `GET /{short_code}`, `301` vs `302`, `404` vs `410`, TTL capping/jitter, stampede protection, diagnostic/security headers.
**Avoids:** Pitfall #2 (route ordering & `redirect_slashes`), Pitfall #3 (penetration, poisoning, `T1`/`T2` race), Pitfall #4 (thundering herd, unsafe lock release), Pitfall #5 (`410` race, `EX 0` crash, TZ drift), Pitfall #7 (`301` analytics suppression).

### Phase 4: Click Telemetry, Background Flush Worker & Stats API
**Rationale:** Attaches non-blocking click and cache-hit/miss counting directly to Phase 3's redirect path and delivers cooperative shutdown draining required before wrapping containers in Phase 5.
**Delivers:** Single-RTT Redis pipeline on redirects (`HINCRBY` on `{stats}:clicks:pending`, `{stats}:hits:pending`, `{stats}:misses:pending` for existing links only + global `INCR metrics:cache:*`), Lua atomic `RENAME` swap to `{stats}:{kind}:inflight:{replica_id}:{seq}` + `SADD {stats}:inflight_keys`, non-blocking `HSCAN`, ascending-`short_code` `UPDATE ... FROM unnest(...)`, `ClickFlushWorker` in FastAPI `lifespan` (`asyncio.Event` stop, strong task ref, exception resilience, orphan-inflight reclaim, final flush prior to `aclose()`/`pg_pool.close()`), `stats_service.py`, `GET /api/v1/stats/{short_code}` (monotonic `db + pending + inflight`, `cache_hit_ratio`, post-expiry readable), plus concurrent click + multi-replica flush + injected PG-failure integration tests.
**Addresses:** Atomic click/cache counters, background & shutdown flush, `GET /api/v1/stats/{short_code}`, cardinality-safe global counters.
**Avoids:** Pitfall #6 (lost clicks, stats dip, double-count, deadlocks, `KEYS *`, Redis-8-only `HGETDEL`), Pitfall #10 (`aclose()` deprecation, premature pool close, silent background-task death).

### Phase 5: Rate Limiting, Multi-Replica Nginx Stack & Graceful Shutdown
**Rationale:** Wraps the complete API + worker inside production-grade containers behind Nginx with multi-replica coordination, proxy-safe IP rate limiting, and verified `SIGTERM` drains.
**Delivers:** Atomic Redis Lua Token Bucket rate limiter on `POST /api/v1/shorten` (`429`, jittered `Retry-After`, RFC 9651 `RateLimit-Policy`/`RateLimit` headers, explicit outage policy), `TRUSTED_PROXIES`-aware client IP extractor, multi-stage `Dockerfile` (`python:3.13-slim-trixie`, `uv sync --frozen --no-dev`, exec-form `CMD` with Uvicorn graceful drain), `nginx:1.30-alpine` `nginx.conf` (`zone`, `resolver 127.0.0.11 valid=5s ipv6=off`, `resolve`, `keepalive 32`, `max_fails`/`fail_timeout`, idempotent-only `proxy_next_upstream`, forwarded headers), complete `docker-compose.yml` (`pg_isready -h 127.0.0.1 -U -d`, Redis AOF + `volatile-lru` + named volume, one-shot `migrate`, `api-1..3` via `&api-common` with `stop_grace_period: 30s`, Python stdlib healthcheck, internal network isolation), and live multi-replica / spoofed-XFF / kill-1-replica tests.
**Addresses:** Rate limiting, Nginx 3-replica load balancing, forwarded & `X-Replica-ID` headers, single-command `docker compose up --build`, graceful shutdown drain.
**Avoids:** Pitfall #8 (stale DNS, Plus-only `health_check`, `X-Forwarded-For` spoofing, duplicate `POST` retries, `container_name` conflict), Pitfall #10 (shell-form `CMD`, `stop_grace_period` overrun, `max_connections` overshoot), Compose cold-start traps (`depends_on`, `initdb` false positive, missing `curl` in slim image).

### Phase 6: Automated Verification Suite, `curl` Proof Script & System-Design Docs
**Rationale:** Validates the entire cold-started stack end-to-end against every requirement and produces the reference-architecture documentation deliverables grounded in the actual built code.
**Delivers:** Complete unit + live-stack integration test suite (`pytest`, `pytest-asyncio`, `httpx`, `asgi-lifespan`, `fakeredis`, `ruff`, `mypy`) passing from `docker compose down -v && docker compose up --build`, executable `scripts/verify.sh` (`curl -i` without `-L`, proving `201`, `301`/`302`, `404`, `410`, `X-Cache` transitions, `429`, spoofed-XFF rejection, and `X-Replica-ID` distribution across all 3 replicas), and `docs/SYSTEM_DESIGN.md` (architecture + ASCII write/read/flush/shutdown diagrams, directory tree, hash-map vs distributed ID mental model, Base62 math, SQL vs NoSQL trade-offs, 1M+ user capacity estimation, Failure Modes & Next Steps — open redirects, DNS rebinding/SSRF, Cache vs State Redis split, DB sharding, Kafka/ClickHouse async pipeline, ID obfuscation, Bloom filters, Valkey swap).
**Addresses:** Complete automated test suite, system-design documentation, executable `curl` verification script.
**Avoids:** Pitfall #7 (`curl -L` obscuring redirect headers / breaking offline CI), unchecked items from PITFALLS.md's "Looks Done But Isn't" checklist, doc-to-code drift.

### Phase Ordering Rationale

- **Invariants before concurrency (1 → 2 → 3 → 4):** Schema constraints, Base62 alphabet, and SSRF checks (Phase 1) must be proven in pure unit tests before introducing Redis Lua state (Phase 2), race-prone caches/locks (Phase 3), and async background flushes (Phase 4).
- **Redirects before telemetry before shutdown (3 → 4 → 5):** `ClickFlushWorker` depends on redirects emitting deltas and `docker compose stop` depends on `ClickFlushWorker` executing the final drain; building all 3 inside one replica before adding Nginx (Phase 5) isolates failures cleanly.
- **Proof & docs last (6):** Running `scripts/verify.sh` and writing `SYSTEM_DESIGN.md` against the finalized cold-boot Compose stack guarantees every header, DDL column, and capacity assumption matches reality.

### Research Flags

Phases needing targeted research / version verification during planning:
- **Phase 1:** Pin exact `ghcr.io/astral-sh/uv` tag and lock transitive pins in `uv.lock` (`STACK.md` had `LOW` confidence on `uv`'s exact patch tag and `httptools`/`asgi-lifespan` single-mirror entries).
- **Phase 5:** Verify exact Uvicorn `0.58.0` `--timeout-lame-duck` vs `--timeout-graceful-shutdown` lifecycle interaction with FastAPI `lifespan` and exact RFC 9651 Structured Field formatting for `draft-ietf-httpapi-ratelimit-headers` draft-12 `RateLimit-Policy`/`RateLimit`.

Phases with standard, well-documented patterns (skip `--research-phase`):
- **Phase 2:** Hi/Lo Lua scripts, `pg_advisory_xact_lock`, and `asyncpg` pool setup are fully specified.
- **Phase 3:** Cache-Aside, `singleflight`, `SET NX PX` + Lua unlock, and RFC 9110 `301`/`302`/`404`/`410` semantics are fully specified.
- **Phase 4:** `HINCRBY`, Lua `RENAME`+`HSCAN`, ascending-`short_code` `unnest` batch `UPDATE`, and `asyncio.Event` shutdown drain are fully specified.
- **Phase 6:** Standard `pytest`/`httpx`/`curl -i` verification and synthesis docs from built contracts and verified capacity math.

## Confidence Assessment

| Area | Confidence | Notes |
|------|------------|-------|
| Stack | MEDIUM | Cross-checked via `websearch` against PyPI, GitHub releases, vendor sites, and Docker Hub; no live Context7/PyPI API MCP available. Several secondary pins (`uv`, `httptools`, `asgi-lifespan`, `orjson`, `dbmate`, `slowapi`) are `LOW` single-mirror checks. |
| Features | MEDIUM | Cross-checked against RFC 9110, RFC 9111, RFC 9457, IETF `draft-ietf-httpapi-ratelimit-headers` (draft-12), OWASP SSRF Cheat Sheet, Bitly v4, Shlink, Dub.co, Kutt v2, and Redis docs. |
| Architecture | MEDIUM | Cross-checked against official FastAPI, Uvicorn, `redis-py`, Redis persistence/hash-tag, Nginx 1.27.3+ `resolve`, and PostgreSQL storage/HOT-update docs; Base62 and capacity math computed deterministically locally. |
| Pitfalls | MEDIUM | Cross-checked against Redis, PostgreSQL, Nginx, Python 3.12 CVE-2024-4032, Pydantic v2, RFC 9110, and Docker Compose official behaviors and documented edge cases. |

**Overall confidence:** MEDIUM

### Gaps to Address

Explicit decisions and open questions to lock during requirements definition and phase planning (do not leave implicit):

- **`MIN_TTL_SECONDS` default:** `FEATURES.md` suggests `60` in production and `1` in test/Compose environments so `410 Gone` is verifiable in seconds. Decide code default (`60` vs `1`) and document the Compose/`.env.example` override explicitly.
- **`MAX_URL_LENGTH` exact cap:** `FEATURES.md` and `ARCHITECTURE.md` recommend `2048` (DB `TEXT` column + matching `CHECK` constraint; configurable up to `8192`), while `PITFALLS.md` notes Pydantic's `HttpUrl` default `2083` or `4096`. Lock one value across validator, Pydantic schema, and SQL `CHECK` so they never disagree silently.
- **Rate-limiter Redis-outage behavior (fail-open vs fail-closed):** Recommend **fail-open** (availability-first, structured warning log + global counter, optional tiny in-process fallback cap) for this reference API while documenting **fail-closed** (`503`) for high-abuse public deployments — confirm choice in requirements.
- **Redis licensing:** Confirm `redis:8-alpine` (`AGPLv3`/`RSALv2`/`SSPLv1` tri-license) is acceptable for local/reference distribution vs swapping to BSD-3-Clause `valkey/valkey:9.2-alpine` (wire-compatible with `redis[hiredis] 8.2.1`).
- **Cache TTL unit (`PX` vs `EX`):** Adopt `PX` (millisecond precision) for positive cache writes to avoid the `EX 0` boundary crash cleanly (while returning `410` immediately when `remaining_ms <= 0`). Confirm in Phase 3 plan.
- **API vs DB alias flag naming & negative-cache `404` `Cache-Control`:** Lock `is_custom_alias` (API JSON) vs `is_custom` (DB column) or standardize both to one name; confirm `Cache-Control: no-store` on `404` in v1 (safer than `max-age=5` when custom aliases can be created immediately after a miss).
- **Optional P2 endpoints in v1:** Decide in requirements whether `HEAD /{short_code}` (no click increment) and separate `GET /livez` ship in Phase 3/2 or defer to v1.x.
- **`BASE_URL` self-redirect check & `RESERVED_SLUGS`:** Confirm exact `BASE_URL` host matching (`http://localhost` vs `http://localhost:8080`) for Compose and test harnesses so tests never trip self-redirect blocking unexpectedly.
- **Uvicorn `--timeout-lame-duck` & `uv` exact patch pin:** Verify live on container build in Phases 1 and 5; run `uv lock` at scaffold time to pin transitive packages (`Starlette`, `python-dotenv`, etc.).
- **Local `pytest` / Docker host tooling:** Note no live benchmarks were run during research; sub-10ms p95/p99 targets should be empirically verified once Phase 6 completes.

## Sources

### Primary (HIGH confidence)
- Deterministic local arbitrary-precision arithmetic (Base62 powers, `BIGINT` max, per-row/key byte budgets, 1M/10M/100M capacity tables) — see [ARCHITECTURE.md](./ARCHITECTURE.md).
- *(No Context7 or live PyPI/MCP docs server was available in this session; web-verified official documentation is classified as `MEDIUM` below per project policy.)*

### Secondary (MEDIUM confidence)
- Detailed URLs and verification notes live in each source file: [STACK.md](./STACK.md#sources), [FEATURES.md](./FEATURES.md#sources), [ARCHITECTURE.md](./ARCHITECTURE.md#sources), and [PITFALLS.md](./PITFALLS.md#sources).
- **Python ecosystem:** FastAPI PyPI & release notes (`0.168.4`), Pydantic (`2.14.4`), `pydantic-settings` (`2.16.4`), Uvicorn (`0.58.0`), `asyncpg` (`0.32.0`), `redis-py` (`8.2.1`) & `hiredis` (`3.5.0`), `structlog` (`26.1.0`), `pytest` (`9.2.0`), `pytest-asyncio` (`1.5.0`), `httpx` (`0.29.0`), `fakeredis` (`2.42.0`), `ruff` (`0.17.8`), `mypy` (`2.5.0`), Python PEP 719 & CVE-2024-4032 (`3.12.4+` / `3.13`).
- **Infrastructure & protocols:** PostgreSQL (`18.7-alpine`, HOT updates, `fillfactor`, `pg_advisory_xact_lock`), Redis (`8.12-alpine`, persistence, eviction, `GETDEL`/`HGETDEL`, Lua, `{hash_tag}`, licensing) & Valkey (`9.2-alpine`), Nginx (`1.30.9-alpine`, 1.27.3+ OSS `resolve`, `realip`), RFC 9110, RFC 9111, RFC 9457, IETF `draft-ietf-httpapi-ratelimit-headers` (draft-12), OWASP SSRF Prevention Cheat Sheet.
- **Domain benchmarks:** Bitly API v4, Shlink, Dub.co, Kutt v2.

### Tertiary (LOW confidence)
- Single-source / patch-unresolved checks from [STACK.md](./STACK.md): `uv` (`0.13.x–0.14.x`, verify exact tag at scaffold), `httptools` (`0.9.0`), `asgi-lifespan` (`2.1.0`), `orjson` (`3.13.0`), `dbmate` (`2.39.0`), `slowapi` (`0.1.10`).

---
*Research completed: 2026-12-25*
*Ready for roadmap: yes*
