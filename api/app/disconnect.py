"""Targeted manual and automatic control of managed connections."""

import asyncio
import json
import logging
import os
import secrets
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic
from typing import TYPE_CHECKING, Literal

from app import lifecycle, native, usage
from app.status import STALE_SECONDS

if TYPE_CHECKING:
    from app.connections import ConnectionWindow, LiveConnections

MAX_CLOSES = 8
MAX_PENDING_RETRIES = 200  # At most one sleeping retry per disable, bounded even under user churn.
RETRY_SECONDS = (5, 15, 60)


def enabled() -> bool:
    return os.getenv("SING_BOX_CONTROL_ENABLED") == "true"


@dataclass(frozen=True)
class Confirmation:
    name: str
    ref: str
    ids: frozenset[str]
    received: float
    token: str = field(default_factory=lambda: secrets.token_hex(16))


Outcome = Literal["not_attempted", "no_targets", "gone", "partial", "failed", "unverified", "unavailable", "busy", "stale", "protected"]


@dataclass(frozen=True)
class Result:
    result: Outcome
    targets: int = 0
    remaining: int | None = None
    new: int | None = None

    def needs_retry(self) -> bool:
        return self.result in ("partial", "failed", "unverified", "unavailable", "busy") or bool(self.new)


@dataclass
class DisableAttempt:
    decision: lifecycle.DisableDecision
    started: int | None = None


def audit(name: str | None, reason: str, result: Result, error: str | None = None) -> None:
    logging.getLogger(__name__).info(
        "%s user=%s reason=%s targets=%d result=%s remaining=%s new=%s error=%s",
        datetime.now(UTC).isoformat(), json.dumps(name), reason, result.targets, result.result,
        result.remaining, result.new, error or (result.result if result.remaining is None else "none"),
    )


