# High-Traffic URL Shortener

## What This Is

A production-grade, Bitly-style URL shortener built with Python + FastAPI, PostgreSQL, Redis, and Nginx, packaged as a clean, runnable multi-replica local stack via Docker Compose. It serves backend engineers and system-design architects as both a working high-traffic service and an explicit reference implementation covering distributed ID generation, caching, load balancing, observability, and capacity planning for 1M+ users.

## Core Value

Sub-10ms, collision-free short-link creation and redirection across multiple horizontally scaled API replicas, backed by durable persistence and resilient caching — even under bursts, hot keys, and cache-penetration traffic.

## Requirements

### Validated

(None yet — ship to validate)

### Active

- [ ] `POST /api/v1/shorten` validates `long_url` (`http`/`https`, hostname syntax, blocks localhost/loopback/private RFC1918/link-local IPs with an env toggle for tests), accepts optional `custom_alias` and `ttl_seconds`, generates collision-resistant Base62 short codes via a Redis-backed Hi/Lo range allocator, persists to PostgreSQL, and returns `201 Created` with short URL and metadata
- [ ] `GET /{short_code}` resolves via Cache-Aside Redis lookup with PostgreSQL fallback, defaults to `302 Found` (analytics-friendly) via env config with `?redirect=301|302` query override to demonstrate browser-cached vs analytics-friendly redirects, and returns `404 Not Found` for missing codes (with negative caching) or `410 Gone` for expired links
- [ ] `GET /api/v1/stats/{short_code}` returns click telemetry including total clicks (durable DB count + pending Redis delta), cache hit/miss counters, and creation/expiration timestamps
- [ ] Redis caching layer implements Cache-Aside with TTLs capped to link expiration, negative caching for missing codes (cache-penetration mitigation), and stampede/hot-key protection (e.g., per-key singleflight/lock with fallback + jittered TTLs)
- [ ] Redis atomic `INCR` records click counts and cache hit/miss telemetry on the hot path, with a periodic background flush task (and graceful shutdown flush) persisting deltas to PostgreSQL
- [ ] PostgreSQL schema migrations with `BIGINT` primary keys, `UNIQUE` constraints on short code and alias rules, indexes tailored for lookup and expiration cleanup, and documented write/read trade-offs vs NoSQL (DynamoDB/Cassandra)
- [ ] Nginx reverse proxy in `docker-compose.yml` load-balances across 3 FastAPI backend replicas with health checks, forwarded headers (`X-Forwarded-For`, `X-Real-IP`, `X-Forwarded-Proto`), and observable replica identity headers (`X-Replica-ID`)
- [ ] Rate limiting on `POST /api/v1/shorten`, structured JSON logging with request correlation IDs, graceful shutdown (draining requests, flushing click buffers, closing DB/Redis pools), and `GET /healthz` readiness/liveness endpoint
- [ ] Automated test suite (unit + integration tests) covering ID allocation/Base62, URL validation/SSRF blocking, shortening, redirects (`301`/`302`/`404`/`410`), negative caching, stats flushing, and rate limiting
- [ ] Complete system-design documentation and verification deliverables: architecture overview, ASCII write/read data-flow diagrams, directory tree, hash-map mental model vs distributed IDs, SQL vs NoSQL trade-offs, capacity estimation (1M+ users: QPS, storage/year, memory for top 20% hot links), Failure Modes & Next Steps (open redirects, DNS rebinding/SSRF, DB sharding, async click-event pipelines), and an executable `curl` verification script proving `201`, `301`/`302`, `404`, `410`, cache hits, rate limits, and load-balanced responses across replicas

### Out of Scope

- User authentication, accounts, teams, or multi-tenant billing — keeps focus on core high-traffic shortening, redirection, and distributed-systems patterns
- Web dashboard / frontend SPA — API-first reference architecture verified via automated tests and `curl`
- Full DNS-resolution SSRF sandbox / egress proxy or live reputation scanning — URL ingestion blocks schemes and literal private/loopback IPs; full DNS rebinding protection is documented in Failure Modes & Next Steps
- Multi-region deployment, Kubernetes manifests, or active database sharding — single-region Docker Compose stack locally; sharding and Kafka/ClickHouse async click pipelines are documented in Next Steps
- Custom domains and QR code generation — peripheral product features outside the core URL shortener architecture

