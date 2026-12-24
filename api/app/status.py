"""One on-demand status subscription per FastAPI worker."""

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Literal

from app import native

IDLE_SECONDS = 30
FRAME_TIMEOUT = 30
STALE_SECONDS = 6
MAX_RATE_INTERVAL = 3  # Allow one second of jitter on a two-second sample.

Availability = Literal["Disabled", "Connecting", "Live", "Stale", "Unavailable", "Incompatible"]


@dataclass(frozen=True)
class Snapshot:
    availability: Availability
    observed_at: datetime | None = None
    open_connections: int | None = None
    memory_bytes: int | None = None
    uptime_seconds: int | None = None
    upload_bytes_per_second: float | None = None
    download_bytes_per_second: float | None = None


class LiveStatus:
    def __init__(self) -> None:
        self._snapshot = Snapshot("Disabled")
        self._task: asyncio.Task | None = None
        self._idle: asyncio.TimerHandle | None = None
        self._received = 0.0
        self._retry_at = 0.0

    def view(self) -> Snapshot:
        if os.getenv("SING_BOX_API_ENABLED") != "true":
            return Snapshot("Disabled")
        loop = asyncio.get_running_loop()
        if self._task is None or self._task.done():
            if loop.time() < self._retry_at:
                return self._snapshot
            self._snapshot = Snapshot("Connecting", self._snapshot.observed_at)
            self._task = loop.create_task(self._observe())
        if self._idle:
            self._idle.cancel()
        self._idle = loop.call_later(IDLE_SECONDS, self._task.cancel)
        if self._snapshot.availability == "Live" and monotonic() - self._received >= STALE_SECONDS:
            return Snapshot("Stale", self._snapshot.observed_at)
        return self._snapshot

    async def _observe(self) -> None:
        previous: native.Status | None = None
        previous_start = None
        failure: Availability = "Unavailable"
        try:
            async with asyncio.timeout(FRAME_TIMEOUT) as timeout:
                async for started_ms, frame in native.status_frames():
                    timeout.reschedule(asyncio.get_running_loop().time() + FRAME_TIMEOUT)
                    received = monotonic()
                    interval = received - self._received
                    self._received = received
                    upload = download = None
                    if (
                        frame.trafficAvailable and previous is not None
                        and started_ms == previous_start and 0 < interval <= MAX_RATE_INTERVAL
                        and frame.uplinkTotal >= previous.uplinkTotal
                        and frame.downlinkTotal >= previous.downlinkTotal
                    ):
                        upload = (frame.uplinkTotal - previous.uplinkTotal) / interval
                        download = (frame.downlinkTotal - previous.downlinkTotal) / interval
                    previous = frame if frame.trafficAvailable else None
                    previous_start = started_ms
                    now = datetime.now(UTC)
                    elapsed = now.timestamp() - started_ms / 1000
                    self._snapshot = Snapshot(
                        "Live", now,
                        upload_bytes_per_second=upload,
                        download_bytes_per_second=download,
                        open_connections=frame.connectionsIn if frame.trafficAvailable else None,
                        memory_bytes=frame.memory or None,
                        uptime_seconds=int(elapsed) if started_ms > 0 and elapsed >= 0 else None,
                    )
        except native.Incompatible:
            failure = "Incompatible"
        except Exception:  # noqa: BLE001 - isolate all native failures from the dashboard
            # Transport errors may contain sensitive peer details.
            logging.getLogger(__name__).warning("Live sing-box status unavailable")
        self._snapshot = Snapshot(failure, self._snapshot.observed_at)
        self._retry_at = asyncio.get_running_loop().time() + 30

    async def close(self) -> None:
        if self._idle:
            self._idle.cancel()
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
