"""Unit tests for SQL migration DDL invariants."""

from __future__ import annotations

import re
from pathlib import Path

MIGRATION_PATH = Path(__file__).resolve().parent.parent.parent / "migrations" / "0001_initial_schema.sql"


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
    assert "last_allocated_id BIGINT NOT NULL CHECK (last_allocated_id >= 56800235583)" in normalized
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
