# Phase 2: Redirection, Cache-Aside & Stampede Protection - Discussion Log

> **Audit trail only.** Do not use as input to planning, research, or execution agents.
> Decisions are captured in CONTEXT.md — this log preserves the alternatives considered.

**Date:** 2026-12-25
**Phase:** 2-Redirection, Cache-Aside & Stampede Protection
**Areas discussed:** None (all public contracts locked in REQUIREMENTS.md; reversible technical defaults decided autonomously)

---

## Decided autonomously

[auto] [Cache TTLs] — Q: "Positive, negative, and jitter defaults?" → Selected: "CACHE_POSITIVE_TTL_SECONDS=3600, CACHE_NEGATIVE_404_TTL_SECONDS=45, CACHE_EXPIRED_410_TTL_SECONDS=300, CACHE_TTL_JITTER_RATIO=0.1 (clamped >= 100ms for Redis PX)" (reversible technical — decided autonomously: env-configurable settings defaults)
[auto] [Stampede Lock] — Q: "Lock TTL and bounded wait budget?" → Selected: "LOCK_TTL_MS=2000, LOCK_WAIT_ATTEMPTS=4, LOCK_WAIT_SLEEP_MS=25 (~100ms max wait before DB fallback)" (reversible technical — decided autonomously: env-configurable settings defaults)
[auto] [Query Validation] — Q: "Invalid ?redirect= query value?" → Selected: "Return 422 validation_error plain JSON for any value other than 301 or 302" (reversible technical — decided autonomously: local FastAPI query parameter validation)
[auto] [Penetration Pre-Filter] — Q: "Malformed /{short_code} slugs?" → Selected: "Return 404 not_found (X-Cache: BYPASS) immediately when slug fails ^[A-Za-z0-9_-]{3,32}$ without touching Redis or PG" (reversible technical — decided autonomously: single pre-check before cache lookup)
[auto] [Redis Resilience] — Q: "Redirect behavior when Redis is unavailable?" → Selected: "Fail open directly to PostgreSQL with X-Cache: BYPASS and structured warning log" (reversible technical — decided autonomously: local try/except fallback in redirect service)
[auto] [301 Caching] — Q: "REDIRECT_301_MAX_AGE default?" → Selected: "300 seconds (Cache-Control: public, max-age={min(300, remaining_ttl)}), env-configurable" (reversible technical — decided autonomously: env-configurable settings default)

## the agent's Discretion

None.

## Deferred Ideas

- Click counting (`HINCRBY`) and `GET /api/v1/stats/{short_code}` belong to Phase 3.
