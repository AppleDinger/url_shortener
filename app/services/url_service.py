"""Application service for URL shortening, validation, and collision recovery."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.core.config import Settings
from app.core.logging import get_logger
from app.domain import base62
from app.domain.alias_validator import validate_custom_alias
from app.domain.exceptions import (
    AliasConflictError,
    DomainValidationError,
    PrimaryKeyCollisionError,
    ServiceUnavailableError,
    ShortCodeCollisionError,
)
from app.domain.models import UrlRecord
from app.domain.url_validator import validate_long_url
from app.repositories.protocols import UrlRepository
from app.services.id_allocator import HiLoIdAllocator

logger = get_logger(__name__)

MAX_INSERT_ATTEMPTS = 3


class UrlService:
    """Orchestrates URL/alias validation, ID allocation, and durable persistence."""

    def __init__(
        self,
        url_repo: UrlRepository,
        id_allocator: HiLoIdAllocator,
        settings: Settings,
    ) -> None:
        self._url_repo = url_repo
        self._id_allocator = id_allocator
        self._settings = settings

    def _format_short_url(self, short_code: str) -> str:
        return f"{self._settings.base_url.rstrip('/')}/{short_code}"

    async def create_short_url(
        self,
        *,
        long_url: str,
        custom_alias: str | None = None,
        ttl_seconds: int | None = None,
    ) -> tuple[UrlRecord, str]:
        """Validate inputs, persist a new short link, and return (record, short_url)."""
        validated_url = validate_long_url(
            long_url,
            max_length=self._settings.max_url_length,
            allow_private_urls=self._settings.allow_private_urls,
            block_self_redirects=self._settings.block_self_redirects,
            base_url=self._settings.base_url,
        )

        if ttl_seconds is not None and (
            isinstance(ttl_seconds, bool)
            or not isinstance(ttl_seconds, int)
            or ttl_seconds < self._settings.min_ttl_seconds
            or ttl_seconds > self._settings.max_ttl_seconds
        ):
            raise DomainValidationError(
                f"ttl_seconds must be between {self._settings.min_ttl_seconds} "
                f"and {self._settings.max_ttl_seconds}"
            )

        created_at = datetime.now(UTC)
        expires_at = (
            created_at + timedelta(seconds=ttl_seconds) if ttl_seconds is not None else None
        )

        if custom_alias is not None:
            alias = validate_custom_alias(custom_alias)
            url_id = await self._url_repo.next_custom_id()
            try:
                record = await self._url_repo.insert_url(
                    id=url_id,
                    short_code=alias,
                    long_url=validated_url,
                    is_custom_alias=True,
                    created_at=created_at,
                    expires_at=expires_at,
                )
            except ShortCodeCollisionError as exc:
                raise AliasConflictError(f"Alias '{alias}' is already in use") from exc
            return record, self._format_short_url(record.short_code)

        for attempt in range(1, MAX_INSERT_ATTEMPTS + 1):
            url_id = await self._id_allocator.next_id()
            short_code = base62.encode(url_id)
            try:
                record = await self._url_repo.insert_url(
                    id=url_id,
                    short_code=short_code,
                    long_url=validated_url,
                    is_custom_alias=False,
                    created_at=created_at,
                    expires_at=expires_at,
                )
                return record, self._format_short_url(record.short_code)
            except PrimaryKeyCollisionError as exc:
                logger.warning(
                    "id_allocator_pk_collision_retry",
                    attempt=attempt,
                    failed_id=exc.failed_id,
                )
                await self._id_allocator.reset_and_recover(exc.failed_id)
            except ShortCodeCollisionError:
                logger.warning(
                    "auto_short_code_collision_retry",
                    attempt=attempt,
                    short_code=short_code,
                )

        raise ServiceUnavailableError("Unable to allocate a unique short code")
