"""Hi/Lo distributed ID allocator with PostgreSQL HWM recovery."""

from __future__ import annotations

import asyncio

from app.core.logging import get_logger
from app.domain.base62 import FIRST_AUTO_ID, MAX_BIGINT, MAX_CUSTOM_ID
from app.domain.exceptions import ServiceUnavailableError
from app.repositories.protocols import IdSequenceStore, UrlRepository

logger = get_logger(__name__)


class HiLoIdAllocator:
    """Allocates contiguous ID blocks from Redis and serves IDs from memory."""

    def __init__(
        self,
        seq_store: IdSequenceStore,
        url_repo: UrlRepository,
        *,
        block_size: int = 1000,
        recovery_margin: int = 10000,
    ) -> None:
        if block_size < 1:
            raise ValueError("block_size must be at least 1")
        if recovery_margin < 1:
            raise ValueError("recovery_margin must be at least 1")

        self._seq_store = seq_store
        self._url_repo = url_repo
        self._block_size = block_size
        self._recovery_margin = recovery_margin

        self._lock = asyncio.Lock()
        self._lo = 0
        self._cursor = 1
        self._hi = 0

    async def next_id(self) -> int:
        """Return the next unique auto-generated ID, refilling from Redis when exhausted."""
        async with self._lock:
            if self._cursor > self._hi:
                await self._refill_locked()
            value = self._cursor
            self._cursor += 1
            return value

    async def reset_and_recover(self, failed_id: int) -> None:
        """Discard the active stale block and recover upward if failed_id is in-range."""
        async with self._lock:
            if self._lo <= failed_id <= self._hi:
                self._cursor = self._hi + 1
                await self._recover_locked()

    async def _refill_locked(self) -> None:
        lo, hi = await self._seq_store.alloc_block(self._block_size, MAX_CUSTOM_ID)
        if (lo, hi) == (0, 0):
            await self._recover_locked()
            lo, hi = await self._seq_store.alloc_block(self._block_size, MAX_CUSTOM_ID)
            if (lo, hi) == (0, 0):
                raise ServiceUnavailableError("ID allocator sequence unavailable after recovery")

        if lo < FIRST_AUTO_ID or hi < lo or hi > MAX_BIGINT:
            raise ServiceUnavailableError("Allocated ID block exceeds valid BIGINT bounds")

        await self._url_repo.advance_allocator_hwm(hi)
        self._lo = lo
        self._cursor = lo
        self._hi = hi

    async def _recover_locked(self) -> int:
        safe_floor = await self._url_repo.bootstrap_allocator_hwm(self._recovery_margin)
        seeded = await self._seq_store.seed_floor(safe_floor)
        logger.info("id_allocator_recovered", safe_floor=safe_floor, seeded=seeded)
        return seeded
