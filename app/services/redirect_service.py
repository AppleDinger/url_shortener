"""Application service for Cache-Aside redirection, stampede locking, and fail-open."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from redis.exceptions import RedisError

from app.core.config import Settings
from app.core.logging import get_logger
from app.domain.alias_validator import ALIAS_PATTERN
from app.domain.exceptions import (
    DomainValidationError,
    NotFoundError,
    ServiceUnavailableError,
    UrlGoneError,
)
from app.domain.models import (
    EXPIRED_410_SENTINEL,
    NEGATIVE_404_SENTINEL,
    CacheLookupResult,
    UrlRecord,
)
from app.repositories.cache import compute_cache_ttl_ms
from app.repositories.protocols import CacheRepository, TelemetryRepository, UrlRepository

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class RedirectResult:
    """Resolved redirect target and HTTP response metadata."""

    long_url: str
    status_code: int
    cache_status: str
    cache_control: str


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _build_cache_control(
    status_code: int,
    expires_at: datetime | None,
    now: datetime,
    redirect_301_max_age: int,
) -> str:
    if status_code == 302:
        return "private, no-store"
    if expires_at is None:
        return f"public, max-age={redirect_301_max_age}"
    remaining = max(0, int((_ensure_utc(expires_at) - now).total_seconds()))
    max_age = min(redirect_301_max_age, remaining)
    return f"public, max-age={max_age}"


def _bypass_headers(cache_status: str = "BYPASS") -> dict[str, str]:
    return {"X-Cache": cache_status, "Cache-Control": "no-store"}


class RedirectService:
    """Resolves short codes using Redis Cache-Aside, stampede locks, and PG fallback."""

    def __init__(
        self,
        url_repo: UrlRepository,
        cache_repo: CacheRepository | None,
        settings: Settings,
        telemetry_repo: TelemetryRepository | None = None,
    ) -> None:
        self._url_repo = url_repo
        self._cache_repo = cache_repo
        self._settings = settings
        self._telemetry_repo = telemetry_repo

    async def resolve_redirect(
        self,
        short_code: str,
        *,
        redirect_override: int | None = None,
    ) -> RedirectResult:
        """Resolve short_code to a RedirectResult or raise 404/410/422 DomainError."""
        if redirect_override is not None:
            if isinstance(redirect_override, bool) or redirect_override not in (301, 302):
                raise DomainValidationError("Query parameter 'redirect' must be 301 or 302")
            status_code = redirect_override
        else:
            status_code = self._settings.redirect_status_code

        if ALIAS_PATTERN.fullmatch(short_code) is None:
            raise NotFoundError("Short URL not found", headers=_bypass_headers("BYPASS"))

        result = await self._resolve_active_target(short_code, status_code)
        return await self._record_active_redirect(short_code, result)

    async def _resolve_active_target(
        self,
        short_code: str,
        status_code: int,
    ) -> RedirectResult:
        if self._cache_repo is None:
            return await self._resolve_from_db(short_code, status_code, cache_status="BYPASS")

        try:
            entry = await self._cache_repo.get_url_entry(short_code)
        except (RedisError, ServiceUnavailableError) as exc:
            logger.warning("redis_cache_bypass", short_code=short_code, error=str(exc))
            return await self._resolve_from_db(short_code, status_code, cache_status="BYPASS")

        if entry is not None:
            handled = await self._handle_cache_hit(entry, short_code, status_code)
            if handled is not None:
                return handled

        return await self._handle_cache_miss(self._cache_repo, short_code, status_code)

    async def _record_active_redirect(
        self,
        short_code: str,
        result: RedirectResult,
    ) -> RedirectResult:
        if self._telemetry_repo is not None:
            await self._telemetry_repo.record_redirect(
                short_code,
                result.cache_status,
                datetime.now(UTC).timestamp(),
            )
        return result

    async def _handle_cache_hit(
        self,
        entry: CacheLookupResult,
        short_code: str,
        status_code: int,
    ) -> RedirectResult | None:
        if entry.status == "not_found":
            raise NotFoundError("Short URL not found", headers=_bypass_headers("NEG-HIT"))
        if entry.status == "gone":
            raise UrlGoneError("Short URL has expired", headers=_bypass_headers("EXPIRED-HIT"))
        if entry.long_url is None:
            return None

        now = datetime.now(UTC)
        if entry.expires_at is not None and _ensure_utc(entry.expires_at) <= now:
            await self._overwrite_expired_sentinel(short_code)
            raise UrlGoneError("Short URL has expired", headers=_bypass_headers("EXPIRED-HIT"))

        return RedirectResult(
            long_url=entry.long_url,
            status_code=status_code,
            cache_status="HIT",
            cache_control=_build_cache_control(
                status_code,
                entry.expires_at,
                now,
                self._settings.redirect_301_max_age,
            ),
        )

    async def _handle_cache_miss(
        self,
        cache_repo: CacheRepository,
        short_code: str,
        status_code: int,
    ) -> RedirectResult:
        lock_token = uuid.uuid4().hex
        try:
            acquired = await cache_repo.acquire_url_lock(
                short_code,
                lock_token,
                self._settings.lock_ttl_ms,
            )
        except (RedisError, ServiceUnavailableError) as exc:
            logger.warning("redis_cache_bypass", short_code=short_code, error=str(exc))
            return await self._resolve_from_db(short_code, status_code, cache_status="BYPASS")

        if acquired:
            try:
                try:
                    entry = await cache_repo.get_url_entry(short_code)
                except (RedisError, ServiceUnavailableError) as exc:
                    logger.warning("redis_cache_bypass", short_code=short_code, error=str(exc))
                    return await self._resolve_from_db(
                        short_code, status_code, cache_status="BYPASS"
                    )

                if entry is not None:
                    handled = await self._handle_cache_hit(entry, short_code, status_code)
                    if handled is not None:
                        return handled

                return await self._load_and_backfill(short_code, status_code)
            finally:
                await self._release_lock_safe(short_code, lock_token)

        for _ in range(self._settings.lock_wait_attempts):
            await asyncio.sleep(self._settings.lock_wait_sleep_ms / 1000.0)
            try:
                entry = await cache_repo.get_url_entry(short_code)
            except (RedisError, ServiceUnavailableError) as exc:
                logger.warning("redis_cache_bypass", short_code=short_code, error=str(exc))
                return await self._resolve_from_db(short_code, status_code, cache_status="BYPASS")

            if entry is not None:
                handled = await self._handle_cache_hit(entry, short_code, status_code)
                if handled is not None:
                    return handled

        return await self._load_and_backfill(short_code, status_code)

    async def _load_and_backfill(self, short_code: str, status_code: int) -> RedirectResult:
        record = await self._url_repo.get_by_short_code(short_code)
        now = datetime.now(UTC)

        if record is None:
            await self._write_negative_if_absent_safe(
                short_code,
                NEGATIVE_404_SENTINEL,
                self._settings.cache_negative_404_ttl_seconds,
            )
            raise NotFoundError("Short URL not found", headers=_bypass_headers("MISS"))

        if record.expires_at is not None and _ensure_utc(record.expires_at) <= now:
            await self._write_negative_if_absent_safe(
                short_code,
                EXPIRED_410_SENTINEL,
                self._settings.cache_expired_410_ttl_seconds,
            )
            raise UrlGoneError("Short URL has expired", headers=_bypass_headers("MISS"))

        await self._write_positive_safe(record, now)
        return RedirectResult(
            long_url=record.long_url,
            status_code=status_code,
            cache_status="MISS",
            cache_control=_build_cache_control(
                status_code,
                record.expires_at,
                now,
                self._settings.redirect_301_max_age,
            ),
        )

    async def _resolve_from_db(
        self,
        short_code: str,
        status_code: int,
        *,
        cache_status: str,
    ) -> RedirectResult:
        record = await self._url_repo.get_by_short_code(short_code)
        now = datetime.now(UTC)

        if record is None:
            raise NotFoundError("Short URL not found", headers=_bypass_headers(cache_status))

        if record.expires_at is not None and _ensure_utc(record.expires_at) <= now:
            raise UrlGoneError("Short URL has expired", headers=_bypass_headers(cache_status))

        return RedirectResult(
            long_url=record.long_url,
            status_code=status_code,
            cache_status=cache_status,
            cache_control=_build_cache_control(
                status_code,
                record.expires_at,
                now,
                self._settings.redirect_301_max_age,
            ),
        )

    async def _overwrite_expired_sentinel(self, short_code: str) -> None:
        if self._cache_repo is None:
            return
        ttl_ms = compute_cache_ttl_ms(
            self._settings.cache_expired_410_ttl_seconds,
            self._settings.cache_ttl_jitter_ratio,
        )
        try:
            await self._cache_repo.set_sentinel(short_code, EXPIRED_410_SENTINEL, ttl_ms)
        except (RedisError, ServiceUnavailableError) as exc:
            logger.warning("redis_cache_bypass", short_code=short_code, error=str(exc))

    async def _write_positive_safe(self, record: UrlRecord, now: datetime) -> None:
        if self._cache_repo is None:
            return
        ttl_ms = compute_cache_ttl_ms(
            self._settings.cache_positive_ttl_seconds,
            self._settings.cache_ttl_jitter_ratio,
            record.expires_at,
            now=now,
        )
        if ttl_ms <= 0:
            return
        try:
            await self._cache_repo.set_positive_url(
                record.short_code,
                record.long_url,
                record.expires_at,
                ttl_ms,
            )
        except (RedisError, ServiceUnavailableError) as exc:
            logger.warning("redis_cache_bypass", short_code=record.short_code, error=str(exc))

    async def _write_negative_if_absent_safe(
        self,
        short_code: str,
        sentinel: str,
        base_seconds: int,
    ) -> None:
        if self._cache_repo is None:
            return
        ttl_ms = compute_cache_ttl_ms(base_seconds, self._settings.cache_ttl_jitter_ratio)
        try:
            await self._cache_repo.set_negative_if_absent(short_code, sentinel, ttl_ms)
        except (RedisError, ServiceUnavailableError) as exc:
            logger.warning("redis_cache_bypass", short_code=short_code, error=str(exc))

    async def _release_lock_safe(self, short_code: str, lock_token: str) -> None:
        if self._cache_repo is None:
            return
        try:
            await self._cache_repo.release_url_lock(short_code, lock_token)
        except (RedisError, ServiceUnavailableError) as exc:
            logger.warning("redis_cache_bypass", short_code=short_code, error=str(exc))
