"""Redis-backed NO-TTL click and cache telemetry repository."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger
from app.domain.exceptions import ServiceUnavailableError
from app.domain.models import PendingTelemetry
from app.repositories.redis_scripts import RedisScripts

logger = get_logger(__name__)

CLICKS_PENDING_KEY = "{stats}:clicks:pending"
HITS_PENDING_KEY = "{stats}:hits:pending"
MISSES_PENDING_KEY = "{stats}:misses:pending"
LAST_ACCESS_PENDING_KEY = "{stats}:last_access:pending"
INFLIGHT_KEYS_SET = "{stats}:inflight_keys"
INFLIGHT_SEQ_KEY = "{stats}:flush_seq"
FLUSH_LOCK_KEY = "lock:stats:flush"

_PENDING_KEYS_BY_KIND: tuple[tuple[str, str], ...] = (
    ("clicks", CLICKS_PENDING_KEY),
    ("hits", HITS_PENDING_KEY),
    ("misses", MISSES_PENDING_KEY),
    ("last_access", LAST_ACCESS_PENDING_KEY),
)
_VALID_KINDS = frozenset(kind for kind, _ in _PENDING_KEYS_BY_KIND)


def inflight_key_for(kind: str, replica_id: str, seq: int | str) -> str:
    """Return the cluster-hash-tagged inflight hash key for a kind/replica/seq."""
    return f"{{stats}}:{kind}:inflight:{replica_id}:{seq}"


def _kind_from_inflight_key(key: str) -> str | None:
    if not key.startswith("{stats}:"):
        return None
    rest = key[len("{stats}:") :]
    kind, sep, _ = rest.partition(":inflight:")
    if sep and kind in _VALID_KINDS:
        return kind
    return None


@dataclass(slots=True)
class _AggregatedTelemetry:
    clicks: int = 0
    hits: int = 0
    misses: int = 0
    last_access_ts: float | None = None


class RedisTelemetryRepository:
    """NO-TTL Redis telemetry buffer with Lua inflight rotation and HSCAN draining."""

    def __init__(self, redis: Redis, scripts: RedisScripts) -> None:
        self._redis = redis
        self._scripts = scripts

    async def record_redirect(self, short_code: str, cache_status: str, now_ts: float) -> None:
        """Best-effort atomic pipeline recording click, hit/miss, and max access timestamp."""
        try:
            async with self._redis.pipeline(transaction=False) as pipe:
                pipe.hincrby(CLICKS_PENDING_KEY, short_code, 1)
                if cache_status == "HIT":
                    pipe.hincrby(HITS_PENDING_KEY, short_code, 1)
                else:
                    pipe.hincrby(MISSES_PENDING_KEY, short_code, 1)
                await self._scripts.hset_max(
                    LAST_ACCESS_PENDING_KEY,
                    short_code,
                    f"{now_ts:.6f}",
                    client=pipe,
                )
                await pipe.execute()
        except (RedisError, ServiceUnavailableError) as exc:
            logger.warning("telemetry_record_failed", short_code=short_code, error=str(exc))

    async def swap_all_pending(self, replica_id: str, seq: int | None = None) -> list[str]:
        """Atomically rotate all non-empty pending hashes into non-colliding inflight keys."""
        rotated: list[str] = []
        tag = f"{replica_id}:{seq}" if seq is not None else replica_id
        for kind, pending_key in _PENDING_KEYS_BY_KIND:
            try:
                while await self._redis.exists(pending_key):
                    flush_seq = await self._redis.incr(INFLIGHT_SEQ_KEY)
                    inflight_key = inflight_key_for(kind, tag, flush_seq)
                    swapped = await self._scripts.swap_pending(
                        pending_key,
                        inflight_key,
                        INFLIGHT_KEYS_SET,
                    )
                    if swapped:
                        rotated.append(inflight_key)
                        break
            except RedisError as exc:
                raise ServiceUnavailableError("Telemetry store is unavailable") from exc
        return rotated

    async def read_inflight_and_pending_counts(self, short_code: str) -> PendingTelemetry:
        """Sum pending and inflight Redis telemetry deltas for short_code."""
        try:
            inflight_keys = sorted(await self._redis.smembers(INFLIGHT_KEYS_SET))
            specs: list[tuple[str, str]] = list(_PENDING_KEYS_BY_KIND)
            for key in inflight_keys:
                kind = _kind_from_inflight_key(key)
                if kind is not None:
                    specs.append((kind, key))

            async with self._redis.pipeline(transaction=False) as pipe:
                for _, key in specs:
                    pipe.hget(key, short_code)
                values = await pipe.execute()
        except RedisError as exc:
            raise ServiceUnavailableError("Telemetry store is unavailable") from exc

        clicks = 0
        hits = 0
        misses = 0
        max_ts: float | None = None

        for (kind, _), raw in zip(specs, values, strict=True):
            if raw is None:
                continue
            if kind == "clicks":
                clicks += int(raw)
            elif kind == "hits":
                hits += int(raw)
            elif kind == "misses":
                misses += int(raw)
            elif kind == "last_access":
                ts = float(raw)
                max_ts = ts if max_ts is None else max(max_ts, ts)

        last_accessed_at = datetime.fromtimestamp(max_ts, tz=UTC) if max_ts is not None else None
        return PendingTelemetry(
            clicks=clicks,
            hits=hits,
            misses=misses,
            last_accessed_at=last_accessed_at,
        )

    async def drain_inflight(
        self,
        pg_flush_fn: Callable[
            [Sequence[tuple[str, int, int, int, datetime | None]]], Awaitable[int]
        ],
        batch_size: int = 500,
        lock_ttl_ms: int = 30_000,
    ) -> int:
        """HSCAN inflight hashes under a distributed lock, flush to PG, and remove keys."""
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        if lock_ttl_ms < 1:
            raise ValueError("lock_ttl_ms must be at least 1")

        lock_token = uuid.uuid4().hex
        try:
            acquired = await self._redis.set(
                FLUSH_LOCK_KEY,
                lock_token,
                nx=True,
                px=lock_ttl_ms,
            )
        except RedisError as exc:
            raise ServiceUnavailableError("Telemetry store is unavailable") from exc

        if not acquired:
            return 0

        try:
            try:
                inflight_keys = sorted(await self._redis.smembers(INFLIGHT_KEYS_SET))
            except RedisError as exc:
                raise ServiceUnavailableError("Telemetry store is unavailable") from exc

            if not inflight_keys:
                return 0

            aggregated: dict[str, _AggregatedTelemetry] = {}
            try:
                for key in inflight_keys:
                    kind = _kind_from_inflight_key(key)
                    if kind is None:
                        continue
                    async for short_code, raw_val in self._redis.hscan_iter(key, count=batch_size):
                        entry = aggregated.setdefault(str(short_code), _AggregatedTelemetry())
                        if kind == "clicks":
                            entry.clicks += int(raw_val)
                        elif kind == "hits":
                            entry.hits += int(raw_val)
                        elif kind == "misses":
                            entry.misses += int(raw_val)
                        elif kind == "last_access":
                            ts = float(raw_val)
                            entry.last_access_ts = (
                                ts
                                if entry.last_access_ts is None
                                else max(entry.last_access_ts, ts)
                            )
            except RedisError as exc:
                raise ServiceUnavailableError("Telemetry store is unavailable") from exc

            items: list[tuple[str, int, int, int, datetime | None]] = [
                (
                    short_code,
                    entry.clicks,
                    entry.hits,
                    entry.misses,
                    datetime.fromtimestamp(entry.last_access_ts, tz=UTC)
                    if entry.last_access_ts is not None
                    else None,
                )
                for short_code, entry in sorted(aggregated.items(), key=lambda pair: pair[0])
            ]

            flushed_rows = 0
            for idx in range(0, len(items), batch_size):
                chunk = items[idx : idx + batch_size]
                flushed_rows += await pg_flush_fn(chunk)

            try:
                async with self._redis.pipeline(transaction=False) as pipe:
                    pipe.srem(INFLIGHT_KEYS_SET, *inflight_keys)
                    pipe.delete(*inflight_keys)
                    await pipe.execute()
            except RedisError as exc:
                raise ServiceUnavailableError("Telemetry store is unavailable") from exc

            return flushed_rows
        finally:
            try:
                await self._scripts.unlock_if_match(FLUSH_LOCK_KEY, lock_token)
            except ServiceUnavailableError as exc:
                logger.warning("telemetry_flush_unlock_failed", error=str(exc))
