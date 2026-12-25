"""Unit tests for custom alias syntax and reserved-slug validation."""

from __future__ import annotations

import pytest

from app.domain.alias_validator import RESERVED_SLUGS, validate_custom_alias
from app.domain.exceptions import AliasValidationError, ReservedAliasError


def test_reserved_slugs_set_contains_all_12_frozen_entries() -> None:
    assert len(RESERVED_SLUGS) == 12
    assert RESERVED_SLUGS == {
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


@pytest.mark.parametrize("slug", sorted(RESERVED_SLUGS))
def test_reserved_slugs_reject_exact_and_case_variants(slug: str) -> None:
    for candidate in (slug, slug.upper(), slug.capitalize()):
        with pytest.raises(ReservedAliasError) as exc_info:
            validate_custom_alias(candidate)
        assert exc_info.value.status_code == 422
        assert exc_info.value.error_code == "reserved_alias"


@pytest.mark.parametrize(
    "alias",
    [
        "abc",
        "AbC",
        "my-link_1",
        "a" * 32,
        "A1_b2-C3",
        "000",
    ],
)
def test_valid_aliases_pass_and_preserve_case(alias: str) -> None:
    assert validate_custom_alias(alias) == alias


def test_alias_case_preservation_distinguishes_case() -> None:
    assert validate_custom_alias("AbC") != validate_custom_alias("abc")


@pytest.mark.parametrize(
    "bad_alias",
    [
        "",
        "ab",
        "a" * 33,
        "abc\n",
        " abc",
        "abc ",
        "a/b",
        "a.b",
        "foo bar",
        "foo@bar",
        "foo!bar",
        "../admin",
        123,
        None,
    ],
)
def test_invalid_aliases_raise_validation_error(bad_alias: object) -> None:
    with pytest.raises(AliasValidationError) as exc_info:
        validate_custom_alias(bad_alias)  # type: ignore[arg-type]
    assert exc_info.value.status_code == 422
    assert exc_info.value.error_code == "validation_error"
