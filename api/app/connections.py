"""Aggregate open flows and byte changes without retaining native connection details."""

import asyncio
import os
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic

from app import disconnect, identity, lifecycle, native, ssm_api, store, usage
from app.activity import LastActivity
from app.native import started_service_pb2 as pb
from app.status import MAX_RATE_INTERVAL, LiveFeed, UserConnections, UserRate

MAX_OPEN = 2_000
MAX_RESET = MAX_OPEN + 1_000  # API v4 also sends its recently closed history as NEW.
MAX_EVENTS = 4_096  # Between publications, including duplicates and replacement resets.


def enabled() -> bool:
    return os.getenv("SING_BOX_USER_ACTIVITY_ENABLED", "true") == "true"


@dataclass
class Flow:
    name: str
    totals: tuple[int, int] | None


@dataclass
class Transfer:
    upload: int = 0
    download: int = 0
    observed_at: datetime | None = None
    window_started_at: datetime | None = None


class ConnectionWindow:
    def __init__(self, inbound: str, boot: int) -> None:
        self.inbound = inbound
        self.boot = boot
        self.events = 0
        self.bytes_received = 0
        self.flows: dict[str, Flow] = {}
        self.transfers: dict[str, Transfer] = {}
        self.incomplete: set[str] = set()
        self.closed: set[str] = set()
        self.previously_closed: set[str] = set()
        self.previous_at: float | None = None
        self.previous_refs: set[str] = set()
        self.revoked_transfers: dict[str, datetime] = {}

    def open_ids(self, name: str) -> frozenset[str]:
        return frozenset(key for key, flow in self.flows.items() if flow.name == name)

    def apply(self, batch: pb.ConnectionEvents) -> None:
        try:
            self._apply(batch)
        finally:
            # grpc.aio may hold the decoded message until the next event.
            batch.Clear()

    def _apply(self, batch: pb.ConnectionEvents) -> None:
        # Consume directly from gRPC, without a second queue. Charge even empty
        # frames, and never replenish the budget until publication succeeds.
        self.events += max(1, len(batch.events))
        self.bytes_received += batch.ByteSize()
        if self.events > MAX_EVENTS or self.bytes_received > 2 * native.MAX_MESSAGE_BYTES:
            raise ConnectionError
        if batch.reset:
            if len(batch.events) > MAX_RESET:
                raise ConnectionError
            self.flows.clear()
            self.transfers.clear()
            self.incomplete.clear()
            self.closed.clear()
            self.previously_closed.clear()
            self.previous_at = None
            self.previous_refs.clear()
            self.revoked_transfers.clear()
        closed: set[str] = set()
        opened: dict[str, str] = {}
        updates: set[tuple[str, int, int]] = set()
        observed = lifecycle.now().astimezone(UTC)
        interval = timedelta(seconds=native.CONNECTION_INTERVAL)
        for event in batch.events:
            key, conn = event.id, event.connection
            if not key or len(key) > 64 or (conn.id and conn.id != key):
                raise ConnectionError
            if event.type not in (pb.CONNECTION_EVENT_NEW, pb.CONNECTION_EVENT_UPDATE, pb.CONNECTION_EVENT_CLOSED):
                raise ConnectionError
            if batch.reset and event.type != pb.CONNECTION_EVENT_NEW:
                raise ConnectionError
            if key in closed or key in self.closed or key in self.previously_closed:
                continue
            flow = self.flows.get(key)
            delta = (event.uplinkDelta, event.downlinkDelta)
            closed_at = event.closedAt or conn.closedAt
            if event.type == pb.CONNECTION_EVENT_CLOSED or closed_at:
                closed.add(key)
                self.flows.pop(key, None)
                if flow is not None or (batch.reset and conn.user and conn.inbound == self.inbound
                                        and conn.inboundType == "shadowsocks"):
                    self.closed.add(key)
                if batch.reset or flow is None:
                    continue
                # API v4 sends final cumulative totals on close, after any UPDATEs.
                if event.HasField("connection"):
                    if flow.totals is None:
                        self.incomplete.add(flow.name)
                        continue
                    delta = (conn.uplinkTotal - flow.totals[0], conn.downlinkTotal - flow.totals[1])
                elif not any(delta):
                    self.incomplete.add(flow.name)
                    continue
            elif event.type == pb.CONNECTION_EVENT_NEW:
                if not conn.inbound or not conn.inboundType:
                    raise ConnectionError
                if conn.inbound != self.inbound or conn.inboundType != "shadowsocks":
                    continue
                if not conn.user or len(conn.user) > 256 or min(conn.uplinkTotal, conn.downlinkTotal) < 0:
                    raise ConnectionError
                if flow is not None:
                    if flow.name != conn.user:
                        raise ConnectionError  # Conflicting owners require a new complete reset.
                    continue
                if len(self.flows) >= MAX_OPEN:
                    raise ConnectionError
                delta = (conn.uplinkTotal, conn.downlinkTotal)
                flow = self.flows[key] = Flow(conn.user, delta)
                opened[key] = conn.user
                if batch.reset:
                    continue  # Only a reset includes traffic from before the subscription.
            elif event.type == pb.CONNECTION_EVENT_UPDATE and flow is not None and not batch.reset:
                # A tick emits one update per ID. Later ticks can legitimately have identical deltas.
                update = (key, *delta)
                if update in updates:
                    continue
                updates.add(update)
                if flow.totals is not None and min(delta) >= 0:
                    flow.totals = (flow.totals[0] + delta[0], flow.totals[1] + delta[1])
            else:
                continue

            if min(delta) < 0:
                flow.totals = None
                self.incomplete.add(flow.name)
            elif any(delta):
                transfer = self.transfers.setdefault(flow.name, Transfer())
                transfer.upload += delta[0]
                transfer.download += delta[1]
                # The last upstream tick may include bytes before the revocation.
                # For a queued close, use its native time if it predates receipt.
                ended = observed
                if 0 < closed_at < observed.timestamp() * 1000:
                    ended = datetime.fromtimestamp(closed_at / 1000, UTC)
                transfer.observed_at = max(transfer.observed_at or ended, ended)
                started = ended - interval
                if transfer.window_started_at is None or started > transfer.window_started_at:
                    transfer.window_started_at = started
        for key, name in opened.items():
            if not batch.reset or key not in closed:
                identity.note_connection(name, self.boot)

    def advance(self, received: float, trusted_refs: set[str], revoked_transfers: dict[str, datetime]) -> None:
        self.previous_at = received
        self.events = self.bytes_received = 0
        self.previous_refs = trusted_refs
        self.revoked_transfers = revoked_transfers
        self.transfers.clear()
        self.incomplete.clear()
        # Keep recent closes across publication so a duplicate NEW cannot reopen a flow.
        self.previously_closed, self.closed = self.closed, set()


