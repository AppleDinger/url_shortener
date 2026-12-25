"""Live PostgreSQL integration tests for schema migrations and DDL constraints."""

from __future__ import annotations

import os

import asyncpg
import pytest

from app.migrate import run_migrations

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.getenv("TEST_DATABASE_URL"),
        reason="TEST_DATABASE_URL not set",
    ),
]


async def test_migrations_idempotent_and_schema_invariants() -> None:
    database_url = os.environ["TEST_DATABASE_URL"]

    await run_migrations(database_url)
    second_run = await run_migrations(database_url)
    assert second_run == []

    conn = await asyncpg.connect(dsn=database_url)
    try:
        reloptions = await conn.fetchval(
            "SELECT reloptions FROM pg_class WHERE relname = 'urls' AND relkind = 'r'"
        )
        assert reloptions is not None
        assert "fillfactor=85" in reloptions

        index_def = await conn.fetchval(
            "SELECT indexdef FROM pg_indexes "
            "WHERE tablename = 'urls' AND indexname = 'ix_urls_expires_at'"
        )
        assert index_def is not None
        assert "WHERE (expires_at IS NOT NULL)" in index_def

        tx = conn.transaction()
        await tx.start()
        try:
            # COLLATE "C" must distinguish "AbC" from "abc"
            await conn.execute(
                "INSERT INTO urls (id, short_code, long_url, is_custom_alias) "
                "VALUES ($1, $2, $3, $4)",
                56800235584,
                "AbC",
                "https://example.com/upper",
                False,
            )
            await conn.execute(
                "INSERT INTO urls (id, short_code, long_url, is_custom_alias) "
                "VALUES ($1, $2, $3, $4)",
                56800235585,
                "abc",
                "https://example.com/lower",
                False,
            )

            # chk_urls_id_namespace must reject custom alias with id >= 56800235584
            sp1 = conn.transaction()
            await sp1.start()
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    "INSERT INTO urls (id, short_code, long_url, is_custom_alias) "
                    "VALUES ($1, $2, $3, $4)",
                    56800235584,
                    "custom-bad",
                    "https://example.com/bad-custom",
                    True,
                )
            await sp1.rollback()

            # chk_urls_id_namespace must reject auto row with id < 56800235584
            sp2 = conn.transaction()
            await sp2.start()
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    "INSERT INTO urls (id, short_code, long_url, is_custom_alias) "
                    "VALUES ($1, $2, $3, $4)",
                    42,
                    "auto-bad",
                    "https://example.com/bad-auto",
                    False,
                )
            await sp2.rollback()
        finally:
            await tx.rollback()
    finally:
        await conn.close()
