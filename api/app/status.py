"""Shared on-demand subscriptions and instance status."""

import asyncio
import logging
import os
import random
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic
from typing import Generic, Literal, TypeVar

from app import native

IDLE_SECONDS = 30
FRAME_TIMEOUT = 30
STALE_SECONDS = 6
SLOW_RETRY_SECONDS = 60
RETRY_RESET_SECONDS = 6
MAX_RATE_INTERVAL = 3  # Allow one second of jitter on a two-second sample.

Availability = Literal["Disabled", "Connecting", "Live", "Stale", "Unavailable", "Incompatible", "Misconfigured"]


def enabled() -> bool:
    return (os.getenv("SING_BOX_API_ENABLED") or "true") == "true"


@dataclass(frozen=True)
class Observation:
    availability: Availability
    observed_at: datetime | None = None


@dataclass(frozen=True)
class UserRate:
    upload_bytes_per_second: float
    download_bytes_per_second: float


@dataclass(frozen=True)
class UserConnections(Observation):
    counts: dict[str, int | None] = field(default_factory=dict)
    rates: dict[str, UserRate | None] = field(default_factory=dict)
    last_activity: dict[str, str] = field(default_factory=dict)
    traffic_after_revocation: list[str] = field(default_factory=list)
    disconnect_tokens: dict[str, str] = field(default_factory=dict)
    complete: bool = False  # Required for control, in addition to per-identity checks.


@dataclass(frozen=True)
class Snapshot(Observation):
    user_connections: UserConnections = field(default_factory=lambda: UserConnections("Disabled"))
    open_connections: int | None = None
    memory_bytes: int | None = None
    uptime_seconds: int | None = None
    upload_bytes_per_second: float | None = None
    download_bytes_per_second: float | None = None


Sample = TypeVar("Sample", bound=Observation)


class LiveFeed(ABC, Generic[Sample]):
    def __init__(self, sample: type[Sample], label: str) -> None:
        self._sample = sample
        self._label = label
        self._snapshot = sample("Disabled")
        self._task: asyncio.Task | None = None
        self._idle: asyncio.TimerHandle | None = None
        self._held = False
        self._received = 0.0
        self._live_since: float | None = None

    def _connecting(self) -> None:
        self._snapshot = self._sample("Connecting", self._snapshot.observed_at)
        self._received = monotonic()
        self._live_since = None

    def _observed(self, received: float) -> None:
        if self._live_since is None:
            self._live_since = received
        self._received = received

    def view(self, *, viewer: bool = True) -> Sample:
        if not enabled():
            return self._sample("Disabled")
        loop = asyncio.get_running_loop()
        if self._task is None or self._task.done():
            self._connecting()
            self._task = loop.create_task(self._observe())
            self._idle = None
        if viewer:
            if self._idle:
                self._idle.cancel()
            self._idle = loop.call_later(IDLE_SECONDS, self._expire)
        else:
            self._held = True
        if self._snapshot.availability in ("Connecting", "Live") and monotonic() - self._received >= STALE_SECONDS:
            return self._sample("Stale", self._snapshot.observed_at)
        return self._snapshot

    def _expire(self) -> None:
        self._idle = None
        if not self._held and self._task:
            self._task.cancel()

    async def release(self) -> None:
        """Stop temporary work unless a viewer has claimed the same subscription."""
        self._held = False
        if self._idle is None:
            await self._stop()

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

            # TaskGroup can report a stream error ahead of a concurrent idle
            # or shutdown cancellation. Never start another retry in that case.
            if self._task and self._task.cancelling():
                return
            # One successful reset followed by immediate overload is still a failing stream.
            if self._live_since is not None and self._received - self._live_since >= RETRY_RESET_SECONDS:
                backoff = 1
            self._live_since = None
            self._snapshot = self._sample(failure, self._snapshot.observed_at)
            if monotonic() >= next_warning:
                logging.getLogger(__name__).warning("Live sing-box %s: %s", self._label, failure)
                next_warning = monotonic() + 60
            delay = backoff if failure == "Unavailable" else SLOW_RETRY_SECONDS
            await asyncio.sleep(random.uniform(0.8 * delay, delay))
            backoff = min(backoff * 2, 30)

    @abstractmethod
    async def _subscribe(self) -> None: ...

    async def close(self) -> None:
        await self._stop()

    async def _stop(self) -> None:
        if self._idle:
            self._idle.cancel()
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)


class LiveStatus(LiveFeed[Snapshot]):
    def __init__(self) -> None:
        super().__init__(Snapshot, "status")

    async def _subscribe(self) -> None:
        # Each subscription reads the instance start time once and owns its baseline.
        previous: native.Status | None = None
        async with asyncio.timeout(FRAME_TIMEOUT) as timeout, native.status_stream() as (started_ms, frames):
            # A successful handshake clears any previous fault, even if the first frame stalls.
            self._connecting()
            timeout.reschedule(asyncio.get_running_loop().time() + FRAME_TIMEOUT)
            async for frame in frames:
                timeout.reschedule(asyncio.get_running_loop().time() + FRAME_TIMEOUT)
                received = monotonic()
                interval = received - self._received
                self._observed(received)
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
