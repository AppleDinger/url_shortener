"""Cooperative background worker flushing Redis click telemetry to PostgreSQL."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import suppress

from app.core.config import Settings
from app.core.logging import get_logger
from app.repositories.protocols import TelemetryRepository, UrlRepository

logger = get_logger(__name__)


class ClickFlushWorker:
    """Periodic and shutdown-safe flush coordinator for Redis telemetry deltas."""

    def __init__(
        self,
        telemetry_repo: TelemetryRepository,
        url_repo: UrlRepository,
        settings: Settings,
    ) -> None:
        self._telemetry_repo = telemetry_repo
        self._url_repo = url_repo
        self._replica_id = settings.replica_id
        self._worker_id = f"{settings.replica_id}:{uuid.uuid4().hex[:12]}"
        self._interval_seconds = settings.click_flush_interval_seconds
        self._batch_size = settings.click_flush_batch_size
        self._timeout_seconds = settings.click_flush_timeout_seconds
        self._stop_event = asyncio.Event()
        self._flush_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._seq = 0

    def start(self) -> None:
        """Start the periodic flush loop if not already running."""
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(
            self._run_loop(),
            name=f"click-flush-{self._replica_id}",
        )

    async def flush_once(self) -> int:
        """Rotate pending hashes to inflight and drain all inflight keys to PostgreSQL."""
        async with self._flush_lock:
            self._seq += 1
            seq = self._seq
            await self._telemetry_repo.swap_all_pending(self._worker_id, seq)
            return await self._telemetry_repo.drain_inflight(
                self._url_repo.flush_stats_batch,
                batch_size=self._batch_size,
                lock_ttl_ms=max(int(self._timeout_seconds * 2000), 10_000),
            )

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._interval_seconds,
                )
                break
            except TimeoutError:
                pass

            try:
                await self.flush_once()
            except Exception as exc:
                logger.warning(
                    "click_flush_failed",
                    replica_id=self._replica_id,
                    error=str(exc),
                )

    async def stop(self) -> None:
        """Signal loop exit, await task up to timeout, and run one final bounded flush."""
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=self._timeout_seconds)
            except TimeoutError:
                logger.warning("click_flush_shutdown_timeout", replica_id=self._replica_id)
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            except Exception as exc:
                logger.warning(
                    "click_flush_shutdown_failed",
                    replica_id=self._replica_id,
                    error=str(exc),
                )

        try:
            await asyncio.wait_for(self.flush_once(), timeout=self._timeout_seconds)
        except TimeoutError:
            logger.warning("click_flush_shutdown_timeout", replica_id=self._replica_id)
        except Exception as exc:
            logger.warning(
                "click_flush_shutdown_failed",
                replica_id=self._replica_id,
                error=str(exc),
            )
