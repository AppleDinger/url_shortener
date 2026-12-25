# Feature Research

**Domain:** Production-grade, high-traffic, API-first URL shortener (Bitly-style reference architecture — no auth, no web UI)
**Researched:** 2026-12-25
**Confidence:** MEDIUM (cross-checked via `websearch --verified` against RFC 9110, RFC 9457, IETF `draft-ietf-httpapi-ratelimit-headers`, OWASP SSRF Prevention Cheat Sheet, Bitly API v4, Shlink, Dub.co, Kutt v2, and Redis documentation; no live Context7/scraper MCP enabled in this session)

## Feature Landscape

### Table Stakes (Users Expect These)

Features expected of any credible production-grade URL shortener API matching `PROJECT.md`. Missing any of these makes the service feel incomplete, unsafe, or non-compliant with HTTP semantics.

| Feature | Why Expected | Complexity | Notes |
|---------|--------------|------------|-------|
| **URL shortening endpoint (`POST /api/v1/shorten`)** | Core write path; Bitly v4, Shlink, Dub.co, and Kutt all center on single-URL JSON creation | LOW | Accepts `long_url`, optional `custom_alias`, optional `ttl_seconds`. Returns `201 Created`, canonical `Location` header (RFC 9110 §15.3.2, no fragment), and JSON metadata (`short_code`, `short_url`, `long_url`, `is_custom_alias`, `created_at`, `expires_at`). |
| **Strict URL validation & literal SSRF defense** | Blocks XSS schemes (`javascript:`, `data:`, `file:`), header/CRLF injection, malformed hosts, and obvious internal targets | MEDIUM | Allow `http`/`https` only; max length default `2048` (configurable up to `8192`, stored as `TEXT`); reject control chars/CRLF; require valid hostname; block `localhost`/`*.local`/`*.internal` plus explicit IPv4/IPv6 CIDR deny-list including RFC 1918, loopback, link-local/IMDS (`169.254.169.254`), CGNAT, ULA, NAT64, and unmapped `::ffff:0:0/96`; reject self-referential `BASE_URL` host. Toggleable via `ALLOW_PRIVATE_URLS` env var for tests. |
| **Collision-free Base62 short code generation** | Core invariant across horizontally scaled replicas; avoids DB retry loops and random hash collisions | MEDIUM | Redis-backed Hi/Lo range allocator fetches disjoint `BIGINT` ID blocks per replica (e.g., block size 1,000) and encodes locally in Base62 (`[0-9A-Za-z]`). Minimal Redis/DB round-trips on writes. |
| **Custom alias support with reserved-word protection** | Expected vanity-link capability (Bitly, Shlink, Dub.co, Kutt) without allowing route hijacking | LOW | Optional `custom_alias` matching `^[A-Za-z0-9_-]{3,32}$`. Check `alias.lower()` against a centralized `RESERVED_SLUGS` set before write; enforce DB `UNIQUE` constraint on `short_code`. Return `409 Conflict` for taken alias, `422 Unprocessable Entity` for invalid syntax or reserved slug. |
| **Link expiration (`ttl_seconds`)** | Time-bounded links for campaigns and temporary shares (Shlink `validUntil`, Dub.co `expiresAt`, Kutt `expire_in`) | LOW | Optional positive integer (`expires_at = created_at + ttl_seconds`). Never recycle expired codes (prevents dangling-link hijacking). Configurable `MIN_TTL_SECONDS` (allow `1` in test/demo env so `410` can be verified rapidly, default `60` or `1` documented clearly) and `MAX_TTL_SECONDS` (e.g., `315360000` / 10 years). |
| **Redirect resolution (`GET /{short_code}`)** | Core read hot path (100:1 read/write ratio target) with accurate HTTP semantics | LOW | Cache-Aside Redis lookup with PostgreSQL fallback. Env default `302 Found` (analytics-friendly) with `?redirect=301|302` query override. Invalid override returns `422`. Sends explicit `Cache-Control` (never rely on RFC 9110 heuristics). |
| **Distinct `404 Not Found` vs `410 Gone` responses** | Distinguishes never-existed slugs from permanently expired links (RFC 9110 §15.5.5 vs §15.5.11) | LOW | Missing code returns `404` (short negative cache). Expired code (`expires_at <= now()`) returns `410` (longer negative/tombstone cache). Both use explicit `Cache-Control` headers. |
| **Redis Cache-Aside with TTL capped to link expiry** | Sub-10ms redirect latency without serving stale post-expiration redirects | MEDIUM | Store destination + `expires_at` + redirect metadata in Redis; set Redis TTL to `min(CACHE_DEFAULT_TTL, remaining_link_ttl)`. Also verify `expires_at` in-app on cache hit to eliminate clock-boundary races. |
| **Negative caching (cache-penetration defense)** | Prevents bots/broken links probing random missing codes from saturating PostgreSQL | LOW | Cache sentinels (`__MISSING__` for `404`, `__EXPIRED__` for `410`) in Redis with distinct short/long TTLs. **Must invalidate (`DEL`)** the `__MISSING__` sentinel on successful `POST /api/v1/shorten` with a `custom_alias` matching that key. |
| **Non-blocking click counting & background flush** | Keeps PostgreSQL off the `GET /{short_code}` write hot path while preserving durable counts | MEDIUM | Atomic Redis `INCR` on redirects; periodic background task drains deltas atomically (`GETDEL` or Lua read-and-reset) and batch-updates PostgreSQL (`UNNEST` / `executemany`). Never use non-atomic `GET` + `DEL`. |
| **Link telemetry endpoint (`GET /api/v1/stats/{short_code}`)** | Matches Bitly click summary / Shlink / Kutt stats expectations and `PROJECT.md` | LOW | Returns `total_clicks` (`db_clicks + pending_clicks`), `db_clicks`, `pending_clicks`, `cache_hits`, `cache_misses`, `created_at`, `expires_at`, `is_expired`, `last_flushed_at`. Remains readable (`200 OK`, `is_expired: true`) after link expiration; returns `404` if link never existed. Track per-link cache counters **only** for existing links (prevents unbounded Redis key growth from random `404` probes). |
| **PostgreSQL durable schema & migrations** | Strong `UNIQUE` constraints, ACID creation, repeatable container startup | MEDIUM | `BIGINT` PK, `UNIQUE` index on `short_code`, `TEXT` for `long_url`, `TIMESTAMPTZ` for `created_at`/`expires_at`, partial index on `expires_at WHERE expires_at IS NOT NULL` for expiration cleanup. Versioned migrations (e.g., Alembic) run deterministically. |
| **Rate limiting on `POST /api/v1/shorten`** | Protects write path, ID space, and DB storage from anonymous abuse (critical with no auth) | MEDIUM | Distributed Redis-backed rate limiter returning `429 Too Many Requests` with `Retry-After` and standard `RateLimit-Policy` / `RateLimit` headers. Fail-open vs fail-closed policy must be explicit and documented. |
| **Health check endpoint (`GET /healthz`)** | Required for Nginx upstream checks, Docker Compose healthchecks, and load balancer draining | LOW | Verifies live connectivity to PostgreSQL and Redis; returns `200 OK` when ready or `503 Service Unavailable` when dependencies fail, with JSON component status and `replica_id`. |
| **Multi-replica load balancing via Nginx** | Proves horizontal scaling across stateless API replicas (`PROJECT.md` core deliverable) | MEDIUM | Nginx fronts 3 FastAPI replicas with upstream health checks, `X-Forwarded-For`, `X-Real-IP`, `X-Forwarded-Proto`, timeouts, and `proxy_next_upstream`. Single `docker compose up --build` startup. |
| **Structured JSON logging with request correlation IDs** | Production debuggability across 3 load-balanced replicas | LOW | Emit single-line JSON logs with `timestamp`, `level`, `replica_id`, `request_id`, `method`, `path`, `status_code`, `latency_ms`, `cache_status`. Never log full sensitive query strings indiscriminately if avoidable. |
| **Automated unit + integration test suite** | Verifies correctness of every contract, edge case, SSRF filter, and concurrency invariant | MEDIUM | Covers Base62 & Hi/Lo allocation, URL/SSRF validation (incl. IPv6-mapped bypasses), `201`, `301`/`302`/`404`/`410`, negative-cache creation invalidation, stats flushing, and rate limiting. |
| **System-design docs & executable `curl` verification script** | Primary reference-architecture deliverable (`PROJECT.md`) | MEDIUM | Architecture overview, ASCII write/read data flows, directory tree, hash-map vs distributed ID mental model, SQL vs NoSQL trade-offs, 1M+ user capacity estimation, Failure Modes & Next Steps, and runnable `curl` script proving all status codes, cache hits, rate limits, and replica distribution. |

