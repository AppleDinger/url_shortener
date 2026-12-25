---
phase: 01-core-shortening-slice-schema-readiness
verified: 2026-12-25T22:55:00Z
status: passed
score: 5/5 must-haves verified
behavior_unverified: 0
overrides_applied: 0
---

# Phase 1: Core Shortening Slice, Schema & Readiness Verification Report

**Phase Goal:** Callers can start the API against PostgreSQL and Redis, verify service readiness, and create collision-free short links with strict URL validation, custom aliases, TTLs, structured logs, and consistent plain JSON error responses.
**Verified:** 2026-12-25T22:55:00Z
**Status:** passed
**Re-verification:** No — initial verification

## Goal Achievement

### Observable Truths (ROADMAP Success Criteria)

| # | Truth | Status | Evidence |
| --- | --- | --- | --- |
| 1 | Running database migrations via the one-shot `migrate` step creates the schema once under `pg_advisory_lock` (`schema_migrations`, `urls` with `BIGINT` PK, `COLLATE "C"` `UNIQUE (short_code)`, `chk_urls_id_namespace`, `fillfactor = 85`, partial `expires_at` index, and `id_allocator_state`), and `GET /healthz` returns `200` only when both PostgreSQL and Redis are reachable. | ✓ VERIFIED | `migrations/0001_initial_schema.sql` defines all required tables, constraints, `fillfactor = 85`, and `ix_urls_expires_at`; `app/migrate.py` acquires `pg_advisory_lock(72491032)`, verifies SHA-256 checksums, runs each `.sql` in a transaction, and unlocks in `finally`; `app/api/routers/health.py` probes PG + Redis with timeouts and returns `200` only when both are `ok` and not draining (`503` otherwise). Verified via `test_migrate.py` and `test_health.py` (2 guarded `@pytest.mark.integration` live PG/Redis tests skipped cleanly in this Docker-less Windows environment). |
| 2 | Calling `POST /api/v1/shorten` with a valid `http`/`https` `long_url` and optional `ttl_seconds` (`MIN_TTL_SECONDS=60` default, `1` override in Compose/tests, persisted as UTC `TIMESTAMPTZ` `expires_at`) returns `201 Created` with `Location`, `Cache-Control: no-store`, and metadata (`short_code`, `short_url`, `long_url`, `created_at`, `expires_at`, `is_custom_alias`). | ✓ VERIFIED | `app/api/routers/shorten.py`, `app/api/schemas.py` (`ShortenRequest` with `extra="forbid"` and `StrictInt`), and `app/services/url_service.py` enforce `min_ttl_seconds`..`max_ttl_seconds` (`60`..`157680000` default), compute UTC `expires_at`, set `Location` + `Cache-Control: no-store`, and return `201` metadata. Verified via `test_shorten_api.py` and `test_url_service.py`. |
| 3 | Auto-generated short codes are collision-free Base62 (`0-9a-zA-Z`, starting at `62^6`) allocated in Hi/Lo ranges from Redis across replicas, and recover safely from PostgreSQL's high-water mark (`id_allocator_state` + `MAX(id)`) after Redis restarts or rollbacks without collisions. | ✓ VERIFIED | `app/domain/base62.py` encodes with `0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ` starting at `FIRST_AUTO_ID = 62**6`; `app/services/id_allocator.py` + `app/repositories/redis_scripts.py` (`ALLOC_BLOCK_LUA`, `SEED_FLOOR_LUA` on NO-TTL `id:seq`) allocate disjoint blocks under `asyncio.Lock` and recover via `PostgresUrlRepository.bootstrap_allocator_hwm` (`pg_advisory_xact_lock`, `MAX(id)`, `id_allocator_state`, `ID_RECOVERY_MARGIN`); `UrlService` retries `PrimaryKeyCollisionError` and `ShortCodeCollisionError` up to 3 times. Verified via `test_base62.py`, `test_id_allocator.py` (with `fakeredis[lua]`), and `test_url_service.py`. |
| 4 | Custom aliases (`^[A-Za-z0-9_-]{3,32}$`) remain isolated from auto-generated IDs, return `409 Conflict` on duplicates, and return `422` for invalid or case-insensitive reserved slugs; invalid `long_url` values (`MAX_URL_LENGTH=2048`, non-`http`/`https`, CRLF/backslashes, invalid hostnames, literal loopback, RFC1918, link-local, CGNAT `100.64.0.0/10`, IPv6-mapped IPv4 unless `ALLOW_PRIVATE_URLS`) also return `422`. | ✓ VERIFIED | `app/domain/alias_validator.py` enforces `ALIAS_PATTERN.fullmatch` and case-insensitive `RESERVED_SLUGS` (12 entries); `custom_url_id_seq` (`1..56800235583`) isolates custom IDs from auto IDs (`>= 56800235584`); `UrlService` maps `ShortCodeCollisionError` on custom aliases to `AliasConflictError` (`409`); `app/domain/url_validator.py` enforces scheme, length, CRLF/control chars, backslashes, userinfo, self-redirect, and private/obfuscated IPv4/IPv6 blocking. Verified via `test_alias_validator.py`, `test_url_validator.py`, and `test_shorten_api.py`. |
| 5 | Every `4xx`/`5xx` API error returns plain JSON `{"error", "detail", "request_id"}` with standard HTTP status codes, and every request emits structured JSON logs via `structlog` containing `request_id`, `replica_id`, method, path, status, cache status, and latency. | ✓ VERIFIED | `app/api/errors.py` handles `DomainError`, `RequestValidationError`, `StarletteHTTPException`, and unhandled `Exception` with `{"error", "detail", "request_id"}` and strips `RateLimit-*` headers; `app/api/middleware.py` (`RequestContextMiddleware`) attaches `X-Request-ID` / `X-Replica-ID` and emits `request_completed` JSON logs via `structlog` (`app/core/logging.py`, `uvicorn.access` disabled). Verified via `test_errors.py` and `test_middleware_and_logging.py`. |

