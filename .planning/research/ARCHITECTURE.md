# Architecture Research

**Domain:** High-traffic, Bitly-style URL shortener (Python + FastAPI, PostgreSQL, Redis, Nginx, 3 replicas)
**Researched:** 2026-12-25
**Confidence:** MEDIUM (web-verified against official Nginx, Redis, PostgreSQL, FastAPI, Uvicorn, and redis-py docs; exact Base62 and capacity math computed locally)

> **Design stance:** This is a read-heavy (100:1) distributed lookup system, not a CRUD app. Keep the redirect hot path (`GET /{short_code}`) off the PostgreSQL write path, eliminate per-write coordination via Redis-backed Hi/Lo ID block allocation, guard every cache miss against penetration and stampedes, and protect non-evictable Redis state (`id:seq`, pending telemetry hashes) from LRU eviction and restart rollback.

---

## Standard Architecture

### System Overview

```text
                                 [ Clients / curl / Bots ]
                                            │
                                            │ HTTP/1.1 (port 80)
                                            ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  Edge / L7 Reverse Proxy                                                     │
│  ┌────────────────────────────────────────────────────────────────────────┐  │
│  │  Nginx (1.27.3+ OSS)                                                   │  │
│  │  - upstream api_pool (round-robin + keepalive + max_fails/fail_timeout)│  │
│  │  - Forwarded headers: X-Forwarded-For, X-Real-IP, X-Forwarded-Proto    │  │
│  │  - Pass-through observability: X-Replica-ID, X-Request-ID              │  │
│  │  - Passive health checks (active /healthz checked by Docker Compose)   │  │
│  └──────┬─────────────────────────────┬──────────────────────────────┬────┘  │
└─────────┼─────────────────────────────┼──────────────────────────────┼───────┘
          │ HTTP/1.1 keepalive          │ HTTP/1.1 keepalive           │
          ▼                             ▼                              ▼
┌─────────────────────┐      ┌─────────────────────┐      ┌─────────────────────┐
│  FastAPI Replica 1  │      │  FastAPI Replica 2  │      │  FastAPI Replica 3  │
│  (X-Replica-ID:     │      │  (X-Replica-ID:     │      │  (X-Replica-ID:     │
│   api-1)            │      │   api-2)            │      │   api-3)            │
│                     │      │                     │      │                     │
│  Middleware:        │      │  Middleware:        │      │  Middleware:        │
│   Corr-ID, JSON Log │      │   Corr-ID, JSON Log │      │   Corr-ID, JSON Log │
│   X-Replica-ID      │      │   X-Replica-ID      │      │   X-Replica-ID      │
│  Routers:           │      │  Routers:           │      │  Routers:           │
│   shorten/redirect/ │      │   shorten/redirect/ │      │   shorten/redirect/ │
│   stats/healthz     │      │   stats/healthz     │      │   stats/healthz     │
│  In-Process State:  │      │  In-Process State:  │      │  In-Process State:  │
│   Hi/Lo [lo..hi]    │      │   Hi/Lo [lo..hi]    │      │   Hi/Lo [lo..hi]    │
│   Singleflight map  │      │   Singleflight map  │      │   Singleflight map  │
│  Lifespan Worker:   │      │  Lifespan Worker:   │      │  Lifespan Worker:   │
│   ClickFlushWorker  │      │   ClickFlushWorker  │      │   ClickFlushWorker  │
└────┬────────────┬───┘      └────┬────────────┬───┘      └────┬────────────┬───┘
     │            │               │            │               │            │
     └────────────┼───────────────┼────────────┼───────────────┼────────────┘
                  │               │            │               │
      ┌───────────▼───────────┐   │   ┌────────▼───────────────▼──────────┐
      │  Redis 7.x            │   │   │  PostgreSQL 16/17 (Source of      │
      │  (AOF everysec +      │   │   │  Truth)                           │
      │   volatile-lru)       │   │   │                                   │
      │  - url:{code} cache   │   │   │  - urls (BIGINT PK, UNIQUE code,  │
      │  - __404__ / __410__  │   │   │    COLLATE "C", fillfactor = 85,  │
      │  - lock:url:{code}    │   │   │    partial ix_urls_expires_at)    │
      │  - rl:shorten:{ip}    │   │   │  - custom_url_id_seq (1..62^6-1)  │
      │  - id:seq (NO TTL!)   │   │   │  - id_allocator_state (HWM floor) │
      │  - {stats}:* (NO TTL!)│   │   │  - advisory lock for bootstrap    │
      └───────────────────────┘   │   └───────────────────────────────────┘
                                  └── ClickFlushWorker batches sorted
                                      UPDATE ... FROM (VALUES ...) to PG
```

### Component Responsibilities

| Component | Responsibility | Typical Implementation |
|-----------|----------------|------------------------|
| **Nginx Reverse Proxy** | L7 round-robin across 3 replicas, keepalive pooling to upstreams, passive failover (`max_fails=3 fail_timeout=10s`), forwarded client IP headers, request buffering/timeouts | `nginx:1.27-alpine` (`upstream` with `zone`, `keepalive 32`, `proxy_http_version 1.1`, `Connection ""`). Explicit `api-1`/`api-2`/`api-3` services locally for deterministic `X-Replica-ID`; `resolve` + `resolver 127.0.0.11 valid=5s ipv6=off` for dynamic `--scale`. |
| **HTTP Middleware** | Assigns/propagates `X-Request-ID`, injects `X-Replica-ID`, measures latency, emits structured JSON access logs, handles domain exceptions cleanly | Pure ASGI middleware in `app/api/middleware.py` (avoids `BaseHTTPMiddleware` streaming/context overhead) |
| **API Routers** | Thin HTTP boundary: Pydantic v2 validation, rate-limit dependency check, status code mapping (`201`, `301`/`302`, `400`/`422`, `404`, `409`, `410`, `429`, `503`), response headers (`Location`, `Cache-Control`) | `FastAPI` routers split by concern (`shorten.py`, `redirect.py`, `stats.py`, `health.py`). Mount `/api/v1/*` and `/healthz` **before** catch-all `/{short_code}`! |
| **Domain / Service Layer** | Core business logic with zero FastAPI imports: URL/SSRF validation, Base62 encoding, Hi/Lo ID allocation + Redis restart recovery, Cache-Aside + negative cache + singleflight/lock, stats merge (DB + Redis pending + inflight) | Plain async Python services (`url_service.py`, `redirect_service.py`, `stats_service.py`, `id_allocator.py`, `url_validator.py`, `rate_limiter.py`, `base62.py`) |
| **Repository / Cache Layer** | Parameterized SQL queries, transaction control, Redis commands, Lua scripts (`SCRIPT LOAD` / `EVALSHA` with fallback), connection pool lifecycle | `url_repository.py` (`asyncpg` or SQLAlchemy 2.x async over `asyncpg`) and `cache_repository.py` (`redis.asyncio`, closing with `await pool.aclose()`) |
| **ClickFlushWorker** | Periodic background flush (e.g., every 5s) + graceful-shutdown final flush of pending click & per-link cache hit/miss deltas into PostgreSQL; reclaims orphaned inflight hashes | `asyncio.Task` managed inside FastAPI `@asynccontextmanager lifespan`, controlled by `asyncio.Event` (not raw cancellation mid-commit) |
| **Redis** | Hot URL cache, negative/expired tombstones, distributed singleflight lock, rate-limit counters, Hi/Lo global sequence (`id:seq`), atomic click & cache-metric delta buffers | Single Redis 7.x container configured with `appendonly yes`, `appendfsync everysec`, `aof-use-rdb-preamble yes`, `maxmemory-policy volatile-lru` |
| **PostgreSQL** | Durable source of truth for URL mappings, uniqueness constraints, custom alias ID sequence, Hi/Lo recovery high-water mark, aggregate click/cache counts | Single PostgreSQL container with migrations (Alembic), `BIGINT` PK, `COLLATE "C"` `short_code`, `fillfactor = 85` for HOT updates |

