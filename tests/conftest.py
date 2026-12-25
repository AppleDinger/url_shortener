"""Shared pytest fixtures and settings factories."""

from __future__ import annotations

from typing import Any

import pytest

from app.core.config import Settings


def make_settings(**overrides: Any) -> Settings:
    """Build deterministic Settings without reading host .env files."""
    defaults: dict[str, Any] = {
        "replica_id": "api-test-1",
        "base_url": "http://localhost:8080",
        "min_ttl_seconds": 60,
        "max_ttl_seconds": 157680000,
        "health_check_timeout_seconds": 0.2,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


@pytest.fixture
def test_settings() -> Settings:
    """Default unit-test Settings instance."""
    return make_settings()
