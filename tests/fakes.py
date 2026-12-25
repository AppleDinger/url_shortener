"""Constraint-faithful in-memory repository fakes for fast offline unit/ASGI tests."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime

from app.domain.base62 import FIRST_AUTO_ID, MAX_CUSTOM_ID
from app.domain.exceptions import (
    PrimaryKeyCollisionError,
    ServiceUnavailableError,
    ShortCodeCollisionError,
)
from app.domain.models import UrlRecord


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _max_utc_datetime(a: datetime | None, b: datetime | None) -> datetime | None:
    if a is None:
        return _ensure_utc(b) if b is not None else None
    if b is None:
        return _ensure_utc(a)
    a_utc = _ensure_utc(a)
    b_utc = _ensure_utc(b)
    return a_utc if a_utc >= b_utc else b_utc


class InMemoryUrlRepository:
    """In-memory UrlRepository enforcing PostgreSQL constraint evaluation order."""

    def __init__(self) -> None:
        self.records_by_id: dict[int, UrlRecord] = {}
        self.records_by_code: dict[str, UrlRecord] = {}
        self.custom_seq: int = 0
        self.last_allocated_id: int = MAX_CUSTOM_ID
        self.flush_calls: list[list[tuple[str, int, int, int, datetime | None]]] = []
        self.before_flush_chunk: (
            Callable[[list[tuple[str, int, int, int, datetime | None]], int], Awaitable[None]]
            | None
        ) = None

    async def get_by_short_code(self, short_code: str) -> UrlRecord | None:
        return self.records_by_code.get(short_code)

    async def next_custom_id(self) -> int:
        if self.custom_seq >= MAX_CUSTOM_ID:
            raise ServiceUnavailableError("Custom ID sequence exhausted")
        self.custom_seq += 1
        return self.custom_seq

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
        # Mirror PostgreSQL CHECK constraint before uniqueness checks.
        if is_custom_alias:
            if not (1 <= id <= MAX_CUSTOM_ID):
                raise ValueError("chk_urls_id_namespace violated for custom alias")
        elif id < FIRST_AUTO_ID:
            raise ValueError("chk_urls_id_namespace violated for auto-generated URL")

        if id in self.records_by_id:
            raise PrimaryKeyCollisionError(id)
        if short_code in self.records_by_code:
            raise ShortCodeCollisionError(short_code)

        record = UrlRecord(
            id=id,
            short_code=short_code,
            long_url=long_url,
            is_custom_alias=is_custom_alias,
            created_at=created_at,
            expires_at=expires_at,
        )
        self.records_by_id[id] = record
        self.records_by_code[short_code] = record
        return record

    async def advance_allocator_hwm(self, allocated_hi: int) -> int:
        self.last_allocated_id = max(self.last_allocated_id, allocated_hi)
        return self.last_allocated_id

    async def bootstrap_allocator_hwm(self, recovery_margin: int) -> int:
        max_auto_id = max(
            (rid for rid in self.records_by_id if rid >= FIRST_AUTO_ID),
            default=MAX_CUSTOM_ID,
        )
        current_hwm = max(max_auto_id, self.last_allocated_id)
        safe_floor = current_hwm + recovery_margin
        self.last_allocated_id = max(self.last_allocated_id, safe_floor)
        return self.last_allocated_id

    async def flush_stats_batch(
        self,
        items: Sequence[tuple[str, int, int, int, datetime | None]],
        batch_size: int = 500,
    ) -> int:
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        item_list = list(items)
        if not item_list:
            self.flush_calls.append(item_list)
            return 0

        sorted_items = sorted(item_list, key=lambda item: item[0])
        staged_by_code = dict(self.records_by_code)
        staged_chunks: list[list[tuple[str, int, int, int, datetime | None]]] = []
        updated = 0

        for idx in range(0, len(sorted_items), batch_size):
            chunk = sorted_items[idx : idx + batch_size]
            if self.before_flush_chunk is not None:
                await self.before_flush_chunk(chunk, len(staged_chunks))
            for short_code, clicks, hits, misses, last_accessed_at in chunk:
                existing = staged_by_code.get(short_code)
                if existing is None:
                    continue
                staged_by_code[short_code] = replace(
                    existing,
                    click_count=existing.click_count + clicks,
                    cache_hits=existing.cache_hits + hits,
                    cache_misses=existing.cache_misses + misses,
                    last_accessed_at=_max_utc_datetime(existing.last_accessed_at, last_accessed_at),
                )
                updated += 1
            staged_chunks.append(chunk)

        for code, rec in staged_by_code.items():
            self.records_by_code[code] = rec
            self.records_by_id[rec.id] = rec
        self.flush_calls.extend(staged_chunks)
        return updated