---

## Recommended Project Structure

```text
url_shortener/
├── docker-compose.yml              # nginx + api-1/2/3 (&api-common) + postgres + redis
├── Dockerfile                      # Multi-stage python:3.12-slim; exec-form CMD uvicorn
├── pyproject.toml                  # Dependencies, ruff, mypy, pytest config
├── alembic.ini                     # Migration config
├── .env.example                    # Documented runtime toggles (SSRF, redirect mode, TTLs)
├── nginx/
│   └── nginx.conf                  # Upstream pool, keepalive, headers, failover, timeouts
├── alembic/
│   ├── env.py                      # Async SQLAlchemy/asyncpg migration runner
│   └── versions/
│       └── 0001_initial_schema.py  # urls table, custom_url_id_seq, id_allocator_state, indexes
├── src/
│   └── url_shortener/
│       ├── __init__.py
│       ├── main.py                 # FastAPI app factory, lifespan, router registration order
│       ├── config.py               # pydantic-settings typed env config
│       ├── logging.py              # Structured JSON logger + correlation_id ContextVar
│       ├── api/
│       │   ├── __init__.py
│       │   ├── middleware.py       # ASGI request ID, X-Replica-ID, timing/JSON access log
│       │   ├── dependencies.py     # DI providers (services, rate limiter, client IP extraction)
│       │   ├── schemas.py          # Request/response Pydantic v2 models
│       │   ├── errors.py           # Domain exceptions -> HTTP status JSON handlers
│       │   └── routers/
│       │       ├── health.py       # GET /healthz (DB/Redis probe + draining 503)
│       │       ├── shorten.py      # POST /api/v1/shorten
│       │       ├── stats.py        # GET /api/v1/stats/{short_code}
│       │       └── redirect.py     # GET /{short_code} (registered LAST!)
│       ├── domain/
│       │   ├── models.py           # Dataclasses/types: UrlRecord, CachedUrl, StatsSnapshot
│       │   ├── exceptions.py       # AliasConflictError, UrlExpiredError, UnsafeUrlError, ...
│       │   ├── base62.py           # Pure, bijective Base62 encode/decode (0-9a-zA-Z)
│       │   └── url_validator.py    # Scheme/hostname/literal-IP SSRF guard (env toggleable)
│       ├── services/
│       │   ├── id_allocator.py     # Hi/Lo local range + Lua INCRBY + DB HWM bootstrap
│       │   ├── url_service.py      # Create short link (auto/custom alias, collision retry, warm cache)
│       │   ├── redirect_service.py # Cache-aside, negative cache, 410 check, singleflight, telemetry
│       │   ├── stats_service.py    # Merges PG durable totals + Redis pending/inflight deltas
│       │   ├── rate_limiter.py     # Atomic Redis Lua fixed/sliding-window IP limiter
│       │   └── click_flusher.py    # Lifespan background flush worker + shutdown drain + orphan recovery
│       ├── repositories/
│       │   ├── db.py               # Async engine/pool setup & clean disposal
│       │   ├── redis_client.py     # ConnectionPool setup & aclose()
│       │   ├── lua_scripts.py      # Embedded Lua scripts: alloc_block, seed_floor, swap_pending,
│       │   │                       #   unlock_if_match, rate_limit_allow, merge_inflight_back
│       │   ├── url_repository.py   # SQL CRUD, HWM queries, pg_advisory_xact_lock, sorted batch flush
│       │   └── cache_repository.py # Cache get/set (TTL+jitter), negative/410 tombstones, telemetry ops
│       └── telemetry/
│           └── singleflight.py     # In-process asyncio.Future coalescer keyed by short_code
├── tests/
│   ├── conftest.py                 # Unit fakes + integration fixtures (PG/Redis/ASGI client)
│   ├── unit/
│   │   ├── test_base62.py
│   │   ├── test_url_validator.py
│   │   ├── test_id_allocator.py
│   │   └── test_singleflight.py
│   └── integration/
│       ├── test_shorten_api.py
│       ├── test_redirect_caching.py
│       ├── test_stats_flush.py
│       ├── test_rate_limit.py
│       └── test_redis_recovery.py  # Simulates FLUSHALL/wiped id:seq mid-flight!
├── scripts/
│   └── verify.sh                   # Executable curl proof: 201, 301/302, 404, 410, cache, 429, replicas
└── docs/
    └── SYSTEM_DESIGN.md            # Hash-map vs distributed, SQL vs NoSQL, capacity, failure modes
```

### Structure Rationale

- **`src/url_shortener/` layout:** Prevents accidental imports from the repo root during `pytest` and cleanly packages the service.
- **Explicit router registration order:** `health.py`, `shorten.py`, and `stats.py` are mounted **before** `redirect.py` (`GET /{short_code}`). Combined with a reserved-alias blocklist (`api`, `healthz`, `docs`, `redoc`, `openapi.json`, `favicon.ico`, `robots.txt`), system paths can never be shadowed by user aliases.
- **Pure `domain/` layer:** `base62.py` and `url_validator.py` carry zero I/O or FastAPI imports, enabling fast deterministic unit tests.
- **Centralized `lua_scripts.py`:** Every multi-step atomic Redis operation (Hi/Lo floor check, click-hash swap, lock compare-delete, rate limit) lives in one auditable module with `EVALSHA` caching and automatic `NOSCRIPT` reload.
- **Separate `telemetry/singleflight.py`:** Keeps in-process request coalescing reusable and unit-testable independently of Redis locks.

---

## PostgreSQL Schema & Redis Keyspace Design

### PostgreSQL Schema (Migration `0001_initial_schema.py`)

```sql
-- Dedicated sequence for custom aliases (strictly below 62^6 = 56,800,235,584)
CREATE SEQUENCE custom_url_id_seq
    AS BIGINT
    START WITH 1
    INCREMENT BY 1
    MAXVALUE 56800235583
    NO CYCLE;

-- Single-row high-water mark guard against Redis restarts losing unused allocated blocks
CREATE TABLE id_allocator_state (
    name              TEXT PRIMARY KEY,
    last_allocated_id BIGINT NOT NULL CHECK (last_allocated_id >= 56800235583),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO id_allocator_state (name, last_allocated_id)
VALUES ('url_id', 56800235583);

-- Main URL mapping table
-- fillfactor = 85 reserves 15% free space per 8KB heap page so non-indexed
-- click_count / cache_hits / cache_misses updates execute as HOT updates
-- (zero index write amplification on background telemetry flushes).
CREATE TABLE urls (
    id           BIGINT PRIMARY KEY,
    short_code   VARCHAR(32) COLLATE "C" NOT NULL,
    long_url     TEXT NOT NULL CHECK (char_length(long_url) BETWEEN 1 AND 2048),
    is_custom    BOOLEAN NOT NULL DEFAULT FALSE,
    click_count  BIGINT NOT NULL DEFAULT 0 CHECK (click_count >= 0),
    cache_hits   BIGINT NOT NULL DEFAULT 0 CHECK (cache_hits >= 0),
    cache_misses BIGINT NOT NULL DEFAULT 0 CHECK (cache_misses >= 0),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at   TIMESTAMPTZ NULL,
    CONSTRAINT uq_urls_short_code UNIQUE (short_code),
    CONSTRAINT chk_urls_id_namespace CHECK (
        (is_custom = FALSE AND id >= 56800235584)
        OR (is_custom = TRUE  AND id BETWEEN 1 AND 56800235583)
    )
) WITH (fillfactor = 85);

-- Partial index: only indexes rows that actually expire (keeps index tiny in shared_buffers)
CREATE INDEX ix_urls_expires_at
    ON urls (expires_at)
    WHERE expires_at IS NOT NULL;
```

