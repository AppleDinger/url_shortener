# Phase 1: Core Shortening Slice, Schema & Readiness - Context

**Gathered:** 2026-12-25
**Status:** Ready for planning

<domain>
## Phase Boundary

Deliver the runnable Phase 1 vertical slice: PostgreSQL numbered `.sql` migrations via a one-shot `migrate` runner, `GET /healthz` readiness checking PostgreSQL and Redis, structured JSON logging via `structlog`, consistent plain JSON errors (`{"error", "detail", "request_id"}`), strict URL and custom-alias validation, and `POST /api/v1/shorten` backed by a Redis Hi/Lo Base62 range allocator with PostgreSQL high-water-mark recovery.

</domain>

<decisions>
## Implementation Decisions

### Shortening API Contract Bounds
- Set `MAX_TTL_SECONDS=157680000` (5 years) via env config as the upper bound for optional `ttl_seconds` — **Reversibility:** costly — changing public validation bounds later can reject previously accepted client payloads or require client updates
- Return full canonical URL matching `short_url` in the `201 Created` `Location` header (env default `BASE_URL=http://localhost:8080`, matching the Nginx front door) — **Reversibility:** one-way — published HTTP contract depended upon by callers and verification scripts

### Decided autonomously
- [Layout] Q: "Repository package structure?" → Selected: "app/ (main.py, core/, domain/, repositories/, services/, api/, migrate.py), migrations/, tests/, standard PEP 621 pyproject.toml compatible with both pip and uv" — pure internal directory layout
- [ID Allocator] Q: "Default Hi/Lo block size and recovery margin?" → Selected: "ID_BLOCK_SIZE=1000 and ID_RECOVERY_MARGIN=10000, env-configurable and guarded by asyncio.Lock" — config defaults only
- [Error Contract] Q: "Standard error code slug values?" → Selected: "Snake-case error strings (validation_error, invalid_url, reserved_alias, conflict, not_found, gone, rate_limited, service_unavailable, internal_error)" — internal mapping table in exception handlers
- [Migrations] Q: "Migration runner implementation?" → Selected: "python -m app.migrate using asyncpg, pg_advisory_lock(72491032), schema_migrations, and transactional .sql execution" — isolated single script
- [Self-Redirect] Q: "Block shortening links pointing to own BASE_URL host?" → Selected: "Reject matching BASE_URL host+port when BLOCK_SELF_REDIRECTS=true (env toggleable)" — env-toggleable validator rule
- [Test Harness] Q: "Running tests without local Docker/uv?" → Selected: "Decouple repository interfaces via Python Protocol so unit + ASGI tests pass on local Python 3.13 + fakeredis, plus real-DB/Redis integration tests guarded by markers" — internal DI pattern

### the agent's Discretion
None — all open Phase 1 items were resolved or decided autonomously.

</decisions>

<code_context>
## Existing Code Insights

### Reusable Assets
- None (greenfield repository containing only `README.md`, `LICENSE`, an empty `Long` file, `.agents/`, and `.planning/`).

### Established Patterns
- Tech stack and constraints locked in `.planning/PROJECT.md`, `.planning/REQUIREMENTS.md`, and `.planning/research/SUMMARY.md`: Python 3.13 (`requires-python >= 3.12`), FastAPI, Pydantic v2 + `pydantic-settings`, direct `asyncpg`, `redis[hiredis]`, `structlog`, pure ASGI middleware, plain JSON errors, numbered `.sql` migrations.

### Integration Points
- `app/main.py` registers fixed routes (`/healthz`, `/api/v1/shorten`) before any future Phase 2 catch-all `/{short_code}` route (`redirect_slashes=False`).
- `app/repositories/redis_scripts.py` centralizes Lua scripts (`alloc_block`, `seed_floor`) so Phases 2–4 reuse the same registry pattern.
- `app/repositories/cache.py` / `url_service.py` expose repository protocols so Phase 2 attaches cache-aside writes/invalidation and Phase 3 attaches stats reads cleanly.

</code_context>

<specifics>
## Specific Ideas

- Keep code clean, readable, and free of RFC 9457 / draft-12 ceremony (per user feedback during requirements definition).
- Local host environment has `Python 3.13.15` without `uv` or `docker` in PATH, so `pyproject.toml` must work with standard `pip install -e ".[dev]"` as well as `uv`.
- Leave existing unrelated `Long` file untouched.

</specifics>

<deferred>
## Deferred Ideas

None — discussion stayed within phase scope.

</deferred>
