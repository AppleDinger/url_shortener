"""Typed application configuration loaded from environment variables."""

from __future__ import annotations

import os
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_replica_id() -> str:
    return os.getenv("HOSTNAME") or "api-local"


class Settings(BaseSettings):
    """Runtime settings for the URL shortener API service."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    replica_id: str = Field(default_factory=_default_replica_id)
    base_url: str = "http://localhost:8080"

    database_url: str = "postgresql://shortener:shortener@localhost:5432/shortener"
    redis_url: str = "redis://localhost:6379/0"

    db_pool_min_size: int = Field(default=2, ge=1)
    db_pool_max_size: int = Field(default=10, ge=1)
    db_command_timeout_seconds: float = Field(default=2.0, gt=0)
    redis_socket_timeout_seconds: float = Field(default=1.0, gt=0)
    redis_max_connections: int = Field(default=50, ge=1)
    health_check_timeout_seconds: float = Field(default=1.5, gt=0)

    max_url_length: int = Field(default=2048, ge=1)
    min_ttl_seconds: int = Field(default=60, ge=1)
    max_ttl_seconds: int = Field(default=157680000, ge=1)
    allow_private_urls: bool = False
    block_self_redirects: bool = True

    id_block_size: int = Field(default=1000, ge=1)
    id_recovery_margin: int = Field(default=10000, ge=1)

    log_level: str = "INFO"

    @field_validator("replica_id")
    @classmethod
    def _normalize_replica_id(cls, value: str) -> str:
        stripped = value.strip()
        return stripped or _default_replica_id()

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        stripped = value.strip()
        parsed = urlsplit(stripped)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("base_url must use http or https scheme")
        if not parsed.hostname:
            raise ValueError("base_url must include a non-empty host")
        if parsed.query or parsed.fragment:
            raise ValueError("base_url must not include query parameters or fragments")
        return stripped.rstrip("/")

    @model_validator(mode="after")
    def _validate_bounds(self) -> Settings:
        if self.min_ttl_seconds > self.max_ttl_seconds:
            raise ValueError("min_ttl_seconds must be less than or equal to max_ttl_seconds")
        if self.db_pool_min_size > self.db_pool_max_size:
            raise ValueError("db_pool_min_size must be less than or equal to db_pool_max_size")
        return self


def get_settings() -> Settings:
    """Return validated settings from the current environment."""
    return Settings()
