"""Aggregate open flows and byte changes without retaining native connection details."""

import asyncio
import os
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic

from app import identity, lifecycle, native, ssm_api, store, usage
from app.activity import LastActivity
from app.native import started_service_pb2 as pb
from app.status import MAX_RATE_INTERVAL, LiveFeed, UserConnections, UserRate


def enabled() -> bool:
    return os.getenv("SING_BOX_USER_ACTIVITY_ENABLED") == "true"


@dataclass
class Flow:
    name: str
    totals: tuple[int, int] | None


@dataclass
class Transfer:
    upload: int = 0
    download: int = 0
    observed_at: datetime | None = None


class ConnectionWindow:
    def __init__(self, inbound: str) -> None:
        self.inbound = inbound
        self.flows: dict[str, Flow] = {}
        self.transfers: dict[str, Transfer] = {}
        self.incomplete: set[str] = set()
        self.previous_at: float | None = None
        self.previous_refs: set[str] = set()
        self.revoked_transfers: dict[str, datetime] = {}

    def apply(self, batch: pb.ConnectionEvents) -> None:
        try:
            self._apply(batch)
        finally:
            # grpc.aio may hold the decoded message until the next event.
            batch.Clear()

    def _apply(self, batch: pb.ConnectionEvents) -> None:
        if batch.reset:
            self.flows.clear()
            self.transfers.clear()
            self.incomplete.clear()
            self.previous_at = None
            self.previous_refs.clear()
        closed: set[str] = set()
        opened: set[str] = set()
        updates: set[tuple[str, int, int]] = set()
        observed = lifecycle.now().astimezone(UTC)
        for event in batch.events:
            key, conn = event.id, event.connection
            if not key or key in closed:
                continue
            flow = self.flows.get(key)
            delta = (event.uplinkDelta, event.downlinkDelta)
            if event.type == pb.CONNECTION_EVENT_CLOSED or event.closedAt or conn.closedAt:
                closed.add(key)
                self.flows.pop(key, None)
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
                if conn.user and conn.inbound == self.inbound and conn.inboundType == "shadowsocks":
                    if flow is None:
                        self.flows[key] = Flow(conn.user, (conn.uplinkTotal, conn.downlinkTotal))
                        opened.add(key)
                    elif flow.name != conn.user:
                        raise ConnectionError  # Conflicting owners require a new complete reset.
                continue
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
                transfer.observed_at = observed
        for key in opened - closed:
            identity.note_connection(self.flows[key].name)


class LiveConnections(LiveFeed[UserConnections]):
    def __init__(self, activity: LastActivity | None) -> None:
        super().__init__(UserConnections, "connections")
        self._activity = activity
        self._revision = store.ambiguity_revision

    def view(self) -> UserConnections:
        if not enabled():
            return UserConnections("Disabled")
        sample = super().view()
        if sample.availability == "Live" and self._revision != store.ambiguity_revision:
            return UserConnections("Stale", sample.observed_at)
        return sample

    async def _subscribe(self) -> None:
        boot = usage.confirmed_boot()
        async with native.connection_stream() as stream:
            window = ConnectionWindow(stream.inbound)
            self._connecting()
            async with asyncio.timeout(5):
                first = await anext(stream.frames)
                if not first.reset:
                    raise ConnectionError
                window.apply(first)

            async def receive() -> None:
                async for batch in stream.frames:
                    window.apply(batch)
                raise ConnectionError  # EOF invalidates the whole set, even during an SSM read.

            try:
                async with asyncio.TaskGroup() as group:
                    group.create_task(receive())
                    while True:
                        # The stream emits no heartbeat. Recheck the instance even under continuous traffic.
                        await stream.verify_instance()
                        await self._publish(window, boot)
                        await asyncio.sleep(2)
            except ExceptionGroup as errors:
                # Preserve the RPC failure category for the shared retry policy.
                raise errors.exceptions[0] from None

    async def _publish(self, window: ConnectionWindow, boot: int) -> None:
        async with usage.counter_lock:
            live = {u["username"]: u for u in await ssm_api.client.list_users()}
            if boot != usage.confirmed_boot():
                raise ConnectionError
            records = {u["name"]: u for u in store.records()}
            users = identity.resolve(records, live, boot)
            if self._activity:
                self._activity.reconcile(records, users)
            totals = Counter(flow.name for flow in window.flows.values())
            counts: dict[str, int | None] = {}
            rates: dict[str, UserRate | None] = {}
            trusted_refs: set[str] = set()
            revoked_transfers: dict[str, datetime] = {}
            now = lifecycle.now()
            received = monotonic()
            elapsed = None if window.previous_at is None else received - window.previous_at
            if elapsed is not None and not 0 < elapsed <= MAX_RATE_INTERVAL:
                # A new subscription also rebuilds upstream cumulative baselines for final bytes.
                raise ConnectionError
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
                trusted_refs.add(ref)
                last_revoked_transfer = window.revoked_transfers.get(ref)
                if elapsed is not None and ref in window.previous_refs:
                    transfer = window.transfers.get(name)
                    if name not in window.incomplete:
                        rates[ref] = (UserRate(transfer.upload / elapsed, transfer.download / elapsed)
                                      if transfer else UserRate(0, 0))
                    if transfer and transfer.observed_at is not None:
                        if self._activity:
                            self._activity.record(info, entry, transfer.observed_at)
                        if revoked is not None and transfer.observed_at >= revoked:
                            last_revoked_transfer = transfer.observed_at
                if revoked is not None and last_revoked_transfer is not None and last_revoked_transfer >= revoked:
                    revoked_transfers[ref] = last_revoked_transfer
            window.previous_at = received
            window.previous_refs = trusted_refs
            window.revoked_transfers = revoked_transfers
            window.transfers.clear()
            window.incomplete.clear()
            self._revision = store.ambiguity_revision
            self._snapshot = UserConnections("Live", datetime.now(UTC), counts, rates,
                                             traffic_after_revocation=list(revoked_transfers))
            self._received = received
