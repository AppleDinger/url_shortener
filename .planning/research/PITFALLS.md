# Pitfalls Research

**Domain:** Production-grade high-traffic URL shortener (Python 3.12+ / FastAPI async, PostgreSQL, Redis, Nginx, Docker Compose)
**Researched:** 2026-12-25
**Confidence:** MEDIUM (cross-checked via `websearch` against official Redis, PostgreSQL, Nginx, Python, FastAPI/Uvicorn, Pydantic, RFC 9110, and Docker documentation; `classify-confidence --provider websearch --verified` = `MEDIUM`, no MCP docs server available in this environment)

> **Phase numbering note:** Roadmap phases are not yet finalized; phase names below represent the natural dependency order for this project (Foundation/Schema/IDs/Validation → Core API & Caching → Telemetry/Flushing/Shutdown → Edge/Nginx/Rate Limiting/Compose → Testing/Verification/Docs) so the roadmap planner can bind each pitfall directly to a phase and acceptance test.

## Critical Pitfalls

### Pitfall 1: Hi/Lo Redis ID Collision After Restart, Wipe, or Key Eviction

**What goes wrong:**
Multiple API replicas request new Hi/Lo ID blocks via Redis `INCRBY`, encode them to Base62, and start issuing `short_code` values that **already exist in PostgreSQL**. Every `POST /api/v1/shorten` fails with `UniqueViolationError` (`500` if unhandled, or retry storms under load) — or worse, if `UNIQUE` is missing, silently overwrites existing links and redirects users to the wrong destination.

**Why it happens:**
- Redis is treated as durable source of truth without persistence (`appendonly yes` / `appendfsync everysec` leaves up to ~1s of crash loss; default Docker Redis with no volume or disabled AOF loses 100% of state on restart/recreate).
- Sharing one Redis instance for both hot-link caching and ID counters with `maxmemory-policy allkeys-lru` (or `allkeys-lfu`) lets Redis **silently evict** the `id_counter` key under memory pressure, resetting the next `INCRBY` to `0` (`step`).
- Naive bootstrap sets the counter to `0` or a hardcoded seed on startup without reconciling against PostgreSQL's current high-water mark (`MAX(id)`).
- Multiple replicas booting simultaneously run `IF NOT EXISTS -> SET counter MAX(id)` non-atomically, resetting an already-advancing counter backwards.

**How to avoid:**
1. **Enforce `UNIQUE` constraints on both `id` (`BIGINT PRIMARY KEY`) and `short_code` in PostgreSQL** as the final safety net — never rely solely on Redis uniqueness.
2. **Use `noeviction` and AOF persistence** (`appendonly yes`, `appendfsync everysec`, named Docker volume) for Redis state holding ID counters and pending click deltas. In production (document in Failure Modes & Next Steps), **separate** Cache Redis (`allkeys-lru`) from State/Counter Redis (`noeviction`).
3. **Seed/reconcile atomically via PostgreSQL high-water mark:**
   - Maintain a PostgreSQL sequence or query `SELECT COALESCE(MAX(id), 0) FROM links` (or better: a dedicated monotonic `id_allocator` / `BIGINT` sequence in PG, or store `max_allocated_id` in PG so Hi/Lo blocks are fetched via PG or reconciled into Redis).
   - If Redis holds the counter, bootstrap using `SETNX` (never overwrite an existing higher key) AND on **any** `UniqueViolationError` for an auto-generated code (or if Redis reports missing key on allocation), run a small Lua script that only advances the key forward (`if current < floor then SET key floor end`) using PG's `COALESCE(MAX(id), 0) + safety_margin`, then allocate a fresh block and retry with bounded attempts.
   - Start auto-generated IDs above a fixed offset (e.g., `1_000_000` or Base62-length-bounded seed) so early codes are uniform length and easy to reason about.
4. **Never share a process-local block counter across replicas** without locking within an async worker; use an `asyncio.Lock` around local block exhaustion so two concurrent coroutines in the same replica don't both claim the same `lo` value or trigger duplicate `INCRBY` refills.

**Warning signs:**
- Redis `INFO stats` shows `evicted_keys > 0` or `redis-cli GET id:counter` returns `(nil)` or a value lower than `SELECT MAX(id) FROM links`.
- Burst of `UniqueViolationError` / `409` / `500` responses immediately after `docker compose restart redis` or memory spikes.
- Two newly created links return the same `short_code` or jump backwards in length (e.g., 6-char codes suddenly revert to 1–2 chars).

**Phase to address:**
Phase 1: Core Schema, Hi/Lo ID Allocator & URL Validation (verify with an integration test that wipes the Redis counter key mid-run and confirms the next `POST /api/v1/shorten` recovers past PG `MAX(id)` with zero collisions).

---

### Pitfall 2: Custom Alias Collisions with Future Auto-Generated Base62 Codes and Reserved Paths

**What goes wrong:**
1. A user creates `custom_alias="1aB"` (which is a valid Base62 encoding of integer `id`). Months or minutes later, the Hi/Lo allocator reaches that integer, encodes `"1aB"`, and collides with the custom alias row on `INSERT`.
2. A user creates `custom_alias="healthz"`, `"api"`, `"docs"`, `"redoc"`, `"openapi.json"`, `"favicon.ico"`, or `"robots.txt"`. Either FastAPI's explicit route shadows it (returning `200 OK` JSON instead of `302`, making the created link permanently unreachable), or — if `/{short_code}` is registered first — the custom alias hijacks `/healthz` and breaks Nginx/Docker health checks.
3. Case-sensitivity mismatch: Base62 (`0-9a-zA-Z`) is strictly **case-sensitive** (`aB` != `ab`), so using PostgreSQL `CITEXT` or `.lower()` collapses keyspace from $62^L$ to $36^L$ and causes collisions.

**Why it happens:**
Developers treat `custom_alias` and auto-generated `short_code` as the same column without partitioning their formats/reserved namespaces, or test only with long custom aliases like `"my-launch-page"` (which contain `-`, impossible in Base62) and never test pure alphanumeric aliases like `"abc"`.

**How to avoid:**
1. **Reserve system route names explicitly** in a centralized `RESERVED_ALIASES` frozenset validated on `POST /api/v1/shorten` (return `400`/`422` or `409`): `{"api", "docs", "redoc", "openapi.json", "healthz", "readyz", "livez", "metrics", "stats", "favicon.ico", "robots.txt"}` (case-insensitive check for reserved words so `"DOCS"` or `"HealthZ"` are also rejected).
2. **Enforce strict alias syntax:** regex such as `^[A-Za-z0-9_-]{3,32}$` (disallowing `/`, `.`, `?`, `#`, whitespace, control chars, and single-char surprises — note `openapi.json` contains `.`, also blocked by both regex and reserved list).
3. **Partition or handle Base62 overlap cleanly:**
   - **Option A (strongest):** Start auto-generated IDs at a range whose Base62 length or prefix cannot overlap common short aliases — or restrict `short_code` generation to `is_custom=false` vs `is_custom=true` while enforcing `UNIQUE(short_code)` AND keeping the auto-generator retry-safe (if `INSERT` conflicts on an auto-generated code, fetch next ID from local Hi/Lo block and retry up to N times; only `custom_alias` conflicts return `409 Conflict`!).
   - **Option B (recommended for reference readability):** Document the partition rule clearly (e.g., auto-generated codes use IDs seeded so length $\ge 6$ or specific Base62 range, custom aliases require length 3–32, **plus** retry loop on auto-generated `UNIQUE(short_code)` conflict — belt and suspenders).
4. **Keep `short_code` collation binary / case-sensitive** (`TEXT` / `VARCHAR(32)` with standard UTF-8/C collation, never `CITEXT`), and explicitly reject or document custom-alias case behavior.
5. **FastAPI route ordering & `redirect_slashes=False`:** Register `/healthz`, `/docs`, `/redoc`, `/openapi.json`, and `/api/v1/...` **before** `GET /{short_code}`, and never use `/{short_code:path}` unless multi-segment aliases are intended.

**Warning signs:**
- `POST /api/v1/shorten` with `custom_alias="docs"` or `"healthz"` returns `201`, then `GET /docs` serves Swagger UI instead of redirecting.
- `POST /api/v1/shorten` (no alias) intermittently fails with `409 Conflict` when it hits an existing custom alias instead of retrying with the next ID.
- Creating alias `"AbC"` and `"abc"` fails unexpectedly or redirects to the wrong target.

**Phase to address:**
Phase 1 (schema collation, reserved alias rules, Hi/Lo conflict-retry contract) & Phase 2 (FastAPI route ordering and `redirect_slashes=False`).

---

### Pitfall 3: Cache Penetration & Negative-Cache Poisoning Race