**Why every DDL detail matters:**
- **`COLLATE "C"` on `short_code`:** URL paths are case-sensitive (RFC 3986). `"C"` collation guarantees byte-exact equality, faster B-tree comparisons, and immunity to OS locale/glibc collation-version drift across container upgrades.
- **`id >= 56800235584` (`62^6`) for auto-generated rows:** First generated code is `1000000` (7 Base62 chars; capacity before 8 chars = `62^7 - 62^6 = 3,464,814,370,624` ≈ 3.46 trillion URLs). Every 1–6 char human-friendly vanity alias (`go`, `docs`, `promo`) sits cleanly outside the generated sequence space.
- **`fillfactor = 85` + unindexed telemetry columns:** `click_count`, `cache_hits`, and `cache_misses` are deliberately **not** indexed, so periodic batch updates chain within the same 8KB page via PostgreSQL HOT (Heap-Only Tuple) updates without touching `urls_pkey`, `uq_urls_short_code`, or `ix_urls_expires_at`.
- **Single-lookup HWM query:** `SELECT MAX(id) FROM urls WHERE id >= 56800235584` performs a single backward scan of `urls_pkey` in `O(log N)` (< 0.1 ms) — zero extra index needed.

### Redis Keyspace Design

> **Critical Redis configuration:** Run Redis with `appendonly yes`, `appendfsync everysec`, `aof-use-rdb-preamble yes`, and **`maxmemory-policy volatile-lru`** (never `allkeys-lru`!). Only evictable cache/lock/rate-limit keys receive TTLs. Coordinator and telemetry keys carry **NO TTL**, so memory pressure can **never** evict `id:seq` or drop un-flushed click counts. (At larger scale, split into two Redis instances: *Cache Redis* with `allkeys-lfu` and *State/Counter Redis* with `noeviction`.)

| Key Pattern | Type | Example Value | TTL Policy | Evictable? | Purpose |
|-------------|------|---------------|------------|------------|---------|
| `url:{short_code}` | String (JSON) | `{"u":"https://ex.com","e":1767225600}` | `min(BASE_TTL + jitter(0..15%), remaining_ttl)` | Yes | Hot URL positive cache (`e` = Unix epoch seconds or `null`) |
| `url:{short_code}` | String (sentinel) | `__404__` | `30..60s + jitter` | Yes | Negative cache (cache-penetration defense against random code scans) |
| `url:{short_code}` | String (sentinel) | `__410__` | `300s + jitter` | Yes | Expired-link tombstone (keeps repeat hits on expired links off PG) |
| `lock:url:{short_code}` | String (UUID token) | `c9a4...` | `PX 2000` (2s) | Yes | Cross-replica stampede mutex (`SET NX PX`, compare-and-delete Lua) |
| `rl:shorten:{client_ip}:{win}` | String (int) | `14` | `EX 65` (window + 5s) | Yes | Fixed-window (or Lua sliding-window counter) rate limit on `POST /api/v1/shorten` |
| `id:seq` | String (int) | `56800238583` | **NONE** | **No** | Global Hi/Lo block counter (`>= 62^6 - 1`), guarded by Lua floor check |
| `{stats}:clicks:pending` | Hash | `{ "1000000": "42", ... }` | **NONE** | **No** | Pending redirect click deltas (`HINCRBY`, 1 atomic RTT, zero orphan keys) |
| `{stats}:hits:pending` | Hash | `{ "1000000": "40", ... }` | **NONE** | **No** | Pending per-code Redis cache hit deltas |
| `{stats}:misses:pending` | Hash | `{ "1000000": "2", ... }` | **NONE** | **No** | Pending per-code Redis cache miss deltas |
| `{stats}:{kind}:inflight:{replica_id}:{seq}` | Hash | snapshot of `pending` | **NONE** | **No** | Active flush snapshot while PG transaction runs; deleted only after `COMMIT` |
| `{stats}:inflight_keys` | Set | `{stats}:clicks:inflight:api-1:17...` | **NONE** | **No** | Registry of active/crashed inflight hashes for stats reads & orphan reclaim |
| `metrics:cache:hits` / `misses` / `neg_hits` | String (int) | `184920` | **NONE** | **No** | Global atomic `INCR` counters for operational observability |

*Note on `{stats}` hash tag:* Wrapping `stats` in curly braces forces `{stats}:*:pending`, `{stats}:*:inflight:*`, and `{stats}:inflight_keys` onto the **same Redis Cluster hash slot**, keeping multi-key Lua `RENAME` scripts cluster-safe (`CROSSSLOT`-free) without redesign. At Redis Cluster scale, shard into `{stats:0}` … `{stats:63}` via `crc32(short_code) % 64`.

*Note on `INCR` vs `HINCRBY`:* Using `INCR` per key (`click:pending:{code}`) + `SADD click:dirty {code}` creates 2 commands per redirect, doubles per-key RAM overhead, and risks orphan keys if a replica dies between `INCR` and `SADD`. `HINCRBY` on `{stats}:clicks:pending` achieves the same atomic integer increment in **1 RTT** with packed memory and zero orphan keys. Global counters (`metrics:cache:*`) still use plain `INCR`.

---

## Architectural Patterns

### Pattern 1: Hi/Lo Redis Range Allocator + Base62 + Restart Recovery

**What:** Each API replica holds an in-memory integer cursor `[cursor, hi]` guarded by an `asyncio.Lock`. On `POST /api/v1/shorten`, the replica pops `cursor` in RAM (~100 ns, **zero network RTT** for 999 of 1,000 writes) and encodes it locally with Base62 (`0-9a-zA-Z`). Only when exhausted does it fetch a new block of `BLOCK_SIZE` (default `1000`) from Redis via a **floor-guarded Lua script**.

**Key Base62 Milestones (computed, alphabet `0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ`):**

| Value | Base62 | Length | Meaning |
|-------|--------|--------|---------|
| `62^6` = `56,800,235,584` | `1000000` | 7 chars | First auto-generated ID |
| `62^6 + 999` = `56,800,236,583` | `10000g7` | 7 chars | End of first 1,000-ID block |
| `62^7 - 1` = `3,521,614,606,207` | `ZZZZZZZ` | 7 chars | Last 7-char code (~3.46 trillion capacity) |
| `2^63 - 1` = `9,223,372,036,854,775,807` | `aZl8N0y58M7` | 11 chars | Signed PostgreSQL `BIGINT` max |

*(Correction note: `62^6` is **56.8 billion**, `62^7` is **3.52 trillion**, and `62^10` is **839 quadrillion** — verify powers instead of quoting blog posts.)*

