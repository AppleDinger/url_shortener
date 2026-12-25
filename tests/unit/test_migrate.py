"""Unit tests for SQL migration DDL invariants and advisory-locked runner."""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from app.migrate import (
    MIGRATION_ADVISORY_LOCK_ID,
    MigrationChecksumError,
    apply_migrations,
    compute_checksum,
)

MIGRATION_PATH = (
    Path(__file__).resolve().parent.parent.parent / "migrations" / "0001_initial_schema.sql"
)


def _read_sql() -> str:
    return MIGRATION_PATH.read_text(encoding="utf-8")


def _strip_sql_comments(sql: str) -> str:
    without_block = re.sub(r"/\*.*?\*/", "", sql, flags=re.DOTALL)
    return re.sub(r"--[^\n]*", "", without_block)


def test_initial_migration_file_exists() -> None:
    assert MIGRATION_PATH.is_file()


def test_custom_sequence_and_allocator_state_invariants() -> None:
    sql = _strip_sql_comments(_read_sql())
    normalized = " ".join(sql.split())

    assert (
        "CREATE SEQUENCE custom_url_id_seq AS BIGINT "
        "START WITH 1 INCREMENT BY 1 MAXVALUE 56800235583 NO CYCLE"
    ) in normalized
    assert "CREATE TABLE id_allocator_state" in normalized
    assert "name TEXT PRIMARY KEY" in normalized
    assert (
        "last_allocated_id BIGINT NOT NULL CHECK (last_allocated_id >= 56800235583)"
    ) in normalized
    assert "updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()" in normalized
    assert (
        "INSERT INTO id_allocator_state (name, last_allocated_id) "
        "VALUES ('url_id', 56800235583) ON CONFLICT (name) DO NOTHING"
    ) in normalized


def test_urls_table_columns_constraints_and_fillfactor() -> None:
    sql = _strip_sql_comments(_read_sql())
    normalized = " ".join(sql.split())

    assert "CREATE TABLE urls" in normalized
    assert "id BIGINT PRIMARY KEY" in normalized
    assert 'short_code VARCHAR(32) COLLATE "C" NOT NULL' in normalized
    assert "long_url TEXT NOT NULL CHECK (char_length(long_url) BETWEEN 1 AND 2048)" in normalized
    assert "is_custom_alias BOOLEAN NOT NULL DEFAULT FALSE" in normalized
    assert "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()" in normalized
    assert "expires_at TIMESTAMPTZ NULL" in normalized
    assert "click_count BIGINT NOT NULL DEFAULT 0 CHECK (click_count >= 0)" in normalized
    assert "cache_hits BIGINT NOT NULL DEFAULT 0 CHECK (cache_hits >= 0)" in normalized
    assert "cache_misses BIGINT NOT NULL DEFAULT 0 CHECK (cache_misses >= 0)" in normalized
    assert "last_accessed_at TIMESTAMPTZ NULL" in normalized
    assert "CONSTRAINT uq_urls_short_code UNIQUE (short_code)" in normalized
    assert "CONSTRAINT chk_urls_id_namespace CHECK" in normalized
    assert "is_custom_alias = FALSE AND id >= 56800235584" in normalized
    assert "is_custom_alias = TRUE AND id BETWEEN 1 AND 56800235583" in normalized
    assert "WITH (fillfactor = 85)" in normalized


def test_partial_expiry_index_and_no_telemetry_indexes() -> None:
    sql = _strip_sql_comments(_read_sql())
    normalized = " ".join(sql.split())

    assert (
        "CREATE INDEX ix_urls_expires_at ON urls (expires_at) WHERE expires_at IS NOT NULL"
    ) in normalized

    index_statements = re.findall(r"CREATE\s+(?:UNIQUE\s+)?INDEX[^;]+;", sql, flags=re.IGNORECASE)
    assert len(index_statements) == 1
    for stmt in index_statements:
        lowered = stmt.lower()
        for col in ("click_count", "cache_hits", "cache_misses", "last_accessed_at"):
            assert col not in lowered


def test_no_schema_migrations_citext_or_narrow_integer() -> None:
    sql = _strip_sql_comments(_read_sql())
    assert "schema_migrations" not in sql.lower()
    assert "citext" not in sql.lower()
    assert re.search(r"\bINTEGER\b|\bINT4\b|\bSERIAL\b", sql, flags=re.IGNORECASE) is None


