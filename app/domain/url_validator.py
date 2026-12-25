"""Layered SSRF-safe URL validator without DNS syscalls or URL mutation."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

from app.domain.exceptions import InvalidUrlError

_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_DEC_PART_RE = re.compile(r"^(?:0|[1-9][0-9]*)$")
_OCT_PART_RE = re.compile(r"^0[0-7]+$")
_HEX_PART_RE = re.compile(r"^0[xX][0-9a-fA-F]+$")


def _parse_legacy_ipv4_part(part: str) -> int | None:
    if _HEX_PART_RE.fullmatch(part):
        return int(part, 16)
    if _OCT_PART_RE.fullmatch(part):
        return int(part, 8)
    if _DEC_PART_RE.fullmatch(part):
        return int(part, 10)
    return None


def _parse_legacy_ipv4_literal(host: str) -> ipaddress.IPv4Address | None:
    """Parse decimal, hex, octal, or shorthand IPv4 literals per POSIX inet_aton."""
    parts = host.split(".")
    if not (1 <= len(parts) <= 4):
        return None

    values: list[int] = []
    for part in parts:
        parsed = _parse_legacy_ipv4_part(part)
        if parsed is None:
            return None
        values.append(parsed)

    for prefix_val in values[:-1]:
        if not (0 <= prefix_val <= 255):
            return None

    last_limit = 256 ** (5 - len(values))
    if not (0 <= values[-1] < last_limit):
        return None

    addr_int = values[-1]
    for idx, prefix_val in enumerate(values[:-1]):
        addr_int |= prefix_val << (8 * (3 - idx))

    return ipaddress.IPv4Address(addr_int)


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return _parse_legacy_ipv4_literal(host)


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        not ip.is_global
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
        or ip.is_private
    )


def _effective_port(scheme: str, port: int | None) -> int:
    if port is not None:
        return port
    return 443 if scheme == "https" else 80


def validate_long_url(
    raw_url: str,
    *,
    max_length: int = 2048,
    allow_private_urls: bool = False,
    block_self_redirects: bool = True,
    base_url: str = "http://localhost:8080",
) -> str:
    """Validate an untrusted destination URL and return it verbatim if safe."""
    if not isinstance(raw_url, str) or not raw_url:
        raise InvalidUrlError("URL must be a non-empty string")

    if len(raw_url) > max_length:
        raise InvalidUrlError(f"URL exceeds maximum length of {max_length} characters")

    if raw_url != raw_url.strip():
        raise InvalidUrlError("URL must not contain leading or trailing whitespace")

    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_url):
        raise InvalidUrlError("URL must not contain control characters")

    if "\\" in raw_url:
        raise InvalidUrlError("URL must not contain backslashes")

    if raw_url.startswith("//"):
        raise InvalidUrlError("Protocol-relative URLs are not allowed")

    parsed = urlsplit(raw_url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.netloc:
        raise InvalidUrlError("URL must use http or https scheme with a valid host")

    if "@" in parsed.netloc:
        raise InvalidUrlError("URLs containing userinfo (@) are not allowed")

    try:
        port = parsed.port
    except ValueError as exc:
        raise InvalidUrlError("URL contains an invalid port") from exc

    if port is not None and not (1 <= port <= 65535):
        raise InvalidUrlError("URL port must be between 1 and 65535")

    raw_host = parsed.hostname
    if not raw_host or "%" in raw_host or ".." in raw_host:
        raise InvalidUrlError("URL contains an invalid host")

    host = raw_host.rstrip(".").lower()
    if not host:
        raise InvalidUrlError("URL contains an empty host")

    if block_self_redirects:
        base_parsed = urlsplit(base_url)
        base_scheme = base_parsed.scheme.lower()
        base_host = (base_parsed.hostname or "").rstrip(".").lower()
        base_port = _effective_port(base_scheme, base_parsed.port)
        if (host, _effective_port(scheme, port)) == (base_host, base_port):
            raise InvalidUrlError("Shortening URLs pointing to this service is not allowed")

    ip = _parse_ip_literal(host)
    if ip is not None:
        if not allow_private_urls and _is_disallowed_ip(ip):
            raise InvalidUrlError("Private, loopback, or non-global IP targets are not allowed")
        return raw_url

    if len(host) > 253:
        raise InvalidUrlError("Hostname exceeds maximum length of 253 characters")

    labels = host.split(".")
    if any(_HOSTNAME_LABEL_RE.fullmatch(label) is None for label in labels):
        raise InvalidUrlError("URL contains a malformed hostname")

    if labels[-1].isdigit():
        raise InvalidUrlError("URL hostname cannot end with an all-numeric label")

    if not allow_private_urls:
        if (
            host == "localhost"
            or host.endswith(".localhost")
            or host == "metadata.google.internal"
            or len(labels) < 2
        ):
            raise InvalidUrlError("Localhost and internal single-label hostnames are not allowed")

    return raw_url