**Custom Alias Separation (3-Layer Defense):**
1. **Primary-key isolation:** Custom aliases draw `id` from `custom_url_id_seq` (`1 .. 56,800,235,583`); auto-generated rows occupy `[56,800,235,584 .. 2^63-1]`, enforced by `chk_urls_id_namespace`. PKs can **never** collide.
2. **Reserved-word blocklist:** Reject aliases matching system routes (`api`, `healthz`, `docs`, `redoc`, `openapi.json`, `admin`, `static`, `metrics`, `favicon.ico`, `robots.txt`).
3. **Short-code uniqueness & collision handling:** `UNIQUE (short_code)` is the final gatekeeper. If a user chooses a 7-char pure Base62 alias (e.g., `myalias`, which decodes to trillions above `1000000`), it works naturally without surprising UX rejections; if the auto-generator ever reaches that number later, `INSERT` catches `UniqueViolationError` on `uq_urls_short_code`, discards that single ID, and retries (max 3 attempts). Duplicate custom aliases immediately return **`409 Conflict`**. *(Alternative at extreme Bitly scale: forbid custom aliases of length 7 matching pure Base62 so auto-gen never retries.)*

**Lua Block-Allocation Guard (prevents silent reset to `0..1000` after Redis wipe):**

```lua
-- alloc_block.lua
-- KEYS[1] = "id:seq"
-- ARGV[1] = block_size (e.g., "1000")
-- ARGV[2] = min_valid  (e.g., "56800235583", i.e., 62^6 - 1)
local cur = redis.call('GET', KEYS[1])
if (not cur) or (tonumber(cur) < tonumber(ARGV[2])) then
    return {0, 0}  -- Sentinel: uninitialized or wiped! Caller MUST bootstrap from PG.
end
local hi = redis.call('INCRBY', KEYS[1], tonumber(ARGV[1]))
return {hi - tonumber(ARGV[1]) + 1, hi}
```

**Lua Monotonic High-Water Mark Seed (safe under concurrent replica startups):**

```lua
-- seed_floor.lua
-- KEYS[1] = "id:seq"
-- ARGV[1] = safe_floor (max_db_id + SAFETY_MARGIN)
local cur = tonumber(redis.call('GET', KEYS[1]) or '0')
local floor = tonumber(ARGV[1])
if cur < floor then
    redis.call('SET', KEYS[1], floor)
    return floor
end
return cur
```