### Differentiators (Competitive Advantage)

High-value engineering features that align directly with the `PROJECT.md` Core Value (*sub-10ms, collision-free, resilient under bursts/hot keys/cache penetration*) and elevate this service from a toy CRUD shortener to an authoritative production reference implementation.

| Feature | Value Proposition | Complexity | Notes |
|---------|-------------------|------------|-------|
| **Layered cache stampede mitigation (in-process singleflight + Redis lock + fallback)** | Eliminates thundering-herd DB collapses when a viral hot link expires across 3 replicas | HIGH | First coalesce concurrent misses inside the same worker via `asyncio.Future` singleflight map; across replicas, coordinate DB rebuild via Redis `SET lock:{code} {token} NX PX 2000` with short poll/retry fallback and Lua compare-and-delete release (avoid releasing another replica's lock). |
| **TTL jitter on positive & negative cache entries** | Prevents synchronized cache-avalanche expirations after bulk warm-up or burst creation | LOW | Apply `ttl = min(base_ttl + uniform(0, jitter), remaining_link_ttl)` so keys expire smoothly while never outliving `expires_at`. For negative cache entries, jitter `base_neg_ttl ± 20%`. |
| **Diagnostic & observability HTTP headers** | Makes caching, load balancing, and tracing immediately inspectable via `curl -i` and automated tests | LOW | Emit `X-Cache` (`HIT` \| `MISS` \| `NEG-HIT` \| `EXPIRED-HIT` \| `BYPASS`), `X-Replica-ID` (container/hostname ID), and `X-Request-ID` (echo valid inbound header or generate UUIDv4) on responses. Optional `X-Response-Time-Ms`. |
| **RFC 9457 Problem Details error contract** | Consistent, machine-parseable error payloads (`application/problem+json`) across every failure mode (note: RFC 9457 obsoleted RFC 7807 in July 2023) | LOW | Uniform `{type, title, status, detail, instance}` plus extension fields (`request_id`, `errors` array for `422` validation details, `retry_after` for `429`). Replaces FastAPI's inconsistent default `{"detail": ...}` shape. |
| **Atomic Redis Lua Token Bucket rate limiter + IETF headers** | Eliminates read-check-write race conditions across replicas, permits legitimate short bursts, and emits modern standard headers | MEDIUM | Single-key Redis hash (`tokens`, `last_refill_ms`) evaluated atomically in Lua via `EVALSHA`. Returns `429` with jittered `Retry-After` plus RFC 9651 structured fields `RateLimit-Policy` and `RateLimit` (`draft-ietf-httpapi-ratelimit-headers` draft-12). Document trade-offs vs Sliding Window Counter and GCRA. |
| **Graceful shutdown with guaranteed click-buffer flush** | Prevents dropped click telemetry and mid-flight `502` errors during deploys, restarts, or `docker compose down` | MEDIUM | FastAPI `lifespan` teardown cancels periodic timer safely, drains in-flight requests (paired with Nginx timeouts + Uvicorn `--timeout-graceful-shutdown`), executes a final Redis-to-PostgreSQL click flush, and closes DB/Redis connection pools cleanly. |
| **OpenAPI 3.1 contract with examples & response headers** | FastAPI auto-generates interactive Swagger/ReDoc specs documenting every status code, header, and Problem Details schema | LOW | Annotate `POST /api/v1/shorten`, `GET /{short_code}`, `GET /api/v1/stats/{short_code}`, and `GET /healthz` with Pydantic v2 examples and explicit `responses={301, 302, 404, 409, 410, 422, 429, 503}` metadata (`/docs`, `/redoc`, `/openapi.json`). |
| **Split liveness (`GET /livez`) vs readiness (`GET /healthz`) probes** | Prevents orchestrators from restart-looping healthy API processes during transient Redis/DB blips | LOW | `GET /healthz` verifies DB + Redis (readiness, used by Nginx/Compose); `GET /livez` checks process event loop only (`200 OK`). Optional small addition alongside required `/healthz`. |
| **Safe `HEAD /{short_code}` redirect support** | Link unfurlers (Slack/Discord/X) and uptime monitors issue `HEAD` before or instead of `GET` | LOW | Returns identical status code, `Location`, `Cache-Control`, and diagnostic headers with empty body, **without** incrementing click counters. |
| **Computed `cache_hit_ratio` & global cache-penetration counters** | Gives operators instant visibility into cache effectiveness and `404`-flooding traffic without unbounded per-key cardinality | LOW | Compute `cache_hit_ratio` in stats response (`hits / (hits + misses)` or `null` when 0); maintain fixed-key global counters (`metrics:cache:hits`, `metrics:cache:misses`, `metrics:cache:neg_hits`, `metrics:cache:expired_hits`) ready for future Prometheus scraping. |
| **Security hardening headers on redirects** | Reduces phishing referrer leakage and accidental indexing of ephemeral short links | LOW | Emit `X-Content-Type-Options: nosniff` globally, `Referrer-Policy: no-referrer-when-downgrade` (or `strict-origin-when-cross-origin`), and `X-Robots-Tag: noindex, nofollow` (optional toggle) on redirects. |
| **Reproducible `curl` smoke-test script as proof artifact** | Instantly proves `201`, `301`/`302`, `404`, `410`, `X-Cache` transitions, `429` rate limits, and multi-replica `X-Replica-ID` spread | LOW | Executable bash script checking assertions (status codes + headers + JSON keys) against `http://localhost` (Nginx) with zero extra test dependencies beyond `curl` and `jq`/`python`. |

### Anti-Features (Commonly Requested, Often Problematic)

Features to explicitly **NOT** build in v1 — either out of scope in `PROJECT.md` or architectural traps that harm performance, security, or clarity in an API-first reference URL shortener.

| Feature | Why Requested | Why Problematic | Alternative |
|---------|---------------|-----------------|-------------|
| **User auth, accounts, teams, API keys, billing** | Commercial Bitly/Dub.co require multi-tenancy and quotas | Adds JWT/OAuth/session/RBAC tables, migrations, and middleware that obscure core high-traffic shortening, caching, and distributed-ID patterns (explicitly Out of Scope in `PROJECT.md`) | Enforce IP-based distributed rate limiting on `POST /api/v1/shorten` and document API-key/tenant scoping as a Next Step |
| **Web dashboard / frontend SPA** | Users expect a Bitly-like UI | Doubles repo footprint (build toolchain, CORS, state management, XSS surface) with zero value to backend reference architecture (explicitly Out of Scope in `PROJECT.md`) | Use FastAPI OpenAPI `/docs`, automated tests, and executable `curl` verification script |
| **Live DNS-resolution SSRF proxy / egress sandbox / malware scanning** | Full defense against DNS rebinding and phishing links | Requires outbound network fetches on the write hot path (latency, availability coupling, egress firewall infra, false positives); explicitly Out of Scope in `PROJECT.md` | Enforce strict scheme + syntax + literal IP/CIDR + IPv4-mapped IPv6 blocking now; document DNS pinning, egress proxies, and Google Safe Browsing / async scanning in Failure Modes & Next Steps |
| **Multi-region deployment, Kubernetes manifests, active DB sharding** | Enterprise 100M+ DAU systems run globally | Premature operational complexity breaks single-command `docker compose up --build` reproducibility (explicitly Out of Scope in `PROJECT.md`) | Ship single-region Docker Compose (Nginx + 3 API replicas + PostgreSQL + Redis) and document consistent hashing / Vitess / Citus / regional read replicas in Next Steps |
| **Custom branded domains & QR code generation** | Core paid features in Bitly, Kutt, and Dub.co | Requires TLS/SNI cert automation, host-header routing tables, and image/SVG rendering unrelated to core redirect throughput (explicitly Out of Scope in `PROJECT.md`) | Single `BASE_URL` configuration with `short_code` global uniqueness; document domain-scoped `(domain, slug)` composite keys as future extension |
| **Synchronous DB `UPDATE clicks = clicks + 1` on `GET /{short_code}`** | Guarantees exact zero-loss click counts on every redirect | Serializes hot-key redirects on PostgreSQL row locks, inflates p99 redirect latency from ~1–3ms to 10–100ms+, and collapses under viral spikes | Atomic Redis `INCR` on hot path + periodic atomic batch flush + graceful shutdown flush (`total_clicks = db_clicks + pending_clicks`) |
| **Global `long_url` deduplication (`UNIQUE(long_url)`)** | Saves rows when two users shorten the same URL | Breaks independent `ttl_seconds`, `custom_alias`, and per-link analytics; forces an oversized index on `TEXT` (2KB–8KB); in an anonymous API, leaks whether someone else already shortened a private URL (oracle risk) | Always allocate a fresh short code (unless caller explicitly wants idempotency in an authenticated tenant-scoped system — document as trade-off) |
| **Kafka / ClickHouse / TimescaleDB event pipeline in v1** | Enables rich time-series, geo, referrer, and bot analytics | Massive infra footprint inside local Docker Compose; contradicts lean reference-stack goal | Keep aggregate Redis counters + PostgreSQL durable totals in v1; document Kafka → ClickHouse async click-event pipeline in Next Steps |
| **Random MD5/SHA256 truncation with DB collision-retry loop** | Appears simpler than building an ID allocator | Introduces non-deterministic tail latency, DB write round-trips on collision, birthday-paradox collision growth at scale, and poorer readability | Redis-backed Hi/Lo range allocator + deterministic Base62 encoding (zero collisions across replicas) |
| **Alias editing (`PATCH`), deletion reuse, or recycling expired codes** | Lets operators reclaim slugs or change destinations | Recycling expired slugs enables **dangling-link hijacking** and breaks historical click attribution and `301`/`410` cache semantics; mutable destinations invalidate browser-cached `301`s | Immutable links in v1; expired links permanently return `410 Gone` |
| **Password-protected links, geo/device routing, A/B testing, bulk-create API** | Common SaaS feature-checklist items (Kutt/Shlink/Dub) | Even Bitly API v4 omits bulk-create; passwords/interstitials require HTML pages/auth and geo/device rules complicate the hot path cache value | Single target URL per short code; one URL per `POST /api/v1/shorten` (loop client-side or rate-limit appropriately) |
| **Aggressive per-IP rate limiting on `GET /{short_code}`** | Looks symmetrical with write-path rate limiting | Punishes users behind shared corporate NAT / campus IPv6 `/64` gateways and artificially throttles read-path load tests; adds Lua latency to every redirect | Rate-limit `POST /api/v1/shorten` strictly; keep `GET /{short_code}` fast and cache-backed (mitigate `404` scans via negative caching, optional generous edge limit in Nginx documented as Next Step) |
| **Naive URL validation (`startswith("http")` or fragile regex only)** | Quick to write | Trivially bypassed via `http-evil`, `http://127.1`, `http://[::ffff:127.0.0.1]`, CRLF injection, or missing hostnames (`http:///path`) | Parse with stdlib `urllib.parse.urlsplit` + `ipaddress` with IPv4-mapped IPv6 unmapping and explicit CIDR checks |

---

## Endpoint & HTTP Contract Specification (Reference)

Concrete contract details that feed directly into requirements definition and automated verification tests.

### 1. Endpoint Matrix

| Method & Path | Purpose | Success Status | Key Response Headers | Error Statuses (RFC 9457) |
|---------------|---------|----------------|----------------------|---------------------------|
| `POST /api/v1/shorten` | Validate URL, allocate Base62 code or claim custom alias, persist to PostgreSQL | `201 Created` | `Location: {BASE_URL}/{short_code}`, `X-Replica-ID`, `X-Request-ID`, `RateLimit-Policy`, `RateLimit`, `Cache-Control: no-store` | `409` (alias taken), `422` (invalid URL/SSRF/alias/reserved/TTL), `429` (`Retry-After`), `500`, `503` |
| `GET /{short_code}` | Resolve short code via Redis Cache-Aside + PostgreSQL fallback | `302 Found` (default) or `301 Moved Permanently` (`?redirect=301` or env default) | `Location: {long_url}`, `Cache-Control` (mode-dependent, see below), `X-Cache`, `X-Replica-ID`, `X-Request-ID`, `X-Content-Type-Options: nosniff`, `X-Robots-Tag: noindex, nofollow`, `Referrer-Policy` | `404` (never existed), `410` (expired), `422` (invalid `?redirect` value), `500`, `503` |
| `HEAD /{short_code}` *(v1.x)* | Unfurler/monitor probe without counting click | Same `301`/`302` as `GET` (no body) | Identical to `GET /{short_code}` | Same as `GET /{short_code}` |
| `GET /api/v1/stats/{short_code}` | Aggregate click & cache telemetry (readable even if expired) | `200 OK` | `Cache-Control: no-store`, `X-Replica-ID`, `X-Request-ID` | `404` (never existed), `500`, `503` |
| `GET /healthz` | Readiness probe (checks PostgreSQL + Redis) | `200 OK` | `Cache-Control: no-store`, `X-Replica-ID`, `X-Request-ID` | `503 Service Unavailable` (DB or Redis unreachable) |
| `GET /livez` *(v1.x)* | Liveness probe (event loop only) | `200 OK` | `Cache-Control: no-store`, `X-Replica-ID` | — |
| `GET /docs`, `/redoc`, `/openapi.json` | Interactive OpenAPI 3.1 docs | `200 OK` | Standard FastAPI headers | — |

### 2. HTTP Caching Semantics (`301` vs `302` vs `404` vs `410`)

Per **RFC 9110** (Sections 15.3.2, 15.4.2, 15.4.3, 15.5.5, 15.5.11) and **RFC 9111** (HTTP Caching):

| Status | RFC 9110 Heuristic Cacheable? | Origin HTTP `Cache-Control` Header | Redis Key State & TTL | Rationale |
|--------|--------------------------------|------------------------------------|-----------------------|-----------|
| `201 Created` | No | `no-store` | Warm positive cache (optional write-through) OR leave cold; **always `DEL` `__MISSING__` negative sentinel** if `custom_alias` | Never cache POST creation responses; prevent stale `404` after creating a previously probed custom alias |
| `302 Found` | **No** | `no-store` | Positive entry; TTL = `min(CACHE_TTL_SECONDS + jitter, remaining_ttl)` | Preserves click analytics on every visit — prevents browsers, CDNs, or legacy proxies from suppressing hits to origin |
| `301 Moved Permanently` | **Yes** | `public, max-age={min(REDIRECT_301_MAX_AGE, remaining_ttl)}` *(e.g. cap `3600s`)* | Same positive entry; TTL capped to `remaining_ttl` | Demonstrates browser/CDN caching vs `302` while ensuring a `301` browser cache never outlives a link's `expires_at` |
| `404 Not Found` | **Yes** (danger!) | `no-store` *(or short `public, max-age=5`)* | Sentinel `__MISSING__`; short TTL `30s–60s` (±20% jitter) | Absorbs cache-penetration floods in Redis without trapping browsers in a long heuristic `404` if the slug is later registered as a custom alias |
| `410 Gone` | **Yes** | `public, max-age=300` | Sentinel `__EXPIRED__`; longer TTL `300s–3600s` (±20% jitter) | Expiration is permanent in v1 (no alias recycling); both browser/CDN and Redis safely absorb repeat requests for dead links |

> **Subtlety — `?redirect=301|302` cache keys:** HTTP caches key on the full request URI including query string, so `/{code}?redirect=301` and `/{code}?redirect=302` naturally do not overwrite each other in shared caches. Always validate the query parameter strictly (`Literal[301, 302]`).

### 3. Diagnostic Headers

| Header | Values / Format | Emitted On | Purpose |
|--------|-----------------|------------|---------|
| `X-Cache` | `HIT` \| `MISS` \| `NEG-HIT` \| `EXPIRED-HIT` \| `BYPASS` | `GET /{short_code}` (and `HEAD`) | Instantly exposes Redis lookup outcome (`BYPASS` if Redis degraded and fell back to PostgreSQL) |
| `X-Replica-ID` | Hostname / Docker container ID or `REPLICA_ID` env | All responses | Proves Nginx round-robin / least-conn distribution across the 3 API replicas |
| `X-Request-ID` | Validated inbound UUID/token (max 64 chars, `[A-Za-z0-9._-]`) or generated UUIDv4 | All responses | End-to-end log correlation across Nginx → FastAPI → PostgreSQL/Redis |
| `Location` | Absolute URL `{BASE_URL}/{short_code}` on `201` (no fragment); `{long_url}` on `301`/`302` | `201`, `301`, `302` | Canonical RFC 9110 resource/redirect target |
| `Retry-After` | Integer delay-seconds with small jitter (e.g., `+0..2s` or fractional ceil) | `429` (and `503` if overloaded) | Prevents synchronized client retry storms |
| `RateLimit-Policy` | Structured Field per draft-12, e.g. `"shorten";q=60;w=60` | `POST /api/v1/shorten` | Advertises quota policy (requests per window) |
| `RateLimit` | Structured Field per draft-12, e.g. `"shorten";r=42;t=18` | `POST /api/v1/shorten` | Reports remaining quota (`r`) and seconds until reset/refill (`t`) |

### 4. Error Schema (RFC 9457 Problem Details)

Serve all `4xx`/`5xx` errors with `Content-Type: application/problem+json` (RFC 9457 obsoleted RFC 7807 in July 2023; retains backward-compatible fields):

```json
{
  "type": "https://docs.example.local/problems/reserved-alias",
  "title": "Reserved Alias",
  "status": 422,
  "detail": "The custom alias 'healthz' is reserved for system routes.",
  "instance": "/api/v1/shorten",
  "request_id": "9f8e7d6c-5b4a-4321-8765-abcdef012345"
}
```

Use URI slugs (or `"about:blank"` when no extra semantics apply), consistent `errors` extension array for field-level `422` validation failures, and `retry_after` extension integer on `429`.

### 5. Validation Rules & Reserved Alias Collision List

**`long_url` rules:**
- Strip surrounding whitespace; reject empty strings and any ASCII control characters (`\x00-\x1f`, `\x7f`, especially `\r`/`\n` CRLF).
- Length: `1..MAX_URL_LENGTH` (default `2048` for universal browser/proxy safety; configurable up to `8192`; DB column `TEXT`).
- Scheme: lowercase `http` or `https` only (reject `javascript:`, `data:`, `file:`, `ftp:`, `vbscript:`, `gopher:`, protocol-relative `//evil.com`).
- Host: non-empty valid hostname (reject `http:///path`, `http://:80`, trailing/internal whitespace); recommend rejecting embedded `userinfo` (`user:pass@host`) or clearly documenting the phishing risk (`https://trusted.com@evil.com`).
- Self-redirect guard: reject target host matching `BASE_URL` host to prevent recursive redirect loops.
- Literal SSRF blocklist (active when `ALLOW_PRIVATE_URLS=false`, default):
  - Hostnames: `localhost`, `*.localhost`, `*.local`, `*.internal`, `metadata.google.internal`, `metadata.azure.internal`.
  - IPv4 CIDRs: `0.0.0.0/8`, `10.0.0.0/8`, `100.64.0.0/10` (CGNAT), `127.0.0.0/8`, `169.254.0.0/16` (link-local & cloud IMDS), `172.16.0.0/12`, `192.168.0.0/16`, `224.0.0.0/4` (multicast), `240.0.0.0/4` (reserved).
  - IPv6 CIDRs: `::/128`, `::1/128`, `::ffff:0:0/96` (unmap via `ip.ipv4_mapped` and re-check IPv4 rules!), `64:ff9b::/96` and `64:ff9b:1::/48` (NAT64), `fc00::/7` (ULA), `fe80::/10` (link-local), `ff00::/8` (multicast), `fd00:ec2::254/128` (AWS IPv6 IMDS — covered by `fc00::/7`).
  - Alternate numeric IPv4 encodings (decimal `2130706433`, hex `0x7f000001`, octal `0177.0.0.1`, shorthand `127.1`): reject any hostname consisting solely of numeric/hex/octal dot-separated labels that fail strict canonical `ipaddress` parsing.

**`custom_alias` rules:**
- Pattern: `^[A-Za-z0-9_-]{3,32}$` (configurable min/max; forbids `.`, `/`, `?`, `#`, `%`, spaces, path traversal `..`).
- Namespace sensitivity: Base62 auto-generated codes are **case-sensitive** (maximizes `62^N` keyspace), so DB `UNIQUE` is case-sensitive — **however**, check `custom_alias.lower()` against `RESERVED_SLUGS` so `/API`, `/Healthz`, and `/Docs` cannot spoof system routes.
- Auto-generated Base62 check: skip any generated code whose `.lower()` collides with `RESERVED_SLUGS` (virtually zero cost).

**`RESERVED_SLUGS` (minimum v1 collision list, checked lowercase):**
- *Probes & telemetry:* `health`, `healthz`, `ready`, `readyz`, `live`, `livez`, `metrics`, `status`, `ping`
- *API & OpenAPI docs:* `api`, `v1`, `v2`, `shorten`, `stats`, `links`, `docs`, `redoc`, `openapi`, `openapi.json`, `swagger`, `graphql`
- *Platform & web root hygiene:* `admin`, `login`, `logout`, `auth`, `dashboard`, `settings`, `static`, `assets`, `public`, `favicon`, `favicon.ico`, `robots`, `robots.txt`, `sitemap`, `sitemap.xml`, `well-known`, `security.txt`

*(Note: dot-containing entries like `favicon.ico`, `robots.txt`, `openapi.json` are already blocked by disallowing `.` in the alias regex, and listing them explicitly protects against future regex relaxation.)*

**`ttl_seconds` rules:**
- Optional (`null` = never expires).
- Positive integer: `MIN_TTL_SECONDS <= ttl_seconds <= MAX_TTL_SECONDS` (recommend `MAX_TTL_SECONDS=315360000` [10y]; `MIN_TTL_SECONDS=60` in production, overridable to `1` in Compose/tests so expiration and `410 Gone` are verifiable in seconds). Reject `0`, negatives, floats, and strings with `422`.

### 6. Telemetry Fields (`GET /api/v1/stats/{short_code}`)

```json
{
  "short_code": "aB3x9K",
  "short_url": "http://localhost/aB3x9K",
  "long_url": "https://example.com/some/very/long/path",
  "is_custom_alias": false,
  "created_at": "2026-12-25T17:00:00Z",
  "expires_at": "2026-12-26T17:00:00Z",
  "is_expired": false,
  "total_clicks": 1042,
  "db_clicks": 1000,
  "pending_clicks": 42,
  "cache_hits": 1038,
  "cache_misses": 4,
  "cache_hit_ratio": 0.9962,
  "last_flushed_at": "2026-12-25T17:05:00Z"
}
```

- **Cardinality safety rule:** Increment per-link `cache_hits` / `cache_misses` only for **existing** short codes (never allocate `stats:miss:{unknown_code}` on `404` probes). Count `NEG-HIT` and `EXPIRED-HIT` in fixed global keys instead.
- **Note on `301` clicks:** Explicitly document in API docs that browser-cached `301` redirects bypass origin and therefore will **not** increment `total_clicks` — motivating the default `302`.

### 7. Rate Limiting Algorithm Trade-offs (Redis Lua)

| Algorithm | Redis State per Client | Burst Behavior | Memory / Accuracy | Recommendation |
|-----------|------------------------|----------------|-------------------|----------------|
| Fixed Window Counter | 1 string key | **Bad:** allows 2× limit spike at window boundary | Lowest / Low | Avoid (classic boundary bug) |
| Sliding Window Log | 1 Sorted Set (every timestamp) | Exact rolling limit | **High** (O(N) members per client) | Avoid for high-traffic anonymous APIs |
| Sliding Window Counter | 2 string keys (prev + curr window) | Smooths boundary spike (~weighted approximation) | Low / Good | Strong runner-up; simplest readable reference |
| **Token Bucket (Lua)** | 1 Hash (`tokens`, `last_refill_ms`) | **Allows controlled burst** up to bucket capacity, refills steadily; supports variable cost | Low / High | **Recommended for `POST /api/v1/shorten`** — matches legitimate batch-link creation bursts while capping sustained abuse |
| GCRA (Lua) | 1 scalar string (`TAT` timestamp) | Mathematically equivalent to Token Bucket | **Lowest** / High | Great optimization alternative (document alongside Token Bucket) |

---

## Feature Dependencies

```
[PostgreSQL Schema & Migrations]
    ├──required by──> [URL Shortening (POST /shorten)]
    ├──required by──> [Redirect Resolution (GET /{code})]
    ├──required by──> [Click Buffer Background Flush]
    └──required by──> [Link Telemetry (GET /stats/{code})]

[Redis Client Pool]
    ├──required by──> [Hi/Lo Base62 ID Allocator]
    ├──required by──> [Cache-Aside + TTL Capping]
    ├──required by──> [Negative Caching (404/410)]
    ├──required by──> [Redis Lua Rate Limiter]
    ├──required by──> [Hot-Path Click & Cache Counters]
    └──required by──> [Distributed Stampede Lock]

[URL Validation & Literal SSRF Guard] ──required by──> [URL Shortening (POST /shorten)]
[Reserved Alias List + Regex] ──required by──> [Custom Alias Support]
[Hi/Lo Base62 ID Allocator] ──required by──> [URL Shortening (POST /shorten)]
[RFC 9457 Problem Details Handler] ──enhances──> [All API Endpoints]
[TTL Jitter] ──enhances──> [Cache-Aside + TTL Capping]
[TTL Jitter] ──enhances──> [Negative Caching (404/410)]
[In-Process Singleflight + Redis Lock] ──enhances──> [Cache-Aside + TTL Capping]
[Custom Alias Creation] ──invalidates──> [Negative Caching (__MISSING__ sentinel)]
[Link Expiration (ttl_seconds)] ──required by──> [410 Gone Response & Tombstone Cache]
[Click Buffer Background Flush] ──required by──> [Graceful Shutdown Final Flush]
[Hot-Path Click & Cache Counters] ──required by──> [Link Telemetry (GET /stats/{code})]
[GET /healthz Readiness Probe] ──required by──> [Nginx Multi-Replica Load Balancing]
[X-Replica-ID + X-Cache + X-Request-ID] ──enhances──> [Structured JSON Logging]
[X-Replica-ID + X-Cache + X-Request-ID] ──required by──> [Executable curl Verification Script]
[All Core Endpoints] ──required by──> [Automated Test Suite & curl Verification Script]

[301 Permanent Redirect Caching] ──conflicts with──> [Exact Origin Click Telemetry]
[Global long_url Deduplication] ──conflicts with──> [Independent TTLs & Custom Aliases]
[Aggressive GET Rate Limiting] ──conflicts with──> [Sub-10ms Read Hot Path & Shared NAT Usability]
```

### Dependency Notes

- **Custom alias creation invalidates `__MISSING__` negative cache:** If a client requests `GET /launch` (`404`, cached for 30s) and immediately calls `POST /api/v1/shorten` with `custom_alias="launch"`, skipping `DEL cache:url:launch` causes `GET /launch` to keep returning `404` for up to 30s even though the DB row exists.
- **Graceful shutdown requires click-buffer flush:** Shutdown teardown must execute the exact same atomic Redis-drain + PostgreSQL batch-`UPDATE` routine before closing pools so zero buffered clicks vanish on replica restarts.
- **`301` redirect caching conflicts with exact origin click telemetry:** Because browsers/CDNs serve cached `301` responses without contacting FastAPI, click totals under-report on `301` links. That conflict is why `302` (`Cache-Control: no-store`) is the env default and `?redirect=301|302` exists to demonstrate both side-by-side.
- **Readiness probe requires DB + Redis:** Nginx depends on `GET /healthz` returning `503` when a replica cannot serve traffic; separating `GET /livez` prevents container restart storms during transient Redis restarts.
- **Global `long_url` deduplication conflicts with independent TTLs, aliases, and privacy:** Excluded from v1 as an anti-feature.

---

## MVP Definition

### Launch With (v1)

Minimum credible production-grade reference architecture matching every active requirement in `PROJECT.md`:

- [ ] `POST /api/v1/shorten` with `201 Created`, `Location` header, strict `long_url` + literal SSRF/IPv6-mapped validation, `custom_alias` + reserved-slug collision list, optional `ttl_seconds`, and Redis Hi/Lo Base62 ID allocation
- [ ] `GET /{short_code}` with env-default `302` (`Cache-Control: no-store`) + `?redirect=301|302` override (`301` capped `Cache-Control: public, max-age=...`), `404` (short negative cache + invalidation on alias create), and `410` (longer tombstone cache)
- [ ] `GET /api/v1/stats/{short_code}` returning `total_clicks` (`db_clicks + pending_clicks`), `cache_hits`, `cache_misses`, `cache_hit_ratio`, timestamps, and `is_expired` (readable post-expiration; cardinality-safe counters)
- [ ] Redis Cache-Aside with expiry-capped TTLs, TTL jitter, negative caching, and stampede protection (in-process singleflight + Redis `SET NX PX` lock with safe Lua unlock and fallback)
- [ ] Atomic Redis `INCR` click/cache telemetry + periodic background atomic-drain flush to PostgreSQL + graceful shutdown final flush
- [ ] PostgreSQL schema + migrations (`BIGINT` PK, `UNIQUE` `short_code`, `TEXT` `long_url`, expiration index)
- [ ] Redis Lua Token Bucket rate limiter on `POST /api/v1/shorten` returning `429` + jittered `Retry-After` + `RateLimit-Policy`/`RateLimit` headers
- [ ] Consistent RFC 9457 (`application/problem+json`) error responses across all endpoints + diagnostic headers (`X-Cache`, `X-Replica-ID`, `X-Request-ID`)
- [ ] Structured JSON logging with request correlation IDs, `GET /healthz` readiness probe, and OpenAPI 3.1 docs with examples
- [ ] Nginx + 3 FastAPI replicas + PostgreSQL + Redis in single-command `docker-compose.yml`
- [ ] Automated unit + integration test suite covering all contracts/edge cases
- [ ] Complete system-design documentation + capacity estimation + Failure Modes & Next Steps + executable `curl` verification script

### Add After Validation (v1.x)

High-leverage polish once the core v1 stack is verified end-to-end:

- [ ] `HEAD /{short_code}` handler returning redirect headers without incrementing clicks — add when validating link-unfurler/crawler behavior
- [ ] Split `GET /livez` liveness probe separate from `GET /healthz` readiness probe — add if deploying behind Kubernetes or restart-sensitive orchestrators
- [ ] `GET /metrics` Prometheus exposition of global cache/redirect/flush/rate-limit counters — add when pairing with Prometheus/Grafana monitoring
- [ ] Load-test harness (e.g., `k6` or `locust`) benchmarking sub-10ms p95/p99 under Zipfian hot-key and `404` penetration traffic — add to empirically verify capacity math
- [ ] Periodic PostgreSQL expiration/housekeeping job (mark/archive expired rows cleanly without recycling slugs) — add when storage growth warrants table hygiene

### Future Consideration (v2+)

Explicitly deferred beyond v1 (documented in `Failure Modes & Next Steps`):

- [ ] Authenticated multi-tenant API keys, quotas, teams, and billing — outside core single-service architecture scope
- [ ] Async click-event streaming (Kafka/Redpanda → ClickHouse) for referrer, country, browser/OS, bot filtering, and time-series rollups
- [ ] Active DNS-resolution pinning, egress proxy SSRF sandbox, and asynchronous malware/phishing reputation scanning
- [ ] Consistent-hashed DB sharding (Citus/Vitess), Redis Cluster, and multi-region active-active read replicas
- [ ] Custom branded domains (`(domain, slug)` uniqueness) and QR code rendering
- [ ] ID obfuscation (e.g., Feistel / Sqids permutation before Base62) if preventing sequential link enumeration matters

---

## Feature Prioritization Matrix

| Feature | User Value | Implementation Cost | Priority |
|---------|------------|---------------------|----------|
| `POST /api/v1/shorten` + Base62 Hi/Lo allocator | HIGH | MEDIUM | P1 |
| Strict URL validation + literal SSRF (incl. IPv6-mapped) | HIGH | MEDIUM | P1 |
| `custom_alias` regex + reserved-word collision list | HIGH | LOW | P1 |
| `ttl_seconds` expiration + `410 Gone` vs `404 Not Found` | HIGH | LOW | P1 |
| `GET /{short_code}` (`302` default, `?redirect=301|302`, `Cache-Control`) | HIGH | LOW | P1 |
| Redis Cache-Aside + expiry-capped TTL + negative cache + invalidation | HIGH | MEDIUM | P1 |
| Stampede protection (singleflight + Redis lock) + TTL jitter | HIGH | HIGH | P1 |
| Atomic Redis `INCR` + background flush + graceful shutdown flush | HIGH | MEDIUM | P1 |
| `GET /api/v1/stats/{short_code}` (cardinality-safe telemetry) | HIGH | LOW | P1 |
| PostgreSQL schema + migrations | HIGH | MEDIUM | P1 |
| Redis Lua rate limiting (`429`, `Retry-After`, `RateLimit-*`) | HIGH | MEDIUM | P1 |
| Nginx + 3 replicas + `GET /healthz` + `X-Replica-ID` | HIGH | MEDIUM | P1 |
| `X-Cache` + `X-Request-ID` + structured JSON logs | HIGH | LOW | P1 |
| RFC 9457 Problem Details error contract | MEDIUM | LOW | P1 |
| Automated unit/integration tests + `curl` script + docs | HIGH | MEDIUM | P1 |
| OpenAPI 3.1 examples & header docs | MEDIUM | LOW | P1 |
| Security response headers (`nosniff`, `noindex`, `Referrer-Policy`) | MEDIUM | LOW | P1 |
| `HEAD /{short_code}` (no click increment) | MEDIUM | LOW | P2 |
| Separate `GET /livez` probe | MEDIUM | LOW | P2 |
| Prometheus `GET /metrics` endpoint | MEDIUM | LOW | P2 |
| Load-test benchmark script (`k6`/`locust`) | HIGH | MEDIUM | P2 |
| Expired-row archival / housekeeping job | LOW | LOW | P2 |
| Auth / multi-tenancy / web dashboard / QR / custom domains | LOW (for v1 goal) | HIGH | P3 |
| Kafka + ClickHouse per-click analytics pipeline | MEDIUM | HIGH | P3 |
| DNS-pinning SSRF egress proxy / reputation scanning | MEDIUM | HIGH | P3 |
| Multi-region / Kubernetes / DB sharding | LOW (for v1 goal) | HIGH | P3 |

**Priority key:**
- P1: Must have for v1 launch (core requirements + differentiators aligned to `PROJECT.md`)
- P2: High-value follow-on for v1.x validation
- P3: Deferred to v2+ / documented in Failure Modes & Next Steps

---

## Competitor Feature Analysis

| Feature | Bitly API v4 | Shlink | Dub.co | Kutt v2 | Our Approach (v1) |
|---------|--------------|--------|--------|---------|-------------------|
| **Core shorten endpoint** | `POST /v4/shorten` + `POST /v4/bitlinks` (no bulk-create) | REST API + CLI | REST API + SDKs | `POST /api/v2/links` | `POST /api/v1/shorten` (`201` + `Location`, single URL per request) |
| **Auth / tenancy** | Bearer token (required) | API key (required) | Bearer token / OAuth (required) | `X-API-Key` (required) | **None** (intentionally out of scope; IP rate-limited) |
| **Custom aliases / slugs** | Custom back-half (`/v4/bitlinks`) | Custom slugs (incl. multi-segment) | Custom slugs + AI slug gen | `customurl` | Single-segment `custom_alias` (`^[A-Za-z0-9_-]{3,32}$`) |
| **Reserved words protection** | Managed platform blacklist | Proxy/routing separation | Built-in API-level blacklist | Internal conflict rejection | Explicit lowercase `RESERVED_SLUGS` set enforced on alias & allocator |
| **Link expiration / TTL** | Enterprise / campaign features | `validUntil` + `maxVisits` + CLI purge | `expiresAt` | `expire_in` duration | Optional `ttl_seconds` → `expires_at` → `410 Gone` |
| **Redirect status control** | Managed `301` | Configurable `301`/`302` | Platform-managed | Standard redirect | Default `302` (env) + `?redirect=301|302` override with explicit `Cache-Control` |
| **Click analytics** | `GET /v4/bitlinks/{bitlink}/clicks/summary` (`unit`/`units`) | Privacy-first visits, geo, referrer, bot filter | Real-time attribution, device, country, UTMs | Clicks, unique, referrer, browser, country | Aggregate durable DB + pending Redis delta + cache hit/miss counters (`GET /api/v1/stats/{short_code}`) |
| **Rate limiting** | Tiered monthly quotas | Instance/proxy level | Tiered API quotas | Instance-level | Distributed Redis Lua Token Bucket + IETF `RateLimit`/`RateLimit-Policy` + `Retry-After` |
| **Error contract** | JSON error payloads | RFC 7807 / Problem Details style | JSON error payloads | JSON error payloads | Strict **RFC 9457** `application/problem+json` |
| **Custom domains / QR / Passwords** | Yes (core SaaS) | Domains + QR | Domains + QR | Domains + `password` | **Excluded** in v1 (documented out of scope) |
| **Observability / Reference value** | Closed SaaS | Self-hosted app | SaaS + OSS Next.js | Self-hosted Node | OpenAPI 3.1 + `X-Cache`/`X-Replica-ID`/`X-Request-ID` + JSON logs + capacity math + `curl` proof script |

## Sources

- **RFC 9110 — HTTP Semantics** (Sections 15.3.2 `201 Created`, 15.4.2 `301`, 15.4.3 `302`, 15.5.5 `404`, 15.5.11 `410`): `https://www.rfc-editor.org/rfc/rfc9110` *(MEDIUM — cross-verified via websearch)*
- **RFC 9111 — HTTP Caching** (`Cache-Control: max-age`, `s-maxage`, `no-store`, heuristic freshness): `https://www.rfc-editor.org/rfc/rfc9111` *(MEDIUM — cross-verified via websearch)*
- **RFC 9457 — Problem Details for HTTP APIs** (obsoletes RFC 7807, July 2023): `https://www.rfc-editor.org/rfc/rfc9457` *(MEDIUM — cross-verified via websearch)*
- **IETF `draft-ietf-httpapi-ratelimit-headers`** (draft-12, November 20, 2026 — RFC 9651 structured fields `RateLimit-Policy` & `RateLimit`): `https://datatracker.ietf.org/doc/draft-ietf-httpapi-ratelimit-headers/` *(MEDIUM — cross-verified via websearch)*
- **OWASP Server-Side Request Forgery Prevention Cheat Sheet** (IPv4/IPv6/ULA/link-local/NAT64/IPv4-mapped `::ffff:0:0/96` unmapping & DNS rebinding): `https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html` *(MEDIUM — cross-verified via websearch)*
- **Bitly API v4 documentation** (`POST /v4/shorten`, `POST /v4/bitlinks`, `GET /v4/bitlinks/{bitlink}/clicks/summary`, no bulk-create): `https://dev.bitly.com/` *(MEDIUM — websearch summary)*
- **Shlink documentation** (custom slugs, `validUntil`, `maxVisits`, privacy-first stats, bot filtering): `https://shlink.io/documentation/` *(MEDIUM — websearch summary)*
- **Dub.co documentation** (custom slugs, API reserved words, `expiresAt`, link attribution): `https://dub.co/docs` *(MEDIUM — websearch summary)*
- **Kutt v2 API** (`POST /api/v2/links`, `customurl`, `expire_in`, `password`, stats): `https://kutt.it/` *(MEDIUM — websearch summary)*
- **Redis Rate Limiting Glossary & Stampede Mitigation** (Sliding Window Counter, Token Bucket, GCRA, Lua atomicity, `SET NX PX`, TTL jitter, XFetch, negative caching): `https://redis.io/glossary/rate-limiting/` *(MEDIUM — cross-verified via websearch)*

---
*Feature research for: High-Traffic URL Shortener (API-first reference architecture)*
*Researched: 2026-12-25*