class ConnectionControl:
    def __init__(self, feed: "LiveConnections") -> None:
        self.feed = feed
        # Cover the normal six-second freshness window without a history per tab.
        self.offers: deque[dict[str, Confirmation]] = deque(maxlen=3)
        self.stream: native.ConnectionStream | None = None
        self.window: ConnectionWindow | None = None
        self.published = asyncio.Event()
        self.busy = False
        self.retries: set[asyncio.Task] = set()
        self.active: DisableAttempt | None = None

    def connected(self, stream: native.ConnectionStream) -> None:
        # Pin even a stream whose first reset never arrives.
        if self.active and self.active.started is None:
            self.active.started = stream.started

    def invalidate(self) -> None:
        self.offers.clear()
        self.stream = self.window = None
        self.published.set()

    def publish(self, window: "ConnectionWindow", stream: native.ConnectionStream,
                eligible: dict[str, str], began: float, received: float) -> dict[str, str]:
        if not enabled():
            return {}
        self.stream = stream
        self.window = window
        self.began = began
        grouped: dict[str, set[str]] = defaultdict(set)
        for key, flow in window.flows.items():
            grouped[flow.name].add(key)
        offers = {ref: Confirmation(name, ref, frozenset(grouped[name]), received) for ref, name in eligible.items()}
        # Loss of eligibility invalidates every older confirmation, even if
        # the stored and live credentials agree again before the token expires.
        for batch in self.offers:
            for ref in batch.keys() - offers.keys():
                del batch[ref]
        self.offers.append(offers)
        self.published.set()
        return {} if self.busy else {ref: offer.token for ref, offer in offers.items()}

    async def run(self, name: str, ref: str, token: str) -> Result:
        # One shared feed in the single worker. Reject contention without queuing operations.
        error = None
        offer = next((batch[ref] for batch in self.offers if ref in batch and batch[ref].token == token), None)
        confirmed = offer.name if offer and offer.name == name else None
        if not enabled() or self.stream is None:
            result = Result("unavailable")
        elif self.busy:
            result = Result("busy")
        elif not offer or not confirmed:
            result = Result("stale")
        else:
            self.busy = True
            try:
                result, error = await self._attempt(offer, self.stream)
            finally:
                self.busy = False
                for batch in self.offers:
                    batch.pop(ref, None)
                await self.feed.release()
        audit(confirmed, "manual", result, error)
        return result

    async def terminate(self, decision: lifecycle.DisableDecision) -> Result:
        work = DisableAttempt(decision, self.stream.started if self.stream else None)
        result = await self._automatic(work)
        # With neither a boot checkpoint nor a native start time, a later
        # observation cannot establish that the original instance survived.
        if (result.needs_retry() and (decision.boot >= 0 or work.started is not None)
                and len(self.retries) < MAX_PENDING_RETRIES and not decision.cancelled.is_set()):
            task = asyncio.create_task(self._retry(work))
            self.retries.add(task)
            task.add_done_callback(self.retries.discard)
        return result

    async def _retry(self, work: DisableAttempt) -> None:
        start = monotonic()
        for delay in RETRY_SECONDS:
            try:
                async with asyncio.timeout(start + delay - monotonic()):
                    await work.decision.cancelled.wait()
                    return
            except TimeoutError:
                pass
            if not enabled() or not (await self._automatic(work)).needs_retry():
                return

    async def shutdown(self) -> None:
        for task in self.retries:
            task.cancel()
        await asyncio.gather(*self.retries, return_exceptions=True)

    async def _automatic(self, work: DisableAttempt) -> Result:
        decision = work.decision
        error: str | None
        if self.busy:
            result, error = Result("busy"), "busy"
        else:
            self.busy = True
            self.active = work
            try:
                lifecycle.confirm_disabled(decision)
                async with asyncio.timeout(5):
                    while True:
                        self.published.clear()
                        sample = self.feed.view(viewer=False)
                        if sample.availability != "Connecting":
                            break
                        await self.published.wait()
                stream = self.stream
                if not stream or not self._current(stream):
                    result, error = Result("unavailable"), "unavailable"
                elif work.started is not None and stream.started != work.started:
                    result, error = Result("stale"), "instance_changed"
                elif offer := self.offers[-1].get(decision.ref):
                    work.started = stream.started
                    result, error = await self._attempt(offer, stream, decision)
                elif sample.counts.get(decision.ref) is not None:
                    # A just-consumed manual offer will be renewed at the next publication.
                    result, error = Result("busy"), "busy"
                else:
                    result, error = Result("stale"), "ambiguous"
            except lifecycle.StaleIdentity:
                result, error = Result("stale"), "stale"
            except TimeoutError:
                result, error = Result("unavailable"), "timeout"
            finally:
                self.active = None
                self.busy = False
                await self.feed.release()
        audit(decision.name, "disable", result, error)
        return result

    def _current(self, stream: native.ConnectionStream) -> bool:
        sample = self.feed.view(viewer=False)
        return (self.stream is stream and self.window is not None and not self.window.incomplete
                and self.window.boot == usage.confirmed_boot() and sample.availability == "Live" and sample.complete)

    async def _recheck(self, offer: Confirmation, stream: native.ConnectionStream,
                       decision: lifecycle.DisableDecision | None) -> None:
        revision = await lifecycle.check_disconnect(offer.name, offer.ref, decision)
        await stream.verify_instance()
        lifecycle.confirm_disconnect(offer.name, offer.ref, revision)
        if decision:
            lifecycle.confirm_disabled(decision)
        if not self._current(stream) or offer.ref not in self.offers[-1]:
            raise lifecycle.StaleIdentity()

    async def _attempt(self, offer: Confirmation, stream: native.ConnectionStream,
                       decision: lifecycle.DisableDecision | None = None) -> tuple[Result, str | None]:
        count = len(offer.ids)
        errors: list[str] = []
        started = False
        try:
            async with asyncio.timeout(10):
                async with asyncio.timeout(5):
                    await self._recheck(offer, stream, decision)
                    if self.window is None:
                        return Result("unavailable"), "unavailable"
                    current = frozenset(k for k, flow in self.window.flows.items() if flow.name == offer.name)
                    if decision:
                        # Disable targets all current survivors, including changes during the probe.
                        # Manual Disconnect must match exactly what the administrator confirmed.
                        offer = Confirmation(offer.name, offer.ref, current, monotonic())
                        count = len(current)
                    elif (monotonic() - offer.received >= STALE_SECONDS or current != offer.ids
                          or not any(batch.get(offer.ref) is offer for batch in self.offers)):
                        return Result("stale"), "stale"
                    if not count:
                        return Result("no_targets", 0, 0, 0), None
                ids = tuple(offer.ids)
                for index in range(0, count, MAX_CLOSES):
                    if index:
                        await self._recheck(offer, stream, decision)
                    started = True
                    replies = await asyncio.gather(*(stream.close_connection(key)
                                                     for key in ids[index:index + MAX_CLOSES]))
                    errors.extend(error for error in replies if error)
                verified = await self._verify(offer, stream)
                if (verified.remaining == count and len(errors) == count and
                        all(error in {"unavailable", "unimplemented", "unauthenticated", "permission_denied"}
                            for error in errors)):
                    verified = Result("unavailable", count, verified.remaining, verified.new)
                return verified, errors[0] if errors else None
        except lifecycle.AdminEntry:
            category: Outcome = "protected"
        except lifecycle.StaleIdentity:
            category = "busy" if decision and usage.counter_lock.locked() else "stale"
        except (lifecycle.IdentityMismatch, native.InstanceChanged):
            category = "stale"
        except TimeoutError:
            return Result("unverified" if started else "unavailable", count), "timeout"
        except Exception:  # noqa: BLE001
            # Neither transport diagnostics nor SSM responses are safe to return or log.
            category = "unavailable"
        return (Result("unverified", count) if started else Result(category)), category

    async def _verify(self, offer: Confirmation, stream: native.ConnectionStream) -> Result:
        # A publication includes a fresh instance probe and identity check. A quiet
        # stream is healthy, but a publication already underway cannot verify a close.
        after = monotonic()
        async with asyncio.timeout(5):
            while self._current(stream):
                if self.began > after:
                    observed = self.offers[-1].get(offer.ref)
                    if observed is None:
                        break
                    remaining = len(offer.ids & observed.ids)
                    result: Outcome = "failed" if remaining == len(offer.ids) else "partial" if remaining else "gone"
                    return Result(result, len(offer.ids), remaining, len(observed.ids - offer.ids))
                self.published.clear()
                await self.published.wait()
        return Result("unverified", len(offer.ids))
