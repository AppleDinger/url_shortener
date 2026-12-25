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

    redirect_status_code: int = 302
    redirect_301_max_age: int = Field(default=300, ge=0)
    cache_positive_ttl_seconds: int = Field(default=3600, ge=1)
    cache_negative_404_ttl_seconds: int = Field(default=45, ge=1)
    cache_expired_410_ttl_seconds: int = Field(default=300, ge=1)
    cache_ttl_jitter_ratio: float = Field(default=0.1, ge=0.0, le=1.0)
    lock_ttl_ms: int = Field(default=2000, ge=100)
    lock_wait_attempts: int = Field(default=4, ge=0)
    lock_wait_sleep_ms: int = Field(default=25, ge=1)

    click_flush_interval_seconds: float = Field(default=5.0, gt=0)
    click_flush_batch_size: int = Field(default=500, ge=1)
    click_flush_timeout_seconds: float = Field(default=10.0, gt=0)

    log_level: str = "INFO"

    @field_validator("redirect_status_code")
    @classmethod
    def _validate_redirect_status_code(cls, value: int) -> int:
        if value not in (301, 302):
            raise ValueError("redirect_status_code must be 301 or 302")
        return value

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
