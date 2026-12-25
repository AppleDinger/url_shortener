"""Application service for link click and cache statistics."""

from __future__ import annotations

from datetime import UTC, datetime

from redis.exceptions import RedisError

from app.core.logging import get_logger
from app.domain.alias_validator import ALIAS_PATTERN
from app.domain.exceptions import NotFoundError, ServiceUnavailableError
from app.domain.models import PendingTelemetry, StatsSnapshot
from app.repositories.protocols import TelemetryRepository, UrlRepository

logger = get_logger(__name__)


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


class StatsService:
    """Computes monotonic URL statistics from PostgreSQL and Redis buffers."""

    def __init__(
        self,
        url_repo: UrlRepository,
        telemetry_repo: TelemetryRepository | None = None,
    ) -> None:
        self._url_repo = url_repo
        self._telemetry_repo = telemetry_repo

    async def get_stats(self, short_code: str) -> StatsSnapshot:
        """Return merged PostgreSQL + Redis pending/inflight statistics for short_code."""
        if ALIAS_PATTERN.fullmatch(short_code) is None:
            raise NotFoundError("Short URL not found")

        record = await self._url_repo.get_by_short_code(short_code)
        if record is None:
            raise NotFoundError("Short URL not found")

        pending = PendingTelemetry()
        if self._telemetry_repo is not None:
            try:
                pending = await self._telemetry_repo.read_inflight_and_pending_counts(short_code)
            except (RedisError, ServiceUnavailableError) as exc:
                logger.warning("stats_redis_fallback", short_code=short_code, error=str(exc))

        total_clicks = record.click_count + pending.clicks
        cache_hits = record.cache_hits + pending.hits
        cache_misses = record.cache_misses + pending.misses
        total_lookups = cache_hits + cache_misses
        cache_hit_ratio = 0.0 if total_lookups == 0 else round(cache_hits / total_lookups, 4)

        now = datetime.now(UTC)
        is_expired = record.expires_at is not None and _ensure_utc(record.expires_at) <= now

        return StatsSnapshot(
            short_code=record.short_code,
            long_url=record.long_url,
            is_custom_alias=record.is_custom_alias,
            total_clicks=total_clicks,
            cache_hits=cache_hits,
            cache_misses=cache_misses,
            cache_hit_ratio=cache_hit_ratio,
            created_at=record.created_at,
            expires_at=record.expires_at,
            last_accessed_at=_max_utc_datetime(
                record.last_accessed_at,
                pending.last_accessed_at,
            ),
            is_expired=is_expired,
        )
