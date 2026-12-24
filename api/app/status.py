"""One on-demand status subscription per FastAPI worker."""

import asyncio
import logging
import os
import random
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Literal

from app import native

IDLE_SECONDS = 30
FRAME_TIMEOUT = 30
STALE_SECONDS = 6
SLOW_RETRY_SECONDS = 60
MAX_RATE_INTERVAL = 3  # Allow one second of jitter on a two-second sample.

Availability = Literal["Disabled", "Connecting", "Live", "Stale", "Unavailable", "Incompatible", "Misconfigured"]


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

    def view(self) -> Snapshot:
        if (os.getenv("SING_BOX_API_ENABLED") or "true") != "true":
            return Snapshot("Disabled")
        loop = asyncio.get_running_loop()
        if self._task is None or self._task.done():
            self._snapshot = Snapshot("Connecting", self._snapshot.observed_at)
            self._received = monotonic()
            self._task = loop.create_task(self._observe())
        if self._idle:
            self._idle.cancel()
        self._idle = loop.call_later(IDLE_SECONDS, self._task.cancel)
        if self._snapshot.availability in ("Connecting", "Live") and monotonic() - self._received >= STALE_SECONDS:
            return Snapshot("Stale", self._snapshot.observed_at)
        return self._snapshot

    async def _observe(self) -> None:
        backoff = 1
        next_warning = 0.0
        while True:
            failure: Availability
            try:
                await self._subscribe()
                failure = "Unavailable"  # Even a clean EOF ends observation.
            except native.Misconfigured:
                failure = "Misconfigured"
            except native.Incompatible:
                failure = "Incompatible"
            except Exception:  # noqa: BLE001 - transport details may contain secrets
                failure = "Unavailable"

            if self._snapshot.availability == "Live":
                backoff = 1
            self._snapshot = Snapshot(failure, self._snapshot.observed_at)
            if monotonic() >= next_warning:
                logging.getLogger(__name__).warning("Live sing-box status: %s", failure)
                next_warning = monotonic() + 60
            delay = backoff if failure == "Unavailable" else SLOW_RETRY_SECONDS
            await asyncio.sleep(random.uniform(0.8 * delay, delay))
            backoff = min(backoff * 2, 30)

    async def _subscribe(self) -> None:
        # Each subscription reads the instance start time once and owns its baseline.
        previous: native.Status | None = None
        async with asyncio.timeout(FRAME_TIMEOUT) as timeout, native.status_stream() as (started_ms, frames):
            # A successful handshake clears any previous fault, even if the first frame stalls.
            self._received = monotonic()
            self._snapshot = Snapshot("Connecting", self._snapshot.observed_at)
            timeout.reschedule(asyncio.get_running_loop().time() + FRAME_TIMEOUT)
            async for frame in frames:
                timeout.reschedule(asyncio.get_running_loop().time() + FRAME_TIMEOUT)
                received = monotonic()
                interval = received - self._received
                self._received = received
                upload = download = None
                if (
                    frame.trafficAvailable and previous is not None
                    and 0 < interval <= MAX_RATE_INTERVAL
                    and frame.uplinkTotal >= previous.uplinkTotal
                    and frame.downlinkTotal >= previous.downlinkTotal
                ):
                    upload = (frame.uplinkTotal - previous.uplinkTotal) / interval
                    download = (frame.downlinkTotal - previous.downlinkTotal) / interval
                previous = frame if frame.trafficAvailable else None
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

    async def close(self) -> None:
        if self._idle:
            self._idle.cancel()
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