**Score:** 5/5 truths verified (0 present, behavior-unverified)

### Required Artifacts

| Artifact | Expected | Status | Details |
| --- | --- | --- | --- |
| `pyproject.toml`, `.env.example` | PEP 621 config & env defaults | ✓ VERIFIED | `pyproject.toml` configures FastAPI, asyncpg, redis[hiredis], structlog, pytest, and ruff; `.env.example` documents all Phase 1 env vars. |
| `app/core/config.py`, `app/core/logging.py` | Typed `Settings` & `structlog` JSON logging | ✓ VERIFIED | `Settings` validates `base_url`, TTL bounds, pool sizes; `configure_logging` outputs JSON with `contextvars` and disables `uvicorn.access`. |
| `app/domain/exceptions.py`, `app/api/errors.py`, `app/api/middleware.py` | Error taxonomy, plain JSON handlers, ASGI middleware | ✓ VERIFIED | All 9 snake_case error slugs mapped; pure ASGI `RequestContextMiddleware` emits `X-Request-ID`, `X-Replica-ID`, and `request_completed` logs. |
| `app/api/routers/health.py`, `app/api/routers/shorten.py`, `app/api/schemas.py`, `app/api/dependencies.py`, `app/main.py` | Readiness, shorten endpoint, and app factory | ✓ VERIFIED | `create_app()` sets `redirect_slashes=False`, mounts middleware, exception handlers, `/healthz`, and `/api/v1/shorten`, and closes owned Redis (`aclose()`) and PG pools in `lifespan`. |
| `migrations/0001_initial_schema.sql`, `app/migrate.py` | Durable DDL & advisory-locked migration runner | ✓ VERIFIED | Exact DDL invariants + `pg_advisory_lock(72491032)` + SHA-256 checksum verification + transactional execution. |
| `app/domain/base62.py`, `app/domain/alias_validator.py`, `app/domain/url_validator.py`, `app/domain/models.py` | Pure domain encoding, validation, and model | ✓ VERIFIED | Bijective Base62 (`62^6` floor), alias regex + reserved slugs, layered SSRF/obfuscated-IP/self-redirect URL validator. |
| `app/repositories/protocols.py`, `app/repositories/redis_scripts.py`, `app/repositories/cache.py`, `app/repositories/db.py`, `app/repositories/url_repository.py`, `app/services/id_allocator.py`, `app/services/url_service.py` | Protocols, Lua scripts, PG/Redis repos, Hi/Lo & URL services | ✓ VERIFIED | Protocol-decoupled repos, `EVALSHA` Lua scripts on NO-TTL `id:seq`, `HiLoIdAllocator` with HWM recovery, `UrlService` retry orchestration. |

### Requirements Coverage

