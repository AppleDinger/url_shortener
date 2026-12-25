"""Adversarial and functional unit tests for SSRF-safe URL validation."""

from __future__ import annotations

import pytest

from app.domain.exceptions import InvalidUrlError
from app.domain.url_validator import validate_long_url


@pytest.mark.parametrize(
    "valid_url",
    [
        "https://example.com",
        "http://example.com/path?a=1&b=two#frag",
        "https://sub.domain.example.org:8443/v1/items",
        "https://xn--bcher-kva.example/path",
        "https://93.184.216.34/docs",
        "http://1.1.1.1:8080/dns",
        "https://[2606:2800:220:1:248:1893:25c8:1946]/",
        "HTTPS://EXAMPLE.COM/MixedCasePath",
    ],
)
def test_valid_public_urls_pass_and_preserve_verbatim(valid_url: str) -> None:
    assert validate_long_url(valid_url) == valid_url


def test_max_url_length_boundary() -> None:
    prefix = "https://example.com/"
    at_limit = prefix + ("a" * (2048 - len(prefix)))
    over_limit = at_limit + "a"

    assert len(at_limit) == 2048
    assert validate_long_url(at_limit) == at_limit

    with pytest.raises(InvalidUrlError) as exc_info:
        validate_long_url(over_limit)
    assert exc_info.value.status_code == 422
    assert exc_info.value.error_code == "invalid_url"


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        " https://example.com",
        "https://example.com ",
        "javascript:alert(1)",
        "JAVASCRIPT:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "file:///etc/passwd",
        "ftp://example.com/file",
        "vbscript:msgbox(1)",
        "//evil.com/path",
        "https://example.com/\r\nX-Injected: true",
        "https://example.com/\n",
        "https://example.com/\t",
        "https://example.com/\x00",
        "https://example.com/\x7f",
        "https://example.com\\@evil.com",
        "https://127.0.0.1@example.com/",
        "https://user:pass@example.com/",
        "https://example.com:99999/",
        "https://example.com:0/",
        "https://example.com:abc/",
        "https://[fe80::1%25eth0]/",
        "https://example..com/",
        "https://example.com../",
        "https://-bad.example.com/",
        "https://bad-.example.com/",
        "https://example.123/",
        "https://127.0.0.08/",
        "https://" + ("a." * 128) + "com/",
        123,
        None,
    ],
)
@pytest.mark.parametrize("allow_private", [False, True])
def test_always_blocked_vectors_fail_regardless_of_allow_private(
    bad_url: object,
    allow_private: bool,
) -> None:
    with pytest.raises(InvalidUrlError) as exc_info:
        validate_long_url(bad_url, allow_private_urls=allow_private)  # type: ignore[arg-type]
    assert exc_info.value.status_code == 422
    assert exc_info.value.error_code == "invalid_url"


@pytest.mark.parametrize(
    "ssrf_url",
    [
        "http://127.0.0.1/",
        "http://127.1/",
        "http://127.0.1/",
        "http://2130706433/",
        "http://0x7f000001/",
        "http://0177.0.0.1/",
        "http://0177.1/",
        "http://[::1]/",
        "http://10.0.0.1/",
        "http://172.16.0.1/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[fe80::1]/",
        "http://0.0.0.0/",
        "http://[::]/",
        "http://100.64.0.1/",
        "http://[fc00::1]/",
        "http://[fd00::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[0:0:0:0:0:ffff:7f00:1]/",
        "http://localhost/admin",
        "http://localhost./admin",
        "http://api.localhost/admin",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://intranet/dashboard",
    ],
)
def test_private_and_ssrf_targets_blocked_by_default(ssrf_url: str) -> None:
    with pytest.raises(InvalidUrlError) as exc_info:
        validate_long_url(ssrf_url, allow_private_urls=False, block_self_redirects=False)
    assert exc_info.value.error_code == "invalid_url"


@pytest.mark.parametrize(
    "private_url",
    [
        "http://127.0.0.1:9000/callback",
        "http://10.0.0.5/internal",
        "http://100.64.0.1/cgnat",
        "http://[::1]:9000/",
        "http://localhost:9000/health",
        "http://intranet/dashboard",
    ],
)
def test_allow_private_urls_relaxes_ip_and_localhost_checks_only(private_url: str) -> None:
    assert (
        validate_long_url(
            private_url,
            allow_private_urls=True,
            block_self_redirects=True,
            base_url="http://localhost:8080",
        )
        == private_url
    )


@pytest.mark.parametrize(
    ("candidate", "base_url"),
    [
        ("http://localhost:8080/abc", "http://localhost:8080"),
        ("https://localhost:8080/abc", "http://localhost:8080"),
        ("http://LOCALHOST.:8080/abc", "http://localhost:8080"),
        ("https://short.example.com/abc", "https://short.example.com"),
        ("https://short.example.com:443/abc", "https://short.example.com"),
        ("http://short.example.com:80/abc", "http://short.example.com"),
    ],
)
def test_self_redirect_blocked_even_when_allow_private_true(
    candidate: str,
    base_url: str,
) -> None:
    with pytest.raises(InvalidUrlError) as exc_info:
        validate_long_url(
            candidate,
            allow_private_urls=True,
            block_self_redirects=True,
            base_url=base_url,
        )
    assert exc_info.value.error_code == "invalid_url"


def test_self_redirect_can_be_disabled() -> None:
    url = "http://localhost:8080/abc"
    assert (
        validate_long_url(
            url,
            allow_private_urls=True,
            block_self_redirects=False,
            base_url="http://localhost:8080",
        )
        == url
    )
