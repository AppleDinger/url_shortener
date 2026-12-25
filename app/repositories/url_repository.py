"""PostgreSQL repository implementation for URL persistence and ID HWM state."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

import asyncpg

from app.domain.base62 import FIRST_AUTO_ID, MAX_CUSTOM_ID
from app.domain.exceptions import (
    PrimaryKeyCollisionError,
    ServiceUnavailableError,
    ShortCodeCollisionError,
)
from app.domain.models import UrlRecord

_TRANSIENT_PG_ERRORS = (
    asyncpg.PostgresConnectionError,
    asyncpg.InterfaceError,
    TimeoutError,
    OSError,
)

_INSERT_URL_SQL = """
INSERT INTO urls (id, short_code, long_url, is_custom_alias, created_at, expires_at)
VALUES ($1, $2, $3, $4, $5, $6)
RETURNING
    id,
    short_code,
    long_url,
    is_custom_alias,
    created_at,
    expires_at,
    click_count,
    cache_hits,
    cache_misses,
    last_accessed_at
"""

_SELECT_BY_SHORT_CODE_SQL = """
SELECT
    id,
    short_code,
    long_url,
    is_custom_alias,
    created_at,
    expires_at,
    click_count,
    cache_hits,
    cache_misses,
    last_accessed_at
FROM urls
WHERE short_code = $1
"""

_UPSERT_HWM_SQL = """
INSERT INTO id_allocator_state (name, last_allocated_id, updated_at)
VALUES ('url_id', $1, NOW())
ON CONFLICT (name) DO UPDATE
SET last_allocated_id = GREATEST(id_allocator_state.last_allocated_id, EXCLUDED.last_allocated_id),
    updated_at = NOW()
RETURNING last_allocated_id
"""

_SELECT_HWM_SQL = """
SELECT GREATEST(
    COALESCE((SELECT MAX(id) FROM urls WHERE id >= $1), $2),
    COALESCE((SELECT last_allocated_id FROM id_allocator_state WHERE name = 'url_id'), $2)
)
"""

_FLUSH_STATS_BATCH_SQL = """
UPDATE urls AS u
SET
    click_count = u.click_count + d.clicks,
    cache_hits = u.cache_hits + d.hits,
    cache_misses = u.cache_misses + d.misses,
    last_accessed_at = CASE
        WHEN d.last_access IS NULL THEN u.last_accessed_at
        WHEN u.last_accessed_at IS NULL THEN d.last_access
        ELSE GREATEST(u.last_accessed_at, d.last_access)
    END
FROM unnest(
    $1::text[],
    $2::bigint[],
    $3::bigint[],
    $4::bigint[],
    $5::timestamptz[]
) AS d(short_code, clicks, hits, misses, last_access)
WHERE u.short_code = d.short_code
"""


def _row_to_url_record(row: asyncpg.Record) -> UrlRecord:
    return UrlRecord(
        id=int(row["id"]),
        short_code=str(row["short_code"]),
        long_url=str(row["long_url"]),
        is_custom_alias=bool(row["is_custom_alias"]),
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        click_count=int(row["click_count"]),
        cache_hits=int(row["cache_hits"]),
        cache_misses=int(row["cache_misses"]),
        last_accessed_at=row["last_accessed_at"],
    )


class PostgresUrlRepository:
    """asyncpg-backed UrlRepository with parameterized SQL and constraint mapping."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def get_by_short_code(self, short_code: str) -> UrlRecord | None:
        try:
            row = await self._pool.fetchrow(_SELECT_BY_SHORT_CODE_SQL, short_code)
        except _TRANSIENT_PG_ERRORS as exc:
            raise ServiceUnavailableError("URL persistence store is unavailable") from exc
        if row is None:
            return None
        return _row_to_url_record(row)

    async def next_custom_id(self) -> int:
        try:
            val = await self._pool.fetchval("SELECT nextval('custom_url_id_seq')")
        except _TRANSIENT_PG_ERRORS as exc:
            raise ServiceUnavailableError("URL persistence store is unavailable") from exc
        if val is None:
            raise RuntimeError("custom_url_id_seq returned None")
        return int(val)

    async def insert_url(
        self,
        *,
        id: int,
        short_code: str,
        long_url: str,
        is_custom_alias: bool,
        created_at: datetime,
        expires_at: datetime | None,
    ) -> UrlRecord:
        try:
            row = await self._pool.fetchrow(
                _INSERT_URL_SQL,
                id,
                short_code,
                long_url,
                is_custom_alias,
                created_at,
                expires_at,
            )
        except asyncpg.UniqueViolationError as exc:
            if exc.constraint_name == "urls_pkey":
                raise PrimaryKeyCollisionError(id) from exc
            if exc.constraint_name == "uq_urls_short_code":
                raise ShortCodeCollisionError(short_code) from exc
            raise
        except _TRANSIENT_PG_ERRORS as exc:
            raise ServiceUnavailableError("URL persistence store is unavailable") from exc

        if row is None:
            raise RuntimeError("INSERT INTO urls RETURNING returned None")
        return _row_to_url_record(row)

    async def advance_allocator_hwm(self, allocated_hi: int) -> int:
        try:
            val = await self._pool.fetchval(_UPSERT_HWM_SQL, allocated_hi)
        except _TRANSIENT_PG_ERRORS as exc:
            raise ServiceUnavailableError("URL persistence store is unavailable") from exc
        if val is None:
            raise RuntimeError("advance_allocator_hwm returned None")
        return int(val)

    async def bootstrap_allocator_hwm(self, recovery_margin: int) -> int:
        try:
            async with self._pool.acquire() as conn, conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext('url_id_bootstrap'))")
                current_hwm = await conn.fetchval(_SELECT_HWM_SQL, FIRST_AUTO_ID, MAX_CUSTOM_ID)
                safe_floor = int(current_hwm) + recovery_margin
                updated = await conn.fetchval(_UPSERT_HWM_SQL, safe_floor)
                return int(updated)
        except _TRANSIENT_PG_ERRORS as exc:
            raise ServiceUnavailableError("URL persistence store is unavailable") from exc

    async def flush_stats_batch(
        self,
        items: Sequence[tuple[str, int, int, int, datetime | None]],
        batch_size: int = 500,
    ) -> int:
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        if not items:
            return 0
        sorted_items = sorted(items, key=lambda item: item[0])
        updated_rows = 0
        try:
            async with self._pool.acquire() as conn, conn.transaction():
                for idx in range(0, len(sorted_items), batch_size):
                    chunk = sorted_items[idx : idx + batch_size]
                    status = await conn.execute(
                        _FLUSH_STATS_BATCH_SQL,
                        [item[0] for item in chunk],
                        [item[1] for item in chunk],
                        [item[2] for item in chunk],
                        [item[3] for item in chunk],
                        [item[4] for item in chunk],
                    )
                    if status and status.startswith("UPDATE "):
                        updated_rows += int(status.split()[1])
                    else:
                        updated_rows += len(chunk)
        except _TRANSIENT_PG_ERRORS as exc:
            raise ServiceUnavailableError("URL persistence store is unavailable") from exc
        return updated_rows
