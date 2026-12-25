# Stack Research

**Domain:** High-traffic async URL shortener (Python + FastAPI, PostgreSQL, Redis, Nginx, Docker Compose)
**Researched:** 2026-12-25
**Confidence:** MEDIUM *(cross-checked via built-in web search against PyPI, GitHub releases, vendor sites, and Docker Hub; Context7/direct PyPI API were unavailable, so `gsd_run query classify-confidence --provider websearch --verified` assigns `MEDIUM` to cross-checked findings and `LOW` to single-mirror entries. Lock exact transitive pins via `uv.lock` at scaffold time.)*

## Recommended Stack

### Core Technologies

| Technology | Version | Purpose | Why Recommended | Confidence |
|------------|---------|---------|-----------------|------------|
| Python | `3.13` (`python:3.13-slim-trixie`) | Async runtime | Satisfies `Python 3.12+` constraint, security-supported until October 2029 (PEP 719), and has mature prebuilt `manylinux` wheels for `asyncpg`, `uvloop`, `hiredis`, `httptools`, and `pydantic-core`—avoiding source-build fallbacks seen on bleeding-edge 3.14/3.15 or Alpine `musllinux`. | MEDIUM |
| FastAPI | `0.168.4` | Async HTTP API framework | Released Dec 21, 2026 (requires Python >=3.11). Minimal overhead on Starlette ASGI routing, first-class `Annotated` and `@asynccontextmanager` lifespan dependencies (added in 0.166–0.168), native Pydantic v2 validation, and auto-generated OpenAPI docs. Install lean `fastapi` (not `fastapi[standard]`) to keep dependencies explicit. | MEDIUM |
| Pydantic | `2.14.4` | Request/response validation & URL parsing | Rust-backed `pydantic-core` validation for `POST /api/v1/shorten` payloads, aliases, TTL bounds, and response schemas. Note: pair with explicit SSRF/private-IP checks (`urllib.parse` + `ipaddress`) rather than relying solely on `HttpUrl` (see pitfalls note below). | MEDIUM |
| `pydantic-settings` | `2.16.4` | Typed env config | Released Dec 3, 2026 (requires `pydantic>=2.7.0`, Python >=3.11). Validates all runtime settings (DB DSN, Redis URL, Hi/Lo batch size, default `301`/`302` mode, SSRF block toggle, rate-limit thresholds, `X-Replica-ID`) at startup with fail-fast errors. | MEDIUM |
| Uvicorn | `0.58.0` (`uvicorn[standard]`) | ASGI server (1 process per replica container) | Released Dec 16, 2026. `[standard]` pulls in `uvloop` (`0.24.0`) and `httptools` (`0.9.0`, LOW single-mirror check) on Linux for high-RPS event loop and C HTTP parsing. `0.57.0` added `--timeout-lame-duck <seconds>`, keeping listeners open during shutdown while Nginx drains traffic—directly supporting zero-drop graceful shutdown. | MEDIUM |
| `asyncpg` | `0.32.0` | Async PostgreSQL driver + pool | Fastest Python async PostgreSQL driver for point lookups and parameterized writes: Cython/C binary protocol, built-in `asyncpg.create_pool`, automatic prepared-statement caching, zero ORM overhead. Best match for a 1–2 table reference architecture with hand-tuned SQL DDL. See full driver comparison below. | MEDIUM |
| `redis` (`redis-py`) | `8.2.1` (`redis[hiredis]`) | Async Redis client (`redis.asyncio`) | Official async client with connection pooling, pipelines, and Lua script execution (`EVALSHA` / `register_script`). `redis-py 8.x` defaults to RESP3 via `HELLO` (with RESP2 fallback). Pairing the `[hiredis]` extra installs `hiredis==3.5.0` (bundled C `hiredis` v1.5.0, Python >=3.9) for significantly faster RESP parsing under high concurrency. | MEDIUM |
| Plain SQL + async runner | `migrations/*.sql` + `schema_migrations` table | Database schema migrations | Raw `asyncpg` has no ORM metadata, so Alembic loses `--autogenerate`. Numbered SQL files show exact PostgreSQL `BIGINT` PK, `UNIQUE` constraints, and partial/B-tree indexes directly for system-design clarity, run transactionally with `pg_advisory_lock` from a one-shot migrate service before replicas start. | MEDIUM |

### Supporting Libraries

