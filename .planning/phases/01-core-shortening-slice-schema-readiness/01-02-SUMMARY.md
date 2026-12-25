---
phase: 01-core-shortening-slice-schema-readiness
plan: 02
subsystem: database
tags: [postgresql, asyncpg, migrations, ddl, advisory-lock]
requires:
  - phase: 01-core-shortening-slice-schema-readiness
    plan: 01
    provides: Core settings (database_url), structlog JSON logging
provides:
  - Numbered PostgreSQL initial schema DDL (urls, custom_url_id_seq, id_allocator_state)
  - Standalone advisory-locked transactional migration runner (python -m app.migrate)
  - Unit tests for DDL invariants, lock ordering, checksum verification, and rollback
  - Guarded live PostgreSQL integration tests (@pytest.mark.integration)
affects:
  - 01-03 (URL/ID repositories rely on urls and id_allocator_state schema)
  - 01-04 (POST /api/v1/shorten relies on schema and custom_url_id_seq)
tech-stack:
  added: []
  patterns:
    - Plain numbered SQL migrations tracked in schema_migrations with CRLF-normalized SHA-256 checksums
    - Session-level pg_advisory_lock(72491032) serialization with per-migration asyncpg transactions
    - Protocol-injected MigrationConnection for unit testing without live PostgreSQL
key-files:
  created:
    - migrations/0001_initial_schema.sql
    - app/migrate.py
    - tests/unit/test_migrate.py
    - tests/integration/__init__.py
    - tests/integration/test_migrations_pg.py
  modified: []
decisions:
  - "Normalize CRLF/CR to LF before SHA-256 hashing in app/migrate.py so Windows checkouts and Linux containers produce identical migration checksums."
  - "Use SAVEPOINTs inside an always-rolled-back transaction in test_migrations_pg.py so live PostgreSQL constraint probes remain idempotent across re-runs."
metrics:
  tasks: 2
  commits: 2
  completed: "2026-12-25"
status: complete
actuals:
  tasks: 2
  commits: 2
  plan_head_before: "4e99c3ef02cbe97d2450482633445bd28e1bdbbf"
  plan_head_after: "e12ced0d6120fec4f46463856c9e6df0c6bfcb43"
---

# Phase 1 Plan 02: PostgreSQL Schema & Advisory-Locked Migration Runner Summary

**Numbered PostgreSQL DDL (`urls` with `COLLATE "C"`, `fillfactor = 85`, `chk_urls_id_namespace`, `custom_url_id_seq`, `id_allocator_state`, partial `ix_urls_expires_at`) and standalone `python -m app.migrate` runner serialized via `pg_advisory_lock(72491032)`.**

## Performance

- **Tasks:** 2/2 completed
- **Commits:** 2 (`5d12fcf`, `e12ced0`)
- **Files created:** 5

## Accomplishments

1. **PostgreSQL Initial Schema (`migrations/0001_initial_schema.sql`)**
   - Defined `custom_url_id_seq` (`AS BIGINT START WITH 1 INCREMENT BY 1 MAXVALUE 56800235583 NO CYCLE`).
   - Defined `id_allocator_state` seeded at `('url_id', 56800235583)` with `ON CONFLICT (name) DO NOTHING`.
   - Defined `urls` with `BIGINT` PK, `short_code VARCHAR(32) COLLATE "C" NOT NULL` + `UNIQUE`, `long_url` length check (`1..2048`), `is_custom_alias`, `TIMESTAMPTZ` timestamps, unindexed telemetry columns (`click_count`, `cache_hits`, `cache_misses`, `last_accessed_at`), `chk_urls_id_namespace`, `WITH (fillfactor = 85)`, and partial index `ix_urls_expires_at ON urls (expires_at) WHERE expires_at IS NOT NULL`.
2. **Advisory-Locked Migration Runner (`app/migrate.py`)**
   - Acquires `pg_advisory_lock(72491032)` before bootstrapping `schema_migrations`, executes unapplied `*.sql` files in sorted order each inside `conn.transaction()`, verifies LF-normalized SHA-256 checksums (raising `MigrationChecksumError` before executing SQL on mismatch), and releases `pg_advisory_unlock(72491032)` in `finally`.
3. **Tests (`tests/unit/test_migrate.py`, `tests/integration/test_migrations_pg.py`)**
   - 9 unit tests covering DDL invariants, CRLF/LF checksum normalization, lock/transaction/unlock ordering, sorted multi-file execution, idempotency, checksum mismatch rejection, and rollback + unlock on SQL failure.
   - 1 `@pytest.mark.integration` test guarded by `TEST_DATABASE_URL` verifying live PostgreSQL idempotency, `fillfactor=85`, partial index, `COLLATE "C"`, and `chk_urls_id_namespace`.

## Verification Results

- `.venv\Scripts\pytest.exe tests/unit/test_migrate.py tests/integration/test_migrations_pg.py -q` -> `9 passed, 1 skipped` (live PG test skipped cleanly without `TEST_DATABASE_URL`)
- `.venv\Scripts\ruff.exe check app/migrate.py tests/unit/test_migrate.py tests/integration/test_migrations_pg.py` -> `All checks passed!`
- `.venv\Scripts\ruff.exe format --check app/migrate.py tests/unit/test_migrate.py tests/integration/test_migrations_pg.py` -> `3 files already formatted`
- `.venv\Scripts\python.exe -c "import app.migrate"` -> exited 0

## Deviations from Plan

None - plan executed as written.

## Self-Check: PASSED

- `migrations/0001_initial_schema.sql`: FOUND
- `app/migrate.py`: FOUND
- `tests/unit/test_migrate.py`: FOUND
- `tests/integration/__init__.py`: FOUND
- `tests/integration/test_migrations_pg.py`: FOUND
- Commits `5d12fcf` and `e12ced0`: FOUND in `HEAD` history
