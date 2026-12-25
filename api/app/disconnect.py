"""Targeted manual and automatic control of managed connections."""

import asyncio
import json
import logging
import os
import secrets
from collections import defaultdict, deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import batched
from time import monotonic
from typing import TYPE_CHECKING, Literal

from app import activity, lifecycle, native, status, usage
from app.status import STALE_SECONDS

if TYPE_CHECKING:
    from app.connections import ConnectionWindow, LiveConnections

Decision = lifecycle.Revocation | lifecycle.Deletion

MAX_CLOSES = 8
MAX_PENDING_RETRIES = 200  # At most one sleeping retry per revocation, bounded even under user churn.
RETRY_SECONDS = (5, 15, 60)


def enabled() -> bool:
    if os.getenv("SING_BOX_CONTROL_ENABLED", "true") != "true" or not status.enabled() or not activity.enabled():
        return False
    # Only a restricted proxy publishes this boot's offset. Older peers advance past it.
    boot = usage.confirmed_boot()
    if boot < 0:
        return False
    try:
        with usage.SSM_CACHE.with_name("ssm-control-boot").open("rb") as marker:
            return marker.read(32) == f"{boot}\n".encode()
    except OSError:
        return False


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
class AutomaticAttempt:
    decision: Decision
    started: int | None = None
    original: Confirmation | None = None

    def retryable(self, boot: int) -> bool:
        # A deleted identity has no record to revalidate. Without an initial
        # snapshot a delayed lookup by name could pick up a replacement.
        if isinstance(self.decision, lifecycle.Deletion) and self.original is None:
            return False
        # Without a boot checkpoint or native start time we cannot pin a later attempt.
        return (not self.decision.cancelled.is_set() and self.decision.boot == boot
                and (boot >= 0 or self.started is not None))


def audit(name: str | None, reason: str, result: Result, error: str | None = None) -> None:
    logging.getLogger(__name__).info(
        "%s user=%s reason=%s targets=%d result=%s remaining=%s new=%s error=%s",
        datetime.now(UTC).isoformat(), json.dumps(name), reason, result.targets, result.result,
        result.remaining, result.new, error or (result.result if result.remaining is None else "none"),
    )


def skipped(decision: Decision, control_enabled: bool) -> Result | None:
    error: str
    if decision.authentication != "removed":
        result, error = Result("not_attempted"), decision.authentication
    elif isinstance(decision, lifecycle.Deletion) and not decision.attributable:
        result, error = Result("stale"), "ambiguous"
    elif not control_enabled:
        result, error = Result("unavailable"), "disabled"
    else:
        return None
    audit(decision.name, decision.reason, result, error)
    return result


