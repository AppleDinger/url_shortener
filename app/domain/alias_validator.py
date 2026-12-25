"""Custom alias syntax and reserved-slug validation."""

from __future__ import annotations

import re

from app.domain.exceptions import AliasValidationError, ReservedAliasError

ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9_-]{3,32}$")

RESERVED_SLUGS: frozenset[str] = frozenset(
    {
        "healthz",
        "livez",
        "readyz",
        "api",
        "docs",
        "redoc",
        "openapi.json",
        "metrics",
        "static",
        "favicon.ico",
        "robots.txt",
        "admin",
    }
)


def validate_custom_alias(alias: str) -> str:
    """Validate a custom alias against reserved slugs and syntax rules."""
    if not isinstance(alias, str):
        raise AliasValidationError("Custom alias must be a string")

    if alias.lower() in RESERVED_SLUGS:
        raise ReservedAliasError(f"Custom alias '{alias}' is reserved")

    # fullmatch avoids the '$' trailing-newline trap in Python regexes.
    if ALIAS_PATTERN.fullmatch(alias) is None:
        raise AliasValidationError(
            "Custom alias must be 3-32 characters matching ^[A-Za-z0-9_-]{3,32}$"
        )

    return alias
