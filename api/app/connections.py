"""Aggregate open managed flows without retaining native connection details."""

import asyncio
import os
from collections import Counter
from datetime import UTC, datetime
from time import monotonic

from app import identity, lifecycle, native, ssm_api, store, usage
from app.native import started_service_pb2 as pb
from app.status import LiveFeed, UserConnections


def enabled() -> bool:
    return os.getenv("SING_BOX_USER_ACTIVITY_ENABLED") == "true"


def apply_batch(flows: dict[str, str], inbound: str, batch: pb.ConnectionEvents) -> None:
    if batch.reset:
        flows.clear()
    # A close wins over every duplicate in this batch, in either order.
    closed = {e.id for e in batch.events if e.type == pb.CONNECTION_EVENT_CLOSED or e.closedAt or e.connection.closedAt}
    for key in closed:
        flows.pop(key, None)
    for event in batch.events:
        if event.type != pb.CONNECTION_EVENT_NEW or not event.id or event.id in closed:
            continue
        conn = event.connection
        if conn.user and conn.inbound == inbound and conn.inboundType == "shadowsocks":
            if flows.setdefault(event.id, conn.user) != conn.user:
                raise ConnectionError  # Conflicting owners require a new complete reset.
            identity.note_connection(conn.user)
    # grpc.aio can hold the last yielded message until the next (possibly much later) event.
    batch.Clear()


class LiveConnections(LiveFeed[UserConnections]):
    def __init__(self) -> None:
        super().__init__(UserConnections, "connections")
        self._revision = store.ambiguity_revision

    def view(self) -> UserConnections:
        if not enabled():
            return UserConnections("Disabled")
        sample = super().view()
        if sample.availability == "Live" and self._revision != store.ambiguity_revision:
            return UserConnections("Stale", sample.observed_at)
        return sample

    async def _subscribe(self) -> None:
        flows: dict[str, str] = {}
        boot = usage.confirmed_boot()
        async with native.connection_stream() as stream:
            self._connecting()
            async with asyncio.timeout(5):
                first = await anext(stream.frames)
                if not first.reset:
                    raise ConnectionError
                apply_batch(flows, stream.inbound, first)

            async def receive() -> None:
                async for batch in stream.frames:
                    apply_batch(flows, stream.inbound, batch)
                raise ConnectionError  # EOF invalidates the whole set, even during an SSM read.

            try:
                async with asyncio.TaskGroup() as group:
                    group.create_task(receive())
                    while True:
                        # The stream emits no heartbeat. Recheck the instance even under continuous traffic.
                        await stream.verify_instance()
                        await self._publish(flows, boot)
                        await asyncio.sleep(2)
            except ExceptionGroup as errors:
                # Preserve the RPC failure category for the shared retry policy.
                raise errors.exceptions[0] from None

    async def _publish(self, flows: dict[str, str], boot: int) -> None:
        async with usage.counter_lock:
            live = {u["username"]: u for u in await ssm_api.client.list_users()}
            if boot != usage.confirmed_boot():
                raise ConnectionError
            records = {u["name"]: u for u in store.records()}
            users = identity.resolve(records, live, boot)
            totals = Counter(flows.values())
            counts: dict[str, int | None] = {}
            now = lifecycle.now()
            for name, info in users.items():
                # A revoked user can still own open flows after removal from SSM.
                revoked = name in records and lifecycle.is_out(records[name], now)
                trusted = not info["ambiguous"] and (identity.has_live_identity(info) or revoked)
                counts[info["identity_ref"]] = totals[name] if trusted else None
            self._revision = store.ambiguity_revision
            self._snapshot = UserConnections("Live", datetime.now(UTC), counts)
            self._received = monotonic()