class FakeMigrationConnection:
    """In-memory asyncpg-compatible fake tracking SQL calls and transactions."""

    def __init__(self, fail_on_sql_substring: str | None = None) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.schema_migrations: dict[str, str] = {}
        self.tx_events: list[str] = []
        self.fail_on_sql_substring = fail_on_sql_substring
        self._in_tx = False
        self._staged_migrations: dict[str, str] = {}

    async def execute(self, query: str, *args: Any) -> str:
        self.calls.append((query, args))

        if self.fail_on_sql_substring and self.fail_on_sql_substring in query:
            raise RuntimeError(f"Simulated SQL failure on: {self.fail_on_sql_substring}")

        if "INSERT INTO schema_migrations" in query:
            filename, checksum = str(args[0]), str(args[1])
            if self._in_tx:
                self._staged_migrations[filename] = checksum
            else:
                self.schema_migrations[filename] = checksum

        return "OK"

    async def fetch(self, query: str, *args: Any) -> list[dict[str, str]]:
        self.calls.append((query, args))
        return [
            {"filename": name, "checksum": checksum}
            for name, checksum in self.schema_migrations.items()
        ]

    @asynccontextmanager
    async def transaction(self) -> Any:
        self.tx_events.append("enter")
        self._in_tx = True
        self._staged_migrations = {}
        try:
            yield self
        except Exception:
            self._staged_migrations.clear()
            self._in_tx = False
            self.tx_events.append("rollback")
            raise
        else:
            self.schema_migrations.update(self._staged_migrations)
            self._staged_migrations.clear()
            self._in_tx = False
            self.tx_events.append("commit")


def test_compute_checksum_normalizes_crlf_and_lf() -> None:
    lf_sql = "CREATE TABLE t (\n    id BIGINT PRIMARY KEY\n);\n"
    crlf_sql = lf_sql.replace("\n", "\r\n")
    cr_sql = lf_sql.replace("\n", "\r")

    assert compute_checksum(lf_sql) == compute_checksum(crlf_sql)
    assert compute_checksum(lf_sql) == compute_checksum(cr_sql)


async def test_apply_migrations_lock_order_sorted_and_idempotent(tmp_path: Path) -> None:
    (tmp_path / "0002_second.sql").write_text("SELECT 2;\n", encoding="utf-8")
    (tmp_path / "0001_first.sql").write_text("SELECT 1;\n", encoding="utf-8")

    conn = FakeMigrationConnection()
    applied_first = await apply_migrations(conn, migrations_dir=tmp_path)

    assert applied_first == ["0001_first.sql", "0002_second.sql"]
    assert conn.tx_events == ["enter", "commit", "enter", "commit"]

    assert conn.calls[0] == ("SELECT pg_advisory_lock($1)", (MIGRATION_ADVISORY_LOCK_ID,))
    assert "CREATE TABLE IF NOT EXISTS schema_migrations" in conn.calls[1][0]
    assert conn.calls[2][0] == "SELECT filename, checksum FROM schema_migrations"
    assert conn.calls[3] == ("SELECT 1;\n", ())
    assert "INSERT INTO schema_migrations" in conn.calls[4][0]
    assert conn.calls[4][1][0] == "0001_first.sql"
    assert conn.calls[5] == ("SELECT 2;\n", ())
    assert "INSERT INTO schema_migrations" in conn.calls[6][0]
    assert conn.calls[6][1][0] == "0002_second.sql"
    assert conn.calls[-1] == ("SELECT pg_advisory_unlock($1)", (MIGRATION_ADVISORY_LOCK_ID,))

    conn.calls.clear()
    conn.tx_events.clear()
    applied_second = await apply_migrations(conn, migrations_dir=tmp_path)

    assert applied_second == []
    assert conn.tx_events == []
    assert conn.calls[0] == ("SELECT pg_advisory_lock($1)", (MIGRATION_ADVISORY_LOCK_ID,))
    assert conn.calls[-1] == ("SELECT pg_advisory_unlock($1)", (MIGRATION_ADVISORY_LOCK_ID,))


async def test_apply_migrations_raises_on_checksum_mismatch_before_executing_sql(
    tmp_path: Path,
) -> None:
    migration_file = tmp_path / "0001_first.sql"
    migration_file.write_text("SELECT 1;\n", encoding="utf-8")

    conn = FakeMigrationConnection()
    assert await apply_migrations(conn, migrations_dir=tmp_path) == ["0001_first.sql"]

    migration_file.write_text("SELECT 999;\n", encoding="utf-8")
    conn.calls.clear()
    conn.tx_events.clear()

    with pytest.raises(MigrationChecksumError, match="0001_first.sql"):
        await apply_migrations(conn, migrations_dir=tmp_path)

    assert conn.tx_events == []
    executed_queries = [query for query, _ in conn.calls]
    assert "SELECT 999;\n" not in executed_queries
    assert conn.calls[-1] == ("SELECT pg_advisory_unlock($1)", (MIGRATION_ADVISORY_LOCK_ID,))


async def test_apply_migrations_rolls_back_and_unlocks_on_sql_failure(tmp_path: Path) -> None:
    (tmp_path / "0001_first.sql").write_text("SELECT 1;\n", encoding="utf-8")
    (tmp_path / "0002_broken.sql").write_text("BROKEN SQL;\n", encoding="utf-8")

    conn = FakeMigrationConnection(fail_on_sql_substring="BROKEN SQL")

    with pytest.raises(RuntimeError, match="BROKEN SQL"):
        await apply_migrations(conn, migrations_dir=tmp_path)

    assert conn.tx_events == ["enter", "commit", "enter", "rollback"]
    assert "0001_first.sql" in conn.schema_migrations
    assert "0002_broken.sql" not in conn.schema_migrations
    assert conn.calls[-1] == ("SELECT pg_advisory_unlock($1)", (MIGRATION_ADVISORY_LOCK_ID,))
