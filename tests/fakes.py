"""Constraint-faithful in-memory repository fakes for fast offline unit/ASGI tests."""

from __future__ import annotations

from datetime import datetime

from app.domain.base62 import FIRST_AUTO_ID, MAX_CUSTOM_ID
from app.domain.exceptions import (
    PrimaryKeyCollisionError,
    ServiceUnavailableError,
    ShortCodeCollisionError,
)
from app.domain.models import UrlRecord


class InMemoryUrlRepository:
    """In-memory UrlRepository enforcing PostgreSQL constraint evaluation order."""

    def __init__(self) -> None:
        self.records_by_id: dict[int, UrlRecord] = {}
        self.records_by_code: dict[str, UrlRecord] = {}
        self.custom_seq: int = 0
        self.last_allocated_id: int = MAX_CUSTOM_ID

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
