"""Protocol interfaces decoupling domain services from storage backends."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from app.domain.models import CacheLookupResult, PendingTelemetry, UrlRecord


class FlushStatsFn(Protocol):
    """Callable contract for transactional batched telemetry persistence."""

    async def __call__(
        self,
        items: Sequence[tuple[str, int, int, int, datetime | None]],
        batch_size: int = 500,
    ) -> int: ...


class UrlRepository(Protocol):
    """Persistence contract for shortened URLs and allocator high-water mark."""

    async def get_by_short_code(self, short_code: str) -> UrlRecord | None: ...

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

    async def flush_stats_batch(
        self,
        items: Sequence[tuple[str, int, int, int, datetime | None]],
        batch_size: int = 500,
    ) -> int: ...


class TelemetryRepository(Protocol):
    """Redis telemetry buffer and inflight flush contract."""

    async def record_redirect(self, short_code: str, cache_status: str, now_ts: float) -> None: ...

    async def swap_all_pending(self, replica_id: str, seq: int | None = None) -> list[str]: ...

    async def read_inflight_and_pending_counts(self, short_code: str) -> PendingTelemetry: ...

    async def drain_inflight(
        self,
        pg_flush_fn: FlushStatsFn,
        batch_size: int = 500,
        lock_ttl_ms: int = 30_000,
    ) -> int: ...


class IdSequenceStore(Protocol):
    """Atomic distributed sequence store contract for Hi/Lo block allocation."""

    async def alloc_block(self, block_size: int, min_valid: int) -> tuple[int, int]: ...

    async def seed_floor(self, safe_floor: int) -> int: ...


class CacheRepository(IdSequenceStore, Protocol):
    """Redis cache and sequence store contract."""

    async def ping(self) -> bool: ...

    async def get_url_entry(self, short_code: str) -> CacheLookupResult | None: ...

    async def set_positive_url(
        self,
        short_code: str,
        long_url: str,
        expires_at: datetime | None,
        ttl_ms: int,
    ) -> None: ...

    async def set_negative_if_absent(
        self,
        short_code: str,
        sentinel: str,
        ttl_ms: int,
    ) -> bool: ...

    async def set_sentinel(
        self,
        short_code: str,
        sentinel: str,
        ttl_ms: int,
    ) -> None: ...

    async def acquire_url_lock(self, short_code: str, token: str, ttl_ms: int) -> bool: ...

    async def release_url_lock(self, short_code: str, token: str) -> bool: ...