| Library | Version | Purpose | When to Use | Confidence |
|---------|---------|---------|-------------|------------|
| `hiredis` | `3.5.0` | C-accelerated RESP parser | Always install via `redis[hiredis]` in production API images so `redis.asyncio` uses the C parser instead of pure-Python parsing. | MEDIUM |
| `structlog` | `26.1.0` | Structured JSON logging | Always. Native `structlog.contextvars` (`merge_contextvars`, `bind_contextvars`, `clear_contextvars`) propagates `request_id` and `replica_id` across `await` boundaries and background click-flush tasks without manual record mutation. Disable `uvicorn.access` and emit unified JSON access logs from pure ASGI middleware. | MEDIUM |
| `orjson` | `3.13.0` | Fast JSON serializer *(optional)* | Only if log volume or JSON endpoint throughput becomes CPU-bound; pass `serializer=orjson.dumps` to `structlog.processors.JSONRenderer`. Note `GET /{short_code}` returns empty-body `301`/`302` responses, so stdlib `json` is sufficient initially. | LOW |
| Pure ASGI middleware (stdlib `contextvars` + `uuid`) | Built-in | `X-Request-ID`, `X-Replica-ID`, access log timing | Always. Avoids `@app.middleware("http")` / Starlette `BaseHTTPMiddleware` per-request overhead and body buffering on the hot redirect path. | MEDIUM |
| Redis Lua scripts (via `redis.asyncio`) | Built-in | Atomic rate limiting, Hi/Lo safety, click delta drain, singleflight lock release | Always. Keeps `POST /api/v1/shorten` rate limits shared across all 3 replicas with zero third-party limiter fragility, and makes click-flush read-and-reset + lock release (`DEL` only on matching token) strictly race-free. | MEDIUM |
| `asgi-correlation-id` | `5.0.1` | Prebuilt correlation-ID ASGI middleware *(optional)* | Use only if you prefer a packaged middleware over ~15–25 lines of custom pure ASGI middleware (still compatible with `structlog.contextvars`). | MEDIUM |

### Docker Base Images

| Image | Recommended Tag | Alternative Tag | Why Recommended | Confidence |
|-------|----------------|-----------------|-----------------|------------|
| API (Python) | `python:3.13-slim-trixie` | `python:3.13-slim-bookworm` | Debian Trixie (`glibc`) guarantees `manylinux` wheels for `asyncpg`, `uvloop`, `httptools`, `hiredis`, and `pydantic-core` with no compiler toolchain needed and fast CI builds. Pin the Debian codename so upstream base updates stay reproducible. | MEDIUM |
| PostgreSQL | `postgres:18-alpine` (pin `18.7-alpine`) | `postgres:17-alpine` / `postgres:19.0-alpine` | `18.7` is the battle-tested current minor of PG 18. PG `19.0` shipped Nov 19, 2026 (~5 weeks prior to research) — avoid a `.0` major release as default for a production reference stack until early patches bake. Alpine PG 15+ includes native ICU collation support (note `musl` locale caveat if changing collations). | MEDIUM |
| Redis | `redis:8-alpine` (pin `8.12-alpine`) | `redis:7.4-alpine` / `valkey/valkey:9.2-alpine` | Matches `PROJECT.md` explicitly and tracks Redis 8.12 (Nov 2026), which includes RESP3, `INCREX`, compact hashes, and performance improvements. **License note:** Redis 8 is tri-licensed (`AGPLv3` / `RSALv2` / `SSPLv1`); Redis 7.4 is `RSALv2` / `SSPLv1`. Use `valkey/valkey:9.2-alpine` (BSD-3-Clause) if permissive open-source licensing is mandated. | MEDIUM |
| Nginx | `nginx:1.30-alpine` (pin `1.30.9-alpine` / `stable-alpine`) | `nginx:1.31-alpine` (`mainline-alpine`, `1.31.11`) | Official stable branch (`1.30.9`) minimizes unexpected behavioral churn for L7 load balancing, upstream keepalive, `X-Forwarded-*` headers, and passive health checks in Docker Compose. | MEDIUM |

### Development Tools

