"""Protocol interfaces decoupling domain services from storage backends."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from app.domain.models import UrlRecord


class UrlRepository(Protocol):
    """Persistence contract for shortened URLs and allocator high-water mark."""

    async def insert_url(
        self,
        *,
        id: int,
        short_code: str,
        long_url: str,
        is_custom_alias: bool,
        created_at: datetime,
        expires_at: datetime | None,
    ) -> UrlRecord: ...

    async def next_custom_id(self) -> int: ...

    async def advance_allocator_hwm(self, allocated_hi: int) -> int: ...

    async def bootstrap_allocator_hwm(self, recovery_margin: int) -> int: ...


class IdSequenceStore(Protocol):
    """Atomic distributed sequence store contract for Hi/Lo block allocation."""

    async def alloc_block(self, block_size: int, min_valid: int) -> tuple[int, int]: ...

    async def seed_floor(self, safe_floor: int) -> int: ...


class CacheRepository(IdSequenceStore, Protocol):
    """Redis cache and sequence store contract."""

    async def ping(self) -> bool: ...
