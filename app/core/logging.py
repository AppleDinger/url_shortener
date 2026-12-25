"""Structured JSON logging configuration using structlog."""

from __future__ import annotations

import logging
from typing import Any

import structlog


def configure_logging(log_level: str = "INFO") -> None:
    """Configure structlog JSON output to stdout and disable uvicorn.access."""
    candidate = getattr(logging, log_level.upper(), logging.INFO)
    numeric_level = candidate if isinstance(candidate, int) else logging.INFO

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(numeric_level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=False,
    )

    uvicorn_access = logging.getLogger("uvicorn.access")
    uvicorn_access.handlers.clear()
    uvicorn_access.disabled = True
    uvicorn_access.propagate = False


def get_logger(name: str | None = None) -> Any:
    """Return a structlog logger bound to the optional logger name."""
    if name is not None:
        return structlog.get_logger(name)
    return structlog.get_logger()