| Tool | Version | Purpose | Notes | Confidence |
|------|---------|---------|-------|------------|
| `uv` | `0.13.x–0.14.x` *(pin exact tag at scaffold)* | Package/lockfile manager & Docker builder | Replaces `pip`, `venv`, and `pip-tools` with deterministic `uv.lock` and dramatically faster cached Docker builds (`COPY pyproject.toml uv.lock` + `uv sync --frozen --no-dev`). Verify exact latest patch tag on `ghcr.io/astral-sh/uv` when writing the Dockerfile. | LOW |
| `pytest` | `9.2.0` | Test runner | Standard Python test framework for unit (Base62, Hi/Lo, URL/SSRF rules) and integration suites. | MEDIUM |
| `pytest-asyncio` | `1.5.0` | Async test & fixture support | Released Nov 12, 2026 (requires `pytest>=8.4.0`). Set `asyncio_mode = "auto"` and align `asyncio_default_fixture_loop_scope` / `asyncio_default_test_loop_scope` (e.g., `"session"` when sharing an `asyncpg` pool or `AsyncClient`) to prevent `1.x` closed-loop errors. | MEDIUM |
| `httpx` | `0.29.0` | Async HTTP client for API tests | Requires Python >=3.10. Use `AsyncClient(transport=ASGITransport(app=app), base_url="http://test")` for in-process tests and `AsyncClient(base_url="http://localhost:8080")` against the live Nginx + Compose stack (`follow_redirects=False` to assert `301`/`302` and `Location`!). | MEDIUM |
| `asgi-lifespan` | `2.1.0` | Runs FastAPI `lifespan` in `httpx` tests | Required for in-process `ASGITransport` integration tests because `httpx.ASGITransport` does **not** trigger ASGI `lifespan.startup`/`lifespan.shutdown` events (needed to initialize DB/Redis pools and test shutdown click flush). | LOW |
| `fakeredis` | `2.42.0` | In-memory Redis mock for unit tests | Compatible with `redis-py 8.x` and RESP3 (`HELLO 3` via `TcpFakeServer` / `setresp(3)`). Use **only** for fast unit tests; run integration tests against real `redis:8-alpine` so Lua scripts and exact Redis timing behave identically to production. | MEDIUM |
| `ruff` | `0.17.8` | Linter + formatter | Single Rust binary replacing `flake8`, `black`, `isort`, and `pyupgrade`. Configure `target-version = "py313"` and enable `ASYNC`, `B`, `E`, `F`, `I`, `S` (Bandit security checks), `UP` rules. | MEDIUM |
| `mypy` | `2.5.0` | Static type checker *(optional)* | Released Dec 16, 2026. Useful for enforcing strict typing across `asyncpg` records, Pydantic models, and Redis client helpers (`strict = true` on `app/`). | MEDIUM |

## Async PostgreSQL Driver Decision

**Recommendation: Use `asyncpg==0.32.0` directly (no ORM).**

| Driver / Layer | Point-Read Speed | Bulk Write Speed | Abstraction Overhead | Schema / Migration Fit | Verdict |
|----------------|------------------|------------------|----------------------|------------------------|---------|
| **`asyncpg` direct (`0.32.0`)** | **Highest** (binary protocol, Cython, prepared-statement cache) | Fast (multi-row `INSERT` / `unnest` batch `UPDATE`) | **Lowest** — raw SQL + `asyncpg.Record` | Pair with numbered `.sql` files + `schema_migrations` | **RECOMMENDED** — ideal for 1–2 tables (`urls`), maximum redirect-fallback throughput, crystal-clear SQL DDL for a system-design reference. |
| **SQLAlchemy `2.1.10` async + `asyncpg`** | ~2× slower (Core) to significantly slower (ORM hydration) | ~1.3× slower (Core) / lower (ORM) | Moderate (Core) to High (ORM `AsyncSession`, identity map, greenlet bridge) | Unlocks `alembic --autogenerate` | Use only if domain expands to complex multi-entity relational CRUD where ORM maintainability outweighs hot-path overhead. |
| **`psycopg[binary,pool]` (`3.3.11` / `psycopg-c 3.3.10` / `psycopg-pool 3.3.4`)** | High, but trails `asyncpg` on heavy concurrent `SELECT`s | **Highest** via PostgreSQL `COPY` + strong pipeline mode | Low (DB-API 2.0 compliant, sync + async unified) | Same manual SQL or Alembic SQL mode | Use only if codebase mixes sync + async workers on one driver or performs massive streaming `COPY` ingests. |