class LiveConnections(LiveFeed[UserConnections]):
    def __init__(self, activity: LastActivity | None) -> None:
        super().__init__(UserConnections, "connections")
        self._activity = activity
        self.control = disconnect.ConnectionControl(self)
        self._revision = store.ambiguity_revision

    async def close(self) -> None:
        await self.control.shutdown()
        await super().close()

    def view(self, *, viewer: bool = True) -> UserConnections:
        if not enabled():
            return UserConnections("Disabled")
        sample = super().view(viewer=viewer)
        if sample.availability == "Live" and self._revision != store.ambiguity_revision:
            return UserConnections("Stale", sample.observed_at)
        return sample

    async def _subscribe(self) -> None:
        try:
            await self._observe_connections()
        finally:
            self.control.invalidate()

    async def _observe_connections(self) -> None:
        boot = usage.confirmed_boot()
        async with native.connection_stream() as stream:
            self.control.connected(stream)
            window = ConnectionWindow(stream.inbound, boot)
            self._connecting()
            try:
                async with asyncio.timeout(5):
                    first = await anext(stream.frames)
                    if not first.reset:
                        raise ConnectionError
                    window.apply(first)
            except Exception:
                identity.connection_gap(boot)
                raise

            async def receive() -> None:
                try:
                    async for batch in stream.frames:
                        if batch.reset:
                            self.control.invalidate()
                            self._connecting()
                        window.apply(batch)
                    raise ConnectionError
                except Exception:
                    # Invalidate before TaskGroup waits for an in-flight SSM read to cancel.
                    identity.connection_gap(boot)
                    self._snapshot = UserConnections("Unavailable", self._snapshot.observed_at)
                    raise

            try:
                async with asyncio.TaskGroup() as group:
                    group.create_task(receive())
                    while True:
                        async with asyncio.timeout(native.CONNECTION_INTERVAL):
                            await self._publish(window, stream)
                        await asyncio.sleep(native.CONNECTION_INTERVAL)
            except ExceptionGroup as errors:
                # Preserve the RPC failure category for the shared retry policy.
                raise errors.exceptions[0] from None

    async def _publish(self, window: ConnectionWindow, stream: native.ConnectionStream) -> None:
        began = monotonic()
        # Don't hold up profiles, reconciliation or resets on monitoring I/O.
        # Bracket the read so a concurrent change cannot revive an old owner.
        async with usage.counter_lock:
            revision = identity.membership_revision()
        live = {u["username"]: u for u in await ssm_api.client.list_users()}
        await stream.verify_instance()
        async with usage.counter_lock:
            if self._snapshot.availability == "Unavailable":
                raise ConnectionError  # The reader stopped while this check was in flight.
            if window.boot != usage.confirmed_boot() or revision != identity.membership_revision():
                raise ConnectionError
            records = {u["name"]: u for u in store.records()}
            users = identity.resolve(records, live, window.boot)
            if self._activity:
                self._activity.reconcile(records, users)
            totals = Counter(flow.name for flow in window.flows.values())
            counts: dict[str, int | None] = {}
            rates: dict[str, UserRate | None] = {}
            eligible: dict[str, str] = {}
            protected: set[str] = set()
            revoked_transfers: dict[str, datetime] = {}
            now = lifecycle.now()
            received = monotonic()
            elapsed = None if window.previous_at is None else received - window.previous_at
            regular_interval = elapsed is not None and 0 < elapsed <= MAX_RATE_INTERVAL
            for name, info in users.items():
                # A revoked user can still own open flows after removal from SSM.
                entry = records.get(name)
                revoked = lifecycle.revocation_started(entry, now) if entry else None
                trusted = not info["ambiguous"] and (identity.has_live_identity(info) or revoked is not None)
                ref = info["identity_ref"]
                counts[ref] = totals[name] if trusted else None
                rates[ref] = None
                if not trusted:
                    continue
                eligible[ref] = name
                if entry and entry["admin"]:
                    protected.add(ref)
                last_revoked_transfer = window.revoked_transfers.get(ref)
                if elapsed is None or (regular_interval and ref in window.previous_refs):
                    transfer = window.transfers.get(name)
                    if elapsed is not None and name not in window.incomplete:
                        rates[ref] = (UserRate(transfer.upload / elapsed, transfer.download / elapsed)
                                      if transfer else UserRate(0, 0))
                    if transfer and transfer.observed_at is not None:
                        if self._activity:
                            self._activity.record(info, entry, transfer.observed_at)
                        if (revoked is not None and transfer.window_started_at is not None
                                and transfer.window_started_at >= revoked):
                            last_revoked_transfer = transfer.window_started_at
                if revoked is not None and last_revoked_transfer is not None and last_revoked_transfer >= revoked:
                    revoked_transfers[ref] = last_revoked_transfer
            complete = not window.incomplete
            if not complete:
                self.control.invalidate()
            tokens = self.control.publish(window, stream, eligible, protected, began, received) if complete else {}
            window.advance(received, set(eligible), revoked_transfers)
            self._revision = store.ambiguity_revision
            identity.connection_gap(None)
            self._snapshot = UserConnections("Live", datetime.now(UTC), counts, rates,
                                             traffic_after_revocation=list(revoked_transfers), complete=complete,
                                             disconnect_tokens=tokens)
            self._observed(received)