**What goes wrong:**
1. **Cache penetration:** Attackers or bots flood `GET /{random_8_chars}` with non-existent codes. Every miss bypasses Redis and hammers PostgreSQL with point lookups until DB CPU/connections saturate.
2. **Negative-cache poisoning (missing invalidation):** Negative caching stores a tombstone (`__NOT_FOUND__` / `neg:{code}`) for 30–300s to block 404 floods. Later, a user claims that code via `POST /api/v1/shorten` with `custom_alias` (or Hi/Lo assigns it). Without deleting the negative cache key, **`GET /{short_code}` keeps returning `404` for a valid, freshly created link** until TTL expires.
3. **Concurrent `GET`-miss vs `POST`-create race (subtle poisoning):**
   - `T1`: `GET /launch` misses Redis, queries PG → gets `None`.
   - `T2`: `POST /shorten` (`custom_alias="launch"`) commits PG row and runs `DEL neg:launch` (no-op, doesn't exist yet!).
   - `T1`: Resumes and executes `SET neg:launch "1" EX 60`.
   - Result: `"launch"` returns `404` for 60s *even though `POST` did call `DEL neg:launch`!*
4. **Memory exhaustion from random 404 floods:** If attackers send millions of *unique* random codes, caching every single miss for 5 minutes fills Redis RAM and triggers evictions (worse if Redis is shared with Hi/Lo counters!).

**Why it happens:**
Negative caching is bolted on as a naive `SET neg:{code} 1 EX 60` without invalidation on write, without racing-write guards, and with overly long TTLs / no input-format pre-filter.

**How to avoid:**
1. **Pre-filter invalid formats before touching Redis or PG:** If `short_code` fails the allowed Base62/alias regex (length, charset), return `404` immediately in memory (never populate negative cache with garbage keys like `GET /../../etc/passwd` or 200-char random strings).
2. **Keep negative-cache TTL short and jittered** (e.g., 30–60s + jitter, capped via Redis LRU/memory budget on cache keys), distinct key prefix (`neg:{code}` vs `url:{code}` or sentinel value inside `url:{code}` with separate TTL).
3. **Write-through + atomic invalidation on `POST /api/v1/shorten`:** Immediately after the PostgreSQL transaction commits, execute a Lua script (or single-key sentinel overwrite!) that **both** removes `neg:{code}` and warms the positive cache `url:{code}` (with TTL capped to `expires_at`).
4. **Prevent the `T1`/`T2` race:**
   - Write negative cache entries only via a Lua guard (`if redis.call("EXISTS", KEYS[1]) == 0 then redis.call("SET", KEYS[2], "1", "EX", ARGV[1]) end` — checking `url:{code}` before setting `neg:{code}`), which closes the `T1`/`T2` race **as long as `POST /shorten` writes `url:{code}` and deletes `neg:{code}` right after PG commit**.
   - Even better (handles the tiny case where `url:{code}` was later evicted before `T1` resumed): verify negative cache TTL stays short (30s), or only negative-cache after invalidation check. Document Bloom filter (in-memory/RedisBloom) as the next-step defense against massive unique-key penetration at 1M+ scale.

**Warning signs:**
- High DB query QPS on `SELECT ... WHERE short_code = $1` returning 0 rows while Redis hit rate collapses.
- Flaky test or user report: "`GET /my-alias` → `404`, then `POST /shorten` (`custom_alias="my-alias"`) → `201`, then immediate `GET /my-alias` → `404`!"
- Redis `DBSIZE` skyrockets linearly during a 404 flood test with random keys.

**Phase to address:**
Phase 2: Shorten/Redirect API & Caching Layer (explicitly test both `404 → 201 → 302` sequence AND concurrent `GET`/`POST` race).

---

### Pitfall 4: Cache Stampede (Thundering Herd) on Hot Expired or Evicted Keys

**What goes wrong:**
A viral short link expires from Redis (or is evicted/flushed during a restart). Simultaneously, 500–5,000 requests/sec arrive across 3 API replicas, all see a cache miss, and all fire identical `SELECT` queries at PostgreSQL at once. DB CPU hits 100%, connection pools exhaust, and unrelated endpoints (`/shorten`, `/healthz`) time out in a cascading failure.

**Why it happens:**
- Pure Cache-Aside (`GET` → miss → `SELECT` → `SET`) has zero request coalescing.
- Uniform TTLs (e.g., exactly `3600s` on all seeded/warmed links) synchronize expirations so thousands of keys expire on the exact same second.
- Naive distributed lock bugs: missing `PX` TTL (deadlock on replica crash), non-UUID lock value + plain `DEL` (slow holder deletes another replica's newly acquired lock!), or unbounded spin-wait sleeping on the event loop.

**How to avoid:**
1. **Layer 1 — In-process singleflight (per replica):** Use a keyed `dict[str, asyncio.Future]` (or shared task map with `try/finally` cleanup) inside each FastAPI replica so 200 concurrent misses for the same `short_code` on Replica 1 produce exactly **1** outbound Redis-lock/PG lookup; the other 199 await the same result.
2. **Layer 2 — Distributed Redis lock (`SET lock:url:{code} <uuid> NX PX 2000`) + safe Lua unlock:**
   - Only the lock winner queries PG and populates `url:{code}`.
   - Unlock ONLY via atomic Lua comparing `<uuid>`:
     ```lua
     if redis.call("GET", KEYS[1]) == ARGV[1] then
         return redis.call("DEL", KEYS[1])
     else
         return 0
     end
     ```
   - Lock losers do bounded async backoff (`await asyncio.sleep(0.01–0.03)` with 2–3 cache re-checks) and **fail-safe fallback** to PG (or controlled `503`/shedding) if the lock holder stalled past the wait budget — never hang indefinitely or spin in a tight loop.
3. **Add TTL jitter** on every cache write (e.g., `base_ttl + random.uniform(0, base_ttl * 0.15)`), while **never exceeding** `expires_at - now` (see Pitfall 5).
4. **Warning on XFetch / stale-while-revalidate:** If using probabilistic early refresh, **never** serve a cached target past its `expires_at` timestamp (returning `302` after expiry violates `410 Gone`).

**Warning signs:**
- Sudden sawtooth spikes in PostgreSQL active connections and query latency aligned with cache TTL boundaries.
- Integration test sending 50 concurrent `GET /{hot_code}` requests after Redis `DEL` produces ~50 DB queries instead of ~1–3 (at most 1 per replica with Redis lock).
- Lock keys lingering in Redis with `TTL = -1` (missing `PX`/`EX`), or `DEL` releasing another worker's lock under simulated slow DB queries.

**Phase to address:**
Phase 2: Shorten/Redirect API & Caching Layer (include an instrumented concurrency test counting PG queries during cold-cache stampede).

---

### Pitfall 5: Expired Link `410 Gone` Race (Returning `302` or `404`, or Caching `410` Forever)

**What goes wrong:**
1. A link with `ttl_seconds=2` is cached in Redis with a fixed 1-hour cache TTL instead of `min(default_ttl, remaining_ttl)` → continues returning **`302 Found` long after expiration**.
2. Redis evicts/expires the key at `expires_at`, and the fallback PG query uses `WHERE short_code = $1 AND (expires_at IS NULL OR expires_at > NOW())` → expired links return **`404 Not Found` instead of `410 Gone`**!
3. The application caches a `410` tombstone with `EX 0` / no TTL (or without bounding/eviction), bloating Redis permanently with expired keys.
4. Sub-second boundary bug: `remaining_ttl = int((expires_at - now).total_seconds())` rounds down to `0` → calling `SET key val EX 0` in Redis raises **`ResponseError: invalid expire time in 'set' command`** (`500 Internal Server Error`)!

**Why it happens:**
Treating cache expiration as link expiration, filtering out expired rows inside the `SELECT` predicate (erasing the distinction between "never existed" and "existed, now expired"), and truncating float TTLs to integer `0`.

**How to avoid:**
1. **Fetch the row without filtering `expires_at` out** (`SELECT id, short_code, long_url, expires_at FROM links WHERE short_code = $1`). Compare `expires_at <= now_utc` in application code (or return a boolean `is_expired` via SQL `NOW()` so all replicas share one DB clock!).
2. **Cap Redis TTL strictly and guard against `<= 0`:**
   - Compute remaining seconds against UTC `expires_at`.
   - If `remaining_ms <= 0` (or `< 1000` with `EX`), **do not cache a positive redirect** — return `410 Gone` immediately (optionally cache a short-TTL `__GONE__` marker, e.g., `60s` + jitter, so repeated hits to dead links don't hit PG).
   - Use **`PX` (milliseconds)** for sub-second precision, or enforce `ttl_seconds >= 1` and guard `if remaining_s < 1: return 410` so Redis never receives `EX 0`.
3. **Store `expires_at` (ISO-8601 UTC or epoch ms) inside the cached payload.** Even on a Redis cache hit, check `now_ms >= payload.expires_at_ms` before redirecting! This eliminates clock-rounding leaks and stale-while-revalidate bugs.
4. **Use timezone-aware UTC everywhere** (`TIMESTAMPTZ` in PostgreSQL, `datetime.now(timezone.utc)` in Python) — naive datetimes cause silent offset bugs (e.g., container TZ vs host TZ).
5. **Cleanup jobs must coordinate with `410` semantics:** Document clearly whether a cleanup worker **soft-deletes** / keeps a tombstone (preserving `410`) or **hard-deletes** old expired rows after a retention grace window (transitioning ancient expired links to `404`). Do NOT delete immediately at `expires_at` if `410 Gone` is expected.

**Warning signs:**
- `ttl_seconds=1` link returns `302` at `t=2s`, or `404` instead of `410` at `t=2s`.
- Intermittent `500` error (`invalid expire time in 'set' command`) when requesting a link in its final 999ms before expiry.
- `410` response missing `Cache-Control` or being returned after a code is hypothetically reused.

**Phase to address:**
Phase 1 (`TIMESTAMPTZ` schema) & Phase 2 (cache payload format, `PX` TTL capping, `410` tombstone semantics, `NOW()` single clock).

---

### Pitfall 6: Click-Counter Data Loss, Double-Counting, Stats Dip, or Multi-Replica Flush Races

**What goes wrong:**
1. **Lost clicks (`GET` + `SET 0` / `GET` + `DEL` race):** Replica reads `clicks:abc = 10`, two redirects run `INCR` → `12`, replica runs `DEL clicks:abc` (or `SET clicks:abc 0`). Those 2 clicks vanish permanently.
2. **Data loss on DB failure:** Replica atomically pops `clicks:abc = 50` via `GETDEL`, then the PostgreSQL `UPDATE` fails (timeout, deadlock, restart). Unless restored via `INCRBY`, all 50 clicks are lost forever.
3. **Double-counting or lock contention across 3 replicas:** All 3 replicas wake up on the exact same `FLUSH_INTERVAL` (e.g., every 10s), scan `KEYS *` (blocking Redis!), fight over the same hot counter keys, and deadlock on PostgreSQL batch `UPDATE`s.
4. **Stats dip during flush:** `GET /api/v1/stats/{code}` computes `db_clicks + redis_pending_clicks`. Right after the flusher pops `redis_pending_clicks` from Redis and *before* PostgreSQL `COMMIT` completes, `stats` returns a **temporarily lower total** (non-monotonic click counts!).
5. **Redis version trap:** Using `HGETDEL` on Redis 7.x fails with `unknown command 'HGETDEL'` (`HGETDEL` was only added in **Redis 8.0**!). `GETDEL` requires **Redis 6.2+**.

**Why it happens:**
Non-atomic read-then-reset patterns, storing counters in plain keys scanned with `KEYS *`, omitting a failure restore/in-flight bucket, and launching an uncoordinated periodic loop in all 3 replicas with no jitter or flush lock.

**How to avoid:**
1. **Use atomic Redis drain compatible with your Redis version:**
   - **Recommended pattern (Redis 7.x+ and 8.x):** Maintain a Redis Hash `clicks:pending` (`short_code -> delta`) or dirty-set + per-key counters. Atomically **swap/rename** or drain via a Lua script:
     - *Simple atomic drain with `HGETALL` + `DEL` in Lua* (watch hash size — keep flush intervals short so hashes stay small and never block Redis's single thread!).
     - *Best for zero stats dip + crash-safe retry:* Lua atomically moves `clicks:pending` → `clicks:flushing:{replica_id}:{ts}` via `RENAME` (only if `EXISTS` and `flushing` doesn't exist), reads all entries, commits to PostgreSQL **sorted by `short_code` ascending** (prevents deadlocks!), and **only after PG `COMMIT` succeeds** deletes the `flushing` key!
     - On PG failure: restore deltas (or leave the `flushing` key for retry/reconciler; if restoring to `clicks:pending`, use `HINCRBY` inside a pipeline/Lua so new clicks aren't overwritten).
     - **Stats endpoint** sums `db_clicks + HGET clicks:pending code + sum(HGET clicks:flushing:* code)` (or reads a single `flushing` key tracked by an active-flush lock) so total clicks stay **strictly monotonic**!
2. **Coordinate multi-replica flushing:**
   - Acquire a Redis flush leader lock (`SET lock:click_flush <uuid> NX PX <ttl>`, safe Lua unlock) OR jitter each replica's flush timer so replicas don't stampede Redis/PG simultaneously. Note: atomic `RENAME` / Lua `HGETALL`+`DEL` already prevents double-counting even if two replicas race, while leader locking avoids redundant PG transactions and keeps a single `clicks:flushing` key.
3. **Never use `KEYS clicks:*` in production or flush loops** — it is $O(N)$ and blocks Redis's single thread for all redirect lookups. Use a Hash (`clicks:pending`) or `SCAN` (with bounded `COUNT`) / dirty Redis `SET`.
4. **Prevent PostgreSQL deadlocks and hot-row bloat on flush:**
   - Sort batch rows deterministically by `short_code` (or `link_id`) **ascending** before executing a single batched `UPDATE ... FROM UNNEST($1::text[], $2::bigint[])` (or `INSERT ... ON CONFLICT (link_id) DO UPDATE SET total_clicks = link_stats.total_clicks + EXCLUDED.total_clicks`).
   - Consider separating `click_count` into a dedicated `link_stats` table (or keeping `links.click_count` unindexed!) with `fillfactor = 80`–`85` so PostgreSQL can perform **HOT (Heap-Only Tuple)** updates without churning indexes on `links`.
   - Use idempotent flush batches or retry-safe accounting if Redis/PG splits during crash (document at-least-once vs at-most-once trade-off and Kafka/ClickHouse async pipeline as Next Steps).
5. **Pin Redis image tag** explicitly (e.g., `redis:7.4-alpine` or `redis:8-alpine`) — never `redis:latest` where commands like `HGETDEL` may or may not exist across machines.

**Warning signs:**
- Under concurrent load (`ab`/`wrk`/`locust` + periodic flush), `GET /api/v1/stats/{code}` returns fewer total clicks than total `302` responses recorded.
- Occasional dip where `stats` drops by 50 clicks right around flush interval, then jumps back up 100ms later.
- PostgreSQL logs `deadlock detected` or high `dead_tup` counts on `links`.
- Redis slowlog shows `KEYS` blocking latency spikes.

**Phase to address:**
Phase 3: Click Telemetry, Periodic Flush, Stats & Graceful Shutdown (test with concurrent clicks + simultaneous multi-replica flushes + simulated PG failure/restore).

---

### Pitfall 7: HTTP `301` Permanent Redirect Caching Breaks Click Telemetry and `curl` Demos

**What goes wrong:**
1. If `301 Moved Permanently` (or `308`) is used as default, browsers and corporate/CDN proxies **cache it aggressively by default** (per RFC 9110). Repeat clicks by the same user **never hit FastAPI**, silently underreporting click counts to near zero for returning visitors.
2. Adding `Cache-Control: no-store` to a `301` is notoriously unreliable — several browsers ignore or override freshness limits for permanent redirects.
3. Users testing `?redirect=301` in a browser accidentally permanently cache that short URL's destination; if the link is later expired (`410`) or redirected elsewhere, their browser still jumps straight to the old target until they manually clear browser cache / DevTools "Disable cache".
4. `curl` confusion in verification scripts: `curl -L` follows the redirect silently and prints `200 OK` from the destination (or fails trying to reach an external host in offline CI!), obscuring the `301`/`302` status, `Location`, `X-Cache`, and `X-Replica-ID` headers.
5. `301`/`302` can rewrite non-`GET` methods (though redirects here are `GET /{short_code}`).

**Why it happens:**
Treating `301` as "faster/SEO-friendly default" without realizing it trades away server visibility, or omitting `Cache-Control: private, no-store` on `302` responses (allowing intermediary proxies/browsers with heuristic freshness to cache `302` anyway).

**How to avoid:**
1. **Default to `302 Found`** (`DEFAULT_REDIRECT_STATUS=302`) and send **`Cache-Control: private, no-store`** (or `no-store, no-cache, must-revalidate`) on `302` responses so every click hits the server for accurate telemetry.
2. **Make `?redirect=301|302` semantics explicit and validated:**
   - Strictly allowlist `301` or `302` (reject `?redirect=200` or `?redirect=999` with `422`).
   - On `301`, document clearly in API docs and README that browsers cache `301` even across server restarts/expiration; emit an explicit header (e.g., `Cache-Control: public, max-age=86400` or documented policy) so the contrast with `302` (`private, no-store`) is crystal clear rather than accidental.
   - Note: `?redirect=301` is for demo/explicit caller choice — avoid putting `Vary` bloat unless required; document why `302` + `no-store` is production default when analytics matter.
3. **In `curl` verification scripts, use `-i` (or `-sS -D - -o /dev/null`) without `-L`** to assert exact `301`/`302` status, `Location`, `Cache-Control`, `X-Cache`, and `X-Replica-ID` headers without making outbound internet calls.

**Warning signs:**
- Clicking a short link 5 times in a browser with `?redirect=301` only increments click stats by `1`.
- Browser still redirects after link expiry (`410`) or Redis wipe.
- Verification script fails in offline environments or prints `HTTP/2 200` instead of `302`.

**Phase to address:**
Phase 2 (`302`/`301` response headers & `?redirect=` validation) & Phase 5 (`curl` verification script & browser-caching documentation).

---

### Pitfall 8: Nginx Stale Upstream DNS Caching, OSS Health Checks, and `X-Forwarded-For` Spoofing

**What goes wrong:**
1. **Stale IPs / startup crash in Docker Compose:** In Nginx Open Source `< 1.27.3` (or without `resolve`), `upstream api { server api:8000; }` resolves `api` **exactly once at Nginx startup**. If you restart/recreate 1 of the 3 replicas (getting a new Docker bridge IP), Nginx sends 33% of traffic to a dead IP (`502 Bad Gateway` / timeouts). If Nginx boots before `api` registers DNS, Nginx crashes immediately with `host not found in upstream`.
2. **Only hitting 1 replica:** If `docker-compose.yml` uses `proxy_pass` with a cached single DNS A-record, or Nginx `keepalive` / HTTP/1.1 connection reuse interacts with a single resolved IP, `X-Replica-ID` stays stuck on one replica instead of round-robining across all 3.
3. **Nginx OSS `health_check` directive crash:** Copying Nginx Plus configs containing `health_check;` inside `location` fails on startup in Nginx Open Source (`unknown directive "health_check"`).
4. **`X-Forwarded-For` spoofing bypasses rate limiting:** Reading `X-Forwarded-For` first entry (`split(",")[0]`) in FastAPI — or configuring `set_real_ip_from 0.0.0.0/0` in Nginx — lets any attacker pass `X-Forwarded-For: 1.2.3.4`, rotating headers on every request to completely bypass per-IP rate limits on `POST /api/v1/shorten`.
5. **Rate-limiting all users as one IP:** Without `X-Forwarded-For`/`X-Real-IP` forwarding (or if FastAPI reads `request.client.host` directly), every request appears to come from **Nginx's container IP**, so 1 noisy client trips the rate limit for *everyone*!

**Why it happens:**
Nginx defaults prioritize static bare-metal upstreams, commercial Plus docs rank highly in search results, and `X-Forwarded-For` is trusted unconditionally without defining proxy trust boundaries.

**How to avoid:**
1. **Pin Nginx `1.27.3+` (e.g., `nginx:1.27-alpine`) and use dynamic Docker DNS resolution (`127.0.0.11`) natively:**
   ```nginx
   resolver 127.0.0.11 valid=5s ipv6=off;

   upstream api_pool {
       zone api_pool 64k;
       server api:8000 resolve max_fails=2 fail_timeout=10s;
       keepalive 32;
   }
   ```
   *(If using Nginx `< 1.27.3`, you must use `set $upstream http://api:8000; proxy_pass $upstream;` — which forfeits upstream `keepalive` and passive `max_fails` pool tuning!)*
   - Note: `valid=5s` + Docker's round-robin DNS ensures scaled replicas (e.g., `deploy.replicas: 3`) are discovered and re-resolved rapidly. Verify `proxy_http_version 1.1; proxy_set_header Connection "";` if using `keepalive`.
2. **Use Nginx Open Source passive health checks + instant retry:**
   - Configure `max_fails=2 fail_timeout=10s` on the `upstream` server line and `proxy_next_upstream error timeout http_502 http_503 http_504;` (note: only retry idempotent methods like `GET`/`HEAD` automatically; add `non_idempotent` **only** if intended — do NOT retry `POST /api/v1/shorten` silently on `503`/`timeout` or you create duplicate short links!).
   - Keep `proxy_next_upstream_tries` bounded.
   - Pair with container-level Docker `healthcheck` on `api` (and `depends_on: condition: service_healthy` on `nginx`).
3. **Prevent `X-Forwarded-For` spoofing cleanly:**
   - In **Nginx** (when Nginx is the edge proxy exposed on host port): overwrite `X-Real-IP $remote_addr;` and for downstream rate limiting **prefer `$remote_addr` (via `X-Real-IP`)** — or if behind a real upstream LB/CDN, list *only* trusted CIDR ranges in `set_real_ip_from` (never `0.0.0.0/0`!), set `real_ip_header X-Forwarded-For; real_ip_recursive on;`, and rate-limit in Nginx with `$binary_remote_addr`.
   - In **FastAPI**: read `X-Real-IP` (or rightmost untrusted entry of `X-Forwarded-For`) **only** when `request.client.host` is inside a configured `TRUSTED_PROXIES` CIDR list (e.g., Docker subnet / Nginx IP). Never blindly trust `X-Forwarded-For.split(",")[0]`!
   - Also beware `nginx` `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` preserves a client's spoofed prefix at index `[0]` — that's why reading index `[0]` in FastAPI is broken! If Nginx IS the outermost edge proxy, overwrite with `proxy_set_header X-Forwarded-For $remote_addr;` (or document explicitly for multi-hop LB setups to walk from the right).
4. **Add `proxy_set_header` preservation for `Host` and `X-Forwarded-Proto`** and emit `X-Replica-ID` from each API container (`HOSTNAME` / container ID) so Nginx load balancing is directly observable in response headers.
5. **Avoid `container_name:` on scaled services** in `docker-compose.yml` — setting `container_name` alongside `deploy.replicas: 3` fails Compose validation/startup! And don't bind host port `8000:8000` on `api` when running 3 replicas (port conflict!).

**Warning signs:**
- `docker compose restart api` (or recreating 1 replica) triggers intermittent `502` responses from Nginx.
- `nginx -t` fails with `unknown directive "health_check"`.
- Sending `curl -H "X-Forwarded-For: $RANDOM"` bypasses `429 Too Many Requests` on `POST /api/v1/shorten`.
- 20 sequential `curl -sI` calls return the exact same `X-Replica-ID` every time.

**Phase to address:**
Phase 4: Nginx Multi-Replica Load Balancing, Rate Limiting & Docker Compose (test with 3-replica distribution check, spoofed `X-Forwarded-For` header test returning `429`, and killing 1 replica under requests).

---

### Pitfall 9: URL Validation, Open Redirect, CRLF, IP-Obfuscation, and SSRF Bypasses

**What goes wrong:**
Attackers bypass naive URL checks (`url.startswith("http")` or regex + string-checking `"127.0.0.1"`) using:
- **Dangerous schemes:** `javascript:alert(1)`, `data:text/html,...`, `file:///etc/passwd`, `vbscript:`, uppercase/mixed-case `JaVaScRiPt:`, leading whitespace/tabs/newlines (`\thttp://...` or `java\nscript:`).
- **Protocol-relative / backslash / parser differentials:** `//evil.com`, `http://trusted.com\@evil.com`, `http://127.0.0.1@example.com` (userinfo `@` confusion between `urllib.parse`, Pydantic, and browsers).
- **CRLF / control-character injection:** `\r`, `\n`, `\x00` in URL strings aimed at HTTP header splitting via the `Location` response header.
- **Alternative IP encodings & IPv6 bypasses:**
  - IPv6 loopback `[::1]`, unspecified `[::]`, unique local `[fc00::1]` / `[fd00::1]`, link-local `[fe80::1]`.
  - IPv4-mapped IPv6 `[::ffff:127.0.0.1]` and hex form `[0:0:0:0:0:ffff:7f00:1]`.
  - Decimal integer (`http://2130706433/`), hex (`http://0x7f000001/`), octal (`http://0177.0.0.1/`), shorthand (`http://127.1/`), trailing dot (`http://127.0.0.1./`, `http://localhost./`).
  - `0.0.0.0` (routes to loopback on Linux!) and cloud metadata `169.254.169.254` (link-local).
  - **CGNAT `100.64.0.0/10`:** In Python's `ipaddress`, **both `is_private` AND `is_global` return `False`** for `100.64.0.0/10`! Code checking only `if ip.is_private: reject()` **accidentally allows `100.64.0.0/10`** (commonly used in Tailscale/AWS/Kubernetes/internal meshes)!
- **Python `ipaddress` version bug (CVE-2024-4032):** Python `< 3.12.4` misclassified `192.0.0.0/24` and several IANA special-purpose ranges.
- **Pydantic v2 `HttpUrl` surprises:**
  - `HttpUrl` returns a `pydantic_core.Url` object, **not** `str` (breaks SQL drivers/JSON logs expecting `str` unless cast with `str(url)`).
  - Automatically appends trailing `/` to bare origins (`https://example.com` → `https://example.com/`) unless `url_preserve_empty_path=True` (Pydantic v2.12+).
  - Default `max_length=2083` silently rejects legitimate long OAuth/tracking URLs unless customized via `UrlConstraints`.
  - Strict domain rules can reject legitimate internal test hostnames with underscores (e.g., `http://test_server:8000`) unless handled carefully.
- **DNS rebinding limit (for SSRF):** Even if you resolve DNS at ingestion time (`POST /shorten`), a domain can resolve to a public IP during validation and rebind to `127.0.0.1`/`169.254.169.254` milliseconds later (mitigated here because this service **redirects the client browser** rather than fetching URLs server-side — still document clearly in Failure Modes & Next Steps if link-preview/metadata fetching is ever added!).

**Why it happens:**
Relying on regex blocklists, checking `is_private` instead of `not is_global`, forgetting that browsers normalize backslashes/whitespace/non-dotted IPv4 literals, and failing to distinguish validation-time vs fetch-time SSRF.

**How to avoid:**
1. **Use Python 3.12.4+** (fixes CVE-2024-4032) and validate via explicit layered checks in a dedicated validator module (unit-tested with a comprehensive adversarial corpus!):
   - Reject any raw input containing ASCII control characters (`ord(c) < 0x20` or `ord(c) == 0x7f`, covering `\r`, `\n`, `\t`, `\x00`) or exceeding `MAX_URL_LENGTH` (e.g., `4096` or explicit documented `2048`/`2083`).
   - Parse with `urllib.parse.urlsplit` (after stripping outer spaces? Better: **reject** leading/trailing whitespace rather than silently mutating). Reject backslashes (`\`) in the authority/scheme area (`netloc` or before first `/`).
   - Strict scheme allowlist: `parsed.scheme.lower() in {"http", "https"}` (exact, after lowercase). Reject empty `hostname` or protocol-relative `//...`.
   - Strip trailing dot from hostname before checks (`host = parsed.hostname.rstrip(".").lower()`). Reject `localhost`, `*.localhost`, and embedded credentials (`@` userinfo) if not needed (or explicitly validate `hostname`, not raw `netloc`).
   - Normalize and block obfuscated literal IPs:
     - First try `ipaddress.ip_address(host)` (handles standard IPv4, IPv6, and IPv4-mapped IPv6 `::ffff:127.0.0.1` — note `ip.ipv4_mapped` unwrap!).
     - **Also detect legacy `inet_aton`-style IPv4 literals** (single integer `2130706433`, hex `0x7f000001`, octal `0177.0.0.1`, 2- or 3-part shorthand `127.1`) using strict parsing or `socket.inet_aton(host)` (wrapped in safe logic — reject if `host` consists only of digits/`0x` hex/octal segments separated by dots and `inet_aton` accepts it!).
     - **Check `if not ip.is_global:` (NOT just `if ip.is_private:`)** plus explicit `ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved` — and unwrap `ip.ipv4_mapped` first for IPv6-mapped IPv4 addresses. That blocks RFC1918, `127.0.0.0/8`, `0.0.0.0/8`, `169.254.0.0/16`, `100.64.0.0/10` (CGNAT!), `::1`, `fc00::/7`, `fe80::/10`, and `::ffff:127.0.0.1`.
   - Reject unvalidated open-redirect tricks: ensure stored `long_url` is strictly the reconstructed/validated absolute URL and also validate `RedirectResponse` target rejects `\r`/`\n` (defense in depth).
   - Guard the env toggle (`ALLOW_PRIVATE_URLS=false` default) strictly for tests — never let the toggle disable scheme checks (`javascript:`/`file:`/`data:`) or CRLF checks!
2. **Validate plain `str` with custom validator (or `AnyHttpUrl` carefully)** rather than relying solely on default `HttpUrl` if you want exact control over trailing slashes, length limit, and internal test hostnames (always cast to `str` before persistence).
3. **Note on redirect-only SSRF vs fetch SSRF:** Our shortener does NOT fetch `long_url` server-side, limiting direct SSRF blast radius — document DNS rebinding, phishing/malware reputation checks, and egress-sandboxed fetchers in Failure Modes & Next Steps. Note also that redirecting browsers to `http://127.0.0.1` / `http://169.254.169.254` can still trigger client-side/intranet CSRF or abuse, which is why default blocking matters.

**Warning signs:**
- `POST /api/v1/shorten` accepts any of: `http://[::ffff:127.0.0.1]/`, `http://2130706433/`, `http://0177.0.0.1/`, `http://127.1/`, `http://100.64.0.1/`, `http://0.0.0.0/`, `http://localhost./`, `https://example.com\r\nSet-Cookie:a=b`, or `JAVASCRIPT:alert(1)`.
- `https://example.com` silently stores `https://example.com/` breaking equality assertions in tests.
- Tests setting `ALLOW_PRIVATE_URLS=true` accidentally bypass `javascript:` rejection too.

**Phase to address:**
Phase 1: URL Validation & SSRF Blocking (unit test every single bypass vector listed above!).

---

### Pitfall 10: FastAPI Async Event-Loop Blocking, Shutdown Drain Order, and Connection Pool Exhaustion

**What goes wrong:**
1. **Sync calls blocking the event loop:** Calling `redis.Redis` (sync), `psycopg2`, `time.sleep()`, or synchronous `socket.getaddrinfo()` inside `async def` endpoints freezes **every concurrent request** on that Uvicorn worker until the call returns — turning 1ms redirects into multi-second stalls.
2. **Broken graceful shutdown loses final click batch:**
   - Using Dockerfile **shell form** (`CMD uvicorn ...`) makes `/bin/sh` PID 1; `/bin/sh` swallows `SIGTERM`, so FastAPI's `lifespan` shutdown **never runs** and Docker sends `SIGKILL` after 10s!
   - Docker Compose default `stop_grace_period` is **10s**; if Uvicorn `--timeout-graceful-shutdown` is longer (e.g., 30s) or unconfigured, Docker kills the container mid-drain.
   - Wrong teardown order in `lifespan`: closing PostgreSQL or Redis pools **before** cancelling/awaiting the background click-flush task and running the final flush causes `RuntimeError: TCPTransport closed` / `ConnectionError`, dropping pending clicks on every deploy/restart.
   - Calling deprecated `redis.close()` instead of **`await redis.aclose()`** (`redis-py 5.0+`).
3. **PostgreSQL `max_connections` exhaustion across replicas × workers:**
   - Postgres default `max_connections = 100` (with ~3 reserved for superuser).
   - With `3 replicas × 2 Uvicorn workers × (pool_size=15 + max_overflow=10) = 150 connections` → `FATAL: sorry, too many clients already` / `QueuePool limit reached` under bursts!
4. **In-container Python event-loop/GC + `asyncio.create_task` garbage-collection bug:** Creating a background flush task via `asyncio.create_task(flush_loop())` without storing a strong reference allows Python to occasionally GC the task or lose unhandled exceptions silently!

**Why it happens:**
FastAPI mixes `def` and `async def` seamlessly (making accidental sync I/O invisible during low-concurrency dev tests), container PID 1 signal behavior is easy to overlook, and pool limits are tuned per-replica instead of across the whole Compose/cluster fleet.

**How to avoid:**
1. **Use async-native clients end-to-end:** `redis.asyncio` (`await r.aclose()` on shutdown) and `asyncpg` / `sqlalchemy.ext.asyncio` (or `psycopg` v3 `AsyncConnectionPool`). Never import sync `redis` or `psycopg2` in request/background paths. Always keep strict timeouts (`socket_timeout`, `socket_connect_timeout`, SQL `command_timeout`).
2. **Keep Dockerfile exec-form + aligned shutdown timeouts:**
   - Dockerfile: `CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "15"]` (JSON array exec form so Uvicorn is PID 1 and handles `SIGTERM` directly).
   - Docker Compose: `stop_grace_period: 25s` (**strictly greater** than Uvicorn's `--timeout-graceful-shutdown` plus final flush time!).
   - In `docker-compose.yml`, if overriding `command:`, also use YAML list exec form `["uvicorn", ...]` rather than shell string.
3. **Enforce strict FastAPI `lifespan` startup/shutdown sequence:**
   - *Startup:* Create PG pool → Create Redis pool → Verify connectivity / seed allocator → Register Lua scripts → Store strong ref to `flush_task = asyncio.create_task(...)` and `stop_event = asyncio.Event()`.
   - *Shutdown (exact reverse dependency order):*
     1. Signal `stop_event.set()` (avoid abrupt mid-SQL `cancel()` where possible).
     2. Wait for `flush_task` to exit cleanly (with a bounded `asyncio.wait_for(..., timeout=5.0)`).
     3. Run one **final click flush** while **both Redis and PostgreSQL pools are still open** (wrapped in exception logging so teardown continues even if DB is already down).
     4. Close Redis pool (`await app.state.redis.aclose()`).
     5. Close PostgreSQL pool (`await app.state.pg_pool.close()` / `await engine.dispose()`).
4. **Budget connection pools across the entire fleet:**
   - Formula: `replicas × workers_per_replica × (pool_size + max_overflow) + admin_headroom (10–15) <= postgres max_connections`.
   - Example for local 3 replicas × 1 worker (single async event loop per container — preferred over multi-worker per container in Docker Compose!) with PG default `max_connections=100`: set `pool_size=10, max_overflow=5` (`3 × 1 × 15 = 45 < 85` usable!).
   - Also cap Redis `max_connections` per pool (`max_connections=50`).
5. **Log unhandled exceptions in background tasks** via `try/except Exception` inside the loop (never let one transient Redis timeout permanently kill the click-flush task!).

**Warning signs:**
- `docker compose stop api` takes exactly 10 seconds every time (Docker forced `SIGKILL` because `SIGTERM` was ignored!) and prints no shutdown log lines.
- Clicks recorded right before `docker compose restart api` disappear from `/api/v1/stats/{code}`.
- `FATAL: sorry, too many clients already` under load testing across 3 replicas.
- `DeprecationWarning: Call to deprecated close. (Use aclose() instead)`.
- Flush task silently stops running after the first transient DB/Redis blip.

**Phase to address:**
Phase 3 (`lifespan` drain order, strong task ref, `aclose()`, exception resilience, pool budget) & Phase 4 (Dockerfile exec-form, `stop_grace_period`, replica pool sizing).

---

## Technical Debt Patterns

Shortcuts that seem reasonable but create long-term problems.

| Shortcut | Immediate Benefit | Long-term Cost | When Acceptable |
|----------|-------------------|----------------|-----------------|
| Storing Hi/Lo counter, cache, and pending click deltas in one Redis instance with `allkeys-lru` | Simpler `docker-compose.yml` (1 Redis container) | Under memory pressure, Redis can silently evict ID counters or unflushed clicks, causing collisions/data loss | Acceptable locally **only** if set to `noeviction` + AOF + PG high-water-mark recovery, and explicitly documented as split-instance in production |
| Updating `links.click_count` synchronously inside `GET /{short_code}` | Zero background flusher code | Turns a 100:1 read-heavy endpoint into row-lock-contended DB writes; destroys sub-10ms p99 latency | Never for this project |
| Using `KEYS *` inside the click flusher or stats endpoint | 2 lines of code | $O(N)$ blocking command stalls all redirect lookups on Redis's single thread | Never — use a Redis Hash (`clicks:pending`) or `SCAN` |
| Catching `UniqueViolationError` generically as `409 Conflict` for both auto-generated and custom alias inserts | Fewer branches | Occasional auto-generated Base62 collision with an existing custom alias returns spurious `409` to a user who didn't even pick an alias | Never — distinguish auto-generated (retry loop) vs custom alias (`409`) |
| Trusting `X-Forwarded-For.split(",")[0]` directly in FastAPI | Works behind simple proxies | Trivial rate-limit bypass via client-spoofed header | Never |
| Leaving `ALEMBIC` / SQL schema migrations out and relying on `CREATE TABLE IF NOT EXISTS` in app startup | Faster first boot | Race condition when 3 replicas boot simultaneously (`pg_type_typname_nsp_index` duplicate errors on concurrent DDL!); no schema evolution path | Never across 3 replicas — run migrations once in a dedicated init/migrate step or serialized advisory lock |
| Using `INTEGER` (32-bit, max ~2.1B) instead of `BIGINT` (64-bit) for `id` / `click_count` | Saves 4 bytes/row | Exhaustion at high scale / viral links | Never — use `BIGINT` from day 1 |
| Pinning Docker images to `:latest` (`redis:latest`, `nginx:latest`, `postgres:latest`) | Quick YAML | Silent command/behavior breakage across runs (`HGETDEL`, Nginx `resolve`, Postgres major-version volume mismatch) | Never |

## Integration Gotchas

Common mistakes when connecting to external services.

| Integration | Common Mistake | Correct Approach |
|-------------|----------------|------------------|
| **PostgreSQL + Docker Compose healthcheck** | Using `pg_isready -U user` without `-h 127.0.0.1` or `-d` | During first boot, official Postgres runs a **temporary Unix-socket-only server** to execute `/docker-entrypoint-initdb.d/`. `pg_isready` without `-h 127.0.0.1` returns a **false-positive healthy** prematurely; omitting `-d` logs `FATAL: database "<user>" does not exist`. Use `pg_isready -h 127.0.0.1 -U $$POSTGRES_USER -d $$POSTGRES_DB`. |
| **Docker Compose `depends_on`** | Short list form `depends_on: [postgres, redis]` | Only waits for container start, not readiness — FastAPI crashes on boot. Use `depends_on: postgres: { condition: service_healthy }`. |
| **`python:3.12-slim` healthcheck** | Using `curl -f http://localhost:8000/healthz` or `wget` | `python:slim` ships neither `curl` nor `wget`. Either use Python stdlib (`["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"]`) or install `curl --no-install-recommends`. |
| **Nginx + Docker Compose DNS** | Static `upstream { server api:8000; }` without `resolve` (or Nginx `< 1.27.3`) | Nginx caches DNS once at startup → stale IPs / `502` after replica restart. Pin `nginx:1.27-alpine` (1.27.3+), add `resolver 127.0.0.11 valid=5s ipv6=off;`, `zone api_pool 64k;`, and `server api:8000 resolve;` (or variable `proxy_pass` on older Nginx). |
| **Nginx OSS health checks** | Using `health_check;` directive in `location` | `health_check` is **Nginx Plus only** and crashes Nginx OSS. Use passive `max_fails` + `fail_timeout` + `proxy_next_upstream` + Docker container healthcheck. |
| **`redis-py` 5+ async** | Calling `await client.close()` | Deprecated in `redis-py 5.0+` — use `await client.aclose()` / `await pool.aclose()`. |
| **`redis-py` Lua scripts in pipelines** | Calling `register_script` inside `async with client.pipeline()` | `redis-py` auto-recovers `NOSCRIPT` (after Redis restart / `SCRIPT FLUSH`) on standalone calls, **NOT** reliably inside pipelines. Invoke registered scripts directly (or catch `NoScriptError` and reload). |
| **Redis `HGETDEL` command** | Assuming `HGETDEL` exists on Redis 7.x | `HGETDEL` was added in **Redis 8.0**; `GETDEL` in **Redis 6.2**. Pin Redis version and use Lua (`HGETALL`+`DEL` or `RENAME`) for Redis 7.x bulk atomic flush. |
| **Redis non-atomic rate limit** | `INCR key` followed by separate `if current == 1: EXPIRE key 60` | Crash/timeout between `INCR` and `EXPIRE` leaks keys with `TTL = -1` forever (permanent lockout + memory leak!). Execute atomically in a Lua script (`register_script`). |
| **Pydantic v2 `HttpUrl`** | Treating `payload.long_url` as a plain `str` or ignoring normalization | `HttpUrl` is a `pydantic_core.Url`, appends trailing `/` by default (unless `url_preserve_empty_path=True` in v2.12+), and caps length at `2083`. Cast with `str(...)` or use custom `str` validator with explicit bounds. |
| **FastAPI `redirect_slashes` + catch-all** | Default `redirect_slashes=True` + `GET /{short_code}` registered before `/healthz` | Trailing-slash requests trigger unexpected `307` redirects; wrong route order swallows `/healthz` or `/api/...`. Register static routes first and set `redirect_slashes=False`. |
| **3-replica simultaneous DB migrations** | Running `alembic upgrade head` inside every API container entrypoint | Race condition between 3 replicas running DDL concurrently. Run a single one-shot `migrate` service (`condition: service_completed_successfully`) or wrap migration in `pg_advisory_lock`. |

## Performance Traps

Patterns that work at small scale but fail as usage grows.

| Trap | Symptoms | Prevention | When It Breaks |
|------|----------|------------|----------------|
| **Fixed-window rate limit (`INCR` + `EXPIRE`)** | Clients burst **2× the limit** straddling minute boundary (`t=59s` + `t=60s`) | Use sliding-window log/counter or token bucket in Lua; document fixed-window burst caveat explicitly if kept simple | Immediately under bursty clients / scripts |
| **Synchronous DB write on `GET /{short_code}`** | High p95/p99 redirect latency, row-lock waits on viral link | Redis atomic `HINCRBY`/`INCR` + batched periodic flush | ~500–1,000 RPS on a single viral link |
| **PostgreSQL `links` table missing `fillfactor` / updating indexed columns** | Rapid table & index bloat, rising `dead_tup`, slow scans | Store click counts in unindexed column or separate `link_stats` table with `fillfactor=80–85` + tuned autovacuum | ~10K+ updates/min on active links |
| **Unbounded Lua `HGETALL` on huge `clicks:pending` hash** | Redis latency spikes during flush (single-threaded block) | Short flush interval (e.g., 5–10s), `RENAME` + `HSCAN` chunks if > 10K dirty keys, or move to Redis Streams / Kafka | ~50K+ distinct clicked links per flush window |
| **Missing partial index for expiration cleanup / lookups** | Cleanup queries full-scan millions of permanent links | B-tree/UNIQUE index on `short_code`; partial index `WHERE expires_at IS NOT NULL` on `expires_at` | ~1M+ rows (majority non-expiring) |
| **Logging full payload or unbuffered sync stdout spam at hot path** | High CPU & disk/Docker log driver backpressure on redirects | Structured JSON logs with correlation ID, compact fields, no synchronous file I/O; consider sampling/info level tuning under benchmarks | ~5K+ RPS per replica |
| **Multi-worker Uvicorn inside each replica without pool math** | `max_connections` exhausted unexpectedly | Prefer 1 Uvicorn process per scaled container in Compose (`replicas: 3`), size pool strictly by `replicas × workers × (pool_size + max_overflow)` | Immediately at first concurrent load test if unbudgeted |

## Security Mistakes

Domain-specific security issues beyond general web security.

| Mistake | Risk | Prevention |
|---------|------|------------|
| **Checking `not ip.is_private` instead of `ip.is_global`** | Allows CGNAT `100.64.0.0/10` (both `is_private` and `is_global` are `False` in Python!) and misses special-purpose ranges | Unwrap `ipv4_mapped`, require `ip.is_global`, AND block `is_loopback`, `is_link_local`, `is_multicast`, `is_unspecified`, `is_reserved` on Python 3.12.4+ (CVE-2024-4032 fix) |
| **Not checking `inet_aton` alternative IP forms** | `http://2130706433/`, `http://0x7f000001/`, `http://0177.0.0.1/`, `http://127.1/` bypass `ipaddress.ip_address()` (which rejects them as invalid IPs and treats them as hostnames!) | Detect legacy decimal/hex/octal/shorthand IPv4 literals via strict check / `socket.inet_aton` fallback and evaluate the resulting IPv4 address against `is_global` |
| **Allowing `ALLOW_PRIVATE_URLS=true` to disable scheme/CRLF validation** | XSS (`javascript:`), local file disclosure (`file:`), or header splitting leaks into test/staging builds | Env toggle must relax **only** the private/loopback/link-local IP block — never schemes (`http`/`https`), control chars/CRLF, or hostname syntax |
| **Unvalidated backslashes & `@` userinfo in URLs** | Open redirect / parser-differential confusion (`http://trusted.com\@evil.com`, `//evil.com`) | Reject `\`, control chars (`\r`, `\n`, `\x00`, `\t`), protocol-relative URLs, and optionally `@` userinfo in authority |
| **Trusting client-supplied `X-Forwarded-For` blindly** | Full rate-limit bypass on `POST /api/v1/shorten` (spam link exhaustion of ID space & storage) | Nginx sets `X-Real-IP $remote_addr` (or overwrites XFF at edge) + FastAPI trusts proxy headers **only** from configured `TRUSTED_PROXIES` CIDRs |
| **Rate-limiter outage behavior left undefined** | Either crashes `/shorten` with `500` when Redis blips, OR silently disables limiting forever without alerts | Decide explicitly: **fail-open** (availability, log warning + metric) or **fail-closed** (`503`, strict abuse protection) — document choice clearly (fail-open with structured warning log and in-memory fallback cap is standard for reference APIs) |
| **Predictable sequential Base62 IDs exposed publicly** | Trivially enumerable short links (scraping private-by-obscurity links, leaking exact creation volume) | Acknowledge explicitly in docs/Failure Modes! Mitigations in Next Steps: Feistel/Skip32 permutation, Sqids/Hashids-style obfuscation, or random-padded Base62 (note: Hi/Lo sequential IDs remain great for learning/reference clarity when unauthenticated public links are assumed) |
| **Disabling `short_code` regex validation before Redis lookup** | Redis key injection / huge memory allocation via `GET /<10KB payload>` | Validate `short_code` charset/length (`^[A-Za-z0-9_-]{1,32}$`) before building Redis keys or querying PG |
| **Missing DB/Redis credentials protection or exposing Postgres/Redis ports on `0.0.0.0`** | Unauthorized local/LAN flush of Redis counters or DB access | In Compose, keep Postgres/Redis on internal bridge network (bind `127.0.0.1:5432:5432` only if host debugging needed); never use `allow_all` without note |

## UX Pitfalls

Common user experience mistakes in this domain.

| Pitfall | User Impact | Better Approach |
|---------|-------------|-----------------|
| **Confusing `404` vs `410` vs `422`** | API callers cannot tell malformed URLs, unknown codes, and expired links apart | `422`/`400` for invalid `long_url`/reserved alias/`redirect` param, `409` for taken `custom_alias`, `404` for unknown code, `410` for expired link, `429` for rate limit (with `Retry-After` header!) |
| **Omitting `Retry-After` on `429` and `Location` on `301`/`302`** | Clients/scripts retry blindly in tight loops or misparse error responses | Always emit standard `Retry-After` (seconds) and rate-limit headers (`X-RateLimit-Remaining` / `X-RateLimit-Reset`) on `429` |
| **Silent mutation of `long_url` (adding `/` or stripping query order)** | Caller asserts `response.long_url == input_url` and sees mismatch | Preserve original valid URL string verbatim (avoid Pydantic v2 trailing-slash mutation) |
| **Returning inconsistent `stats` (`clicks` drops during flush)** | Looks like a broken/corrupt counter during live demos | Include `db_clicks`, `pending_clicks` (including `flushing`), and `total_clicks` (`db + pending`) so totals are monotonic and flush behavior is transparently observable |
| **`/healthz` conflating liveness and readiness** | A brief Redis hiccup triggers container restart loops across all 3 replicas | Expose clear checks (or `/healthz` returning `200` when API + critical deps ready vs `503` when DB/Redis unreachable, with Nginx passive failover & Docker `retries` tuned so transient blips don't restart-loop everything) |
| **Opaque replica identity & cache status during demos** | Hard to prove Nginx load-balancing and Cache-Aside hits/misses | Always return `X-Replica-ID`, `X-Cache: HIT|MISS|NEG_HIT`, and `X-Request-ID` headers on responses |

## "Looks Done But Isn't" Checklist

Things that appear complete but are missing critical pieces.

- [ ] **Hi/Lo ID allocator:** Works on happy path — verify what happens when `redis-cli DEL id:counter` runs while rows already exist in PostgreSQL (must recover past `MAX(id)` with zero `409`/`500` collisions).
- [ ] **Custom alias safety:** Works for `"my-link"` — verify `"abc"` (pure Base62), `"healthz"`, `"DOCS"`, `"api"`, `"openapi.json"`, and concurrent duplicate `custom_alias` requests (`1 × 201`, `N-1 × 409`).
- [ ] **Negative cache invalidation:** Works when code stays missing — verify **both** sequential `GET /x (404) → POST /shorten alias=x (201) → GET /x (302)` **and** concurrent `GET`/`POST` race never serve stale `404`.
- [ ] **Cache stampede protection:** Single-request cache miss works — verify 50 concurrent `GET /{hot_code}` requests after Redis `DEL` trigger ~1 DB lookup (not 50), and verify lock uses UUID + Lua release + `PX` TTL.
- [ ] **Expired link `410`:** Works when cold — verify a `ttl_seconds=2` link returns `302` at `t=0s`, does **not** crash at `t=1.9s` (`EX 0` bug!), and returns **`410 Gone`** (not `302` and not `404`) at `t=3s` both with warm Redis and after `FLUSHDB`.
- [ ] **Atomic click flush:** Works with 1 sequential click — verify 500 concurrent redirects + mid-burst flush + simulated PG error (deltas restored, zero lost clicks, zero double-counting, no stats dip, no deadlocks across 3 replicas).
- [ ] **Graceful shutdown:** Works when idle — verify `docker compose stop api` executes `lifespan` shutdown **within <10s**, logs final flush completion, uses `aclose()`, and preserves clicks recorded 100ms before `SIGTERM`.
- [ ] **`301` vs `302` headers:** Status code changes — verify `302` includes `Cache-Control: private, no-store`, invalid `?redirect=307` or `999` returns `422`, and `curl` script uses `-i` (without `-L`).
- [ ] **Nginx dynamic DNS & spoofing:** Loads initial page — verify recreating 1 replica doesn't cause persistent `502`s, 20 requests hit all 3 `X-Replica-ID` values, and rotating `X-Forwarded-For` headers still hits `429`.
- [ ] **URL validation bypass suite:** Blocks `javascript:alert(1)` and `http://127.0.0.1` — verify it also blocks `[::1]`, `[::ffff:127.0.0.1]`, `2130706433`, `0x7f000001`, `0177.0.0.1`, `127.1`, `0.0.0.0`, `100.64.0.1`, `169.254.169.254`, `localhost.`, `//evil.com`, `http://a.com\@evil.com`, and CRLF `\r\n`, **and** verify `ALLOW_PRIVATE_URLS=true` still blocks `javascript:`/`file:`/`data:`/CRLF.
- [ ] **Docker Compose cold start:** Works on warm cached volumes — verify `docker compose down -v && docker compose up --build` succeeds cleanly on the very first try (migrations run once, `pg_isready -h 127.0.0.1 -d ...` doesn't falsely pass during `initdb`, no port conflicts across 3 replicas).

## Recovery Strategies

When pitfalls occur despite prevention, how to recover.

| Pitfall | Recovery Cost | Recovery Steps |
|---------|---------------|----------------|
| Redis ID counter wiped / lagging behind PG `MAX(id)` | LOW | Run monotonic Lua advance setting `id:counter` to `SELECT COALESCE(MAX(id), 0) FROM links + 10000` (Hi/Lo block step); restart/refresh replicas cleanly; inspect any failed requests. |
| Negative-cache poisoning after alias creation | LOW | Delete `neg:{short_code}` (or `url:{short_code}` if sentinel) and warm positive key from PG; deploy Lua guard + write-through fix. |
| Redis `OOM` under `noeviction` | MEDIUM | Immediately flush non-critical cache keys (`url:*` / `neg:*` via `SCAN`+`UNLINK`, NOT `FLUSHDB` which wipes counters & pending clicks!), raise `maxmemory`, split Cache Redis vs State Redis. |
| Click flush stuck with orphaned `clicks:flushing:*` key after replica crash | LOW | Inspect `HGETALL clicks:flushing:*`; replay idempotently or merge back into `clicks:pending` via `HINCRBY` and `DEL` the orphan key (or run automated stale-flush recovery on leader startup). |
| Postgres `max_connections` exhausted | LOW | Reduce `pool_size`/`max_overflow` per replica, terminate stuck `idle in transaction` sessions via `pg_terminate_backend`, introduce PgBouncer if scaling beyond Compose. |
| Nginx routing to dead replica IP after recreate | LOW | Reload Nginx (`nginx -s reload`) immediately; permanently fix by adding `resolver 127.0.0.11 valid=5s ipv6=off;` + `zone` + `resolve` (Nginx 1.27.3+). |
| Browser permanently cached a `301` redirect during demo/testing | LOW | Test in incognito / DevTools "Disable cache" / `curl -i`; note end-users who cached a `301` cannot be remotely invalidated without changing the short code. |

## Pitfall-to-Phase Mapping

How roadmap phases should address these pitfalls.

| Pitfall | Prevention Phase | Verification |
|---------|------------------|--------------|
| #1 Hi/Lo Redis ID collision after restart/eviction | Phase 1: Schema, ID Allocator & URL Validation | Integration test deletes Redis counter key mid-run → next `POST /api/v1/shorten` advances past PG `MAX(id)` with zero collisions; Redis configured with AOF + `noeviction`. |
| #2 Custom alias / Base62 / reserved path collision + collation | Phase 1 (schema, reserved list, retry) & Phase 2 (route ordering) | Unit/integration tests reject `healthz`/`DOCS`/`api`/`openapi.json`, prove case-sensitive `AbC` vs `abc`, and prove auto-generated insert retries cleanly on alias collision. |
| #3 Cache penetration & negative-cache poisoning race | Phase 2: Shorten/Redirect API & Caching Layer | Test `GET (404) → POST alias (201) → GET (302)`, invalid-format short-circuit without caching, and concurrent `GET`-miss vs `POST`-create test never caches stale `404`. |
| #4 Cache stampede / thundering herd | Phase 2: Shorten/Redirect API & Caching Layer | Concurrency test fires 50 parallel `GET /{hot_code}` after cache clear → asserts ≤1–3 PG queries via singleflight + `SET NX PX` + UUID Lua unlock + jittered TTL. |
| #5 Expired link `410` race & `EX 0` crash | Phase 1 (`TIMESTAMPTZ`) & Phase 2 (cache payload + `PX` TTL) | Test `ttl_seconds=2` at `t=0s` (`302`), near-boundary `t=1.8s` (no `500`), and `t=3s` (`410` warm AND cold after `FLUSHDB`). |
| #6 Click-counter loss, double-count, stats dip, flush deadlocks & Redis 8 `HGETDEL` | Phase 3: Click Telemetry, Stats & Graceful Shutdown | Load test with concurrent clicks + 3-replica flush trigger + injected PG error → final `total_clicks == exact 302 count`, monotonic reads, zero deadlocks, Redis tag pinned. |
| #7 `301` browser caching breaks analytics & `curl` demos | Phase 2 (headers/`?redirect=` validation) & Phase 5 (`curl` script/docs) | Assert `302` carries `Cache-Control: private, no-store`, invalid `?redirect=` returns `422`, and `curl -i` script checks exact headers without `-L`. |
| #8 Nginx stale DNS, OSS `health_check`, `X-Forwarded-For` spoofing | Phase 4: Nginx, Rate Limiting & Docker Compose | Recreate 1 replica under load (zero sustained `502`), verify 3 distinct `X-Replica-ID` values, verify spoofed `X-Forwarded-For` still triggers `429`. |
| #9 URL validation / CRLF / IP obfuscation / `100.64.0.0/10` / Pydantic v2 quirks | Phase 1: URL Validation & SSRF Blocking | Parameterized pytest suite covering schemes, CRLF, backslashes, `@`, `::1`, `::ffff:127.0.0.1`, decimal/hex/octal/shorthand IPs, `0.0.0.0`, `100.64.0.1`, `169.254.169.254`, `localhost.`, trailing-slash preservation, and `ALLOW_PRIVATE_URLS=true` still blocking schemes/CRLF. |
| #10 Async blocking, shutdown drain order, `aclose()`, pool exhaustion | Phase 3 (`lifespan`, pool math, `aclose()`) & Phase 4 (exec-form CMD, `stop_grace_period`) | `docker compose stop api` completes cleanly under `stop_grace_period`, logs final flush, retains pre-SIGTERM clicks, and load test across 3 replicas stays below PG `max_connections`. |
| Docker Compose cold start (`pg_isready`, `depends_on`, `python:slim`, single migrate) | Phase 4: Docker Compose Stack | Clean `docker compose down -v && docker compose up --build` boots cleanly on first try with zero connection-refused/migration races. |

## Sources

- **Redis official documentation** (found via `search_web` grounding): Persistence (`AOF`, `appendfsync everysec`), Eviction Policies (`noeviction` vs `allkeys-lru`), `GETDEL` (Redis 6.2+) / `HGETDEL` (Redis 8.0+), Lua scripting & `EVALSHA`/`NOSCRIPT`, `SET NX PX` lock pattern.
- **`redis-py` documentation (ReadTheDocs):** `redis.asyncio` `aclose()` deprecation of `close()` in 5.0+, `register_script` pipeline `NOSCRIPT` caveat.
- **Nginx documentation & release notes (`nginx.org` / F5):** Nginx 1.27.3+ open-source `upstream` `resolve` + `zone` + `resolver 127.0.0.11`, passive `max_fails`/`fail_timeout` vs Nginx Plus active `health_check`, `proxy_next_upstream`, `ngx_http_realip_module` (`set_real_ip_from`, `real_ip_header`, `real_ip_recursive`, `$binary_remote_addr`).
- **RFC 9110 (HTTP Semantics, `rfc-editor.org`) & MDN:** `301`/`308` default cacheability vs `302`/`307`, `Cache-Control: private, no-store`, method semantics.
- **Python 3.12 official docs & CVE-2024-4032 advisories (Rapid7/Snyk/python.org):** `ipaddress` `is_private`/`is_global` fixes in Python 3.12.4+, `100.64.0.0/10` CGNAT dual-`False` edge case, `192.0.0.0/24`, `::ffff:127.0.0.1` `ipv4_mapped`, `urllib.parse` / backslash parser-differential advisories.
- **Pydantic v2 docs (`pydantic.dev`):** `HttpUrl` returning `pydantic_core.Url`, `max_length=2083`, `url_preserve_empty_path=True` (v2.12+), `AnyHttpUrl` vs `HttpUrl`.
- **FastAPI / Uvicorn / Starlette docs (`tiangolo.com`, `uvicorn.run`):** `lifespan` context manager, `redirect_slashes=False`, route registration precedence, `--timeout-graceful-shutdown` + Docker `stop_grace_period` + PID 1 exec-form `CMD`.
- **PostgreSQL & Docker Compose docs/issues (`docker.com`, StackOverflow/GitHub community):** MVCC HOT updates, `fillfactor`, deterministic `ORDER BY` locking to prevent batch `UPDATE` deadlocks, `autovacuum` per-table tuning, `max_connections` pool math, `pg_isready -h 127.0.0.1` avoiding the `docker-entrypoint-initdb.d` temporary Unix-socket false positive, `depends_on: condition: service_healthy`, `python:slim` missing `curl`/`wget`.

---
*Pitfalls research for: High-traffic URL shortener (Python + FastAPI, PostgreSQL, Redis, Nginx, Docker Compose)*
*Researched: 2026-12-25*
