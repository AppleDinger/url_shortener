"""Pure bijective Base62 encoder/decoder with frozen alphabet and namespace bounds."""

from __future__ import annotations

ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
BASE = 62
FIRST_AUTO_ID = 62**6  # 56_800_235_584 -> "1000000" (7 chars)
MAX_CUSTOM_ID = FIRST_AUTO_ID - 1  # 56_800_235_583 -> "ZZZZZZ" (6 chars)
MAX_BIGINT = 2**63 - 1

_CHAR_TO_VAL: dict[str, int] = {ch: idx for idx, ch in enumerate(ALPHABET)}


def encode(value: int) -> str:
    """Encode a non-negative integer into a Base62 string."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("Base62 encode requires a non-negative integer")
    if value == 0:
        return ALPHABET[0]

    chars: list[str] = []
    remaining = value
    while remaining > 0:
        remaining, rem = divmod(remaining, BASE)
        chars.append(ALPHABET[rem])
    chars.reverse()
    return "".join(chars)


def decode(code: str) -> int:
    """Decode a Base62 string back into its non-negative integer value."""
    if not isinstance(code, str) or not code:
        raise ValueError("Base62 decode requires a non-empty string")

    total = 0
    for ch in code:
        digit = _CHAR_TO_VAL.get(ch)
        if digit is None:
            raise ValueError(f"Invalid Base62 character: {ch!r}")
        total = total * BASE + digit
    return total