**Why direct `asyncpg` wins specifically for this URL shortener:**
1. The entire relational surface is ~4 explicit SQL queries: insert short link (`INSERT ... ON CONFLICT DO NOTHING` / unique violation handling for custom aliases), fetch by `short_code`, batched click flush (`UPDATE urls AS u SET click_count = u.click_count + v.delta FROM unnest($1::text[], $2::bigint[]) AS v(short_code, delta) WHERE u.short_code = v.short_code`), and indexed expiration cleanup.
2. Keeping SQL explicit lets backend engineers read the exact `BIGINT` PK, `UNIQUE` constraints, and partial indexes directly without fighting SQLAlchemy `AsyncSession` lazy-loading/greenlet quirks.
3. Parameterized `$1, $2` positional placeholders prevent SQL injection natively while maintaining peak driver performance.

## Database Choice: PostgreSQL vs NoSQL (DynamoDB / Cassandra)

**Default: PostgreSQL (`postgres:18-alpine`).** This directly aligns with `PROJECT.md`: the service is a single-region reference architecture packaged in Docker Compose, where strong uniqueness guarantees for custom aliases and zero-ops local reproducibility matter most.

| Dimension | PostgreSQL (Chosen) | Amazon DynamoDB | Apache Cassandra |
|-----------|---------------------|-----------------|------------------|
| **Uniqueness & custom aliases** | Native ACID `UNIQUE` constraints and `INSERT ... ON CONFLICT` — trivial, exact, zero coordination overhead. | Strong via conditional writes (`attribute_not_exists(short_code)`) — works well, retry on collision. | Eventual consistency (last-write-wins) by default; strict uniqueness requires **Lightweight Transactions (Paxos LWT)** with high latency cost. |
| **Expiration / TTL** | No native row TTL. Enforce `expires_at > NOW()` on read (`410 Gone` semantics!) plus indexed background batch `DELETE` to bound bloat. | Native background TTL attribute (free deletes, typically within 48h — still check `expires_at` on read for exact `410`). | Native `USING TTL <sec>` — watch out for **tombstone bloat** degrading read latency on heavy churn. |
| **Hot partitions / viral links** | Single row lock/CPU contention on viral miss bursts; mitigated by Redis Cache-Aside + singleflight + read replicas. | Per-partition throughput caps (single hot key can throttle); mitigated by Redis/DAX caching layer. | Consistent hashing puts a viral key on specific replica nodes, pinning their CPU; mitigated by Redis/row caching. |
| **1M+ user scale path** | Vertical primary + read replicas handles tens of thousands of QPS easily with Redis absorbing ~80–95%+ of reads; document hash-sharding by `short_code` as next step. | Managed serverless horizontal scaling with zero ops (best cloud-native alternative if AWS-locked and no relational joins needed). | Self-managed/managed multi-region ring for extreme sustained write volume when sacrificing ad-hoc queries & strict alias transactions is acceptable. |
| **Local Docker Compose DX** | Single small Alpine container, standard SQL DDL, instant CI reproducibility. | Requires `dynamodb-local` emulator (diverges on throttling/TTL/IAM). | Heavy JVM footprint (multi-GB RAM just for a local multi-node cluster). |

*Note on `410 Gone` requirement:* Even on DynamoDB or Cassandra, native TTL deletion is asynchronous (not instantaneous to the second), so exact `410 Gone` semantics still rely on storing `expires_at` and checking expiration at read time (and capping Redis cache TTL to `expires_at - now`). PostgreSQL's lack of auto-TTL is therefore less of a drawback here because expired records must be retained long enough (or explicitly distinguishable) to return `410` rather than `404` when required.

## Installation

### Recommended `pyproject.toml` dependencies (exact pins from research)

```toml
[project]
name = "url-shortener"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = [
    "fastapi==0.168.4",
    "pydantic==2.14.4",
    "pydantic-settings==2.16.4",
    "uvicorn[standard]==0.58.0",
    "asyncpg==0.32.0",
    "redis[hiredis]==8.2.1",
    "structlog==26.1.0",
]

[dependency-groups]
dev = [
    "pytest==9.2.0",
    "pytest-asyncio==1.5.0",
    "httpx==0.29.0",
    "asgi-lifespan==2.1.0",
    "fakeredis==2.42.0",
    "ruff==0.17.8",
    "mypy==2.5.0",
]
```

### Commands