class ConnectionControl:
    def __init__(self, feed: "LiveConnections") -> None:
        self.feed = feed
        # Cover the normal six-second freshness window without a history per tab.
        self.offers: deque[dict[str, Confirmation]] = deque(maxlen=3)
        self.stream: native.ConnectionStream | None = None
        self.window: ConnectionWindow | None = None
        self.published = asyncio.Event()
        self.busy = False
        self.tasks: set[asyncio.Task] = set()
        self.pending = 0
        self.active: list[AutomaticAttempt] = []
        self.dispatch = asyncio.Lock()

    def connected(self, stream: native.ConnectionStream) -> None:
        # Pin even a stream whose first reset never arrives.
        for attempt in self.active:
            if attempt.started is None:
                attempt.started = stream.started

    def invalidate(self) -> None:
        self.offers.clear()
        self.stream = self.window = None
        self.published.set()

    def publish(self, window: "ConnectionWindow", stream: native.ConnectionStream,
                eligible: dict[str, str], protected: set[str], began: float, received: float) -> dict[str, str]:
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
            for ref in (batch.keys() - offers.keys()) | (batch.keys() & protected):
                del batch[ref]
        self.offers.append(offers)
        self.published.set()
        return {} if self.busy else {ref: offer.token for ref, offer in offers.items() if ref not in protected}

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

    def _track(self, task: asyncio.Task) -> None:
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def recover(self, decisions: list[lifecycle.Revocation], *, control_enabled: bool) -> None:
        """Start one temporary observation without holding up FastAPI startup or the next sweep."""
        eligible = [d for d in decisions if skipped(d, control_enabled) is None]
        if eligible:
            self._track(asyncio.create_task(self.terminate(eligible)))

    async def terminate(self, decisions: Sequence[Decision]) -> list[Result]:
        work = [AutomaticAttempt(d, self.stream.started if self.stream else None) for d in decisions]
        results = await self._automatic(work)
        boot = usage.confirmed_boot()
        pending = [w for w, result in zip(work, results) if result.needs_retry() and w.retryable(boot)]
        pending = pending[:MAX_PENDING_RETRIES - self.pending]
        if pending:
            self.pending += len(pending)
            self._track(asyncio.create_task(self._retry(pending)))
        return results

    async def _retry(self, work: list[AutomaticAttempt]) -> None:
        start = monotonic()
        reserved = len(work)
        try:
            for delay in RETRY_SECONDS:
                remaining = start + delay - monotonic()
                if len(work) == 1:
                    try:
                        async with asyncio.timeout(remaining):
                            await work[0].decision.cancelled.wait()
                            return
                    except TimeoutError:
                        pass
                else:
                    await asyncio.sleep(max(0, remaining))
                boot = usage.confirmed_boot()
                work = [w for w in work if w.retryable(boot)]
                if not enabled() or not work:
                    return
                results = await self._automatic(work)
                work = [w for w, result in zip(work, results) if result.needs_retry()]
                self.pending -= reserved - len(work)
                reserved = len(work)
                if not work:
                    return
        finally:
            self.pending -= reserved

    async def shutdown(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def _automatic(self, work: list[AutomaticAttempt]) -> list[Result]:
        outcomes: list[tuple[Result, str | None]] = []
        if self.busy:
            outcomes = [(Result("busy"), "busy")] * len(work)
        else:
            self.busy = True
            self.active = work
            try:
                async with asyncio.timeout(5):
                    while True:
                        self.published.clear()
                        sample = self.feed.view(viewer=False)
                        if sample.availability not in ("Connecting", "Stale"):
                            break
                        await self.published.wait()
                stream = self.stream
                if not stream or not self._current(stream):
                    outcomes = [(Result("unavailable"), "unavailable")] * len(work)
                else:
                    for batch in batched(work, MAX_PENDING_RETRIES):
                        outcomes.extend(await asyncio.gather(*(self._target(w, stream) for w in batch)))
            except TimeoutError:
                outcomes = [(Result("unavailable"), "timeout")] * len(work)
            finally:
                self.active = []
                await self.feed.release()
                self.busy = False
        for attempt, (result, error) in zip(work, outcomes):
            audit(attempt.decision.name, attempt.decision.reason, result, error)
        return [result for result, _ in outcomes]

    async def _target(self, work: AutomaticAttempt, stream: native.ConnectionStream) -> tuple[Result, str | None]:
        if work.started is not None and stream.started != work.started:
            return Result("stale"), "instance_changed"
        work.started = stream.started
        ref = work.decision.ref
        if self._current(stream):
            if offer := work.original or self._observation(ref, work.decision):
                if isinstance(work.decision, lifecycle.Deletion):
                    work.original = offer
                return await self._attempt(offer, stream, work.decision)
            if self.feed.view(viewer=False).counts.get(ref) is None:
                return Result("stale"), "ambiguous"
            # A just-consumed manual offer will be renewed at the next publication.
            return Result("busy"), "busy"
        return Result("unavailable"), "unavailable"

    def _observation(self, ref: str, decision: Decision | None) -> Confirmation | None:
        if not isinstance(decision, lifecycle.Deletion):
            return self.offers[-1].get(ref)
        # No directory row or browser offer survives deletion. Only an active
        # decision can attribute these flows, until the first reuse of the name.
        if self.window is None or decision.cancelled.is_set():
            return None
        return Confirmation(decision.name, ref, self.window.open_ids(decision.name), monotonic())

    def _current(self, stream: native.ConnectionStream) -> bool:
        sample = self.feed.view(viewer=False)
        return (enabled() and self.stream is stream and self.window is not None and not self.window.incomplete
                and self.window.boot == usage.confirmed_boot() and sample.availability == "Live" and sample.complete)

    async def _recheck(self, offer: Confirmation, stream: native.ConnectionStream,
                       decision: Decision | None) -> None:
        revision = await lifecycle.check_disconnect(offer.name, offer.ref, decision)
        await stream.verify_instance()
        lifecycle.confirm_disconnect(offer.name, offer.ref, revision, decision)
        if not self._current(stream):
            raise lifecycle.StaleIdentity()
        if not isinstance(decision, lifecycle.Deletion) and offer.ref not in self.offers[-1]:
            raise lifecycle.StaleIdentity()

    async def _attempt(self, offer: Confirmation, stream: native.ConnectionStream,
                       decision: Decision | None = None) -> tuple[Result, str | None]:
        count = len(offer.ids)
        errors: list[str] = []
        started = False
        try:
            # Serialize dispatch (at most eight closes globally), then let all
            # targets verify against the same fresh publication.
            async with asyncio.timeout(None) as deadline:
                async with self.dispatch:
                    deadline.reschedule(asyncio.get_running_loop().time() + 10)
                    async with asyncio.timeout(5):
                        await self._recheck(offer, stream, decision)
                        if self.window is None:
                            return Result("unavailable"), "unavailable"
                        current = self.window.open_ids(offer.name)
                        if decision:
                            # A stored revocation can include new survivors. For a
                            # deleted user, only the original IDs remain attributable.
                            if isinstance(decision, lifecycle.Deletion):
                                current &= offer.ids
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
                verified = await self._verify(offer, stream, decision)
                if (verified.remaining == count and len(errors) == count and
                        all(error in {"unavailable", "unimplemented", "unauthenticated", "permission_denied"}
                            for error in errors)):
                    verified = Result("unavailable", count, verified.remaining, verified.new)
                return verified, errors[0] if errors else None
        except lifecycle.AdminEntry:
            category: Outcome = "protected"
        except lifecycle.MembershipChanged:
            category = "busy" if decision else "stale"
        except (lifecycle.StaleIdentity, lifecycle.IdentityMismatch, native.InstanceChanged):
            category = "stale"
        except TimeoutError:
            return Result("unverified" if started else "unavailable", count), "timeout"
        except Exception:  # noqa: BLE001
            # Neither transport diagnostics nor SSM responses are safe to return or log.
            category = "unavailable"
        return (Result("unverified", count) if started else Result(category)), category

    async def _verify(self, offer: Confirmation, stream: native.ConnectionStream, decision: Decision | None) -> Result:
        # A publication includes a fresh instance probe and identity check. A quiet
        # stream is healthy, but a publication already underway cannot verify a close.
        after = monotonic()
        async with asyncio.timeout(5):
            while self._current(stream):
                if self.began > after:
                    observed = self._observation(offer.ref, decision)
                    if observed is None:
                        break
                    remaining = len(offer.ids & observed.ids)
                    result: Outcome = "failed" if remaining == len(offer.ids) else "partial" if remaining else "gone"
                    return Result(result, len(offer.ids), remaining, len(observed.ids - offer.ids))
                self.published.clear()
                await self.published.wait()
        return Result("unverified", len(offer.ids))