**All 3 Redis Restart / Overlap Recovery Cases Handled:**
1. **Cold start (empty Redis):** `alloc_block.lua` returns `{0, 0}` → replica acquires `pg_advisory_xact_lock(hashtext('url_id_bootstrap'))` in PostgreSQL → reads `GREATEST(COALESCE(MAX(id) WHERE id >= 62^6, 62^6-1), id_allocator_state.last_allocated_id)` → adds `SAFETY_MARGIN` (e.g., `BLOCK_SIZE * 100 = 100,000` to leapfrog any live replicas' unused in-memory blocks) → persists `last_allocated_id = safe_floor` → runs `seed_floor.lua` (monotonic upward only).
2. **Mid-flight Redis wipe (`FLUSHALL` / lost AOF):** Next block fetch gets `{0, 0}` immediately — refuses to issue `1..1000` — and executes the same bootstrap sequence. On every normal block fetch, replica also updates `id_allocator_state` once per 1,000 writes (0.1% overhead) so even un-inserted in-memory blocks are accounted for.
3. **Stale RDB/AOF rollback (Redis restores counter `< MAX(urls.id)`):** `INSERT` hits `UniqueViolationError` specifically on `urls_pkey` (distinguished from `uq_urls_short_code`!). Replica discards its stale local `[cursor, hi]` block, invokes DB HWM bootstrap (pushing `id:seq` monotonically above `MAX(urls.id) + SAFETY_MARGIN`), fetches a fresh block, and retries (up to 3 times).

**Trade-offs:** Gaps in IDs on replica restart (completely fine for URL shorteners — short codes do not need gaplessness). Sequential Base62 reveals approximate creation volume; if enumeration resistance is required later, apply a bijective 64-bit Feistel/linear permutation before Base62 encoding (documented in Failure Modes & Next Steps).

---

### Pattern 2: Cache-Aside + Negative Caching + Two-Tier Stampede Protection

**What:** Protect PostgreSQL from both random nonexistent code floods (**cache penetration**) and viral TTL-expiry bursts (**cache stampede / thundering herd**).

**When to use:** Every `GET /{short_code}` redirect request.

**Two-tier stampede protection:**
1. **Tier 1 — In-process `singleflight` (`asyncio.Future` map):** 500 concurrent requests for an expired hot key arriving at Replica 1 coalesce onto **1** Redis lock check / DB query; the other 499 await the same `Future`.
2. **Tier 2 — Distributed Redis lock (`lock:url:{code}`):** Across 3 replicas, only **1** replica acquires `SET lock:url:{code} <uuid> NX PX 2000`, queries PostgreSQL, populates Redis with `BASE_TTL + random_jitter(0..15%)` (capped to remaining `expires_at - now`), and releases the lock via compare-and-delete Lua. Losing replicas sleep briefly (20–50 ms with jitter) and re-read Redis; after bounded retries, they fall through to PostgreSQL so a slow lock holder never stalls reads.

```python
# Conceptual two-tier lookup flow (no FastAPI imports)
async def resolve(self, short_code: str) -> ResolvedLink:
    cached = await self.cache.get_url(short_code)
    if cached is not None:
        return self._handle_cached_hit(short_code, cached)  # increments hits/neg_hits

    # Coalesce concurrent misses inside this replica
    return await self.singleflight.do(
        key=short_code,
        fn=lambda: self._load_with_lock_and_fill(short_code),
    )
```

**Trade-offs:** Adds ~10–30 LOC and an in-process dict keyed by *currently in-flight* miss codes (memory stays near zero — entries delete in `finally:`). On a cold Redis miss with healthy lock contention, latency is 1 PG point-lookup (~1–3 ms).

---

### Pattern 3: Atomic Counter Buffer + Sorted Batch Flush + HOT Updates

**What:** Never execute `UPDATE urls SET click_count = click_count + 1` on `GET /{short_code}`. Buffer deltas in Redis Hashes (`HINCRBY`), atomically rotate via Lua `RENAME` to a replica-scoped inflight hash, scan non-blockingly (`HSCAN`), sort keys to eliminate deadlocks, and apply a single batched PostgreSQL `UPDATE`.

**Deadlock-free batch SQL:**

```sql
UPDATE urls AS u
SET click_count  = u.click_count  + v.click_delta,
    cache_hits   = u.cache_hits   + v.hit_delta,
    cache_misses = u.cache_misses + v.miss_delta
FROM (
    SELECT unnest($1::varchar[]) AS short_code,
           unnest($2::bigint[])  AS click_delta,
           unnest($3::bigint[])  AS hit_delta,
           unnest($4::bigint[])  AS miss_delta
) AS v
WHERE u.short_code = v.short_code;
```

Sorting the parallel arrays ascending by `short_code` before execution guarantees identical row-lock acquisition order across all 3 replicas — eliminating Postgres deadlock errors (`40P01`) even under overlapping flushes.

**Trade-offs:** Click counts in PostgreSQL lag by up to `FLUSH_INTERVAL_SECONDS` (default 5s), while `GET /api/v1/stats/{short_code}` sums `DB durable + Redis pending + active inflight` for near-real-time accuracy. Abrupt `kill -9` on Redis with `appendfsync everysec` risks losing at most ~1 second of telemetry deltas (acceptable for click analytics, zero impact on URL durability).

---

### Pattern 4: In-Memory Hash-Map Mental Model vs Distributed Lookup at Scale

| Dimension | Single-Node In-Memory Hash Map (`dict`) | Distributed Stack (Redis + PostgreSQL + Hi/Lo Base62) |
|-----------|-----------------------------------------|-------------------------------------------------------|
| **Lookup complexity / latency** | `O(1)` in RAM (~50–200 ns) | `O(1)` Redis hash (~0.5–1.5 ms RTT), `O(log N)` PG B-tree miss (~1–5 ms) |
| **Multi-replica consistency** | Broken — link created on Replica 1 returns `404` on Replica 2 | Shared Redis + single PG source of truth; immediately consistent across all replicas |
| **Durability across restarts** | Volatile — total data loss on process restart/deploy | Durable — PG WAL + Redis AOF (`everysec`) |
| **Memory ceiling** | Bounded by smallest replica's RAM (100M+ rows = tens of GB duplicated per replica!) | Only hot working set (~top 20% active links) sits in shared Redis; cold tail lives on disk in PG |
| **ID generation** | `counter += 1` inside one process (collides across replicas) | Hi/Lo Redis `INCRBY` blocks + Base62 = globally collision-free, zero lock per write |
| **When it's enough** | Single-process CLI, unit test fake, ephemeral demo | Multi-replica production service serving 1M+ users |

*Mental model takeaway:* Think of **PostgreSQL** as the durable, disk-backed authority, **Redis** as a shared network-attached hash map holding the hot 20% working set, and each replica's **Hi/Lo block** as a tiny process-local ticket roll carved out of one global sequence.

---

## Data Flow

### 1. Write Path (`POST /api/v1/shorten`)

```text
Client
  │ POST /api/v1/shorten { long_url, custom_alias?, ttl_seconds? }
  ▼
Nginx (adds X-Forwarded-For, X-Real-IP, X-Forwarded-Proto)
  │
  ▼
FastAPI Middleware (sets X-Request-ID, X-Replica-ID, JSON logger)
  │
  ▼
[1] Rate Limiter (Redis Lua on rl:shorten:{client_ip}:{win})
  ├── exceeded? ─────────────────────────────────────────────► 429 Too Many Requests
  ▼
[2] Pydantic + URL/SSRF Validator (http/https only; valid host;
    blocks localhost/loopback/RFC1918/link-local unless env toggle)
  ├── invalid / blocked? ────────────────────────────────────► 400 / 422 JSON error
  ▼
[3] Short Code Resolution
  ├── custom_alias present:
  │     check format + reserved words ──(bad)───────────────► 400 / 422
  │     SELECT nextval('custom_url_id_seq') (1..62^6-1)
  └── auto-generated:
        Hi/Lo local allocator.next_id()
        ├── block exhausted? ─► Redis EVALSHA alloc_block.lua
        │                         └── {0,0} (wiped)? ─► PG advisory lock + MAX(id)+margin
        │                                               + seed_floor.lua -> retry alloc
        └── base62_encode(id) (>= 7 chars, starts at "1000000")
  ▼
[4] PostgreSQL INSERT INTO urls (...)
  ├── uq_urls_short_code violation:
  │     ├── custom_alias? ──────────────────────────────────► 409 Conflict
  │     └── auto-gen hit old custom alias? -> retry (max 3)
  ├── urls_pkey violation (stale Redis RDB rollback!):
  │     └── discard local block -> bootstrap HWM from PG -> fetch fresh block -> retry (max 3)
  ▼
[5] Write-Through / Cache Warm (best-effort; never fail 201 if Redis blip!)
  │ SET url:{short_code} '{"u":"...","e":...}' EX min(BASE_TTL+jitter, ttl_seconds)
  ▼
201 Created { short_code, short_url, long_url, is_custom, created_at, expires_at }
```

### 2. Read Path (`GET /{short_code}`) — Cache Hit, Miss, Negative Cache & `410 Gone`

```text
Client
  │ GET /{short_code}?redirect=301|302  (default from env: 302 Found)
  ▼
Nginx ──► FastAPI Replica (middleware sets X-Replica-ID, X-Request-ID)
  │
  ▼
[1] Redis GET url:{short_code}
  │
  ├── HIT "__404__" (Negative Cache):
  │     Redis INCR metrics:cache:neg_hits (fire-and-forget / pipelined)
  │     └──► 404 Not Found  (PostgreSQL untouched!)
  │
  ├── HIT "__410__" (Expired Tombstone):
  │     Redis INCR metrics:cache:hits
  │     └──► 410 Gone       (PostgreSQL untouched!)
  │
  ├── HIT '{"u":"...","e":epoch|null}' (Positive Cache):
  │     ├── if e is not null and now >= e:
  │     │     SET url:{short_code} "__410__" EX 300+jitter
  │     │     └──► 410 Gone
  │     └── valid:
  │           Pipeline (1 RTT):
  │             HINCRBY {stats}:clicks:pending {short_code} 1
  │             HINCRBY {stats}:hits:pending   {short_code} 1
  │             INCR    metrics:cache:hits
  │           └──► 302 Found (or 301 if override/env) + Location: long_url
  │                (+ Cache-Control: no-store for 302; max-age=300 for 301 demo)
  │
  └── MISS (nil):
        ▼
      [2] In-Process Singleflight (coalesces N concurrent misses on this replica -> 1)
            ▼
          [3] Acquire Redis Lock: SET lock:url:{code} <token> NX PX 2000
            ├── lock lost? sleep 20-50ms (jitter) -> re-check Redis (up to 3x, then DB fallback)
            └── lock won:
                  Double-check Redis GET url:{code} (may have just been filled!)
                  ▼
                [4] PostgreSQL SELECT long_url, expires_at FROM urls WHERE short_code = $1
                  ├── Not found:
                  │     SET url:{code} "__404__" EX (30..60 + jitter)
                  │     INCR metrics:cache:neg_hits
                  │     release lock (Lua compare-del)
                  │     └──► 404 Not Found
                  │
                  ├── Found, expired (expires_at <= now):
                  │     SET url:{code} "__410__" EX (300 + jitter)
                  │     release lock
                  │     └──► 410 Gone
                  │
                  └── Found, active:
                        ttl = min(BASE_TTL + jitter, floor(expires_at - now))
                        SET url:{code} '{"u":"...","e":...}' EX max(ttl, 1)
                        release lock
                        Pipeline: HINCRBY clicks +1, HINCRBY misses +1, INCR metrics:cache:misses
                        └──► 302 / 301 Redirect + Location: long_url
```

*Redirect caching detail:* For `302 Found`, include `Cache-Control: private, no-store` (or `no-cache`) so analytics stay accurate across repeat visits; for `?redirect=301`, include `Cache-Control: public, max-age=300` (bounded for demo safety — never permanent immutable during testing!). Note: wait on Redis pipeline with a short timeout (e.g., 50 ms); never let a non-critical stats blip turn a valid `302` into a `500`.

### 3. Stats Read Path (`GET /api/v1/stats/{short_code}`)

```text
GET /api/v1/stats/{short_code}
  ├── PG: SELECT id, short_code, long_url, is_custom, click_count, cache_hits,
  │              cache_misses, created_at, expires_at FROM urls WHERE short_code = $1
  │     └── missing? ──► 404 Not Found
  ├── Redis pipeline (1 RTT):
  │     HGET {stats}:clicks:pending {code}
  │     HGET {stats}:hits:pending   {code}
  │     HGET {stats}:misses:pending {code}
  │     SMEMBERS {stats}:inflight_keys  ──(if non-empty, HGET each inflight key for {code})
  └── Response 200 OK:
        total_clicks = db.click_count + pending_clicks + inflight_clicks
        cache_hits   = db.cache_hits  + pending_hits   + inflight_hits
        cache_misses = db.cache_misses + pending_misses + inflight_misses
        (+ pending_clicks, created_at, expires_at, is_expired)
```

*(Window note: a brief microsecond overlap exists between PG `COMMIT` and Redis `DEL inflight_key` where stats reads may briefly double-count one flush batch; durable PG totals are **never** double-counted.)*

### 4. Background Click-Flush Flow (Periodic Every `5s` + Final Shutdown Flush)

```text
ClickFlushWorker tick (per replica, every FLUSH_INTERVAL_SECONDS = 5s)
  │
  ▼
[1] Lua atomic swap (per metric kind: clicks, hits, misses):
      if EXISTS {stats}:{kind}:pending:
          RENAME {stats}:{kind}:pending {stats}:{kind}:inflight:{replica_id}:{seq}
          SADD   {stats}:inflight_keys  {stats}:{kind}:inflight:{replica_id}:{seq}
          return 1
      else: return 0
  │ (All replicas can run this safely! Whichever swaps first owns the snapshot;
  │  others see empty pending and immediately return 0 — zero double-flush!)
  ▼
[2] Non-blocking HSCAN each claimed inflight hash (batch size 500) -> merge into dict[short_code]
  ▼
[3] Sort keys ascending by short_code (prevents row-lock deadlocks across replicas)
  ▼
[4] Single PG transaction: batched UPDATE urls SET ... FROM (SELECT unnest(...))
  ├── COMMIT succeeds:
  │     Redis pipeline: DEL inflight_key + SREM {stats}:inflight_keys inflight_key
  └── DB error / timeout:
        Keep inflight_key in Redis (or Lua HINCRBY merge back into pending + DEL + SREM)
        Log error -> retry next tick (no click loss!)
```

### 5. Graceful Shutdown Sequence (SIGTERM Coordination)

```text
docker compose stop  (stop_grace_period: 25s)
  │
  ▼ SIGTERM -> PID 1 (Dockerfile EXEC form: CMD ["uvicorn", ...])
  │
[1] Uvicorn intercepts SIGTERM:
    - Stops accepting new TCP connections
    - Drains in-flight HTTP requests (up to --timeout-graceful-shutdown 15)
    - (Note: flipping app.state.shutting_down = True makes /healthz return 503
       before drain finishes if wired to a pre-shutdown hook / Nginx drain)
  │
[2] FastAPI lifespan resumes after `yield`:
    - Sets flush_stop_event.set() (clean cooperative stop — NOT abrupt task.cancel()!)
    - Awaits ClickFlushWorker (timeout 5s), which runs one FINAL flush pass
      (atomic Lua swap -> PG batched UPDATE -> DEL inflight)
    - If final flush fails, leaves inflight key in Redis for surviving replicas
  │
[3] Close pools in reverse dependency order:
    - await redis_pool.aclose()   (redis-py >= 5.0; do NOT call deprecated .close())
    - await db_engine.dispose()
  │
[4] Process exits 0 cleanly (well inside Docker's 25s stop_grace_period)
```

*Dockerfile trap:* Never use shell-form `CMD uvicorn ...` — `/bin/sh -c` fails to forward `SIGTERM`, causing Docker to hang 25s and hard-kill the container with `SIGKILL`, dropping in-flight requests and skipping the final click flush.

---

## Capacity Estimation Model (1M+ Users, 100:1 Read:Write Ratio)

All figures below are computed directly (1024-based GiB/TiB for RAM/storage, 86,400 s/day).

### Assumptions & Per-Row Byte Breakdown

- **PostgreSQL row + overhead (~386 B -> plan at 400 B/row):**
  - Heap overhead: `23 B` tuple header + `1 B` null bitmap + `4 B` line pointer = `28 B`
  - Payload (aligned): `id` (`8 B`) + `short_code` avg (`8 B`) + `long_url` avg (`124 B`) + `is_custom` (`8 B` aligned) + `click_count`/`cache_hits`/`cache_misses` (`24 B`) + `created_at`/`expires_at` (`16 B`) -> **`~200 B` raw**
  - With `fillfactor = 85` heap headroom: `200 / 0.85 ≈ 235 B`
  - Indexes: `urls_pkey` (`~40 B`) + `uq_urls_short_code` (`~48 B`) + partial `ix_urls_expires_at` (assuming 30% expiring links: `~12 B` amortized) = **`~100 B`**
  - Plus ~15% MVCC bloat headroom: `(235 + 100) × 1.15 ≈ 386 B` → **400 B/row planning budget**
- **Redis hot entry (~300–320 B/key):**
  - Key `"url:1000000"` (`11 B`) + compact JSON `{"u":"<120B URL>","e":1767225600}` (`~145 B`) + Redis `dictEntry`/`robj`/SDS/expiry metadata/jemalloc slab (`~120–160 B`) ≈ **320 B/key planning budget**
- **Read/Write ratio:** `100:1`; Peak factor: `3×` average (plan `5×` for flash spikes).

### Workload Tiers

| Metric | 1M+ Users (Baseline: 1M DAU, 1 link/DAU/day) | Heavy 1M DAU (10M links/day) | Bitly-Class (100M links/day) |
|--------|----------------------------------------------|------------------------------|------------------------------|
| **New URLs / day** | 1,000,000 | 10,000,000 | 100,000,000 |
| **Write QPS (avg / 3× peak)** | 11.6 / 35 WPS | 115.7 / 347 WPS | 1,157.4 / 3,472 WPS |
| **Redirects / day (100:1)** | 100,000,000 | 1,000,000,000 | 10,000,000,000 |
| **Read QPS (avg / 3× peak)** | **1,157 / 3,472 RPS** | **11,574 / 34,722 RPS** | **115,741 / 347,222 RPS** |
| **New links / year** | 365M | 3.65B | 36.5B |
| **PG Storage / year (400 B/row)** | **136.0 GiB** | **1.33 TiB** | **13.28 TiB** |
| **PG Storage / 5 years** | **0.66 TiB** | **6.64 TiB** | **66.39 TiB** |
| **Redis RAM — 20% of daily *new* links** | 0.06 GiB (200K keys) | 0.60 GiB (2M keys) | 5.96 GiB (20M keys) |
| **Redis RAM — 20% of *daily read requests* (conservative textbook upper bound)** | **5.96 GiB** (20M keys) | **59.60 GiB** (200M keys) | **596.05 GiB** (2B keys) |
| **Redis RAM — 20% of *1-year corpus* (73M / 730M / 7.3B keys)** | **21.76 GiB** | **217.56 GiB** | **2.12 TiB** |
| **Ingress/Egress bandwidth (est. ~500 B/req avg at peak)** | ~1.7 MB/s (14 Mbps) | ~17 MB/s (140 Mbps) | ~174 MB/s (1.4 Gbps) |

*Why two "20% RAM" rows?* Interview guides often multiply `20% × daily total reads` (upper bound assuming every cached link is only read once). Under real Pareto traffic (80% of reads hitting a small working set of popular links), **1M DAU baseline fits comfortably in a single 4–8 GiB Redis instance** (and even 20% of an entire year's 365M corpus fits on one 32 GiB Redis node).

---

## PostgreSQL vs NoSQL (DynamoDB / Cassandra) Trade-Offs

| Dimension | PostgreSQL (Chosen Primary) | Amazon DynamoDB | Apache Cassandra |
|-----------|-----------------------------|-----------------|------------------|
| **Read latency (point lookup by `short_code`)** | 1–3 ms on warm buffer pool; Redis absorbs ~95%+ reads | Single-digit ms (sub-ms w/ DAX) | Single-digit ms on partition-key hit |
| **Write scaling** | Single primary comfortably handles ~2K–10K WPS (well above 1M DAU baseline of 35–350 WPS); sharding needed beyond ~10K+ sustained WPS | Virtually unlimited auto-partitioned horizontal writes | Linear masterless horizontal write scaling |
| **Custom alias uniqueness** | Native `UNIQUE` constraint + ACID `INSERT`; trivial `409 Conflict` | `ConditionExpression: attribute_not_exists(short_code)` | Lightweight Transactions (`IF NOT EXISTS`, Paxos overhead) |
| **Hi/Lo HWM & atomic bootstrap** | `pg_advisory_xact_lock` + `MAX(id)` B-tree tail scan built-in | Needs separate counter item / external lock | Needs separate KGS / ZooKeeper / etcd |
| **Telemetry & expiration cleanup** | Native batched `UPDATE`, HOT updates, partial `expires_at` index, ad-hoc SQL analytics | Requires DynamoDB Streams/TTL (eventual delete up to 48h) + external analytics | Tombstone accumulation & compaction pain for frequent counter updates / deletes |
| **Local Docker reproducibility & ops cost** | Single lightweight container, zero cloud lock-in, easy Alembic migrations | Requires DynamoDB Local emulator (behavior drift vs prod) | Heavy JVM RAM footprint + nodetool/repair/compaction complexity |

**Decision:** Start with **PostgreSQL** — at 1M+ DAU (35–350 peak WPS), a single primary PostgreSQL node is nowhere near saturated once redirects hit Redis and click increments are batched. Revisit **Citus/Vitess hash-sharding** (shard key: `short_code` or `id`) or **DynamoDB/Cassandra** only if sustained link creation exceeds single-primary write IOPS or total storage crosses multi-TB operational backup limits.

---

## Scaling Considerations

| Scale | Architecture Adjustments |
|-------|--------------------------|
| **1K–100K users** (Docker Compose reference stack) | Single Nginx + 3 FastAPI replicas + 1 Redis (`volatile-lru`, AOF `everysec`) + 1 PostgreSQL (`fillfactor=85`). Handles thousands of cached RPS locally. |
| **1M+ users** (10K–35K peak RPS) | Split Redis into **Cache Redis** (`allkeys-lfu`) and **State/Counter Redis** (`noeviction`, Sentinel/managed HA). Add PostgreSQL **read replicas** (for cache misses/stats) + **PgBouncer** transaction pooling. Replace direct DB flushes with **Kafka/Redpanda → ClickHouse** for raw event-level click analytics (geo/device/referrer). Put a **CDN/edge proxy** in front for `301` hot links. |
| **10M–100M+ users** (100K–350K+ peak RPS) | Horizontally shard PostgreSQL (or migrate mapping table to DynamoDB/Cassandra keyed by `short_code`). Shard `{stats:0..63}` pending hashes across Redis Cluster. Add active multi-region replication and bloom filters at edge before Redis to drop junk scans even faster. |

### Scaling Priorities (What Breaks First)

1. **First bottleneck — DB connection exhaustion / uncached misses:** Fix with Redis Cache-Aside, negative caching (`__404__`), singleflight + distributed lock, and PgBouncer when scaling replicas past ~10–20 processes.
2. **Second bottleneck — Synchronous write contention on telemetry or IDs:** Already designed out via Hi/Lo blocks and batched HOT click flushes; next step at extreme volume is async event streaming (Kafka → ClickHouse).
3. **Third bottleneck — Single Redis instance memory/CPU or failover:** Split cache from `id:seq`/counters, enable Redis Sentinel/Cluster, and shard `{stats}` buckets.

---

## Anti-Patterns

### Anti-Pattern 1: Raw `INCRBY` Without Floor Guard (Silent ID Reset on Redis Wipe)
- **What people do:** Run `redis.incrby("id:seq", 1000)` directly on block exhaustion.
- **Why it's wrong:** If Redis restarts empty (lost AOF, `FLUSHALL`, or accidental LRU eviction), `INCRBY` silently starts at `0`, issuing `1..1000` — colliding with custom aliases or breaking the `id >= 62^6` namespace!
- **Do this instead:** Guard allocation with `alloc_block.lua` (returns `{0, 0}` if missing or `< 62^6 - 1`), configure `volatile-lru` with NO TTL on `id:seq`, persist `id_allocator_state` once per block, and handle `urls_pkey` collisions by discarding the stale block and re-bootstrapping from PostgreSQL `MAX(id) + SAFETY_MARGIN`.

### Anti-Pattern 2: Synchronous `UPDATE urls SET click_count = click_count + 1` on Redirects
- **What people do:** Update click counts inside `GET /{short_code}`.
- **Why it's wrong:** Turns a 100:1 read-heavy endpoint into a row-lock hotspot on viral links, multiplying PostgreSQL MVCC dead tuples and destroying sub-10ms latency.
- **Do this instead:** Atomic Redis `HINCRBY` on the redirect hot path + periodic & graceful-shutdown sorted batch flush into unindexed columns on a `fillfactor = 85` table.

### Anti-Pattern 3: `KEYS *` in Click Flush Worker
- **What people do:** Run `KEYS click:pending:*` every 5 seconds to find dirty links.
- **Why it's wrong:** `KEYS` is `O(N)` and blocks the single-threaded Redis event loop, causing tail-latency spikes across all redirects as the keyspace grows.
- **Do this instead:** Store pending deltas inside `{stats}:clicks:pending` Hash, atomically swap via Lua `RENAME` to a replica-scoped inflight hash, and iterate with non-blocking `HSCAN`.

### Anti-Pattern 4: Mounting `/{short_code}` Before `/api/v1/*` or `/healthz`
- **What people do:** Register the catch-all redirect router first in FastAPI.
- **Why it's wrong:** Requests to `/healthz`, `/docs`, or `/openapi.json` match `/{short_code}` and return `404` (and pollute negative cache + DB queries).
- **Do this instead:** Register fixed routes first, catch-all `/{short_code}` last, and enforce a reserved-word blocklist on `custom_alias`.

### Anti-Pattern 5: Hard-Blocking Docker DNS / Stale Upstream IPs or Swallowing `SIGTERM`
- **What people do:** Use shell-form `CMD uvicorn ...` in Dockerfile, omit `stop_grace_period`, or use Nginx `server api:8000;` without `resolver`/`resolve` (in dynamic `--scale` mode).
- **Why it's wrong:** Shell-form `CMD` swallows `SIGTERM`, causing `SIGKILL` data loss of the final click flush; stale DNS breaks recreated container routing with `502 Bad Gateway`.
- **Do this instead:** Use exec-form `CMD`, set `stop_grace_period: 25s` > Uvicorn `--timeout-graceful-shutdown 15`, and use either explicit named services (`api-1..3`) or Nginx 1.27.3+ `zone` + `resolver 127.0.0.11 valid=5s ipv6=off` + `resolve`.

### Anti-Pattern 6: Naive `task.cancel()` Mid-Flush or `client.close()` in `redis-py >= 5`
- **What people do:** Cancel the click-flush worker directly on shutdown (potentially aborting between PG `COMMIT` and Redis `DEL`) or call deprecated `redis.close()`.
- **Why it's wrong:** Cancellation mid-commit forces unnecessary replay/warnings; `.close()` triggers deprecation warnings and leaks async resources in modern `redis-py`.
- **Do this instead:** Use an `asyncio.Event` to trigger a clean final flush cycle and finish with `await redis_pool.aclose()`.

---

## Integration Points

### External / Infrastructure Boundaries

| Service | Integration Pattern | Notes |
|---------|---------------------|-------|
| **Nginx ↔ FastAPI (`api-1..3`)** | HTTP/1.1 keepalive pool (`keepalive 32`, `Connection ""`) | Pass `X-Forwarded-For`, `X-Real-IP`, `X-Forwarded-Proto`; preserve `X-Replica-ID` and `X-Request-ID`. Only trust `X-Forwarded-For` from the Docker proxy subnet when deriving rate-limit client IP. |
| **FastAPI ↔ PostgreSQL** | Async pool via `asyncpg` (or SQLAlchemy 2.x async + `asyncpg`), Alembic migrations | Run migrations as an explicit one-shot init/entrypoint step (or startup check) so 3 replicas don't race `alembic upgrade head` simultaneously! |
| **FastAPI ↔ Redis** | Shared `redis.asyncio.ConnectionPool` (`decode_responses=True`), `EVALSHA` Lua scripts | Configure `socket_timeout` / `socket_connect_timeout` low (e.g., 0.5–1.0s) so Redis trouble degrades fast rather than hanging workers. Always `await pool.aclose()` on shutdown. |
| **Docker Compose Healthchecks** | `service_healthy` startup ordering (`postgres` + `redis` → `migrate` → `api-1..3` → `nginx`) | Use `deploy` or explicit `api-1..3` services sharing YAML anchor `&api-common`. Expose `GET /healthz` returning `503` when DB/Redis unreachable or draining. |

### Internal Module Boundaries

| Boundary | Communication | Notes |
|----------|---------------|-------|
| `api/routers/` ↔ `services/` | Direct async method calls via FastAPI `Depends()` | Routers never import `sqlalchemy`, `asyncpg`, or `redis` directly. |
| `services/` ↔ `repositories/` | Protocol / typed repository interfaces | Enables fast unit testing of `IdAllocator`, `RedirectService`, and `ClickFlushWorker` with in-memory fakes. |
| `domain/` ↔ everything | Pure functions/dataclasses, zero imports outward | `base62.py` and `url_validator.py` stay dependency-free. |
| `ClickFlushWorker` ↔ `lifespan` | `asyncio.Event` stop signal + bounded `await` | Worker runs in the same event loop sharing DB/Redis pools — pools close strictly *after* worker exits. |

---

## Suggested Build Order (Roadmap Slicing Implications)

Each phase delivers a runnable, testable vertical slice with clear dependency ordering:

1. **Phase 1 — Foundation, Schema & Pure Domain Logic:**
   - Project skeleton (`pyproject.toml`, `config.py`, JSON logging/ASGI middleware), `docker-compose.yml` baseline (`postgres`, `redis` with AOF + `volatile-lru`), Alembic migration `0001_initial_schema.py` (`urls`, `custom_url_id_seq`, `id_allocator_state`, `fillfactor = 85`, `COLLATE "C"`).
   - Pure domain modules: `base62.py`, `url_validator.py` (SSRF scheme + literal IP guard), domain exceptions.
   - *Why first:* Zero external race conditions; schema constraints and unit tests lock down invariants before wiring concurrency.
2. **Phase 2 — Write Path (`POST /api/v1/shorten`) & Distributed ID Allocator:**
   - `redis_client.py`, `lua_scripts.py` (`alloc_block`, `seed_floor`), `id_allocator.py` (Hi/Lo + PG advisory-lock HWM recovery + `urls_pkey` retry), `url_repository.py`, `url_service.py`, `shorten.py` router + `/healthz`.
   - Integration test proving concurrent uniqueness AND simulated Redis `FLUSHALL` recovery mid-flight.
3. **Phase 3 — Read Path (`GET /{short_code}`), Caching & Stampede Protection:**
   - `cache_repository.py`, `singleflight.py`, `redirect_service.py` (Cache-Aside, TTL+jitter capped to `expires_at`, negative cache `__404__`, expired tombstone `__410__`, distributed lock), `redirect.py` router (`302` default + `?redirect=301|302` override, registered **last**!).
   - Verify cache hit/miss, `404` penetration block, `410` expiry, and stampede coalescing.
4. **Phase 4 — Click Telemetry, Background Flush Worker & Stats API:**
   - `HINCRBY` telemetry pipeline on redirects, `{stats}` Lua swap + `HSCAN` + sorted deadlock-free PG batch `UPDATE`, `ClickFlushWorker` in FastAPI `lifespan`, orphan recovery, `stats_service.py`, `GET /api/v1/stats/{short_code}`.
5. **Phase 5 — Rate Limiting, Multi-Replica Nginx Stack & Graceful Shutdown:**
   - Redis Lua rate limiter on `/api/v1/shorten` (`429`), Dockerfile (multi-stage, exec-form `CMD`), `nginx/nginx.conf`, 3 replicas (`api-1..3`) with `X-Replica-ID`, `stop_grace_period: 25s`, graceful drain + final flush + `aclose()`.
6. **Phase 6 — End-to-End Verification & System-Design Deliverables:**
   - Full automated test suite, executable `scripts/verify.sh` proving `201`, `301`/`302`, `404`, `410`, cache hits, `429`, and replica distribution across `X-Replica-ID`, plus `docs/SYSTEM_DESIGN.md` (hash-map vs distributed, SQL vs NoSQL, capacity math, Failure Modes & Next Steps).

*Dependency note:* Phase 4 (telemetry flush) depends on Phase 3 (redirects emitting deltas) and Phase 5 (graceful shutdown tests final flush across stopped replicas). Phase 2 (migrate job + Hi/Lo allocator) must precede Phase 5 (multi-replica startup).

---

## Sources

- FastAPI Lifespan Events & Background Tasks: [fastapi.tiangolo.com](https://fastapi.tiangolo.com/advanced/events/) (MEDIUM — verified via search)
- Uvicorn `--timeout-graceful-shutdown` & SIGTERM behavior: [uvicorn.org / uvicorn.run](https://www.uvicorn.org/settings/) (MEDIUM — verified via search)
- `redis-py` async `aclose()` deprecation of `.close()`: [redis.io](https://redis.io/docs/latest/develop/clients/redis-py/) / [redis-py GitHub issues](https://github.com/redis/redis-py) (MEDIUM — verified via search)
- Redis Persistence (`appendfsync everysec`), `INCRBY`, memory overhead, `GETDEL`, `HSCAN`, and Cluster `{hash_tag}` rules: [redis.io/docs](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/) (MEDIUM — verified via search)
- NGINX 1.27.3+ open-sourced `upstream` `server ... resolve` + `zone` + `keepalive` + `max_fails`/`fail_timeout`: [nginx.org `ngx_http_upstream_module`](https://nginx.org/en/docs/http/ngx_http_upstream_module.html) (MEDIUM — verified via search)
- PostgreSQL Heap Tuple Header (23 B), B-tree partial indexes, HOT updates & `fillfactor`, `pg_advisory_xact_lock`, `BIGINT` max (`2^63 - 1`): [postgresql.org/docs](https://www.postgresql.org/docs/current/storage-page-layout.html) (MEDIUM — verified via search)
- Base62 powers, capacity math, and byte sizing: computed locally via Node.js arbitrary-precision arithmetic (deterministic)

---
*Architecture research for: High-Traffic URL Shortener*
*Researched: 2026-12-25*