## Context

- Empty greenfield repository (`url_shortener` with only `README.md`, `LICENSE`, an empty `Long` file, and `.agents/`).
- Runs locally via Docker Compose (`nginx` + 3 `api` replicas + `postgres` + `redis`).
- Design target: 1M+ users (high read-to-write ratio, e.g., 100:1 reads to writes), explicitly modeling the trade-off between single-node in-memory hash-map lookups (`O(1)` in RAM, non-shared, volatile) and distributed Redis + PostgreSQL + range-allocated Base62 IDs.
- Redirect behavior (`301` vs `302`) uses an env default (`302` analytics-friendly) plus `?redirect=301|302` query override so both modes can be verified easily side-by-side.
- URL safety check enforces `http`/`https`, valid hostname syntax, and literal loopback/RFC1918/link-local IP blocking, toggleable via env var for automated tests.

## Constraints

- **Tech stack**: Python 3.12+ / FastAPI (async), PostgreSQL, Redis, Nginx, Docker Compose — explicitly chosen for readability, strong async typing, and production-grade local reproducibility
- **ID Generation**: Redis-backed Hi/Lo range allocator + Base62 encoding — zero collisions across replicas, compact short codes, minimal Redis/DB round-trips on writes
- **Click Telemetry**: Redis atomic `INCR` on redirects + periodic background flush to PostgreSQL — preserves low-latency redirect hot path without synchronous DB write contention
- **Compatibility**: Must run cleanly with a single `docker compose up --build` locally, with automated tests runnable independently of or against the composed stack
- **Security**: Never allow non-`http`/`https` schemes (e.g., `javascript:`, `data:`, `file:`) or private/loopback literal targets by default on `/shorten`

## Key Decisions

| Decision | Rationale | Outcome |
|----------|-----------|---------|
| Python + FastAPI (async) | Clean async syntax, strong typing (Pydantic v2), readable and easy to extend for a reference architecture | — Pending |
| PostgreSQL primary DB (with NoSQL note) | Strong uniqueness constraints, ACID transactions, standard SQL DDL/indexing; DynamoDB/Cassandra trade-offs documented alongside | — Pending |
| Redis-backed Hi/Lo range allocator + Base62 | Zero collisions across multiple replicas, minimal contention (fetches ID block per replica, encodes locally), compact codes | — Pending |
| Redis atomic `INCR` + background flush to PostgreSQL | Keeps `GET /{short_code}` off the DB write path while persisting durable aggregate counts (plus shutdown flush) | — Pending |
| Default `302 Found` with `?redirect=301\|302` override | Preserves click analytics by default while making `301` browser-caching vs `302` behavior easy to demonstrate | — Pending |
| Strict `http`/`https` + private/loopback IP block (env toggleable) | Prevents obvious XSS/open-scheme/SSRF abuse on ingestion while keeping local test harnesses practical | — Pending |
| Nginx in front of 3 API replicas | Demonstrates real L7 load balancing, health checks, forwarded headers, and cache/ID-allocator coordination across processes | — Pending |
| Automated tests + docs + `curl` verification script | Proves end-to-end correctness of every HTTP status code, caching behavior, rate limiting, and replica distribution | — Pending |

## Evolution

This document evolves at phase transitions and milestone boundaries.

**After each phase transition** (via `/gsd-transition`):
1. Requirements invalidated? → Move to Out of Scope with reason
2. Requirements validated? → Move to Validated with phase reference
3. New requirements emerged? → Add to Active
4. Decisions to log? → Add to Key Decisions
5. "What This Is" still accurate? → Update if drifted

**After each milestone** (via `/gsd-complete-milestone`):
1. Full review of all sections
2. Core Value check — still the right priority?
3. Audit Out of Scope — reasons still valid?
4. Update Context with current state

---
*Last updated: 2026-12-25 after initialization*
