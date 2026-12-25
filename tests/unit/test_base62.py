"""Unit tests for the frozen Base62 codec."""

from __future__ import annotations

import pytest

from app.domain.base62 import (
    ALPHABET,
    BASE,
    FIRST_AUTO_ID,
    MAX_BIGINT,
    MAX_CUSTOM_ID,
    decode,
    encode,
)


def test_frozen_alphabet_and_bounds() -> None:
    assert ALPHABET == "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    assert len(ALPHABET) == 62
    assert BASE == 62
    assert FIRST_AUTO_ID == 62**6
    assert MAX_CUSTOM_ID == 62**6 - 1
    assert MAX_BIGINT == 2**63 - 1


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "0"),
        (1, "1"),
        (9, "9"),
        (10, "a"),
        (35, "z"),
        (36, "A"),
        (61, "Z"),
        (62, "10"),
        (MAX_CUSTOM_ID, "ZZZZZZ"),
        (FIRST_AUTO_ID, "1000000"),
        (FIRST_AUTO_ID + 999, "10000g7"),
        (62**7 - 1, "ZZZZZZZ"),
        (MAX_BIGINT, "aZl8N0y58M7"),
    ],
)
def test_encode_milestones(value: int, expected: str) -> None:
    assert encode(value) == expected
    assert decode(expected) == value


@pytest.mark.parametrize(
    "value",
    [
        0,
        1,
        61,
        62,
        63,
        3843,
        3844,
        100_000,
        MAX_CUSTOM_ID,
        FIRST_AUTO_ID,
        FIRST_AUTO_ID + 123_456,
        62**7 - 1,
        62**7,
        MAX_BIGINT - 1,
        MAX_BIGINT,
    ],
)
def test_encode_decode_round_trip(value: int) -> None:
    encoded = encode(value)
    assert decode(encoded) == value


@pytest.mark.parametrize("bad_value", [-1, -100, True, False, "10", 1.5, None])
def test_encode_rejects_invalid_inputs(bad_value: object) -> None:
    with pytest.raises(ValueError):
        encode(bad_value)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_code", ["", "abc-def", "abc_def", "abc!", " ", "0\n", 123, None])
def test_decode_rejects_invalid_inputs(bad_code: object) -> None:
    with pytest.raises(ValueError):
        decode(bad_code)  # type: ignore[arg-type]