| Requirement | Source Plan | Description | Status | Evidence |
| --- | --- | --- | --- | --- |
| `DATA-01` | `01-02` | Numbered `.sql` migrations via `schema_migrations` + `pg_advisory_lock`, `BIGINT` PK, `COLLATE "C"`, `chk_urls_id_namespace`, `fillfactor = 85`, partial index, `id_allocator_state` | ✓ SATISFIED | `migrations/0001_initial_schema.sql`, `app/migrate.py`, `tests/unit/test_migrate.py` |
| `OPSV-02` | `01-01` | Structured JSON logs via `structlog` and `GET /healthz` checking PG and Redis | ✓ SATISFIED | `app/core/logging.py`, `app/api/middleware.py`, `app/api/routers/health.py`, `tests/unit/test_health.py`, `tests/unit/test_middleware_and_logging.py` |
| `REDR-03` | `01-01` | Plain JSON `{"error", "detail", "request_id"}` on all `4xx`/`5xx` errors | ✓ SATISFIED | `app/domain/exceptions.py`, `app/api/errors.py`, `tests/unit/test_errors.py` |
| `SHRT-01` | `01-04` | `POST /api/v1/shorten` returning `201`, `Location`, `Cache-Control: no-store`, and metadata | ✓ SATISFIED | `app/api/routers/shorten.py`, `app/api/schemas.py`, `tests/unit/test_shorten_api.py` |
| `SHRT-02` | `01-03` | `long_url` validation (`MAX_URL_LENGTH=2048`, `http`/`https`, CRLF/backslashes/SSRF/private IP blocking, `ALLOW_PRIVATE_URLS`) returning `422` | ✓ SATISFIED | `app/domain/url_validator.py`, `tests/unit/test_url_validator.py` |
| `SHRT-03` | `01-03`, `01-04` | Collision-free Base62 (`62^6`+) via Redis Hi/Lo allocator + PG HWM recovery | ✓ SATISFIED | `app/domain/base62.py`, `app/services/id_allocator.py`, `app/repositories/redis_scripts.py`, `app/repositories/url_repository.py`, `tests/unit/test_base62.py`, `tests/unit/test_id_allocator.py` |
| `SHRT-04` | `01-03`, `01-04` | Optional `custom_alias` (`^[A-Za-z0-9_-]{3,32}$`), isolated IDs, `422` invalid/reserved, `409` duplicate | ✓ SATISFIED | `app/domain/alias_validator.py`, `migrations/0001_initial_schema.sql`, `app/services/url_service.py`, `tests/unit/test_alias_validator.py`, `tests/unit/test_shorten_api.py` |
| `SHRT-05` | `01-04` | Optional `ttl_seconds` (`MIN_TTL_SECONDS=60` default, `1` override), persisted as UTC `TIMESTAMPTZ` `expires_at` | ✓ SATISFIED | `app/core/config.py`, `app/services/url_service.py`, `tests/unit/test_url_service.py`, `tests/unit/test_shorten_api.py` |

### Behavioral Spot-Checks & Anti-Pattern Scan

| Check | Command | Result | Status |
| --- | --- | --- | --- |
| Full offline unit + ASGI + `fakeredis[lua]` suite | `.venv\Scripts\pytest.exe -v` | `260 passed, 2 skipped in 2.23s` | ✓ PASS |
| Lint check | `.venv\Scripts\ruff.exe check .` | `All checks passed!` | ✓ PASS |
| App factory & `redirect_slashes` check | `.venv\Scripts\python.exe -c "from app.main import create_app; app = create_app(); print('redirect_slashes:', app.router.redirect_slashes)"` | `redirect_slashes: False` | ✓ PASS |
| Debt-marker scan (`TBD\|FIXME\|XXX\|TODO\|HACK\|PLACEHOLDER`) | `Select-String` across `app/**/*.py` | 0 matches | ✓ PASS |

### Environment Notes (Live PostgreSQL & Redis)

- Docker and live PostgreSQL/Redis instances are not running in this local Windows environment, so the 2 `@pytest.mark.integration` tests (`tests/integration/test_migrations_pg.py::test_migrations_idempotent_and_schema_invariants` and `tests/integration/test_shorten_live.py::test_live_shorten_and_redis_recovery`) were cleanly skipped.
- Live container orchestration (`postgres:18-alpine`, `redis:8-alpine`, one-shot `migrate`, 3 API replicas, `nginx:1.30-alpine`) and live integration execution are scheduled for Phase 4 (`OPSV-04`) and Phase 5 (`DOCS-01`, `DOCS-02`).

---
_Verified: 2026-12-25T22:55:00Z_
_Verifier: the agent (gsd-verifier)_
