"""Advisory-locked transactional SQL migration runner for PostgreSQL."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any, Protocol

import asyncpg

from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger

MIGRATION_ADVISORY_LOCK_ID = 72491032
DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

_CREATE_SCHEMA_MIGRATIONS_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    filename TEXT PRIMARY KEY,
    checksum TEXT NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


class MigrationChecksumError(RuntimeError):
    """Raised when an already-applied migration file's checksum has changed."""


class MigrationConnection(Protocol):
    """Minimal asyncpg-compatible connection protocol for migration execution."""

    async def execute(self, query: str, *args: Any) -> str: ...

    async def fetch(self, query: str, *args: Any) -> Sequence[Mapping[str, Any]]: ...

    def transaction(self) -> AbstractAsyncContextManager[Any]: ...


def compute_checksum(sql_text: str) -> str:
    """Return SHA-256 hex digest of UTF-8 SQL with normalized LF line endings."""
    normalized = sql_text.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def discover_migrations(migrations_dir: Path) -> list[tuple[str, str, str]]:
    """Discover *.sql files sorted lexicographically with content and SHA-256 checksums."""
    if not migrations_dir.is_dir():
        raise FileNotFoundError(f"Migrations directory does not exist: {migrations_dir}")

    migrations: list[tuple[str, str, str]] = []
    for path in sorted(migrations_dir.glob("*.sql"), key=lambda p: p.name):
        if path.is_file():
            sql_text = path.read_text(encoding="utf-8")
            migrations.append((path.name, sql_text, compute_checksum(sql_text)))
    return migrations


async def apply_migrations(
    conn: MigrationConnection,
    migrations_dir: Path = DEFAULT_MIGRATIONS_DIR,
) -> list[str]:
    """Acquire advisory lock, verify/apply unapplied SQL migrations, and release lock."""
    logger = get_logger(__name__)
    applied: list[str] = []

    await conn.execute("SELECT pg_advisory_lock($1)", MIGRATION_ADVISORY_LOCK_ID)
    logger.info("migration_lock_acquired", lock_id=MIGRATION_ADVISORY_LOCK_ID)

    try:
        await conn.execute(_CREATE_SCHEMA_MIGRATIONS_SQL)
        rows = await conn.fetch("SELECT filename, checksum FROM schema_migrations")
        recorded = {str(row["filename"]): str(row["checksum"]) for row in rows}

        for filename, sql_text, checksum in discover_migrations(migrations_dir):
            existing_checksum = recorded.get(filename)
            if existing_checksum is not None:
                if existing_checksum != checksum:
                    raise MigrationChecksumError(
                        f"Checksum mismatch for applied migration {filename}: "
                        f"expected {existing_checksum}, got {checksum}"
                    )
                logger.info("migration_skipped", filename=filename, checksum=checksum)
                continue

            async with conn.transaction():
                await conn.execute(sql_text)
                await conn.execute(
                    "INSERT INTO schema_migrations (filename, checksum) VALUES ($1, $2)",
                    filename,
                    checksum,
                )
            applied.append(filename)
            logger.info("migration_applied", filename=filename, checksum=checksum)
    finally:
        try:
            await conn.execute("SELECT pg_advisory_unlock($1)", MIGRATION_ADVISORY_LOCK_ID)
            logger.info("migration_lock_released", lock_id=MIGRATION_ADVISORY_LOCK_ID)
        except Exception as exc:
            logger.warning(
                "migration_lock_release_failed",
                lock_id=MIGRATION_ADVISORY_LOCK_ID,
                error=str(exc),
            )

    return applied


async def run_migrations(
    database_url: str,
    migrations_dir: Path = DEFAULT_MIGRATIONS_DIR,
) -> list[str]:
    """Connect to PostgreSQL and apply pending migrations."""
    conn = await asyncpg.connect(dsn=database_url)
    try:
        return await apply_migrations(conn, migrations_dir=migrations_dir)
    finally:
        await conn.close()


def main() -> None:
    """CLI entrypoint for `python -m app.migrate`."""
    settings = get_settings()
    configure_logging(settings.log_level)
    logger = get_logger(__name__)
    applied = asyncio.run(run_migrations(settings.database_url))
    logger.info("migrations_completed", applied_count=len(applied), applied=applied)


if __name__ == "__main__":
    main()
