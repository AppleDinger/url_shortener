# Phase 1: Core Shortening Slice, Schema & Readiness - Discussion Log

> **Audit trail only.** Do not use as input to planning, research, or execution agents.
> Decisions are captured in CONTEXT.md — this log preserves the alternatives considered.

**Date:** 2026-12-25
**Phase:** 1-Core Shortening Slice, Schema & Readiness
**Areas discussed:** Shortening API Contract Bounds

---

## Shortening API Contract Bounds

| Option | Description | Selected |
|--------|-------------|----------|
| Accept all — 5-year MAX_TTL_SECONDS and full URL Location header (BASE_URL=http://localhost:8080) | Recommended defaults covering long-lived links and unambiguous canonical Location behind Nginx | ✓ |
| Change Q1 — use 1-year MAX_TTL_SECONDS (31536000s) | Tighter upper bound on ttl_seconds | |
| Change Q2 — use relative Location header (/{short_code}) | Relative URI in Location header | |
| Change both — 1-year MAX_TTL_SECONDS and relative Location header | Both alternatives | |

**User's choice:** Accept all — 5-year MAX_TTL_SECONDS and full URL Location header (BASE_URL=http://localhost:8080)
**Notes:** Approved as recommended.

---

## Decided autonomously

[auto] [Layout] — Q: "Repository package structure?" → Selected: "app/ (main.py, core/, domain/, repositories/, services/, api/, migrate.py), migrations/, tests/, standard PEP 621 pyproject.toml compatible with both pip and uv" (reversible technical — decided autonomously: pure internal directory layout)
[auto] [ID Allocator] — Q: "Default Hi/Lo block size and recovery margin?" → Selected: "ID_BLOCK_SIZE=1000 and ID_RECOVERY_MARGIN=10000, env-configurable and guarded by asyncio.Lock" (reversible technical — decided autonomously: config defaults only)
[auto] [Error Contract] — Q: "Standard error code slug values?" → Selected: "Snake-case error strings (validation_error, invalid_url, reserved_alias, conflict, not_found, gone, rate_limited, service_unavailable, internal_error)" (reversible technical — decided autonomously: internal mapping table in exception handlers)
[auto] [Migrations] — Q: "Migration runner implementation?" → Selected: "python -m app.migrate using asyncpg, pg_advisory_lock(72491032), schema_migrations, and transactional .sql execution" (reversible technical — decided autonomously: isolated single script)
[auto] [Self-Redirect] — Q: "Block shortening links pointing to own BASE_URL host?" → Selected: "Reject matching BASE_URL host+port when BLOCK_SELF_REDIRECTS=true (env toggleable)" (reversible technical — decided autonomously: env-toggleable validator rule)
[auto] [Test Harness] — Q: "Running tests without local Docker/uv?" → Selected: "Decouple repository interfaces via Python Protocol so unit + ASGI tests pass on local Python 3.13 + fakeredis, plus real-DB/Redis integration tests guarded by markers" (reversible technical — decided autonomously: internal DI pattern)

## the agent's Discretion

None.

## Deferred Ideas

None.