```bash
# Core + Dev with uv (recommended — generates deterministic uv.lock)
uv add "fastapi==0.168.4" "pydantic==2.14.4" "pydantic-settings==2.16.4" \
       "uvicorn[standard]==0.58.0" "asyncpg==0.32.0" "redis[hiredis]==8.2.1" \
       "structlog==26.1.0"

uv add --dev "pytest==9.2.0" "pytest-asyncio==1.5.0" "httpx==0.29.0" \
             "asgi-lifespan==2.1.0" "fakeredis==2.42.0" "ruff==0.17.8" "mypy==2.5.0"

# Production Docker stage
uv sync --frozen --no-dev --no-install-project
```

```bash
# Equivalent pip commands (if uv is not installed locally)
pip install "fastapi==0.168.4" "pydantic==2.14.4" "pydantic-settings==2.16.4" \
            "uvicorn[standard]==0.58.0" "asyncpg==0.32.0" "redis[hiredis]==8.2.1" \
            "structlog==26.1.0"

pip install "pytest==9.2.0" "pytest-asyncio==1.5.0" "httpx==0.29.0" \
            "asgi-lifespan==2.1.0" "fakeredis==2.42.0" "ruff==0.17.8" "mypy==2.5.0"
```

## Alternatives Considered

| Recommended | Alternative | When to Use Alternative |
|-------------|-------------|-------------------------|
| Direct `asyncpg` (`0.32.0`) | `SQLAlchemy` `2.1.10` async + `asyncpg` | Multi-table relational domain with frequent schema diffs where ORM unit-of-work and Alembic `--autogenerate` outweigh ~1.3×–2×+ query overhead. |
| Direct `asyncpg` (`0.32.0`) | `psycopg[binary,pool]` (`3.3.11`) | Unified sync + async database codebases, strict DB-API 2.0 compliance, or heavy PostgreSQL `COPY` streaming ingests. |
| Plain `.sql` + async runner (`pg_advisory_lock`) | `alembic` (`1.20.1`) | Already using SQLAlchemy 2.0+/2.1 models (`--autogenerate`). *(Alembic 1.20+ dropped SQLAlchemy 1.4.)* |
| Plain `.sql` + async runner | `dbmate` (`2.39.0`, LOW) | Polyglot services preferring a standalone Go migration CLI container with zero Python migration code. |
| `structlog` (`26.1.0`) | `python-json-logger` (`4.2.0`) | Simple stdlib-only logging where teams do not want a processor pipeline or native `contextvars` binding. |
| Single Uvicorn process per replica container | `uvicorn --workers N` | Single-container VPS deployment without Compose/Kubernetes horizontal replicas. |
| Single Uvicorn process per replica container | `gunicorn` (`27.0.1`) + `uvicorn-worker` (`0.4.0`) | Legacy deployments requiring Gunicorn-specific hooks/timeouts or existing operational tooling. |
| Custom Redis Lua rate limiter | `slowapi` (`0.1.10`) or `fastapi-limiter` (`0.2.0`) | Quick single-service prototype accepting third-party maintenance risk; avoid for a reference architecture demonstrating multi-replica atomic limiting. |
| `redis:8-alpine` | `valkey/valkey:9.2-alpine` | Strict requirement for permissive BSD-3-Clause licensing (avoiding Redis 8's AGPLv3/RSALv2/SSPLv1 tri-license). Fully wire-compatible with `redis-py 8.2.1`. |
| `python:3.13-slim-trixie` | `python:3.14-slim-trixie` | Once every C-extension wheel (`asyncpg`, `httptools`, `uvloop`, `hiredis`) is confirmed prebuilt for `cp314` in your target arch (`amd64`/`arm64`). |

## What NOT to Use

| Avoid | Why | Use Instead |
|-------|-----|-------------|
| `tiangolo/uvicorn-gunicorn-fastapi` Docker image | **Officially deprecated** by FastAPI. Added unnecessary Gunicorn layer when Uvicorn gained native supervision and Compose/K8s scale replicas at container level. | `python:3.13-slim-trixie` running `uvicorn` directly |
| `gunicorn -k uvicorn.workers.UvicornWorker` | **Deprecated** import path inside Uvicorn (`uvicorn.workers`). | Plain `uvicorn` (1 process per replica container), or `uvicorn-worker` (`uvicorn_worker.UvicornWorker`) if Gunicorn is mandatory |
| `python:3.x-alpine` for the API container | Uses `musl libc` instead of `glibc`. Missing `musllinux` wheels trigger slow `gcc`/`build-base` source compilation for `asyncpg`, `uvloop`, or `httptools`, bloating builds and risking subtle musl threading/DNS quirks. | `python:3.13-slim-trixie` |
| `psycopg2` / `psycopg2-binary` | Maintenance-mode legacy sync driver; blocks the asyncio event loop on every query, destroying concurrency under FastAPI. | `asyncpg==0.32.0` (or async `psycopg==3.3.11`) |
| `aioredis` | Abandoned / merged years ago into `redis-py` (`redis.asyncio`); breaks on modern Python and Redis 8. | `redis[hiredis]==8.2.1` (`import redis.asyncio as aioredis`) |
| `yoyo-migrations` (`9.0.0`) | No release since Aug 2024 (stale maintenance cadence relative to modern Python/PG). | Plain versioned `.sql` runner or `dbmate==2.39.0` |
| `slowapi` (`0.1.10`) / `fastapi-limiter` (`0.2.0`) | `slowapi` has low activity and friction with newer Starlette/FastAPI route internals; `fastapi-limiter 0.2.0` shipped a breaking rewrite onto `pyrate-limiter` in a minor bump without deprecation warnings. | Small atomic Redis Lua script via `redis.asyncio` |
| `@app.middleware("http")` (`BaseHTTPMiddleware`) on redirect hot path | Starlette's `BaseHTTPMiddleware` wraps requests in extra tasks and buffers responses, adding latency and complicating `contextvars`/streaming. | Pure ASGI middleware (`__call__(self, scope, receive, send)`) |
| `pydantic.HttpUrl` alone for SSRF safety | Validates URL syntax/schemes broadly, does **not** block `localhost`, loopback (`127.0.0.0/8`, `::1`), RFC1918 (`10/8`, `172.16/12`, `192.168/16`), link-local (`169.254/16`), or metadata endpoints (`169.254.169.254`). Also normalizes/rewrites trailing slashes in ways you may not want stored verbatim. | Explicit `urllib.parse.urlsplit` + `ipaddress` check + strict `http`/`https` allowlist (env-toggleable for tests) |
| `postgres:19.0-alpine` (brand-new `.0` default) | PG 19.0 released Nov 19, 2026 (~5 weeks before research); early `.0` releases carry higher patch churn than the mature `18.7` branch. | `postgres:18-alpine` (`18.7-alpine`) |
| `flake8` + `black` + `isort` separately | Three slower overlapping tools with competing config files. | `ruff==0.17.8` |
| `event_loop` fixture overrides in `pytest-asyncio` | Deprecated/broken pattern in `pytest-asyncio 1.x`; causes `Event loop is closed` or cross-loop future errors with session-scoped pools. | `asyncio_default_fixture_loop_scope` / `loop_scope` in `pyproject.toml` |

## Stack Patterns by Variant

**If scaling locally in Docker Compose behind Nginx (this project):**
- Run **1 `uvicorn` process per replica container** × 3 replicas (`api-1`, `api-2`, `api-3`), each setting `X-Replica-ID` and using `--timeout-lame-duck 5` + graceful FastAPI `lifespan` shutdown (drain -> flush pending Redis click buffer -> close `asyncpg` & `redis` pools).
- Because each replica holds its own Hi/Lo ID range in memory, 1 process per container makes replica-level ID allocation, click buffering, and `X-Replica-ID` verification completely deterministic and easy to inspect.
- Pass `--proxy-headers --forwarded-allow-ips="*"` (restricting network access so only Nginx can reach the API ports on the internal Compose network) so client IP rate limiting reads `X-Forwarded-For` / `X-Real-IP` safely rather than Nginx's container IP! *(Document IP-spoofing defense when not behind a trusted proxy.)*

**If deploying onto a single multi-core host without replica orchestration:**
- Run `uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers <N>` so each worker claims a distinct Hi/Lo block from Redis and flushes clicks independently.

**If strict permissive open-source licensing is required (no AGPLv3/SSPLv1):**
- Swap `redis:8-alpine` → `valkey/valkey:9.2-alpine` in `docker-compose.yml`. Keep `redis[hiredis]==8.2.1` as the client (wire-compatible with Valkey RESP3/RESP2).

**If running unit tests without Docker vs full integration tests:**
- Unit tests: pure functions (Base62, Hi/Lo batch math, URL/SSRF validator) + `fakeredis==2.42.0` (`server_type="redis"`, `server_version=(8, 0)`).
- Integration tests: run against live `docker-compose.yml` (`nginx`, 3 `api` replicas, `postgres:18-alpine`, `redis:8-alpine`) via `httpx.AsyncClient(base_url=..., follow_redirects=False)`.

**If writing in-process FastAPI integration tests using `ASGITransport`:**
- Wrap `app` with `asgi_lifespan.LifespanManager(app)` inside a `scope="session", loop_scope="session"` fixture so DB/Redis pools initialize and shutdown cleanly.

## Version Compatibility

| Package A | Compatible With | Notes |
|-----------|-----------------|-------|
| `python:3.13-slim-trixie` | `fastapi 0.168.4`, `pydantic 2.14.4`, `pydantic-settings 2.16.4`, `asyncpg 0.32.0`, `uvloop 0.24.0`, `hiredis 3.5.0`, `structlog 26.1.0`, `httpx 0.29.0` | All verified on Python >=3.11; `asyncpg 0.32.0` ships `cp313` binary wheels. |
| `fastapi 0.168.4` | `python >=3.11`, `pydantic 2.x`, Starlette (auto-resolved) | Dropped Python 3.10 in `0.162.6`. Let `fastapi` pin its exact compatible Starlette range inside `uv.lock`. |
| `pydantic-settings 2.16.4` | `pydantic >=2.7.0`, `python >=3.11`, `python-dotenv >=1.2.2` | Dropped Python 3.10 in `2.16`. Incompatible with Pydantic V1. |
| `redis[hiredis] 8.2.1` | `hiredis 3.5.0`, `redis:8-alpine` (`8.12`), `redis:7.4-alpine`, `valkey/valkey:9.2-alpine`, `fakeredis 2.42.0` | **RESP3 default via `HELLO`**. If pointing at legacy Redis <6.0 or proxies rejecting `HELLO`, pass `protocol=2`. |
| `hiredis 3.5.0` | `python >=3.9` (bundled C `hiredis 1.5.0`) | Fixes map element overflow; enforces nesting limit (default 1024). |
| `pytest-asyncio 1.5.0` | `pytest 9.2.0` (`>=8.4.0`) | Requires matching `loop_scope` for session/module async fixtures (`asyncio_default_fixture_loop_scope = "session"` or per-fixture `loop_scope`). |
| `alembic 1.20.1` *(if ever added)* | `SQLAlchemy >=2.0.0` | Dropped SQLAlchemy 1.4 in `1.20.0`. Not required when using plain `.sql` migrations + `asyncpg`. |
| `uvicorn 0.58.0` | `uvloop 0.24.0`, `httptools 0.9.0` | `--timeout-lame-duck` available since `0.57.0`. Note `0.58.0` auto-selects `zttp`/`zuvloop` only if explicitly installed (`[standard]` still installs `httptools` + `uvloop`). |

## Sources

*Note: All sources verified via built-in `search_web` on 2026-12-25 (`classify-confidence --provider websearch --verified` → `MEDIUM`).*

- [FastAPI PyPI](https://pypi.org/project/fastapi/) & [FastAPI Release Notes (`tiangolo.com`)](https://fastapi.tiangolo.com/release-notes/) — `0.168.4` (Dec 21, 2026), Python >=3.11, lifespan/`Annotated` deps, deprecation of `tiangolo/uvicorn-gunicorn-fastapi` (MEDIUM)
- [Pydantic PyPI](https://pypi.org/project/pydantic/) — `2.14.4` (Nov 19, 2026) (MEDIUM)
- [pydantic-settings PyPI](https://pypi.org/project/pydantic-settings/) & [GitHub `pyproject.toml`](https://github.com/pydantic/pydantic-settings) — `2.16.4` (Dec 3, 2026), `pydantic>=2.7.0`, `python>=3.11` (MEDIUM)
- [Uvicorn PyPI / Release Notes](https://github.com/Kludex/uvicorn) & [uvicorn-worker GitHub](https://github.com/Kludex/uvicorn-worker) — `0.58.0` (Dec 16, 2026), `0.57.0` `--timeout-lame-duck`, `uvicorn-worker 0.4.0`, deprecation of `uvicorn.workers.UvicornWorker` (MEDIUM)
- [Gunicorn PyPI](https://pypi.org/project/gunicorn/) — `27.0.1` (MEDIUM)
- [asyncpg PyPI](https://pypi.org/project/asyncpg/) & [piwheels](https://www.piwheels.org/project/asyncpg/) — `0.32.0`, `cp313` wheels (MEDIUM)
- [psycopg PyPI](https://pypi.org/project/psycopg/), [psycopg-c](https://pypi.org/project/psycopg-c/), [psycopg-pool](https://pypi.org/project/psycopg-pool/) — `3.3.11`, `3.3.10`, `3.3.4` (MEDIUM)
- [SQLAlchemy official site](https://www.sqlalchemy.org/) & [Alembic GitHub Releases](https://github.com/sqlalchemy/alembic/releases) — SQLAlchemy `2.1.10`, Alembic `1.20.1` (`SQLAlchemy>=2.0.0`) (MEDIUM)
- [redis-py PyPI](https://pypi.org/project/redis/) & [hiredis-py GitHub](https://github.com/redis/hiredis-py) — `redis 8.2.1`, RESP3 default, `hiredis 3.5.0` (MEDIUM)
- [structlog PyPI](https://pypi.org/project/structlog/) & [Changelog](https://github.com/hynek/structlog/blob/main/CHANGELOG.md) — `26.1.0`, `contextvars`, dropped Py 3.8/3.9 (MEDIUM)
- [python-json-logger PyPI](https://pypi.org/project/python-json-logger/) — `4.2.0` (MEDIUM)
- [asgi-correlation-id GitHub](https://github.com/snok/asgi-correlation-id) — `5.0.1` (MEDIUM)
- [pytest PyPI](https://pypi.org/project/pytest/), [pytest-asyncio GitHub/Docs](https://github.com/pytest-dev/pytest-asyncio/releases), [httpx GitHub](https://github.com/encode/httpx/releases), [fakeredis GitHub](https://github.com/cunla/fakeredis-py) — `pytest 9.2.0`, `pytest-asyncio 1.5.0`, `httpx 0.29.0`, `fakeredis 2.42.0` (MEDIUM)
- [Ruff GitHub/PyPI](https://github.com/astral-sh/ruff/releases) & [mypy PyPI](https://pypi.org/project/mypy/) — `ruff 0.17.8`, `mypy 2.5.0` (Dec 16, 2026) (MEDIUM)
- [Python.org Downloads](https://www.python.org/) & [PEP 719 / Devguide](https://peps.python.org/pep-0719/) — Python 3.13 security-only to Oct 2029, 3.14.11, 3.15.3 (MEDIUM)
- [PostgreSQL.org](https://www.postgresql.org/) & [Docker Hub `postgres`](https://hub.docker.com/_/postgres) — PG `19.0` (Nov 19, 2026), PG `18.7`, Alpine ICU support (MEDIUM)
- [Redis Release Notes (`redis.io`)](https://redis.io/), [Redis Licensing](https://redis.io/legal/licenses/), [Docker Hub `redis`](https://hub.docker.com/_/redis), [Docker Hub `valkey/valkey`](https://hub.docker.com/r/valkey/valkey) — Redis `8.12` (Nov 2026), AGPLv3/RSALv2/SSPLv1 tri-license, Valkey `9.2-alpine` BSD-3-Clause (MEDIUM)
- [nginx.org](https://nginx.org/) & [docker-nginx GitHub](https://github.com/nginxinc/docker-nginx) — Stable `1.30.9-alpine`, Mainline `1.31.11-alpine` (MEDIUM)
- Single-source / lower-confidence checks: `httptools 0.9.0` (`pypistats.org`, LOW), `asgi-lifespan 2.1.0` (`pypistats.org`, LOW), `orjson 3.13.0` (`elith.ai`, LOW), `dbmate 2.39.0` (`sourceforge.net`, LOW), `slowapi 0.1.10` (`snyk.io`, LOW), `uv` `0.13.x–0.14.x` (`github.com/astral-sh/uv`, `releasebot.io`, LOW — exact patch tag not resolved).

---
*Stack research for: High-Traffic URL Shortener (Python + FastAPI, PostgreSQL, Redis, Nginx, Docker Compose)*
*Researched: 2026-12-25*
