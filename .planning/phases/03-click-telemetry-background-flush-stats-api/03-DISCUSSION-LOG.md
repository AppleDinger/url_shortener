# Phase 3: Click Telemetry, Background Flush & Stats API - Discussion Log

> **Audit trail only.** Do not use as input to planning, research, or execution agents.
> Decisions are captured in CONTEXT.md — this log preserves the alternatives considered.

**Date:** 2026-12-25
**Phase:** 3-Click Telemetry, Background Flush & Stats API
**Areas discussed:** None (all public contracts locked in REQUIREMENTS.md; reversible technical defaults decided autonomously)

---

## Decided autonomously

[auto] [Flush Cadence] — Q: "Background flush interval, batch size, and shutdown budget?" → Selected: "CLICK_FLUSH_INTERVAL_SECONDS=5.0, CLICK_FLUSH_BATCH_SIZE=500, CLICK_FLUSH_TIMEOUT_SECONDS=10.0 (env-configurable)" (reversible technical — decided autonomously: env-configurable settings defaults)
[auto] [Counter Semantics] — Q: "Which redirect outcomes record clicks and hits/misses?" → Selected: "Active redirects (301/302) increment clicks; HIT increments hits, MISS/BYPASS (active links) increment misses; 404/410 never allocate {stats} entries" (reversible technical — decided autonomously: local conditional inside redirect/stats recorder)
[auto] [Hit Ratio Edge] — Q: "cache_hit_ratio when cache_hits + cache_misses == 0?" → Selected: "Return 0.0 (and round(hits / total, 4) otherwise)" (reversible technical — decided autonomously: pure derived response field)
[auto] [Access Timestamp] — Q: "Keeping urls.last_accessed_at updated on flush?" → Selected: "Track max UTC Unix timestamp in {stats}:last_access:pending and apply GREATEST(last_accessed_at, ...) inside the sorted batch UPDATE" (reversible technical — decided autonomously: single unindexed column inside existing flush query)
[auto] [Redis Resilience] — Q: "Telemetry behavior when Redis is unavailable?" → Selected: "Best-effort redirect counter writes (warn log, never fail 301/302); stats endpoint falls back to PG counts with warning log" (reversible technical — decided autonomously: local try/except in telemetry and stats services)
[auto] [Inflight Durability] — Q: "Orphan inflight cleanup across replica restarts?" → Selected: "Lua swap_pending atomically RENAMEs {stats}:{kind}:pending to {stats}:{kind}:inflight:{replica_id}:{seq} and SADDs to {stats}:inflight_keys; worker drains all SMEMBERS inflight keys and deletes each only after PG COMMIT" (reversible technical — decided autonomously: internal Lua and worker flush loop)

## the agent's Discretion

None.

## Deferred Ideas

- Rate limiting (`429`) and multi-replica Compose/Nginx wiring belong to Phase 4.
