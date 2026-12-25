"""Domain exceptions mapped to the locked snake_case API error taxonomy."""

from __future__ import annotations


class DomainError(Exception):
    """Base class for HTTP-mapped domain exceptions."""

    status_code: int = 500
    error_code: str = "internal_error"

    def __init__(
        self,
        detail: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        if status_code is not None:
            self.status_code = status_code
        if error_code is not None:
            self.error_code = error_code
        self.headers = dict(headers) if headers else None


class DomainValidationError(DomainError):
    status_code = 422
    error_code = "validation_error"


class InvalidUrlError(DomainError):
    status_code = 422
    error_code = "invalid_url"


class AliasValidationError(DomainError):
    status_code = 422
    error_code = "validation_error"


class ReservedAliasError(DomainError):
    status_code = 422
    error_code = "reserved_alias"


class AliasConflictError(DomainError):
    status_code = 409
    error_code = "conflict"


class NotFoundError(DomainError):
    status_code = 404
    error_code = "not_found"


class UrlGoneError(DomainError):
    status_code = 410
    error_code = "gone"


class RateLimitedError(DomainError):
    status_code = 429
    error_code = "rate_limited"


class ServiceUnavailableError(DomainError):
    status_code = 503
    error_code = "service_unavailable"


class InternalError(DomainError):
    status_code = 500
    error_code = "internal_error"


class PrimaryKeyCollisionError(Exception):
    """Internal repository signal for urls_pkey collisions during ID recovery."""

    def __init__(self, failed_id: int) -> None:
        super().__init__(f"Primary key collision for id={failed_id}")
        self.failed_id = failed_id


class ShortCodeCollisionError(Exception):
    """Internal repository signal for uq_urls_short_code conflicts."""

    def __init__(self, short_code: str) -> None:
        super().__init__(f"Short code collision for short_code={short_code}")
        self.short_code = short_code
